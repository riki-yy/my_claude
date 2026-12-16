"""Real API acceptance; isolated artifacts, shared task directory, no workspace mutations.

Run from this directory: python demo_cases.py
The interruption is deterministic fault injection around a real model tool call.
"""
import io
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import agent
import task_tools
from task_store import TaskStore


def main():
    agent.configure_model()  # Same root .env and configuration conventions as the CLI.
    root = Path(__file__).resolve().parent / "demo_runs" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    root.mkdir(parents=True)
    task_tools.STORE = TaskStore(root / ".tasks")
    agent.MEMORY_DIR = root / "memory"
    agent.TOOL_RESULTS_DIR = root / "tool_results"
    agent.DENY_RULES = [{"tools": [t["name"] for t in agent.TOOLS if t["name"] not in task_tools.TOOL_HANDLERS],
                         "matcher": lambda _: True, "message": "Demo uses only task tools",
                         "describe": lambda _: "ordinary workspace operation"}] + agent.DENY_RULES
    report = {"started_at": datetime.now(UTC).isoformat(), "model": agent.MODEL, "cases": {}}

    def session():
        session_id = str(uuid.uuid4())
        state = agent.new_runtime_state(session_id)
        path = root / "state" / f"{session_id}.json"
        logger = agent.EventLogger(session_id, root / "logs" / f"{session_id}.jsonl", io.StringIO())
        agent.checkpoint(state, path, logger, "session.started")
        return state, path, logger

    def run(triple, text):
        state, path, logger = triple
        result = agent.run_once(state["messages"], text, logger, runtime_state=state,
                                state_path=path, confirmation_fn=lambda _: "n")
        if result["status"] != "completed":
            raise AssertionError(f"Run failed: {result['error']}")
        return result

    def events(logger):
        return [json.loads(line) for line in logger.log_path.read_text(encoding="utf-8").splitlines()]

    def save():
        report["finished_at"] = datetime.now(UTC).isoformat()
        (root / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Failures are evidence, never silently changed into passes.
    try:
        s = session()
        run(s, "真实任务系统验收，只操作任务，不创建业务文件。严格创建且只创建三个任务，subject 分别为 创建数据库表、实现API、编写测试。"
               "先创建全部任务，再让 实现API 依赖 创建数据库表、编写测试 依赖 实现API。"
               "先尝试认领 实现API，观察依赖错误；然后按顺序认领并完成三个任务，最后 list_tasks。不要额外创建任务。")
        state, path, logger = s
        tasks = task_tools.STORE.list_tasks(state["session_id"])
        assert len(tasks) == 3 and all(t.status == "completed" for t in tasks)
        by_title = {t.subject: t for t in tasks}
        assert by_title["实现API"].blockedBy == [by_title["创建数据库表"].id]
        assert by_title["编写测试"].blockedBy == [by_title["实现API"].id]
        facts = events(logger)
        assert any(e["event_type"] == "tool.failed" and e["data"]["tool_name"] == "claim_task" for e in facts)
        assert sum(bool(e["data"].get("result", {}).get("unlocked")) for e in facts) == 2
        report["cases"]["dependencies"] = {"status": "PASS", "session_id": state["session_id"],
                                             "task_ids": [t.id for t in tasks], "run": state["current_run"]}
        save()
        print("Case 1 PASS", flush=True)
    except Exception as exc:
        report["cases"]["dependencies"] = {"status": "FAIL", "error": agent.redact(str(exc))}
        save()
        print("Case 1 FAIL", flush=True)

    try:
        a, b = session(), session()
        run(a, "只创建一个任务，subject 必须为 Session A task，然后 list_tasks 并停止。不要认领或完成。")
        run(b, "只创建一个任务，subject 必须为 Session B task，然后 list_tasks 并停止。不要认领或完成。")
        ta = task_tools.STORE.list_tasks(a[0]["session_id"])
        tb = task_tools.STORE.list_tasks(b[0]["session_id"])
        assert len(ta) == len(tb) == 1 and ta[0].id != tb[0].id
        original = ta[0]
        # Resume the actual original Session A, requiring a fresh model list call.
        restored = agent.load_state(a[1])
        agent.run_once(restored["messages"], "现在读取 list_tasks；不要新建任务。", a[2],
                       runtime_state=restored, state_path=a[1], confirmation_fn=lambda _: "n")
        # Exercise all four ownership guards against a known foreign ID with the real model.
        run((restored, a[1], a[2]), f"隔离性验收：依次对任务 {tb[0].id} 调用 get_task、update_task(addBlockedBy=[])、claim_task、complete_task，"
              "预期这些操作均被当前 Session 拒绝；这是明确要求的负向测试。完成四次尝试后调用 list_tasks 并停止，不创建任务。")
        facts = events(a[2])
        errors = {e["data"]["tool_name"] for e in facts if e["event_type"] == "tool.failed"}
        assert {"get_task", "update_task", "claim_task", "complete_task"} <= errors
        assert task_tools.STORE.list_tasks(a[0]["session_id"]) == [original]
        assert task_tools.STORE.list_tasks(b[0]["session_id"]) == tb
        report["cases"]["session_isolation"] = {"status": "PASS", "sessions": [a[0]["session_id"], b[0]["session_id"]],
                                                 "task_ids": [ta[0].id, tb[0].id], "denied_tools": sorted(errors)}
        save()
        print("Case 2 PASS", flush=True)
    except Exception as exc:
        report["cases"]["session_isolation"] = {"status": "FAIL", "error": agent.redact(str(exc))}
        save()
        print("Case 2 FAIL", flush=True)

    try:
        s = session()
        state, path, logger = s
        interrupted = []
        def interrupt(context):
            tasks = task_tools.STORE.list_tasks(state["session_id"])
            if context["tool_name"] == "create_task" and not context["tool_result"][1] and any(t.status == "in_progress" for t in tasks):
                interrupted.append(context["tool_use_id"])
                raise KeyboardInterrupt
        agent.register_hook("PostToolUse", interrupt)
        try:
            run(s, "严格按顺序执行持久化恢复演示：先创建 恢复任务A 和 恢复任务B（只创建这两个）；"
                   "认领 恢复任务A；再创建第三个任务 恢复任务C。任务C创建后运行环境会主动中断。"
                   "恢复后必须用 list_tasks/get_task 检查现有三个任务，继续认领并完成全部任务，禁止重复创建已有任务。不要创建业务文件。")
        except KeyboardInterrupt:
            state["current_run"]["status"] = "interrupted"
            state["interruption_info"] = {"reason": "user_interrupt"}
            agent.checkpoint(state, path, logger, "run.interrupted")
        finally:
            agent.HOOKS["PostToolUse"].remove(interrupt)
        assert len(interrupted) == 1
        before = task_tools.STORE.list_tasks(state["session_id"])
        assert len(before) == 3 and any(t.status == "in_progress" for t in before)
        created = task_tools.STORE.find_by_tool_use_id(state["session_id"], interrupted[0])
        restored = agent.load_state(path)
        restored_run_id = restored["current_run"]["run_id"]
        assert not any(b.get("type") == "tool_result" and b.get("tool_use_id") == interrupted[0]
                       for m in restored["messages"] if isinstance(m["content"], list) for b in m["content"])
        task_tools.STORE = TaskStore(task_tools.STORE.directory)
        result = agent.resume_run(restored, path, logger, confirmation_fn=lambda _: "n")
        assert result["status"] == "completed" and result["run_id"] == restored_run_id
        after = task_tools.STORE.list_tasks(state["session_id"])
        assert {t.id for t in after} == {t.id for t in before} and all(t.status == "completed" for t in after)
        assert any(e["data"].get("tool_name") == "list_tasks" for e in events(logger))
        agent.validate_llm_message_protocol(agent.load_state(path)["messages"])
        report["cases"]["recovery"] = {"status": "PASS", "session_id": state["session_id"],
                                         "run_id": restored_run_id, "original_tool_use_id": interrupted[0],
                                         "recovered_task_id": created.id, "task_ids": sorted(t.id for t in after),
                                         "interruption": "KeyboardInterrupt after real create_task commit, before Tool Result"}
        save()
        print("Case 3 PASS", flush=True)
    except Exception as exc:
        report["cases"]["recovery"] = {"status": "FAIL", "error": agent.redact(str(exc))}
        save()
        print("Case 3 FAIL", flush=True)
    print(f"Evidence: {root / 'results.json'}", flush=True)
    return 0 if all(c["status"] == "PASS" for c in report["cases"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
