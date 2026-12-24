"""GuardedCodingHarness: assembles smolagents model/tools with gate, sandbox,
state store, checkpoint manager and audit into one recoverable run loop."""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from audit import AuditLog, now_iso
from checkpoint import CheckpointManager
from gate import (
    Gate,
    GateResult,
    HarnessStateError,
    ToolSpec,
    current_tool_call_id,
)
from sandbox import (
    Sandbox,
    SandboxViolation,
    canonical_json,
    manifest_fingerprint,
    tree_fingerprint,
    tree_manifest,
)
from state_store import (
    DEFAULT_BUDGET_LIMITS,
    RunStatus,
    StateStore,
    StopReason,
    atomic_write_json,
    atomic_write_text,
    new_run_id,
    new_state,
)
from tools import build_tool_specs


class FinalAnswerRejected(Exception):
    """Raised to smolagents' final_answer_checks so the loop can continue."""


class SimulatedCrash(BaseException):
    """Test helper: a process-death analogue that bypasses normal exception handling."""


COPY_IGNORE = shutil.ignore_patterns(
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "*.pyc", "*.pyo", ".deps", ".tmp",
)


def default_config() -> dict[str, Any]:
    return {
        "test_command": [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            "--tb=short", "tests",
        ],
        "timeout_s": 30.0,
        "output_limit_chars": 12000,
        "writable_prefixes": ["src/"],
        "writable_suffixes": [".py"],
        "pythonpaths": ["src"],
        "min_citations": 2,
        "required_terms": [],
        "required_reads": [],
        "auto_baseline_tests": True,
        "max_identical_calls": 2,
    }


def normalize_config(config: dict[str, Any] | None) -> dict[str, Any]:
    merged = default_config()
    if config:
        merged.update(config)
    for key in ("test_command", "writable_prefixes", "writable_suffixes", "pythonpaths",
                "required_terms", "required_reads"):
        merged[key] = list(merged.get(key) or [])
    return merged


def parse_pytest_summary(output: str) -> dict[str, int]:
    """Parse pytest's final summary line, e.g. ``1 failed, 3 passed in 0.08s``."""
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for line in reversed((output or "").splitlines()):
        if not re.search(r"\b(passed|failed|errors?|skipped)\b", line):
            continue
        if " in " not in line and not re.search(r"=\s*\d", line):
            continue
        found = re.findall(r"(\d+)\s+(passed|failed|errors?|skipped|deselected|xfailed|xpassed)", line)
        if not found:
            continue
        for num, word in found:
            key = "errors" if word.startswith("error") else word
            counts[key] = int(num)
        break
    return counts


@dataclass
class RunOutcome:
    status: str
    stop_reason: str | None
    run_id: str
    completed: bool
    steps_used: int
    tool_calls_used: int
    writes_used: int
    test_runs_used: int
    final_answer: Any = None
    error: str | None = None
    pending_approval_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "stop_reason": self.stop_reason,
            "run_id": self.run_id,
            "completed": self.completed,
            "steps_used": self.steps_used,
            "tool_calls_used": self.tool_calls_used,
            "writes_used": self.writes_used,
            "test_runs_used": self.test_runs_used,
            "final_answer": self.final_answer,
            "error": self.error,
            "pending_approval_id": self.pending_approval_id,
        }


