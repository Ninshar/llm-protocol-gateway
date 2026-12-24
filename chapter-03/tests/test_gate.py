"""G1-G4: parameter validation, duplicate guard, approval and one-shot execution."""

from __future__ import annotations

import sys

from pydantic import BaseModel, ConfigDict, Field

from audit import AuditLog
from gate import Gate, ToolSpec
from sandbox import Sandbox, tree_fingerprint
from state_store import RunStatus, StateStore, new_state
from tools import build_tool_specs


class EchoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1)
    times: int = Field(ge=1, le=3)


def _setup(tmp_path, *, specs=None):
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    audit = AuditLog(tmp_path / "audit.jsonl", "run-gate")
    state = new_state(
        run_id="run-gate", task="gate test", mode="fix_tests",
        workspace_fingerprint=tree_fingerprint(workspace),
        budget_limits={"max_steps": 20, "max_tool_calls": 20, "max_writes": 5, "max_test_runs": 5},
    )
    state["status"] = RunStatus.RUNNING.value
    store = StateStore(tmp_path / "state.json", state)
    store.save()
    sandbox = Sandbox(
        workspace,
        allowed_commands=[(sys.executable, "-m", "pytest")],
        writable_prefixes=("src/",),
    )
    if specs is None:
        specs = {
            "echo": ToolSpec(name="echo", args_model=EchoArgs, effect="read", risk="low"),
        }
    gate = Gate(
        store=store, audit=audit, sandbox=sandbox, specs=specs,
        workspace_fingerprint=sandbox.workspace_fingerprint,
    )
    return gate, store, audit, sandbox, workspace


def test_g1_missing_field_and_wrong_type_never_reach_handler(tmp_path):
    gate, store, audit, sandbox, workspace = _setup(tmp_path)
    calls = []

    def handler(args):
        calls.append(args)
        return {"ok": True}

    r1 = gate.call("echo", {"text": "hi"}, handler, tool_call_id="call-missing")
    r2 = gate.call("echo", {"text": "hi", "times": "two"}, handler, tool_call_id="call-bad-type")
    r3 = gate.call("echo", {"text": "hi", "times": 1, "extra": 1}, handler, tool_call_id="call-extra")

    assert calls == []
    assert [r.ok for r in (r1, r2, r3)] == [False, False, False]
    assert all(r.code == "INVALID_ARGUMENT" for r in (r1, r2, r3))
    assert [r.tool_call_id for r in (r1, r2, r3)] == ["call-missing", "call-bad-type", "call-extra"]
    # structured errors carry the original id and a clear message
    assert "times" in r1.message and "call-missing" in str(r1.to_dict())
    assert "times" in r2.message
    for call_id in ("call-missing", "call-bad-type", "call-extra"):
        events = audit.events(tool_call_id=call_id)
        assert len(events) == 1
        ev = events[0]
        assert ev["rule"] == "invalid_arguments"
        assert ev["decision"] == "deny"
        assert ev["actor"] == "model"
        assert ev["toolCallId"] == call_id
    assert audit.verify().ok


def test_g2_third_identical_call_is_blocked_handler_runs_twice(tmp_path):
    gate, store, audit, sandbox, workspace = _setup(tmp_path)
    calls = []

    def handler(args):
        calls.append(args)
        return {"text": args.text, "times": args.times}

    args = {"text": "same", "times": 2}
    r1 = gate.call("echo", args, handler, tool_call_id="call-1")
    r2 = gate.call("echo", args, handler, tool_call_id="call-2")
    r3 = gate.call("echo", args, handler, tool_call_id="call-3")
    assert r1.ok and r2.ok and not r3.ok
    assert r3.code == "DUPLICATE_CALL"
    assert len(calls) == 2
    assert r3.tool_call_id == "call-3"
    assert store.state["duplicate_window"]["count"] == 2
    denied = audit.events(tool_call_id="call-3")
    assert len(denied) == 1
    assert denied[0]["rule"] == "duplicate_guard"
    assert denied[0]["decision"] == "deny"
    assert denied[0]["actor"] == "model"
    # A different call resets the duplicate window and is allowed.
    r4 = gate.call("echo", {"text": "other", "times": 1}, handler, tool_call_id="call-4")
    assert r4.ok
    assert len(calls) == 3
    assert store.state["duplicate_window"]["count"] == 1


