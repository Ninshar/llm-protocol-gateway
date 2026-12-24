"""Gate: the single entry for every model tool call.

Before a handler runs the gate validates arguments (strict Pydantic schema),
checks actor/run permissions, asks the sandbox to preflight paths, enforces
duplicate/idempotency and budget rules, and requires a one-shot operator
approval for write operations. Rejected calls never reach the handler; their
structured result keeps the original model ``tool_call_id``.
"""

from __future__ import annotations

import contextvars
import hashlib
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Type

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from audit import AuditLog, now_iso
from sandbox import Sandbox, SandboxViolation, canonical_json
from state_store import RunStatus, StateStore, StopReason


class ToolGateError(Exception):
    """Raised by the smolagents tool adapter when the gate does not allow a call."""

    def __init__(self, result: "GateResult"):
        self.result = result
        import json

        payload = {
            "ok": False,
            "code": result.code,
            "message": result.message,
            "tool_call_id": result.tool_call_id,
            "approval_id": result.approval_id,
            "rule": result.rule,
        }
        self.payload = payload
        super().__init__(json.dumps(payload, ensure_ascii=False))


class HarnessStateError(RuntimeError):
    pass


_CURRENT_CALL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("guarded_tool_call_id", default=None)


def current_tool_call_id() -> str | None:
    return _CURRENT_CALL_ID.get()


def set_current_tool_call_id(call_id: str | None):
    return _CURRENT_CALL_ID.set(call_id)


def reset_current_tool_call_id(token: Any) -> None:
    _CURRENT_CALL_ID.reset(token)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    args_model: Type[BaseModel]
    effect: str = "read"  # read | write | control | test
    risk: str = "low"  # low | medium | high
    requires_approval: bool = False
    path_arg: str | None = None
    path_mode: str | None = None  # read | write
    budget_key: str | None = None  # writes_used | test_runs_used
    allowed_actors: frozenset[str] = field(default_factory=lambda: frozenset({"model"}))


@dataclass
class GateResult:
    ok: bool
    tool_call_id: str
    code: str = "OK"
    message: str = ""
    output: Any = None
    approval_id: str | None = None
    rule: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "tool_call_id": self.tool_call_id,
            "approval_id": self.approval_id,
            "rule": self.rule,
        }


def _digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _action_key(tool_name: str, arguments: dict[str, Any]) -> str:
    return _digest({"tool": tool_name, "arguments": arguments})


def _arguments_preview(tool_name: str, normalized: dict[str, Any]) -> dict[str, Any]:
    preview: dict[str, Any] = {}
    for key, value in normalized.items():
        if key == "content" and isinstance(value, str):
            data = value.encode("utf-8")
            preview[key] = {
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "preview": value[:120],
            }
        elif key == "answer":
            text = value if isinstance(value, str) else canonical_json(value)
            preview["answer_preview"] = text[:300]
        elif isinstance(value, str) and len(value) > 300:
            preview[key] = value[:300] + "..."
        else:
            preview[key] = value
    return preview


