import copy
import json

import pytest

import agent
from test_agent import block, response, runtime, isolate_hooks


@pytest.fixture(autouse=True)
def skip_memory_after_run(monkeypatch):
    monkeypatch.setattr(agent, "_memory_after_completed_run", lambda *args: None)


def state_for(*calls):
    state = agent.new_runtime_state("session-1")
    state["current_run"] = {"run_id": "original-run", "status": "running", "round": 1}
    state["messages"] = [{"role": "user", "content": "work"},
                         {"role": "assistant", "content": list(calls)}]
    return state


def call(tool_id, name="create_task", **data):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": data}


def unknown_result(tool_id):
    return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True,
            "content": "工具调用未能正常完成，执行结果未知。"}


@pytest.mark.parametrize("crash_point", ["after_task_write", "before_result_save"])
def test_create_survives_task_commit_before_result_checkpoint(runtime, tmp_path, monkeypatch, crash_point):
    scripted, logger = runtime
    state = agent.new_runtime_state("session-1")
    path = tmp_path / "state.json"
    scripted.responses[:] = [response(block("tool_use", id="original-use", name="create_task",
                                            input={"subject": "deliverable", "description": "details"}))]
    checkpoint = agent.checkpoint
    if crash_point == "after_task_write":
        def crash_after_write(context):
            if context["tool_name"] == "create_task":
                raise KeyboardInterrupt
        agent.register_hook("PostToolUse", crash_after_write)
    else:
        def crash_before_result(state, path, logger, reason):
            if reason == "tool_result.recorded":
                raise KeyboardInterrupt
            checkpoint(state, path, logger, reason)
        monkeypatch.setattr(agent, "checkpoint", crash_before_result)
    with pytest.raises(KeyboardInterrupt):
        agent.run_once(state["messages"], "create task", logger, runtime_state=state, state_path=path)
    store = agent._session_task_store("session-1")
    original, = store.list_tasks()
    monkeypatch.setattr(agent, "checkpoint", checkpoint)
    monkeypatch.setitem(agent.HOOKS, "PostToolUse", [agent._observe_post_tool_use])
    restored = agent.load_state(path)
    assert restored["messages"][-1]["role"] == "assistant"
    scripted.responses[:] = [response(block("tool_use", id="inventory", name="list_tasks", input={})),
                            response(block("text", text="resumed"))]
    assert agent.resume_run(restored, path, logger)["status"] == "completed"
    assert restored["session_id"] == "session-1"
    assert store.list_tasks() == [original]
    results = {b["tool_use_id"]: b for m in agent._jsonable(restored["messages"])
               if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "tool_result"}
    unknown = results["original-use"]
    assert unknown == unknown_result("original-use")
    assert [t["id"] for t in json.loads(results["inventory"]["content"])] == [original.id]
    agent.validate_llm_message_protocol(agent.load_state(path)["messages"])


def test_recovery_does_not_create_when_original_call_never_executed(runtime, tmp_path):
    _, logger = runtime
    state = state_for(call("original", subject="new"))
    agent.prepare_recovery_messages(state, logger, tmp_path / "state.json")
    assert agent._session_task_store("session-1").list_tasks() == []
    result = state["messages"][-1]["content"][0]
    assert result == unknown_result("original")
    agent.validate_llm_message_protocol(state["messages"])


def test_batch_restart_preserves_recorded_results_and_does_not_replay_unknown_tools(runtime, tmp_path, monkeypatch):
    _, logger = runtime
    store = agent._session_task_store("session-1")
    first = store.create_task("first")
    unknown_file = tmp_path / "output.txt"
    unknown_file.write_text("already applied")
    state = state_for(call("recorded", subject="first"),
                      call("unknown", "write_file", path="output.txt", content="replace"),
                      call("creation", subject="second"))
    recorded = {"type": "tool_result", "tool_use_id": "recorded", "content": json.dumps({"id": first.id})}
    state["messages"].append({"role": "user", "content": [recorded.copy()]})
    def fail(_):
        raise AssertionError("must never replay unknown tool")
    monkeypatch.setitem(agent.TOOL_HANDLERS, "write_file", fail)
    monkeypatch.setitem(agent.TOOL_HANDLERS, "create_task", fail)
    agent.prepare_recovery_messages(state, logger, tmp_path / "state.json")
    results = state["messages"][-1]["content"]
    assert results == [recorded, unknown_result("unknown"), unknown_result("creation")]
    assert unknown_file.read_text() == "already applied"
    assert store.list_tasks() == [first]
    agent.validate_llm_message_protocol(state["messages"])
    snapshot = agent.load_state(tmp_path / "state.json")
    agent.prepare_recovery_messages(snapshot, logger)
    assert store.list_tasks() == [first]


