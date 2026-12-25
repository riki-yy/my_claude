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
def store(tmp_path):
    return TaskStore(tmp_path / "session-a")


def create(store, title="first"):
    return store.create_task(title, "details")


def test_create_unique_and_restart(store):
    a, b = create(store), create(store)
    assert a.id != b.id and re.fullmatch(r"task_[0-9a-f]{8}", a.id)
    assert TaskStore(store.task_dir).get_task(a.id) == a
    payload = json.loads((store.task_dir / f"{a.id}.json").read_text(encoding="utf-8"))
    assert set(payload) == {"id", "subject", "description", "status", "owner", "blockedBy"}
    assert payload == asdict(a)


@pytest.mark.parametrize("task_id", ["../task_ffffffff", r"..\task_ffffffff", "task_ffffffff.json", "/task_ffffffff"])
def test_invalid_task_id_cannot_escape_bound_directory(store, task_id):
    with pytest.raises(TaskError, match="invalid task_id"):
        store.get_task(task_id)


def test_old_json_is_rejected_without_rewriting_it(store):
    task = create(store)
    path = store.task_dir / f"{task.id}.json"
    old = json.dumps({**asdict(task), "session_id": "session-a", "tool_use_id": "original"})
    path.write_text(old, encoding="utf-8")
    with pytest.raises(TaskError, match="invalid Task JSON fields"):
        store.get_task(task.id)
    assert path.read_text(encoding="utf-8") == old


def test_dependencies_state_machine_and_unlocking(store):
    a, b, c = [create(store, title) for title in ("db", "api", "tests")]
    store.update_task(b.id, [a.id, a.id])
    store.update_task(b.id, [a.id])
    store.update_task(c.id, [b.id])
    assert store.get_task(b.id).blockedBy == [a.id]
    assert not store.can_start(b.id)
    with pytest.raises(TaskError, match="blocked"):
        store.claim_task(b.id)
    with pytest.raises(TaskError):
        store.complete_task(a.id)
    store.claim_task(a.id, "worker")
    with pytest.raises(TaskError, match="owner"):
        store.complete_task(a.id, "other")
    task, unlocked = store.complete_task(a.id, "worker")
    assert task.status == "completed" and [t.id for t in unlocked] == [b.id]
    assert store.complete_task(a.id, "worker")[1] == []
    with pytest.raises(TaskError):
        store.claim_task(a.id)
    store.claim_task(b.id)
    with pytest.raises(TaskError):
        store.claim_task(b.id, "other")
    with pytest.raises(TaskError):
        store.update_task(b.id, [])
    assert [t.id for t in store.complete_task(b.id)[1]] == [c.id]


def test_invalid_dependencies_leave_file_unchanged(store):
    a, b = create(store), create(store, "second")
    other = create(TaskStore(store.task_dir.parent / "session-b"))
    for dependency in [a.id, "task_ffffffff", other.id, "../../outside"]:
        with pytest.raises(TaskError):
            store.update_task(a.id, [dependency])
        assert store.get_task(a.id).blockedBy == []
    store.update_task(b.id, [a.id])
    with pytest.raises(TaskError, match="cyclic"):
        store.update_task(a.id, [b.id])


def test_missing_dependency_prevents_claim(store):
    a, b = create(store), create(store, "second")
    store.update_task(b.id, [a.id])
    (store.task_dir / f"{a.id}.json").unlink()
    assert store.incomplete_dependencies(b.id) == [a.id]
    with pytest.raises(TaskError, match="blocked"):
        store.claim_task(b.id)


def test_id_collision_never_overwrites_existing_file(store, monkeypatch):
    a = create(store)
    import task_store
    ids = iter([a.id[5:] + "0" * 24, "f" * 32, "f" * 32, "e" * 32])
    monkeypatch.setattr(task_store.uuid, "uuid4", lambda: SimpleNamespace(hex=next(ids)))
    b = create(store, "second")
    assert a.id != b.id and store.get_task(a.id) == a


def test_failed_task_write_never_returns_success(store, monkeypatch):
    a = create(store)
    import task_store
    monkeypatch.setattr(task_store.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        store.claim_task(a.id)
    assert store.get_task(a.id) == a
    monkeypatch.setattr(task_store.os, "link", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        create(store, "second")
    assert store.list_tasks() == [a]
    assert not list(store.task_dir.glob("*.tmp"))


@pytest.mark.parametrize("field,value", [("subject", ""), ("description", None)])
def test_creation_validation(store, field, value):
    data = dict(subject="first", description="")
    data[field] = value
    with pytest.raises(TaskError):
        store.create_task(**data)


def test_six_handlers_and_model_cannot_supply_runtime_fields(store):
    token = task_tools.CONTEXT.set(store)
    try:
        data = json.loads(task_tools.run_create_task({"subject": "first"})[0])
        assert set(data) == {"id", "subject", "description", "status", "owner", "blockedBy"}
        assert json.loads(task_tools.run_list_tasks({})[0])[0]["id"] == data["id"]
        assert json.loads(task_tools.run_get_task({"task_id": data["id"]})[0]) == data
        assert json.loads(task_tools.run_claim_task({"task_id": data["id"]})[0])["status"] == "in_progress"
        assert json.loads(task_tools.run_complete_task({"task_id": data["id"]})[0])["status"] == "completed"
        for field in ["session_id", "tool_use_id", "task_dir"]:
            with pytest.raises(TaskError, match="unknown"):
                task_tools.run_create_task({"subject": "first", field: "forged"})
        assert len(task_tools.TOOLS) == len(task_tools.TOOL_HANDLERS) == 6
    finally:
        task_tools.CONTEXT.reset(token)
