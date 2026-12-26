"""闸门一：任务准入 + 所有 Tool Call 的唯一入口。

两层职责，边界清晰：
1. `AdmissionGate.admit(task)`：花 token 之前挡掉不合格的任务；
2. `ToolGate.invoke(call)`：每一次 Tool Call 都必须经过这里，
   在执行前完成 参数 → 权限 → 重复动作 → 风险 → 审批 五项检查。
   未通过者**不会进入 handler**，返回带原 `tool_call_id` 的结构化错误。

Gate 不写文件、不跑命令、不写审计——它只做判定与派发。
"""

from __future__ import annotations

from pathlib import Path
from threading import Lock
from typing import Protocol

from .config import Policy
from .models import (
    RISK_ORDER,
    ActionKind,
    CallOutcome,
    Decision,
    ExecResult,
    GateCheck,
    GateDecision,
    RiskLevel,
    TaskKind,
    TaskSpec,
    ToolCall,
    ToolVerdict,
)
from .sandbox import command_allowed, is_write_allowed, matches_any, read_only_command_allowed
from .tools import allowed_for, spec_for

MIN_GOAL_LENGTH = 8
MAX_SYMLINK_SCAN = 2000


class EffectLedger(Protocol):
    """幂等台账：记录"已经产生过的副作用"，恢复时据此跳过重放。"""

    def has_effect(self, effect_id: str) -> bool: ...

    def has_failed_attempt(self, effect_id: str) -> bool: ...

    def record_effect(
        self, effect_id: str, tool_call_id: str, signature: str, ok: bool = True
    ) -> None: ...


class CallExecutor(Protocol):
    """Gate 唯一允许调用的执行器（生产实现是 Sandbox，测试可注入 Spy）。"""

    def inspect_path(self, rel_path: str) -> str | None: ...

    def execute(self, call: ToolCall) -> ExecResult: ...


class AdmissionGate:
    """任务准入：目标、工作区、写入范围、验收命令、符号链接五项检查。"""

    def __init__(self, policy: Policy | None = None):
        self.policy = policy or Policy()

    def admit(self, task: TaskSpec) -> GateDecision:
        checks = (
            self._check_goal(task.goal, task.policy),
            self._check_workspace(task.workspace),
            self._check_write_scope(task.policy),
            self._check_verify_command(task),
            self._check_no_escaping_symlink(task.workspace),
        )
        return GateDecision(allowed=all(c.passed for c in checks), checks=checks)

    # ------------------------------------------------------------------ 各项
    def _check_goal(self, goal: str, policy: Policy) -> GateCheck:
        text = (goal or "").strip()
        if len(text) < MIN_GOAL_LENGTH:
            return GateCheck("goal_present", False, f"目标描述过短（<{MIN_GOAL_LENGTH} 字符）")
        lowered = text.lower()
        for keyword in policy.forbidden_goal_keywords:
            if keyword in lowered:
                return GateCheck("goal_policy", False, f"目标包含被禁止的关键词: {keyword!r}")
        return GateCheck("goal_policy", True, "目标合规")

    def _check_workspace(self, workspace: Path) -> GateCheck:
        if workspace is None or not Path(workspace).is_dir():
            return GateCheck("workspace_present", False, f"工作区不存在: {workspace}")
        return GateCheck("workspace_present", True, f"工作区: {workspace}")

    def _check_write_scope(self, policy: Policy) -> GateCheck:
        patterns = policy.write_patterns
        if not patterns:
            if not policy.require_change:
                return GateCheck("write_scope", True, "只读任务，未声明写入白名单")
            return GateCheck("write_scope", False, "写入白名单为空")
        for pattern in patterns:
            candidate = Path(pattern)
            if candidate.is_absolute():
                return GateCheck("write_scope", False, f"白名单含绝对路径: {pattern}")
            if ".." in candidate.parts:
                return GateCheck("write_scope", False, f"白名单含上跳目录: {pattern}")
            if not pattern.strip():
                return GateCheck("write_scope", False, "白名单含空模式")
        return GateCheck("write_scope", True, f"{len(patterns)} 条写入模式")

    def _check_verify_command(self, task: TaskSpec) -> GateCheck:
        if task.verify_command is None:
            return GateCheck("verify_command", True, "未配置验收命令（只读任务）")
        argv = list(task.verify_command)
        if not argv:
            return GateCheck("verify_command", False, "验收命令为空")
        if not command_allowed(argv[0], task.policy.command_allowlist):
            return GateCheck("verify_command", False, f"验收命令不在白名单内: {argv[0]}")
        return GateCheck("verify_command", True, "验收命令合规: " + " ".join(argv))

    def _check_no_escaping_symlink(self, workspace: Path) -> GateCheck:
        root = Path(workspace).resolve()
        scanned = 0
        for path in root.rglob("*"):
            scanned += 1
            if scanned > MAX_SYMLINK_SCAN:
                break
            if path.is_symlink():
                target = path.resolve()
                if root not in target.parents and target != root:
                    return GateCheck("no_escaping_symlink", False, f"符号链接指向工作区外: {path}")
        return GateCheck("no_escaping_symlink", True, f"扫描 {scanned} 个条目，无外链")


