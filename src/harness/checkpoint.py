"""闸门三：状态检查点。

三条不变量：
1. 原子写：先写临时文件再 os.replace，进程被杀不会留下半个 JSON；
2. 单调递增：序号比现有小的写入被丢弃，防止旧状态覆盖新状态；
3. 可回退：每次保存前把上一份有效文件备份为 .bak，主文件损坏时能恢复。

检查点只允许在"安全步骤边界"（一次 Tool Call 已落定、无 pending）写入，
payload 里包含 state（含 effects 台账），因此新进程 resume 后不会重复已完成写入。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


class CheckpointError(RuntimeError):
    """检查点文件损坏或不可读。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(value: dict) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _digest(body: dict) -> str:
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CheckpointRecord:
    """一份可恢复的安全点。

    `seq` 是逻辑步号（对外语义，崩溃时等于当时的步号）；
    `revision` 是文件写序，用于单调性判定（同一 step 的写前/写后两次保存）。
    """

    run_id: str
    seq: int
    written_at: str
    payload: dict = field(default_factory=dict)
    checksum: str = ""
    revision: int = 0

    @property
    def step(self) -> int:
        return int(self.payload.get("step", self.seq))

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "revision": self.revision,
            "written_at": self.written_at,
            "payload": self.payload,
            "checksum": self.checksum,
        }


@dataclass(frozen=True)
class RecoveryReport:
    """恢复过程的证据，写入 artifacts/checkpoint_recovery_<run_id>.json。"""

    run_id: str
    seq: int
    status: str  # clean | recovered_from_backup | missing | unrecoverable
    source: str  # primary | backup | none
    note: str
    recovered_at: str = ""

    @property
    def recovered(self) -> bool:
        return self.status in {"clean", "recovered_from_backup"} and self.seq > 0

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "status": self.status,
            "source": self.source,
            "note": self.note,
            "recovered_at": self.recovered_at or _now(),
        }

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        return path


class CheckpointStore:
    def __init__(self, directory: Path | str):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ 路径
    def path(self, run_id: str) -> Path:
        return self.directory / f"checkpoint_{run_id}.json"

    def backup_path(self, run_id: str) -> Path:
        return self.directory / f"checkpoint_{run_id}.json.bak"

    # ------------------------------------------------------------------ 读写
    def load(self, run_id: str, source: str = "primary") -> CheckpointRecord | None:
        target = self.path(run_id) if source == "primary" else self.backup_path(run_id)
        if not target.exists():
            return None
        try:
            record = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CheckpointError(f"{target.name} 不是合法 JSON: {exc}") from exc
        if not isinstance(record, dict) or "checksum" not in record:
            raise CheckpointError(f"{target.name} 缺少 checksum 字段")
        body = {key: value for key, value in record.items() if key != "checksum"}
        if _digest(body) != record["checksum"]:
            raise CheckpointError(f"{target.name} 校验和不匹配")
        return CheckpointRecord(
            run_id=str(record.get("run_id", run_id)),
            seq=int(record.get("seq", 0)),
            written_at=str(record.get("written_at", "")),
            payload=dict(record.get("payload") or {}),
            checksum=str(record["checksum"]),
            revision=int(record.get("revision", record.get("seq", 0))),
        )

    def save(
        self, run_id: str, seq: int, payload: dict, revision: int | None = None
    ) -> Path | None:
        """保存检查点；revision 不新于现有记录则丢弃并返回 None。"""
        if revision is None:
            revision = seq
        current = None
        try:
            current = self.load(run_id)
        except CheckpointError:
            current = None
        if current is not None and current.revision >= revision:
            return None

        body = {
            "run_id": run_id,
            "seq": seq,
            "revision": revision,
            "written_at": _now(),
            "payload": payload,
        }
        record = {**body, "checksum": _digest(body)}

        target = self.path(run_id)
        if current is not None:
            shutil.copy2(target, self.backup_path(run_id))

        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        with tmp.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        return target

    def recover(self, run_id: str) -> tuple[CheckpointRecord | None, RecoveryReport]:
        """读取最新检查点；主文件损坏时回退到备份，并给出证据。"""
        try:
            record = self.load(run_id)
        except CheckpointError as exc:
            try:
                backup = self.load(run_id, source="backup")
            except CheckpointError as backup_exc:
                return None, RecoveryReport(
                    run_id=run_id,
                    seq=0,
                    status="unrecoverable",
                    source="none",
                    note=f"主文件损坏（{exc}），备份亦损坏（{backup_exc}）",
                )
            if backup is None:
                return None, RecoveryReport(
                    run_id=run_id,
                    seq=0,
                    status="unrecoverable",
                    source="none",
                    note=f"主文件损坏（{exc}），且无备份",
                )
            return backup, RecoveryReport(
                run_id=run_id,
                seq=backup.seq,
                status="recovered_from_backup",
                source="backup",
                note=f"主文件损坏（{exc}），已回退到备份",
            )

        if record is None:
            return None, RecoveryReport(
                run_id=run_id, seq=0, status="missing", source="none", note="没有可用的检查点"
            )
        return record, RecoveryReport(
            run_id=run_id,
            seq=record.seq,
            status="clean",
            source="primary",
            note="主文件校验通过",
        )
