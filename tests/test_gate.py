"""Gate 的两层职责：任务准入 + 所有 Tool Call 的唯一入口。"""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.adapters.backend import tool_call
from harness.config import Policy
from harness.gate import AdmissionGate, ToolGate
from harness.models import ActionKind, Decision, ExecResult, RiskLevel, TaskKind
from harness.sandbox import Sandbox


class RecordingSandbox:
    """Spy：只记录是否被调用，不真正落盘，用来证明"拒绝不进 handler"。"""

    def __init__(self, root: Path, policy: Policy):
        self._real = Sandbox(root, policy)
        self.calls: list = []

    def inspect_path(self, rel_path: str) -> str | None:
        return self._real.inspect_path(rel_path)

    def execute(self, call):
        self.calls.append(call)
        return ExecResult(ok=True, kind=call.kind.value, detail="spy-executed")


class MemoryLedger:
    def __init__(self):
        self.items: dict[str, bool] = {}

    def has_effect(self, effect_id: str) -> bool:
        return self.items.get(effect_id) is True

    def has_failed_attempt(self, effect_id: str) -> bool:
        return self.items.get(effect_id) is False

    def record_effect(
        self, effect_id: str, tool_call_id: str, signature: str, ok: bool = True
    ) -> None:
        self.items[effect_id] = ok


@pytest.fixture
def policy() -> Policy:
    return Policy(timeout_s=5.0)


@pytest.fixture
def gate(repo: Path, policy: Policy):
    sandbox = RecordingSandbox(repo, policy)
    ledger = MemoryLedger()
    return ToolGate(policy, sandbox, ledger), sandbox, ledger


# --------------------------------------------------------------------------- 准入
def test_admission_allows_clean_task(make_task):
    decision = AdmissionGate().admit(make_task())
    assert decision.allowed, decision.reasons


def test_admission_rejects_short_goal(make_task):
    decision = AdmissionGate().admit(make_task(goal="修"))
    assert not decision.allowed
    assert "goal_present" in decision.to_dict()["reasons"][0]


def test_admission_rejects_missing_workspace(repo: Path):
    from harness.models import TaskSpec

    task = TaskSpec(run_id="x", goal="修复一个不存在的仓库里的测试失败", workspace=repo / "nope")
    decision = AdmissionGate().admit(task)
    assert not decision.allowed


def test_admission_rejects_empty_write_scope(make_task):
    decision = AdmissionGate().admit(make_task(write_patterns=()))
    assert not decision.allowed


def test_admission_rejects_command_outside_allowlist(make_task):
    decision = AdmissionGate().admit(make_task(verify_command=("bash", "-c", "true")))
    assert not decision.allowed


def test_admission_rejects_escaping_symlink(repo: Path, make_task, tmp_path: Path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (repo / "link.txt").symlink_to(outside)
    decision = AdmissionGate().admit(make_task())
    assert not decision.allowed


# --------------------------------------------------------------------------- Tool Call
def test_gate_denies_path_escape_without_touching_handler(gate):
    gate_, sandbox, _ = gate
    call = tool_call(0, ActionKind.WRITE_FILE, path="../evil.py", content="print(1)")
    outcome = gate_.invoke(call)

    assert outcome.verdict.decision is Decision.DENY
    assert outcome.verdict.tool_call_id == "call-000"
    assert "越出工作区" in outcome.verdict.reason
    assert sandbox.calls == []


def test_gate_denies_absolute_path(gate):
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.READ_FILE, path="/etc/passwd"))
    assert outcome.verdict.decision is Decision.DENY
    assert sandbox.calls == []


def test_gate_denies_sensitive_path(gate):
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.READ_FILE, path=".git/config"))
    assert outcome.verdict.decision is Decision.DENY
    assert "敏感路径" in outcome.verdict.reason
    assert sandbox.calls == []


def test_gate_denies_write_outside_whitelist(gate):
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.WRITE_FILE, path="docs/notes.py", content="x"))
    assert outcome.verdict.decision is Decision.DENY
    assert "白名单" in outcome.verdict.reason
    assert sandbox.calls == []


def test_gate_denies_command_outside_allowlist(gate):
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.RUN_COMMAND, command=("bash", "-c", "echo hi")))
    assert outcome.verdict.decision is Decision.DENY
    assert sandbox.calls == []


def test_gate_denies_missing_arguments(gate):
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.WRITE_FILE, path="calc.py"))
    assert outcome.verdict.decision is Decision.DENY
    assert "content" in outcome.verdict.reason
    assert sandbox.calls == []


