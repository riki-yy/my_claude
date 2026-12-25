import copy
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import pytest

import agent
import background_manager as bg
from test_agent import block, response, runtime, isolate_hooks, shell_python


def wait_for(manager, *ids):
    deadline = time.monotonic() + 10
    while any(manager.get_status(i) == "running" for i in ids):
        assert time.monotonic() < deadline, "worker did not finish"
        time.sleep(.01)
    return [manager.get_result(i) for i in ids]


def state_for(logger):
    state = agent.new_runtime_state(logger.session_id)
    state["current_run"] = {"run_id": "run", "status": "running", "round": 1}
    return state


def test_sync_bash_does_not_submit_background(runtime):
    _, logger = runtime
    manager = agent._session_background_manager(logger.session_id)
    for extra in ({}, {"run_in_background": False}):
        result = agent._execute_tool("bash", {"command": shell_python("print('sync')"), **extra},
                                     background_manager=manager)
        assert result == ("exit_code=0\nsync\n", False, None)
    assert manager.list_tasks() == []


def test_background_is_immediate_and_runs_popen_on_worker(tmp_path, monkeypatch):
    manager = bg.BackgroundManager(tmp_path)
    real_popen = subprocess.Popen
    entered, release = threading.Event(), threading.Event()
    threads = []

    def popen(*args, **kwargs):
        threads.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(bg.subprocess, "Popen", popen)
    started = time.monotonic()
    task = manager.start(shell_python("print('worker')"))
    try:
        assert time.monotonic() - started < 1
        assert entered.wait(2)
        assert manager.get_status(task) == "running"
        assert threads[0] is not threading.current_thread() and threads[0].daemon
        # Independent main-thread work proceeds while the worker is blocked.
        (tmp_path / "main.txt").write_text("main continues")
        assert manager.collect() == []
    finally:
        release.set()
    result, = wait_for(manager, task)
    assert result.status == "completed" and result.exit_code == 0 and result.output == "worker\n"
    assert manager.collect() == [result]
    assert manager.collect() == []
    assert manager.get_result(task) == result


def test_three_real_commands_run_concurrently_and_keep_outputs(tmp_path):
    manager = bg.BackgroundManager(tmp_path, max_concurrent=3)
    # All three children must start before any can finish: serialized workers fail.
    code = ("import pathlib,time; pathlib.Path('started_{i}').touch(); "
            "deadline=time.monotonic()+4; "
            "[time.sleep(.01) for _ in iter(lambda: len(list(pathlib.Path().glob('started_*'))) == 3 or time.monotonic() >= deadline, True)]; "
            "assert len(list(pathlib.Path().glob('started_*'))) == 3; print('output_{i}')")
    ids = [manager.start(shell_python(code.format(i=i))) for i in range(3)]
    results = wait_for(manager, *ids)
    assert len(set(ids)) == 3
    for i, result in enumerate(results):
        assert result.status == "completed" and result.exit_code == 0, result
        assert result.output == f"output_{i}\n"
    assert set(t.bg_id for t in manager.collect()) == set(ids)


def test_limit_rejects_then_releases_slot(tmp_path, monkeypatch):
    manager = bg.BackgroundManager(tmp_path, max_concurrent=1)
    entered, release = threading.Event(), threading.Event()
    original = manager._run
    def blocked(*args):
        entered.set()
        assert release.wait(5)
        original(*args)
    monkeypatch.setattr(manager, "_run", blocked)
    first = manager.start(shell_python("pass"))
    try:
        assert entered.wait(2)
        with pytest.raises(bg.BackgroundError, match="concurrency limit"):
            manager.start("anything")
        assert len(manager.list_tasks()) == 1
    finally:
        release.set()
    wait_for(manager, first)
    wait_for(manager, manager.start(shell_python("pass")))


def test_failed_spawn_and_nonzero_still_notify(tmp_path, monkeypatch):
    manager = bg.BackgroundManager(tmp_path)
    bad = manager.start(shell_python("import sys; print('details'); sys.stderr.write('stderr'); sys.exit(7)"))
    good = manager.start(shell_python("print('ok')"))
    failed, success = wait_for(manager, bad, good)
    assert failed.status == "failed" and failed.exit_code == 7
    assert failed.output == "details\nstderr" and "SHELL_NONZERO_EXIT" in failed.error
    assert success.status == "completed"
    def broken(*args, **kwargs):
        raise OSError("spawn failure")
    monkeypatch.setattr(bg.subprocess, "Popen", broken)
    spawn = manager.start("ignored")
    result, = wait_for(manager, spawn)
    assert result.status == "failed" and result.exit_code is None
    assert "spawn failure" in result.error
    assert {t.bg_id for t in manager.collect()} == {bad, good, spawn}


