"""One phase of the project-memory demonstration.

Each invocation is a fresh OS process, so phase 2 can only succeed by reading
state from SQLite; no Python variables carry over from phase 1.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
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
DOC_PATH = PROJECT_ROOT / "docs" / "testing.md"
KEY = "session_test_entry"
KIND = "testing"
MIGRATED_REL = "tests/auth/test_session.py"
STAGE_REL = "tests/test_session.py"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def render_testing_doc(test_rel: str) -> str:
    command = f"py -m pytest {test_rel} -q"
    return f"""# 登录会话测试说明

> 本文是项目长期记忆的来源文档。测试位置迁移时，必须同步更新测试文件路径和运行命令。

## 测试入口

- 测试文件：`{test_rel}`
- 运行命令：`{command}`
- 前置构建：`npm run build`（pytest fixture 会自动执行）
- 运行目录：`login_demo/`

## 覆盖范围

- 访问令牌签发与解析往返，令牌格式为 `demo-token.<base64url>`。
- 非法令牌、缺失前缀、错误格式应被解析器拒绝。
- 正确口令登录返回公开用户信息和会话令牌；未知用户、错误口令被拒绝。
- 认证中间件接受合法 `Bearer` 令牌，拒绝缺失、错误方案和非法令牌。

## 实现方式

