"""Guarded Coding Harness：给代码生成 Agent 套上受控执行外壳。

上游 smolagents 只通过 `harness.adapters` 调用；本包其余模块不依赖它。
对外唯一运行入口是 `harness.harness.Harness.run()`。
"""

from .config import Policy
from .harness import Harness
from .models import ActionKind, Decision, RunState, TaskSpec, ToolCall

__version__ = "0.2.0"

__all__ = [
    "ActionKind",
    "Decision",
    "Harness",
    "Policy",
    "RunState",
    "TaskSpec",
    "ToolCall",
]
