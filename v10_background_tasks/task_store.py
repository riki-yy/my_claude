"""Session-scoped task files. Single sequential runtime; no execution journal."""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, fields
from pathlib import Path


class TaskError(ValueError):
    pass


@dataclass
class Task:
    id: str
    subject: str
    description: str
    status: str
    owner: str | None
    blockedBy: list[str]


def nonempty(value, name):
    if not isinstance(value, str) or not value.strip():
        raise TaskError(f"{name} must be a non-empty string")
    return value


class TaskStore:
    def __init__(self, task_dir: Path):
        self.task_dir = Path(task_dir).resolve()
        self.task_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id):
        if not isinstance(task_id, str) or not re.fullmatch(r"task_[0-9a-f]{8}", task_id):
            raise TaskError("invalid task_id")
        return self.task_dir / f"{task_id}.json"

    def _validate(self, value):
        if not isinstance(value, dict) or set(value) != {f.name for f in fields(Task)}:
            raise TaskError("invalid Task JSON fields")
        self._path(value["id"])
        nonempty(value["subject"], "subject")
        if not isinstance(value["description"], str):
            raise TaskError("description must be a string")
        if value["status"] not in ("pending", "in_progress", "completed"):
            raise TaskError("invalid task status")
        if value["status"] == "pending":
            if value["owner"] is not None:
                raise TaskError("pending task must have no owner")
        else:
            nonempty(value["owner"], "owner")
        deps = value["blockedBy"]
        if not isinstance(deps, list):
            raise TaskError("blockedBy must be an array")
        for dependency in deps:
            self._path(dependency)
        if len(deps) != len(set(deps)) or value["id"] in deps:
            raise TaskError("invalid duplicate or self dependency")
        return Task(**value)

    def _read(self, path):
        if path.resolve() != path or path.is_symlink():
            raise TaskError("task file must stay within the bound task directory")
        try:
            task = self._validate(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError as exc:
            raise TaskError(f"task not found: {path.stem}") from exc
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise TaskError(f"cannot read task {path.name}: {exc}") from exc
        if path.name != f"{task.id}.json":
            raise TaskError("task filename and id differ")
        return task

    def get_task(self, task_id):
        return self._read(self._path(task_id))

    def list_tasks(self):
        return [self._read(path) for path in sorted(self.task_dir.glob("task_*.json"))]

    def _write(self, task, *, create=False):
        self._validate(asdict(task))
        destination = self._path(task.id)
        temporary = self.task_dir / f".{task.id}.{uuid.uuid4().hex}.tmp"
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                json.dump(asdict(task), handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            if create:
                # Exclusive, atomic publication of a fully written file. link refuses
                # an existing destination, unlike replace; no partial final JSON.
                os.link(temporary, destination)
            else:
                os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    def create_task(self, subject, description=""):
        nonempty(subject, "subject")
        if not isinstance(description, str):
            raise TaskError("description must be a string")
        while True:
            task = Task("task_" + uuid.uuid4().hex[:8], subject, description,
                        "pending", None, [])
            try:
                self._write(task, create=True)
                return task
            except FileExistsError:
                continue

    def incomplete_dependencies(self, task_id):
        task = self.get_task(task_id)
        incomplete = []
        for dependency in task.blockedBy:
            try:
                if self.get_task(dependency).status == "completed":
                    continue
            except TaskError:
                pass
            incomplete.append(dependency)
        return incomplete

    def can_start(self, task_id):
        return not self.incomplete_dependencies(task_id)

    def update_task(self, task_id, addBlockedBy):
        task = self.get_task(task_id)
        if task.status != "pending" or task.owner is not None:
            raise TaskError("dependencies require a pending, unclaimed task")
        if not isinstance(addBlockedBy, list):
            raise TaskError("addBlockedBy must be an array")
        for dependency in addBlockedBy:
            self.get_task(dependency)
        proposed = list(dict.fromkeys(task.blockedBy + addBlockedBy))
        def visit(node, visiting, visited):
            if node in visiting:
                raise TaskError("cyclic or self dependency")
            if node in visited:
                return
            visiting.add(node)
            dependencies = proposed if node == task.id else self.get_task(node).blockedBy
            for dependency in dependencies:
                visit(dependency, visiting, visited)
            visiting.remove(node)
            visited.add(node)
        visit(task.id, set(), set())
        task.blockedBy = proposed
        self._write(task)
        return task

    def claim_task(self, task_id, owner="agent"):
        nonempty(owner, "owner")
        task = self.get_task(task_id)
        if task.status != "pending" or task.owner is not None:
            raise TaskError("task is not pending and unclaimed")
        dependencies = self.incomplete_dependencies(task_id)
        if dependencies:
            raise TaskError(f"blocked by {dependencies}")
        task.status, task.owner = "in_progress", owner
        self._write(task)
        return task

    def complete_task(self, task_id, owner="agent"):
        nonempty(owner, "owner")
        task = self.get_task(task_id)
        if task.owner != owner:
            raise TaskError("owner does not match")
        if task.status == "completed":
            return task, []
        if task.status != "in_progress":
            raise TaskError("task must be claimed before completion")
        tasks = self.list_tasks()
        ready = {t.id for t in tasks if t.status == "pending" and self.can_start(t.id)}
        task.status = "completed"
        self._write(task)
        unlocked = [t for t in tasks if t.status == "pending" and task.id in t.blockedBy
                    and t.id not in ready and self.can_start(t.id)]
        return task, unlocked