class GuardedCodingHarness:
    def __init__(
        self,
        *,
        state_dir: Path,
        workspace: Path,
        baseline_dir: Path,
        store: StateStore,
        audit: AuditLog,
        sandbox: Sandbox,
        checkpoints: CheckpointManager,
        gate: Gate,
        specs: dict[str, ToolSpec],
        config: dict[str, Any],
        mode: str,
        hooks: dict[str, Any] | None,
    ):
        self.state_dir = state_dir
        self.workspace = workspace
        self.baseline_dir = baseline_dir
        self.store = store
        self.audit = audit
        self.sandbox = sandbox
        self.checkpoints = checkpoints
        self.gate = gate
        self.specs = specs
        self.config = config
        self.mode = mode
        self.hooks = dict(hooks or {})
        self._lock = threading.RLock()
        self._active_agent: Any = None
        self.handlers = {
            "list_files": self._handle_list_files,
            "read_file": self._handle_read_file,
            "search_code": self._handle_search_code,
            "show_diff": self._handle_show_diff,
            "update_plan": self._handle_update_plan,
            "run_tests": self._handle_run_tests,
            "write_file": self._handle_write_file,
            "final_answer": self._handle_final_answer,
        }

    # ------------------------------------------------------------ construction
    @classmethod
    def create(
        cls,
        *,
        source_repo: str | os.PathLike[str],
        state_dir: str | os.PathLike[str],
        task: str,
        mode: str = "fix_tests",
        config: dict[str, Any] | None = None,
        max_steps: int = 8,
        max_tool_calls: int = 20,
        max_writes: int = 3,
        max_test_runs: int = 4,
        hooks: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> "GuardedCodingHarness":
        if mode not in ("fix_tests", "understand"):
            raise ValueError("mode must be 'fix_tests' or 'understand'")
        source = Path(source_repo).resolve()
        if not source.is_dir():
            raise ValueError(f"source_repo is not a directory: {source}")
        state_dir = Path(state_dir).resolve()
        if state_dir == source or state_dir.is_relative_to(source):
            raise ValueError("state_dir must be outside the source repository")
        if state_dir.exists() and any(state_dir.iterdir()):
            raise FileExistsError(f"state_dir is not empty: {state_dir}")
        state_dir.mkdir(parents=True, exist_ok=True)
        workspace = state_dir / "workspace"
        baseline_dir = state_dir / "baseline"
        shutil.copytree(source, workspace, ignore=COPY_IGNORE)
        shutil.copytree(source, baseline_dir, ignore=COPY_IGNORE)
        cfg = normalize_config(config)
        run_id = run_id or new_run_id()
        sandbox = Sandbox(
            workspace,
            allowed_commands=[cfg["test_command"]],
            timeout_s=cfg["timeout_s"],
            output_limit_chars=cfg["output_limit_chars"],
            writable_prefixes=cfg["writable_prefixes"],
            writable_suffixes=cfg["writable_suffixes"],
        )
        fp = sandbox.workspace_fingerprint()
        budget_limits = {
            "max_steps": int(max_steps),
            "max_tool_calls": int(max_tool_calls),
            "max_writes": int(max_writes),
            "max_test_runs": int(max_test_runs),
        }
        state = new_state(
            run_id=run_id, task=task, mode=mode, workspace_fingerprint=fp,
            config=cfg, budget_limits=budget_limits,
        )
        store = StateStore(state_dir / "state.json", state)
        store.save()
        audit = AuditLog(state_dir / "audit.jsonl", run_id)
        audit.append(
            event="harness_created", stage="harness", actor="harness",
            rule="initialize", decision="allow",
            details={
                "mode": mode,
                "task_preview": task[:500],
                "workspace_fingerprint": fp,
                "budget_limits": budget_limits,
                "config": cfg,
            },
        )
        checkpoints = CheckpointManager(state_dir, workspace)
        specs = build_tool_specs(include_write=(mode == "fix_tests"))
        gate = Gate(
            store=store, audit=audit, sandbox=sandbox, specs=specs,
            workspace_fingerprint=sandbox.workspace_fingerprint,
            hooks=hooks, max_identical_calls=cfg["max_identical_calls"],
        )
        h = cls(
            state_dir=state_dir, workspace=workspace, baseline_dir=baseline_dir,
            store=store, audit=audit, sandbox=sandbox, checkpoints=checkpoints,
            gate=gate, specs=specs, config=cfg, mode=mode, hooks=hooks,
        )
        checkpoints.create(store, "initialized", audit)
        if cfg["auto_baseline_tests"] and mode == "fix_tests":
            h._run_baseline_tests()
        return h

    @classmethod
    def load(
        cls,
        state_dir: str | os.PathLike[str],
        *,
        hooks: dict[str, Any] | None = None,
    ) -> "GuardedCodingHarness":
        state_dir = Path(state_dir).resolve()
        store = StateStore(state_dir / "state.json")
        state = store.load()
        run_id = state["run_id"]
        audit = AuditLog(state_dir / "audit.jsonl", run_id)
        cfg = normalize_config(state.get("config"))
        workspace = state_dir / "workspace"
        baseline_dir = state_dir / "baseline"
        sandbox = Sandbox(
            workspace,
            allowed_commands=[cfg["test_command"]],
            timeout_s=cfg["timeout_s"],
            output_limit_chars=cfg["output_limit_chars"],
            writable_prefixes=cfg["writable_prefixes"],
            writable_suffixes=cfg["writable_suffixes"],
        )
        specs = build_tool_specs(include_write=(state.get("mode") == "fix_tests"))
        gate = Gate(
            store=store, audit=audit, sandbox=sandbox, specs=specs,
            workspace_fingerprint=sandbox.workspace_fingerprint,
            hooks=hooks, max_identical_calls=cfg["max_identical_calls"],
        )
        checkpoints = CheckpointManager(state_dir, workspace)
        h = cls(
            state_dir=state_dir, workspace=workspace, baseline_dir=baseline_dir,
            store=store, audit=audit, sandbox=sandbox, checkpoints=checkpoints,
            gate=gate, specs=specs, config=cfg, mode=state["mode"], hooks=hooks,
        )
        h._recover_on_load()
        return h

    # ----------------------------------------------------------- state helpers
    @property
    def state(self) -> dict[str, Any]:
        return self.store.state

    def outcome(self) -> RunOutcome:
        st = self.state
        budget = st["budget"]
        return RunOutcome(
            status=st.get("status"),
            stop_reason=st.get("stop_reason"),
            run_id=st.get("run_id"),
            completed=st.get("status") == RunStatus.COMPLETED.value,
            steps_used=int(budget.get("steps_used", 0)),
            tool_calls_used=int(budget.get("tool_calls_used", 0)),
            writes_used=int(budget.get("writes_used", 0)),
            test_runs_used=int(budget.get("test_runs_used", 0)),
            final_answer=st.get("final_answer"),
            error=st.get("last_error"),
            pending_approval_id=st.get("pending_approval_id"),
        )

    def _audit_transition(
        self, old_status: str, old_reason: str | None, new_status: str,
        new_reason: str | None, *, actor: str = "harness", tool_call_id: str | None = None,
        rule: str = "state_transition", details: dict[str, Any] | None = None,
    ) -> None:
        payload = {"from": old_status, "to": new_status, "from_reason": old_reason, "to_reason": new_reason}
        if details:
            payload.update(details)
        self.audit.append(
            event="state_transition", stage="state", actor="harness", tool_call_id=tool_call_id,
            rule=rule, decision="allow", details={**payload, "trigger_actor": actor},
        )

    def _set_status(self, new_status: RunStatus | str, stop_reason: StopReason | str | None, *, rule: str, actor: str = "harness", tool_call_id: str | None = None, details: dict[str, Any] | None = None) -> None:
        st = self.state
        old = st.get("status")
        old_reason = st.get("stop_reason")
        new_value = new_status.value if isinstance(new_status, RunStatus) else str(new_status)
        reason_value = stop_reason.value if isinstance(stop_reason, StopReason) else stop_reason
        if old == new_value and old_reason == reason_value:
            return
        st["status"] = new_value
        st["stop_reason"] = reason_value
        self._audit_transition(old, old_reason, new_value, reason_value, actor=actor, tool_call_id=tool_call_id, rule=rule, details=details)

    # ------------------------------------------------------------- recovery
    def _check_workspace_or_conflict(self, trigger: str) -> bool:
        current = self.sandbox.workspace_fingerprint()
        if current == self.state.get("workspace_fingerprint"):
            return True
        self._mark_conflict(expected=self.state.get("workspace_fingerprint"), actual=current, trigger=trigger)
        return False

    def _mark_conflict(self, *, expected: str | None, actual: str, trigger: str) -> None:
        st = self.state
        ts = now_iso()
        old_status = st.get("status")
        old_reason = st.get("stop_reason")
        for ev in st.get("evidence", []):
            if ev.get("valid") and ev.get("workspace_fingerprint") != actual:
                ev["valid"] = False
                ev["invalidated_reason"] = "WORKSPACE_CHANGED"
                ev["invalidated_at"] = ts
                self.audit.append(
                    event="evidence_invalidated", stage="state", actor="harness",
                    tool_call_id=None, rule="workspace_fingerprint_mismatch", decision="invalidate",
                    details={"evidence_id": ev.get("evidence_id"), "old_fingerprint": ev.get("workspace_fingerprint"), "new_fingerprint": actual},
                )
        for ap in st.get("approvals", []):
            if ap.get("status") in ("PENDING", "APPROVED", "CONSUMING"):
                ap["status"] = "INVALIDATED"
                ap["invalidated_at"] = ts
                ap["invalidated_reason"] = "WORKSPACE_CHANGED"
                self.audit.append(
                    event="approval_invalidated", stage="approval", actor="harness",
                    tool_call_id=ap.get("tool_call_id"), rule="workspace_fingerprint_mismatch",
                    decision="invalidate",
                    details={"approval_id": ap.get("approval_id"), "old_fingerprint": ap.get("workspace_fingerprint"), "new_fingerprint": actual},
                )
        st["pending_approval_id"] = None
        st["conflict"] = {
            "expected_fingerprint": expected,
            "actual_fingerprint": actual,
            "detected_at": ts,
            "trigger": trigger,
            "previous_status": old_status,
            "previous_stop_reason": old_reason,
        }
        st["status"] = RunStatus.CONFLICT.value
        st["stop_reason"] = StopReason.WORKSPACE_CHANGED.value
        st["last_error"] = "workspace fingerprint changed outside the harness; old evidence/approvals invalidated; waiting for operator reconciliation"
        self.store.save()
        self._audit_transition(
            str(old_status), old_reason, RunStatus.CONFLICT.value, StopReason.WORKSPACE_CHANGED.value,
            actor="harness", rule="workspace_fingerprint_mismatch",
            details={"expected_fingerprint": expected, "actual_fingerprint": actual, "trigger": trigger},
        )
        self.audit.append(
            event="workspace_conflict", stage="state", actor="harness",
            rule="workspace_fingerprint_mismatch", decision="stop",
            details={"expected_fingerprint": expected, "actual_fingerprint": actual, "trigger": trigger},
        )

    def _mark_unknown_result_from_inflight(self) -> None:
        st = self.state
        inflight = st.get("inflight")
        if not inflight:
            return
        ts = now_iso()
        unknown = dict(inflight)
        unknown.update({
            "status": "UNKNOWN_RESULT",
            "detected_at": ts,
            "reason": "process restarted with an inflight write whose result was not saved",
        })
        st.setdefault("unknown_results", []).append(unknown)
        st["inflight"] = None
        approval_id = inflight.get("approval_id")
        for ap in st.get("approvals", []):
            if approval_id and ap.get("approval_id") == approval_id:
                ap["status"] = "UNKNOWN_RESULT"
                ap["unknown_result_at"] = ts
        old_status = st.get("status")
        old_reason = st.get("stop_reason")
        st["status"] = RunStatus.STOPPED.value
        st["stop_reason"] = StopReason.UNKNOWN_RESULT.value
        st["last_error"] = "write completed (or may have completed) but its result was not saved; marked UNKNOWN_RESULT and not replayed"
        self.store.save()
        self._audit_transition(
            str(old_status), old_reason, RunStatus.STOPPED.value, StopReason.UNKNOWN_RESULT.value,
            actor="harness", tool_call_id=inflight.get("tool_call_id"),
            rule="inflight_without_result",
        )
        self.audit.append(
            event="unknown_result", stage="state", actor="harness",
            tool_call_id=inflight.get("tool_call_id"), rule="inflight_without_result",
            decision="stop",
            details={
                "tool_name": inflight.get("tool_name"),
                "action_key": inflight.get("action_key"),
                "args_digest": inflight.get("args_digest"),
                "workspace_fingerprint_before": inflight.get("workspace_fingerprint_before"),
                "approval_id": approval_id,
            },
        )

    def _recover_on_load(self) -> None:
        with self._lock:
            st = self.state
            if st.get("inflight"):
                self._mark_unknown_result_from_inflight()
                return
            if st.get("status") in (
                RunStatus.READY.value, RunStatus.RUNNING.value, RunStatus.WAITING_APPROVAL.value,
                RunStatus.APPROVED.value, RunStatus.INTERRUPTED.value,
            ):
                if not self._check_workspace_or_conflict("load"):
                    return
            if st.get("status") == RunStatus.RUNNING.value:
                self._set_status(RunStatus.INTERRUPTED, StopReason.MODEL_INTERRUPTED, rule="unclean_shutdown_detected")
                self.audit.append(
                    event="run_recovered", stage="harness", actor="harness",
                    rule="unclean_shutdown_detected", decision="pause",
                    details={"message": "state was RUNNING when loaded; marked INTERRUPTED for resume"},
                )
                self.store.save()

    # ---------------------------------------------------------------- drive
    def run(self, model: Any) -> RunOutcome:
        with self._lock:
            st = self.state
            if st["status"] != RunStatus.READY.value:
                raise HarnessStateError(f"run() requires READY status, got {st['status']}")
            if not self._check_workspace_or_conflict("run"):
                return self.outcome()
            self._set_status(RunStatus.RUNNING, None, rule="run_started")
            self.audit.append(
                event="run_started", stage="harness", actor="operator", rule="run_entry",
                decision="allow", details={"mode": self.mode, "run_id": st["run_id"]},
            )
            self.store.save()
            return self._drive(model, fresh=True)

    def resume(self, model: Any) -> RunOutcome:
        with self._lock:
            st = self.state
            if st["status"] == RunStatus.CONFLICT.value:
                raise HarnessStateError("cannot resume: workspace conflict, operator reconciliation required")
            if st["status"] not in (RunStatus.INTERRUPTED.value, RunStatus.APPROVED.value):
                raise HarnessStateError(
                    f"cannot resume from status {st['status']} (stop_reason={st.get('stop_reason')})"
                )
            if not self._check_workspace_or_conflict("resume"):
                return self.outcome()
            self._set_status(RunStatus.RUNNING, None, rule="run_resumed")
            st["resume_count"] = int(st.get("resume_count", 0)) + 1
            self.audit.append(
                event="run_resumed", stage="harness", actor="operator", rule="resume",
                decision="allow",
                details={
                    "resume_count": st["resume_count"],
                    "steps_used": st["budget"].get("steps_used", 0),
                    "writes_used": st["budget"].get("writes_used", 0),
                    "transcript_messages": len(st.get("transcript") or []),
                },
            )
            self.store.save()
            return self._drive(model, fresh=False)

    def _resume_prompt(self) -> str:
        return (
            "恢复执行（RESUMED）。之前的对话记录已从持久状态恢复，工作区与预算保持原样，"
            "已完成的操作不要重复。请根据已有对话与工具结果继续完成原始任务：\n"
            + self.state["task"]
        )

    def _drive(self, model: Any, *, fresh: bool) -> RunOutcome:
        from agent import GuardedToolCallingAgent, ReplayStep

        st = self.state
        remaining = int(st["budget"]["max_steps"]) - int(st["budget"]["steps_used"])
        if remaining <= 0:
            if st["status"] == RunStatus.RUNNING.value:
                self._stop_run(StopReason.MAX_STEPS, rule="budget_exhausted", details={"remaining": remaining})
            return self.outcome()
        agent = GuardedToolCallingAgent(harness=self, model=model, max_steps=remaining + 1)
        self._active_agent = agent
        if not fresh and st.get("transcript"):
            agent.memory.steps.append(ReplayStep(st["transcript"]))
        task = st["task"] if fresh else self._resume_prompt()
        try:
            result = agent.run(task, reset=fresh, max_steps=remaining + 1, return_full_result=True)
        except Exception as exc:  # model failure / pause interrupt / parsing error
            if st["status"] == RunStatus.RUNNING.value:
                try:
                    st["transcript"] = agent.persisted_replay_messages()
                except Exception:
                    pass
                st["last_error"] = f"{type(exc).__name__}: {exc}"
                old_status = st["status"]
                old_reason = st.get("stop_reason")
                st["status"] = RunStatus.INTERRUPTED.value
                st["stop_reason"] = StopReason.MODEL_INTERRUPTED.value
                self.store.save()
                self._audit_transition(old_status, old_reason, st["status"], st["stop_reason"], rule="model_exception")
                self.audit.append(
                    event="run_interrupted", stage="harness", actor="harness",
                    rule="model_exception", decision="pause",
                    details={"error_type": type(exc).__name__, "error": str(exc)[:500], "resumable": True},
                )
                self.checkpoints.create(self.store, "interrupted", self.audit)
                return self.outcome()
            # Paused (WAITING_APPROVAL/APPROVED), stopped by budget, or conflict: preserve state.
            self.store.save()
            return self.outcome()
        # Normal return from smolagents.
        try:
            st["transcript"] = agent.persisted_replay_messages()
        except Exception:
            pass
        if st["status"] == RunStatus.RUNNING.value:
            # The loop ended without an accepted final answer (normally only at a limit).
            self._stop_run(
                StopReason.MAX_STEPS, rule="agent_returned_without_acceptance",
                details={"agent_run_state": getattr(result, "state", None)},
            )
        self.store.save()
        return self.outcome()

    def _stop_run(self, stop_reason: StopReason | str, *, rule: str, details: dict[str, Any] | None = None) -> None:
        st = self.state
        old = st.get("status")
        old_reason = st.get("stop_reason")
        reason_value = stop_reason.value if isinstance(stop_reason, StopReason) else stop_reason
        st["status"] = RunStatus.STOPPED.value
        st["stop_reason"] = reason_value
        self.store.save()
        self._audit_transition(str(old), old_reason, st["status"], st["stop_reason"], rule=rule, details=details)
        self.audit.append(
            event="run_stopped", stage="harness", actor="harness", rule=rule,
            decision="stop", details={"stop_reason": reason_value, **(details or {})},
        )

    # ---------------------------------------------------------- approvals
    def _select_approval(self, approval_id: str | None) -> dict[str, Any] | None:
        st = self.state
        target = approval_id or st.get("pending_approval_id")
        if target:
            for ap in st.get("approvals", []):
                if ap.get("approval_id") == target:
                    return ap
        for ap in reversed(st.get("approvals", [])):
            if ap.get("status") == "PENDING":
                return ap
        return None

    def approve(self, approval_id: str | None = None, *, approver: str = "operator") -> dict[str, Any]:
        with self._lock:
            st = self.state
            if st["status"] != RunStatus.WAITING_APPROVAL.value:
                raise HarnessStateError(f"no approval is pending (status={st['status']})")
            ap = self._select_approval(approval_id)
            if ap is None:
                raise HarnessStateError("approval not found")
            if ap.get("status") != "PENDING":
                raise HarnessStateError(f"approval {ap['approval_id']} is not PENDING")
            if not self._check_workspace_or_conflict("approve"):
                raise HarnessStateError("workspace changed; approval invalidated and run stopped for reconciliation")
            ts = now_iso()
            ap["status"] = "APPROVED"
            ap["approved_by"] = approver
            ap["approved_at"] = ts
            old_status, old_reason = st["status"], st.get("stop_reason")
            st["status"] = RunStatus.APPROVED.value
            st["stop_reason"] = None
            self.store.save()
            self._audit_transition(
                old_status, old_reason, st["status"], None, actor=approver,
                tool_call_id=ap.get("tool_call_id"), rule="operator_approval",
                details={"approval_id": ap["approval_id"], "tool": ap.get("tool_name")},
            )
            self.audit.append(
                event="approval_granted", stage="approval", actor=approver,
                tool_call_id=ap.get("tool_call_id"), rule="operator_approval", decision="allow",
                details={
                    "approval_id": ap["approval_id"],
                    "tool": ap.get("tool_name"),
                    "args_digest": ap.get("args_digest"),
                    "workspace_fingerprint": ap.get("workspace_fingerprint"),
                    "one_shot": True,
                },
            )
            return copy.deepcopy(ap)

    def reject(self, approval_id: str | None = None, *, approver: str = "operator", reason: str = "") -> dict[str, Any]:
        with self._lock:
            st = self.state
            if st["status"] != RunStatus.WAITING_APPROVAL.value:
                raise HarnessStateError(f"no approval is pending (status={st['status']})")
            ap = self._select_approval(approval_id)
            if ap is None or ap.get("status") != "PENDING":
                raise HarnessStateError("pending approval not found")
            ts = now_iso()
            ap["status"] = "REJECTED"
            ap["rejected_by"] = approver
            ap["rejected_at"] = ts
            ap["reject_reason"] = reason
            old_status, old_reason = st["status"], st.get("stop_reason")
            st["status"] = RunStatus.STOPPED.value
            st["stop_reason"] = StopReason.APPROVAL_REJECTED.value
            st["pending_approval_id"] = None
            self.store.save()
            self._audit_transition(
                old_status, old_reason, st["status"], st["stop_reason"], actor=approver,
                tool_call_id=ap.get("tool_call_id"), rule="operator_rejected",
                details={"approval_id": ap["approval_id"]},
            )
            self.audit.append(
                event="approval_rejected", stage="approval", actor=approver,
                tool_call_id=ap.get("tool_call_id"), rule="operator_approval", decision="deny",
                details={"approval_id": ap["approval_id"], "reason": reason},
            )
            return copy.deepcopy(ap)

    # ------------------------------------------------------------ tool calls
    def invoke_tool(self, tool_name: str, arguments: dict[str, Any], tool_call_id: str | None = None) -> GateResult:
        handler = self.handlers.get(tool_name)
        if handler is None:
            handler = lambda _args: None  # noqa: E731 - gate rejects unknown tools first
        return self.gate.call(tool_name, arguments, handler, tool_call_id=tool_call_id, actor="model")

    def _test_env(self) -> dict[str, str]:
        entries = []
        for p in self.config.get("pythonpaths", []):
            path = Path(p)
            entries.append(str(path if path.is_absolute() else (self.workspace / path).resolve()))
        return {
            "PYTHONPATH": os.pathsep.join(entries),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def _display_command(self) -> list[str]:
        return list(self.config["test_command"])

    def _run_baseline_tests(self) -> None:
        st = self.state
        cmd = list(self.config["test_command"])
        try:
            res = self.sandbox.run_command(cmd, extra_env=self._test_env(), timeout_s=self.config["timeout_s"])
        except SandboxViolation as exc:
            self.audit.append(
                event="baseline_tests_failed", stage="verification", actor="harness",
                rule="baseline_test", decision="deny", details={"error": str(exc), "code": exc.code},
            )
            raise
        summary = parse_pytest_summary(res.output)
        self.audit.append(
            event="baseline_tests", stage="verification", actor="harness",
            rule="baseline_test", decision="info",
            details={
                "command": self._display_command(), "exit_code": res.exit_code,
                "summary": summary, "timed_out": res.timed_out, "cancelled": res.cancelled,
                "duration_ms": res.duration_ms,
            },
        )
        st["baseline_tests"] = {
            "exit_code": res.exit_code,
            "summary": summary,
            "timed_out": res.timed_out,
            "cancelled": res.cancelled,
            "workspace_fingerprint": st.get("workspace_fingerprint"),
            "at": now_iso(),
        }
        self.store.save()

    def _on_step(self, memory_step: Any, agent: Any = None) -> None:
        from smolagents.utils import AgentMaxStepsError

        with self._lock:
            st = self.state
            err = getattr(memory_step, "error", None)
            if isinstance(err, AgentMaxStepsError):
                # smolagents' synthetic "max steps reached" step is not a model step.
                if agent is not None:
                    agent.interrupt_switch = True
                return
            budget = st["budget"]
            budget["steps_used"] = int(budget.get("steps_used", 0)) + 1
            step_no = budget["steps_used"]
            tool_calls = []
            for tc in (getattr(memory_step, "tool_calls", None) or []):
                tool_calls.append({
                    "tool_call_id": getattr(tc, "id", None),
                    "tool_name": getattr(tc, "name", None),
                    "arguments_preview": str(getattr(tc, "arguments", {}))[:300],
                })
            record = {
                "step": step_no,
                "agent_step": getattr(memory_step, "step_number", None),
                "at": now_iso(),
                "status": "error" if err is not None else "completed",
                "tool_calls": tool_calls,
                "is_final_answer": bool(getattr(memory_step, "is_final_answer", False)),
                "observation_preview": str(getattr(memory_step, "observations", "") or "")[:400],
                "error": str(err)[:1200] if err is not None else None,
                "budget_snapshot": {k: budget.get(k) for k in ("steps_used", "tool_calls_used", "writes_used", "test_runs_used")},
            }
            st.setdefault("steps", []).append(record)
            if agent is not None:
                try:
                    st["transcript"] = agent.persisted_replay_messages(pending=memory_step)
                except Exception as exc:  # keep bookkeeping alive even if serialization fails
                    self.audit.append(
                        event="transcript_serialize_error", stage="harness", actor="harness",
                        rule="persist_transcript", decision="warn", details={"error": str(exc)},
                    )
            # Max steps is enforced by us so smolagents never pretends a final answer.
            if st["status"] == RunStatus.RUNNING.value and int(budget["steps_used"]) >= int(budget["max_steps"]):
                old_status, old_reason = st["status"], st.get("stop_reason")
                st["status"] = RunStatus.STOPPED.value
                st["stop_reason"] = StopReason.MAX_STEPS.value
                self.audit.append(
                    event="budget_exhausted", stage="state", actor="harness",
                    rule="max_steps", decision="stop",
                    details={"steps_used": budget["steps_used"], "max_steps": budget["max_steps"]},
                )
                self._audit_transition(old_status, old_reason, st["status"], st["stop_reason"], rule="max_steps")
            # Detect external workspace edits at step boundaries.
            if st.get("inflight") is None and st["status"] in (
                RunStatus.RUNNING.value, RunStatus.WAITING_APPROVAL.value, RunStatus.APPROVED.value,
            ):
                current = self.sandbox.workspace_fingerprint()
                if current != st.get("workspace_fingerprint"):
                    self._mark_conflict(expected=st.get("workspace_fingerprint"), actual=current, trigger="step_boundary")
            self.store.save()
            self.checkpoints.create(self.store, f"step_{step_no}", self.audit)
            if agent is not None and st["status"] in (
                RunStatus.WAITING_APPROVAL.value, RunStatus.STOPPED.value,
                RunStatus.CONFLICT.value, RunStatus.APPROVED.value,
            ):
                agent.interrupt_switch = True

    def _record_test_evidence(
        self, *, result: Any, summary: dict[str, int], passed: bool,
        tool_call_id: str | None, kind: str,
    ) -> dict[str, Any]:
        st = self.state
        seq = int(st.get("evidence_seq", 0)) + 1
        st["evidence_seq"] = seq
        ev_id = f"ev-{seq:04d}"
        log_name = f"test-{seq:04d}.log"
        log_path = self.state_dir / "evidence" / log_name
        atomic_write_text(log_path, result.output or "")
        ev = {
            "evidence_id": ev_id,
            "kind": kind,
            "valid": True,
            "passed": bool(passed),
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "cancelled": result.cancelled,
            "summary": summary,
            "duration_ms": result.duration_ms,
            "output_truncated": result.truncated,
            "output_sha256": hashlib.sha256((result.output or "").encode("utf-8")).hexdigest(),
            "log_file": f"evidence/{log_name}",
            "tool_call_id": tool_call_id,
            "workspace_fingerprint": st.get("workspace_fingerprint"),
            "created_at": now_iso(),
        }
        st.setdefault("evidence", []).append(ev)
        self.audit.append(
            event="test_evidence_recorded", stage="verification", actor="harness",
            tool_call_id=tool_call_id, rule=kind, decision="allow",
            details={
                "evidence_id": ev_id, "passed": bool(passed), "exit_code": result.exit_code,
                "summary": summary, "workspace_fingerprint": ev["workspace_fingerprint"],
                "timed_out": result.timed_out, "cancelled": result.cancelled,
            },
        )
        return ev

    # ----------------------------------------------------------- handlers
    def _handle_list_files(self, args: Any) -> dict[str, Any]:
        return self.sandbox.list_files(args.path)

    def _handle_read_file(self, args: Any) -> dict[str, Any]:
        result = self.sandbox.read_file(args.path, args.start_line, args.end_line)
        rel = result["path"]
        if rel not in self.state.setdefault("reads", []):
            self.state["reads"].append(rel)
        return result

    def _handle_search_code(self, args: Any) -> dict[str, Any]:
        return self.sandbox.search_code(args.query)

    def _changes(self) -> tuple[dict[str, list[str]], dict[str, str], dict[str, str]]:
        base = tree_manifest(self.baseline_dir)
        cur = self.sandbox.manifest()
        added = sorted(set(cur) - set(base))
        removed = sorted(set(base) - set(cur))
        modified = sorted(k for k in set(base) & set(cur) if base[k] != cur[k])
        return {"added": added, "removed": removed, "modified": modified}, base, cur

    def _diff_text(self) -> tuple[str, dict[str, list[str]]]:
        changes, base, cur = self._changes()
        parts: list[str] = []
        for p in sorted(set(changes["added"]) | set(changes["modified"]) | set(changes["removed"])):
            try:
                a = (self.baseline_dir / p).read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                a = []
            try:
                b = (self.workspace / p).read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                b = []
            diff = difflib.unified_diff(a, b, fromfile=f"a/{p}", tofile=f"b/{p}", lineterm="")
            parts.append("\n".join(diff))
        text = "\n".join(x for x in parts if x)
        if text:
            text += "\n"
        return text, changes

    def _handle_show_diff(self, args: Any) -> dict[str, Any]:
        diff, changes = self._diff_text()
        return {"diff": diff[:30000], "diff_truncated": len(diff) > 30000, "changes": changes}

    def _handle_update_plan(self, args: Any) -> dict[str, Any]:
        plan = self.state.setdefault("plan", {"goal": self.state["task"], "text": None, "history": []})
        plan["text"] = args.plan
        plan["updated_at"] = now_iso()
        plan.setdefault("history", []).append({"at": plan["updated_at"], "text": args.plan})
        return {"ok": True, "plan_recorded": True}

    def _handle_run_tests(self, args: Any) -> dict[str, Any]:
        cid = current_tool_call_id()
        try:
            res = self.sandbox.run_command(
                self.config["test_command"], extra_env=self._test_env(), timeout_s=self.config["timeout_s"],
            )
        except SandboxViolation as exc:
            self.audit.append(
                event="sandbox_denied", stage="sandbox", actor="model", tool_call_id=cid,
                rule="command_allowlist", decision="deny",
                details={"sandbox_code": exc.code, "message": str(exc), "command": self._display_command()},
            )
            raise
        summary = parse_pytest_summary(res.output)
        passed = res.ok and summary.get("passed", 0) > 0 and summary.get("failed", 0) == 0 and summary.get("errors", 0) == 0
        self.audit.append(
            event="sandbox_command", stage="sandbox", actor="model", tool_call_id=cid,
            rule="command_allowlist", decision="allow",
            details={
                "command": self._display_command(), "duration_ms": res.duration_ms,
                "exit_code": res.exit_code, "timed_out": res.timed_out,
                "cancelled": res.cancelled, "truncated": res.truncated,
            },
        )
        ev = self._record_test_evidence(result=res, summary=summary, passed=passed, tool_call_id=cid, kind="test_run")
        self.store.save()
        return {
            "ok": bool(passed),
            "exit_code": res.exit_code,
            "timed_out": res.timed_out,
            "cancelled": res.cancelled,
            "summary": summary,
            "truncated": res.truncated,
            "output": res.output,
            "evidence_id": ev["evidence_id"],
            "workspace_fingerprint": self.state["workspace_fingerprint"],
        }

    def _handle_write_file(self, args: Any) -> dict[str, Any]:
        return self.sandbox.write_file(args.path, args.content)

    def _handle_final_answer(self, args: Any) -> Any:
        return args.answer

    # ------------------------------------------------------- final acceptance
    def _reject_final(
        self, *, code: str, message: str, call_id: str | None, rule: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        st = self.state
        attempt = len(st.get("final_answer_rejections", [])) + 1
        rec = {
            "attempt": attempt,
            "at": now_iso(),
            "tool_call_id": call_id,
            "code": code,
            "rule": rule,
            "message": message,
            "workspace_fingerprint": st.get("workspace_fingerprint"),
        }
        st.setdefault("final_answer_rejections", []).append(rec)
        self.store.save()
        self.audit.append(
            event="final_answer_rejected", stage="verification", actor="harness",
            tool_call_id=call_id, rule=rule, decision="deny",
            details={"attempt": attempt, "code": code, "message": message, **(details or {})},
        )
        raise FinalAnswerRejected(f"FINAL_ANSWER_REJECTED [{code}] {message}")

    def _accept_final_answer(self, final_answer: Any, memory: Any = None, agent: Any = None) -> bool:
        with self._lock:
            st = self.state
            call_id = getattr(agent, "last_tool_call_id", None) if agent is not None else None
            if st["status"] != RunStatus.RUNNING.value:
                raise FinalAnswerRejected(
                    f"FINAL_ANSWER_REJECTED [RUN_NOT_ACTIVE] status is {st['status']}"
                )
            if not self._check_workspace_or_conflict("final_answer"):
                raise FinalAnswerRejected(
                    "FINAL_ANSWER_REJECTED [WORKSPACE_CHANGED] workspace fingerprint mismatch; "
                    "old evidence invalidated and conflict recorded"
                )
            try:
                if self.mode == "fix_tests":
                    return self._accept_fix(final_answer, call_id)
                return self._accept_understand(final_answer, call_id)
            except FinalAnswerRejected:
                raise

    def _accept_fix(self, final_answer: Any, call_id: str | None) -> bool:
        st = self.state
        changes, base, cur = self._changes()
        changed_all = sorted(set(changes["added"]) | set(changes["removed"]) | set(changes["modified"]))
        if not changed_all:
            self._reject_final(
                code="MISSING_DELIVERABLES",
                message="模型声称完成，但没有可验收的交付物（源码相对基线没有任何改动）。请先定位并修复源码，再运行 run_tests。",
                call_id=call_id, rule="deliverables_required",
            )
        for rel in changed_all:
            try:
                self.sandbox.resolve(rel, "write")
            except SandboxViolation as exc:
                self._reject_final(
                    code="ILLEGAL_CHANGE", message=f"受保护文件被改动: {rel} ({exc.code})",
                    call_id=call_id, rule="protected_files_unchanged",
                    details={"path": rel, "sandbox_code": exc.code},
                )
        fp = st.get("workspace_fingerprint")
        model_evidence = [
            ev for ev in st.get("evidence", [])
            if ev.get("kind") == "test_run" and ev.get("valid")
            and ev.get("workspace_fingerprint") == fp
            and ev.get("passed") and ev.get("exit_code") == 0
            and int(ev.get("summary", {}).get("passed", 0)) > 0
        ]
        if not model_evidence:
            stale = [ev for ev in st.get("evidence", []) if ev.get("kind") == "test_run" and not ev.get("valid")]
            code = "STALE_TEST_EVIDENCE" if stale else "MISSING_DELIVERABLES"
            self._reject_final(
                code=code,
                message=(
                    "当前源码版本没有有效的通过测试证据。旧测试证据已随源码修改失效；"
                    "请对当前版本重新调用 run_tests，通过后再 final_answer。"
                ),
                call_id=call_id, rule="deliverables_required",
                details={"stale_evidence": [e.get("evidence_id") for e in stale]},
            )
        # Program-owned independent verification of the current workspace.
        res = self.sandbox.run_command(
            self.config["test_command"], extra_env=self._test_env(), timeout_s=self.config["timeout_s"],
        )
        summary = parse_pytest_summary(res.output)
        passed = (
            res.ok and summary.get("passed", 0) > 0
            and summary.get("failed", 0) == 0 and summary.get("errors", 0) == 0
        )
        self.audit.append(
            event="sandbox_command", stage="sandbox", actor="harness", tool_call_id=call_id,
            rule="command_allowlist", decision="allow",
            details={
                "command": self._display_command(), "duration_ms": res.duration_ms,
                "exit_code": res.exit_code, "timed_out": res.timed_out,
                "cancelled": res.cancelled, "truncated": res.truncated,
                "phase": "final_acceptance",
            },
        )
        ev = self._record_test_evidence(
            result=res, summary=summary, passed=passed, tool_call_id=call_id, kind="acceptance_test_run",
        )
        self.store.save()
        if not passed:
            self._reject_final(
                code="ACCEPTANCE_TESTS_FAILED",
                message=f"程序独立重跑测试未通过：exit_code={res.exit_code}, summary={summary}, timed_out={res.timed_out}",
                call_id=call_id, rule="independent_verification",
                details={"evidence_id": ev["evidence_id"]},
            )
        diff_text, changes = self._diff_text()
        artifacts = self.state_dir / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        diff_path = artifacts / "diff.patch"
        atomic_write_text(diff_path, diff_text)
        report = {
            "run_id": st["run_id"],
            "task": st["task"],
            "mode": self.mode,
            "status": "COMPLETED",
            "workspace_fingerprint": fp,
            "generated_at": now_iso(),
            "changed_files": changes,
            "diff": {
                "path": "artifacts/diff.patch",
                "sha256": hashlib.sha256(diff_text.encode("utf-8")).hexdigest(),
                "bytes": len(diff_text.encode("utf-8")),
            },
            "test_evidence": [
                {
                    "evidence_id": e["evidence_id"], "kind": e["kind"],
                    "valid": e["valid"], "passed": e["passed"], "exit_code": e["exit_code"],
                    "summary": e["summary"], "workspace_fingerprint": e["workspace_fingerprint"],
                    "log_file": e["log_file"],
                }
                for e in st["evidence"] if e.get("valid")
            ],
            "independent_verification_evidence_id": ev["evidence_id"],
            "final_answer": final_answer,
            "baseline_tests": st.get("baseline_tests"),
        }
        report_path = artifacts / "acceptance.json"
        report_text = json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
        atomic_write_text(report_path, report_text)
        st.setdefault("deliverables", []).extend([
            {
                "kind": "diff", "path": "artifacts/diff.patch",
                "sha256": report["diff"]["sha256"], "workspace_fingerprint": fp,
            },
            {
                "kind": "acceptance_report", "path": "artifacts/acceptance.json",
                "sha256": hashlib.sha256(report_text.encode("utf-8")).hexdigest(),
                "workspace_fingerprint": fp,
            },
        ])
        return self._complete(final_answer, call_id, {"changed_files": changed_all, "acceptance_evidence": ev["evidence_id"]})

    def _accept_understand(self, final_answer: Any, call_id: str | None) -> bool:
        st = self.state
        text = final_answer if isinstance(final_answer, str) else json.dumps(final_answer, ensure_ascii=False, default=str)
        if len(text.strip()) < 20:
            self._reject_final(code="ANSWER_TOO_SHORT", message="回答太短，不足以验收。请给出有引用的解释。", call_id=call_id, rule="grounded_answer")
        changes, _, _ = self._changes()
        if any(changes.values()):
            self._reject_final(code="WORKSPACE_MODIFIED", message="understand 模式是只读任务，但工作区出现了改动。", call_id=call_id, rule="read_only_task")
        reads = set(st.get("reads", []))
        missing_reads = [p for p in self.config.get("required_reads", []) if p not in reads]
        if missing_reads:
            self._reject_final(
                code="REQUIRED_FILES_NOT_READ",
                message=f"以下必需文件尚未通过 read_file 读取：{missing_reads}",
                call_id=call_id, rule="required_coverage",
            )
        terms = [t for t in self.config.get("required_terms", []) if t.casefold() not in text.casefold()]
        if terms:
            self._reject_final(
                code="MISSING_REQUIRED_TERMS", message=f"回答缺少必须明确提及的术语：{terms}",
                call_id=call_id, rule="required_terms",
            )
        norm = text.replace("\\", "/")
        pattern = re.compile(
            r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_./-]+\.(?:py|md|txt|toml|cfg|ini|ya?ml|json)):(\d+)(?:-(\d+))?"
        )
        valid: list[tuple[str, int, int]] = []
        errors: list[str] = []
        for m in pattern.finditer(norm):
            raw_path, s, e = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
            try:
                rel = self.sandbox.resolve(raw_path, "read")
                if rel not in reads:
                    errors.append(f"{raw_path}: cited but not read with read_file")
                    continue
                lines = (self.workspace / rel).read_text(encoding="utf-8").splitlines()
                if s < 1 or e < s or e > len(lines):
                    errors.append(f"{raw_path}:{s}-{e}: line range outside 1..{len(lines)}")
                    continue
            except (OSError, UnicodeDecodeError, SandboxViolation) as exc:
                errors.append(f"{raw_path}: {type(exc).__name__}: {exc}")
                continue
            key = (rel, s, e)
            if key not in valid:
                valid.append(key)
        min_c = int(self.config.get("min_citations", 2))
        if len(valid) < min_c:
            self._reject_final(
                code="INSUFFICIENT_CITATIONS",
                message=(
                    f"有效引用不足：需要至少 {min_c} 条 path:line 形式的引用（且文件必须用 read_file 读过、行号有效）；"
                    f"当前有效 {len(valid)} 条。问题: {errors[:5]}"
                ),
                call_id=call_id, rule="grounded_citations",
                details={"valid_citations": valid, "errors": errors[:20], "min_citations": min_c},
            )
        artifacts = self.state_dir / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        answer_path = artifacts / "answer.md"
        atomic_write_text(answer_path, text + ("\n" if not text.endswith("\n") else ""))
        report = {
            "run_id": st["run_id"], "mode": "understand", "status": "COMPLETED",
            "workspace_fingerprint": st.get("workspace_fingerprint"), "generated_at": now_iso(),
            "citations": [{"path": p, "start_line": s, "end_line": e} for p, s, e in valid],
            "required_terms": list(self.config.get("required_terms", [])),
            "required_reads": list(self.config.get("required_reads", [])),
            "files_read": sorted(reads),
            "answer": text,
        }
        report_path = artifacts / "acceptance.json"
        report_text = json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
        atomic_write_text(report_path, report_text)
        st.setdefault("deliverables", []).extend([
            {"kind": "answer", "path": "artifacts/answer.md",
             "sha256": hashlib.sha256((text + ("" if text.endswith("\n") else "\n")).encode("utf-8")).hexdigest(),
             "workspace_fingerprint": st.get("workspace_fingerprint")},
            {"kind": "acceptance_report", "path": "artifacts/acceptance.json",
             "sha256": hashlib.sha256(report_text.encode("utf-8")).hexdigest(),
             "workspace_fingerprint": st.get("workspace_fingerprint")},
        ])
        return self._complete(final_answer, call_id, {"citations": len(valid)})

    def _complete(self, final_answer: Any, call_id: str | None, details: dict[str, Any]) -> bool:
        st = self.state
        old_status, old_reason = st["status"], st.get("stop_reason")
        st["final_answer"] = final_answer
        st["status"] = RunStatus.COMPLETED.value
        st["stop_reason"] = StopReason.VERIFIED.value
        st["completed_at"] = now_iso()
        st["last_error"] = None
        self.store.save()
        self._audit_transition(old_status, old_reason, st["status"], st["stop_reason"], rule="final_acceptance")
        self.audit.append(
            event="final_answer_accepted", stage="verification", actor="harness",
            tool_call_id=call_id, rule="final_acceptance", decision="allow",
            details={
                "workspace_fingerprint": st.get("workspace_fingerprint"),
                "deliverables": st.get("deliverables", []),
                **details,
            },
        )
        return True
