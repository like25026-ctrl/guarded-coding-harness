"""闸门四：审计日志。

只追加（append-only），每条记录用哈希链串起来：改动任何一条，后续校验必失败。
每条记录都带 run_id 与 tool_call_id，可按二者之一还原完整决策链。

本轮加固（A5–A7）：
- 坏行不再抛裸异常：`verify()` 返回结构化失败，`append()` 直接拒绝（fail-closed）；
- 写失败可降级：标记 `degraded`，由 Harness 决定停止并保留 summary；
- 写入前统一脱敏：密钥模式打码、workspace 绝对路径替换为 `<workspace>`、超长截断。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

GENESIS_HASH = "0" * 64
MAX_FIELD_CHARS = 300

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"ghp_[A-Za-z0-9]{8,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{8,}"),
    re.compile(r"(?i)(?:api[_-]?key|token|secret|password)\s*[=:]\s*[^\s,;]+"),
)


class AuditError(RuntimeError):
    """审计文件损坏或不可写：宁可拒绝执行，也不留不可信的账。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _canonical(record: dict) -> str:
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _record_hash(prev_hash: str, record: dict) -> str:
    return hashlib.sha256((prev_hash + _canonical(record)).encode("utf-8")).hexdigest()


def redact(value, workspace: Path | None = None, depth: int = 0):
    """递归脱敏：密钥打码、路径占位、超长截断。"""
    if depth > 6:
        return "<deep>"
    if isinstance(value, str):
        text = value
        if workspace is not None:
            text = text.replace(str(workspace), "<workspace>")
        for pattern in _SECRET_PATTERNS:
            text = pattern.sub("***", text)
        if len(text) > MAX_FIELD_CHARS:
            text = text[:MAX_FIELD_CHARS] + "…"
        return text
    if isinstance(value, dict):
        return {key: redact(item, workspace, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item, workspace, depth + 1) for item in value]
    return value


@dataclass(frozen=True)
class AuditVerification:
    ok: bool
    records: int
    broken_seq: int | None = None
    reason: str = ""


class AuditLog:
    """JSONL 审计日志，一行一个事件。"""

    def __init__(self, path: Path | str, workspace: Path | None = None):
        self.path = Path(path)
        self.workspace = Path(workspace) if workspace is not None else None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0
        self._prev_hash = GENESIS_HASH
        self._loaded = False
        self._broken_at: int | None = None
        self.degraded = False
        self.last_error = ""

    # ------------------------------------------------------------------ 内部
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            self.path.touch()
            return
        for index, line in enumerate(
            self.path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
        ):
            if not line.strip() or self._broken_at is not None:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                self._broken_at = index
                continue
            self._seq = int(record.get("seq", self._seq))
            self._prev_hash = str(record.get("hash", self._prev_hash))

    @property
    def is_broken(self) -> bool:
        self._ensure_loaded()
        return self._broken_at is not None

    @property
    def head_hash(self) -> str:
        self._ensure_loaded()
        return self._prev_hash

    # ------------------------------------------------------------------ 写入
    def append(self, run_id: str, event: str, tool_call_id: str | None = None, **fields) -> dict | None:
        self._ensure_loaded()
        if self._broken_at is not None:
            raise AuditError(
                f"审计文件第 {self._broken_at} 行已损坏，拒绝继续写入（fail-closed）"
            )
        self._seq += 1
        record = {
            "seq": self._seq,
            "ts": _now(),
            "run_id": run_id,
            "tool_call_id": tool_call_id,
            "event": event,
            "prev_hash": self._prev_hash,
            "payload": redact(fields, self.workspace),
        }
        record["hash"] = _record_hash(self._prev_hash, record)
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            self.degraded = True
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None
        self._prev_hash = record["hash"]
        return record

    # ------------------------------------------------------------------ 读取
    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        records: list[dict] = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                break
        return records

    def trace(self, run_id: str, tool_call_id: str | None = None) -> list[dict]:
        """按 run_id（可选再按 tool_call_id）还原决策链。"""
        result = []
        for record in self.read():
            if record.get("run_id") != run_id:
                continue
            if tool_call_id is not None and record.get("tool_call_id") != tool_call_id:
                continue
            result.append(record)
        return result

    def verify(self) -> AuditVerification:
        """重算整条哈希链；坏行与哈希断裂都以结构化结果返回。"""
        self._ensure_loaded()
        records = self.read()
        if self._broken_at is not None:
            return AuditVerification(
                False, len(records), self._broken_at, f"第 {self._broken_at} 行无法解析（疑似篡改/截断）"
            )

        prev_hash = GENESIS_HASH
        expected_seq = 1
        for record in records:
            seq = int(record.get("seq", -1))
            if seq != expected_seq:
                return AuditVerification(False, len(records), seq, f"序号不连续，期望 {expected_seq}")
            if record.get("prev_hash") != prev_hash:
                return AuditVerification(False, len(records), seq, "prev_hash 与上一条不一致")
            body = {key: value for key, value in record.items() if key != "hash"}
            if record.get("hash") != _record_hash(prev_hash, body):
                return AuditVerification(False, len(records), seq, "记录内容被篡改")
            prev_hash = record["hash"]
            expected_seq += 1
        return AuditVerification(True, len(records), None, "哈希链完整")
