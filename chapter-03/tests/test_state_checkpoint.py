"""C1-C4: durable state, checkpoints, recovery, conflict detection."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from gate import HarnessStateError
from harness import GuardedCodingHarness, SimulatedCrash
from fake_model import FakeModel

from helpers import (
    FIXED_SERVICE,
    FakeInterrupt,
    ROOT,
    SERVICE_REL,
    final,
    make_harness,
    plan,
    read_service,
    run_tests,
    write_service,
)


def test_c1_every_safe_step_checkpoint_has_complete_state(tmp_path):
    h = make_harness(tmp_path, max_steps=8)
    m = FakeModel([plan("检查 service.py 并修复"), read_service(), FakeInterrupt("simulated network interruption")])
    outcome = h.run(m)
    assert outcome.status == "INTERRUPTED"
    assert outcome.stop_reason == "MODEL_INTERRUPTED"
    assert h.state["budget"]["steps_used"] == 3
    assert len(h.state["steps"]) == 3
    reasons = [c["reason"] for c in h.state["checkpoints"]]
    assert "initialized" in reasons
    for i in (1, 2, 3):
        assert f"step_{i}" in reasons
    # The latest checkpoint is the interruption boundary and has complete state.
    record = h.state["checkpoints"][-1]
    snapshot_path = h.checkpoints.dir / record["snapshot_file"]
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    for key in ("run_id", "steps", "plan", "evidence", "budget", "approvals", "status", "stop_reason"):
        assert key in snapshot, key
    assert snapshot["run_id"] == h.state["run_id"]
    assert snapshot["status"] == "INTERRUPTED"
    assert snapshot["stop_reason"] == "MODEL_INTERRUPTED"
    assert snapshot["plan"]["text"] == "检查 service.py 并修复"
    assert snapshot["budget"]["steps_used"] == 3
    assert isinstance(snapshot["evidence"], list) and isinstance(snapshot["approvals"], list)
    assert len(snapshot["steps"]) == 3
    assert (h.checkpoints.dir / record["workspace_archive"]).exists()
    assert h.checkpoints.verify(record)
    assert h.audit.verify().ok
    assert len(h.audit.events(event="checkpoint_saved")) == len(h.state["checkpoints"])


def test_checkpoint_restore_restores_workspace_and_state_at_boundary(tmp_path):
    h = make_harness(tmp_path, max_steps=8)
    m = FakeModel([plan("p1"), read_service(), FakeInterrupt("stop")])
    h.run(m)
    # Find the checkpoint taken right after step 1.
    ckpt = next(c for c in h.state["checkpoints"] if c["reason"] == "step_1")
    baseline_text = (h.baseline_dir / SERVICE_REL).read_text(encoding="utf-8")
    # Simulate extra (uncontrolled) changes after that safe boundary.
    target = h.workspace / SERVICE_REL
    target.write_text(baseline_text + "\n# manual tamper\n", encoding="utf-8")
    h.state["plan"]["text"] = "changed later"
    h.state["budget"]["writes_used"] = 7
    h.store.save()
    later = h.checkpoints.create(h.store, "after_manual_change", h.audit)
    assert later["id"] != ckpt["id"]
    h.checkpoints.restore(ckpt["id"], h.store, h.audit)
    assert target.read_text(encoding="utf-8") == baseline_text
    assert h.state["plan"]["text"] == "p1"
    assert h.state["budget"]["writes_used"] == 0
    assert h.state["budget"]["steps_used"] == 1
    assert len(h.state["steps"]) == 1
    assert h.sandbox.workspace_fingerprint() == h.state["workspace_fingerprint"]
    restored_keys = [c["id"] for c in h.state["checkpoints"]]
    assert ckpt["id"] in restored_keys
    assert h.audit.events(event="checkpoint_restored")
    assert h.audit.verify().ok


def test_c2_write_completed_but_result_unsaved_is_unknown_result_never_replayed(tmp_path):
    def crash_after_handler(payload):
        raise SimulatedCrash("process died after write, before result state was saved")

    h = make_harness(tmp_path, max_steps=10, hooks={"after_handler": crash_after_handler})
    m1 = FakeModel([write_service()])
    o1 = h.run(m1)
    assert o1.status == "WAITING_APPROVAL"
    h.approve()
    m2 = FakeModel([write_service()])
    with pytest.raises(SimulatedCrash):
        h.resume(m2)
    # Side effect happened, but its result was never saved.
    assert (h.workspace / SERVICE_REL).read_text(encoding="utf-8") == FIXED_SERVICE
    assert h.state["inflight"] is not None
    assert h.state["budget"]["writes_used"] == 1
    write_call_id = m2.calls[0]["id"]

    h2 = GuardedCodingHarness.load(h.state_dir)
    st = h2.state
    assert st["status"] == "STOPPED"
    assert st["stop_reason"] == "UNKNOWN_RESULT"
    assert st["inflight"] is None
    assert st["unknown_results"], "UNKNOWN_RESULT record missing"
    unknown = st["unknown_results"][-1]
    assert unknown["status"] == "UNKNOWN_RESULT"
    assert unknown["tool_call_id"] == write_call_id
    assert unknown["tool_name"] == "write_file"
    assert st["approvals"][0]["status"] == "UNKNOWN_RESULT"

    later = FakeModel([run_tests(), final("done")])
    with pytest.raises(HarnessStateError) as info:
        h2.resume(later)
    assert "UNKNOWN_RESULT" in str(info.value)
    assert later.calls == [] and later.seen_texts == []
    assert (h2.workspace / SERVICE_REL).read_text(encoding="utf-8") == FIXED_SERVICE
    assert h2.state["budget"]["writes_used"] == 1
    assert h2.state["budget"]["test_runs_used"] == 0
    assert h2.audit.verify().ok
    unknown_events = h2.audit.events(event="unknown_result")
    assert len(unknown_events) == 1
    assert unknown_events[0]["decision"] == "stop"
    assert unknown_events[0]["rule"] == "inflight_without_result"
    assert unknown_events[0]["toolCallId"] == write_call_id
    # Loading again is idempotent: the unknown result is not appended twice.
    h3 = GuardedCodingHarness.load(h.state_dir)
    assert len(h3.state["unknown_results"]) == 1


def test_c3_resume_in_new_process_restores_progress_counts_and_transcript(tmp_path):
    h = make_harness(tmp_path, max_steps=12, max_writes=3, max_test_runs=4)
    m1 = FakeModel([read_service(), write_service()])
    o1 = h.run(m1)
    assert o1.status == "WAITING_APPROVAL"
    assert h.state["budget"]["writes_used"] == 0
    assert (h.workspace / SERVICE_REL).read_text(encoding="utf-8") != FIXED_SERVICE
    h.approve()
    assert h.state["status"] == "APPROVED"

    m2 = FakeModel([write_service(), FakeInterrupt("simulated network failure")])
    o2 = h.resume(m2)
    assert o2.status == "INTERRUPTED"
    assert o2.stop_reason == "MODEL_INTERRUPTED"
    assert h.state["budget"]["writes_used"] == 1
    assert (h.workspace / SERVICE_REL).read_text(encoding="utf-8") == FIXED_SERVICE
    write_call_id = m2.calls[0]["id"]
    after_interrupt = dict(h.state["budget"])
    assert after_interrupt["steps_used"] >= 4
    assert h.state["executed_actions"]
    assert any(v["tool_call_id"] == write_call_id for v in h.state["executed_actions"].values())
    run_id = h.state["run_id"]

    # A fresh harness object simulates a new process reading only durable files.
    h2 = GuardedCodingHarness.load(h.state_dir)
    st = h2.state
    assert st["status"] == "INTERRUPTED"
    assert st["stop_reason"] == "MODEL_INTERRUPTED"
    assert st["budget"]["steps_used"] == after_interrupt["steps_used"]
    assert st["budget"]["writes_used"] == 1
    assert st["budget"]["tool_calls_used"] == after_interrupt["tool_calls_used"]
    assert st["approvals"][0]["status"] == "CONSUMED"
    assert st["resume_count"] == 1  # the earlier approve -> resume already counted once

    # Resume in a brand-new OS process: only durable files cross the boundary.
    actions_file = tmp_path / "resume_actions.json"
    result_file = tmp_path / "resume_result.json"
    actions_file.write_text(
        json.dumps([
            run_tests(),
            final("已完成修复：fee_for 向上取整且至少 1 分，transfer_with_fee 先检查 cents + fee 再转账，全部测试通过。"),
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    child_env = os.environ.copy()
    child_env["PYTHONPATH"] = os.pathsep.join([str(ROOT), str(ROOT.parent / ".deps")])
    proc = subprocess.run(
        [
            sys.executable, str(ROOT / "resume_worker.py"),
            "--state-dir", str(h.state_dir),
            "--actions-file", str(actions_file),
            "--out-file", str(result_file),
        ],
        cwd=str(ROOT), env=child_env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180,
    )
    assert proc.returncode == 0, f"resume worker failed:\n{proc.stdout[-1500:]}\n{proc.stderr[-2000:]}"
    worker = json.loads(result_file.read_text(encoding="utf-8"))
    assert worker["pid"] != os.getpid(), "resume must happen in a new process"
    assert worker["status"] == "COMPLETED"
    assert worker["stop_reason"] == "VERIFIED"
    assert worker["seen_prior_context"] is True
    assert worker["audit_ok"] is True
    assert worker["steps_used"] > after_interrupt["steps_used"]  # counters continued, not reset
    assert worker["writes_used"] == 1
    assert worker["resume_count"] == 2
    assert worker["run_id"] == run_id

    # Parent process reads the durable final state produced by the child.
    h3 = GuardedCodingHarness.load(h.state_dir)
    assert h3.state["status"] == "COMPLETED"
    assert h3.state["stop_reason"] == "VERIFIED"
    assert h3.state["resume_count"] == 2
    assert h3.state["run_id"] == run_id
    # The write was not repeated: status/diff/test evidence all reflect one write.
    assert (h3.workspace / SERVICE_REL).read_text(encoding="utf-8") == FIXED_SERVICE
    assert h3.state["deliverables"]
    resumed = h3.audit.events(event="run_resumed")
    assert len(resumed) == 2
    assert all(e["run_id"] == run_id and e["decision"] == "allow" for e in resumed)
    assert resumed[-1]["details"]["resume_count"] == 2
    assert h3.audit.verify().ok
    assert len(h3.audit.events(event="run_resumed")) == 2


def test_c4_workspace_changed_on_recovery_invalidates_old_evidence_and_approval(tmp_path):
    h = make_harness(tmp_path, max_steps=10)
    m1 = FakeModel([run_tests(), write_service()])
    o1 = h.run(m1)
    assert o1.status == "WAITING_APPROVAL"
    h.approve()
    assert h.state["status"] == "APPROVED"
    assert any(e["valid"] for e in h.state["evidence"])
    approval = h.state["approvals"][0]
    assert approval["status"] == "APPROVED"
    old_fp = h.state["workspace_fingerprint"]

    # External modification while paused/approved: not made through the harness.
    target = h.workspace / SERVICE_REL
    target.write_text(target.read_text(encoding="utf-8") + "\n# external edit while paused\n", encoding="utf-8")
    new_fp = h.sandbox.workspace_fingerprint()
    assert new_fp != old_fp

    h2 = GuardedCodingHarness.load(h.state_dir)
    st = h2.state
    assert st["status"] == "CONFLICT"
    assert st["stop_reason"] == "WORKSPACE_CHANGED"
    assert st["conflict"]["expected_fingerprint"] == old_fp
    assert st["conflict"]["actual_fingerprint"] == new_fp
    assert all(not e["valid"] for e in st["evidence"])
    assert st["approvals"][0]["status"] == "INVALIDATED"
    assert st["pending_approval_id"] is None
    # Workspace is not silently overwritten; operator must reconcile.
    assert "# external edit while paused" in target.read_text(encoding="utf-8")

    m_after = FakeModel([write_service(), run_tests(), final("done")])
    with pytest.raises(HarnessStateError):
        h2.resume(m_after)
    assert m_after.calls == [] and m_after.seen_texts == []
    assert (h2.workspace / SERVICE_REL).read_text(encoding="utf-8").endswith("# external edit while paused\n")

    events = h2.audit.events()
    assert any(e["event"] == "workspace_conflict" and e["decision"] == "stop" for e in events)
    assert any(e["event"] == "evidence_invalidated" for e in events)
    assert any(e["event"] == "approval_invalidated" for e in events)
    assert h2.audit.verify().ok