@pytest.mark.parametrize("status", ["interrupted", "completed", "failed"])
def test_recovery_repairs_earlier_batches_and_preserves_memory_cursor(runtime, tmp_path, status):
    _, logger = runtime
    state = state_for(call("A", "read_file"))
    recorded = {"type": "tool_result", "tool_use_id": "C", "content": "real"}
    text = {"type": "text", "text": "follow-up"}
    state["messages"].extend([
        {"role": "user", "content": "next turn"},
        {"role": "assistant", "content": [call("B"), call("C"), call("D")]},
        {"role": "user", "content": [recorded, text]},
        {"role": "assistant", "content": "earlier response"},
    ])
    state["current_run"].update(status=status, round=3)
    state["last_memory_message_index"] = 5
    path = tmp_path / "state.json"
    agent.save_state(state, path)
    state = agent.load_state(path)
    before = copy.deepcopy(state["messages"])
    repaired = agent.recover_missing_tool_results(state["messages"])
    assert state["messages"] == before
    assert repaired == [
        *before[:2], {"role": "user", "content": [unknown_result("A")]}, *before[2:4],
        {"role": "user", "content": [unknown_result("B"), recorded, unknown_result("D"), text]},
        before[5],
    ]
    agent.prepare_recovery_messages(state, logger, path)
    persisted = agent.load_state(path)
    assert persisted["messages"] == repaired
    assert persisted["last_memory_message_index"] == 6
    assert persisted["current_run"]["round"] == 3
    agent.validate_llm_message_protocol(persisted["messages"])


def test_recovery_checkpoint_is_idempotent_and_new_model_tool_call_runs(runtime, tmp_path, monkeypatch):
    scripted, logger = runtime
    state = agent.new_runtime_state("session-1")
    path = tmp_path / "state.json"
    calls = []

    def read_file(tool_input):
        calls.append(tool_input["path"])
        return "file contents", False, None

    monkeypatch.setitem(agent.TOOL_HANDLERS, "read_file", read_file)
    checkpoint = agent.checkpoint

    def crash_before_tool(state, path, logger, reason):
        checkpoint(state, path, logger, reason)
        if reason == "assistant.message_appended":
            raise KeyboardInterrupt

    monkeypatch.setattr(agent, "checkpoint", crash_before_tool)
    scripted.responses[:] = [response(block("tool_use", id="original", name="read_file",
                                            input={"path": "test.py"}))]
    with pytest.raises(KeyboardInterrupt):
        agent.run_once(state["messages"], "read test.py", logger, runtime_state=state, state_path=path)
    monkeypatch.setattr(agent, "checkpoint", checkpoint)
    assert calls == []

    first_restart = agent.load_state(path)
    assert first_restart["messages"][-1]["role"] == "assistant"
    agent.prepare_recovery_messages(first_restart, logger, path)
    assert first_restart["messages"][-1]["content"] == [unknown_result("original")]
    assert first_restart["current_run"]["round"] == 2
    before = path.read_bytes(), logger.log_path.read_bytes()

    second_restart = agent.load_state(path)
    agent.prepare_recovery_messages(second_restart, logger, path)
    assert second_restart == first_restart
    assert (path.read_bytes(), logger.log_path.read_bytes()) == before
    assert calls == []

    scripted.responses[:] = [
        response(block("tool_use", id="retry-from-model", name="read_file", input={"path": "test.py"})),
        response(block("text", text="done")),
    ]
    assert agent.resume_run(second_restart, path, logger)["status"] == "completed"
    assert calls == ["test.py"]
    final_history = agent.load_state(path)["messages"]
    assert final_history[2]["content"][0] == unknown_result("original")
    assert final_history[4]["content"] == [
        {"type": "tool_result", "tool_use_id": "retry-from-model", "content": "file contents"},
    ]
    agent.validate_llm_message_protocol(final_history)


