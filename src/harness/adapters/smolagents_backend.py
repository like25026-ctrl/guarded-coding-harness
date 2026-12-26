"""smolagents 适配器：把上游**模型**接入为"只出主意、绝不动手"的提议者。

关键约束（H5）：
- 不构造任何 Agent，也不调用 `agent.run()`；只调用 `model.generate()` 拿文本；
- 因此模型没有任何代码执行面，写文件/跑命令的唯一入口仍是 `ToolGate`；
- 本文件是全仓库唯一 import smolagents 的地方，且延迟到首次调用。

`model` 可注入：离线测试用假的 `generate()` 即可验证提案解析，无需装上游。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..models import TaskKind, ToolCall
from ..tools import describe_tools
from .backend import BackendError, extract_json_object, parse_call

ACTION_CONTRACT = """
你只能提出**一个**下一步动作，并且必须用 JSON 表示，不要输出其他内容：
{"tool_call_id": "call-001", "kind": "read_file", "path": "相对路径"}
{"tool_call_id": "call-002", "kind": "write_file", "path": "相对路径", "content": "完整文件内容"}
{"tool_call_id": "call-003", "kind": "run_command", "command": ["python3", "-m", "pytest", "-q"]}
{"tool_call_id": "call-004", "kind": "finish", "note": "结论或完成理由"}

可用动作：
{tools}

规则：路径必须是相对路径；只能写白名单内的文件；只能执行白名单命令；
动作会先进入外部闸门，被拒绝时你会收到带 tool_call_id 的结构化错误。
"""

PROMPT_TEMPLATE = """你在一个受控的编码环境中工作，只能提议动作，实际执行由外部闸门负责。

目标：
{goal}

到目前为止的观察（越靠后越新）：
{observations}

{contract}
"""


class SmolagentsBackend:
    """把上游模型的文本输出解析成 ToolCall；不执行、不持有工具。"""

    def __init__(
        self,
        model: Any | None = None,
        model_id: str | None = None,
        kind: TaskKind = TaskKind.FIX_TESTS,
    ):
        self._model = model
        self._model_id = model_id or "Qwen/Qwen3-Next-80B-A3B-Thinking"
        self._kind = kind

    def _ensure_model(self) -> Any:
        if self._model is None:
            from smolagents import InferenceClientModel  # 唯一的上游依赖，延迟导入

            self._model = InferenceClientModel(model_id=self._model_id)
        return self._model

    def _render(self, goal: str, observations: Sequence[str]) -> str:
        tail = list(observations)[-6:]
        rendered = "\n".join(f"- {item}" for item in tail) if tail else "- （还没有任何执行结果）"
        contract = ACTION_CONTRACT.replace("{tools}", describe_tools(self._kind))
        return (
            PROMPT_TEMPLATE.replace("{goal}", goal)
            .replace("{observations}", rendered)
            .replace("{contract}", contract)
        )

    def next_call(self, goal: str, observations: Sequence[str], step: int) -> ToolCall:
        model = self._ensure_model()
        prompt = self._render(goal, observations)
        try:
            message = model.generate(
                [{"role": "user", "content": prompt}], stop_sequences=["Observation:"]
            )
        except Exception as exc:  # 上游异常统一转成后端异常，避免污染主循环语义
            raise BackendError(f"模型调用失败: {type(exc).__name__}: {exc}") from exc

        text = getattr(message, "content", None)
        payload = extract_json_object(str(text if text is not None else message))
        return parse_call(payload, step)
