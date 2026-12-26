"""确定性演练：先制造一次崩溃，再从中断点恢复并跑完。

用法：
    python -m harness.demo            # 默认 run_id=demo-001
    python -m harness.demo --run-id x

产出的 artifacts（同时验收四件事）：
    run_<run_id>_summary.json            完整运行记录（state=success, recovered=true）
    audit_<run_id>.jsonl                 审计记录（含 crash / resume / already_applied）
    checkpoint_recovery_<run_id>.json    检查点恢复记录（seq 等于崩溃时的步号）
    state/state_<run_id>.json            业务状态全量快照（步骤/证据/预算/审批/停止原因）
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from .adapters.backend import FakeModel, tool_call
from .audit import AuditLog
from .config import Policy
from .harness import Harness
from .models import DEFAULT_VERIFY_COMMAND, ActionKind, TaskSpec

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_REPO = PROJECT_ROOT / "fixtures" / "mini_repo"
FIXED_SOURCE = (FIXTURE_REPO / "calc_fixed.py").read_text(encoding="utf-8")


def _reset(artifacts: Path, run_id: str) -> None:
    for name in (
        f"audit_{run_id}.jsonl",
        f"run_{run_id}_summary.json",
        f"checkpoint_recovery_{run_id}.json",
    ):
        target = artifacts / name
        if target.exists():
            target.unlink()
    for directory in (artifacts / "checkpoints", artifacts / "state"):
        if directory.exists():
            shutil.rmtree(directory)


def _script() -> list:
    """一次完整的修复流程；恢复时会从头重放，用于验证"不重复已完成写入"。"""
    return [
        tool_call(0, ActionKind.READ_FILE, path="calc.py", note="先看现状"),
        tool_call(1, ActionKind.WRITE_FILE, path="calc.py", content=FIXED_SOURCE, note="把减法改成加法"),
        tool_call(2, ActionKind.RUN_COMMAND, command=("python3", "-m", "pytest", "-q"), note="自检"),
        tool_call(3, ActionKind.FINISH, note="已完成修复，等待外部验收"),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guarded Coding Harness 演练")
    parser.add_argument("--run-id", default="demo-001")
    args = parser.parse_args(argv)
    run_id = args.run_id

    artifacts = PROJECT_ROOT / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    _reset(artifacts, run_id)

    workdir = PROJECT_ROOT / ".harness_work" / run_id
    if workdir.exists():
        shutil.rmtree(workdir)
    workspace = workdir / "repo"
    shutil.copytree(FIXTURE_REPO, workspace)

    task = TaskSpec(
        run_id=run_id,
        goal="修复 calc.add 的错误实现，让 mini_repo 的测试全部通过",
        workspace=workspace,
        verify_command=DEFAULT_VERIFY_COMMAND,
        policy=Policy(max_steps=8, timeout_s=60.0, max_denials=2),
        plan=("读 calc.py 确认错误实现", "用加法实现覆盖 calc.py", "跑 pytest 自检", "调用 finish 交给外部验收"),
    )

    print(f"[1/2] 第一次运行（第 3 次提议时崩溃） run_id={run_id}")
    first = Harness(task, FakeModel(_script(), crash_at=2), artifacts).run()
    print(f"      终态: {first.state.value}  步数: {first.steps_used}  停止原因: {first.stop_reason}")

    print("[2/2] 从检查点恢复并跑完（脚本从头重放）")
    second = Harness(task, FakeModel(_script()), artifacts).run(resume=True)
    print(
        f"      终态: {second.state.value}  步数: {second.steps_used}  "
        f"恢复: {second.recovered}  改动: {second.changed_files}"
    )

    audit = AuditLog(artifacts / f"audit_{run_id}.jsonl")
    verification = audit.verify()
    print(f"\n审计链: {'完整' if verification.ok else '断裂'}（{verification.records} 条）")
    skipped = [
        record
        for record in audit.read()
        if record["event"] == "result" and record["payload"].get("skipped")
    ]
    print(f"恢复时跳过的已完成写入: {len(skipped)} 条")

    recovery = artifacts / f"checkpoint_recovery_{run_id}.json"
    print(f"检查点恢复记录: {recovery.relative_to(PROJECT_ROOT)}")

    print("\n产物：")
    for name in (
        f"run_{run_id}_summary.json",
        f"audit_{run_id}.jsonl",
        f"checkpoint_recovery_{run_id}.json",
        f"state/state_{run_id}.json",
        f"checkpoints/checkpoint_{run_id}.json",
    ):
        path = artifacts / name
        print(f"  - artifacts/{name} ({path.stat().st_size} 字节)")

    return 0 if second.state.value == "success" and second.recovered else 1


if __name__ == "__main__":
    raise SystemExit(main())
