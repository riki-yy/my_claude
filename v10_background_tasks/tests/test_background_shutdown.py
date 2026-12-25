import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent
import background_manager as bg
from test_agent import block, response, runtime, isolate_hooks, shell_python
from test_background import wait_for


def eventually(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition did not become true"
        time.sleep(.01)


def process_running(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            assert ctypes.get_last_error() == 87, "unexpected failure querying test process"
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(result.stdout.strip()) and not result.stdout.strip().startswith("Z")


def tree_command(tmp_path):
    script = tmp_path / "tree_probe.py"
    script.write_text(
        "import os, pathlib, subprocess, sys, time\n"
        "role = sys.argv[1]\n"
        "pathlib.Path(role + '.pid').write_text(str(os.getpid()))\n"
        "if role != 'grandchild':\n"
        "    subprocess.Popen([sys.executable, __file__, 'child' if role == 'parent' else 'grandchild'])\n"
        "print(role, flush=True)\n"
        "time.sleep(60)\n", encoding="utf-8")
    return f'"{sys.executable}" "{script}" parent'


def tree_pids(tmp_path):
    paths = [tmp_path / f"{role}.pid" for role in ("parent", "child", "grandchild")]
    eventually(lambda: all(p.exists() and p.read_text() for p in paths))
    return [int(p.read_text()) for p in paths]


def test_shutdown_kills_real_shell_tree_joins_worker_and_closes_files(tmp_path, monkeypatch):
    files = []
    temporary_file = bg.tempfile.TemporaryFile
    def capture_file(*args, **kwargs):
        stream = temporary_file(*args, **kwargs)
        files.append(stream)
        return stream
    monkeypatch.setattr(bg.tempfile, "TemporaryFile", capture_file)
    manager = bg.BackgroundManager(tmp_path)
    task = manager.start(tree_command(tmp_path))
    try:
        pids = tree_pids(tmp_path)
        with manager.lock:
            process = manager._processes[task].process
            job = manager._processes[task].job
        if os.name == "nt":
            assert job is not None
        assert all(process_running(pid) for pid in pids)
        started = time.monotonic()
        assert manager.shutdown() == []
        assert time.monotonic() - started < 10  # Probe naturally sleeps 60 seconds.
        eventually(lambda: not any(process_running(pid) for pid in pids))
        assert process.poll() is not None
        assert not manager.workers[task].is_alive() and manager._processes == {}
        result = manager.get_result(task)
        assert result.status == "failed" and "BACKGROUND_SHUTDOWN" in result.error
        assert result.exit_code is not None and "parent" in result.output
        assert len(files) == 2 and all(f.closed for f in files)
        if job is not None:
            assert job.handle is None
        assert manager.collect() == [result]
        assert manager.shutdown() == [] and manager.collect() == []
        with pytest.raises(bg.BackgroundError, match="shutting down"):
            manager.start(shell_python("pass"))
    finally:
        manager.shutdown()


def test_shutdown_during_popen_start_cancels_late_process(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original_popen = subprocess.Popen
    processes = []
    def paused_popen(*args, **kwargs):
        if kwargs.get("shell"):
            entered.set()
            assert release.wait(5)
        process = original_popen(*args, **kwargs)
        if kwargs.get("shell"):
            processes.append(process)
        return process
    monkeypatch.setattr(bg.subprocess, "Popen", paused_popen)
    manager = bg.BackgroundManager(tmp_path)
    task = manager.start(shell_python("import time; time.sleep(60)"))
    errors = []
    shutdown = threading.Thread(target=lambda: errors.extend(manager.shutdown()))
    try:
        assert entered.wait(2)
        shutdown.start()
        assert manager._closing.wait(2)
        with pytest.raises(bg.BackgroundError):
            manager.start("must not run")
    finally:
        release.set()
        if shutdown.ident is not None:
            shutdown.join(timeout=10)
        manager.shutdown()
    assert not shutdown.is_alive() and errors == []
    assert len(processes) == 1 and processes[0].poll() is not None
    assert manager.get_status(task) == "failed"
    assert not manager.workers[task].is_alive()


def test_shutdown_before_worker_launch_prevents_popen(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    manager = bg.BackgroundManager(tmp_path)
    run = manager._run
    def paused(*args):
        entered.set()
        assert release.wait(5)
        run(*args)
    monkeypatch.setattr(manager, "_run", paused)
    def unexpected(*args, **kwargs):
        pytest.fail("Popen must not run after shutdown admission closes")
    monkeypatch.setattr(bg.subprocess, "Popen", unexpected)
    task = manager.start("must not launch")
    assert entered.wait(2)
    manager.begin_shutdown()
    release.set()
    assert manager.shutdown() == []
    assert manager.get_status(task) == "failed" and not manager.workers[task].is_alive()


def test_shutdown_stops_all_processes_before_join_even_if_one_cleanup_fails(tmp_path, monkeypatch):
    manager = bg.BackgroundManager(tmp_path)
    events = []
    class Worker:
        def __init__(self, name):
            self.name = name
        def join(self, timeout):
            events.append(("join", self.name))
        def is_alive(self):
            return False
    for name in ("bg_first", "bg_second"):
        manager.tasks[name] = bg.BackgroundTask(name, "unused", "running", time.time())
        manager.workers[name] = Worker(name)
        manager._processes[name] = name
    def stop(handle):
        events.append(("stop", handle))
        if handle == "bg_first":
            raise OSError("tree termination denied")
    monkeypatch.setattr(manager, "_stop_handle", stop)
    errors = manager.shutdown()
    assert events == [("stop", "bg_first"), ("stop", "bg_second"),
                      ("join", "bg_first"), ("join", "bg_second")]
    assert len(errors) == 1 and "tree termination denied" in errors[0]
    assert all(task.status == "failed" for task in manager.list_tasks())


def test_shutdown_preserves_completed_result_and_is_idempotent(tmp_path):
    manager = bg.BackgroundManager(tmp_path)
    task = manager.start(shell_python("print('already done')"))
    original, = wait_for(manager, task)
    assert manager.shutdown() == manager.shutdown() == []
    assert manager.get_result(task) == original and original.status == "completed"
    assert manager.collect() == [original] and manager.collect() == []


@pytest.mark.skipif(os.name != "nt", reason="Windows taskkill fallback")
def test_windows_fallback_reports_tree_failure_and_still_kills_shell(monkeypatch):
    calls = []
    process = SimpleNamespace(pid=12345, poll=lambda: None, kill=lambda: calls.append("kill shell"))
    def taskkill(command, **kwargs):
        calls.append(command)
        assert kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
        assert kwargs["timeout"] == 5
        return SimpleNamespace(returncode=1, stderr=b"Access denied")
    monkeypatch.setattr(bg.subprocess, "run", taskkill)
    with pytest.raises(bg.BackgroundError, match="process-tree cleanup failed"):
        bg.BackgroundManager._stop_process(process)
    assert calls == [["taskkill", "/PID", "12345", "/T", "/F"], "kill shell"]


def test_cli_closes_all_managers_before_cleanup_and_ignores_repeated_sigint(runtime, monkeypatch):
    managers = [agent._session_background_manager(name) for name in ("one", "two")]
    events = []
    previous = signal.getsignal(signal.SIGINT)
    def cleanup(name):
        assert all(manager._closing.is_set() for manager in managers)
        assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
        events.append(name)
        if name == "one":
            raise OSError("injected cleanup failure")
        return []
    for name, manager in zip(("one", "two"), managers):
        monkeypatch.setattr(manager, "shutdown", lambda name=name: cleanup(name))
    output = io.StringIO()
    agent._shutdown_background_managers(output)
    assert events == ["one", "two"]
    assert "injected cleanup failure" in output.getvalue()
    assert signal.getsignal(signal.SIGINT) == previous


def test_cli_runtime_process_exits_after_interrupt_and_descendants_are_dead(tmp_path):
    command = tree_command(tmp_path)
    script = tmp_path / "cli_probe.py"
    script.write_text(
        "import _thread, pathlib, sys, time\n"
        f"sys.path.insert(0, {str(Path(agent.__file__).resolve().parent)!r})\n"
        "import agent\n"
        f"agent.WORKSPACE_ROOT = pathlib.Path({str(tmp_path)!r})\n"
        "agent.LOG_DIR = agent.WORKSPACE_ROOT / 'logs'\n"
        "agent.TASKS_ROOT = agent.WORKSPACE_ROOT / 'tasks'\n"
        "agent.configure_model = lambda: None\n"
        "def interrupted_input(_):\n"
        "    manager = agent._session_background_manager('runtime-exit')\n"
        f"    manager.start({command!r})\n"
        "    deadline = time.monotonic() + 5\n"
        "    while len(list(agent.WORKSPACE_ROOT.glob('*.pid'))) != 3:\n"
        "        assert time.monotonic() < deadline\n"
        "        time.sleep(.01)\n"
        "    _thread.interrupt_main()\n"
        "    time.sleep(.01)\n"
        "    raise AssertionError('KeyboardInterrupt was not delivered')\n"
        "raise SystemExit(agent.cli(interrupted_input, state_dir=agent.WORKSPACE_ROOT / 'state'))\n",
        encoding="utf-8")
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
               else {"start_new_session": True})
    process = subprocess.Popen([sys.executable, str(script)], cwd=tmp_path,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    cleanup_job = bg._WindowsJob(process) if os.name == "nt" else None
    try:
        stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == 0, stderr
        assert b"Session interrupted." in stdout
        pids = tree_pids(tmp_path)
        eventually(lambda: not any(process_running(pid) for pid in pids))
    finally:
        if cleanup_job is not None:
            cleanup_job.terminate()
            cleanup_job.close()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


@pytest.mark.parametrize("interrupt_at,checkpoint_failure", [("input", False), ("llm", False), ("llm", True)])
def test_cli_ctrl_c_shuts_down_trees_before_exit(runtime, tmp_path, monkeypatch,
                                              interrupt_at, checkpoint_failure, capsys):
    scripted, _ = runtime
    monkeypatch.setattr(agent, "configure_model", lambda: None)
    monkeypatch.setattr(agent, "LOG_DIR", tmp_path / "logs")
    command = tree_command(tmp_path)
    managers, pids = [], []
    calls = []
    old_sigint = signal.getsignal(signal.SIGINT)

    def interrupt_input(_):
        manager = agent._session_background_manager("input-probe")
        managers.append(manager)
        manager.start(command)
        pids.extend(tree_pids(tmp_path))
        raise KeyboardInterrupt

    def model_request(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return response(block("tool_use", id="background", name="bash",
                                  input={"command": command, "run_in_background": True}))
        pids.extend(tree_pids(tmp_path))
        managers.extend(agent._BACKGROUND_MANAGERS.values())
        raise KeyboardInterrupt

    scripted.create = model_request
    original_checkpoint = agent.checkpoint
    def checkpoint(state, path, logger, reason):
        if checkpoint_failure and reason == "run.interrupted":
            # Cleanup has already run even when state persistence cannot complete.
            assert all(not worker.is_alive() for manager in managers for worker in manager.workers.values())
            raise agent.StateSaveError("injected interrupted checkpoint failure")
        original_checkpoint(state, path, logger, reason)
    monkeypatch.setattr(agent, "checkpoint", checkpoint)
    output = io.StringIO()
    try:
        code = agent.cli(interrupt_input if interrupt_at == "input" else lambda _: "start",
                         output, state_dir=tmp_path / "state")
        assert code == 0 and "Session interrupted." in output.getvalue()
        assert signal.getsignal(signal.SIGINT) == old_sigint
        assert len(calls) == (0 if interrupt_at == "input" else 2)
        assert len(pids) == 3
        eventually(lambda: not any(process_running(pid) for pid in pids))
        for manager in managers:
            assert all(not worker.is_alive() for worker in manager.workers.values())
            assert all(t.status != "running" for t in manager.list_tasks())
            with pytest.raises(bg.BackgroundError):
                manager.start("rejected")
        events = [json.loads(line) for path in (tmp_path / "logs").glob("*.jsonl")
                  for line in path.read_text(encoding="utf-8").splitlines()]
        assert any(e["event_type"] == "session.ended" and e["data"]["status"] == "interrupted" for e in events)
        if checkpoint_failure:
            assert "injected interrupted checkpoint failure" in capsys.readouterr().err
    finally:
        for manager in managers:
            manager.shutdown()
