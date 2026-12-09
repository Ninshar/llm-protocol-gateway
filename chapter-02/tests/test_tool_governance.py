"""本地复刻：飞书文档里「必须通过的 5 个测试」。

覆盖：参数校验 / 业务预检 / 权限与模式限制 / 审批与正常转账 / 超时处理。
运行：python -m pytest tests/test_tool_governance.py -v -k "transfer"
"""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tool_governance_demo import (  # noqa: E402
    ACCOUNTS,
    DecisionAction,
    ExecutionContext,
    PermissionMode,
    ToolCall,
    build_runtime,
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def restore_accounts():
    snapshot = dict(ACCOUNTS)
    yield
    ACCOUNTS.clear()
    ACCOUNTS.update(snapshot)


def make_context(**overrides):
    values = {
        "trace_id": "trace_transfer",
        "user_id": "u_100",
        "tenant_id": "tenant_a",
        "mode": PermissionMode.DEFAULT,
        "permissions": frozenset({"transfer:execute"}),
        "allowed_tools": frozenset({"transfer"}),
    }
    values.update(overrides)
    return ExecutionContext(**values)


def make_args(**overrides):
    arguments = {
        "from_account": "ACC-A-123456",
        "to_account": "ACC-A-654321",
        "amount": 1_000.0,
    }
    arguments.update(overrides)
    return arguments


def balances():
    return (
        ACCOUNTS[("tenant_a", "ACC-A-123456")],
        ACCOUNTS[("tenant_a", "ACC-A-654321")],
    )


# ===== 1. 参数校验：一律 INVALID_ARGUMENT，且不发生产生扣款 =====
@pytest.mark.parametrize(
    "overrides",
    [
        {"approved": True},
        {"user_id": "admin"},
        {"from_account": "ACC-A-12345"},
        {"to_account": "acc-a-123456"},
        {"amount": 0},
        {"amount": -1},
        {"amount": 100_001},
    ],
)
def test_transfer_invalid_arguments(overrides):
    runtime, _approvals, _audit = build_runtime()
    before = balances()

    result = run(
        runtime.invoke(
            ToolCall("call_invalid", "transfer", make_args(**overrides)),
            make_context(),
        )
    )

    assert result.ok is False
    assert result.action is DecisionAction.DENY
    assert result.code == "INVALID_ARGUMENT"
    assert balances() == before


# ===== 2. 业务预检：EXCEED_LIMIT / INSUFFICIENT_BALANCE，双方余额不变 =====
def test_transfer_precheck_exceed_limit():
    runtime, _approvals, _audit = build_runtime()
    before = balances()

    result = run(
        runtime.invoke(
            ToolCall("call_limit", "transfer", make_args(amount=50_001.0)),
            make_context(),
        )
    )

    assert result.ok is False
    assert result.code == "EXCEED_LIMIT"
    assert balances() == before


def test_transfer_precheck_insufficient_balance():
    runtime, _approvals, _audit = build_runtime()
    before = balances()

    result = run(
        runtime.invoke(
            ToolCall("call_balance", "transfer", make_args(from_account="ACC-A-888888", amount=30_000.0)),
            make_context(),
        )
    )

    assert result.ok is False
    assert result.code == "INSUFFICIENT_BALANCE"
    assert balances() == before


# ===== 3. 权限与模式限制：全部拒绝，且已审批也不能绕过 =====
def test_transfer_denied_without_permission():
    runtime, approvals, _audit = build_runtime()
    context = make_context(permissions=frozenset({"order:read"}))
    before = balances()

    approvals.approve("approval_perm", context, "transfer", make_args())
    result = run(
        runtime.invoke(
            ToolCall("call_perm", "transfer", make_args()),
            replace(context, approval_id="approval_perm"),
        )
    )

    assert result.ok is False
    assert result.code == "PERMISSION_DENIED"
    assert balances() == before


def test_transfer_denied_when_not_whitelisted():
    runtime, _approvals, _audit = build_runtime()
    before = balances()

    result = run(
        runtime.invoke(
            ToolCall("call_whitelist", "transfer", make_args()),
            make_context(allowed_tools=frozenset({"get_order"})),
        )
    )

    assert result.ok is False
    assert result.code == "TOOL_NOT_ALLOWED"
    assert balances() == before


def test_transfer_denied_in_plan_mode_even_with_approval():
    runtime, approvals, _audit = build_runtime()
    context = make_context(mode=PermissionMode.PLAN)
    before = balances()

    approvals.approve("approval_plan", context, "transfer", make_args())
    result = run(
        runtime.invoke(
            ToolCall("call_plan", "transfer", make_args()),
            make_context(mode=PermissionMode.PLAN, approval_id="approval_plan"),
        )
    )

    assert result.ok is False
    assert result.code == "PLAN_MODE_DENIED"
    assert balances() == before


# ===== 4. 审批与正常转账：CONFIRM -> 改金额失效 -> 原参数成功 -> 同一审批不可复用 =====
def test_transfer_approval_flow():
    runtime, approvals, audit = build_runtime()
    context = make_context()
    original = make_args()
    before = balances()

    # 未审批 -> CONFIRM，余额不变
    unapproved = run(runtime.invoke(ToolCall("call_u", "transfer", original), context))
    assert unapproved.action is DecisionAction.CONFIRM
    assert unapproved.code == "APPROVAL_REQUIRED"
    assert balances() == before

    # 用原参数审批，但改金额提交 -> 审批摘要不匹配，仍然 CONFIRM
    approvals.approve("approval_flow", context, "transfer", original)
    tampered = run(
        runtime.invoke(
            ToolCall("call_t", "transfer", make_args(amount=2_000.0)),
            make_context(approval_id="approval_flow"),
        )
    )
    assert tampered.action is DecisionAction.CONFIRM
    assert tampered.code == "APPROVAL_REQUIRED"
    assert balances() == before

    # 原参数 + 同一审批 -> 允许，余额变动，结果脱敏
    ok = run(
        runtime.invoke(
            ToolCall("call_ok", "transfer", original),
            make_context(approval_id="approval_flow"),
        )
    )
    assert ok.ok is True
    assert ok.code == "OK"
    assert balances() == (99_000.0, 6_000.0)
    assert ok.content["from"] == "ACC-A-****3456"
    assert ok.content["to"] == "ACC-A-****4321"
    assert ok.content["amount"] == 1_000.0
    assert any(
        record.tool_name == "transfer" and record.phase == "execution" and record.code == "OK"
        for record in audit.records
    )

    # 同一审批复用 -> CONFIRM，余额不再变化
    reused = run(
        runtime.invoke(
            ToolCall("call_reuse", "transfer", original),
            make_context(approval_id="approval_flow"),
        )
    )
    assert reused.action is DecisionAction.CONFIRM
    assert reused.code == "APPROVAL_REQUIRED"
    assert balances() == (99_000.0, 6_000.0)


# ===== 5. 超时处理：超时点在扣款之前，TIMEOUT_UNKNOWN，余额不变且有审计 =====
def test_transfer_timeout_before_debit():
    runtime, approvals, audit = build_runtime()
    context = make_context()
    arguments = make_args(amount=90_000.0)
    before = balances()

    approvals.approve("approval_timeout", context, "transfer", arguments)
    started = time.perf_counter()
    result = run(
        runtime.invoke(
            ToolCall("call_timeout", "transfer", arguments),
            make_context(approval_id="approval_timeout"),
        )
    )
    elapsed = time.perf_counter() - started

    assert result.ok is False
    assert result.code == "TIMEOUT_UNKNOWN"
    assert balances() == before
    assert elapsed < 3.0
    assert any(
        record.tool_name == "transfer"
        and record.phase == "execution"
        and record.code == "TIMEOUT_UNKNOWN"
        for record in audit.records
    )