测试通过 Node 调用 `npm run build` 生成的 `dist/` 模块，直接验证 TypeScript
实现，不在 Python 中复制业务逻辑。`pytest` 仅作为测试驱动。
"""


def read_documented_entry() -> tuple[str, str]:
    text = DOC_PATH.read_text(encoding="utf-8")
    test_match = re.search(r"^- 测试文件：`([^`]+)`", text, flags=re.MULTILINE)
    command_match = re.search(r"^- 运行命令：`([^`]+)`", text, flags=re.MULTILINE)
    if not test_match or not command_match:
        raise RuntimeError("docs/testing.md is missing the documented test path/command")
    test_rel, command = test_match.group(1), command_match.group(1)
    expected = f"py -m pytest {test_rel} -q"
    if command != expected:
        raise RuntimeError(f"documented command {command!r} does not match {expected!r}")
    return test_rel, command


def run_session_tests(test_rel: str) -> dict:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            test_rel,
            "-q",
            "--disable-warnings",
            "-p",
            "no:anyio",
            "-p",
            "no:cacheprovider",
        ],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    output = (completed.stdout + completed.stderr).strip()
    print(output)
    if completed.returncode != 0:
        raise RuntimeError(f"session tests failed (exit {completed.returncode}): {test_rel}")
    match = re.search(r"(\d+) passed", output)
    if not match:
        raise RuntimeError(f"could not read passed count from pytest output: {output!r}")
    summary = match.group(0)
    passed = int(match.group(1))
    return {
        "test_path": test_rel,
        "run_command": f"py -m pytest {test_rel} -q",
        "executed_via": f"{Path(sys.executable).name} -m pytest {test_rel} -q",
        "exit_code": completed.returncode,
        "passed": passed,
        "summary": summary,
        "ran_at": now_iso(),
    }


def source_entries(test_rel: str) -> list[dict[str, str]]:
    docs_text = DOC_PATH.read_text(encoding="utf-8")
    command_line = next(
        line.strip("- ").strip()
        for line in docs_text.splitlines()
        if line.startswith("- 运行命令：")
    )
    docs_source = {
        "file": "docs/testing.md",
        "locator": "## 测试入口",
        "excerpt": command_line,
        "sha256": hashlib.sha256(DOC_PATH.read_bytes()).hexdigest(),
    }
    test_path = PROJECT_ROOT / test_rel
    test_text = test_path.read_text(encoding="utf-8")
    test_names = re.findall(r"^def (test_[A-Za-z0-9_]+)\(", test_text, flags=re.MULTILINE)
    test_source = {
        "file": test_rel,
        "locator": "登录会话回归用例",
        "excerpt": ", ".join(test_names),
        "sha256": hashlib.sha256(test_path.read_bytes()).hexdigest(),
    }
    return [docs_source, test_source]


def phase_init() -> None:
    print(f"[PHASE 1] 写入项目长期记忆 · PID {os.getpid()} · {now_iso()}")
    print(f"[PROJECT] {PROJECT_ROOT}")
    if not DOC_PATH.exists():
        raise RuntimeError(f"missing test documentation: {DOC_PATH}")
    test_rel, command = read_documented_entry()
    print(f"[READ] docs/testing.md -> test_path={test_rel}")
    print(f"[READ] docs/testing.md -> run_command={command}")
    if test_rel != STAGE_REL:
        raise RuntimeError(f"expected initial test path {STAGE_REL}, got {test_rel}")
    test_file = PROJECT_ROOT / test_rel
    print(f"[CHECK] source test file exists: {test_file.exists()} · {test_file}")
    if not test_file.exists():
        raise RuntimeError(f"missing source test file: {test_file}")
    print("[RUN] initial session test command")
    run = run_session_tests(test_rel)
    print(f"[RUN RESULT] exit_code={run['exit_code']} · {run['summary']}")
    value = {
        "title": "登录会话测试入口",
        "test_path": test_rel,
        "run_command": command,
        "test_file_exists": True,
        "last_run": {
            "exit_code": run["exit_code"],
            "passed": run["passed"],
            "summary": run["summary"],
            "ran_at": run["ran_at"],
        },
        "notes": "测试由 pytest 驱动，经 Node 调用编译后的会话模块；测试说明与测试文件一并记录为来源。",
    }
    store = ProjectMemoryStore(DB_PATH)
    record = store.write(PROJECT_ROOT, KEY, value, source_entries(test_rel), kind=KIND)
    print(f"[SAVED] {store.db_path}")
    print(f"[MEMORY] key={record.key} · kind={record.kind} · revision={record.revision} · id={record.id}")
    print(f"[SOURCE 1] docs/testing.md · ## 测试入口")
    print(f"[SOURCE 2] {test_rel} · 登录会话回归用例")
    print(f"[VALUE] test_path={record.value['test_path']}")
    print(f"[VALUE] run_command={record.value['run_command']}")


def phase_fresh() -> None:
    print(f"[PHASE 2] 全新进程读取记忆 · PID {os.getpid()} · {now_iso()}")
    store = ProjectMemoryStore(DB_PATH)
    print(f"[OPEN] {store.db_path}")
    print("[STATE] 本进程未写入任何记忆；所有字段均从 SQLite 重新读取")
    records = store.find(PROJECT_ROOT, query="登录会话 测试 入口", kind=KIND, limit=5)
    print(f"[FIND] project={PROJECT_ROOT}")
    print(f"[FIND] query='登录会话 测试 入口' · kind={KIND} -> {len(records)} record(s)")
    if len(records) != 1:
        raise RuntimeError(f"expected exactly one memory record, found {len(records)}")
    record = records[0]
    value = record.value
    test_path = PROJECT_ROOT / value["test_path"]
    docs_path = PROJECT_ROOT / "docs" / "testing.md"
    print(f"[MEMORY] key={record.key} · revision={record.revision} · updated_at={record.updated_at}")
    print(f"[ENTRY] test_path={value['test_path']}")
    print(f"[ENTRY] run_command={value['run_command']}")
    print(f"[VERIFY] test file exists: {test_path.exists()} · {test_path}")
    print(f"[VERIFY] source doc exists: {docs_path.exists()} · {docs_path}")
    print(f"[LAST RUN] exit_code={value['last_run']['exit_code']} · {value['last_run']['summary']}")
    for source in record.sources:
        print(f"[SOURCE] {source['file']} · {source.get('locator', '')}")
    if not test_path.exists():
        raise RuntimeError(f"recorded test path does not exist: {test_path}")
    if not docs_path.exists():
        raise RuntimeError(f"recorded source docs do not exist: {docs_path}")


def phase_migrate() -> None:
    print(f"[PHASE 3] 迁移测试并更新长期记忆 · PID {os.getpid()} · {now_iso()}")
    store = ProjectMemoryStore(DB_PATH)
    old_record = store.read(PROJECT_ROOT, KEY)
    old_rel = old_record.value["test_path"]
    old_abs = PROJECT_ROOT / old_rel
    new_abs = PROJECT_ROOT / MIGRATED_REL
    print(f"[BEFORE] revision={old_record.revision} · test_path={old_rel}")
    if old_rel != STAGE_REL or not old_abs.exists():
        raise RuntimeError(f"expected staged test at {old_abs}, record says {old_rel}")
    new_abs.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_abs), str(new_abs))
    print(f"[MIGRATE] {old_rel} -> {MIGRATED_REL}")
    DOC_PATH.write_text(render_testing_doc(MIGRATED_REL), encoding="utf-8")
    print(f"[DOCS] docs/testing.md 已同步为 {MIGRATED_REL}")
    documented_rel, command = read_documented_entry()
    if documented_rel != MIGRATED_REL:
        raise RuntimeError("docs/testing.md was not updated to the migrated path")
    print("[RUN] migrated session test command")
    run = run_session_tests(MIGRATED_REL)
    print(f"[RUN RESULT] exit_code={run['exit_code']} · {run['summary']}")
    value = {
        "title": "登录会话测试入口",
        "test_path": MIGRATED_REL,
        "run_command": command,
        "test_file_exists": True,
        "migrated_from": old_rel,
        "last_run": {
            "exit_code": run["exit_code"],
            "passed": run["passed"],
            "summary": run["summary"],
            "ran_at": run["ran_at"],
        },
        "notes": "测试已迁移到 tests/auth/，测试说明与长期记忆按实际运行结果同步更新。",
    }
    record = store.update(
        PROJECT_ROOT,
        KEY,
        value=value,
        sources=source_entries(MIGRATED_REL),
        kind=KIND,
        reason="session test moved to tests/auth/test_session.py; docs and test command updated",
    )
    print(f"[UPDATED] revision {old_record.revision} -> {record.revision} · updated_at={record.updated_at}")
    print(f"[VALUE] test_path={record.value['test_path']}")
    print(f"[VALUE] run_command={record.value['run_command']}")
    print(f"[SAVED] {store.db_path}")
    print(f"[SOURCE 1] docs/testing.md · ## 测试入口")
    print(f"[SOURCE 2] {MIGRATED_REL} · 登录会话回归用例")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=["init", "fresh", "migrate"])
    args = parser.parse_args()
    {"init": phase_init, "fresh": phase_fresh, "migrate": phase_migrate}[args.phase]()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
