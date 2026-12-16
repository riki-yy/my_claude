import json
import re
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from task_store import TaskError, TaskStore
import task_tools


@pytest.fixture
def store(tmp_path, monkeypatch):
    value = TaskStore(tmp_path / ".tasks")
    monkeypatch.setattr(task_tools, "STORE", value)
    return value


def create(store, title="first", session="a", key="use-1"):
    return store.create_task(session, key, title, "details")


def test_create_unique_and_restart(store):
    a, b = create(store), create(store, "second", key="use-2")
    assert a.id != b.id and re.fullmatch(r"task_[0-9a-f]{8}", a.id)
    assert TaskStore(store.directory).get_task("a", a.id) == a
    assert json.loads((store.directory / f"{a.id}.json").read_text()) == asdict(a)


def test_same_creation_returns_original_even_after_claim_and_restart(store):
    a = create(store)
    store.claim_task("a", a.id)
    retried = create(TaskStore(store.directory))
    assert retried.id == a.id and retried.status == "in_progress"
    assert len(list(store.directory.glob("task_*.json"))) == 1


def test_same_tool_id_different_sessions_are_independent(store):
    a, b = create(store), create(store, session="b")
    assert a.id != b.id
    assert [t.id for t in store.list_tasks("a")] == [a.id]
    assert [t.id for t in store.list_tasks("b")] == [b.id]


@pytest.mark.parametrize("subject,description", [("changed", "details"), ("first", "changed")])
def test_creation_conflict_is_explicit_and_does_not_mutate(store, subject, description):
    a = create(store)
    with pytest.raises(TaskError, match="IDEMPOTENCY_CONFLICT"):
        store.create_task("a", "use-1", subject, description)
    assert store.list_tasks("a") == [a]


@pytest.mark.parametrize("operation", ["get_task", "update_task", "claim_task", "complete_task"])
def test_cross_session_access_is_rejected(store, operation):
    a = create(store)
    args = ([],) if operation == "update_task" else ()
    with pytest.raises(TaskError, match="Session"):
        getattr(store, operation)("b", a.id, *args)
    assert store.get_task("a", a.id) == a


def test_dependencies_state_machine_and_unlocking(store):
    a, b, c = [create(store, title, key=title) for title in ("db", "api", "tests")]
    store.update_task("a", b.id, [a.id, a.id])
    store.update_task("a", b.id, [a.id])
    store.update_task("a", c.id, [b.id])
    assert store.get_task("a", b.id).blockedBy == [a.id]
    assert not store.can_start("a", b.id)
    with pytest.raises(TaskError, match="blocked"):
        store.claim_task("a", b.id)
    with pytest.raises(TaskError):
        store.complete_task("a", a.id)
    store.claim_task("a", a.id, "worker")
    with pytest.raises(TaskError, match="owner"):
        store.complete_task("a", a.id, "other")
    task, unlocked = store.complete_task("a", a.id, "worker")
    assert task.status == "completed" and [t.id for t in unlocked] == [b.id]
    assert store.complete_task("a", a.id, "worker")[1] == []
    with pytest.raises(TaskError):
        store.claim_task("a", a.id)
    store.claim_task("a", b.id)
    with pytest.raises(TaskError):
        store.claim_task("a", b.id, "other")
    with pytest.raises(TaskError):
        store.update_task("a", b.id, [])
    assert [t.id for t in store.complete_task("a", b.id)[1]] == [c.id]


def test_invalid_dependencies_leave_file_unchanged(store):
    a, b = create(store), create(store, "second", key="use-2")
    other = create(store, session="b")
    for dependency in [a.id, "task_ffffffff", other.id, "../../outside"]:
        with pytest.raises(TaskError):
            store.update_task("a", a.id, [dependency])
        assert store.get_task("a", a.id).blockedBy == []
    store.update_task("a", b.id, [a.id])
    with pytest.raises(TaskError, match="cyclic"):
        store.update_task("a", a.id, [b.id])


def test_missing_dependency_prevents_claim(store):
    a, b = create(store), create(store, "second", key="use-2")
    store.update_task("a", b.id, [a.id])
    (store.directory / f"{a.id}.json").unlink()
    assert store.incomplete_dependencies("a", b.id) == [a.id]
    with pytest.raises(TaskError, match="blocked"):
        store.claim_task("a", b.id)


def test_id_collision_never_overwrites_existing_file(store, monkeypatch):
    a = create(store)
    import task_store
    ids = iter([a.id[5:] + "0" * 24, "f" * 32, "f" * 32, "e" * 32])
    monkeypatch.setattr(task_store.uuid, "uuid4", lambda: SimpleNamespace(hex=next(ids)))
    b = create(store, "second", key="use-2")
    assert a.id != b.id and store.get_task("a", a.id) == a


def test_failed_task_write_never_returns_success(store, monkeypatch):
    a = create(store)
    import task_store
    monkeypatch.setattr(task_store.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        store.claim_task("a", a.id)
    assert store.get_task("a", a.id) == a
    monkeypatch.setattr(task_store.os, "link", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        create(store, "second", key="use-2")
    assert store.list_tasks("a") == [a]
    assert not list(store.directory.glob("*.tmp"))


@pytest.mark.parametrize("field,value", [("subject", ""), ("description", None), ("tool_use_id", ""), ("session_id", "")])
def test_creation_validation(store, field, value):
    data = dict(session_id="a", tool_use_id="u", subject="first", description="")
    data[field] = value
    with pytest.raises(TaskError):
        store.create_task(**data)


def test_six_handlers_and_model_cannot_supply_runtime_fields(store):
    token = task_tools.CONTEXT.set(("a", "original-use"))
    try:
        data = json.loads(task_tools.run_create_task({"subject": "first"})[0])
        assert data["session_id"] == "a" and data["tool_use_id"] == "original-use"
        assert json.loads(task_tools.run_list_tasks({})[0])[0]["id"] == data["id"]
        assert json.loads(task_tools.run_get_task({"task_id": data["id"]})[0]) == data
        assert json.loads(task_tools.run_claim_task({"task_id": data["id"]})[0])["status"] == "in_progress"
        assert json.loads(task_tools.run_complete_task({"task_id": data["id"]})[0])["status"] == "completed"
        for field in ["session_id", "tool_use_id"]:
            with pytest.raises(TaskError, match="unknown"):
                task_tools.run_create_task({"subject": "first", field: "forged"})
        assert len(task_tools.TOOLS) == len(task_tools.TOOL_HANDLERS) == 6
    finally:
        task_tools.CONTEXT.reset(token)
