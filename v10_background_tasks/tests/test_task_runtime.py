import json
import pytest

import agent
from test_agent import block, response, runtime, isolate_hooks
from test_context_compact import summary_text
from task_store import TaskError, TaskStore


def test_agent_builds_dependency_graph_and_executes_six_tools(runtime):
    scripted, logger = runtime
    store = agent._session_task_store(logger.session_id)
    def replies():
        yield response(*[block("tool_use", id=f"create-{i}", name="create_task", input={"subject": title})
                         for i, title in enumerate(["db", "api", "tests"])])
        tasks = {t.subject: t.id for t in store.list_tasks()}
        yield response(block("tool_use", id="edge-1", name="update_task", input={"task_id": tasks["api"], "addBlockedBy": [tasks["db"]]}),
                       block("tool_use", id="edge-2", name="update_task", input={"task_id": tasks["tests"], "addBlockedBy": [tasks["api"]]}))
        yield response(block("tool_use", id="blocked", name="claim_task", input={"task_id": tasks["api"]}),
                       block("tool_use", id="claim", name="claim_task", input={"task_id": tasks["db"]}))
        yield response(block("tool_use", id="done", name="complete_task", input={"task_id": tasks["db"]}),
                       block("tool_use", id="list", name="list_tasks", input={}),
                       block("tool_use", id="get", name="get_task", input={"task_id": tasks["api"]}))
        yield response(block("text", text="done"))
    generator = replies()
    scripted.create = lambda **_: next(generator)
    messages = []
    assert agent.agent_loop(messages, logger, "run")["status"] == "completed"
    agent.validate_llm_message_protocol(messages)
    assert len(store.list_tasks()) == 3
    results = [b for m in messages if m["role"] == "user" for b in m["content"] if b["type"] == "tool_result"]
    assert next(b for b in results if b["tool_use_id"] == "blocked")["is_error"]
    assert len(json.loads(next(b for b in results if b["tool_use_id"] == "done")["content"])["unlocked"]) == 1
    events = [json.loads(line) for line in logger.log_path.read_text().splitlines()]
    assert any(e["data"].get("result", {}).get("task_status") == "completed" for e in events)


def test_six_tools_are_scoped_to_the_bound_store():
    a = agent._session_task_store("session-a")
    b = agent._session_task_store("session-b")
    foreign = b.create_task("foreign")
    foreign = b.claim_task(foreign.id)
    assert a.task_dir == agent.TASKS_ROOT / "session-a"
    assert b.task_dir == agent.TASKS_ROOT / "session-b"

    def execute(name, data):
        content, error, _ = agent._execute_tool(name, data, task_store=a)
        return content, error

    created = json.loads(execute("create_task", {"subject": "local"})[0])
    assert json.loads(execute("list_tasks", {})[0])[0]["id"] == created["id"]
    for name, extra in [
        ("get_task", {}), ("update_task", {"addBlockedBy": []}),
        ("claim_task", {}), ("complete_task", {}),
    ]:
        content, error = execute(name, {"task_id": foreign.id, **extra})
        assert error and "task not found" in content
    assert execute("update_task", {"task_id": created["id"], "addBlockedBy": [foreign.id]})[1]
    assert execute("create_task", {"subject": "forged", "session_id": "session-b"})[1]
    assert execute("list_tasks", {"task_dir": str(b.task_dir)})[1]
    assert b.list_tasks() == [foreign]
    assert [t.id for t in a.list_tasks()] == [created["id"]]


def test_unbound_store_does_not_fall_back_to_tasks_root():
    root_store = TaskStore(agent.TASKS_ROOT)
    root_store.create_task("stray root task")
    assert agent._execute_tool("list_tasks", {})[2] == "TASK_ERROR"
    assert agent._execute_tool("create_task", {"subject": "unbound"})[2] == "TASK_ERROR"
    store = agent._session_task_store("new-session")
    assert store.list_tasks() == []
    assert len(root_store.list_tasks()) == 1


@pytest.mark.parametrize("session_id", ["..", "../outside", r"a\b", "NUL"])
def test_runtime_rejects_unsafe_session_directories(session_id):
    with pytest.raises(TaskError, match="invalid session_id"):
        agent._session_task_store(session_id)


def test_compact_keeps_task_files_authoritative(runtime, monkeypatch, tmp_path):
    scripted, logger = runtime
    store = agent._session_task_store("session-1")
    task = store.create_task("task")
    messages = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "old answer"}]
    for i in range(4):
        messages.extend([{"role": "user", "content": f"request {i}"}, {"role": "assistant", "content": "answer"}])
    messages.append({"role": "user", "content": "continue"})
    state = agent.new_runtime_state("session-1")
    state["messages"] = messages
    scripted.responses[:] = [response(block("text", text=summary_text()))]
    monkeypatch.setattr(agent, "CONTEXT_TARGET_TOKENS", 100000)
    agent.prepare_context(messages, logger, "run", 1, state, tmp_path / "state.json", force_full=True)
    assert store.get_task(task.id) == task
    assert not any(task.id in json.dumps(c) for c in scripted.calls)


def test_resume_session_queries_only_its_tasks(runtime, tmp_path, monkeypatch):
    scripted, logger = runtime
    store_a = agent._session_task_store("session-1")
    store_b = agent._session_task_store("other")
    a = store_a.create_task("a")
    b = store_b.create_task("b")
    state = agent.new_runtime_state("session-1")
    state["current_run"] = {"run_id": "original-run", "status": "interrupted", "round": 1}
    state["messages"] = [{"role": "user", "content": "list tasks"}]
    scripted.responses[:] = [response(block("tool_use", id="list", name="list_tasks", input={})), response(block("text", text="done"))]
    monkeypatch.setattr(agent, "_memory_after_completed_run", lambda *args: None)
    path = tmp_path / "state.json"
    agent.save_state(state, path)
    restored = agent.load_state(path)
    assert agent.resume_run(restored, path, logger)["status"] == "completed"
    result = next(c for m in restored["messages"] if isinstance(m["content"], list) for c in m["content"] if agent._value(c, "type") == "tool_result")
    assert [t["id"] for t in json.loads(result["content"])] == [a.id]
    assert restored["session_id"] == "session-1"
    assert store_b.get_task(b.id) == b
    assert agent._session_task_store("new-session").list_tasks() == []
