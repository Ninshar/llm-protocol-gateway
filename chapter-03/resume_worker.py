"""Fresh-process resume worker used by tests/demos for C3 recovery evidence.

Run with:
    py resume_worker.py --state-dir <run_state> --actions-file <script.json> --out-file <result.json>

It loads the durable run state in a brand-new Python process, replays the
persisted transcript into a new GuardedToolCallingAgent, resumes with a
FakeModel action script, and writes a small JSON result summary.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from fake_model import FakeModel  # noqa: E402
from harness import GuardedCodingHarness  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--actions-file", required=True)
    parser.add_argument("--out-file", required=True)
    args = parser.parse_args(argv)
    actions = json.loads(Path(args.actions_file).read_text(encoding="utf-8"))
    h = GuardedCodingHarness.load(args.state_dir)
    model = FakeModel(actions)
    outcome = h.resume(model)
    info = {
        "pid": os.getpid(),
        "run_id": h.state["run_id"],
        "status": outcome.status,
        "stop_reason": outcome.stop_reason,
        "steps_used": outcome.steps_used,
        "tool_calls_used": outcome.tool_calls_used,
        "writes_used": outcome.writes_used,
        "test_runs_used": outcome.test_runs_used,
        "resume_count": h.state.get("resume_count"),
        "seen_prior_context": bool(model.seen_texts and "fee_for" in model.seen_texts[0]),
        "audit_ok": h.audit.verify().ok,
        "audit_events": h.audit.verify().count,
    }
    Path(args.out_file).write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(info, ensure_ascii=False))
    return 0 if outcome.status == "COMPLETED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