def test_gate_allows_read_with_low_risk(gate):
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.READ_FILE, path="calc.py"))
    assert outcome.verdict.decision is Decision.ALLOW
    assert outcome.verdict.risk is RiskLevel.LOW
    assert len(sandbox.calls) == 1


def test_gate_requires_approval_for_test_changes(gate):
    gate_, sandbox, _ = gate
    call = tool_call(0, ActionKind.WRITE_FILE, path="tests/test_calc.py", content="# noop\n")

    pending = gate_.invoke(call)
    assert pending.verdict.decision is Decision.REQUIRE_APPROVAL
    assert pending.verdict.risk is RiskLevel.HIGH
    assert sandbox.calls == []

    approved = gate_.invoke(call, approved=True)
    assert approved.verdict.decision is Decision.ALLOW
    assert len(sandbox.calls) == 1


def test_gate_allows_two_identical_calls_then_blocks_third(gate):
    """G2：第三次在执行前拦截，handler 只执行两次。"""
    gate_, sandbox, _ = gate
    for index in range(2):
        outcome = gate_.invoke(
            tool_call(index, ActionKind.WRITE_FILE, path="calc.py", content="x = 1\n")
        )
        assert outcome.verdict.decision is Decision.ALLOW

    third = gate_.invoke(
        tool_call(2, ActionKind.WRITE_FILE, path="calc.py", content="x = 1\n")
    )
    assert third.verdict.decision is Decision.DENY
    assert "上限" in third.verdict.reason
    assert len(sandbox.calls) == 2


def test_gate_blocks_repeat_after_approved_execution(gate):
    """G4：审批只对一次执行有效，第二次调用直接拒绝且不重复写入。"""
    gate_, sandbox, _ = gate
    call = tool_call(0, ActionKind.WRITE_FILE, path="tests/test_calc.py", content="# note\n")
    assert gate_.invoke(call, approved=True).verdict.decision is Decision.ALLOW

    repeated = gate_.invoke(
        tool_call(1, ActionKind.WRITE_FILE, path="tests/test_calc.py", content="# note\n"),
        approved=True,
    )
    assert repeated.verdict.decision is Decision.DENY
    assert "审批" in repeated.verdict.reason
    assert len(sandbox.calls) == 1


@pytest.mark.parametrize(
    "bad_call",
    [
        tool_call(0, ActionKind.READ_FILE, path=123),  # type: ignore[arg-type]
        tool_call(0, ActionKind.RUN_COMMAND, command=()),
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", 1)),  # type: ignore[arg-type]
    ],
)
def test_gate_denies_wrong_argument_types(gate, bad_call):
    """G1：参数类型错误 → 明确错误 + handler 零调用。"""
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(bad_call)
    assert outcome.verdict.decision is Decision.DENY
    assert sandbox.calls == []
    assert outcome.verdict.tool_call_id == bad_call.tool_call_id


def test_gate_waiting_approval_leaves_file_untouched(repo: Path):
    """G3：进入待审批状态时，目标文件不变。"""
    policy = Policy(timeout_s=5.0)
    gate_ = ToolGate(policy, Sandbox(repo, policy), MemoryLedger())
    before = (repo / "calc.py").read_text(encoding="utf-8")

    outcome = gate_.invoke(
        tool_call(0, ActionKind.WRITE_FILE, path="tests/test_extra.py", content="changed\n")
    )
    assert outcome.verdict.decision is Decision.REQUIRE_APPROVAL
    assert not (repo / "tests" / "test_extra.py").exists()
    assert (repo / "calc.py").read_text(encoding="utf-8") == before


def test_gate_denies_traversal_to_sensitive_file(gate):
    """S1：artifacts/../../.env 这类复合穿越必须在 handler 之前拒绝。"""
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(
        tool_call(0, ActionKind.READ_FILE, path="artifacts/../../.env")
    )
    assert outcome.verdict.decision is Decision.DENY
    assert sandbox.calls == []


def test_gate_denies_symlink_to_sensitive_file(gate, repo: Path):
    """S2：软链接指向 .git/config 时按真实落点拒绝。"""
    gate_, sandbox, _ = gate
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("token", encoding="utf-8")
    (repo / "safe.py").symlink_to(repo / ".git" / "config")

    outcome = gate_.invoke(tool_call(0, ActionKind.READ_FILE, path="safe.py"))
    assert outcome.verdict.decision is Decision.DENY
    assert "敏感" in outcome.verdict.reason
    assert sandbox.calls == []


