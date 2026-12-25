"""Real configured API + real commands, isolated under demo_runs/."""
import copy
import io
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import agent


def main():
    root = Path(__file__).resolve().parent / "demo_runs" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    report = {"started_at": datetime.now(UTC).isoformat(), "cases": {},
              "scope": "Real model and Bash runtime; memory extraction disabled for this focused demo."}
    manager = None

    def record():
        (root / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        agent.configure_model()
        agent.client = agent.client.with_options(max_retries=0, timeout=45)
        agent.MAX_RETRIES = 0
        report["model"] = agent.MODEL
        agent.WORKSPACE_ROOT = workspace
        agent.TASKS_ROOT = root / "tasks"
        agent.MEMORY_DIR = root / "memory"
        agent.TOOL_RESULTS_DIR = root / "tool_results"
        agent._memory_after_completed_run = lambda *args: None
        sync = f'"{sys.executable}" -c "print(\'V10_SYNC_OK\')"'
        background = f'"{sys.executable}" background_probe.py'
        fail = f'"{sys.executable}" -c "import sys; print(\'V10_FAILURE_OUTPUT\'); sys.exit(7)"'
        (workspace / "note.txt").write_text("V10_MAIN_THREAD_OK", encoding="utf-8")
        (workspace / "background_probe.py").write_text(
            "import pathlib, time\n"
            "deadline = time.monotonic() + 90\n"
            "while not pathlib.Path('release').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(.01)\n"
            "print('<result>&V10_BG_OK')\n", encoding="utf-8")
        allowed = {sync, background, fail}
        agent.DENY_RULES = [{
            "tools": [tool["name"] for tool in agent.TOOLS],
            "matcher": lambda data: not (data.get("command") in allowed or data == {"path": "note.txt"}),
            "message": "Demo allows only three fixed probe commands and reading note.txt",
            "describe": lambda _: "fixed demo operation",
        }] + agent.DENY_RULES
        session_id = f"bgdemo_{uuid.uuid4().hex}"
        state = agent.new_runtime_state(session_id)
        path = root / "state.json"
        logger = agent.EventLogger(session_id, root / "events.jsonl", io.StringIO())
        manager = agent._session_background_manager(session_id)

        def run(prompt):
            started = time.monotonic()
            result = agent.run_once(state["messages"], prompt, logger, runtime_state=state,
                                    state_path=path, confirmation_fn=lambda _: "n")
            assert result["status"] == "completed", result
            return {"status": result["status"], "rounds": result["rounds"],
                    "seconds": round(time.monotonic() - started, 3), "final_text": result["final_text"]}

        def results():
            return [block for message in agent._jsonable(state["messages"])
                    if isinstance(message["content"], list) for block in message["content"]
                    if block.get("type") == "tool_result"]

        def wait(task_id):
            deadline = time.monotonic() + 15
            while manager.get_status(task_id) == "running":
                assert time.monotonic() < deadline, "probe did not finish"
                time.sleep(.01)
            return manager.get_result(task_id)

        report["cases"]["sync"] = run(
            f"Call bash with this exact command, run_in_background=false: {sync}\n"
            "Then report its actual output briefly and finish. Do not call other tools.")
        assert any("exit_code=0\nV10_SYNC_OK" in b["content"] for b in results())
        assert manager.list_tasks() == []
        record()

        report["cases"]["background_turn"] = run(
            f"Call bash with this exact command and run_in_background=true: {background}\n"
            "Omit timeout_seconds. Then read_file note.txt and report the file's content plus the bg_id. "
            "Finish the turn immediately. The command waits for an external release; do not wait or poll.")
        task, = manager.list_tasks()
        assert task.status == "running", task
        assert any(b["content"] == "V10_MAIN_THREAD_OK" for b in results())
        placeholder = next(copy.deepcopy(b) for b in results() if task.bg_id in b["content"])
        assert placeholder["content"] == f"[Background task {task.bg_id} started]"
        assert not placeholder.get("is_error", False)
        before = agent._jsonable(state["messages"])
        (workspace / "release").touch()
        completed = wait(task.bg_id)
        assert completed.status == "completed" and completed.exit_code == 0
        assert agent._jsonable(state["messages"]) == before
        report["cases"]["background_turn"].update(bg_id=task.bg_id, running_at_turn_end=True,
                                                  messages_unchanged_on_completion=True)
        record()

        report["cases"]["next_turn_notification"] = run(
            "Inspect the task_notification in this context. Report the bg_id, actual output and exit code. "
            "Do not call tools. Do not start or repeat any command.")
        notifications = [m for m in state["messages"] if isinstance(m["content"], str)
                         and m["content"].startswith("<task_notification>")]
        assert len(notifications) == 1 and "&lt;result&gt;&amp;V10_BG_OK" in notifications[0]["content"]
        assert placeholder in results() and manager.collect() == []
        agent.validate_llm_message_protocol(state["messages"])
        agent.validate_llm_message_protocol(agent.load_state(path)["messages"])
        record()

        report["cases"]["failed_background"] = run(
            f"Call bash exactly once with run_in_background=true and command: {fail}\n"
            "Do not repeat it; finish the turn. If a task_notification is present report it briefly.")
        failures = [t for t in manager.list_tasks() if t.command == fail]
        assert len(failures) == 1
        failure = wait(failures[0].bg_id)
        assert failure.status == "failed" and failure.exit_code == 7 and "V10_FAILURE_OUTPUT" in failure.output
        report["cases"]["failed_notification"] = run(
            "Read the task_notification for the failed background command. Report its bg_id, "
            "failure output, and exit code. Do not call tools or retry commands.")
        assert any(failure.bg_id in m["content"] and "Exit code: 7" in m["content"]
                   for m in state["messages"] if isinstance(m["content"], str))
        report["passed"] = True
    except Exception as exc:
        report["passed"] = False
        report["error"] = agent.redact(f"{type(exc).__name__}: {exc}")
    finally:
        (workspace / "release").touch()
        if manager:
            # Demo cleanup only, after all turns; runtime never waits at turn end.
            deadline = time.monotonic() + 5
            while any(t.status == "running" for t in manager.list_tasks()) and time.monotonic() < deadline:
                time.sleep(.01)
        report["finished_at"] = datetime.now(UTC).isoformat()
        record()
    print(json.dumps({"report": str(root / "results.json"), **report}, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
