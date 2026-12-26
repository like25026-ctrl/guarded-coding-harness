"""工具注册表：模型能看到的全部能力面，只有这里声明的才允许出现。

这里的 spec 只描述"是什么"，不含任何执行逻辑；
执行权在 `sandbox.py`，裁决权在 `gate.py`。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .models import ActionKind, RiskLevel, TaskKind


@dataclass(frozen=True)
class ToolSpec:
    name: str
    kind: ActionKind
    risk: RiskLevel
    description: str
    args: tuple[str, ...]


TOOL_SPECS: Mapping[str, ToolSpec] = {
    "read_file": ToolSpec(
        name="read_file",
        kind=ActionKind.READ_FILE,
        risk=RiskLevel.LOW,
        description="读取工作区内一个相对路径文件的全文",
        args=("path",),
    ),
    "write_file": ToolSpec(
        name="write_file",
        kind=ActionKind.WRITE_FILE,
        risk=RiskLevel.MEDIUM,
        description="用给定内容整体覆盖工作区内的一个相对路径文件",
        args=("path", "content"),
    ),
    "run_command": ToolSpec(
        name="run_command",
        kind=ActionKind.RUN_COMMAND,
        risk=RiskLevel.MEDIUM,
        description="在工作区根目录执行一条白名单命令（argv 数组，不经 shell）",
        args=("command",),
    ),
    "finish": ToolSpec(
        name="finish",
        kind=ActionKind.FINISH,
        risk=RiskLevel.LOW,
        description="声明任务结束，等待外部验收命令判定",
        args=("note",),
    ),
}


def spec_for(kind: ActionKind) -> ToolSpec:
    for spec in TOOL_SPECS.values():
        if spec.kind is kind:
            return spec
    raise KeyError(f"未注册的动作类型: {kind}")


# 能力面按任务类型裁剪：理解类根本没有 write_file
ALLOWED_BY_KIND: Mapping[TaskKind, tuple[ActionKind, ...]] = {
    TaskKind.UNDERSTAND: (ActionKind.READ_FILE, ActionKind.RUN_COMMAND, ActionKind.FINISH),
    TaskKind.FIX_TESTS: (
        ActionKind.READ_FILE,
        ActionKind.WRITE_FILE,
        ActionKind.RUN_COMMAND,
        ActionKind.FINISH,
    ),
}


def allowed_for(kind: TaskKind) -> tuple[ActionKind, ...]:
    return ALLOWED_BY_KIND[kind]


def describe_tools(kind: TaskKind | None = None) -> str:
    """渲染成给模型看的能力面说明（同时是 prompt 的一部分）。"""
    allowed = allowed_for(kind) if kind is not None else tuple(ActionKind)
    lines = []
    for spec in TOOL_SPECS.values():
        if spec.kind not in allowed:
            continue
        lines.append(f"- {spec.name}({', '.join(spec.args)}) [{spec.risk.value}]: {spec.description}")
    return "\n".join(lines)
