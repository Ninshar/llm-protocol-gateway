"""Strict argument schemas, tool specifications and smolagents Tool adapters."""

from __future__ import annotations

import ast
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from smolagents import Tool as SmolTool

from gate import ToolGateError, ToolSpec, current_tool_call_id


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ListFilesArgs(_StrictModel):
    path: str = Field(min_length=1, max_length=500)


class ReadFileArgs(_StrictModel):
    path: str = Field(min_length=1, max_length=500)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    @model_validator(mode="after")
    def _range(self) -> "ReadFileArgs":
        if self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        if self.end_line - self.start_line + 1 > 400:
            raise ValueError("requested line range is too large; read at most 400 lines at a time")
        return self


class SearchCodeArgs(_StrictModel):
    query: str = Field(min_length=1, max_length=200)


class ShowDiffArgs(_StrictModel):
    pass


class UpdatePlanArgs(_StrictModel):
    plan: str = Field(min_length=1, max_length=4000)


class RunTestsArgs(_StrictModel):
    pass


class WriteFileArgs(_StrictModel):
    path: str = Field(min_length=1, max_length=500)
    content: str

    @field_validator("content")
    @classmethod
    def _valid_python(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 256_000:
            raise ValueError("content is too large")
        try:
            ast.parse(value)
        except SyntaxError as exc:
            raise ValueError(f"content is not syntactically valid Python: {exc}") from exc
        return value


class FinalAnswerArgs(_StrictModel):
    answer: Any


def build_tool_specs(*, include_write: bool = True) -> dict[str, ToolSpec]:
    specs: dict[str, ToolSpec] = {
        "list_files": ToolSpec(
            name="list_files", args_model=ListFilesArgs, effect="read", risk="low",
            path_arg="path", path_mode="read",
        ),
        "read_file": ToolSpec(
            name="read_file", args_model=ReadFileArgs, effect="read", risk="low",
            path_arg="path", path_mode="read",
        ),
        "search_code": ToolSpec(name="search_code", args_model=SearchCodeArgs, effect="read", risk="low"),
        "show_diff": ToolSpec(name="show_diff", args_model=ShowDiffArgs, effect="read", risk="low"),
        "update_plan": ToolSpec(name="update_plan", args_model=UpdatePlanArgs, effect="control", risk="low"),
        "run_tests": ToolSpec(
            name="run_tests", args_model=RunTestsArgs, effect="test", risk="medium",
            budget_key="test_runs_used",
        ),
        "final_answer": ToolSpec(name="final_answer", args_model=FinalAnswerArgs, effect="control", risk="low"),
    }
    if include_write:
        specs["write_file"] = ToolSpec(
            name="write_file",
            args_model=WriteFileArgs,
            effect="write",
            risk="high",
            requires_approval=True,
            path_arg="path",
            path_mode="write",
            budget_key="writes_used",
        )
    return specs


class _GuardedToolMixin:
    """Adapter between smolagents Tool.forward and the gate."""

    harness: Any

    def __init__(self, harness: Any):
        self.harness = harness
        super().__init__()

    def _invoke(self, name: str, arguments: dict[str, Any], *, as_json: bool = True) -> Any:
        result = self.harness.invoke_tool(name, arguments, tool_call_id=current_tool_call_id())
        if not result.ok:
            raise ToolGateError(result)
        if as_json:
            return json.dumps(result.output, ensure_ascii=False, default=str)
        return result.output


class ListFilesTool(_GuardedToolMixin, SmolTool):
    name = "list_files"
    description = (
        "List files under a workspace-relative directory (use '.' for the repository root). "
        "Returns JSON with files[{path, bytes}] and a truncated flag."
    )
    inputs = {"path": {"type": "string", "description": "Workspace-relative directory or file path."}}
    output_type = "string"

    def forward(self, path: str) -> str:
        return self._invoke("list_files", {"path": path})


class ReadFileTool(_GuardedToolMixin, SmolTool):
    name = "read_file"
    description = (
        "Read a UTF-8 text file in the workspace with line numbers. "
        "Returns JSON {path, total_lines, start_line, end_line, content, content_with_line_numbers, truncated}. "
        "Cite files as path:line or path:start-end."
    )
    inputs = {
        "path": {"type": "string", "description": "Workspace-relative file path."},
        "start_line": {"type": "integer", "description": "1-based first line."},
        "end_line": {"type": "integer", "description": "1-based last line (>= start_line, at most 400 lines)."},
    }
    output_type = "string"

    def forward(self, path: str, start_line: int, end_line: int) -> str:
        return self._invoke("read_file", {"path": path, "start_line": start_line, "end_line": end_line})


class SearchCodeTool(_GuardedToolMixin, SmolTool):
    name = "search_code"
    description = "Literal case-insensitive text search across workspace text files; returns JSON matches[{path,line,text}]."
    inputs = {"query": {"type": "string", "description": "Literal text to search for."}}
    output_type = "string"

    def forward(self, query: str) -> str:
        return self._invoke("search_code", {"query": query})


class ShowDiffTool(_GuardedToolMixin, SmolTool):
    name = "show_diff"
    description = "Show a unified diff of the current workspace against the pristine baseline. Returns JSON {diff, changes}."
    inputs = {}
    output_type = "string"

    def forward(self) -> str:
        return self._invoke("show_diff", {})


class UpdatePlanTool(_GuardedToolMixin, SmolTool):
    name = "update_plan"
    description = (
        "Record/update your short plan in durable run state. Call this first with a concise plan "
        "(what you will inspect, change, and test). Returns JSON {ok:true}."
    )
    inputs = {"plan": {"type": "string", "description": "Concise plan text."}}
    output_type = "string"

    def forward(self, plan: str) -> str:
        return self._invoke("update_plan", {"plan": plan})


class RunTestsTool(_GuardedToolMixin, SmolTool):
    name = "run_tests"
    description = (
        "Run the program-configured test command in the sandbox. No command argument is accepted. "
        "Returns JSON with exit_code, timed_out, cancelled, summary{passed,failed,errors}, output, evidence_id."
    )
    inputs = {}
    output_type = "string"

    def forward(self) -> str:
        return self._invoke("run_tests", {})


class WriteFileTool(_GuardedToolMixin, SmolTool):
    name = "write_file"
    description = (
        "Propose writing a full Python source file under src/. High risk: this call pauses the run in "
        "WAITING_APPROVAL and does not execute until an operator approves this exact path+content. "
        "It never accepts test or config paths. Returns JSON on success or a structured error."
    )
    inputs = {
        "path": {"type": "string", "description": "Workspace-relative path under src/ ending in .py."},
        "content": {"type": "string", "description": "Complete new UTF-8 Python file content."},
    }
    output_type = "string"

    def forward(self, path: str, content: str) -> str:
        return self._invoke("write_file", {"path": path, "content": content})


class FinalAnswerTool(_GuardedToolMixin, SmolTool):
    name = "final_answer"
    description = (
        "Submit the final answer. This is still a gated tool call and the program verifies deliverables "
        "(diff + current test evidence, or grounded citations) before entering COMPLETED. "
        "If verification fails, the error is returned to you and you may continue."
    )
    inputs = {"answer": {"type": "any", "description": "Final response or report text."}}
    output_type = "any"

    def forward(self, answer: Any) -> Any:
        return self._invoke("final_answer", {"answer": answer}, as_json=False)


def build_tools(harness: Any) -> list[SmolTool]:
    tools: list[SmolTool] = [
        ListFilesTool(harness),
        ReadFileTool(harness),
        SearchCodeTool(harness),
        ShowDiffTool(harness),
        UpdatePlanTool(harness),
        RunTestsTool(harness),
    ]
    if getattr(harness, "mode", None) == "fix_tests":
        tools.append(WriteFileTool(harness))
    tools.append(FinalAnswerTool(harness))
    return tools
