"""G3/G4 through the real smolagents loop, and H3 explicit budget stops."""

from __future__ import annotations

from fake_model import FakeModel

from helpers import (
    FIXED_SERVICE,
    SERVICE_REL,
    action,
    make_harness,
    read_ledger,
    read_service,
    run_tests,
    write_service,
)


def test_g1_malformed_tool_call_through_smolagents_is_a_recorded_gate_denial(tmp_path):
    h = make_harness(tmp_path, max_steps=1)
    # read_file is missing start_line/end_line -> must be denied by the Gate
    # (recorded with the model's tool_call_id), never reach a handler, and the
    # model still decides what happens next.
    m = FakeModel([action("read_file", {"path": "src/minibank/service.py"})])
    o = h.run(m)
    assert o.tool_calls_used == 0
    assert o.steps_used == 1
    assert o.status == "STOPPED" and o.stop_reason == "MAX_STEPS"
    call_id = m.calls[0]["id"]
    events = h.audit.events(tool_call_id=call_id)
    denied = [e for e in events if e["event"] == "gate_denied"]
    assert len(denied) == 1
    ev = denied[0]
    assert ev["rule"] == "invalid_arguments" and ev["decision"] == "deny"
    assert ev["actor"] == "model" and ev["toolCallId"] == call_id
    assert "start_line" in ev["details"]["message"]
    assert h.state["steps"][0]["error"] and call_id in h.state["steps"][0]["error"]
    assert h.audit.verify().ok


def test_approval_pause_then_approved_write_executes_once_and_repeat_is_rejected(tmp_path):
    h = make_harness(tmp_path, max_steps=8, max_writes=3, max_test_runs=3)
    m1 = FakeModel([write_service()])
    o1 = h.run(m1)
    assert o1.status == "WAITING_APPROVAL"
    assert o1.stop_reason == "APPROVAL_REQUIRED"
    assert o1.pending_approval_id
    assert h.state["budget"]["writes_used"] == 0
    target = h.workspace / SERVICE_REL
    assert target.read_text(encoding="utf-8") != FIXED_SERVICE
    assert h.state["approvals"][0]["status"] == "PENDING"
    wait_call_id = m1.calls[0]["id"]
    requested = [e for e in h.audit.events(tool_call_id=wait_call_id) if e["event"] == "approval_requested"]
    assert len(requested) == 1
    assert requested[0]["actor"] == "model" and requested[0]["decision"] == "wait"

    approved = h.approve(approver="reviewer")
    assert approved["status"] == "APPROVED"
    assert h.state["status"] == "APPROVED"
    granted = [e for e in h.audit.events() if e["event"] == "approval_granted"]
    assert len(granted) == 1 and granted[0]["actor"] == "reviewer"
    assert granted[0]["tool_call_id"] == wait_call_id
    assert target.read_text(encoding="utf-8") != FIXED_SERVICE  # approval alone does not write

    m2 = FakeModel([write_service(), write_service()])
    o2 = h.resume(m2)
    assert o2.status == "INTERRUPTED"  # script ends after the duplicate rejection
    assert o2.writes_used == 1
    assert h.state["budget"]["writes_used"] == 1
    assert len(h.state["executed_actions"]) == 1
    assert target.read_text(encoding="utf-8") == FIXED_SERVICE
    assert h.state["approvals"][0]["status"] == "CONSUMED"
    assert len(m2.calls) == 2
    executed_id, duplicate_id = [c["id"] for c in m2.calls]
    assert len([e for e in h.audit.events(tool_call_id=executed_id) if e["event"] == "execution_result"]) == 1
    duplicate_events = [e for e in h.audit.events(tool_call_id=duplicate_id) if e["event"] == "gate_denied"]
    assert len(duplicate_events) == 1
    assert duplicate_events[0]["rule"] == "duplicate_executed"
    assert duplicate_events[0]["details"]["code"] == "ALREADY_EXECUTED"
    assert duplicate_events[0]["decision"] == "deny"
    assert h.audit.verify().ok