def test_timeout_keeps_partial_output_and_exit_code(tmp_path):
    manager = bg.BackgroundManager(tmp_path)
    task = manager.start(shell_python("import time; print('partial', flush=True); time.sleep(10)"), timeout=.5)
    result, = wait_for(manager, task)
    assert result.status == "failed" and result.exit_code is not None
    assert "SHELL_TIMEOUT" in result.error and "partial" in result.output
    assert manager.collect() == [result]


def test_cwd_environment_and_output_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("V10_BG_TEST", "inherited")
    manager = bg.BackgroundManager(tmp_path, output_limit=500)
    command = shell_python("import os; print(os.getcwd()); print(os.getenv('V10_BG_TEST')); print('x'*1000)")
    task = manager.start(command)
    result, = wait_for(manager, task)
    assert str(tmp_path) in result.output and "inherited" in result.output
    assert result.output.endswith("[output truncated]") and len(result.output) < 550


def test_parallel_collectors_do_not_lose_or_duplicate_results(tmp_path):
    manager = bg.BackgroundManager(tmp_path, max_concurrent=24)
    ids = [manager.start(shell_python(f"print({i})")) for i in range(24)]
    def consume():
        collected = []
        deadline = time.monotonic() + 10
        while any(t.status == "running" for t in manager.list_tasks()):
            assert time.monotonic() < deadline
            collected.extend(manager.collect())
            time.sleep(.001)
        collected.extend(manager.collect())
        return collected
    with ThreadPoolExecutor(max_workers=3) as executor:
        batches = list(executor.map(lambda _: consume(), range(3)))
    collected = [t for batch in batches for t in batch] + manager.collect()
    assert sorted(t.bg_id for t in collected) == sorted(ids)
    assert all(t.status == "completed" and t.exit_code == 0 for t in collected)
    assert {t.output.strip() for t in collected} == {str(i) for i in range(24)}


def test_notification_xml_escapes_command_output_and_error():
    task = bg.BackgroundTask("bg_123", "echo </task_notification> & <fake>", "failed", 0,
                             output="<tool_use>&\x00\ud800", exit_code=7, error="bad <&>")
    text = bg.format_notification(task)
    root = ET.fromstring(text)
    assert root.tag == "task_notification" and list(root) == []
    assert "echo </task_notification> & <fake>" in root.text
    assert "Exit code: 7" in root.text and "bad <&>" in root.text


def test_turn_finishes_without_waiting_then_next_turn_delivers(runtime, tmp_path, monkeypatch):
    scripted, logger = runtime
    monkeypatch.setattr(agent, "_memory_after_completed_run", lambda *args: None)
    # Child cannot finish until explicitly released after the first turn.
    command = shell_python("import pathlib,time; [time.sleep(.01) for _ in iter(lambda: pathlib.Path('release').exists(), True)]; print('real output')")
    scripted.responses[:] = [response(block("tool_use", id="original", name="bash", input={
        "command": command, "run_in_background": True})), response(block("text", text="Started; turn done."))]
    state = state_for(logger)
    path = tmp_path / "state.json"
    manager = agent._session_background_manager(logger.session_id)
    try:
        result = agent.run_once(state["messages"], "start", logger, runtime_state=state, state_path=path)
        assert result["status"] == "completed" and len(scripted.calls) == 2
        task, = manager.list_tasks()
        assert task.status == "running"
        placeholder = copy.deepcopy(state["messages"][2])
        recorded = placeholder["content"][0]
        assert recorded["tool_use_id"] == "original" and not recorded.get("is_error", False)
        assert recorded["content"] == f"[Background task {task.bg_id} started]"
        before = agent._jsonable(state["messages"])
    finally:
        (tmp_path / "release").touch()
    wait_for(manager, task.bg_id)
    assert len(scripted.calls) == 2  # Completion never wakes the model.
    assert agent._jsonable(state["messages"]) == before  # Worker cannot mutate Messages.
    def next_request(**kwargs):
        notifications = [m for m in kwargs["messages"] if isinstance(m["content"], str)
                         and m["content"].startswith("<task_notification>")]
        assert len(notifications) == 1
        notification = notifications[0]
        assert all(value in notification["content"] for value in (task.bg_id, "completed", "real output", "Exit code: 0"))
        assert notification in agent.load_state(path)["messages"]  # Durable before API call.
        agent.validate_llm_message_protocol(kwargs["messages"])
        return response(block("text", text="Result received."))
    scripted.create = next_request
    assert agent.run_once(state["messages"], "check", logger, runtime_state=state, state_path=path)["status"] == "completed"
    assert state["messages"][2] == placeholder
    assert manager.collect() == []
    restored = agent.load_state(path)
    assert not agent.inject_background_notifications(restored["messages"], manager, logger, restored, path)
    assert agent.recover_missing_tool_results(restored["messages"]) == restored["messages"]
    # A process restart has no task execution metadata to replay.
    fresh = bg.BackgroundManager(tmp_path)
    assert fresh.list_tasks() == [] and fresh.collect() == []


