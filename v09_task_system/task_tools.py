"""Six task handlers; runtime metadata is never accepted from model inputs."""
import json
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path

from task_store import TaskError, TaskStore

STORE = TaskStore(Path(__file__).resolve().parent / ".tasks")
CONTEXT = ContextVar("task_tool_context", default=(None, None))


def schema(name, description, properties, required):
    return {"name": name, "description": description, "input_schema": {
        "type": "object", "properties": properties, "required": required,
        "additionalProperties": False}}


STRING = {"type": "string", "minLength": 1}
TOOLS = [
    schema("create_task", "Persist a task; create all tasks before adding dependencies.",
           {"subject": STRING, "description": {"type": "string"}}, ["subject"]),
    schema("update_task", "Add dependencies to a pending unclaimed task.",
           {"task_id": STRING, "addBlockedBy": {"type": "array", "items": STRING}}, ["task_id", "addBlockedBy"]),
    schema("list_tasks", "Read current Session task summaries from disk.", {}, []),
    schema("get_task", "Read the full task in the current Session.", {"task_id": STRING}, ["task_id"]),
    schema("claim_task", "Claim an unblocked pending task.", {"task_id": STRING, "owner": STRING}, ["task_id"]),
    schema("complete_task", "Complete a task you own; return newly unlocked tasks.",
           {"task_id": STRING, "owner": STRING}, ["task_id"]),
]


def inputs(name, data):
    definition = next(t["input_schema"] for t in TOOLS if t["name"] == name)
    if not isinstance(data, dict) or not set(definition["required"]) <= set(data) or not set(data) <= set(definition["properties"]):
        raise TaskError("INVALID_TOOL_INPUT: missing or unknown fields")
    session_id, _ = CONTEXT.get()
    if not session_id:
        raise TaskError("runtime Session context is required")
    return session_id


def result(task):
    return json.dumps(asdict(task), ensure_ascii=False), False, None


def run_create_task(data):
    session = inputs("create_task", data)
    return result(STORE.create_task(session, CONTEXT.get()[1], data["subject"], data.get("description", "")))


def run_update_task(data):
    session = inputs("update_task", data)
    return result(STORE.update_task(session, data["task_id"], data["addBlockedBy"]))


def run_list_tasks(data):
    session = inputs("list_tasks", data)
    tasks = [{"id": t.id, "subject": t.subject, "status": t.status, "owner": t.owner,
              "blockedBy": t.blockedBy, "incomplete_dependencies": STORE.incomplete_dependencies(session, t.id)}
             for t in STORE.list_tasks(session)]
    return json.dumps(tasks, ensure_ascii=False), False, None


def run_get_task(data):
    session = inputs("get_task", data)
    return result(STORE.get_task(session, data["task_id"]))


def run_claim_task(data):
    session = inputs("claim_task", data)
    return result(STORE.claim_task(session, data["task_id"], data.get("owner", "agent")))


def run_complete_task(data):
    session = inputs("complete_task", data)
    task, unlocked = STORE.complete_task(session, data["task_id"], data.get("owner", "agent"))
    return json.dumps({**asdict(task), "unlocked": [asdict(t) for t in unlocked]}, ensure_ascii=False), False, None


TOOL_HANDLERS = {"create_task": run_create_task, "update_task": run_update_task,
                 "list_tasks": run_list_tasks, "get_task": run_get_task,
                 "claim_task": run_claim_task, "complete_task": run_complete_task}