def test_g3_unapproved_write_waits_and_target_is_unchanged(tmp_path):
    gate, store, audit, sandbox, workspace = _setup(tmp_path, specs=build_tool_specs(include_write=True))
    target = workspace / "src" / "a.py"
    original = target.read_text(encoding="utf-8")
    calls = []

    def handler(args):
        calls.append(args)
        return sandbox.write_file(args.path, args.content)

    args = {"path": "src/a.py", "content": "x = 2\n"}
    r = gate.call("write_file", args, handler, tool_call_id="call-write-1")
    assert not r.ok
    assert r.code == "WAITING_APPROVAL"
    assert r.tool_call_id == "call-write-1"
    assert r.approval_id is not None
    assert calls == []
    assert target.read_text(encoding="utf-8") == original
    st = store.state
    assert st["status"] == RunStatus.WAITING_APPROVAL.value
    assert st["stop_reason"] == "APPROVAL_REQUIRED"
    assert st["pending_approval_id"] == r.approval_id
    assert st["budget"]["writes_used"] == 0
    assert st["approvals"][0]["status"] == "PENDING"
    requested = [e for e in audit.events(tool_call_id="call-write-1") if e["event"] == "approval_requested"]
    assert len(requested) == 1
    assert requested[0]["decision"] == "wait"
    assert requested[0]["rule"] == "approval_required"
    assert audit.verify().ok


def test_g4_approved_call_executes_once_second_is_rejected(tmp_path):
    gate, store, audit, sandbox, workspace = _setup(tmp_path, specs=build_tool_specs(include_write=True))
    target = workspace / "src" / "a.py"
    calls = []

    def handler(args):
        calls.append(args)
        return sandbox.write_file(args.path, args.content)

    args = {"path": "src/a.py", "content": "x = 2\n"}
    first = gate.call("write_file", args, handler, tool_call_id="call-a")
    assert first.code == "WAITING_APPROVAL"
    # Simulate operator approval (the harness has a first-class approve() API too).
    approval = store.state["approvals"][0]
    approval["status"] = "APPROVED"
    store.state["status"] = RunStatus.RUNNING.value
    store.state["stop_reason"] = None
    store.save()

    second = gate.call("write_file", args, handler, tool_call_id="call-b")
    assert second.ok, second.message
    assert len(calls) == 1
    assert target.read_text(encoding="utf-8") == "x = 2\n"
    assert approval["status"] == "CONSUMED"
    assert store.state["budget"]["writes_used"] == 1

    third = gate.call("write_file", args, handler, tool_call_id="call-c")
    assert not third.ok
    assert third.code == "ALREADY_EXECUTED"
    assert len(calls) == 1
    assert store.state["budget"]["writes_used"] == 1
    assert target.read_text(encoding="utf-8") == "x = 2\n"
    denied = [e for e in audit.events(tool_call_id="call-c") if e["event"] == "gate_denied"]
    assert len(denied) == 1 and denied[0]["rule"] == "duplicate_executed"
    assert denied[0]["toolCallId"] == "call-c"
    assert audit.verify().ok


def test_unknown_tool_and_wrong_actor_are_denied_without_handler(tmp_path):
    gate, store, audit, sandbox, workspace = _setup(tmp_path)
    calls = []
    r = gate.call("nope", {}, lambda a: calls.append(a), tool_call_id="call-unknown")
    assert r.code == "UNKNOWN_TOOL"
    r2 = gate.call("echo", {"text": "hi", "times": 1}, lambda a: calls.append(a), tool_call_id="call-actor", actor="stranger")
    assert r2.code == "PERMISSION_DENIED"
    assert calls == []
    assert audit.events(tool_call_id="call-unknown")[0]["rule"] == "unknown_tool"
    assert audit.events(tool_call_id="call-actor")[0]["actor"] == "stranger"
