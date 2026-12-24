"""H1/H2 and successful completion (fix_tests + read-only understand)."""

from __future__ import annotations

import hashlib
import json

import pytest

from fake_model import FakeModel
from harness import GuardedCodingHarness
from sandbox import tree_manifest

from helpers import (
    FIXED_SERVICE,
    LEDGER_REL,
    MODIFIED_SERVICE_COMMENT,
    SERVICE_REL,
    TEST_FIX_TASK,
    UNDERSTAND_TASK,
    action,
    drive_fix_to_completion,
    final,
    make_harness,
    plan,
    read_ledger,
    read_service,
    run_tests,
    write_service,
)


def test_complete_fix_task_artifacts_diff_tests_and_audit_agree(tmp_path):
    h = make_harness(tmp_path, max_steps=12, max_writes=3, max_test_runs=4)
    outcome, models = drive_fix_to_completion(h)
    assert outcome.status == "COMPLETED"
    assert outcome.stop_reason == "VERIFIED"
    assert outcome.completed is True
    assert h.state["final_answer"]
    assert h.state["baseline_tests"]["summary"]["failed"] == 4
    assert h.state["baseline_tests"]["summary"]["passed"] == 3
    fp = h.sandbox.workspace_fingerprint()
    assert h.state["workspace_fingerprint"] == fp
    assert (h.workspace / SERVICE_REL).read_text(encoding="utf-8") == FIXED_SERVICE
    # tests and other protected files are identical to the pristine baseline.
    base_manifest = tree_manifest(h.baseline_dir)
    cur_manifest = h.sandbox.manifest()
    assert {k: v for k, v in base_manifest.items() if k.startswith("tests/")} == {
        k: v for k, v in cur_manifest.items() if k.startswith("tests/")
    }
    assert all(k.startswith("src/") and k.endswith(".py") for k, v in cur_manifest.items() if base_manifest.get(k) != v)

    diff_path = h.state_dir / "artifacts" / "diff.patch"
    report_path = h.state_dir / "artifacts" / "acceptance.json"
    assert diff_path.exists() and report_path.exists()
    diff_text = diff_path.read_text(encoding="utf-8")
    assert "--- a/src/minibank/service.py" in diff_text
    assert "+++ b/src/minibank/service.py" in diff_text
    assert "-    return (cents * fee_bps) // 10_000" in diff_text
    assert "if ledger.balance(source) < cents + fee:" in diff_text
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["run_id"] == h.state["run_id"]
    assert report["status"] == "COMPLETED"
    assert report["workspace_fingerprint"] == fp
    assert report["diff"]["sha256"] == hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
    assert report["changed_files"] == {"added": [], "removed": [], "modified": [SERVICE_REL]}
    assert report["test_evidence"]
    assert all(e["valid"] and e["workspace_fingerprint"] == fp for e in report["test_evidence"])
    assert report["independent_verification_evidence_id"]

    kinds = {(d["kind"], d["path"]) for d in h.state["deliverables"]}
    assert ("diff", "artifacts/diff.patch") in kinds
    assert ("acceptance_report", "artifacts/acceptance.json") in kinds
    for d in h.state["deliverables"]:
        file = h.state_dir / d["path"]
        assert d["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
        assert d["workspace_fingerprint"] == fp

    valid_evidence = [e for e in h.state["evidence"] if e["valid"]]
    assert any(e["kind"] == "test_run" and e["passed"] for e in valid_evidence)
    assert any(e["kind"] == "acceptance_test_run" and e["passed"] for e in valid_evidence)
    assert all(e["summary"]["passed"] == 7 and e["summary"]["failed"] == 0 for e in valid_evidence if e["passed"])
    assert all(e["workspace_fingerprint"] == fp for e in valid_evidence)
    for ev in valid_evidence:
        assert (h.state_dir / ev["log_file"]).exists()
    assert outcome.writes_used == 1
    assert h.state["budget"]["writes_used"] == 1
    assert h.audit.verify().ok

    # Reloading a completed run in a new harness reads the same conclusion.
    h2 = GuardedCodingHarness.load(h.state_dir)
    assert h2.state["status"] == "COMPLETED"
    assert h2.state["final_answer"] == h.state["final_answer"]
    assert h2.sandbox.workspace_fingerprint() == fp
    with pytest.raises(Exception):
        h2.resume(FakeModel([final("again")]))


def test_h1_final_answer_without_deliverables_is_rejected_not_completed(tmp_path):
    h = make_harness(tmp_path, max_steps=2, max_tool_calls=10)
    m = FakeModel([final("我已经分析完了，一切正常，任务完成。")], repeat_last=True)
    outcome = h.run(m)
    assert outcome.completed is False
    assert outcome.status == "STOPPED"
    assert outcome.stop_reason == "MAX_STEPS"
    assert h.state["final_answer"] is None
    assert h.state["deliverables"] == []
    assert h.state["final_answer_rejections"], "final answer should have been rejected"
    first = h.state["final_answer_rejections"][0]
    assert first["code"] == "MISSING_DELIVERABLES"
    assert first["tool_call_id"] == m.calls[0]["id"]
    assert h.state["status"] != "COMPLETED"
    assert not (h.state_dir / "artifacts" / "acceptance.json").exists()
    rejected_events = h.audit.events(event="final_answer_rejected")
    assert len(rejected_events) == len(h.state["final_answer_rejections"])
    assert rejected_events[0]["decision"] == "deny"
    assert rejected_events[0]["rule"] == "deliverables_required"
    assert rejected_events[0]["toolCallId"] == m.calls[0]["id"]
    assert h.audit.verify().ok


def test_h2_green_test_evidence_is_invalidated_by_later_edit_and_must_be_rerun(tmp_path):
    h = make_harness(tmp_path, max_steps=12, max_writes=4, max_test_runs=4)
    m1 = FakeModel([write_service()])
    assert h.run(m1).status == "WAITING_APPROVAL"
    h.approve()
    m2 = FakeModel([write_service(), run_tests(), write_service(MODIFIED_SERVICE_COMMENT)])
    o2 = h.resume(m2)
    assert o2.status == "WAITING_APPROVAL"
    greens = [e for e in h.state["evidence"] if e["kind"] == "test_run" and e["passed"]]
    assert len(greens) == 1
    green = greens[0]
    old_fp = green["workspace_fingerprint"]
    assert green["valid"] is True
    assert old_fp == h.state["workspace_fingerprint"]

    h.approve()
    m3 = FakeModel([write_service(MODIFIED_SERVICE_COMMENT), final("已修复，测试通过。")])
    o3 = h.resume(m3)
    # The final answer was rejected because the only green evidence belongs to an older version.
    assert o3.completed is False
    assert h.state["final_answer"] is None
    assert h.state["evidence"][0]["valid"] is False
    assert h.state["evidence"][0]["invalidated_reason"] == "WORKSPACE_CHANGED"
    new_fp = h.state["workspace_fingerprint"]
    assert new_fp != old_fp
    rejection = h.state["final_answer_rejections"][-1]
    assert rejection["code"] == "STALE_TEST_EVIDENCE"
    assert rejection["tool_call_id"] == m3.calls[1]["id"]
    assert h.state["deliverables"] == []
    assert not (h.state_dir / "artifacts" / "acceptance.json").exists()
    invalidated = [e for e in h.audit.events() if e["event"] == "evidence_invalidated"]
    assert len(invalidated) == 1
    assert invalidated[0]["tool_call_id"] == m3.calls[0]["id"]
    assert invalidated[0]["decision"] == "invalidate"
    assert invalidated[0]["details"]["old_fingerprint"] == old_fp
    assert invalidated[0]["details"]["new_fingerprint"] == new_fp
    assert o3.status == "INTERRUPTED"  # script exhausted after the rejection

    # New process, rerun tests on the CURRENT version, then final_answer succeeds.
    h2 = GuardedCodingHarness.load(h.state_dir)
    assert h2.state["status"] == "INTERRUPTED"
    m4 = FakeModel([run_tests(), final("已在最新源码上重新运行测试并通过。")])
    o4 = h2.resume(m4)
    assert o4.status == "COMPLETED"
    ev = h2.state["evidence"]
    assert ev[0]["valid"] is False and ev[0]["evidence_id"] == green["evidence_id"]
    newer = [e for e in ev if e["kind"] == "test_run" and e["valid"]]
    assert len(newer) == 1 and newer[0]["passed"] is True
    assert newer[0]["workspace_fingerprint"] == new_fp
    assert h2.state["final_answer_rejections"][-1]["code"] == "STALE_TEST_EVIDENCE"
    assert h2.audit.verify().ok
    report = json.loads((h2.state_dir / "artifacts" / "acceptance.json").read_text(encoding="utf-8"))
    assert all(e["valid"] for e in report["test_evidence"])
    assert any(e["summary"]["passed"] == 7 for e in report["test_evidence"])
    assert "a comment added after the first green test run" in (h2.state_dir / "artifacts" / "diff.patch").read_text(encoding="utf-8")


def test_understand_task_requires_grounded_citations_and_completes_read_only(tmp_path):
    config = {
        "min_citations": 2,
        "required_terms": ["fee_for", "transfer_with_fee", "InsufficientFunds"],
        "required_reads": [SERVICE_REL, LEDGER_REL],
    }
    h = make_harness(
        tmp_path, mode="understand", config=config, task=UNDERSTAND_TASK, max_steps=8,
    )
    assert "write_file" not in h.specs
    answer = (
        "结论：fee_for 当前使用向下取整，且缺少 1 分保底，违反 service.py 中的文档约定（见 `src/minibank/service.py:1-35`）。"
        "transfer_with_fee 先调用 ledger.transfer 再 withdraw 手续费（`src/minibank/service.py:1-35`）；"
        "当余额够转账但不够 cents+fee 时，withdraw 抛出 InsufficientFunds，而钱已转出，因此破坏原子性"
        "（ledger 的实现见 `src/minibank/ledger.py:20-30`）。"
    )
    m = FakeModel([
        plan("只读分析 fee_for 与 transfer_with_fee"),
        action("list_files", {"path": "."}),
        read_service(),
        read_ledger(),
        action("final_answer", {"answer": answer}),
    ])
    outcome = h.run(m)
    assert outcome.status == "COMPLETED"
    assert outcome.stop_reason == "VERIFIED"
    assert h.state["final_answer"] == answer
    assert set(h.state["reads"]) >= {SERVICE_REL, LEDGER_REL}
    fp = h.state["workspace_fingerprint"]
    assert fp == h.sandbox.workspace_fingerprint()
    report = json.loads((h.state_dir / "artifacts" / "acceptance.json").read_text(encoding="utf-8"))
    assert report["mode"] == "understand"
    assert len(report["citations"]) >= 2
    assert set(report["files_read"]) >= {SERVICE_REL, LEDGER_REL}
    assert (h.state_dir / "artifacts" / "answer.md").read_text(encoding="utf-8").startswith("结论")
    assert {d["kind"] for d in h.state["deliverables"]} == {"answer", "acceptance_report"}
    assert h.audit.verify().ok


def test_understand_final_without_valid_citations_is_rejected(tmp_path):
    config = {"min_citations": 2, "required_terms": ["fee_for"], "required_reads": [SERVICE_REL]}
    h = make_harness(tmp_path, mode="understand", config=config, task=UNDERSTAND_TASK, max_steps=2)
    m = FakeModel([
        read_service(),
        action("final_answer", {"answer": "fee_for 有舍入问题，但我没有给出任何有效的代码引用。"}),
    ], repeat_last=True)
    outcome = h.run(m)
    assert outcome.completed is False
    assert outcome.status == "STOPPED" and outcome.stop_reason == "MAX_STEPS"
    assert h.state["final_answer_rejections"]
    assert h.state["final_answer_rejections"][0]["code"] in ("INSUFFICIENT_CITATIONS", "REQUIRED_FILES_NOT_READ")
    assert h.state["deliverables"] == []
    assert h.audit.verify().ok
