"""跨模块共享的数据结构：工具调用、判定、执行结果、状态与运行摘要。

约定：
- 全部为不可变 dataclass，构造后不可被 handler 篡改；
- 拒绝/失败是"数据"，不是异常；异常只留给真正的基础设施故障。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import Policy

DEFAULT_VERIFY_COMMAND: tuple[str, ...] = (
    "python3",
    "-m",
    "pytest",
    "-q",
    "-p",
    "no:cacheprovider",
)


class ActionKind(str, Enum):
    """Agent 被允许表达的动作类型，除此之外一律拒绝。"""

    READ_FILE = "read_file"
    WRITE_FILE = "write_file"
    RUN_COMMAND = "run_command"
    FINISH = "finish"


class TaskKind(str, Enum):
    """两类仓库任务，决定能力面与验收策略。"""

    UNDERSTAND = "understand"  # 代码理解：只读 + 证据 + 引用校验
    FIX_TESTS = "fix_tests"  # 测试修复：可写 + 外部命令验收


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


RISK_ORDER: Mapping[str, int] = {"low": 0, "medium": 1, "high": 2}


class Decision(str, Enum):
    """Gate 对一次 Tool Call 的结论。"""

    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"
    ALREADY_APPLIED = "already_applied"  # 恢复时命中已完成副作用，直接跳过


@dataclass(frozen=True)
class ToolCall:
    """模型提出、尚未执行的一次工具调用；`tool_call_id` 是追溯主键。"""

    tool_call_id: str
    kind: ActionKind
    path: str | None = None
    content: str | None = None
    command: tuple[str, ...] | None = None
    note: str = ""

    def signature(self) -> str:
        """动作身份（不含 tool_call_id），用于重复动作检测。"""
        body = {
            "kind": self.kind.value,
            "path": self.path or "",
            "command": list(self.command or ()),
            "content_sha256": _sha(self.content) if self.content is not None else "",
        }
        return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()

    def effect_id(self) -> str | None:
        """有副作用的动作返回幂等 ID；只读与 finish 返回 None。"""
        if self.kind is ActionKind.WRITE_FILE:
            return "write:" + hashlib.sha256(
                f"{self.path or ''}|{_sha(self.content or '')}".encode("utf-8")
            ).hexdigest()
        if self.kind is ActionKind.RUN_COMMAND:
            return "exec:" + hashlib.sha256(" ".join(self.command or ()).encode("utf-8")).hexdigest()
        return None

    def target(self) -> str:
        if self.kind is ActionKind.RUN_COMMAND:
            return " ".join(self.command or ())
        return self.path or ""

    def describe(self) -> str:
        if self.kind is ActionKind.WRITE_FILE:
            return f"write_file {self.path} ({len(self.content or '')} 字符)"
        if self.kind is ActionKind.READ_FILE:
            return f"read_file {self.path}"
        if self.kind is ActionKind.RUN_COMMAND:
            return "run_command " + " ".join(self.command or ())
        return "finish"

    def to_dict(self) -> dict:
        return {
            "tool_call_id": self.tool_call_id,
            "kind": self.kind.value,
            "target": self.target(),
            "note": self.note,
        }


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class TaskSpec:
    """一次受控运行的输入契约；验收命令只能来自这里，不读仓库内配置。"""

    run_id: str
    goal: str
    workspace: Path
    kind: TaskKind = TaskKind.FIX_TESTS
    verify_command: tuple[str, ...] | None = DEFAULT_VERIFY_COMMAND
    policy: Policy = field(default_factory=Policy)
    plan: tuple[str, ...] = ()
    # 代码理解任务：必须读到哪些文件（或至少读多少个）
    required_reads: tuple[str, ...] = ()
    min_files_read: int = 0
    answer_min_chars: int = 80

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "kind": self.kind.value,
            "goal": self.goal,
            "workspace": str(self.workspace),
            "verify_command": list(self.verify_command) if self.verify_command is not None else None,
            "policy": self.policy.to_dict(),
            "plan": list(self.plan),
            "required_reads": list(self.required_reads),
            "min_files_read": self.min_files_read,
            "answer_min_chars": self.answer_min_chars,
        }


@dataclass(frozen=True)
class ExecResult:
    """Sandbox 执行一次动作的结果。"""

    ok: bool
    kind: str
    detail: str
    exit_code: int | None = None
    timed_out: bool = False
    denied: bool = False
    skipped: bool = False
    truncated: bool = False
    stdout: str = ""
    stderr: str = ""

    def observation(self, limit: int = 1500) -> str:
        head = f"[{self.kind}] {'ok' if self.ok else 'fail'} :: {self.detail}"
        tail = (self.stdout + self.stderr).strip()
        if len(tail) > limit:
            tail = "..." + tail[-limit:]
        return f"{head}\n{tail}" if tail else head

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "kind": self.kind,
            "detail": self.detail[:500],
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "denied": self.denied,
            "skipped": self.skipped,
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class GateCheck:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class GateDecision:
    """任务准入判定（R1）。"""

    allowed: bool
    checks: tuple[GateCheck, ...]

    @property
    def reasons(self) -> list[str]:
        return [f"{check.name}: {check.detail}" for check in self.checks if not check.passed]

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail} for c in self.checks
            ],
            "reasons": self.reasons,
        }


@dataclass(frozen=True)
class ToolVerdict:
    """一次 Tool Call 的裁决；拒绝时 `reason` 必填，`tool_call_id` 原样返回。"""

    tool_call_id: str
    decision: Decision
    risk: RiskLevel
    checks: tuple[GateCheck, ...]
    reason: str = ""
    prior_tool_call_id: str | None = None

    @property
    def allowed(self) -> bool:
        return self.decision in (Decision.ALLOW, Decision.ALREADY_APPLIED)

    def to_dict(self) -> dict:
        return {
            "tool_call_id": self.tool_call_id,
            "decision": self.decision.value,
            "risk": self.risk.value,
            "reason": self.reason,
            "prior_tool_call_id": self.prior_tool_call_id,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail} for c in self.checks
            ],
        }


@dataclass(frozen=True)
class CallOutcome:
    """Gate 的完整返回：裁决 + （放行后）执行结果。"""

    verdict: ToolVerdict
    result: ExecResult | None = None

    @property
    def executed(self) -> bool:
        return self.result is not None

    def observation(self) -> str:
        if not self.verdict.allowed:
            return (
                f"[{self.verdict.decision.value}] tool_call_id={self.verdict.tool_call_id}\n"
                f"{self.verdict.reason}"
            )
        if self.result is None:
            return f"[allow] tool_call_id={self.verdict.tool_call_id}\nfinish 请求已受理，等待外部验收"
        prefix = f"tool_call_id={self.verdict.tool_call_id}\n"
        return prefix + self.result.observation()


class RunState(str, Enum):
    """运行终态。只有 SUCCESS 代表"被外部验收通过"。"""

    SUCCESS = "success"
    REJECTED = "rejected_by_gate"
    EXHAUSTED = "max_steps_exceeded"
    VERIFICATION_FAILED = "completion_failed"
    ABORTED = "aborted_by_budget"
    CRASHED = "crashed"
    REVIEW_REQUIRED = "needs_review"


@dataclass
class StepRecord:
    index: int
    action: str
    target: str | None
    ok: bool
    detail: str
    tool_call_id: str = ""
    decision: str = ""

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "action": self.action,
            "target": self.target,
            "ok": self.ok,
            "detail": self.detail[:300],
            "tool_call_id": self.tool_call_id,
            "decision": self.decision,
        }


@dataclass
class RunSummary:
    """落盘到 artifacts/run_<run_id>_summary.json 的最终产物。"""

    run_id: str
    state: RunState
    goal: str
    steps_used: int
    started_at: str = ""
    ended_at: str = ""
    changed_files: list[str] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)
    steps: list[StepRecord] = field(default_factory=list)
    gate: dict | None = None
    completion: dict | None = None
    recovered: bool = False
    stop_reason: str | None = None
    error: str | None = None
    audit_degraded: bool = False
    audit_head: str = ""
    budget: dict = field(default_factory=dict)
    approvals: list[dict] = field(default_factory=list)
    artifacts: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "state": self.state.value,
            "goal": self.goal,
            "steps_used": self.steps_used,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "stop_reason": self.stop_reason,
            "changed_files": self.changed_files,
            "plan": self.plan,
            "recovered": self.recovered,
            "error": self.error,
            "audit_degraded": self.audit_degraded,
            "audit_head": self.audit_head,
            "budget": self.budget,
            "approvals": self.approvals,
            "gate": self.gate,
            "completion": self.completion,
            "artifacts": self.artifacts,
            "steps": [step.to_dict() for step in self.steps],
        }

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        return path


def render_observations(items: Sequence[str], limit: int = 6) -> str:
    tail = list(items)[-limit:]
    return "\n".join(f"- {item}" for item in tail) if tail else "- （还没有任何执行结果）"
