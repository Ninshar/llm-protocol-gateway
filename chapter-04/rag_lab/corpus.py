"""Material-copy management for the RAG lab.

The delivered course corpus is treated as read-only input (corpus_initial/).
The working copy is reset from it and changed in place to 20 minutes.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path

from .config import CORPUS_DIR, CORPUS_EXTENSIONS, CORPUS_INITIAL_DIR, STALE_VALIDITY_PATTERNS


def corpus_files(corpus_dir: Path = CORPUS_DIR) -> list[Path]:
    return sorted(
        path
        for path in Path(corpus_dir).rglob("*")
        if path.is_file() and path.suffix.lower() in CORPUS_EXTENSIONS
    )


def reset_corpus(destination: Path = CORPUS_DIR) -> list[str]:
    """Replace the working copy with a clean copy of the initial materials."""

    destination = Path(destination)
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(CORPUS_INITIAL_DIR, destination)
    return [path.relative_to(destination).as_posix() for path in corpus_files(destination)]


def file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def apply_validity_update(
    corpus_dir: Path = CORPUS_DIR,
    minutes: int = 20,
    *,
    update_dates: bool = True,
    updated_date: str = "2026-12-29",
) -> list[dict]:
    """Change login-session validity from 30 to 20 minutes in the working copy.

    The 30-day "remember me" value and the 5-minute payment-session value are
    deliberately untouched.  Every other 30-minute reference in these selected
    login materials is the login-session rule and must change with it.
    """

    if minutes != 20:
        raise ValueError("this homework update is specifically 30 -> 20 minutes")
    changes: list[dict] = []
    for path in corpus_files(corpus_dir):
        before = path.read_text(encoding="utf-8")
        replacements: dict[str, int] = {}
        after = before
        for old, new in (
            ("管理后台的登录会话有效期为 30 分钟", "管理后台的登录会话有效期为 20 分钟"),
            ("30 分钟", "20 分钟"),
            ("30分钟", "20分钟"),
            ("30 * 60", "20 * 60"),
        ):
            count = after.count(old)
            if count:
                replacements[old] = count
                after = after.replace(old, new)
        if update_dates and path.suffix.lower() == ".md" and after != before:
            after, date_count = re.subn(
                r"(?m)^updated: \d{4}-\d{2}-\d{2}$",
                f"updated: {updated_date}",
                after,
            )
            if date_count:
                replacements["updated date"] = date_count
        if after != before:
            path.write_text(after, encoding="utf-8")
            changes.append(
                {
                    "file": path.relative_to(corpus_dir).as_posix(),
                    "replacements": replacements,
                    "sha256_before": file_sha256_from_text(before),
                    "sha256_after": file_sha256(path),
                }
            )
    return changes


def file_sha256_from_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stale_validity_occurrences(corpus_dir: Path = CORPUS_DIR) -> list[dict]:
    """Return remaining stale 30-minute references (should be empty after update)."""

    found: list[dict] = []
    for path in corpus_files(corpus_dir):
        text = path.read_text(encoding="utf-8")
        for pattern in STALE_VALIDITY_PATTERNS:
            for match in re.finditer(re.escape(pattern), text):
                line = text.count("\n", 0, match.start()) + 1
                found.append(
                    {
                        "file": path.relative_to(corpus_dir).as_posix(),
                        "line": line,
                        "pattern": pattern,
                    }
                )
    return found


def corpus_manifest(corpus_dir: Path = CORPUS_DIR) -> dict:
    files = []
    for path in corpus_files(corpus_dir):
        files.append(
            {
                "file": path.relative_to(corpus_dir).as_posix(),
                "bytes": path.stat().st_size,
                "sha256": file_sha256(path),
            }
        )
    return {"file_count": len(files), "files": files}
