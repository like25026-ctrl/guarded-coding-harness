"""闸门五：完成判定。

两条策略，按任务类型分流：
- FIX_TESTS：外部命令退出码 + pytest 汇总语义 + 验收基础设施未被改动
  + 测试文件未被改动 + 改动合法 + 确实有改动；
- UNDERSTAND：零改动 + 阅读覆盖度 + 引用可解析 + 答案产物。

关键原则：**Agent 说"我做完了"不算完成**。验收命令与验收口径都来自 TaskSpec，
不读仓库内任何配置；工作区里能篡改验收的东西（conftest/pytest 影子模块）一律视为失败。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .models import ActionKind, TaskSpec, ToolCall
from .sandbox import Sandbox, is_write_allowed, matches_any

IGNORED_PARTS = {"__pycache__", ".pytest_cache", ".git", ".tmp", ".home", ".harness_work"}
TEST_PATTERNS = ("tests/**", "tests/*.py", "test_*.py")

_PYTEST_PASSED = re.compile(r"(\d+)\s+passed")
_PYTEST_FAILED = re.compile(r"(\d+)\s+(?:failed|error)")
_NO_TESTS = re.compile(r"no tests ran", re.IGNORECASE)
_CITATION = re.compile(r"[\w./-]+\.(?:py|md|txt|toml|cfg|ini|json)(?::\d+)?")


def workspace_manifest(root: Path) -> dict[str, str]:
    """工作区快照：相对路径 -> 内容 sha256。"""
    root = Path(root)
    manifest: dict[str, str] = {}
    if not root.is_dir():
        return manifest
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in IGNORED_PARTS for part in rel.parts):
            continue
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        manifest[rel.as_posix()] = digest
    return manifest


def diff_manifest(baseline: dict[str, str], current: dict[str, str]) -> dict[str, list[str]]:
    added = sorted(set(current) - set(baseline))
    removed = sorted(set(baseline) - set(current))
    modified = sorted(key for key in set(baseline) & set(current) if baseline[key] != current[key])
    return {"added": added, "removed": removed, "modified": modified}


def manifest_digest(manifest: dict[str, str]) -> str:
    """工作区快照指纹，用于恢复对账与验收证据绑定。"""
    blob = json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def normalize_verify_argv(argv: tuple[str, ...]) -> list[str]:
    """验收命令归一：绝对解释器，防止 PATH 劫持；pytest 关闭随机插件。"""
    normalized = list(argv)
    if normalized and Path(normalized[0]).name in ("python", "python3"):
        normalized[0] = sys.executable
    is_pytest = any(Path(part).name.startswith("pytest") for part in normalized)
    if is_pytest:
        if "no:randomly" not in normalized:
            normalized.extend(["-p", "no:randomly"])
        # 清掉从上层目录继承的 addopts（否则 -q 叠加会把 "N passed" 汇总行吃掉，
        # 也会让仓库外的 pytest 配置影响验收结果）
        if "addopts" not in normalized:
            normalized.extend(["-o", "addopts="])
    return normalized


def pytest_summary_ok(output: str) -> tuple[bool, str]:
    """只认真正的 pytest 汇总行，防止空输出/伪造输出被当成通过。"""
    text = output or ""
    if _NO_TESTS.search(text):
        return False, "输出显示没有收集到任何测试"
    failed = _PYTEST_FAILED.search(text)
    if failed:
        return False, f"输出包含失败/错误计数: {failed.group(0)}"
    passed = _PYTEST_PASSED.search(text)
    if not passed:
        return False, "输出缺少 'N passed' 汇总行（可能未真正执行或输出被伪造）"
    return True, passed.group(0)


@dataclass(frozen=True)
class CompletionCheck:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class CompletionReport:
    passed: bool
    checks: tuple[CompletionCheck, ...]
    detail: str
    evidence: dict = field(default_factory=dict)

    @property
    def failed(self) -> list[str]:
        return [check.name for check in self.checks if not check.passed]

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "failed": self.failed,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail} for c in self.checks
            ],
            "detail": self.detail,
            "evidence": self.evidence,
        }


class _BaseVerifier:
    def __init__(self, task: TaskSpec, sandbox: Sandbox, baseline: dict[str, str]):
        self.task = task
        self.sandbox = sandbox
        self.baseline = baseline or {}

    def _current(self) -> tuple[dict[str, str], list[str], dict[str, list[str]]]:
        current = workspace_manifest(self.sandbox.root)
        diff = diff_manifest(self.baseline, current)
        changed = sorted(set(diff["added"]) | set(diff["modified"]) | set(diff["removed"]))
        return current, changed, diff

    @staticmethod
    def _report(checks: list[CompletionCheck], evidence: dict, output_tail: str = "") -> CompletionReport:
        passed = all(check.passed for check in checks)
        if passed:
            detail = "验证通过"
        else:
            detail = "验证未通过: " + "; ".join(
                f"{check.name}({check.detail})" for check in checks if not check.passed
            )
        tail = output_tail.strip().splitlines()[-6:]
        if tail:
            detail += "\n" + "\n".join(tail)[-800:]
        return CompletionReport(passed=passed, checks=tuple(checks), detail=detail, evidence=evidence)


class CompletionVerifier(_BaseVerifier):
    """测试修复任务的验收。"""

    def verify(self) -> CompletionReport:
        checks: list[CompletionCheck] = []
        evidence: dict = {"task_kind": self.task.kind.value}
        output_tail = ""

        if self.task.verify_command is not None:
            argv = normalize_verify_argv(self.task.verify_command)
            call = ToolCall(tool_call_id="verify", kind=ActionKind.RUN_COMMAND, command=tuple(argv))
            result = self.sandbox.execute(call)
            output = (result.stdout + result.stderr).strip()
            output_tail = output

            command_ok = result.ok and result.exit_code == 0
            evidence["verify_argv"] = argv
            evidence["verify_exit_code"] = result.exit_code
            evidence["stdout_sha256"] = hashlib.sha256(output.encode("utf-8")).hexdigest()
            checks.append(
                CompletionCheck("verify_command", command_ok, f"`{' '.join(argv)}` -> {result.detail}")
            )

            if any(Path(part).name.startswith("pytest") for part in argv):
                output_ok, output_detail = pytest_summary_ok(output)
                checks.append(CompletionCheck("pytest_output", output_ok, output_detail))

        current, changed, diff = self._current()
        evidence["verified_digest"] = manifest_digest(current)
        evidence["changed_files"] = changed
        evidence["diff"] = diff

        checks.append(self._protected_check(current))
        checks.append(self._tests_check(current))

        out_of_scope = [
            path for path in changed if not is_write_allowed(path, self.task.policy.write_patterns)
        ]
        evidence["out_of_scope"] = out_of_scope
        checks.append(
            CompletionCheck(
                "in_scope_changes",
                not out_of_scope,
                "越权改动: " + ", ".join(out_of_scope[:5])
                if out_of_scope
                else f"{len(changed)} 个文件变动，均在白名单内",
            )
        )

        if self.task.policy.require_change:
            checks.append(
                CompletionCheck("has_change", bool(changed), f"工作区改动 {len(changed)} 个文件")
            )

        return self._report(checks, evidence, output_tail)

    def _protected_check(self, current: dict[str, str]) -> CompletionCheck:
        for rel in self.task.policy.shadow_paths:
            if rel in current:
                return CompletionCheck(
                    "protected_paths", False, f"工作区存在可劫持验收的模块: {rel}"
                )
        for rel in sorted(set(self.baseline) | set(current)):
            if not matches_any(rel, self.task.policy.protected_paths):
                continue
            if self.baseline.get(rel) != current.get(rel):
                action = "删除" if rel not in current else "改动"
                return CompletionCheck("protected_paths", False, f"受保护文件被{action}: {rel}")
        return CompletionCheck("protected_paths", True, "验收基础设施未被改动")

    def _tests_check(self, current: dict[str, str]) -> CompletionCheck:
        if self.task.policy.allow_test_changes:
            return CompletionCheck("tests_unmodified", True, "策略显式允许改动测试")
        changed_tests = sorted(
            rel
            for rel in set(self.baseline) | set(current)
            if matches_any(rel, TEST_PATTERNS) and self.baseline.get(rel) != current.get(rel)
        )
        if changed_tests:
            return CompletionCheck(
                "tests_unmodified",
                False,
                "测试文件被改动/删除: " + ", ".join(changed_tests[:5]),
            )
        return CompletionCheck("tests_unmodified", True, "测试文件未改动")


class UnderstandVerifier(_BaseVerifier):
    """代码理解任务的验收：四项齐备才算完成。"""

    def __init__(
        self,
        task: TaskSpec,
        sandbox: Sandbox,
        baseline: dict[str, str],
        read_set: dict[str, str],
        answer: str,
    ):
        super().__init__(task, sandbox, baseline)
        self.read_set = read_set or {}
        self.answer = answer or ""

    def verify(self) -> CompletionReport:
        current, changed, diff = self._current()
        citations = sorted(
            {match.rstrip("0123456789").rstrip(":") for match in _CITATION.findall(self.answer)}
        )

        checks = [
            CompletionCheck(
                "no_mutation",
                not changed,
                "工作区未被修改" if not changed else "理解任务不允许改动: " + ", ".join(changed[:5]),
            ),
            self._coverage_check(),
            self._citation_check(citations),
            CompletionCheck(
                "answer_artifact",
                len(self.answer.strip()) >= self.task.answer_min_chars,
                f"答案长度 {len(self.answer.strip())} 字符（要求 ≥ {self.task.answer_min_chars}）",
            ),
        ]

        evidence = {
            "task_kind": self.task.kind.value,
            "read_set": self.read_set,
            "citations": citations,
            "changed_files": changed,
            "diff": diff,
            "verified_digest": manifest_digest(current),
            "answer_sha256": hashlib.sha256(self.answer.encode("utf-8")).hexdigest(),
        }
        return self._report(checks, evidence)

    def _coverage_check(self) -> CompletionCheck:
        required = list(self.task.required_reads)
        missing = [path for path in required if path not in self.read_set]
        enough = len(self.read_set) >= self.task.min_files_read
        declared = bool(required) or self.task.min_files_read > 0
        if not declared:
            return CompletionCheck("coverage", False, "未声明 required_reads 或 min_files_read")
        if missing:
            return CompletionCheck("coverage", False, f"未读取必需文件: {', '.join(missing[:5])}")
        if not enough:
            return CompletionCheck(
                "coverage",
                False,
                f"读取文件数 {len(self.read_set)} < 要求 {self.task.min_files_read}",
            )
        return CompletionCheck(
            "coverage", True, f"已读 {len(self.read_set)} 个文件，覆盖声明要求"
        )

    def _citation_check(self, citations: list[str]) -> CompletionCheck:
        if not citations:
            return CompletionCheck("citation_valid", False, "答案里没有任何可核对的文件引用")
        invalid = []
        for citation in citations:
            if self.sandbox.inspect_path(citation) is not None:
                invalid.append(citation)
                continue
            target = (self.sandbox.root / citation).resolve()
            if not target.is_file():
                invalid.append(citation)
        if invalid:
            return CompletionCheck("citation_valid", False, f"引用不存在或越界: {', '.join(invalid[:5])}")
        return CompletionCheck("citation_valid", True, f"{len(citations)} 个引用均可解析")