class ToolGate:
    """Tool Call 唯一入口：任何 handler 调用都必须先经过 `invoke()`。"""

    def __init__(
        self,
        policy: Policy,
        executor: CallExecutor,
        ledger: EffectLedger,
        kind: TaskKind = TaskKind.FIX_TESTS,
    ):
        self.policy = policy
        self.kind = kind
        self._executor = executor
        self._ledger = ledger
        self._seen: dict[str, str] = {}  # signature -> tool_call_id
        self._counts: dict[str, int] = {}  # signature -> 已执行次数
        self._approved_used: set[str] = set()  # 审批只对一次执行有效
        self._lock = Lock()  # 即使上游并行调用，裁决与执行也必须串行

    # ------------------------------------------------------------------ 入口
    def invoke(self, call: ToolCall, approved: bool = False) -> CallOutcome:
        with self._lock:
            return self._invoke(call, approved)

    def _invoke(self, call: ToolCall, approved: bool = False) -> CallOutcome:
        checks: list[GateCheck] = []
        risk = spec_for(call.kind).risk

        argument_error = self._validate_arguments(call)
        checks.append(
            GateCheck("arguments", argument_error is None, argument_error or "参数合法")
        )
        if argument_error is not None:
            return self._reject(call, risk, checks, Decision.DENY, argument_error)

        capability_error = (
            None
            if call.kind in allowed_for(self.kind)
            else f"{call.kind.value} 不在 {self.kind.value} 任务的能力面内"
        )
        checks.append(
            GateCheck("capability", capability_error is None, capability_error or "能力面允许")
        )
        if capability_error is not None:
            return self._reject(call, risk, checks, Decision.DENY, capability_error)

        permission_error = self._check_permission(call)
        checks.append(
            GateCheck("permission", permission_error is None, permission_error or "在授权范围内")
        )
        if permission_error is not None:
            return self._reject(call, risk, checks, Decision.DENY, permission_error)

        # 重复动作：审批单次有效；同一签名执行次数达到上限即拦截
        effect_id = call.effect_id()
        signature = call.signature()
        prior = self._seen.get(signature) if effect_id is not None else None
        used = self._counts.get(signature, 0) if effect_id is not None else 0
        approval_consumed = effect_id is not None and signature in self._approved_used
        limit = self.policy.max_identical_calls
        duplicate = approval_consumed or (effect_id is not None and used >= limit)
        if approval_consumed:
            detail = "该签名已使用过审批额度"
        elif duplicate:
            detail = f"同一签名已执行 {used} 次（上限 {limit}）"
        else:
            detail = f"第 {used + 1} 次出现，未超上限 {limit}"
        checks.append(GateCheck("duplicate", not duplicate, detail))
        if duplicate:
            reason = (
                "该调用已使用审批额度，重复执行被拒绝"
                if approval_consumed
                else f"重复动作：同一签名已执行 {used} 次（上限 {limit}），已拒绝重复执行"
            )
            return self._reject(call, risk, checks, Decision.DENY, reason, prior_tool_call_id=prior)

        # 幂等：恢复时命中已完成副作用（本进程未执行过），跳而不拒
        if effect_id is not None and used == 0 and self._ledger.has_effect(effect_id):
            checks.append(GateCheck("duplicate", True, "命中已完成副作用，恢复时跳过"))
            return CallOutcome(
                ToolVerdict(
                    tool_call_id=call.tool_call_id,
                    decision=Decision.ALREADY_APPLIED,
                    risk=risk,
                    checks=tuple(checks),
                    reason="该副作用已在之前的运行中完成，恢复时跳过执行",
                ),
                ExecResult(
                    ok=True,
                    kind=call.kind.value,
                    detail="已应用（恢复跳过，未重复执行）",
                    skipped=True,
                ),
            )

        if effect_id is not None and self._ledger.has_failed_attempt(effect_id) and not approved:
            checks.append(
                GateCheck("prior_attempt", False, "上一次相同动作失败，可能已产生部分副作用")
            )
            return self._reject(
                call,
                risk,
                checks,
                Decision.REQUIRE_APPROVAL,
                "上一次相同动作执行失败，重试需要审批",
            )

        risk = self._risk_of(call, risk)
        threshold = RISK_ORDER.get(self.policy.approval_required_risk, 2)
        needs_approval = RISK_ORDER[risk.value] >= threshold
        checks.append(GateCheck("risk", True, f"风险等级 {risk.value}"))
        if needs_approval and not approved:
            checks.append(
                GateCheck(
                    "approval",
                    False,
                    f"风险等级 {risk.value} 达到审批阈值 {self.policy.approval_required_risk}",
                )
            )
            return self._reject(
                call,
                risk,
                checks,
                Decision.REQUIRE_APPROVAL,
                f"风险等级 {risk.value} 达到审批阈值 {self.policy.approval_required_risk}",
            )
        checks.append(
            GateCheck("approval", True, "已获审批" if approved else "无需审批")
        )

        # 唯一派发点：到这里才允许触碰 handler
        result = None if call.kind is ActionKind.FINISH else self._executor.execute(call)
        if effect_id is not None:
            self._counts[signature] = used + 1
            self._seen[signature] = call.tool_call_id
            if approved:
                self._approved_used.add(signature)
            if result is not None:
                self._ledger.record_effect(
                    effect_id, call.tool_call_id, signature, ok=result.ok
                )
        return CallOutcome(
            ToolVerdict(
                tool_call_id=call.tool_call_id,
                decision=Decision.ALLOW,
                risk=risk,
                checks=tuple(checks),
                reason="放行",
            ),
            result,
        )

    # ------------------------------------------------------------------ 内部
    def _reject(
        self,
        call: ToolCall,
        risk: RiskLevel,
        checks: list[GateCheck],
        decision: Decision,
        reason: str,
        prior_tool_call_id: str | None = None,
    ) -> CallOutcome:
        return CallOutcome(
            ToolVerdict(
                tool_call_id=call.tool_call_id,
                decision=decision,
                risk=risk,
                checks=tuple(checks),
                reason=reason,
                prior_tool_call_id=prior_tool_call_id,
            ),
            None,
        )

    def _validate_arguments(self, call: ToolCall) -> str | None:
        if call.kind in (ActionKind.READ_FILE, ActionKind.WRITE_FILE):
            if not isinstance(call.path, str) or not call.path.strip():
                return "缺少参数 path（非空字符串）"
        if call.kind is ActionKind.WRITE_FILE:
            if not isinstance(call.content, str):
                return "缺少参数 content（字符串）"
        if call.kind is ActionKind.RUN_COMMAND:
            argv = tuple(call.command or ())
            if not argv:
                return "缺少参数 command（非空 argv 数组）"
            if not all(isinstance(part, str) and part for part in argv):
                return "command 的每个元素都必须是非空字符串"
        return None

    def _check_permission(self, call: ToolCall) -> str | None:
        if call.kind is ActionKind.FINISH:
            return None
        if call.kind in (ActionKind.READ_FILE, ActionKind.WRITE_FILE):
            path_error = self._executor.inspect_path(call.path or "")
            if path_error is not None:
                return path_error
            if call.kind is ActionKind.WRITE_FILE:
                rel = Path(call.path or "").as_posix()
                if matches_any(rel, self.policy.protected_paths):
                    return f"受保护的验收基础设施，禁止写入: {rel}"
                if not is_write_allowed(rel, self.policy.write_patterns):
                    return f"写入不在白名单内: {rel}"
            return None
        argv = tuple(call.command or ())
        if not command_allowed(argv[0], self.policy.command_allowlist):
            return f"命令不在白名单内: {argv[0]}"
        if self.kind is TaskKind.UNDERSTAND and not read_only_command_allowed(
            argv, self.policy.read_only_commands
        ):
            return f"只读任务只允许白名单内的只读命令: {' '.join(argv)}"
        return None

    def _risk_of(self, call: ToolCall, base: RiskLevel) -> RiskLevel:
        if call.kind is ActionKind.WRITE_FILE:
            rel = Path(call.path or "").as_posix()
            if is_write_allowed(rel, self.policy.high_risk_write_patterns):
                return RiskLevel.HIGH
        return base
