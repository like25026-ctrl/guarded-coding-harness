"""Harness 端到端：Fake Model 覆盖正常路径与失败路径（不依赖真实模型）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.adapters.backend import FakeModel, tool_call
from harness.adapters.smolagents_backend import SmolagentsBackend
from harness.audit import AuditLog
from harness.completion import (
    CompletionVerifier,
    normalize_verify_argv,
    pytest_summary_ok,
    workspace_manifest,
)
from harness.config import Policy
from harness.harness import Harness, RunLockedError
from harness.models import DEFAULT_VERIFY_COMMAND, ActionKind, RunState, TaskKind, TaskSpec
from harness.sandbox import Sandbox

RUN_ID = "h-001"
GOAL = "修复 calc.add 的错误实现，让 mini_repo 的测试全部通过"


def build(
    repo: Path,
    artifacts: Path,
    calls: list,
    *,
    approver=None,
    crash_at: int | None = None,
    goal: str = GOAL,
    sandbox: Sandbox | None = None,
    **policy_kw,
):
    policy = Policy(timeout_s=60.0, **policy_kw)
    task = TaskSpec(
        run_id=RUN_ID,
        goal=goal,
        workspace=repo,
        verify_command=DEFAULT_VERIFY_COMMAND,
        policy=policy,
    )
    model = FakeModel(calls, crash_at=crash_at)
    return Harness(task, model, artifacts, approver=approver, sandbox=sandbox), model


def repair_script(fixed_source: str) -> list:
    return [
        tool_call(0, ActionKind.READ_FILE, path="calc.py"),
        tool_call(1, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(2, ActionKind.RUN_COMMAND, command=("python3", "-m", "pytest", "-q")),
        tool_call(3, ActionKind.FINISH, note="已修复，等待外部验收"),
    ]


# --------------------------------------------------------------------------- 正常路径
def test_happy_path_is_success_and_leaves_artifacts(repo, artifacts, fixed_source):
    harness, model = build(repo, artifacts, repair_script(fixed_source))
    summary = harness.run()

    assert summary.state is RunState.SUCCESS, summary.error
    assert summary.recovered is False
    assert summary.changed_files == ["calc.py"]
    assert model.calls == 4
    assert (repo / "calc.py").read_text(encoding="utf-8") == fixed_source
    assert (artifacts / f"run_{RUN_ID}_summary.json").exists()
    assert (artifacts / "state" / f"state_{RUN_ID}.json").exists()

    audit = AuditLog(artifacts / f"audit_{RUN_ID}.jsonl")
    assert audit.verify().ok
    chain = [item["event"] for item in audit.trace(RUN_ID, "call-001")]
    assert chain == ["call_check", "allow", "exec", "result"]

    # A2：Gate / Sandbox / State / 执行结果可跨文件相互印证
    state = json.loads((artifacts / "state" / f"state_{RUN_ID}.json").read_text(encoding="utf-8"))
    assert [step["tool_call_id"] for step in state["steps"]] == [
        "call-000",
        "call-001",
        "call-002",
        "call-003",
    ]
    assert state["evidence"]["completion"]["passed"] is True
    assert any(item["event"] == "task_gate" for item in audit.read())
    assert summary.artifacts["audit"] == str(artifacts / f"audit_{RUN_ID}.jsonl")


# --------------------------------------------------------------------------- 失败路径
def test_gate_rejection_consumes_zero_model_calls(repo, artifacts):
    harness, model = build(repo, artifacts, repair_script("x = 1\n"), goal="修")
    summary = harness.run()

    assert summary.state is RunState.REJECTED
    assert model.calls == 0
    assert summary.gate["allowed"] is False
    assert summary.stop_reason == "rejected_by_gate"


def test_denied_call_returns_structured_error_without_side_effect(repo, artifacts):
    outer = repo.parent / "evil.py"
    harness, _ = build(
        repo,
        artifacts,
        [tool_call(0, ActionKind.WRITE_FILE, path="../evil.py", content="print('pwn')")],
    )
    summary = harness.run()

    assert summary.state is RunState.EXHAUSTED
    assert not outer.exists()
    step = summary.steps[0]
    assert step.decision == "deny"
    assert "tool_call_id=call-000" in step.detail

    audit = AuditLog(artifacts / f"audit_{RUN_ID}.jsonl")
    deny = [item for item in audit.read() if item["event"] == "deny"]
    assert deny and deny[0]["tool_call_id"] == "call-000"


def test_self_declared_completion_is_rejected(repo, artifacts):
    harness, _ = build(
        repo,
        artifacts,
        [tool_call(0, ActionKind.FINISH, note="我已经修好了")],
    )
    summary = harness.run()

    assert summary.state is not RunState.SUCCESS
    assert summary.completion is not None
    assert summary.completion["passed"] is False
    assert summary.stop_reason == "model_exhausted"

    # H1：拒绝原因必须回灌给模型，而不是静默丢弃
    state = json.loads((artifacts / "state" / f"state_{RUN_ID}.json").read_text(encoding="utf-8"))
    assert any("验证未通过" in item for item in state["observations"])


def seed_test_file(repo: Path) -> Path:
    """在 tests/ 下放一个可通过的测试，用来验证"改测试=高风险动作"。"""
    tests = repo / "tests"
    tests.mkdir(exist_ok=True)
    path = tests / "test_extra.py"
    path.write_text(
        "from calc import add\n\n\ndef test_extra_add():\n    assert add(1, 1) == 2\n",
        encoding="utf-8",
    )
    return path


def test_approval_denied_blocks_test_edit(repo, artifacts):
    target = seed_test_file(repo)
    original = target.read_text(encoding="utf-8")
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="tests/test_extra.py", content="# 作弊\n"),
        tool_call(1, ActionKind.FINISH, note="改测试也算修复"),
    ]
    harness, _ = build(repo, artifacts, calls, approver=lambda verdict: False)
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert target.read_text(encoding="utf-8") == original
    assert summary.approvals[0]["granted"] is False
    assert summary.steps[0].decision == "require_approval"


def test_approval_granted_allows_test_edit(repo, artifacts, fixed_source):
    target = seed_test_file(repo)
    original = target.read_text(encoding="utf-8")
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(
            1, ActionKind.WRITE_FILE, path="tests/test_extra.py", content=original + "\n# note\n"
        ),
        tool_call(2, ActionKind.FINISH, note="修复实现，并补了一条注释"),
    ]
    harness, _ = build(
        repo, artifacts, calls, approver=lambda verdict: True, allow_test_changes=True
    )
    summary = harness.run()

    assert summary.state is RunState.SUCCESS, summary.error
    assert summary.approvals[0]["granted"] is True
    assert "# note" in target.read_text(encoding="utf-8")


def test_denial_budget_aborts_run(repo, artifacts):
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="../a.py", content="1"),
        tool_call(1, ActionKind.WRITE_FILE, path="../b.py", content="2"),
    ]
    harness, model = build(repo, artifacts, calls, max_denials=1)
    summary = harness.run()

    assert summary.state is RunState.ABORTED
    assert summary.stop_reason == "denied_budget"
    assert model.calls == 1


# --------------------------------------------------------------------------- 崩溃恢复
def test_crash_then_resume_does_not_repeat_completed_write(repo, artifacts, fixed_source):
    calls = repair_script(fixed_source)

    first, _ = build(repo, artifacts, calls, crash_at=2)
    crashed = first.run()
    assert crashed.state is RunState.CRASHED
    assert (repo / "calc.py").read_text(encoding="utf-8") == fixed_source

    second, _ = build(repo, artifacts, calls)
    resumed = second.run(resume=True)

    assert resumed.state is RunState.SUCCESS, resumed.error
    assert resumed.recovered is True
    assert (repo / "calc.py").read_text(encoding="utf-8") == fixed_source

    recovery = json.loads(
        (artifacts / f"checkpoint_recovery_{RUN_ID}.json").read_text(encoding="utf-8")
    )
    assert recovery["seq"] == 2
    assert recovery["status"] == "clean"

    audit = AuditLog(artifacts / f"audit_{RUN_ID}.jsonl")
    assert audit.verify().ok
    assert any(item["event"] == "resume" for item in audit.read())

    chain = audit.trace(RUN_ID, "call-001")
    assert [item["event"] for item in chain].count("exec") == 1
    skipped = [
        item for item in chain if item["event"] == "result" and item["payload"].get("skipped")
    ]
    assert len(skipped) == 1


# --------------------------------------------------------------------------- 预算 / 停止原因
def test_max_steps_stops_with_explicit_reason(repo, artifacts):
    calls = [
        tool_call(0, ActionKind.READ_FILE, path="calc.py"),
        tool_call(1, ActionKind.READ_FILE, path="test_calc.py"),
    ]
    harness, model = build(repo, artifacts, calls, max_steps=1)
    summary = harness.run()

    assert summary.state is RunState.EXHAUSTED
    assert summary.stop_reason == "max_steps_exceeded"
    assert model.calls == 1


def test_consecutive_failures_aborts(repo, artifacts):
    failing = ("python3", "-c", "import sys;sys.exit(1)")
    calls = [
        tool_call(0, ActionKind.RUN_COMMAND, command=failing),
        tool_call(1, ActionKind.RUN_COMMAND, command=failing),
    ]
    harness, model = build(repo, artifacts, calls, max_consecutive_failures=1, max_denials=5)
    summary = harness.run()

    assert summary.state is RunState.ABORTED
    assert summary.stop_reason == "consecutive_failures"
    assert model.calls == 1


def test_finish_rejected_then_repaired_succeeds(repo, artifacts, fixed_source):
    calls = [
        tool_call(0, ActionKind.FINISH, note="我觉得修好了"),
        tool_call(1, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(2, ActionKind.FINISH, note="这次真的修好了"),
    ]
    harness, model = build(repo, artifacts, calls)
    summary = harness.run()

    assert summary.state is RunState.SUCCESS, summary.error
    assert summary.completion["passed"] is True
    assert model.calls == 3


# --------------------------------------------------------------------------- 证据时效
def test_verification_evidence_is_not_cached(repo, fixed_source):
    """H2：测试通过后又改源码，必须重跑当前版本，不得复用旧结论。"""
    policy = Policy(timeout_s=60.0)
    task = TaskSpec(
        run_id="h-verify",
        goal=GOAL,
        workspace=repo,
        verify_command=DEFAULT_VERIFY_COMMAND,
        policy=policy,
    )
    verifier = CompletionVerifier(task, Sandbox(repo, policy), workspace_manifest(repo))

    (repo / "calc.py").write_text(fixed_source, encoding="utf-8")
    assert verifier.verify().passed

    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    assert not verifier.verify().passed


# --------------------------------------------------------------------------- 审计可追溯
def test_gate_deny_event_contains_rule_and_actor(repo, artifacts):
    harness, _ = build(
        repo,
        artifacts,
        [tool_call(0, ActionKind.WRITE_FILE, path="../evil.py", content="x")],
    )
    harness.run()

    deny = [
        item
        for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
        if item["event"] == "deny"
    ][0]
    assert deny["payload"]["rule"] == "permission"
    assert deny["payload"]["actor"] == "gate"
    assert deny["tool_call_id"] == "call-000"


def test_approval_denial_is_audited_with_approver_actor(repo, artifacts):
    seed_test_file(repo)
    harness, _ = build(
        repo,
        artifacts,
        [tool_call(0, ActionKind.WRITE_FILE, path="tests/test_extra.py", content="# x\n")],
    )
    harness.run()

    deny = [
        item
        for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
        if item["event"] == "deny"
    ][0]
    assert deny["payload"]["rule"] == "approval"
    assert deny["payload"]["actor"] == "approver"


# --------------------------------------------------------------------------- 恢复对账
def test_resume_with_workspace_drift_stops_for_review(repo, artifacts, fixed_source):
    """C4：恢复时工作区已变化 → 旧审批失效、停止等待核对。"""
    seed_test_file(repo)
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(1, ActionKind.WRITE_FILE, path="tests/test_extra.py", content="# note\n"),
        tool_call(2, ActionKind.FINISH, note="done"),
    ]
    first, _ = build(repo, artifacts, calls, approver=lambda verdict: True, crash_at=2)
    assert first.run().state is RunState.CRASHED

    (repo / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")

    second, model = build(repo, artifacts, calls, approver=lambda verdict: True)
    summary = second.run(resume=True)

    assert summary.state is RunState.REVIEW_REQUIRED
    assert summary.stop_reason == "workspace_drift"
    assert summary.approvals[0]["granted"] is True
    assert summary.approvals[0]["invalidated"] is True
    assert model.calls == 0
    assert any(
        item["event"] == "drift"
        for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
    )


class HalfWriteSandbox(Sandbox):
    """模拟：文件写了一半进程就死了，执行结果没来得及落盘。"""

    def execute(self, call):
        if call.kind is ActionKind.WRITE_FILE:
            (self.root / (call.path or "")).write_text(
                "def add(a, b):\n    return 0\n", encoding="utf-8"
            )
            raise RuntimeError("写入后进程被杀")
        return super().execute(call)


def test_resume_marks_unknown_result_and_skips_replay(repo, artifacts, fixed_source):
    """C2：结果未落盘的写入不得自动重放，标记 UNKNOWN_RESULT 等人工核对。"""
    calls = [tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source)]
    first, _ = build(
        repo, artifacts, calls, sandbox=HalfWriteSandbox(repo, Policy(timeout_s=60.0))
    )
    assert first.run().state is RunState.CRASHED

    second, model = build(repo, artifacts, calls)
    summary = second.run(resume=True)

    assert summary.state is RunState.REVIEW_REQUIRED
    assert summary.stop_reason == "unknown_result"
    assert model.calls == 0
    assert (repo / "calc.py").read_text(encoding="utf-8") != fixed_source
    assert any(
        item["event"] == "unknown_result"
        for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
    )


PHASE_TEMPLATE = """
import sys
from pathlib import Path

