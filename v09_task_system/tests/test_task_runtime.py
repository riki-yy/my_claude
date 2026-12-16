import copy
import json
import pytest

import agent
import task_tools
from test_agent import block, response, runtime, isolate_hooks
from test_context_compact import summary_text
from task_store import TaskStore


@pytest.fixture(autouse=True)
def task_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(task_tools, "STORE", TaskStore(tmp_path / ".tasks"))


def test_agent_builds_dependency_graph_and_executes_six_tools(runtime):
    scripted, logger = runtime
    def replies():
        yield response(*[block("tool_use", id=f"create-{i}", name="create_task", input={"subject": title})
                         for i, title in enumerate(["db", "api", "tests"])])
        tasks = {t.subject: t.id for t in task_tools.STORE.list_tasks("session-1")}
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
    assert len(task_tools.STORE.list_tasks("session-1")) == 3
    results = [b for m in messages if m["role"] == "user" for b in m["content"] if b["type"] == "tool_result"]
    assert next(b for b in results if b["tool_use_id"] == "blocked")["is_error"]
    assert len(json.loads(next(b for b in results if b["tool_use_id"] == "done")["content"])["unlocked"]) == 1
    events = [json.loads(line) for line in logger.log_path.read_text().splitlines()]
    assert any(e["data"].get("result", {}).get("task_status") == "completed" for e in events)


def test_runtime_conflict_and_metadata_cannot_be_forged():
    def execute(data, session="a"):
        return agent._execute_tool("create_task", data, session_id=session, tool_use_id="original")
    first = execute({"subject": "first"})
    assert execute({"subject": "first"}) == first
    assert execute({"subject": "changed"})[2] == "IDEMPOTENCY_CONFLICT"
    other = execute({"subject": "first"}, "b")
    assert json.loads(other[0])["id"] != json.loads(first[0])["id"]
    assert execute({"subject": "first", "session_id": "b"})[1]
    assert execute({"subject": "first", "tool_use_id": "forged"})[1]


def test_compact_keeps_task_files_authoritative(runtime, monkeypatch, tmp_path):
    scripted, logger = runtime
    task = task_tools.STORE.create_task("session-1", "original", "task")
    messages = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "old answer"}]
    for i in range(4):
        messages.extend([{"role": "user", "content": f"request {i}"}, {"role": "assistant", "content": "answer"}])
    messages.append({"role": "user", "content": "continue"})
    state = agent.new_runtime_state("session-1")
    state["messages"] = messages
    scripted.responses[:] = [response(block("text", text=summary_text()))]
    monkeypatch.setattr(agent, "CONTEXT_TARGET_TOKENS", 100000)
    agent.prepare_context(messages, logger, "run", 1, state, tmp_path / "state.json", force_full=True)
    assert task_tools.STORE.get_task("session-1", task.id) == task
    assert not any(task.id in json.dumps(c) for c in scripted.calls)


def test_resume_session_queries_only_its_tasks(runtime, tmp_path, monkeypatch):
    scripted, logger = runtime
    a = task_tools.STORE.create_task("session-1", "same", "a")
    b = task_tools.STORE.create_task("other", "same", "b")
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
    assert task_tools.STORE.get_task("other", b.id) == b
