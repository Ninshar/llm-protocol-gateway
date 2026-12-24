"""Durable run state: plan, steps, evidence, budget, approvals and stop reason."""

from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RunStatus(str, Enum):
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    APPROVED = "APPROVED"
    INTERRUPTED = "INTERRUPTED"
    COMPLETED = "COMPLETED"
    STOPPED = "STOPPED"
    CONFLICT = "CONFLICT"


class StopReason(str, Enum):
    VERIFIED = "VERIFIED"
    MAX_STEPS = "MAX_STEPS"
    MAX_TOOL_CALLS = "MAX_TOOL_CALLS"
    MAX_WRITES = "MAX_WRITES"
    MAX_TEST_RUNS = "MAX_TEST_RUNS"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    APPROVAL_REJECTED = "APPROVAL_REJECTED"
    MODEL_INTERRUPTED = "MODEL_INTERRUPTED"
    UNKNOWN_RESULT = "UNKNOWN_RESULT"
    WORKSPACE_CHANGED = "WORKSPACE_CHANGED"


DEFAULT_BUDGET_LIMITS = {
    "max_steps": 8,
    "max_tool_calls": 20,
    "max_writes": 3,
    "max_test_runs": 4,
}


def new_budget(limits: dict[str, int] | None = None) -> dict[str, int]:
    merged = dict(DEFAULT_BUDGET_LIMITS)
    if limits:
        merged.update({k: int(v) for k, v in limits.items() if k.startswith("max_")})
    budget: dict[str, int] = dict(merged)
    for limit_key in list(merged):
        if limit_key.startswith("max_"):
            budget[limit_key.replace("max_", "") + "_used"] = 0
    # Convenient canonical names used throughout the code.
    budget.setdefault("steps_used", 0)
    budget.setdefault("tool_calls_used", 0)
    budget.setdefault("writes_used", 0)
    budget.setdefault("test_runs_used", 0)
    return budget


def new_state(
    *,
    run_id: str,
    task: str,
    mode: str,
    workspace_fingerprint: str,
    config: dict[str, Any] | None = None,
    budget_limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    ts = now_iso()
    return {
        "schema_version": 1,
        "run_id": run_id,
        "task": task,
        "mode": mode,
        "status": RunStatus.READY.value,
        "stop_reason": None,
        "created_at": ts,
        "updated_at": ts,
        "plan": {"goal": task, "text": None, "history": []},
        "steps": [],
        "evidence": [],
        "deliverables": [],
        "budget": new_budget(budget_limits),
        "approvals": [],
        "pending_approval_id": None,
        "approval_seq": 0,
        "executed_actions": {},
        "duplicate_window": {"key": None, "count": 0},
        "inflight": None,
        "unknown_results": [],
        "checkpoints": [],
        "next_checkpoint_seq": 1,
        "last_checkpoint_id": None,
        "transcript": [],
        "reads": [],
        "evidence_seq": 0,
        "test_run_seq": 0,
        "final_answer": None,
        "final_answer_rejections": [],
        "resume_count": 0,
        "last_error": None,
        "conflict": None,
        "baseline_tests": None,
        "workspace_fingerprint": workspace_fingerprint,
        "config": config or {},
    }


def atomic_write_text(path: str | os.PathLike[str], text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_json(path: str | os.PathLike[str], obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n")


class StateStore:
    """JSON state file with atomic replacement on every save."""

    def __init__(self, path: str | os.PathLike[str], state: dict[str, Any] | None = None):
        self.path = Path(path)
        self._state = state
        self._lock = threading.RLock()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> dict[str, Any]:
        with self._lock:
            self._state = json.loads(self.path.read_text(encoding="utf-8"))
            return self._state

    @property
    def state(self) -> dict[str, Any]:
        if self._state is None:
            self.load()
        assert self._state is not None
        return self._state

    @state.setter
    def state(self, value: dict[str, Any]) -> None:
        self._state = value

    def save(self, state: dict[str, Any] | None = None) -> None:
        with self._lock:
            if state is not None:
                self._state = state
            assert self._state is not None
            self._state["updated_at"] = now_iso()
            atomic_write_json(self.path, self._state)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.state)

    def replace(self, state: dict[str, Any]) -> None:
        with self._lock:
            self._state = state
            self.save()


def new_run_id() -> str:
    return "run-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]


def state_summary(state: dict[str, Any]) -> dict[str, Any]:
    """Small, human-readable summary used by demos and evidence files."""
    budget = state.get("budget", {})
    return {
        "run_id": state.get("run_id"),
        "task": state.get("task"),
        "mode": state.get("mode"),
        "status": state.get("status"),
        "stop_reason": state.get("stop_reason"),
        "steps_used": budget.get("steps_used"),
        "tool_calls_used": budget.get("tool_calls_used"),
        "writes_used": budget.get("writes_used"),
        "test_runs_used": budget.get("test_runs_used"),
        "evidence": len(state.get("evidence", [])),
        "valid_evidence": sum(1 for e in state.get("evidence", []) if e.get("valid")),
        "deliverables": state.get("deliverables", []),
        "checkpoints": len(state.get("checkpoints", [])),
        "approvals": [
            {
                "approval_id": a.get("approval_id"),
                "tool_name": a.get("tool_name"),
                "status": a.get("status"),
                "workspace_fingerprint": a.get("workspace_fingerprint"),
            }
            for a in state.get("approvals", [])
        ],
        "unknown_results": state.get("unknown_results", []),
        "final_answer_rejections": state.get("final_answer_rejections", []),
    }