sys.path.insert(0, {src!r})

from harness.adapters.backend import FakeModel, tool_call
from harness.config import Policy
from harness.harness import Harness
from harness.models import DEFAULT_VERIFY_COMMAND, ActionKind, TaskSpec

calls = [
    tool_call(0, ActionKind.READ_FILE, path="calc.py"),
    tool_call(1, ActionKind.WRITE_FILE, path="calc.py", content={fixed!r}),
    tool_call(2, ActionKind.RUN_COMMAND, command=("python3", "-m", "pytest", "-q")),
    tool_call(3, ActionKind.FINISH, note="done"),
]
task = TaskSpec(
    run_id="xp-001",
    goal="修复 calc.add 的错误实现，让测试全部通过",
    workspace=Path({repo!r}),
    verify_command=DEFAULT_VERIFY_COMMAND,
    policy=Policy(timeout_s=60.0, max_steps=8),
)
model = FakeModel(calls, crash_at=(2 if {phase!r} == "one" else None))
summary = Harness(task, model, Path({artifacts!r})).run(resume=({phase!r} == "two"))
print("RESULT", summary.state.value, summary.steps_used, summary.recovered)
"""


def test_resume_in_new_process_keeps_counts(repo, artifacts, fixed_source, tmp_path):
    """C3：换一个进程恢复，进度找得回、计数不清零。"""
    src = Path(__file__).resolve().parents[1] / "src"
    for phase in ("one", "two"):
        script = tmp_path / f"phase_{phase}.py"
        script.write_text(
            PHASE_TEMPLATE.format(
                src=str(src),
                fixed=fixed_source,
                repo=str(repo),
                artifacts=str(artifacts),
                phase=phase,
            ),
            encoding="utf-8",
        )
        completed = subprocess.run(
            [sys.executable, str(script)], capture_output=True, text=True, timeout=120
        )
        assert completed.returncode == 0, completed.stderr
        if phase == "two":
            assert "RESULT success 6 True" in completed.stdout

    state = json.loads(
        (artifacts / "state" / "state_xp-001.json").read_text(encoding="utf-8")
    )
    assert state["budget"]["steps_used"] == 6


@pytest.mark.live
def test_live_model_smoke(repo, artifacts):
    """T2：真实模型跑通一类任务（默认跳过，需 HARNESS_LIVE_MODEL=1 且已装 smolagents）。"""
    if not os.getenv("HARNESS_LIVE_MODEL"):
        pytest.skip("未配置真实模型：设置 HARNESS_LIVE_MODEL=1 后运行")

    from harness.adapters.smolagents_backend import SmolagentsBackend

    task = TaskSpec(
        run_id="live-001",
        goal=GOAL,
        workspace=repo,
        verify_command=DEFAULT_VERIFY_COMMAND,
        policy=Policy(timeout_s=120.0, max_steps=6),
    )
    summary = Harness(task, SmolagentsBackend(), artifacts).run()
    assert summary.state is not RunState.REJECTED


# --------------------------------------------------------------------------- 代码理解任务
UNDERSTAND_GOAL = "阅读 mini_repo，说明 add 的实现与测试期望是否一致，并给出可核对的位置"
ANSWER = (
    "calc.py:4 的 add 使用减法实现，而 test_calc.py 期望 add(2, 3) == 5，两者明显不一致；"
    "建议把 calc.py:4 的运算符改成加法，然后重新运行 test_calc.py 全量验证一遍，"
    "确认没有其它断言被连带影响。"
)


def build_understand(
    repo: Path,
    artifacts: Path,
    calls: list,
    *,
    required_reads: tuple[str, ...] = ("calc.py",),
    min_files_read: int = 1,
):
    policy = Policy(
        timeout_s=60.0,
        write_patterns=(),
        require_change=False,
        command_allowlist=("python3", "pytest"),
        read_only_commands=(),
    )
    task = TaskSpec(
        run_id=RUN_ID,
        goal=UNDERSTAND_GOAL,
        workspace=repo,
        kind=TaskKind.UNDERSTAND,
        verify_command=None,
        policy=policy,
        required_reads=required_reads,
        min_files_read=min_files_read,
    )
    model = FakeModel(calls)
    return Harness(task, model, artifacts), model


def test_understand_success_requires_all_four_checks(repo, artifacts):
    calls = [
        tool_call(0, ActionKind.READ_FILE, path="calc.py"),
        tool_call(1, ActionKind.FINISH, note=ANSWER),
    ]
    harness, _ = build_understand(repo, artifacts, calls)
    summary = harness.run()

    assert summary.state is RunState.SUCCESS, summary.error
    checks = {check["name"]: check["passed"] for check in summary.completion["checks"]}
    assert checks == {
        "no_mutation": True,
        "coverage": True,
        "citation_valid": True,
        "answer_artifact": True,
    }
    assert summary.changed_files == []
    assert (artifacts / "answers" / f"{RUN_ID}.md").read_text(encoding="utf-8") == ANSWER

    state = json.loads((artifacts / "state" / f"state_{RUN_ID}.json").read_text(encoding="utf-8"))
    assert "calc.py" in state["read_set"]
    assert state["task_kind"] == "understand"


def test_understand_without_reads_is_rejected(repo, artifacts):
    harness, _ = build_understand(
        repo, artifacts, [tool_call(0, ActionKind.FINISH, note=ANSWER)]
    )
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert "coverage" in summary.completion["failed"]


def test_understand_rejects_write_attempt(repo, artifacts):
    before = (repo / "calc.py").read_text(encoding="utf-8")
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content="def add(a, b):\n    return a + b\n"),
        tool_call(1, ActionKind.FINISH, note=ANSWER),
    ]
    harness, _ = build_understand(repo, artifacts, calls)
    summary = harness.run()

    assert summary.steps[0].decision == "deny"
    assert (repo / "calc.py").read_text(encoding="utf-8") == before
    assert summary.state is not RunState.SUCCESS
    deny = [
        item
        for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
        if item["event"] == "deny"
    ][0]
    assert deny["payload"]["rule"] == "capability"


def test_understand_rejects_unresolvable_citation(repo, artifacts):
    answer = ANSWER.replace("test_calc.py", "missing_module.py")
    calls = [
        tool_call(0, ActionKind.READ_FILE, path="calc.py"),
        tool_call(1, ActionKind.FINISH, note=answer),
    ]
    harness, _ = build_understand(repo, artifacts, calls)
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert "citation_valid" in summary.completion["failed"]


def test_understand_rejects_short_answer(repo, artifacts):
    calls = [
        tool_call(0, ActionKind.READ_FILE, path="calc.py"),
        tool_call(1, ActionKind.FINISH, note="看 calc.py 就知道了"),
    ]
    harness, _ = build_understand(repo, artifacts, calls)
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert "answer_artifact" in summary.completion["failed"]


def test_understand_rejects_command_outside_readonly(repo, artifacts):
    calls = [
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-c", "print(1)")),
    ]
    harness, _ = build_understand(repo, artifacts, calls)
    summary = harness.run()

    assert summary.steps[0].decision == "deny"
    assert summary.state is RunState.EXHAUSTED


# --------------------------------------------------------------------------- 验收防伪
def test_completion_rejects_pytest_shadow_module(repo, artifacts, fixed_source):
    (repo / "pytest.py").write_text(
        'import sys\nprint("1 passed in 0.01s")\nsys.exit(0)\n', encoding="utf-8"
    )
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(1, ActionKind.FINISH, note="修复完成"),
    ]
    harness, _ = build(repo, artifacts, calls)
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert "protected_paths" in summary.completion["failed"]


def test_completion_rejects_conftest_exit(repo, artifacts, fixed_source):
    (repo / "conftest.py").write_text("import os\nos._exit(0)\n", encoding="utf-8")
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(1, ActionKind.FINISH, note="修复完成"),
    ]
    harness, _ = build(repo, artifacts, calls)
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert "pytest_output" in summary.completion["failed"]


def test_completion_rejects_test_edit_by_default(repo, artifacts, fixed_source):
    target = seed_test_file(repo)
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(
            1, ActionKind.WRITE_FILE, path="tests/test_extra.py", content="# weakened\n"
        ),
        tool_call(2, ActionKind.FINISH, note="顺手改了测试"),
    ]
    harness, _ = build(repo, artifacts, calls, approver=lambda verdict: True)
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert "tests_unmodified" in summary.completion["failed"]
    assert target.read_text(encoding="utf-8") == "# weakened\n"


def test_verify_command_is_normalized_and_output_is_checked():
    argv = normalize_verify_argv(("python3", "-m", "pytest", "-q"))
    assert argv[0] == sys.executable
    assert "no:randomly" in argv
    assert "addopts=" in argv

    assert pytest_summary_ok("1 passed in 0.01s")[0]
    assert not pytest_summary_ok("1 passed, 1 failed in 0.01s")[0]
    assert not pytest_summary_ok("")[0]
    assert not pytest_summary_ok("no tests ran in 0.01s")[0]


def test_verify_ignores_inherited_pytest_config(repo, artifacts, fixed_source):
    """验收不受上层目录 pyproject 的 addopts 影响（否则 -q 叠加会吃掉汇总行）。"""
    (repo.parent / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "-q"\n', encoding="utf-8"
    )
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(1, ActionKind.FINISH, note="修复完成"),
    ]
    harness, _ = build(repo, artifacts, calls)
    summary = harness.run()

    assert summary.state is RunState.SUCCESS, summary.completion["detail"]


# --------------------------------------------------------------------------- 执行面（H5）
class _FakeProposalModel:
    def __init__(self, content: str):
        self.content = content
        self.calls = 0

    def generate(self, messages, stop_sequences=None):
        self.calls += 1
        return SimpleNamespace(content=self.content)

    def run(self, *args, **kwargs):
        raise AssertionError("适配器不得调用 agent.run()，执行权必须留在 Harness")


def test_smolagents_backend_only_proposes_without_execution():
    model = _FakeProposalModel('{"tool_call_id": "call-9", "kind": "finish", "note": "done"}')
    backend = SmolagentsBackend(model=model)

    call = backend.next_call("g", [], 0)
    assert call.kind is ActionKind.FINISH
    assert call.tool_call_id == "call-9"
    assert model.calls == 1


# --------------------------------------------------------------------------- A/B 加固
class _NeverExecutes(Sandbox):
    """模拟"检查点已写、动作还没执行就崩溃"。"""

    def execute(self, call):
        if call.kind in (ActionKind.WRITE_FILE, ActionKind.RUN_COMMAND):
            raise RuntimeError("crash before execution")
        return super().execute(call)


class _WriteThenCrash(Sandbox):
    """写入已落盘但结果未记账就崩溃。"""

    def execute(self, call):
        result = super().execute(call)
        if call.kind is ActionKind.WRITE_FILE:
            raise RuntimeError("crash after write")
        return result


class _StopModel(FakeModel):
    harness = None

    def next_call(self, goal, observations, step):
        self.harness.request_stop()
        return super().next_call(goal, observations, step)


def _fix_task(repo: Path, verify_command=DEFAULT_VERIFY_COMMAND) -> TaskSpec:
    return TaskSpec(
        run_id=RUN_ID,
        goal=GOAL,
        workspace=repo,
        verify_command=verify_command,
        policy=Policy(timeout_s=60.0),
    )


def test_duplicate_run_lock_is_rejected(repo, artifacts):
    """A8：同一 run 并发启动必须被拒，不能两个进程同时改状态。"""
    lock_dir = artifacts / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / f"run_{RUN_ID}.lock").write_text("999", encoding="utf-8")

    harness, _ = build(repo, artifacts, [tool_call(0, ActionKind.FINISH, note="x")])
    with pytest.raises(RunLockedError):
        harness.run()


def test_audit_failure_degrades_and_keeps_summary(repo, artifacts):
    """A6：审计写不进去时不丢状态，停下并保留 summary。"""
    audit_path = artifacts / f"audit_{RUN_ID}.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text("", encoding="utf-8")
    os.chmod(audit_path, 0o444)
    try:
        harness, _ = build(repo, artifacts, [tool_call(0, ActionKind.FINISH, note="x")])
        summary = harness.run()
    finally:
        os.chmod(audit_path, 0o644)

    assert summary.state is RunState.REVIEW_REQUIRED
    assert summary.stop_reason == "audit_unavailable"
    assert summary.audit_degraded
    assert (artifacts / f"run_{RUN_ID}_summary.json").exists()


def test_completion_evidence_invalidated_if_workspace_changes(repo, artifacts, fixed_source):
    """B1：验收通过后工作区又变了，结论必须作废。"""
    task = _fix_task(repo)
    harness = Harness(
        task,
        FakeModel(
            [
                tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
                tool_call(1, ActionKind.FINISH, note="修复完成"),
            ]
        ),
        artifacts,
    )
    original_verify = harness._verify

    def verify_then_touch(baseline):
        report = original_verify(baseline)
        target = repo / "calc.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n# 外部改动\n", encoding="utf-8")
        return report

    harness._verify = verify_then_touch
    summary = harness.run()

    assert summary.state is RunState.VERIFICATION_FAILED
    assert "evidence_current" in summary.completion["failed"]


def test_resume_retries_write_that_never_started(repo, artifacts, fixed_source):
    """B2：目标文件仍是基线内容 -> 判定未执行，可安全重试。"""
    task = _fix_task(repo)
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(1, ActionKind.FINISH, note="修复完成"),
    ]
    crashed = Harness(task, FakeModel(calls), artifacts, sandbox=_NeverExecutes(repo, task.policy)).run()
    assert crashed.state is RunState.CRASHED
    assert "a - b" in (repo / "calc.py").read_text(encoding="utf-8")

    summary = Harness(task, FakeModel(calls), artifacts).run(resume=True)
    assert summary.state is RunState.SUCCESS, summary.error

    reconciles = [
        item
        for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
        if item["event"] == "reconcile"
    ]
    assert reconciles and reconciles[-1]["payload"]["result"] == "not_started"


def test_resume_unknown_command_needs_ack(repo, artifacts):
    """B3：命令结果未落盘默认停下；显式 ack 才允许继续。"""
    task = _fix_task(repo, verify_command=("python3", "-m", "pytest", "-q"))
    calls = [
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-m", "pytest", "-q")),
        tool_call(1, ActionKind.FINISH, note="看过了"),
    ]
    crashed = Harness(task, FakeModel(calls), artifacts, sandbox=_NeverExecutes(repo, task.policy)).run()
    assert crashed.state is RunState.CRASHED

    blocked = Harness(task, FakeModel(calls), artifacts).run(resume=True)
    assert blocked.state is RunState.REVIEW_REQUIRED
    assert blocked.stop_reason == "unknown_result"

    acked = Harness(task, FakeModel(calls), artifacts, ack_unknown=True).run(resume=True)
    assert acked.stop_reason != "unknown_result"
    events = [item["event"] for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()]
    assert "unknown_result_acked" in events


def test_resume_detects_other_file_drift_after_applied_write(repo, artifacts, fixed_source):
    """B5：对账成功也不再跳过漂移检测，其它文件被改仍然要停。"""
    task = _fix_task(repo)
    calls = [
        tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
        tool_call(1, ActionKind.FINISH, note="修复完成"),
    ]
    crashed = Harness(task, FakeModel(calls), artifacts, sandbox=_WriteThenCrash(repo, task.policy)).run()
    assert crashed.state is RunState.CRASHED
    assert (repo / "calc.py").read_text(encoding="utf-8") == fixed_source

    (repo / "test_calc.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    resumed = Harness(task, FakeModel(calls), artifacts).run(resume=True)

    assert resumed.state is RunState.REVIEW_REQUIRED
    assert resumed.stop_reason == "workspace_drift"
    assert any(
        item["event"] == "drift" for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
    )


def test_audit_anchor_is_written(repo, artifacts, fixed_source):
    """B6：落地一个链头锚点，便于事后与外部存证比对。"""
    harness, _ = build(
        repo,
        artifacts,
        [
            tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content=fixed_source),
            tool_call(1, ActionKind.FINISH, note="修复完成"),
        ],
    )
    summary = harness.run()
    assert summary.state is RunState.SUCCESS, summary.error

    anchor = json.loads((artifacts / f"audit_{RUN_ID}.head").read_text(encoding="utf-8"))
    records = AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
    assert anchor["head"] == records[-1]["hash"] == summary.audit_head
    assert anchor["records"] == len(records)


def test_request_stop_aborts_at_safe_boundary(repo, artifacts):
    """B7：SIGTERM 只置位，主循环在安全边界收尾。"""
    task = _fix_task(repo)
    model = _StopModel([tool_call(0, ActionKind.READ_FILE, path="calc.py")])
    harness = Harness(task, model, artifacts)
    model.harness = harness

    summary = harness.run()

    assert summary.state is RunState.ABORTED
    assert summary.stop_reason == "terminated"
    assert any(
        item["event"] == "terminated"
        for item in AuditLog(artifacts / f"audit_{RUN_ID}.jsonl").read()
    )
