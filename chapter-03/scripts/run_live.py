"""Run one task with a real smolagents model (e.g. DeepSeek via OpenAI-compatible API).

The API key is read from DEEPSEEK_API_KEY or chapter-01/.env (never written to
audit/evidence).  After every WAITING_APPROVAL the script acts as a simple
demo operator: it approves the pending write (the approval record, actor and
one-shot consumption are still fully audited).

Example (from chapter-03):
    py scripts/run_live.py --mode understand --model deepseek-flash
    py scripts/run_live.py --mode fix_tests --model deepseek-flash
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from audit import now_iso  # noqa: E402
from demo_content import TEST_FIX_TASK, UNDERSTAND_TASK  # noqa: E402
from harness import GuardedCodingHarness  # noqa: E402
from state_store import state_summary  # noqa: E402


def _load_key() -> str | None:
    key = os.environ.get("DEEPSEEK_API_KEY")
    if key:
        return key
    env_file = BASE.parent / "chapter-01" / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DEEPSEEK_API_KEY=") and not line.startswith("#"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _copy_record(h: GuardedCodingHarness, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(h.state_dir / "state.json", target / "state.json")
    shutil.copy2(h.audit.path, target / "audit.jsonl")
    for name in ("diff.patch", "acceptance.json", "answer.md"):
        p = h.state_dir / "artifacts" / name
        if p.exists():
            shutil.copy2(p, target / name)
    ev = h.state_dir / "evidence"
    if ev.exists():
        shutil.copytree(ev, target / "evidence")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["understand", "fix_tests"], default="fix_tests")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--api-base", default="https://api.deepseek.com/v1")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--evidence-dir", default=None)
    parser.add_argument("--max-steps", type=int, default=14)
    parser.add_argument("--max-tool-calls", type=int, default=30)
    parser.add_argument("--max-writes", type=int, default=5)
    parser.add_argument("--max-test-runs", type=int, default=5)
    parser.add_argument("--max-approvals", type=int, default=8)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--task", default=None)
    args = parser.parse_args(argv)
    if args.state_dir is None:
        args.state_dir = str(BASE / ".demo_state" / f"live_{args.mode}")
    if args.evidence_dir is None:
        args.evidence_dir = str(BASE / "evidence" / f"live_{args.mode}")

    key = _load_key()
    if not key:
        print("DEEPSEEK_API_KEY is missing (set env or chapter-01/.env); no live run performed.")
        return 2
    from smolagents import OpenAIServerModel

    model = OpenAIServerModel(
        model_id=args.model,
        api_base=args.api_base,
        api_key=key,
        temperature=0.0,
    )
    task = args.task or (UNDERSTAND_TASK if args.mode == "understand" else TEST_FIX_TASK)
    config = None
    if args.mode == "understand":
        config = {
            "min_citations": 2,
            "required_terms": ["fee_for", "transfer_with_fee", "InsufficientFunds"],
            "required_reads": ["src/minibank/service.py", "src/minibank/ledger.py"],
        }
    state_dir = Path(args.state_dir).resolve()
    if state_dir.exists():
        shutil.rmtree(state_dir)
    h = GuardedCodingHarness.create(
        source_repo=BASE / "demo_repo",
        state_dir=state_dir,
        task=task,
        mode=args.mode,
        config=config,
        max_steps=args.max_steps,
        max_tool_calls=args.max_tool_calls,
        max_writes=args.max_writes,
        max_test_runs=args.max_test_runs,
    )
    model_name = model.model_id
    outcome = h.run(model)
    approvals = 0
    retries = 0
    while True:
        print(f"[live] status={outcome.status} stop_reason={outcome.stop_reason} "
              f"steps={outcome.steps_used} tool_calls={outcome.tool_calls_used} "
              f"writes={outcome.writes_used} test_runs={outcome.test_runs_used}")
        if outcome.status == "WAITING_APPROVAL" and approvals < args.max_approvals:
            ap = h._select_approval(None)
            print(f"[live] approving {ap['approval_id']} {ap['tool_name']} "
                  f"path={ap['arguments_preview'].get('path')} args_digest={ap['args_digest'][:12]}")
            h.approve(approver=f"live-demo-operator:{model_name}")
            approvals += 1
            outcome = h.resume(model)
            continue
        if outcome.status == "INTERRUPTED" and retries < args.max_retries:
            retries += 1
            print(f"[live] resuming after interruption ({retries}/{args.max_retries}): {outcome.error}")
            outcome = h.resume(model)
            continue
        break

    target = Path(args.evidence_dir)
    _copy_record(h, target)
    audit_check = h.audit.verify()
    summary = {
        "model": model_name,
        "api_base": args.api_base,
        "mode": args.mode,
        "generated_at": now_iso(),
        "outcome": outcome.to_dict(),
        "state": state_summary(h.state),
        "audit_ok": audit_check.ok,
        "audit_events": audit_check.count,
        "read_files": h.state.get("reads", []),
    }
    (target / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    print(json.dumps({
        "status": outcome.status, "stop_reason": outcome.stop_reason,
        "steps_used": outcome.steps_used, "writes_used": outcome.writes_used,
        "test_runs_used": outcome.test_runs_used, "audit_ok": audit_check.ok,
        "evidence_dir": str(target),
    }, ensure_ascii=False))
    return 0 if outcome.status == "COMPLETED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
