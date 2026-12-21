"""Six task handlers; runtime metadata is never accepted from model inputs."""
import json
from contextvars import ContextVar
from dataclasses import asdict

from task_store import TaskError, TaskStore

CONTEXT: ContextVar[TaskStore | None] = ContextVar("task_tool_store", default=None)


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
    store = CONTEXT.get()
    if store is None:
        raise TaskError("a bound Session task store is required")
    return store


def result(task):
    return json.dumps(asdict(task), ensure_ascii=False), False, None


def run_create_task(data):
    store = inputs("create_task", data)
    return result(store.create_task(data["subject"], data.get("description", "")))


def run_update_task(data):
    store = inputs("update_task", data)
    return result(store.update_task(data["task_id"], data["addBlockedBy"]))


def run_list_tasks(data):
    store = inputs("list_tasks", data)
    tasks = [{"id": t.id, "subject": t.subject, "status": t.status, "owner": t.owner,
              "blockedBy": t.blockedBy, "incomplete_dependencies": store.incomplete_dependencies(t.id)}
             for t in store.list_tasks()]
    return json.dumps(tasks, ensure_ascii=False), False, None


def run_get_task(data):
    store = inputs("get_task", data)
    return result(store.get_task(data["task_id"]))


def run_claim_task(data):
    store = inputs("claim_task", data)
    return result(store.claim_task(data["task_id"], data.get("owner", "agent")))


def run_complete_task(data):
    store = inputs("complete_task", data)
    task, unlocked = store.complete_task(data["task_id"], data.get("owner", "agent"))
    return json.dumps({**asdict(task), "unlocked": [asdict(t) for t in unlocked]}, ensure_ascii=False), False, None


TOOL_HANDLERS = {"create_task": run_create_task, "update_task": run_update_task,
                 "list_tasks": run_list_tasks, "get_task": run_get_task,
                 "claim_task": run_claim_task, "complete_task": run_complete_task}
