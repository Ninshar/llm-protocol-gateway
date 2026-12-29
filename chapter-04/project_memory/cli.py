"""Command-line interface usable as an agent tool.

Examples (run from chapter-04):

  py -m project_memory.cli --db .agent-memory/project-memory.sqlite3 ^
     --project ./login_demo write --key session_test_entry --kind testing ^
     --value "{\"test_path\":\"tests/test_session.py\"}" ^
     --source "{\"file\":\"docs/testing.md\",\"locator\":\"测试入口\"}"

JSON goes to stdout, so an agent can call this as a tool without parsing prose.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from .store import (
    MemoryAlreadyExistsError,
    MemoryErrorBase,
    MemoryNotFoundError,
    ProjectMemoryStore,
)


def _decode_json_object(raw: str, field: str) -> dict[str, Any]:
    candidate = raw
    if raw.startswith("@"):
        candidate = Path(raw[1:]).read_text(encoding="utf-8")
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field} is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{field} must decode to a JSON object")
    return value


def _default_db() -> str:
    return os.environ.get(
        "PROJECT_MEMORY_DB",
        str(Path.cwd() / ".agent-memory" / "project-memory.sqlite3"),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project-memory",
        description="按项目隔离的持久化长期记忆（SQLite）",
    )
    parser.add_argument("--db", default=_default_db(), help="SQLite 文件路径")
    parser.add_argument("--project", default=".", help="项目根目录")
    commands = parser.add_subparsers(dest="action", required=True)

    write = commands.add_parser("write", help="写入一条新记忆")
    write.add_argument("--key", required=True)
    write.add_argument("--kind", default="fact")
    write.add_argument("--value", required=True, help="JSON 对象，或 @JSON 文件")
    write.add_argument(
        "--source",
        action="append",
        required=True,
        help='JSON 来源，例如 {"file":"docs/x.md","locator":"L1-L3"}；可重复',
    )

    find = commands.add_parser("find", help="按项目查找并读取记忆")
    find.add_argument("--query", help="空格分隔的 AND 关键词")
    find.add_argument("--kind")
    find.add_argument("--key")
    find.add_argument("--limit", type=int, default=20)

    read = commands.add_parser("read", help="按 key 读取一条记忆")
    read.add_argument("--key", required=True)

    update = commands.add_parser("update", help="更新一条记忆并递增 revision")
    update.add_argument("--key", required=True)
    update.add_argument("--kind")
    update.add_argument("--value", help="JSON 对象，或 @JSON 文件")
    update.add_argument("--source", action="append", help="新的来源列表，可重复")
    update.add_argument("--reason", default="updated")

    delete = commands.add_parser("delete", help="删除当前记录（保留审计快照）")
    delete.add_argument("--key", required=True)

    history = commands.add_parser("history", help="查看修订历史")
    history.add_argument("--key", required=True)
    return parser


def _emit(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: Sequence[str] | None = None) -> int:
    # Tool output is JSON; keep it UTF-8 even on a GBK Windows console.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    store = ProjectMemoryStore(args.db)
    try:
        if args.action == "write":
            record = store.write(
                args.project,
                args.key,
                _decode_json_object(args.value, "--value"),
                [_decode_json_object(raw, "--source") for raw in args.source],
                kind=args.kind,
            )
            _emit({"ok": True, "db_path": str(store.db_path), "record": record.to_dict()})
        elif args.action == "find":
            records = store.find(
                args.project,
                args.query,
                kind=args.kind,
                key=args.key,
                limit=args.limit,
            )
            _emit(
                {
                    "project": str(Path(args.project).expanduser().resolve()),
                    "count": len(records),
                    "records": [record.to_dict() for record in records],
                }
            )
        elif args.action == "read":
            _emit(store.read(args.project, args.key).to_dict())
        elif args.action == "update":
            if args.value is None and args.source is None and args.kind is None:
                parser.error("update needs --value, --source, or --kind")
            value = _decode_json_object(args.value, "--value") if args.value else None
            sources = (
                [_decode_json_object(raw, "--source") for raw in args.source]
                if args.source
                else None
            )
            record = store.update(
                args.project,
                args.key,
                value=value,
                sources=sources,
                kind=args.kind,
                reason=args.reason,
            )
            _emit({"ok": True, "record": record.to_dict()})
        elif args.action == "delete":
            record = store.delete(args.project, args.key)
            _emit({"ok": True, "deleted": record.to_dict()})
        elif args.action == "history":
            _emit({"key": args.key, "history": store.history(args.project, args.key)})
        else:  # pragma: no cover - argparse guarantees a known action
            parser.error(f"unknown action: {args.action}")
    except (MemoryAlreadyExistsError, MemoryNotFoundError, MemoryErrorBase, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
