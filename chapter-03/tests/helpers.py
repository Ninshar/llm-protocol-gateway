"""Shared fixtures/constants for the chapter-03 offline test-suite."""

from __future__ import annotations

import pathlib
import sys
from typing import Any

from demo_content import (
    FIXED_SERVICE,
    LEDGER_REL,
    MODIFIED_SERVICE_COMMENT,
    SERVICE_REL,
    TEST_FIX_TASK,
    UNDERSTAND_TASK,
)
from fake_model import FakeModel
from harness import GuardedCodingHarness

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEMO_REPO = ROOT / "demo_repo"


def action(name: str, arguments: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    item = {"name": name, "arguments": arguments or {}}
    item.update(extra)
    return item


def read_service() -> dict[str, Any]:
    return action("read_file", {"path": SERVICE_REL, "start_line": 1, "end_line": 80})


def read_ledger() -> dict[str, Any]:
    return action("read_file", {"path": LEDGER_REL, "start_line": 1, "end_line": 80})


def write_service(content: str = FIXED_SERVICE) -> dict[str, Any]:
    return action("write_file", {"path": SERVICE_REL, "content": content})


def plan(plan_text: str = "先读代码与测试，再修复并运行测试") -> dict[str, Any]:
    return action("update_plan", {"plan": plan_text})


def run_tests() -> dict[str, Any]:
    return action("run_tests", {})


def final(answer: str = "已完成修复并通过测试。") -> dict[str, Any]:
    return action("final_answer", {"answer": answer})


def make_harness(tmp_path: pathlib.Path, *, name: str = "run", **kwargs: Any) -> GuardedCodingHarness:
    params: dict[str, Any] = {
        "source_repo": DEMO_REPO,
        "state_dir": tmp_path / name,
        "task": TEST_FIX_TASK,
        "mode": "fix_tests",
    }
    params.update(kwargs)
    return GuardedCodingHarness.create(**params)


def approve_and_resume(h: GuardedCodingHarness, actions: list[Any], **fakemodel_kwargs: Any):
    h.approve()
    model = FakeModel(actions, **fakemodel_kwargs)
    return h.resume(model), model


def drive_fix_to_completion(h: GuardedCodingHarness) -> tuple[Any, list[FakeModel]]:
    """Run a standard read -> approved write -> tests -> final_answer flow."""
    m1 = FakeModel([plan(), read_service(), write_service()])
    outcome1 = h.run(m1)
    assert outcome1.status == "WAITING_APPROVAL"
    h.approve()
    m2 = FakeModel([
        write_service(),
        run_tests(),
        final("已修复 fee_for 的向上取整与 1 分保底，并在 transfer_with_fee 中先预检 cents + fee 的余额，测试通过。"),
    ])
    outcome2 = h.resume(m2)
    return outcome2, [m1, m2]


class FakeInterrupt(Exception):
    """Simulates a normal recoverable model/network interruption."""