def test_rejected_approval_stops_without_writing(tmp_path):
    h = make_harness(tmp_path, max_steps=5)
    m = FakeModel([write_service()])
    assert h.run(m).status == "WAITING_APPROVAL"
    before = (h.workspace / SERVICE_REL).read_text(encoding="utf-8")
    rejected = h.reject(reason="not acceptable")
    assert rejected["status"] == "REJECTED"
    assert h.state["status"] == "STOPPED"
    assert h.state["stop_reason"] == "APPROVAL_REJECTED"
    assert (h.workspace / SERVICE_REL).read_text(encoding="utf-8") == before
    assert h.state["budget"]["writes_used"] == 0
    events = h.audit.events(event="approval_rejected")
    assert len(events) == 1 and events[0]["actor"] == "operator" and events[0]["decision"] == "deny"
    m2 = FakeModel([write_service()])
    try:
        h.resume(m2)
    except Exception as exc:
        assert "APPROVAL_REJECTED" in str(exc) or "STOPPED" in str(exc)
    else:
        raise AssertionError("stopped run must not resume")
    assert m2.calls == []
    assert h.audit.verify().ok


def test_h3_max_steps_stops_with_explicit_stop_reason_not_success(tmp_path):
    h = make_harness(tmp_path, max_steps=2, max_tool_calls=10)
    m = FakeModel([read_service(), read_ledger()])
    o = h.run(m)
    assert o.status == "STOPPED"
    assert o.stop_reason == "MAX_STEPS"
    assert o.completed is False
    assert o.steps_used == 2
    assert h.state["budget"]["steps_used"] == 2
    assert h.state["final_answer"] is None
    assert h.state["deliverables"] == []
    assert len(m.calls) == 2
    assert h.state["stop_reason"] == "MAX_STEPS"
    assert any(e["event"] == "budget_exhausted" and e["rule"] == "max_steps" and e["decision"] == "stop" for e in h.audit.events())
    # Terminal STOPPED cannot be resumed into success.
    try:
        h.resume(FakeModel([read_service()]))
    except Exception as exc:
        assert "MAX_STEPS" in str(exc) or "STOPPED" in str(exc)
    else:
        raise AssertionError("budget-stopped run must not resume")


def test_h3_tool_call_budget_stops_with_explicit_stop_reason(tmp_path):
    h = make_harness(tmp_path, max_steps=6, max_tool_calls=1)
    m = FakeModel([read_service(), read_ledger()])
    o = h.run(m)
    assert o.status == "STOPPED"
    assert o.stop_reason == "MAX_TOOL_CALLS"
    assert o.tool_calls_used == 1
    assert h.state["budget"]["tool_calls_used"] == 1
    assert o.steps_used == 2
    denied = [e for e in h.audit.events() if e["event"] == "gate_denied"]
    assert len(denied) == 1
    assert denied[0]["rule"] == "budget_exhausted"
    assert denied[0]["details"]["stop_reason"] == "MAX_TOOL_CALLS"
    assert any(e["event"] == "state_transition" and e["details"].get("to_reason") == "MAX_TOOL_CALLS" for e in h.audit.events())
    assert h.audit.verify().ok


def test_h3_test_run_budget_stops_with_explicit_stop_reason(tmp_path):
    h = make_harness(tmp_path, max_steps=6, max_test_runs=1)
    m = FakeModel([run_tests(), run_tests()])
    o = h.run(m)
    assert o.status == "STOPPED"
    assert o.stop_reason == "MAX_TEST_RUNS"
    assert o.test_runs_used == 1
    assert o.completed is False
    denied = [e for e in h.audit.events() if e["event"] == "gate_denied"]
    assert len(denied) == 1 and denied[0]["details"]["stop_reason"] == "MAX_TEST_RUNS"
    assert h.audit.verify().ok
