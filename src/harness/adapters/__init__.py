"""适配器层：唯一允许接触上游 Agent 框架的地方。"""

from .backend import (
    AgentBackend,
    BackendError,
    FakeModel,
    ScriptedBackend,
    build_call,
    extract_json_object,
    parse_call,
    tool_call,
)
from .smolagents_backend import SmolagentsBackend

__all__ = [
    "AgentBackend",
    "BackendError",
    "FakeModel",
    "ScriptedBackend",
    "SmolagentsBackend",
    "build_call",
    "extract_json_object",
    "parse_call",
    "tool_call",
]
