"""执行边界：只有 Sandbox 能真正碰文件系统和子进程。

五条硬边界：
1. 路径先 resolve 再判定，杜绝 `..` 与符号链接逃逸；
2. 敏感路径（.git/.ssh/.env 等）读写一律拒绝；
3. 写入必须命中 glob 白名单，glob 的 `*` 不跨越目录分隔符；
4. 命令不经 shell，只允许白名单可执行文件，且有超时；
5. 环境变量按白名单重建（密钥不会泄漏给子进程），输出超限截断。

失败以 ExecResult 返回，不向调用方抛异常（基础设施故障除外）。
"""

from __future__ import annotations

import hashlib
import os
import re
import signal
import site
import subprocess
from pathlib import Path

from .config import Policy
from .models import ActionKind, ExecResult, ToolCall


class SandboxViolation(PermissionError):
    """动作越界或违反策略。"""


def command_allowed(executable: str, allowlist: tuple[str, ...]) -> bool:
    """按 basename 比对命令白名单，允许带版本号后缀（python3.14 -> python3）。"""
    name = Path(executable).name
    if name in allowlist:
        return True
    stripped = name.split(".", 1)[0]
    return stripped in allowlist


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """把 glob 编译成正则，关键点是 `*` 不跨越目录分隔符。"""
    regex = ""
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            regex += "(?:.*/)?"
            index += 3
            continue
        if pattern.startswith("**", index):
            regex += ".*"
            index += 2
            continue
        char = pattern[index]
        if char == "*":
            regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        else:
            regex += re.escape(char)
        index += 1
    return re.compile(rf"^{regex}$")


def is_write_allowed(rel_path: str, patterns: tuple[str, ...]) -> bool:
    rel_posix = Path(rel_path).as_posix()
    return any(_glob_to_regex(pattern).fullmatch(rel_posix) for pattern in patterns)


def matches_any(rel_path: str, patterns: tuple[str, ...]) -> bool:
    return is_write_allowed(rel_path, patterns)


def read_only_command_allowed(argv: tuple[str, ...], allowed: tuple[tuple[str, ...], ...]) -> bool:
    """只读命令必须完整命中某个 argv 前缀，`python3 -c ...` 一律不放行。"""
    for prefix in allowed or ():
        prefix_tuple = tuple(prefix)
        if prefix_tuple and tuple(argv[: len(prefix_tuple)]) == prefix_tuple:
            return True
    return False


def resolve_in_workspace(root: Path, rel_path: str) -> Path:
    """把相对路径解析成工作区内的绝对路径，越界即抛 SandboxViolation。"""
    if not rel_path or not rel_path.strip():
        raise SandboxViolation("路径为空")
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise SandboxViolation(f"拒绝绝对路径: {rel_path}")
    root_resolved = Path(root).resolve()
    target = (root_resolved / candidate).resolve()
    if target == root_resolved:
        raise SandboxViolation(f"路径指向工作区根目录: {rel_path}")
    if root_resolved not in target.parents:
        raise SandboxViolation(f"路径越出工作区: {rel_path}")
    return target


def _clip(text: str | None, limit: int) -> tuple[str, bool]:
    data = text or ""
    if len(data) <= limit:
        return data, False
    return data[:limit], True