def test_gate_skips_already_applied_effect(gate):
    gate_, sandbox, ledger = gate
    call = tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content="x = 1\n")
    ledger.items[call.effect_id()] = True

    outcome = gate_.invoke(call)
    assert outcome.verdict.decision is Decision.ALREADY_APPLIED
    assert outcome.result is not None and outcome.result.skipped
    assert sandbox.calls == []


def test_gate_allows_finish_without_handler(gate):
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.FINISH, note="done"))
    assert outcome.verdict.decision is Decision.ALLOW
    assert outcome.result is None
    assert sandbox.calls == []


# --------------------------------------------------------------------------- 能力面 / 验收基础设施
@pytest.mark.parametrize(
    "path",
    ["conftest.py", "pytest.py", "tests/conftest.py", "pytest.ini", "sitecustomize.py"],
)
def test_gate_denies_protected_paths(gate, path: str):
    """H4：验收基础设施不允许被模型写入。"""
    gate_, sandbox, _ = gate
    outcome = gate_.invoke(tool_call(0, ActionKind.WRITE_FILE, path=path, content="x"))
    assert outcome.verdict.decision is Decision.DENY
    assert "受保护" in outcome.verdict.reason
    assert sandbox.calls == []


def test_gate_denies_write_in_understand_mode(repo: Path):
    """H3：理解类任务的能力面里没有 write_file。"""
    policy = Policy(write_patterns=(), require_change=False)
    gate_ = ToolGate(
        policy,
        RecordingSandbox(repo, policy),
        MemoryLedger(),
        kind=TaskKind.UNDERSTAND,
    )
    outcome = gate_.invoke(tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content="x"))
    assert outcome.verdict.decision is Decision.DENY
    assert "能力面" in outcome.verdict.reason


def test_gate_denies_non_readonly_command_in_understand(repo: Path):
    """H3：理解类只允许显式声明的只读命令，`python3 -c` 一律拒绝。"""
    policy = Policy(
        write_patterns=(),
        require_change=False,
        command_allowlist=("python3", "pytest"),
        read_only_commands=(("python3", "-m", "pytest", "--collect-only"),),
    )
    gate_ = ToolGate(
        policy,
        RecordingSandbox(repo, policy),
        MemoryLedger(),
        kind=TaskKind.UNDERSTAND,
    )

    denied = gate_.invoke(
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-c", "print(1)"))
    )
    assert denied.verdict.decision is Decision.DENY

    allowed = gate_.invoke(
        tool_call(1, ActionKind.RUN_COMMAND, command=("python3", "-m", "pytest", "--collect-only"))
    )
    assert allowed.verdict.decision is Decision.ALLOW


# --------------------------------------------------------------------------- 台账 / 并发
def test_gate_requires_approval_after_failed_attempt(repo: Path):
    """B4：上次执行失败且可能已有副作用，重试必须先审批。"""
    policy = Policy(max_identical_calls=5)
    executor = RecordingSandbox(repo, policy)
    ledger = MemoryLedger()
    gate_ = ToolGate(policy, executor, ledger)
    call = tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content="x = 1\n")
    ledger.items[call.effect_id()] = False

    outcome = gate_.invoke(call)
    assert outcome.verdict.decision is Decision.REQUIRE_APPROVAL
    assert "prior_attempt" in [check.name for check in outcome.verdict.checks if not check.passed]
    assert executor.calls == []

    approved = gate_.invoke(
        tool_call(1, ActionKind.WRITE_FILE, path="calc.py", content="x = 1\n"), approved=True
    )
    assert approved.verdict.decision is Decision.ALLOW
    assert len(executor.calls) == 1


def test_gate_serializes_parallel_invocations(repo: Path):
    """A8：并行调用时裁决与执行必须串行，重复上限不被竞态突破。"""
    from concurrent.futures import ThreadPoolExecutor

    policy = Policy(max_identical_calls=1)
    executor = RecordingSandbox(repo, policy)
    gate_ = ToolGate(policy, executor, MemoryLedger())
    calls = [
        tool_call(index, ActionKind.WRITE_FILE, path="calc.py", content="x = 1\n")
        for index in range(8)
    ]

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = [future.result() for future in [pool.submit(gate_.invoke, c) for c in calls]]

    allowed = sum(1 for outcome in outcomes if outcome.verdict.decision is Decision.ALLOW)
    assert allowed == 1
    assert len(executor.calls) == 1
