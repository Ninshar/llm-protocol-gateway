from __future__ import annotations

import json
from pathlib import Path

import pytest

from project_memory import (
    MemoryAlreadyExistsError,
    MemoryNotFoundError,
    ProjectMemoryStore,
)


def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "project-memory.sqlite3"


def example(store: ProjectMemoryStore, project: Path):
    return store.write(
        project,
        "session_test_entry",
        {
            "title": "登录会话测试入口",
            "test_path": "tests/test_session.py",
            "run_command": "py -m pytest tests/test_session.py -q",
        },
        {
            "file": "docs/testing.md",
            "locator": "## 测试入口",
            "excerpt": "运行命令：py -m pytest tests/test_session.py -q",
        },
        kind="testing",
    )


def test_four_actions_and_revision_history(tmp_path: Path):
    project = tmp_path / "login_demo"
    project.mkdir()
    store = ProjectMemoryStore(db_path(tmp_path))
    created = example(store, project)
    assert created.revision == 1
    assert created.kind == "testing"
    assert created.sources[0]["file"] == "docs/testing.md"

    hits = store.find(project, "登录会话 测试 入口")
    assert [hit.key for hit in hits] == ["session_test_entry"]
    assert store.find(project, "不存在的关键词") == []
    assert store.find(project, "会话", kind="testing")[0].id == created.id

    with pytest.raises(MemoryAlreadyExistsError):
        example(store, project)

    updated = store.update(
        project,
        "session_test_entry",
        value={
            "title": "登录会话测试入口",
            "test_path": "tests/auth/test_session.py",
            "run_command": "py -m pytest tests/auth/test_session.py -q",
        },
        sources=[
            {"file": "docs/testing.md", "locator": "## 测试入口"},
            {"file": "tests/auth/test_session.py", "locator": "登录会话回归用例"},
        ],
        reason="test moved to tests/auth",
    )
    assert updated.revision == 2
    assert updated.created_at == created.created_at
    assert updated.id == created.id
    assert "tests/auth/test_session.py" in updated.value["test_path"]
    history = store.history(project, "session_test_entry")
    assert [item["action"] for item in history] == ["write", "update"]
    assert history[0]["snapshot"]["value"]["test_path"] == "tests/test_session.py"
    assert history[1]["snapshot"]["value"]["test_path"] == "tests/auth/test_session.py"

    deleted = store.delete(project, "session_test_entry")
    assert deleted.revision == 2
    with pytest.raises(MemoryNotFoundError):
        store.read(project, "session_test_entry")
    assert [item["action"] for item in store.history(project, "session_test_entry")][-1] == "delete"


def test_persists_across_new_store_instances(tmp_path: Path):
    project = tmp_path / "login_demo"
    project.mkdir()
    first_session = ProjectMemoryStore(db_path(tmp_path))
    created = example(first_session, project)
    del first_session

    second_session = ProjectMemoryStore(db_path(tmp_path))
    found = second_session.find(project, "会话 测试")
    assert len(found) == 1
    assert found[0].id == created.id
    assert found[0].value["run_command"].endswith("tests/test_session.py -q")


def test_project_isolation(tmp_path: Path):
    project_a = tmp_path / "login_demo"
    project_b = tmp_path / "another_project"
    project_a.mkdir()
    project_b.mkdir()
    store = ProjectMemoryStore(db_path(tmp_path))
    example(store, project_a)

    assert len(store.find(project_a, "会话")) == 1
    assert store.find(project_b, "会话") == []
    assert store.count(project_b) == 0
    with pytest.raises(MemoryNotFoundError):
        store.read(project_b, "session_test_entry")


def test_sources_are_mandatory_and_values_must_serialize(tmp_path: Path):
    project = tmp_path / "login_demo"
    project.mkdir()
    store = ProjectMemoryStore(db_path(tmp_path))
    with pytest.raises(ValueError):
        store.write(project, "k", {"x": 1}, [])
    with pytest.raises(ValueError):
        store.write(project, "k", {"x": 1}, {"file": "docs/a.md"})
    with pytest.raises(TypeError):
        store.write(project, "k", {"x": object()}, {"file": "docs/a.md", "locator": "L1"})


def test_cli_emits_machine_readable_json(tmp_path: Path):
    import subprocess
    import sys

    chapter = Path(__file__).resolve().parents[1]
    project = tmp_path / "login_demo"
    project.mkdir()
    db = tmp_path / "memory.sqlite3"
    env = {
        "PYTHONPATH": str(chapter),
        "PATH": __import__("os").environ.get("PATH", ""),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "project_memory.cli",
            "--db",
            str(db),
            "--project",
            str(project),
            "write",
            "--key",
            "session_test_entry",
            "--kind",
            "testing",
            "--value",
            json.dumps({"test_path": "tests/test_session.py"}),
            "--source",
            json.dumps({"file": "docs/testing.md", "locator": "测试入口"}),
        ],
        cwd=chapter,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["db_path"] == str(db.resolve())
    assert payload["record"]["revision"] == 1