class Sandbox:
    """本地目录沙箱（路径级隔离；生产可替换成容器实现同一接口）。"""

    def __init__(self, root: Path, policy: Policy, read_only: bool = False):
        self.root = Path(root).resolve()
        self.policy = policy
        self.read_only = read_only
        self.written: list[str] = []
        self.reads: dict[str, str] = {}  # 相对路径 -> 内容 sha256（理解类验收证据）
        # 子进程需要能 import pytest 等依赖，但绝不能拿到真实 HOME（~/.ssh、~/.aws）
        self._user_site = site.getusersitepackages()

    # ------------------------------------------------------------------ 路径
    def inspect_path(self, rel_path: str) -> str | None:
        """返回拒绝原因；None 表示可访问。不产生任何副作用。

        两段校验：请求路径的每一段 + resolve 之后的真实落点。
        后者用于堵住"`link.py -> .git/config`"这类软链接绕过。
        """
        try:
            target = resolve_in_workspace(self.root, rel_path)
        except SandboxViolation as exc:
            return str(exc)
        for part in Path(rel_path).parts:
            if part in self.policy.sensitive_paths:
                return f"命中敏感路径: {part}（{rel_path}）"
        resolved_rel = target.relative_to(self.root)
        for part in resolved_rel.parts:
            if part in self.policy.sensitive_paths:
                return f"软链接指向敏感路径: {part}（{rel_path} -> {resolved_rel.as_posix()}）"
        return None

    def _target(self, rel_path: str) -> Path:
        reason = self.inspect_path(rel_path)
        if reason is not None:
            raise SandboxViolation(reason)
        return resolve_in_workspace(self.root, rel_path)

    # ------------------------------------------------------------------ 入口
    def execute(self, call: ToolCall) -> ExecResult:
        try:
            if call.kind is ActionKind.READ_FILE:
                return self._read(call)
            if call.kind is ActionKind.WRITE_FILE:
                return self._write(call)
            if call.kind is ActionKind.RUN_COMMAND:
                return self._run(call)
            if call.kind is ActionKind.FINISH:
                return ExecResult(ok=True, kind="finish", detail="结束请求已受理，等待外部验收")
        except SandboxViolation as exc:
            return ExecResult(ok=False, kind=call.kind.value, detail=str(exc), denied=True)
        return ExecResult(ok=False, kind=call.kind.value, detail="未知动作类型")

    # ------------------------------------------------------------------ 读写
    def _read(self, call: ToolCall) -> ExecResult:
        target = self._target(call.path or "")
        rel = target.relative_to(self.root).as_posix()
        if not target.is_file():
            return ExecResult(ok=False, kind="read_file", detail=f"文件不存在: {rel}")
        data = target.read_bytes()
        self.reads[rel] = hashlib.sha256(data).hexdigest()
        stdout, truncated = _clip(
            data[: self.policy.max_output_bytes * 4].decode("utf-8", errors="replace"),
            self.policy.max_output_bytes,
        )
        return ExecResult(
            ok=True,
            kind="read_file",
            detail=f"读取 {rel}（{len(data)} 字节）",
            stdout=stdout,
            truncated=truncated,
        )

    def _write(self, call: ToolCall) -> ExecResult:
        if self.read_only:
            raise SandboxViolation("只读任务禁止任何写入")
        target = self._target(call.path or "")
        rel = target.relative_to(self.root).as_posix()
        if matches_any(rel, self.policy.protected_paths):
            raise SandboxViolation(f"受保护的验收基础设施，禁止写入: {rel}")
        if not is_write_allowed(rel, self.policy.write_patterns):
            raise SandboxViolation(f"写入不在白名单内: {rel}")
        if call.content is None:
            raise SandboxViolation("write_file 缺少 content")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(call.content, encoding="utf-8")
        if rel not in self.written:
            self.written.append(rel)
        return ExecResult(
            ok=True,
            kind="write_file",
            detail=f"写入 {rel}（{len(call.content)} 字符）",
            stdout=f"已写入 {rel}",
        )

    # ------------------------------------------------------------------ 命令
    def _env(self) -> dict[str, str]:
        env = {key: os.environ[key] for key in self.policy.env_allowlist if key in os.environ}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        fake_home = self.root / ".home"
        fake_home.mkdir(exist_ok=True)
        env["HOME"] = str(fake_home)  # 真实 HOME 一律不交给子进程
        env.setdefault("LANG", "C.UTF-8")
        env.setdefault("LC_ALL", "C.UTF-8")
        env["PYTHONPATH"] = (
            self._user_site if self._user_site and os.path.isdir(self._user_site) else ""
        )
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"  # 验收结果不受宿主插件影响
        env["TMPDIR"] = str(self.root / ".tmp")
        return env

    def _run(self, call: ToolCall) -> ExecResult:
        argv = list(call.command or ())
        if not argv:
            raise SandboxViolation("run_command 缺少命令")
        if not command_allowed(argv[0], self.policy.command_allowlist):
            raise SandboxViolation(f"命令不在白名单内: {argv[0]}")
        if self.read_only and not read_only_command_allowed(
            tuple(argv), self.policy.read_only_commands
        ):
            raise SandboxViolation(f"只读任务只允许白名单内的只读命令: {' '.join(argv)}")
        (self.root / ".tmp").mkdir(exist_ok=True)
        try:
            process = subprocess.Popen(
                argv,
                cwd=str(self.root),
                env=self._env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,  # 独立进程组，超时可整组终止
            )
        except FileNotFoundError as exc:
            return ExecResult(ok=False, kind="run_command", detail=f"命令不存在: {argv[0]} ({exc})")

        try:
            stdout, stderr = process.communicate(timeout=self.policy.timeout_s)
        except subprocess.TimeoutExpired:
            self._terminate_group(process)
            stdout, stderr = process.communicate()
            out, out_cut = _clip(stdout, self.policy.max_output_bytes)
            err, err_cut = _clip(stderr, self.policy.max_output_bytes)
            return ExecResult(
                ok=False,
                kind="run_command",
                detail=f"命令超时（>{self.policy.timeout_s}s）: {' '.join(argv)}",
                timed_out=True,
                stdout=out,
                stderr=err,
                truncated=out_cut or err_cut,
            )

        stdout, out_cut = _clip(stdout, self.policy.max_output_bytes)
        stderr, err_cut = _clip(stderr, self.policy.max_output_bytes)
        return ExecResult(
            ok=process.returncode == 0,
            kind="run_command",
            detail=f"`{' '.join(argv)}` 退出码 {process.returncode}",
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
            truncated=out_cut or err_cut,
        )

    @staticmethod
    def _terminate_group(process: subprocess.Popen) -> None:
        """超时不只停止等待，而是真实终止整个进程组（含孙进程）。"""
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
