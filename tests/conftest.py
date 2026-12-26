"""测试公共夹具：从 fixtures/mini_repo 复制出一个可随意破坏的工作区。"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

FIXTURE_REPO = PROJECT_ROOT / "fixtures" / "mini_repo"

from harness.config import Policy  # noqa: E402
from harness.models import DEFAULT_VERIFY_COMMAND, TaskSpec  # noqa: E402


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """每个用例一份独立副本，避免相互污染。"""
    target = tmp_path / "repo"
    shutil.copytree(FIXTURE_REPO, target)
    return target


@pytest.fixture
def artifacts(tmp_path: Path) -> Path:
    """产物目录（不预先创建，由被测代码自己建）。"""
    return tmp_path / "artifacts"


@pytest.fixture
def fixed_source() -> str:
    """calc.py 的期望内容。"""
    return (FIXTURE_REPO / "calc_fixed.py").read_text(encoding="utf-8")


@pytest.fixture
def make_task(repo: Path):
    """构造 TaskSpec；policy 参数可直接透传。"""

    def _make(run_id: str = "t-001", goal: str = "修复 calc.add 的错误实现，让测试全部通过", **policy_kw):
        return TaskSpec(
            run_id=run_id,
            goal=goal,
            workspace=repo,
            verify_command=policy_kw.pop("verify_command", DEFAULT_VERIFY_COMMAND),
            policy=Policy(**policy_kw),
        )

    return _make
