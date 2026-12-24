"""smolagents integration: a ToolCallingAgent subclass plus thin adapters.

The smolagents loop is left untouched: we only pass guarded tools, a
step_callback, final_answer_checks, and replay persisted messages as a
MemoryStep when resuming in a new process.
"""

from __future__ import annotations

import copy
import json
import uuid
from typing import Any

from smolagents import ToolCallingAgent
from smolagents.memory import MemoryStep, ToolCall
from smolagents.models import ChatMessage
from smolagents.monitoring import LogLevel
from smolagents.utils import AgentToolCallError

from gate import (
    reset_current_tool_call_id,
    set_current_tool_call_id,
)
from tools import build_tools


class ReplayStep(MemoryStep):
    """A memory step that replays previously persisted messages."""

    def __init__(self, messages: list[dict[str, Any]]):
        self.messages = copy.deepcopy(messages)

    def to_messages(self, summary_mode: bool = False) -> list[ChatMessage]:
        return [ChatMessage.from_dict(copy.deepcopy(m)) for m in self.messages]

    def dict(self) -> dict[str, Any]:
        return {"type": "replay", "replayed_messages": copy.deepcopy(self.messages)}


def build_instructions(harness: Any) -> str:
    cfg = harness.config
    common = """
You are the decision maker inside a Guarded Coding Harness. The program — not you — owns gates,
execution boundaries, durable state, approvals, audit and final acceptance. You can only act through
the provided tools, which return JSON strings.

Rules:
- Call exactly one tool per step. Start by calling update_plan with a short plan.
- Never try to bypass the harness: no absolute paths, no '..', no shell commands, no direct file
  access. Only workspace-relative paths are accepted.
- When a call returns a structured error (JSON with ok=false, code, tool_call_id, maybe approval_id),
  read the code/message and adapt. Do not repeat a rejected call unchanged.
- A write_file call is high risk. The first attempt pauses the run in WAITING_APPROVAL and does NOT
  modify files. An operator may approve that exact path+content. After approval, submit the exact
  same write_file call (same path and identical content) once; it runs exactly once. Repeating an
  executed write is rejected as ALREADY_EXECUTED.
- Any source change invalidates previous test evidence. Run_TESTS after your last edit.
- final_answer is itself a gated tool call. The program checks deliverables; if it says the final
  answer is rejected, continue working and only submit final_answer again after fixing the issue.
  Never claim success while the state is not COMPLETED.
""".strip()
    if harness.mode == "fix_tests":
        mode_block = f"""
Task mode: fix_tests (repair a repository so its tests pass).
- Allowed edits: Python files under src/ only, via write_file (one complete file at a time).
  tests/, pytest config and every other path are read-only.
- First inspect with list_files, read_file and search_code; run_tests uses the fixed program command.
- The acceptance deliverable is: a non-empty source diff versus the pristine baseline AND valid test
  evidence (kind=test_run, passed=true) whose workspace_fingerprint equals the CURRENT workspace.
- If you modify a source file after a green run_tests, that old evidence is invalidated. You must
  call run_tests again (or you will get STALE_TEST_EVIDENCE / MISSING_DELIVERABLES on final_answer).
- On final_answer, the program independently re-runs the test suite on the current workspace and
  writes artifacts/diff.patch + artifacts/acceptance.json.
- Your final_answer text should summarize root cause, the change (with file:line citations) and the
  test result.
""".strip()
    else:
        terms = ", ".join(cfg.get("required_terms", [])) or "(none specified)"
        required_reads = ", ".join(cfg.get("required_reads", [])) or "(none specified)"
        mode_block = f"""
Task mode: understand (read-only code comprehension).
- Do not modify files. Only read/list/search/diff tools are available.
- Use read_file for every file you intend to cite: the program records which files you actually read.
- The deliverable is a grounded final answer. Every key claim must include a citation in the form
  `relative/path.py:line` or `relative/path.py:start-end`; line numbers must exist and be within the
  file. You need at least {cfg.get('min_citations', 2)} valid citations to files you read.
- Required files to read: {required_reads}
- Your answer must explicitly mention these terms: {terms}
- On final_answer the program verifies citations/required terms and writes artifacts/answer.md and
  artifacts/acceptance.json.
""".strip()
    return common + "\n\n" + mode_block


class GuardedToolCallingAgent(ToolCallingAgent):
    """Adds a guarded tool set, step accounting, acceptance and resume replay."""

    def __init__(self, *, harness: Any, model: Any, max_steps: int):
        self.harness = harness
        self._pending_tool_calls: list[ToolCall] = []
        self.last_tool_call_id: str | None = None
        self.tool_call_ids: list[str] = []
        tools = build_tools(harness)
        super().__init__(
            tools=tools,
            model=model,
            instructions=build_instructions(harness),
            max_steps=max_steps,
            verbosity_level=harness.config.get("verbosity_level", LogLevel.ERROR),
            stream_outputs=False,
            max_tool_threads=1,
            step_callbacks=[harness._on_step],
            final_answer_checks=[harness._accept_final_answer],
            return_full_result=True,
        )

    def _step_stream(self, memory_step: Any):
        # Observe ToolCall events yielded by smolagents before process_tool_calls
        # executes them, so the harness can keep the model's original call ids.
        self._pending_tool_calls = []
        for output in super()._step_stream(memory_step):
            if isinstance(output, ToolCall):
                self._pending_tool_calls.append(output)
            yield output

    def _take_pending_call_id(self, tool_name: str) -> str | None:
        for index, tc in enumerate(self._pending_tool_calls):
            if tc.name == tool_name:
                self._pending_tool_calls.pop(index)
                return tc.id
        return None

    def execute_tool_call(self, tool_name: str, arguments: Any) -> Any:
        call_id = self._take_pending_call_id(tool_name) or f"local-{uuid.uuid4().hex[:10]}"
        self.last_tool_call_id = call_id
        self.tool_call_ids.append(call_id)
        # Make the Gate, not smolagents' pre-validation, the recorded entry point
        # for malformed/unknown calls as well.
        precheck = self.harness.gate.precheck(tool_name, arguments, tool_call_id=call_id, actor="model")
        if precheck is not None:
            raise AgentToolCallError(json.dumps(precheck.to_dict(), ensure_ascii=False), self.logger)
        token = set_current_tool_call_id(call_id)
        try:
            return super().execute_tool_call(tool_name, arguments)
        finally:
            reset_current_tool_call_id(token)

    def persisted_replay_messages(self, pending: Any = None) -> list[dict[str, Any]]:
        """Serialize the conversation (without system prompt) for durable resume."""
        try:
            system_messages = self.memory.system_prompt.to_messages()
        except Exception:
            system_messages = []
        messages: list[ChatMessage] = []
        for step in self.memory.steps:
            messages.extend(step.to_messages())
        if pending is not None:
            messages.extend(pending.to_messages())
        # Exclude the leading system prompt(s); the new agent rebuilds it from code.
        if system_messages and messages and messages[0].role == system_messages[0].role:
            # Task messages start with role=user, system prompt is role=system.
            pass
        serialized: list[dict[str, Any]] = []
        for message in messages:
            if message.role.value == "system":
                continue
            serialized.append(json_loads(message.model_dump_json()))
        return serialized


def json_loads(text: str) -> dict[str, Any]:
    import json

    return json.loads(text)
