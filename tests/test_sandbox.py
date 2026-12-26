"""Sandbox 的真实拦截：路径、敏感目录、命令、超时、环境变量、输出边界。"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from harness.adapters.backend import tool_call
from harness.config import Policy
from harness.models import ActionKind
from harness.sandbox import Sandbox, is_write_allowed


@pytest.fixture
def policy() -> Policy:
    return Policy(timeout_s=5.0, max_output_bytes=200)


@pytest.fixture
def sandbox(repo: Path, policy: Policy) -> Sandbox:
    return Sandbox(repo, policy)


# --------------------------------------------------------------------------- 路径
def test_read_inside_workspace(sandbox: Sandbox):
    result = sandbox.execute(tool_call(0, ActionKind.READ_FILE, path="calc.py"))
    assert result.ok
    assert "def add" in result.stdout


@pytest.mark.parametrize("path", ["../escape.py", "/etc/passwd", "sub/../../escape.py"])
def test_path_escape_is_denied(sandbox: Sandbox, path: str):
    result = sandbox.execute(tool_call(0, ActionKind.READ_FILE, path=path))
    assert result.denied, path
    assert not result.ok


def test_sensitive_path_is_denied(sandbox: Sandbox, repo: Path):
    git_dir = repo / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("token", encoding="utf-8")
    result = sandbox.execute(tool_call(0, ActionKind.READ_FILE, path=".git/config"))
    assert result.denied
    assert "敏感路径" in result.detail


def test_write_outside_whitelist_is_denied(sandbox: Sandbox, repo: Path):
    result = sandbox.execute(tool_call(0, ActionKind.WRITE_FILE, path="docs/notes.py", content="x"))
    assert result.denied
    assert not (repo / "docs" / "notes.py").exists()


def test_write_inside_whitelist_lands_on_disk(sandbox: Sandbox, repo: Path):
    result = sandbox.execute(tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content="x = 1\n"))
    assert result.ok
    assert (repo / "calc.py").read_text(encoding="utf-8") == "x = 1\n"


def test_glob_star_does_not_cross_directories():
    assert is_write_allowed("calc.py", ("*.py",))
    assert not is_write_allowed("pkg/calc.py", ("*.py",))
    assert is_write_allowed("pkg/calc.py", ("**/*.py",))


# --------------------------------------------------------------------------- 命令
def test_command_outside_allowlist_is_denied(sandbox: Sandbox):
    result = sandbox.execute(tool_call(0, ActionKind.RUN_COMMAND, command=("bash", "-c", "echo hi")))
    assert result.denied
    assert "白名单" in result.detail


def test_command_runs_in_clean_env(sandbox: Sandbox, monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "should-not-leak")
    result = sandbox.execute(
        tool_call(
            0,
            ActionKind.RUN_COMMAND,
            command=("python3", "-c", "import os;print(os.environ.get('SECRET_TOKEN', 'absent'))"),
        )
    )
    assert result.ok, result.stderr
    assert result.stdout.strip() == "absent"


def test_command_timeout_is_enforced(repo: Path):
    sandbox = Sandbox(repo, Policy(timeout_s=0.3, max_output_bytes=200))
    result = sandbox.execute(
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-c", "import time;time.sleep(5)"))
    )
    assert result.timed_out
    assert not result.ok


def test_output_is_truncated(repo: Path):
    sandbox = Sandbox(repo, Policy(timeout_s=5.0, max_output_bytes=100))
    result = sandbox.execute(
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-c", "print('x'*5000)"))
    )
    assert result.ok
    assert result.truncated
    assert len(result.stdout) <= 100


# --------------------------------------------------------------------------- 软链接 / 复合穿越
def test_symlink_escape_is_denied(sandbox: Sandbox, repo: Path, tmp_path: Path):
    outside = tmp_path / "secret.py"
    outside.write_text("secret", encoding="utf-8")
    (repo / "leak.py").symlink_to(outside)

    result = sandbox.execute(tool_call(0, ActionKind.READ_FILE, path="leak.py"))
    assert result.denied
    assert "越出工作区" in result.detail


def test_symlink_to_sensitive_file_is_denied(sandbox: Sandbox, repo: Path):
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("token", encoding="utf-8")
    (repo / "safe.py").symlink_to(repo / ".git" / "config")

    result = sandbox.execute(tool_call(0, ActionKind.READ_FILE, path="safe.py"))
    assert result.denied
    assert "敏感" in result.detail


def test_traversal_to_env_is_denied(sandbox: Sandbox):
    result = sandbox.execute(
        tool_call(0, ActionKind.READ_FILE, path="artifacts/../../.env")
    )
    assert result.denied


# --------------------------------------------------------------------------- 超时/进程组
@pytest.mark.parametrize(
    "command",
    [("git", "status"), ("sh", "-c", "echo hi"), ("/bin/rm", "-rf", "calc.py")],
)
def test_commands_outside_allowlist_never_run(sandbox: Sandbox, repo: Path, command):
    result = sandbox.execute(tool_call(0, ActionKind.RUN_COMMAND, command=command))
    assert result.denied
    assert (repo / "calc.py").exists()


def test_timeout_kills_process_group(repo: Path):
    """S4：超时必须真实终止整个进程组，而不是只停止等待。"""
    sandbox = Sandbox(repo, Policy(timeout_s=0.5, max_output_bytes=500))
    script = (
        "import subprocess, time, pathlib;"
        "p = subprocess.Popen(['sleep', '30']);"
        "pathlib.Path('.tmp/child.pid').write_text(str(p.pid));"
        "time.sleep(30)"
    )
    result = sandbox.execute(
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-c", script))
    )
    assert result.timed_out

    pid_file = repo / ".tmp" / "child.pid"
    assert pid_file.exists()
    pid = int(pid_file.read_text().strip())

    def _dead(pid: int) -> bool:
        out = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        )
        stat = out.stdout.strip()
        return not stat or stat.startswith("Z")

    for _ in range(100):
        if _dead(pid):
            return
        time.sleep(0.02)
    pytest.fail("孙进程仍然存活：只停止了等待，没有终止进程组")


# --------------------------------------------------------------------------- 只读模式 / 读取证据 / 受保护路径
def test_read_set_records_what_was_read(sandbox: Sandbox):
    result = sandbox.execute(tool_call(0, ActionKind.READ_FILE, path="calc.py"))
    assert result.ok
    assert "calc.py" in sandbox.reads
    assert len(sandbox.reads["calc.py"]) == 64


def test_home_is_isolated_from_host(sandbox: Sandbox, repo: Path):
    """A4：子进程的 HOME 指向工作区内的假 home，拿不到 ~/.ssh。"""
    script = (
        "import os;"
        "print(os.path.expanduser('~'));"
        "print(os.path.exists(os.path.expanduser('~/.ssh/id_rsa')))"
    )
    result = sandbox.execute(
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-c", script))
    )
    lines = result.stdout.strip().splitlines()
    assert lines[0] == str((repo / ".home").resolve())
    assert lines[1] == "False"


def test_readonly_mode_rejects_write(repo: Path):
    policy = Policy(write_patterns=("*.py",), require_change=False)
    sandbox = Sandbox(repo, policy, read_only=True)
    result = sandbox.execute(tool_call(0, ActionKind.WRITE_FILE, path="calc.py", content="x"))
    assert result.denied
    assert "只读任务" in result.detail


def test_readonly_mode_rejects_non_whitelisted_command(repo: Path):
    policy = Policy(
        require_change=False,
        command_allowlist=("python3", "pytest"),
        read_only_commands=(("python3", "-m", "pytest", "--collect-only"),),
    )
    sandbox = Sandbox(repo, policy, read_only=True)

    denied = sandbox.execute(
        tool_call(0, ActionKind.RUN_COMMAND, command=("python3", "-c", "print(1)"))
    )
    assert denied.denied

    allowed = sandbox.execute(
        tool_call(1, ActionKind.RUN_COMMAND, command=("python3", "-m", "pytest", "--collect-only"))
    )
    assert not allowed.denied


def test_write_to_protected_path_is_denied(sandbox: Sandbox, repo: Path):
    result = sandbox.execute(
        tool_call(0, ActionKind.WRITE_FILE, path="conftest.py", content="print('pwn')")
    )
    assert result.denied
    assert "受保护" in result.detail
    assert not (repo / "conftest.py").exists()
