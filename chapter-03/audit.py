"""Append-only, hash-chained audit log for the guarded harness.

Every record has the same envelope so that a decision chain can be rebuilt
from either ``run_id`` or ``tool_call_id``::

    {"seq": 1, "ts": "...", "run_id": "...", "event": "...", "stage": "gate",
     "actor": "model", "tool_call_id": "call_1", "toolCallId": "call_1",
     "rule": "invalid_arguments", "decision": "deny", "details": {...},
     "prev_hash": "...", "hash": "..."}

``audit.jsonl`` is only ever opened in append mode; the hash chain makes
after-the-fact edits detectable via :func:`verify_audit_file`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


GENESIS_HASH = "0" * 64
_SECRET_KEY_RE = re.compile(r"(secret|token|password|passwd|api[_-]?key|authorization)", re.I)
_SECRET_VALUE_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{8,}\b"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
]


class AuditIntegrityError(RuntimeError):
    """Raised when an existing audit log fails hash-chain verification."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _redact(text: str) -> str:
    out = text
    for pattern in _SECRET_VALUE_PATTERNS:
        if pattern.groups:
            out = pattern.sub(lambda m: m.group(1) + "[REDACTED]", out)
        else:
            out = pattern.sub("[REDACTED]", out)
    # Redact values of obvious secrets that happen to be in the process environment.
    for key, value in os.environ.items():
        if value and len(value) >= 8 and _SECRET_KEY_RE.search(key):
            out = out.replace(value, "[REDACTED]")
    return out


def redact(value: Any, *, max_string: int = 2000) -> Any:
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            key = str(k)
            if _SECRET_KEY_RE.search(key) and not isinstance(v, (dict, list)):
                result[key] = "[REDACTED]"
            else:
                result[key] = redact(v, max_string=max_string)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(v, max_string=max_string) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str):
        out = _redact(value)
        if len(out) > max_string:
            out = out[:max_string] + f"...<truncated {len(out) - max_string} chars>"
        return out
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _redact(str(value))[:max_string]


@dataclass
class AuditVerification:
    ok: bool
    count: int
    error: str | None = None
    last_hash: str | None = None


def _hash_record(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256((str(record.get("prev_hash", GENESIS_HASH)) + _canonical(body)).encode("utf-8")).hexdigest()


def verify_audit_file(path: str | os.PathLike[str]) -> AuditVerification:
    """Verify sequence numbers, predecessor links and record hashes."""
    path = Path(path)
    if not path.exists():
        return AuditVerification(ok=True, count=0, last_hash=GENESIS_HASH)
    prev = GENESIS_HASH
    count = 0
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError as exc:
                return AuditVerification(ok=False, count=count, error=f"line {line_no}: invalid JSON: {exc}")
            if record.get("seq") != count + 1:
                return AuditVerification(
                    ok=False,
                    count=count,
                    error=f"line {line_no}: seq={record.get('seq')} expected {count + 1}",
                )
            if record.get("prev_hash") != prev:
                return AuditVerification(ok=False, count=count, error=f"line {line_no}: prev_hash mismatch")
            expected = _hash_record(record)
            if record.get("hash") != expected:
                return AuditVerification(ok=False, count=count, error=f"line {line_no}: hash mismatch")
            prev = record["hash"]
            count += 1
    return AuditVerification(ok=True, count=count, last_hash=prev)


class AuditLog:
    def __init__(self, path: str | os.PathLike[str], run_id: str):
        self.path = Path(path)
        self.run_id = run_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._seq = 0
        self._last_hash = GENESIS_HASH
        if self.path.exists():
            verification = verify_audit_file(self.path)
            if not verification.ok:
                raise AuditIntegrityError(f"audit chain corrupted: {verification.error}")
            self._seq = verification.count
            self._last_hash = verification.last_hash or GENESIS_HASH

    @property
    def last_hash(self) -> str:
        return self._last_hash

    def append(
        self,
        *,
        event: str,
        stage: str,
        actor: str,
        tool_call_id: str | None = None,
        rule: str | None = None,
        decision: str | None = None,
        details: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        with self._lock:
            seq = self._seq + 1
            record: dict[str, Any] = {
                "seq": seq,
                "ts": now_iso(),
                "run_id": self.run_id,
                "event": event,
                "stage": stage,
                "actor": actor,
                "tool_call_id": tool_call_id,
                "toolCallId": tool_call_id,
                "rule": rule,
                "decision": decision,
                "details": redact(details or {}),
                "prev_hash": self._last_hash,
            }
            # Optional, already-small structured extras kept at the envelope level.
            for key, value in extra.items():
                if key not in record:
                    record[key] = redact(value)
            record["hash"] = _hash_record(record)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._seq = seq
            self._last_hash = record["hash"]
            return record

    def events(
        self,
        *,
        run_id: str | None = None,
        tool_call_id: str | None = None,
        stage: str | None = None,
        event: str | None = None,
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if not self.path.exists():
            return result
        with self._lock, self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                if run_id is not None and record.get("run_id") != run_id:
                    continue
                if tool_call_id is not None and record.get("tool_call_id") != tool_call_id:
                    continue
                if stage is not None and record.get("stage") != stage:
                    continue
                if event is not None and record.get("event") != event:
                    continue
                result.append(record)
        return result

    def verify(self) -> AuditVerification:
        return verify_audit_file(self.path)


def load_events(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