class Gate:
    def __init__(
        self,
        *,
        store: StateStore,
        audit: AuditLog | None,
        sandbox: Sandbox | None,
        specs: dict[str, ToolSpec],
        workspace_fingerprint: Callable[[], str] | None = None,
        hooks: dict[str, Callable[[dict[str, Any]], None]] | None = None,
        max_identical_calls: int = 2,
    ):
        self.store = store
        self.audit = audit
        self.sandbox = sandbox
        self.specs = dict(specs)
        self.workspace_fingerprint = workspace_fingerprint
        self.hooks = dict(hooks or {})
        self.max_identical_calls = int(max_identical_calls)
        self._lock = threading.RLock()

    # -------------------------------------------------------------- helpers
    def _audit(self, **kwargs: Any) -> None:
        if self.audit is not None:
            self.audit.append(**kwargs)

    def _hook(self, name: str, payload: dict[str, Any]) -> None:
        hook = self.hooks.get(name)
        if hook is not None:
            hook(payload)

    def _set_status(
        self,
        state: dict[str, Any],
        new_status: RunStatus | str,
        stop_reason: StopReason | str | None,
        *,
        actor: str,
        call_id: str | None,
        rule: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        new_value = new_status.value if isinstance(new_status, RunStatus) else str(new_status)
        reason_value = stop_reason.value if isinstance(stop_reason, StopReason) else stop_reason
        old = state.get("status")
        old_reason = state.get("stop_reason")
        if old == new_value and old_reason == reason_value:
            return
        state["status"] = new_value
        state["stop_reason"] = reason_value
        payload = {"from": old, "to": new_value, "from_reason": old_reason, "to_reason": reason_value}
        if details:
            payload.update(details)
        self._audit(
            event="state_transition",
            stage="state",
            actor="harness",
            tool_call_id=call_id,
            rule=rule,
            decision="allow",
            details={**payload, "trigger_actor": actor},
        )

    def _deny(
        self,
        *,
        state: dict[str, Any],
        call_id: str,
        actor: str,
        tool_name: str | None,
        rule: str,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        stage: str = "gate",
        event: str | None = None,
    ) -> GateResult:
        payload = {"tool": tool_name, "code": code, "message": message}
        if details:
            payload.update(details)
        self._audit(
            event=event or "gate_denied",
            stage=stage,
            actor=actor,
            tool_call_id=call_id,
            rule=rule,
            decision="deny",
            details=payload,
        )
        return GateResult(ok=False, tool_call_id=call_id, code=code, message=message, rule=rule)

    def _budget_limit_for(self, key: str) -> tuple[str, StopReason]:
        if key == "writes_used":
            return "max_writes", StopReason.MAX_WRITES
        if key == "test_runs_used":
            return "max_test_runs", StopReason.MAX_TEST_RUNS
        return "max_tool_calls", StopReason.MAX_TOOL_CALLS

    def _deny_budget(
        self,
        state: dict[str, Any],
        *,
        call_id: str,
        actor: str,
        tool_name: str,
        key: str,
        limit_key: str,
        stop_reason: StopReason,
    ) -> GateResult:
        budget = state["budget"]
        message = f"budget exhausted: {key}={budget.get(key)} >= {limit_key}={budget.get(limit_key)}"
        self._set_status(
            state,
            RunStatus.STOPPED,
            stop_reason,
            actor=actor,
            call_id=call_id,
            rule="budget_exhausted",
            details={"budget": key, "limit": limit_key},
        )
        self.store.save()
        return self._deny(
            state=state,
            call_id=call_id,
            actor=actor,
            tool_name=tool_name,
            rule="budget_exhausted",
            code="BUDGET_EXHAUSTED",
            message=message,
            details={"budget": key, "limit_key": limit_key, "stop_reason": stop_reason.value},
        )

    def _find_approval(self, state: dict[str, Any], action_key: str, fingerprint: str | None) -> dict[str, Any] | None:
        for approval in reversed(state.get("approvals", [])):
            if (
                approval.get("action_key") == action_key
                and approval.get("workspace_fingerprint") == fingerprint
                and approval.get("status") in ("PENDING", "APPROVED", "REJECTED")
            ):
                return approval
        return None

    def _create_approval(
        self,
        state: dict[str, Any],
        *,
        call_id: str,
        actor: str,
        tool_name: str,
        spec: ToolSpec,
        normalized: dict[str, Any],
        args_digest: str,
        action_key: str,
        fingerprint: str | None,
    ) -> dict[str, Any]:
        seq = int(state.get("approval_seq", 0)) + 1
        state["approval_seq"] = seq
        approval = {
            "approval_id": f"appr-{seq:04d}",
            "tool_call_id": call_id,
            "requested_by": actor,
            "tool_name": tool_name,
            "risk": spec.risk,
            "action_key": action_key,
            "args_digest": args_digest,
            "arguments_preview": _arguments_preview(tool_name, normalized),
            "workspace_fingerprint": fingerprint,
            "status": "PENDING",
            "requested_at": now_iso(),
        }
        state.setdefault("approvals", []).append(approval)
        return approval

    def _invalidate_on_workspace_change(
        self,
        state: dict[str, Any],
        old_fp: str | None,
        new_fp: str | None,
        call_id: str,
        actor: str,
    ) -> None:
        if old_fp == new_fp:
            return
        ts = now_iso()
        for evidence in state.get("evidence", []):
            if evidence.get("valid") and evidence.get("workspace_fingerprint") != new_fp:
                evidence["valid"] = False
                evidence["invalidated_reason"] = "WORKSPACE_CHANGED"
                evidence["invalidated_at"] = ts
                self._audit(
                    event="evidence_invalidated",
                    stage="state",
                    actor="harness",
                    tool_call_id=call_id,
                    rule="workspace_fingerprint_changed",
                    decision="invalidate",
                    details={
                        "evidence_id": evidence.get("evidence_id"),
                        "kind": evidence.get("kind"),
                        "old_fingerprint": evidence.get("workspace_fingerprint"),
                        "new_fingerprint": new_fp,
                    },
                )
        for approval in state.get("approvals", []):
            if approval.get("status") in ("PENDING", "APPROVED") and approval.get("workspace_fingerprint") != new_fp:
                approval["status"] = "INVALIDATED"
                approval["invalidated_at"] = ts
                approval["invalidated_reason"] = "WORKSPACE_CHANGED"
                self._audit(
                    event="approval_invalidated",
                    stage="approval",
                    actor="harness",
                    tool_call_id=approval.get("tool_call_id"),
                    rule="workspace_fingerprint_changed",
                    decision="invalidate",
                    details={
                        "approval_id": approval.get("approval_id"),
                        "old_fingerprint": approval.get("workspace_fingerprint"),
                        "new_fingerprint": new_fp,
                    },
                )
        pending = state.get("pending_approval_id")
        if pending:
            still_active = any(
                a.get("approval_id") == pending and a.get("status") in ("PENDING", "APPROVED")
                for a in state.get("approvals", [])
            )
            if not still_active:
                state["pending_approval_id"] = None

    # ---------------------------------------------------------------- call
    def precheck(
        self,
        tool_name: str,
        arguments: Any,
        *,
        tool_call_id: str | None = None,
        actor: str = "model",
    ) -> GateResult | None:
        """Validate an incoming model call before smolagents' own schema check.

        smolagents validates tool arguments before invoking a tool; this hook
        lets the gate record malformed/unknown calls as structured gate denials
        (with the original tool_call_id) instead of letting them bypass audit.
        Returns None when the call is well-formed and may proceed to call().
        """
        with self._lock:
            call_id = str(tool_call_id or f"gate-{uuid.uuid4().hex[:12]}")
            if not isinstance(tool_name, str) or tool_name not in self.specs:
                return self._deny(
                    state=self.store.state, call_id=call_id, actor=actor,
                    tool_name=tool_name if isinstance(tool_name, str) else None,
                    rule="unknown_tool", code="UNKNOWN_TOOL",
                    message=f"unknown tool: {tool_name!r}",
                )
            spec = self.specs[tool_name]
            if not isinstance(arguments, dict):
                return self._deny(
                    state=self.store.state, call_id=call_id, actor=actor,
                    tool_name=tool_name, rule="invalid_arguments",
                    code="INVALID_ARGUMENT",
                    message="tool arguments must be a JSON object",
                    details={"errors": ["arguments must be an object"]},
                )
            try:
                spec.args_model.model_validate(arguments)
            except ValidationError as exc:
                errors = []
                for err in exc.errors():
                    loc = ".".join(str(x) for x in err.get("loc", ())) or "<root>"
                    errors.append(f"{loc}: {err.get('msg')}")
                return self._deny(
                    state=self.store.state, call_id=call_id, actor=actor,
                    tool_name=tool_name, rule="invalid_arguments",
                    code="INVALID_ARGUMENT",
                    message="; ".join(errors),
                    details={"errors": errors},
                )
            return None

    def call(
        self,
        tool_name: str,
        arguments: Any,
        handler: Callable[[BaseModel], Any],
        *,
        tool_call_id: str | None = None,
        actor: str = "model",
    ) -> GateResult:
        with self._lock:
            state = self.store.state
            call_id = str(tool_call_id or f"gate-{uuid.uuid4().hex[:12]}")

            if not isinstance(tool_name, str) or tool_name not in self.specs:
                return self._deny(
                    state=state,
                    call_id=call_id,
                    actor=actor,
                    tool_name=tool_name if isinstance(tool_name, str) else None,
                    rule="unknown_tool",
                    code="UNKNOWN_TOOL",
                    message=f"unknown tool: {tool_name!r}",
                )
            spec = self.specs[tool_name]

            if state.get("status") != RunStatus.RUNNING.value:
                return self._deny(
                    state=state,
                    call_id=call_id,
                    actor=actor,
                    tool_name=tool_name,
                    rule="run_state",
                    code="RUN_NOT_ACTIVE",
                    message=f"tool calls are only accepted while RUNNING (status={state.get('status')})",
                )
            if actor not in spec.allowed_actors:
                return self._deny(
                    state=state,
                    call_id=call_id,
                    actor=actor,
                    tool_name=tool_name,
                    rule="actor_permission",
                    code="PERMISSION_DENIED",
                    message=f"actor {actor!r} may not call {tool_name!r}",
                )
            if not isinstance(arguments, dict):
                return self._deny(
                    state=state,
                    call_id=call_id,
                    actor=actor,
                    tool_name=tool_name,
                    rule="invalid_arguments",
                    code="INVALID_ARGUMENT",
                    message="tool arguments must be a JSON object",
                    details={"errors": ["arguments must be an object"]},
                )
            try:
                validated = spec.args_model.model_validate(arguments)
            except ValidationError as exc:
                errors = []
                for err in exc.errors():
                    loc = ".".join(str(x) for x in err.get("loc", ())) or "<root>"
                    errors.append(f"{loc}: {err.get('msg')}")
                return self._deny(
                    state=state,
                    call_id=call_id,
                    actor=actor,
                    tool_name=tool_name,
                    rule="invalid_arguments",
                    code="INVALID_ARGUMENT",
                    message="; ".join(errors),
                    details={"errors": errors},
                )
            normalized = validated.model_dump()
            args_digest = _digest(normalized)
            action_key = _action_key(tool_name, normalized)
            fingerprint = state.get("workspace_fingerprint")
            if fingerprint is None and self.workspace_fingerprint is not None:
                fingerprint = self.workspace_fingerprint()

            # Sandbox preflight: rejected paths never reach a handler.
            if spec.path_mode and spec.path_arg and self.sandbox is not None:
                raw_path = getattr(validated, spec.path_arg)
                try:
                    rel = self.sandbox.resolve(raw_path, mode=spec.path_mode)
                except SandboxViolation as exc:
                    return self._deny(
                        state=state,
                        call_id=call_id,
                        actor=actor,
                        tool_name=tool_name,
                        rule="sandbox_path_preflight",
                        code=exc.code,
                        message=str(exc),
                        details={
                            "path": raw_path,
                            "mode": spec.path_mode,
                            "sandbox_code": exc.code,
                            "decision_by": "sandbox",
                        },
                        stage="sandbox",
                        event="sandbox_denied",
                    )
                self._audit(
                    event="sandbox_check",
                    stage="sandbox",
                    actor=actor,
                    tool_call_id=call_id,
                    rule="path_within_workspace",
                    decision="allow",
                    details={"path": rel, "mode": spec.path_mode},
                )

            budget = state["budget"]
            executed = state.setdefault("executed_actions", {})
            duplicate_window = state.get("duplicate_window") or {"key": None, "count": 0}
            if spec.effect == "write" and action_key in executed:
                return self._deny(
                    state=state,
                    call_id=call_id,
                    actor=actor,
                    tool_name=tool_name,
                    rule="duplicate_executed",
                    code="ALREADY_EXECUTED",
                    message="this exact write call has already been executed; refusing to replay it",
                    details={"original_tool_call_id": executed[action_key].get("tool_call_id")},
                )
            if duplicate_window.get("key") == action_key and int(duplicate_window.get("count", 0)) >= self.max_identical_calls:
                return self._deny(
                    state=state,
                    call_id=call_id,
                    actor=actor,
                    tool_name=tool_name,
                    rule="duplicate_guard",
                    code="DUPLICATE_CALL",
                    message=(
                        f"identical tool and arguments already executed "
                        f"{duplicate_window.get('count')} times in a row (limit {self.max_identical_calls})"
                    ),
                    details={"duplicate_count": duplicate_window.get("count"), "limit": self.max_identical_calls},
                )

            # Budget is checked before asking the operator for approval.
            if int(budget.get("tool_calls_used", 0)) >= int(budget.get("max_tool_calls", 10**9)):
                return self._deny_budget(
                    state, call_id=call_id, actor=actor, tool_name=tool_name,
                    key="tool_calls_used", limit_key="max_tool_calls",
                    stop_reason=StopReason.MAX_TOOL_CALLS,
                )
            if spec.budget_key:
                limit_key, stop = self._budget_limit_for(spec.budget_key)
                if int(budget.get(spec.budget_key, 0)) >= int(budget.get(limit_key, 10**9)):
                    return self._deny_budget(
                        state, call_id=call_id, actor=actor, tool_name=tool_name,
                        key=spec.budget_key, limit_key=limit_key, stop_reason=stop,
                    )

            approval: dict[str, Any] | None = None
            if spec.requires_approval:
                approval = self._find_approval(state, action_key, fingerprint)
                if approval is not None and approval.get("status") == "PENDING":
                    if state.get("status") == RunStatus.RUNNING.value:
                        self._set_status(
                            state, RunStatus.WAITING_APPROVAL, StopReason.APPROVAL_REQUIRED,
                            actor=actor, call_id=call_id, rule="approval_required",
                        )
                        state["pending_approval_id"] = approval["approval_id"]
                        self.store.save()
                    return GateResult(
                        ok=False, tool_call_id=call_id, code="WAITING_APPROVAL",
                        message=f"write operation requires operator approval ({approval['approval_id']})",
                        approval_id=approval["approval_id"], rule="approval_required",
                    )
                if approval is not None and approval.get("status") == "REJECTED":
                    return self._deny(
                        state=state, call_id=call_id, actor=actor, tool_name=tool_name,
                        rule="approval_rejected", code="APPROVAL_REJECTED",
                        message=f"operator rejected approval {approval['approval_id']}",
                        details={"approval_id": approval["approval_id"]},
                    )
                if approval is None or approval.get("status") != "APPROVED":
                    approval = self._create_approval(
                        state, call_id=call_id, actor=actor, tool_name=tool_name, spec=spec,
                        normalized=normalized, args_digest=args_digest, action_key=action_key,
                        fingerprint=fingerprint,
                    )
                    self._set_status(
                        state, RunStatus.WAITING_APPROVAL, StopReason.APPROVAL_REQUIRED,
                        actor=actor, call_id=call_id, rule="approval_required",
                    )
                    state["pending_approval_id"] = approval["approval_id"]
                    self.store.save()
                    self._audit(
                        event="approval_requested", stage="approval", actor=actor,
                        tool_call_id=call_id, rule="approval_required", decision="wait",
                        details={
                            "approval_id": approval["approval_id"],
                            "tool": tool_name,
                            "risk": spec.risk,
                            "args_digest": args_digest,
                            "arguments_preview": approval["arguments_preview"],
                            "workspace_fingerprint": fingerprint,
                        },
                    )
                    return GateResult(
                        ok=False, tool_call_id=call_id, code="WAITING_APPROVAL",
                        message=(
                            f"write operation requires operator approval ({approval['approval_id']}); "
                            "the handler was not executed"
                        ),
                        approval_id=approval["approval_id"], rule="approval_required",
                    )

            # All gate checks passed: reserve budget, record inflight intent and execute.
            now = now_iso()
            budget["tool_calls_used"] = int(budget.get("tool_calls_used", 0)) + 1
            if spec.budget_key:
                budget[spec.budget_key] = int(budget.get(spec.budget_key, 0)) + 1
            if duplicate_window.get("key") == action_key:
                new_count = int(duplicate_window.get("count", 0)) + 1
            else:
                new_count = 1
            state["duplicate_window"] = {"key": action_key, "count": new_count}
            if approval is not None:
                approval["status"] = "CONSUMING"
                approval["consuming_tool_call_id"] = call_id
                approval["consuming_at"] = now
            if spec.effect == "write":
                state["inflight"] = {
                    "tool_call_id": call_id,
                    "tool_name": tool_name,
                    "action_key": action_key,
                    "args_digest": args_digest,
                    "arguments_preview": _arguments_preview(tool_name, normalized),
                    "approval_id": approval.get("approval_id") if approval else None,
                    "status": "EXECUTING",
                    "started_at": now,
                    "workspace_fingerprint_before": fingerprint,
                }
            self.store.save()
            self._audit(
                event="gate_passed", stage="gate", actor=actor, tool_call_id=call_id,
                rule=f"{spec.risk}_risk_allowed", decision="allow",
                details={
                    "tool": tool_name,
                    "effect": spec.effect,
                    "risk": spec.risk,
                    "args_digest": args_digest,
                    "approval_id": approval.get("approval_id") if approval else None,
                    "duplicate_count": new_count,
                },
            )
            if spec.effect == "write":
                if approval is not None:
                    self._audit(
                        event="approval_consumed", stage="approval", actor="harness",
                        tool_call_id=call_id, rule="approval_one_shot", decision="allow",
                        details={
                            "approval_id": approval.get("approval_id"),
                            "original_tool_call_id": approval.get("tool_call_id"),
                            "consumed_by_tool_call_id": call_id,
                        },
                    )
                self._audit(
                    event="execution_started", stage="execution", actor=actor,
                    tool_call_id=call_id, rule="inflight_recorded", decision="allow",
                    details={
                        "tool": tool_name,
                        "action_key": action_key,
                        "approval_id": approval.get("approval_id") if approval else None,
                        "workspace_fingerprint_before": fingerprint,
                    },
                )

            self._hook("after_inflight_saved", state.get("inflight") or {"tool_call_id": call_id, "tool_name": tool_name})
            token = set_current_tool_call_id(call_id)
            started = time.monotonic()
            try:
                result = handler(validated)
            except Exception as exc:  # noqa: BLE001 - translated into structured gate results
                reset_current_tool_call_id(token)
                return self._handle_handler_exception(
                    state, spec, approval, exc, call_id=call_id, actor=actor, tool_name=tool_name,
                    action_key=action_key, started=started,
                )
            except BaseException:
                reset_current_tool_call_id(token)
                raise
            reset_current_tool_call_id(token)
            # Fault injection point: write succeeded, result has NOT been saved yet.
            self._hook("after_handler", {"tool_call_id": call_id, "tool_name": tool_name, "result": result})

            duration_ms = int((time.monotonic() - started) * 1000)
            if spec.effect == "write":
                old_fp = fingerprint
                new_fp = self.workspace_fingerprint() if self.workspace_fingerprint is not None else old_fp
                state["inflight"] = None
                state["workspace_fingerprint"] = new_fp
                if approval is not None:
                    approval["status"] = "CONSUMED"
                    approval["consumed_by_tool_call_id"] = call_id
                    approval["consumed_at"] = now_iso()
                    if state.get("pending_approval_id") == approval.get("approval_id"):
                        state["pending_approval_id"] = None
                self._invalidate_on_workspace_change(state, old_fp, new_fp, call_id, actor)
            result_digest = _digest(result)
            executed[action_key] = {
                "tool_call_id": call_id,
                "tool_name": tool_name,
                "action_key": action_key,
                "args_digest": args_digest,
                "status": "COMPLETED",
                "result_digest": result_digest,
                "finished_at": now_iso(),
                "workspace_fingerprint": state.get("workspace_fingerprint"),
            }
            self.store.save()
            self._audit(
                event="execution_result", stage="execution", actor=actor,
                tool_call_id=call_id, rule="handler_executed", decision="allow",
                details={
                    "tool": tool_name,
                    "duration_ms": duration_ms,
                    "result_digest": result_digest,
                    "result_preview": _result_preview(result),
                    "workspace_fingerprint_after": state.get("workspace_fingerprint"),
                    "approval_id": approval.get("approval_id") if approval else None,
                },
            )
            return GateResult(ok=True, tool_call_id=call_id, code="OK", output=result, rule=f"{spec.risk}_risk_allowed")

    def _handle_handler_exception(
        self,
        state: dict[str, Any],
        spec: ToolSpec,
        approval: dict[str, Any] | None,
        exc: Exception,
        *,
        call_id: str,
        actor: str,
        tool_name: str,
        action_key: str,
        started: float,
    ) -> GateResult:
        duration_ms = int((time.monotonic() - started) * 1000)
        if isinstance(exc, SandboxViolation):
            if spec.effect == "write":
                # Nothing was written by the guarded handler; roll the intent back.
                state["inflight"] = None
                if approval is not None and approval.get("status") == "CONSUMING":
                    approval["status"] = "APPROVED"
                    approval.pop("consuming_tool_call_id", None)
                self.store.save()
            self._audit(
                event="sandbox_denied", stage="sandbox", actor=actor, tool_call_id=call_id,
                rule="handler_sandbox_boundary", decision="deny",
                details={"tool": tool_name, "sandbox_code": exc.code, "message": str(exc)},
            )
            return GateResult(ok=False, tool_call_id=call_id, code=exc.code, message=str(exc), rule="handler_sandbox_boundary")
        if spec.effect == "write":
            # The handler may already have produced a side effect: never replay automatically.
            ts = now_iso()
            unknown = {
                "tool_call_id": call_id,
                "tool_name": tool_name,
                "action_key": action_key,
                "status": "UNKNOWN_RESULT",
                "detected_at": ts,
                "error": f"{type(exc).__name__}: {exc}",
                "workspace_fingerprint_before": (state.get("inflight") or {}).get("workspace_fingerprint_before"),
            }
            state.setdefault("unknown_results", []).append(unknown)
            state["inflight"] = None
            if approval is not None:
                approval["status"] = "UNKNOWN_RESULT"
            self._set_status(
                state, RunStatus.STOPPED, StopReason.UNKNOWN_RESULT,
                actor=actor, call_id=call_id, rule="handler_error_after_side_effect", details={"error": str(exc)},
            )
            self.store.save()
            self._audit(
                event="execution_result", stage="execution", actor=actor, tool_call_id=call_id,
                rule="handler_error_unknown_result", decision="stop",
                details={"tool": tool_name, "duration_ms": duration_ms, "error": f"{type(exc).__name__}: {exc}"},
            )
            return GateResult(
                ok=False, tool_call_id=call_id, code="UNKNOWN_RESULT",
                message="handler failed after side effect started; result is unknown and will not be replayed",
                rule="handler_error_unknown_result",
            )
        self._audit(
            event="execution_result", stage="execution", actor=actor, tool_call_id=call_id,
            rule="handler_exception", decision="deny",
            details={"tool": tool_name, "duration_ms": duration_ms, "error": f"{type(exc).__name__}: {exc}"},
        )
        return GateResult(
            ok=False, tool_call_id=call_id, code="HANDLER_ERROR",
            message=f"{type(exc).__name__}: {exc}", rule="handler_exception",
        )


def _result_preview(result: Any) -> Any:
    if isinstance(result, dict):
        preview: dict[str, Any] = {}
        for key, value in result.items():
            if isinstance(value, str) and len(value) > 300:
                preview[key] = value[:300] + "..."
            else:
                preview[key] = value
        return preview
    text = str(result)
    return text[:300] + ("..." if len(text) > 300 else "")
