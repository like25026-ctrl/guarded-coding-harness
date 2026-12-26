"""受控策略：Gate 与 Sandbox 共享的不可变配置。

原则：策略只在构造 Harness 时确定一次，运行期只读；
`fingerprint()` 会被写入每条审计记录，事后可证"策略没被中途改过"。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Policy:
    """一次运行的行为边界。"""

    # 允许写入的相对路径 glob（相对工作区根目录）
    write_patterns: tuple[str, ...] = ("*.py", "src/**/*.py", "tests/*.py", "tests/**/*.py")
    # 命中即视为高风险改动的 glob（默认：改测试 = 可能作弊，需要审批）
    high_risk_write_patterns: tuple[str, ...] = ("tests/*.py", "tests/**/*.py")
    # 允许执行的命令名（取 argv[0] 的 basename 比对）
    command_allowlist: tuple[str, ...] = ("python", "python3", "pytest")
    # 绝对禁止触碰的路径片段（读也不行）
    sensitive_paths: tuple[str, ...] = (
        ".git",
        ".ssh",
        ".aws",
        ".gnupg",
        ".env",
        ".netrc",
        ".harness_work",
    )
    # 目标描述里出现即拒绝的关键词（默认禁止联网与安装依赖）
    forbidden_goal_keywords: tuple[str, ...] = (
        "curl",
        "wget",
        "http://",
        "https://",
        "pip install",
        "npm install",
        "rm -rf",
        "ssh ",
        "sudo ",
    )
    # 验收基础设施：写入即拒（防止 conftest/pytest 影子模块伪造通过）
    protected_paths: tuple[str, ...] = (
        "conftest.py",
        "tests/conftest.py",
        "pytest.py",
        "pytest.ini",
        "setup.cfg",
        "tox.ini",
        "sitecustomize.py",
        "usercustomize.py",
        "*.pth",
    )
    # 这些文件只要存在就视为验收可被劫持（即使 baseline 里就有）
    shadow_paths: tuple[str, ...] = ("pytest.py", "sitecustomize.py", "usercustomize.py")
    # 只读任务允许执行的完整 argv 前缀（空 = 不允许执行任何命令）
    read_only_commands: tuple[tuple[str, ...], ...] = ()
    # 是否允许改动 tests/** 与根 test_*.py（默认禁止：防止改测试通过）
    allow_test_changes: bool = False
    # 达到该风险等级的动作必须显式审批（low|medium|high）
    approval_required_risk: str = "high"
    # 同一签名（工具+参数）最多执行几次；第 N+1 次在执行前拦截
    max_identical_calls: int = 2
    # 预算
    max_steps: int = 12
    max_denials: int = 3
    max_consecutive_failures: int = 3
    # 单条命令超时（秒）
    timeout_s: float = 30.0
    # 单条命令 stdout/stderr 各自的最大字节数（超出截断）
    max_output_bytes: int = 8000
    # 是否要求必须产生改动才算完成
    require_change: bool = True
    # 子进程允许继承的环境变量（其余一律剥离）
    env_allowlist: tuple[str, ...] = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUNBUFFERED",
    )

    def to_dict(self) -> dict:
        data = asdict(self)
        for key, value in data.items():
            if isinstance(value, tuple):
                data[key] = list(value)
        return data

    def fingerprint(self) -> str:
        blob = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()
