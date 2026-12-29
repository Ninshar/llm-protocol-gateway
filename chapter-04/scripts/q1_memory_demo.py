"""Run the three-session project-memory exercise and keep its evidence.

Phase 1 and phase 2 are separate Python processes.  Phase 3 also runs in a
separate process after the session test is physically moved to tests/auth/.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

CHAPTER_DIR = Path(__file__).resolve().parents[1]
if str(CHAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(CHAPTER_DIR))

from project_memory import ProjectMemoryStore  # noqa: E402

PROJECT_ROOT = CHAPTER_DIR / "login_demo"
DB_PATH = CHAPTER_DIR / ".agent-memory" / "project-memory.sqlite3"
EVIDENCE_DIR = CHAPTER_DIR / "evidence"
DOC_PATH = PROJECT_ROOT / "docs" / "testing.md"
KEY = "session_test_entry"
STAGE_REL = "tests/test_session.py"
MIGRATED_REL = "tests/auth/test_session.py"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def render_testing_doc(test_rel: str) -> str:
    # Import the single renderer used by the worker so reset and update agree.
    from scripts.q1_memory_phase import render_testing_doc as render

    return render(test_rel)


def reset_scenario() -> None:
    """Restore the initial 1-test-file layout so the demo is reproducible."""

    staged = PROJECT_ROOT / STAGE_REL
    migrated = PROJECT_ROOT / MIGRATED_REL
    if not migrated.exists() and not staged.exists():
        raise RuntimeError("neither the staged nor the migrated session test exists")
    if staged.exists():
        staged.unlink()
    if not migrated.exists():
        raise RuntimeError("migrated test is missing; cannot reset demo")
    migrated.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(migrated, staged)
    migrated.unlink()
    DOC_PATH.parent.mkdir(parents=True, exist_ok=True)
    DOC_PATH.write_text(render_testing_doc(STAGE_REL), encoding="utf-8")
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(DB_PATH) + suffix)
        if candidate.exists():
            candidate.unlink()
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)


def run_phase(phase: str) -> tuple[str, int]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(CHAPTER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUTF8"] = "1"
    completed = subprocess.run(
        [sys.executable, "-m", "scripts.q1_memory_phase", phase],
        cwd=CHAPTER_DIR,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    output = (completed.stdout + completed.stderr).strip()
    if output:
        print(output)
    return output, completed.returncode


def main() -> int:
    print("=" * 78)
    print("第一题：项目长期记忆（写入 → 全新进程读取 → 迁移并更新）")
    print("=" * 78)
    reset_scenario()
    print(f"[RESET] 已恢复初始场景：{STAGE_REL}；SQLite 已清空")
    phases = [
        ("init", "q1_phase1_write.log", "Phase 1 · 建库并写入长期记忆"),
        ("fresh", "q1_phase2_fresh.log", "Phase 2 · 全新会话读取并核对"),
        ("migrate", "q1_phase3_update.log", "Phase 3 · 项目变化后更新旧记录"),
    ]
    outputs: dict[str, str] = {}
    for phase, filename, title in phases:
        print("\n" + "-" * 78)
        print(title)
        print("-" * 78)
        output, returncode = run_phase(phase)
        outputs[phase] = output
        (EVIDENCE_DIR / filename).write_text(output + "\n", encoding="utf-8")
        if returncode != 0:
            print(f"[FAILED] phase={phase}, exit={returncode}", file=sys.stderr)
            return 1

    store = ProjectMemoryStore(DB_PATH)
    final = store.read(PROJECT_ROOT, KEY)
    history = store.history(PROJECT_ROOT, KEY)
    final_test = PROJECT_ROOT / final.value["test_path"]
    if final.value["test_path"] != MIGRATED_REL:
        raise RuntimeError("final memory was not updated to the migrated path")
    if not final_test.exists():
        raise RuntimeError(f"final recorded test file is missing: {final_test}")
    if len(history) != 2 or [item["action"] for item in history] != ["write", "update"]:
        raise RuntimeError("expected exactly one write and one update in revision history")
    combined = "\n\n".join(outputs[phase] for phase, _, _ in phases)
    (EVIDENCE_DIR / "q1_memory_session.log").write_text(combined + "\n", encoding="utf-8")
    evidence = {
        "generated_at": now_iso(),
        "db_path": str(DB_PATH),
        "project": str(PROJECT_ROOT.resolve()),
        "processes_are_separate": True,
        "final_record": final.to_dict(),
        "history": history,
        "initial_test_file_remains": (PROJECT_ROOT / STAGE_REL).exists(),
        "final_test_file_exists": final_test.exists(),
        "phases": [
            {"phase": phase, "log": filename} for phase, filename, _ in phases
        ],
    }
    (EVIDENCE_DIR / "q1_memory_session.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("\n" + "=" * 78)
    print(f"[DONE] revision={final.revision} · path={final.value['test_path']}")
    print(f"[DONE] DB={DB_PATH}")
    print(f"[DONE] 旧测试路径仍存在？{(PROJECT_ROOT / STAGE_REL).exists()}")
    print(f"[EVIDENCE] {EVIDENCE_DIR / 'q1_memory_session.json'}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