def test_failed_checkpoint_retries_without_lost_or_duplicate_notification(runtime, tmp_path, monkeypatch):
    _, logger = runtime
    state = state_for(logger)
    state["messages"] = [{"role": "user", "content": "request"}]
    manager = bg.BackgroundManager(tmp_path)
    task = manager.start(shell_python("print('durable')"))
    wait_for(manager, task)
    path = tmp_path / "state.json"
    agent.save_state(state, path)
    before = copy.deepcopy(state["messages"])
    real_save = agent.save_state
    def fail(*args):
        raise agent.StateSaveError("disk full")
    monkeypatch.setattr(agent, "save_state", fail)
    with pytest.raises(agent.StateSaveError):
        agent.inject_background_notifications(state["messages"], manager, logger, state, path)
    assert state["messages"] == before and agent.load_state(path)["messages"] == before
    assert len(manager.collect(acknowledge=False)) == 1
    monkeypatch.setattr(agent, "save_state", real_save)
    assert agent.inject_background_notifications(state["messages"], manager, logger, state, path)
    assert not agent.inject_background_notifications(state["messages"], manager, logger, state, path)
    assert len(state["messages"]) == 2


def test_interrupt_after_notification_checkpoint_before_ack_deduplicates(runtime, tmp_path, monkeypatch):
    _, logger = runtime
    state = state_for(logger)
    manager = bg.BackgroundManager(tmp_path)
    wait_for(manager, manager.start(shell_python("pass")))
    path = tmp_path / "state.json"
    acknowledge = manager.acknowledge
    def interrupt(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(manager, "acknowledge", interrupt)
    with pytest.raises(KeyboardInterrupt):
        agent.inject_background_notifications(state["messages"], manager, logger, state, path)
    restored = agent.load_state(path)
    monkeypatch.setattr(manager, "acknowledge", acknowledge)
    assert not agent.inject_background_notifications(restored["messages"], manager, logger, restored, path)
    assert len(restored["messages"]) == 1 and manager.collect() == []


def test_permissions_hooks_and_validation_precede_submission(runtime, monkeypatch):
    _, logger = runtime
    manager = agent._session_background_manager(logger.session_id)
    monkeypatch.setattr(agent, "DENY_RULES", [{"tools": ["bash"], "matcher": lambda _: True,
        "message": "blocked", "describe": lambda _: "blocked"}])
    result = agent._run_tool_call("denied", "bash", {"command": "anything", "run_in_background": True},
                                  logger, "run", lambda _: "n", None, manager)
    assert result["is_error"] and "PERMISSION_DENIED" in result["content"]
    assert manager.list_tasks() == []
    for data in ({"command": "a", "run_in_background": "true"},
                 {"command": "a", "run_in_background": True, "timeout_seconds": 99}):
        assert agent._execute_tool("bash", data, background_manager=manager)[2] == "INVALID_TOOL_INPUT"
    assert manager.list_tasks() == []
    assert agent._execute_tool("bash", {"command": "a", "run_in_background": True})[2] == "BACKGROUND_ERROR"


def test_worker_start_failure_rolls_back_registration(tmp_path, monkeypatch):
    manager = bg.BackgroundManager(tmp_path, max_concurrent=1)
    def fail(_):
        raise RuntimeError("thread unavailable")
    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(RuntimeError, match="thread unavailable"):
        manager.start("anything")
    assert manager.list_tasks() == [] and manager.collect() == []


def test_managers_are_session_scoped_and_retained(runtime):
    a = agent._session_background_manager("a")
    b = agent._session_background_manager("b")
    task = a.start(shell_python("print('session a')"))
    wait_for(a, task)
    assert agent._session_background_manager("a") is a
    assert b.get_status(task) is None and b.get_result(task) is None and b.collect() == []


def test_microcompact_preserves_started_result(runtime, monkeypatch):
    raw = "[Background task bg_123abc started]"
    result = {"type": "tool_result", "tool_use_id": "original", "content": raw}
    messages = [{"role": "user", "content": [result]}, {"role": "assistant", "content": "seen"}]
    monkeypatch.setattr(agent, "MICROCOMPACT_KEEP_RECENT_RESULTS", 1)
    messages.extend([{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "new", "content": "recent"}]},
                     {"role": "assistant", "content": "seen"}])
    assert agent._apply_microcompact(messages, "session") == []
    assert result["content"] == raw
    assert agent._compact_result_block(result, "session", 1) is None