def test_checkpoint_reasons_and_each_snapshot_is_loadable(runtime, tmp_path, monkeypatch):
    scripted, logger = runtime
    state = agent.new_runtime_state("session-1")
    path = tmp_path / "state.json"
    reasons, snapshots = [], []
    original = agent.checkpoint
    def observe(state, path, logger, reason):
        original(state, path, logger, reason)
        reasons.append(reason)
        snapshots.append(agent.load_state(path))
    monkeypatch.setattr(agent, "checkpoint", observe)
    scripted.responses[:] = [response(block("tool_use", id="c1", name="create_task", input={"subject": "one"}),
                                    block("tool_use", id="c2", name="create_task", input={"subject": "two"})),
                            response(block("text", text="done"))]
    agent.checkpoint(state, path, logger, "session.started")
    assert agent.run_once(state["messages"], "work", logger, runtime_state=state, state_path=path)["status"] == "completed"
    assert reasons == ["session.started", "user.message_appended", "assistant.message_appended",
                       "tool_result.recorded", "tool_result.recorded", "assistant.message_appended", "run.completed"]
    assert snapshots[2]["messages"][-1]["role"] == "assistant"
    assert len(snapshots[3]["messages"][-1]["content"]) == 1
    assert len(snapshots[4]["messages"][-1]["content"]) == 2


def test_retry_does_not_checkpoint_each_api_attempt(runtime, tmp_path, monkeypatch):
    scripted, logger = runtime
    class Transient(Exception):
        status_code = 429
    scripted.responses[:] = [Transient("retry"), response(block("text", text="done"))]
    state = agent.new_runtime_state("session-1")
    state["messages"] = [{"role": "user", "content": "work"}]
    state["current_run"] = {"run_id": "r", "status": "running", "round": 1}
    reasons = []
    original = agent.checkpoint
    def observe(state, path, logger, reason):
        reasons.append(reason)
        original(state, path, logger, reason)
    monkeypatch.setattr(agent, "checkpoint", observe)
    assert agent.agent_loop(state["messages"], logger, "r", runtime_state=state,
                            state_path=tmp_path / "state.json", sleep_fn=lambda _: None)["status"] == "completed"
    assert reasons == ["assistant.message_appended", "run.completed"]


def test_unknown_state_fields_are_rejected():
    state = agent.new_runtime_state("a")
    state["unexpected_field"] = []
    with pytest.raises(agent.StateLoadError, match="unknown fields"):
        agent.validate_runtime_state(state)


def test_saved_final_response_finishes_without_requesting_model_again(runtime, tmp_path):
    scripted, logger = runtime
    state = state_for()
    state["messages"][-1]["content"] = [{"type": "text", "text": "already done"}]
    path = tmp_path / "state.json"
    agent.save_state(state, path)
    restored = agent.load_state(path)
    assert agent.resume_run(restored, path, logger)["final_text"] == "already done"
    assert not scripted.calls
    assert agent.load_state(path)["current_run"]["status"] == "completed"


def test_duplicate_tool_ids_never_execute_or_persist_malformed_batch(runtime, tmp_path):
    scripted, logger = runtime
    scripted.responses[:] = [response(block("tool_use", id="same", name="create_task", input={"subject": "a"}),
                                    block("tool_use", id="same", name="create_task", input={"subject": "b"}))]
    state = agent.new_runtime_state("session-1")
    path = tmp_path / "state.json"
    result = agent.run_once(state["messages"], "work", logger, runtime_state=state, state_path=path)
    assert result["error"] == "PROTOCOL_ERROR"
    assert not agent._session_task_store("session-1").list_tasks()
    assert agent.load_state(path)["current_run"]["status"] == "failed"
