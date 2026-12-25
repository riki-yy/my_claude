import pytest


@pytest.fixture(autouse=True)
def isolate_task_root(tmp_path, monkeypatch):
    import agent

    monkeypatch.setattr(agent, "TASKS_ROOT", tmp_path / "tasks")
    monkeypatch.setattr(agent, "_BACKGROUND_MANAGERS", {})
