"""Offline demonstration and evidence generator (no network / API key needed).

Usage (from chapter-03):
    py demo.py                 # run both task modes + checkpoint recovery
    py demo.py --evidence-dir evidence

All work directories are created under .demo_state/ (ignored by git); selected
run records are copied to evidence/ for submission.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from audit import now_iso  # noqa: E402
from demo_content import (  # noqa: E402
    FIXED_SERVICE,
    UNDERSTAND_ANSWER,
    UNDERSTAND_TASK,
    TEST_FIX_TASK,
)
from fake_model import FakeModel  # noqa: E402
from harness import GuardedCodingHarness  # noqa: E402
from state_store import state_summary  # noqa: E402


def action(name: str, arguments: dict | None = None) -> dict:
    return {"name": name, "arguments": arguments or {}}


def read(path: str) -> dict:
    return action("read_file", {"path": path, "start_line": 1, "end_line": 80})


def write_service(content: str = FIXED_SERVICE) -> dict:
    return action("write_file", {"path": "src/minibank/service.py", "content": content})


def run_tests() -> dict:
    return action("run_tests", {})


def final(answer: str) -> dict:
    return action("final_answer", {"answer": answer})


def _fresh_dir(path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _copy_run_record(h: GuardedCodingHarness, target: Path) -> None:
    _fresh_dir(target)
    shutil.copy2(h.state_dir / "state.json", target / "state.json")
    shutil.copy2(h.audit.path, target / "audit.jsonl")
    for name in ("diff.patch", "acceptance.json", "answer.md"):
        p = h.state_dir / "artifacts" / name
        if p.exists():
            shutil.copy2(p, target / name)
    ev_dir = h.state_dir / "evidence"
    if ev_dir.exists():
        shutil.copytree(ev_dir, target / "evidence")


def demo_complete_fix(work_dir: Path, evidence_dir: Path) -> dict:
    state_dir = work_dir / "complete_fix"
    if state_dir.exists():
        shutil.rmtree(state_dir)
    h = GuardedCodingHarness.create(
        source_repo=BASE / "demo_repo",
        state_dir=state_dir,
        task=TEST_FIX_TASK,
        mode="fix_tests",
        max_steps=12,
        max_writes=3,
        max_test_runs=4,
    )
    model1 = FakeModel([
        action("update_plan", {"plan": "阅读 service.py 与失败测试；修复取整与原子性；重跑测试"}),
        read("src/minibank/service.py"),
        write_service(),
    ])
    o1 = h.run(model1)
    assert o1.status == "WAITING_APPROVAL", o1
    approval = h.state["approvals"][-1]
    assert approval["status"] == "PENDING"
    h.approve(approver="demo-operator")
    model2 = FakeModel([
        write_service(),
        run_tests(),
        final(
            "已修复 MiniBank：fee_for 改为向上取整并保留 1 分最低手续费；"
            "transfer_with_fee 在转账前预检 cents + fee 的余额，避免部分扣款。"
            "当前版本 7 个测试全部通过。"
        ),
    ])
    o2 = h.resume(model2)
    assert o2.status == "COMPLETED", o2
    target = evidence_dir / "complete_fix"
    _copy_run_record(h, target)
    (target / "README.md").write_text(
        "# 完整运行记录（offline FakeModel）\n\n"
        f"- run_id: `{h.state['run_id']}`\n"
        f"- status: `{h.state['status']}` / stop_reason `{h.state['stop_reason']}`\n"
        f"- steps_used: {o2.steps_used}, writes_used: {o2.writes_used}, test_runs_used: {o2.test_runs_used}\n"
        f"- audit events: {h.audit.verify().count}, audit chain ok: {h.audit.verify().ok}\n"
        "- 过程：读取源码 → write_file 进入 WAITING_APPROVAL → operator 审批 → 同一调用执行一次 → run_tests 通过 → final_answer 独立验收通过\n"
        "- 文件：state.json（完整状态）、audit.jsonl（哈希链审计）、diff.patch（产物）、acceptance.json（验收报告）、evidence/（测试日志）\n",
        encoding="utf-8",
    )
    return {
        "name": "complete_fix",
        "run_id": h.state["run_id"],
        "status": o2.status,
        "stop_reason": o2.stop_reason,
        "steps_used": o2.steps_used,
        "audit_events": h.audit.verify().count,
        "audit_ok": h.audit.verify().ok,
        "diff_sha256": _sha256(target / "diff.patch"),
    }


def demo_checkpoint_recovery(work_dir: Path, evidence_dir: Path) -> dict:
    state_dir = work_dir / "checkpoint_recovery"
    if state_dir.exists():
        shutil.rmtree(state_dir)
    h = GuardedCodingHarness.create(
        source_repo=BASE / "demo_repo",
        state_dir=state_dir,
        task=TEST_FIX_TASK,
        mode="fix_tests",
        max_steps=12,
        max_writes=3,
        max_test_runs=4,
    )
    m1 = FakeModel([read("src/minibank/service.py"), write_service()])
    assert h.run(m1).status == "WAITING_APPROVAL"
    h.approve(approver="demo-operator")
    m2 = FakeModel([
        write_service(),
        RuntimeError("simulated network interruption for checkpoint recovery demo"),
    ])
    o2 = h.resume(m2)
    assert o2.status == "INTERRUPTED", o2
    before = {
        "status": h.state["status"],
        "stop_reason": h.state["stop_reason"],
        "steps_used": o2.steps_used,
        "writes_used": o2.writes_used,
        "tool_calls_used": o2.tool_calls_used,
        "checkpoints": len(h.state["checkpoints"]),
        "transcript_messages": len(h.state["transcript"]),
        "workspace_fingerprint": h.state["workspace_fingerprint"],
        "last_checkpoint_id": h.state["last_checkpoint_id"],
    }
    # Keep the interrupted record before the fresh-process resume.
    _copy_run_record(h, evidence_dir / "checkpoint_recovery" / "before_resume")
    run_id = h.state["run_id"]

    # Resume in a brand-new Python process: only durable files on disk cross the boundary.
    actions_file = work_dir / "checkpoint_recovery_resume_actions.json"
    result_file = work_dir / "checkpoint_recovery_resume_result.json"
    actions_file.write_text(
        json.dumps([run_tests(), final("已从持久状态恢复执行并完成修复，测试通过。")], ensure_ascii=False),
        encoding="utf-8",
    )
    if result_file.exists():
        result_file.unlink()
    proc = subprocess.run(
        [
            sys.executable, str(BASE / "resume_worker.py"),
            "--state-dir", str(state_dir),
            "--actions-file", str(actions_file),
            "--out-file", str(result_file),
        ],
        cwd=str(BASE), env=os.environ.copy(), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=240,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"resume worker failed ({proc.returncode}): {proc.stdout[-1000:]}\n{proc.stderr[-2000:]}")
    worker = json.loads(result_file.read_text(encoding="utf-8"))
    h2 = GuardedCodingHarness.load(state_dir)  # parent reads the final durable state for evidence
    assert h2.state["run_id"] == run_id
    assert h2.state["status"] == "COMPLETED"
    after = {
        "status": h2.state["status"],
        "stop_reason": h2.state["stop_reason"],
        "steps_used": worker["steps_used"],
        "writes_used": worker["writes_used"],
        "tool_calls_used": worker["tool_calls_used"],
        "checkpoints": len(h2.state["checkpoints"]),
        "resume_count": worker["resume_count"],
        "workspace_fingerprint": h2.state["workspace_fingerprint"],
        "same_run_id": h2.state["run_id"] == run_id,
        "resumed_in_new_process": worker["pid"] != os.getpid(),
        "worker_pid": worker["pid"],
        "seen_prior_context": worker["seen_prior_context"],
    }
    target = evidence_dir / "checkpoint_recovery"
    _copy_run_record(h2, target / "after_resume")
    record = {
        "run_id": run_id,
        "generated_at": now_iso(),
        "description": "C3: 正常中断后换进程恢复，找回进度、已完成写入不重复、计数不清零",
        "before_resume": before,
        "after_resume": after,
        "resume_worker": worker,
        "audit_ok": h2.audit.verify().ok,
        "audit_events": h2.audit.verify().count,
    }
    (target / "recovery.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (target / "README.md").write_text(
        "# Checkpoint 恢复记录（offline FakeModel）\n\n"
        f"- run_id: `{run_id}`\n"
        f"- 中断前：status={before['status']} / stop_reason={before['stop_reason']}, steps_used={before['steps_used']}, "
        f"writes_used={before['writes_used']}, checkpoints={before['checkpoints']}, last_checkpoint={before['last_checkpoint_id']}\n"
        f"- 新进程（`resume_worker.py`，pid {after['worker_pid']}）加载持久状态恢复后：status={after['status']}, steps_used={after['steps_used']}, "
        f"writes_used={after['writes_used']}（未重复写入）, resume_count={after['resume_count']}\n"
        f"- 恢复的新进程是否把历史 transcript 注入模型（可见 fee_for 上下文）：{after['seen_prior_context']}\n"
        "- `before_resume/` 保存中断时的 state/audit；`after_resume/` 保存恢复并完成的 state/audit/diff/acceptance。\n"
        "- 恢复时用 ReplayStep 注入持久化对话；预算、重复调用窗口与已执行写操作账本均从 state.json 继续。\n",
        encoding="utf-8",
    )
    return {
        "name": "checkpoint_recovery",
        "run_id": run_id,
        "before_status": before["status"],
        "after_status": after["status"],
        "steps_used_before": before["steps_used"],
        "steps_used_after": after["steps_used"],
        "writes_used": after["writes_used"],
        "audit_ok": record["audit_ok"],
        "audit_events": record["audit_events"],
    }


def demo_understand(work_dir: Path, evidence_dir: Path) -> dict:
    state_dir = work_dir / "understand"
    if state_dir.exists():
        shutil.rmtree(state_dir)
    config = {
        "min_citations": 2,
        "required_terms": ["fee_for", "transfer_with_fee", "InsufficientFunds"],
        "required_reads": ["src/minibank/service.py", "src/minibank/ledger.py"],
    }
    h = GuardedCodingHarness.create(
        source_repo=BASE / "demo_repo",
        state_dir=state_dir,
        task=UNDERSTAND_TASK,
        mode="understand",
        config=config,
        max_steps=8,
    )
    m = FakeModel([
        action("update_plan", {"plan": "只读分析 fee_for 取整与 transfer_with_fee 原子性，并给出引用"}),
        action("list_files", {"path": "."}),
        read("src/minibank/service.py"),
        read("src/minibank/ledger.py"),
        final(UNDERSTAND_ANSWER),
    ])
    o = h.run(m)
    assert o.status == "COMPLETED", o
    target = evidence_dir / "understand"
    _copy_run_record(h, target)
    (target / "README.md").write_text(
        "# 代码理解完整运行记录（offline FakeModel）\n\n"
        f"- run_id: `{h.state['run_id']}`\n"
        f"- status: `{h.state['status']}`, steps_used: {o.steps_used}, audit events: {h.audit.verify().count}\n"
        "- 交付物：answer.md（带行号引用）+ acceptance.json（程序校验引用/必需术语/必需读取文件）\n",
        encoding="utf-8",
    )
    return {
        "name": "understand",
        "run_id": h.state["run_id"],
        "status": o.status,
        "steps_used": o.steps_used,
        "audit_events": h.audit.verify().count,
        "audit_ok": h.audit.verify().ok,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", default=str(BASE / "evidence"))
    parser.add_argument("--work-dir", default=str(BASE / ".demo_state"))
    parser.add_argument("--skip-understand", action="store_true")
    args = parser.parse_args(argv)
    evidence_dir = Path(args.evidence_dir)
    work_dir = Path(args.work_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    results = [demo_complete_fix(work_dir, evidence_dir)]
    print("[demo] complete_fix:", json.dumps(results[-1], ensure_ascii=False))
    results.append(demo_checkpoint_recovery(work_dir, evidence_dir))
    print("[demo] checkpoint_recovery:", json.dumps(results[-1], ensure_ascii=False))
    if not args.skip_understand:
        results.append(demo_understand(work_dir, evidence_dir))
        print("[demo] understand:", json.dumps(results[-1], ensure_ascii=False))
    summary = {"generated_at": now_iso(), "results": results}
    (evidence_dir / "index.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
