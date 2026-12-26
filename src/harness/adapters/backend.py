"""后端协议：主循环只认 `next_call()`，不认任何具体 Agent 框架。

这是"与上游保持独立"的关键切口——smolagents 只是一个实现这个协议的适配器。
`FakeModel` 是同一协议的离线实现，测试与演练不需要真实模型。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from ..models import ActionKind, ToolCall


class BackendError(RuntimeError):
    """后端给出的动作无法解析、不合契约，或脚本已用尽。"""


@runtime_checkable
class AgentBackend(Protocol):
    def next_call(self, goal: str, observations: Sequence[str], step: int) -> ToolCall:
        """根据目标与历史观察，提出**一个**下一步工具调用。"""
        ...


def _as_text(value: Any, field: str) -> str:
    if value is None or not str(value).strip():
        raise BackendError(f"动作缺少字段 {field}")
    return str(value)


def build_call(
    kind: ActionKind,
    *,
    tool_call_id: str = "",
    path: str | None = None,
    content: str | None = None,
    command: Sequence[str] | None = None,
    note: str = "",
) -> ToolCall:
    return ToolCall(
        tool_call_id=tool_call_id,
        kind=kind,
        path=path,
        content=content,
        command=tuple(command) if command is not None else None,
        note=note,
    )


def tool_call(
    index: int,
    kind: ActionKind,
    *,
    path: str | None = None,
    content: str | None = None,
    command: Sequence[str] | None = None,
    note: str = "",
) -> ToolCall:
    """构造带确定性 tool_call_id 的调用，便于测试与审计定位。"""
    return build_call(
        kind,
        tool_call_id=f"call-{index:03d}",
        path=path,
        content=content,
        command=command,
        note=note,
    )


def parse_call(payload: Mapping[str, Any], index: int) -> ToolCall:
    """把模型输出的 JSON 字典校验成 ToolCall，任何越界字段都不放过。"""
    if not isinstance(payload, Mapping):
        raise BackendError(f"动作必须是对象，收到 {type(payload).__name__}")
    raw_kind = str(payload.get("kind", "")).strip()
    try:
        kind = ActionKind(raw_kind)
    except ValueError as exc:
        raise BackendError(f"未知动作类型: {raw_kind!r}") from exc

    tool_call_id = str(payload.get("tool_call_id") or f"call-{index:03d}")
    note = str(payload.get("note") or "")
    if kind is ActionKind.WRITE_FILE:
        return build_call(
            kind,
            tool_call_id=tool_call_id,
            path=_as_text(payload.get("path"), "path"),
            content=str(payload.get("content", "")),
            note=note,
        )
    if kind is ActionKind.READ_FILE:
        return build_call(
            kind, tool_call_id=tool_call_id, path=_as_text(payload.get("path"), "path"), note=note
        )
    if kind is ActionKind.RUN_COMMAND:
        command = payload.get("command")
        if not isinstance(command, (list, tuple)) or not command:
            raise BackendError("run_command 需要非空 command 数组")
        if not all(isinstance(part, str) and part for part in command):
            raise BackendError("command 的每个元素都必须是非空字符串")
        return build_call(kind, tool_call_id=tool_call_id, command=tuple(command), note=note)
    return build_call(ActionKind.FINISH, tool_call_id=tool_call_id, note=note)


def extract_json_object(text: str) -> dict:
    """从模型输出里捞出第一个完整 JSON 对象（容忍前后包裹文字）。"""
    depth = 0
    start = -1
    for index, char in enumerate(text):
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                candidate = text[start : index + 1]
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return parsed
    raise BackendError("模型输出中没有可解析的 JSON 对象")


class FakeModel:
    """确定性脚本后端：按顺序吐出预置调用，可指定第几次提议时崩溃。

    - 脚本用尽 → BackendError（Harness 记为 model_exhausted，不是崩溃）；
    - `crash_at` → RuntimeError（模拟模型服务/进程级故障，Harness 记 CRASHED）。
    """

    def __init__(self, calls: Sequence[ToolCall], crash_at: int | None = None):
        self._calls = list(calls)
        self._crash_at = crash_at
        self.calls = 0

    @property
    def remaining(self) -> int:
        return len(self._calls) - self.calls

    def next_call(self, goal: str, observations: Sequence[str], step: int) -> ToolCall:
        if self._crash_at is not None and self.calls == self._crash_at:
            self.calls += 1
            raise RuntimeError("模拟崩溃：模型服务不可用")
        if self.calls >= len(self._calls):
            raise BackendError("脚本动作已用尽")
        call = self._calls[self.calls]
        self.calls += 1
        return call


# 兼容旧名字
ScriptedBackend = FakeModel
