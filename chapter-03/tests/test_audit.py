"""A1-A2: rejection audit fields, hash chain and end-to-end decision correlation."""

from __future__ import annotations

import json
import sys

import pytest
from pydantic import BaseModel, ConfigDict

from audit import AuditIntegrityError, AuditLog, load_events, verify_audit_file
from gate import Gate, ToolSpec
from sandbox import Sandbox, tree_fingerprint
from state_store import RunStatus, StateStore, new_state

from helpers import approve_and_resume, drive_fix_to_completion, make_harness, plan, read_service, run_tests, write_service


class TinyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    value: str


def _tiny_gate(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    audit = AuditLog(tmp_path / "audit.jsonl", "run-audit")
    state = new_state(
        run_id="run-audit", task="audit", mode="fix_tests",
        workspace_fingerprint=tree_fingerprint(workspace),
        budget_limits={"max_steps": 5, "max_tool_calls": 5, "max_writes": 1, "max_test_runs": 1},
    )
    state["status"] = RunStatus.RUNNING.value
    store = StateStore(tmp_path / "state.json", state)
    store.save()
    sb = Sandbox(workspace, allowed_commands=[(sys.executable, "-m", "pytest")])
    gate = Gate(
        store=store, audit=audit, sandbox=sb,
        specs={"tiny": ToolSpec(name="tiny", args_model=TinyArgs, effect="read", risk="low")},
        workspace_fingerprint=sb.workspace_fingerprint,
    )
    return gate, audit


def test_a1_rejected_call_has_rule_decision_actor_and_tool_call_id(tmp_path):
    gate, audit = _tiny_gate(tmp_path)
    calls = []
    # invalid argument -> denied, handler never called
    r = gate.call("tiny", {"wrong": "x"}, lambda args: calls.append(args), tool_call_id="call-a1")
    assert not r.ok and r.code == "INVALID_ARGUMENT"
    assert calls == []
    ev = audit.events(tool_call_id="call-a1")
    assert len(ev) == 1
    record = ev[0]
    assert record["rule"] == "invalid_arguments"
    assert record["decision"] == "deny"
    assert record["actor"] == "model"
    assert record["toolCallId"] == "call-a1"
    assert record["tool_call_id"] == "call-a1"
    assert record["run_id"] == "run-audit"
    assert record["details"]["tool"] == "tiny"
    assert "value" in record["details"]["message"]

    # an allowed call is appended after it and keeps its own id
    ok = gate.call("tiny", {"value": "hello"}, lambda args: {"len": len(args.value)}, tool_call_id="call-ok")
    assert ok.ok
    events = audit.events(run_id="run-audit")
    assert [e["event"] for e in events] == ["gate_denied", "gate_passed", "execution_result"]
    assert all(e["run_id"] == "run-audit" for e in events)
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert audit.verify().ok


def test_append_only_chain_detects_tampering(tmp_path):
    gate, audit = _tiny_gate(tmp_path)
    gate.call("tiny", {"value": "a"}, lambda a: {"ok": True}, tool_call_id="call-1")
    gate.call("tiny", {"value": "b"}, lambda a: {"ok": True}, tool_call_id="call-2")
    assert verify_audit_file(audit.path).ok
    before = audit.path.read_text(encoding="utf-8")
    lines = before.splitlines()
    assert len(lines) == len(audit.events())
    # mutate one field in the middle record; hash chain must fail
    rec = json.loads(lines[1])
    rec["decision"] = "deny"
    lines[1] = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
    audit.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    check = verify_audit_file(audit.path)
    assert not check.ok
    assert "hash mismatch" in (check.error or "")
    with pytest.raises(AuditIntegrityError):
        AuditLog(audit.path, "run-audit")


def test_a2_complete_run_correlates_gate_sandbox_state_approval_and_execution(tmp_path):
    h = make_harness(tmp_path, max_steps=12, max_writes=3, max_test_runs=4)
    outcome, models = drive_fix_to_completion(h)
    assert outcome.status == "COMPLETED"
    events = load_events(h.audit.path)
    assert h.audit.verify().ok
    run_id = h.state["run_id"]
    assert all(e["run_id"] == run_id for e in events)
    stages = {e["stage"] for e in events}
    assert {"gate", "sandbox", "state", "approval", "execution", "verification", "checkpoint", "harness"} <= stages
    write_ids = [
        call["id"] for m in models for call in m.calls if call["name"] == "write_file"
    ]
    assert len(write_ids) == 2  # one waiting call, one execution call after approval
    waiting_id, executed_id = write_ids

    # Gate + Sandbox + execution for the executed call share the model's original id.
    executed_events = h.audit.events(tool_call_id=executed_id)
    exec_stages = {e["stage"] for e in executed_events}
    assert {"gate", "sandbox", "execution"} <= exec_stages
    gate_passed = [e for e in executed_events if e["event"] == "gate_passed"]
    assert gate_passed and gate_passed[0]["decision"] == "allow" and gate_passed[0]["rule"] == "high_risk_allowed"
    result_ev = [e for e in executed_events if e["event"] == "execution_result"]
    assert result_ev and result_ev[0]["decision"] == "allow"
    assert result_ev[0]["details"]["tool"] == "write_file"
    assert any(e["event"] == "approval_consumed" and e["stage"] == "approval" for e in executed_events)
    consumed = next(e for e in executed_events if e["event"] == "approval_consumed")
    assert consumed["details"]["original_tool_call_id"] == waiting_id

    # Approval chain starts at the original waiting call; operator is recorded as actor.
    waiting_events = h.audit.events(tool_call_id=waiting_id)
    requested = [e for e in waiting_events if e["event"] == "approval_requested"]
    assert len(requested) == 1 and requested[0]["decision"] == "wait"
    assert requested[0]["rule"] == "approval_required"
    granted = [e for e in events if e["event"] == "approval_granted"]
    assert len(granted) == 1
    assert granted[0]["actor"] == "operator"
    assert granted[0]["decision"] == "allow"
    assert granted[0]["tool_call_id"] == waiting_id
    assert granted[0]["details"]["approval_id"] == requested[0]["details"]["approval_id"]

    # State transitions and checkpoints are interleaved in the same hash chain.
    state_transitions = [e for e in events if e["stage"] == "state" and e["event"] == "state_transition"]
    assert any(e["details"]["to"] == "WAITING_APPROVAL" for e in state_transitions)
    assert any(e["details"]["to"] == "APPROVED" for e in state_transitions)
    assert any(e["details"]["to"] == "COMPLETED" for e in state_transitions)
    assert any(e["event"] == "final_answer_accepted" and e["decision"] == "allow" for e in events)
    assert any(e["event"] == "checkpoint_saved" for e in events)
    assert any(e["stage"] == "sandbox" and e["event"] == "sandbox_check" and e["decision"] == "allow" for e in events)
