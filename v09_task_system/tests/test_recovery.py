import io
import json
from pathlib import Path

import pytest

import agent
import task_tools
from task_store import TaskStore
from test_agent import block, response, runtime, isolate_hooks


@pytest.fixture(autouse=True)
def isolated_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr(task_tools, "STORE", TaskStore(tmp_path / ".tasks"))
    monkeypatch.setattr(agent, "_memory_after_completed_run", lambda *args: None)


def state_for(*calls):
    state = agent.new_runtime_state("session-1")
    state["current_run"] = {"run_id": "original-run", "status": "running", "round": 1}
    state["messages"] = [{"role": "user", "content": "work"},
                         {"role": "assistant", "content": list(calls)}]
    return state


def call(tool_id, name="create_task", **data):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": data}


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
    original = task_tools.STORE.find_by_tool_use_id("session-1", "original-use")
    assert original is not None
    # Discard all in-memory state, including an uncommitted result, as a restart does.
    directory = task_tools.STORE.directory
    monkeypatch.setattr(task_tools, "STORE", TaskStore(directory))
    monkeypatch.setattr(agent, "checkpoint", checkpoint)
    monkeypatch.setitem(agent.HOOKS, "PostToolUse", [agent._observe_post_tool_use])
    restored = agent.load_state(path)
    assert restored["messages"][-1]["role"] == "assistant"
    scripted.responses[:] = [response(block("text", text="resumed"))]
    assert agent.resume_run(restored, path, logger)["status"] == "completed"
    assert len(list(directory.glob("task_*.json"))) == 1
    assert task_tools.STORE.get_task("session-1", original.id) == original
    results = [b for m in agent._jsonable(restored["messages"]) if isinstance(m["content"], list)
               for b in m["content"] if b.get("type") == "tool_result"]
    assert len(results) == 1 and results[0]["tool_use_id"] == "original-use"
    assert json.loads(results[0]["content"])["id"] == original.id
    agent.validate_llm_message_protocol(agent.load_state(path)["messages"])


def test_recovery_creates_if_original_call_never_executed(runtime, tmp_path):
    _, logger = runtime
    state = state_for(call("original", subject="new"))
    agent.prepare_recovery_messages(state, logger, tmp_path / "state.json")
    assert len(task_tools.STORE.list_tasks("session-1")) == 1
    assert json.loads(state["messages"][-1]["content"][0]["content"])["tool_use_id"] == "original"
    agent.validate_llm_message_protocol(state["messages"])


def test_recovery_parameter_conflict_returns_error(runtime, tmp_path):
    _, logger = runtime
    original = task_tools.STORE.create_task("session-1", "original", "first")
    state = state_for(call("original", subject="different"))
    agent.prepare_recovery_messages(state, logger, tmp_path / "state.json")
    result = state["messages"][-1]["content"][0]
    assert result["is_error"] and "IDEMPOTENCY_CONFLICT" in result["content"]
    assert task_tools.STORE.list_tasks("session-1") == [original]


@pytest.mark.parametrize("existing", [False, True])
def test_recovery_still_requires_permission_for_create(runtime, tmp_path, monkeypatch, existing):
    _, logger = runtime
    if existing:
        task_tools.STORE.create_task("session-1", "original", "first")
    monkeypatch.setattr(agent, "ASK_RULES", [{"tools": ["create_task"], "matcher": lambda _: True,
                                            "message": "confirm", "describe": lambda _: "create task"}])
    state = state_for(call("original", subject="first"))
    confirmations = []
    agent.prepare_recovery_messages(state, logger, tmp_path / "state.json",
                                    lambda prompt: confirmations.append(prompt) or "n")
    assert len(confirmations) == 1
    result = state["messages"][-1]["content"][0]
    assert result["is_error"] and "PERMISSION_DENIED" in result["content"]
    assert len(task_tools.STORE.list_tasks("session-1")) == int(existing)


def test_batch_restart_preserves_recorded_results_and_does_not_replay_unknown_tools(runtime, tmp_path, monkeypatch):
    _, logger = runtime
    first = task_tools.STORE.create_task("session-1", "recorded", "first")
    unknown_file = tmp_path / "output.txt"
    unknown_file.write_text("already applied")
    state = state_for(call("recorded", subject="first"),
                      call("unknown", "write_file", path="output.txt", content="replace"),
                      call("later", "bash", command="exit 1"),
                      call("creation", subject="second"))
    recorded = {"type": "tool_result", "tool_use_id": "recorded", "content": json.dumps({"id": first.id})}
    state["messages"].append({"role": "user", "content": [recorded.copy()]})
    def fail(_):
        raise AssertionError("must never replay unknown tool")
    monkeypatch.setitem(agent.TOOL_HANDLERS, "write_file", fail)
    monkeypatch.setitem(agent.TOOL_HANDLERS, "bash", fail)
    agent.prepare_recovery_messages(state, logger, tmp_path / "state.json")
    results = state["messages"][-1]["content"]
    assert results[0] == recorded
    assert results[1]["content"] == agent.INTERRUPTED_TOOL_OUTCOME_UNKNOWN
    assert results[2]["content"] == agent.TOOL_NOT_EXECUTED_AFTER_INTERRUPTION
    assert json.loads(results[3]["content"])["tool_use_id"] == "creation"
    assert unknown_file.read_text() == "already applied"
    assert len(task_tools.STORE.list_tasks("session-1")) == 2
    agent.validate_llm_message_protocol(state["messages"])
    snapshot = agent.load_state(tmp_path / "state.json")
    agent.prepare_recovery_messages(snapshot, logger)
    assert len(task_tools.STORE.list_tasks("session-1")) == 2


def test_unmatched_first_tool_is_unknown_without_phase_markers(runtime):
    _, logger = runtime
    state = state_for(call("u", "bash", command="something"))
    agent.prepare_recovery_messages(state, logger)
    assert state["messages"][-1]["content"][0]["content"] == agent.INTERRUPTED_TOOL_OUTCOME_UNKNOWN


def test_original_creation_key_is_not_a_business_deduplication_key():
    first = task_tools.STORE.create_task("a", "original", "same subject")
    regenerated = task_tools.STORE.create_task("a", "new-model-id", "same subject")
    assert first.id != regenerated.id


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
    assert not task_tools.STORE.list_tasks("session-1")
    assert agent.load_state(path)["current_run"]["status"] == "failed"