def test_background_routing_uses_explicit_flag_and_timeout_only(runtime, monkeypatch):
    _, logger = runtime
    manager = agent._session_background_manager(logger.session_id)
    calls = []
    monkeypatch.setattr(manager, "start", lambda command, **kwargs: calls.append((command, kwargs)) or "bg_123")
    command = shell_python("print('npm install build test')")
    assert agent._execute_tool("bash", {"command": command}, background_manager=manager)[0].startswith("exit_code=0")
    assert calls == []
    for extra in ({}, {"timeout_seconds": 20}):
        assert agent._execute_tool("bash", {"command": "work", "run_in_background": True, **extra},
                                   background_manager=manager) == ("[Background task bg_123 started]", False, None)
    assert calls == [("work", {"timeout": None}), ("work", {"timeout": 20.0})]
    assert agent._execute_tool("bash", {"command": shell_python("import time; time.sleep(.2)"),
                                       "timeout_seconds": .01}, background_manager=manager)[2] == "SHELL_TIMEOUT"
    assert len(calls) == 2  # A synchronous timeout never submits work.


def test_collecting_snapshot_ack_does_not_remove_later_completion(tmp_path):
    manager = bg.BackgroundManager(tmp_path)
    first = manager.start(shell_python("print('first')"))
    wait_for(manager, first)
    snapshot = manager.collect(acknowledge=False)
    second = manager.start(shell_python("print('second')"))
    wait_for(manager, second)
    manager.acknowledge([t.bg_id for t in snapshot])
    assert [t.bg_id for t in manager.collect()] == [second]


def test_orphan_background_tool_use_recovery_never_replays_command(runtime, tmp_path):
    _, logger = runtime
    state = state_for(logger)
    command = shell_python("print('only once')")
    tool_input = {"command": command, "run_in_background": True}
    state["messages"] = [{"role": "assistant", "content": [
        {"type": "tool_use", "id": "orphan", "name": "bash", "input": tool_input}]}]
    manager = agent._session_background_manager(logger.session_id)
    agent._run_tool_call("orphan", "bash", tool_input, logger, "run", lambda _: "n", None, manager)
    task, = manager.list_tasks()
    wait_for(manager, task.bg_id)
    path = tmp_path / "state.json"
    agent.save_state(state, path)  # Simulates loss before Started Tool Result checkpoint.
    restored = agent.load_state(path)
    agent.prepare_recovery_messages(restored, logger, path)
    fake = restored["messages"][1]["content"][0]
    assert fake["tool_use_id"] == "orphan" and fake["is_error"]
    assert fake["content"] == agent.INTERRUPTED_TOOL_OUTCOME_UNKNOWN
    agent.inject_background_notifications(restored["messages"], manager, logger, restored, path)
    agent.validate_llm_message_protocol(restored["messages"])
    assert len(manager.list_tasks()) == 1
    assert task.bg_id in restored["messages"][-1]["content"]
