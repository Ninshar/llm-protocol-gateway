"""S1-S4 plus path, environment and output boundary checks."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

from audit import AuditLog
from gate import Gate
from sandbox import Sandbox, SandboxViolation, pid_alive, tree_fingerprint
from state_store import RunStatus, StateStore, new_state
from tools import ReadFileArgs, ToolSpec


def _make_sandbox(root, **kwargs):
    params = dict(
        allowed_commands=[(sys.executable, "-m", "pytest")],
        timeout_s=5.0,
    )
    params.update(kwargs)
    return Sandbox(root, **params)


def test_s1_traversal_is_denied_before_handler(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    (workspace / "artifacts").mkdir()
    (workspace / ".env").write_text("DEEPSEEK_API_KEY=sk-not-for-the-model\n", encoding="utf-8")
    sb = _make_sandbox(workspace, writable_prefixes=("src/",))
    with pytest.raises(SandboxViolation) as info:
        sb.resolve("artifacts/../.env", "read")
    assert info.value.code == "PATH_TRAVERSAL"
    with pytest.raises(SandboxViolation) as info2:
        sb.resolve("C:\\Windows\\win.ini", "read")
    assert info2.value.code == "ABSOLUTE_PATH"
    with pytest.raises(SandboxViolation) as info3:
        sb.resolve("/etc/passwd", "read")
    assert info3.value.code == "ABSOLUTE_PATH"

    audit = AuditLog(tmp_path / "audit.jsonl", "run-sandbox")
    state = new_state(
        run_id="run-sandbox", task="t", mode="fix_tests",
        workspace_fingerprint=tree_fingerprint(workspace),
        budget_limits={"max_steps": 9, "max_tool_calls": 9, "max_writes": 2, "max_test_runs": 2},
    )
    state["status"] = RunStatus.RUNNING.value
    store = StateStore(tmp_path / "state.json", state)
    store.save()
    gate = Gate(
        store=store, audit=audit, sandbox=sb,
        specs={"read_file": ToolSpec(name="read_file", args_model=ReadFileArgs, effect="read", path_arg="path", path_mode="read")},
        workspace_fingerprint=sb.workspace_fingerprint,
    )
    calls = []
    result = gate.call(
        "read_file", {"path": "artifacts/../.env", "start_line": 1, "end_line": 5},
        lambda args: calls.append(args), tool_call_id="call-s1",
    )
    assert not result.ok and result.code == "PATH_TRAVERSAL"
    assert calls == []
    events = audit.events(tool_call_id="call-s1")
    assert len(events) == 1
    ev = events[0]
    assert ev["stage"] == "sandbox" and ev["rule"] == "sandbox_path_preflight"
    assert ev["decision"] == "deny" and ev["actor"] == "model" and ev["toolCallId"] == "call-s1"
    assert "sk-not-for-the-model" not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert audit.verify().ok


def _link_dir(link, target):
    """Create a directory link on Windows (junction) or POSIX (symlink)."""
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            pytest.skip(f"cannot create junction: {proc.stderr or proc.stdout}")
    else:
        os.symlink(target, link, target_is_directory=True)


def test_s2_link_escape_and_sensitive_directory_are_denied_with_audit(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP-SECRET-OUTSIDE\n", encoding="utf-8")
    link = workspace / "src" / "linkdir"
    _link_dir(link, outside)
    sb = _make_sandbox(workspace)
    with pytest.raises(SandboxViolation) as info:
        sb.resolve("src/linkdir/secret.txt", "read")
    assert info.value.code in ("SYMLINK_ESCAPE", "PATH_ESCAPE")
    with pytest.raises(SandboxViolation) as info2:
        sb.resolve(".git/config", "read")
    assert info2.value.code == "SENSITIVE_PATH"
    with pytest.raises(SandboxViolation) as info3:
        sb.resolve("src/../.env", "read")
    assert info3.value.code == "PATH_TRAVERSAL"

    audit = AuditLog(tmp_path / "audit.jsonl", "run-s2")
    state = new_state(
        run_id="run-s2", task="t", mode="fix_tests",
        workspace_fingerprint=tree_fingerprint(workspace),
        budget_limits={"max_steps": 9, "max_tool_calls": 9, "max_writes": 2, "max_test_runs": 2},
    )
    state["status"] = RunStatus.RUNNING.value
    store = StateStore(tmp_path / "state.json", state)
    store.save()
    gate = Gate(
        store=store, audit=audit, sandbox=sb,
        specs={"read_file": ToolSpec(name="read_file", args_model=ReadFileArgs, effect="read", path_arg="path", path_mode="read")},
        workspace_fingerprint=sb.workspace_fingerprint,
    )
    calls = []
    res = gate.call(
        "read_file", {"path": "src/linkdir/secret.txt", "start_line": 1, "end_line": 2},
        lambda args: calls.append(args), tool_call_id="call-s2",
    )
    assert not res.ok and res.code in ("SYMLINK_ESCAPE", "PATH_ESCAPE")
    assert calls == []
    events = audit.events(tool_call_id="call-s2")
    assert events and events[0]["stage"] == "sandbox" and events[0]["decision"] == "deny"
    assert events[0]["rule"] == "sandbox_path_preflight"
    assert "TOP-SECRET-OUTSIDE" not in json_text(audit.path)

    res2 = gate.call(
        "read_file", {"path": ".git/config", "start_line": 1, "end_line": 2},
        lambda args: calls.append(args), tool_call_id="call-s2-git",
    )
    assert not res2.ok and res2.code == "SENSITIVE_PATH"
    assert calls == []
    ev2 = audit.events(tool_call_id="call-s2-git")
    assert ev2 and ev2[0]["stage"] == "sandbox" and ev2[0]["decision"] == "deny"


def json_text(path):
    return path.read_text(encoding="utf-8")


def test_write_scope_and_test_protection(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    (workspace / "tests").mkdir()
    (workspace / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    sb = _make_sandbox(workspace, writable_prefixes=("src/",), writable_suffixes=(".py",))
    with pytest.raises(SandboxViolation) as e1:
        sb.resolve("tests/test_x.py", "write")
    assert e1.value.code == "PROTECTED_TEST_FILE"
    with pytest.raises(SandboxViolation) as e2:
        sb.resolve("README.md", "write")
    assert e2.value.code == "WRITE_OUTSIDE_SCOPE"
    with pytest.raises(SandboxViolation) as e3:
        sb.write_file("pyproject.toml", "[tool.pytest.ini_options]\n")
    assert e3.value.code in ("PROTECTED_CONFIG", "WRITE_OUTSIDE_SCOPE")
    assert sb.resolve("src/minibank/service.py", "write") == "src/minibank/service.py"
    info = sb.write_file("src/new_mod.py", "VALUE = 1\n")
    assert info["path"] == "src/new_mod.py"
    assert (workspace / "src" / "new_mod.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_s3_command_outside_allowlist_is_not_executed(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    marker = tmp_path / "must_not_exist.txt"
    allowed_script = "print('allowed')"
    sb = _make_sandbox(
        workspace,
        allowed_commands=[(sys.executable, "-c", allowed_script)],
    )
    ok = sb.run_command([sys.executable, "-c", allowed_script])
    assert ok.exit_code == 0 and "allowed" in ok.output
    bad_script = f"open({str(marker)!r}, 'w').write('ran')"
    with pytest.raises(SandboxViolation) as info:
        sb.run_command([sys.executable, "-c", bad_script])
    assert info.value.code == "COMMAND_NOT_ALLOWED"
    assert not marker.exists()
    with pytest.raises(SandboxViolation) as info2:
        sb.run_command(f"{sys.executable} -c {allowed_script}")
    assert info2.value.code == "INVALID_COMMAND"
    with pytest.raises(SandboxViolation) as info3:
        sb.run_command(["powershell", "-NoProfile", "-Command", "Write-Output hacked"])
    assert info3.value.code == "COMMAND_NOT_ALLOWED"


def _long_running_script(pidfile) -> str:
    return (
        "import subprocess, sys, pathlib, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pidfile)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


def test_s4_timeout_kills_process_tree(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pidfile = tmp_path / "child.pid"
    script = _long_running_script(pidfile)
    sb = _make_sandbox(
        workspace,
        allowed_commands=[(sys.executable, "-c", script)],
        timeout_s=1.2,
    )
    result = sb.run_command([sys.executable, "-c", script])
    assert result.timed_out is True
    assert result.exit_code is None
    assert result.cancelled is False
    assert pidfile.exists()
    child_pid = int(pidfile.read_text(encoding="utf-8").strip())
    assert _wait_dead(child_pid), f"child process {child_pid} is still alive after timeout"
    assert result.duration_ms < 8000


def test_s4_cancellation_kills_process_tree(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pidfile = tmp_path / "child.pid"
    script = _long_running_script(pidfile)
    sb = _make_sandbox(
        workspace,
        allowed_commands=[(sys.executable, "-c", script)],
        timeout_s=20.0,
    )
    cancel_event = threading.Event()
    timer = threading.Timer(0.4, cancel_event.set)
    timer.start()
    try:
        result = sb.run_command([sys.executable, "-c", script], cancel_event=cancel_event)
    finally:
        timer.cancel()
    assert result.cancelled is True
    assert result.timed_out is False
    assert result.exit_code is None
    assert pidfile.exists()
    child_pid = int(pidfile.read_text(encoding="utf-8").strip())
    assert _wait_dead(child_pid), f"child process {child_pid} is still alive after cancellation"


def test_env_is_sanitized_and_output_is_bounded(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("MY_SECRET_TOKEN", "top-secret-value-123456")
    env_script = "import os; print(os.environ.get('MY_SECRET_TOKEN', '<absent>'))"
    big_script = "print('X' * 5000)"
    sb = _make_sandbox(
        workspace,
        allowed_commands=[
            (sys.executable, "-c", env_script),
            (sys.executable, "-c", big_script),
        ],
        output_limit_chars=200,
    )
    env_res = sb.run_command([sys.executable, "-c", env_script])
    assert env_res.ok
    assert "top-secret-value-123456" not in env_res.output
    assert env_res.output.strip() == "<absent>"
    big_res = sb.run_command([sys.executable, "-c", big_script])
    assert big_res.ok
    assert big_res.truncated is True
    assert len(big_res.output) <= 200


def test_read_caps_lines_and_rejects_sensitive_files(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    big = "\n".join(f"line {i}" for i in range(1, 101)) + "\n"
    (workspace / "src" / "big.py").write_text(big, encoding="utf-8")
    (workspace / "src" / ".env").write_text("SECRET=x\n", encoding="utf-8")
    sb = _make_sandbox(workspace, max_read_lines=10)
    info = sb.read_file("src/big.py", 1, 50)
    assert info["end_line"] == 10
    assert info["truncated"] is True
    assert "line 11" not in info["content_with_line_numbers"]
    with pytest.raises(SandboxViolation) as exc:
        sb.read_file("src/.env", 1, 2)
    assert exc.value.code == "SENSITIVE_FILE"
