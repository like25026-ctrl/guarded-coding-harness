"""Audit：append-only 哈希链，可按 run_id / tool_call_id 还原决策链。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from harness.audit import AuditError, AuditLog


def _seed(path: Path) -> AuditLog:
    log = AuditLog(path)
    log.append("run-a", "call_received", tool_call_id="call-000", tool="write_file")
    log.append("run-a", "call_check", tool_call_id="call-000", decision="allow")
    log.append("run-a", "exec", tool_call_id="call-000", tool="write_file")
    log.append("run-a", "result", tool_call_id="call-000", ok=True)
    log.append("run-a", "deny", tool_call_id="call-001", reason="越界")
    log.append("run-b", "call_received", tool_call_id="call-000", tool="read_file")
    return log


def test_hash_chain_is_valid(tmp_path: Path):
    log = _seed(tmp_path / "audit.jsonl")
    verification = log.verify()
    assert verification.ok, verification.reason
    assert verification.records == 6


def test_tampered_record_is_located(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    _seed(path)

    lines = path.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[2])
    record["payload"]["tool"] = "run_command"  # 改内容，不重算 hash
    lines[2] = json.dumps(record, ensure_ascii=False)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    verification = AuditLog(path).verify()
    assert not verification.ok
    assert verification.broken_seq == 3
    assert "篡改" in verification.reason


def test_trace_by_tool_call_id(tmp_path: Path):
    log = _seed(tmp_path / "audit.jsonl")
    chain = log.trace("run-a", "call-000")
    assert [item["event"] for item in chain] == ["call_received", "call_check", "exec", "result"]


def test_trace_scoped_by_run_id(tmp_path: Path):
    log = _seed(tmp_path / "audit.jsonl")
    assert len(log.trace("run-a")) == 5
    assert len(log.trace("run-b")) == 1
    assert log.trace("run-c") == []


def test_append_after_reload_keeps_chain(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    first = _seed(path)
    tail = first.read()[-1]["hash"]

    second = AuditLog(path)
    record = second.append("run-b", "run_end", tool_call_id=None, state="success")
    assert record["prev_hash"] == tail
    assert second.verify().ok


# --------------------------------------------------------------------------- A5：坏行不再抛裸异常
def test_broken_tail_is_reported_not_raised(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    log = _seed(path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"seq": 7, "broken": \n')

    reloaded = AuditLog(path)
    verification = reloaded.verify()
    assert not verification.ok
    assert verification.broken_seq == 7
    assert "无法解析" in verification.reason


def test_append_refuses_after_corruption(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    _seed(path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not-json\n")

    with pytest.raises(AuditError):
        AuditLog(path).append("run-a", "call_check")


# --------------------------------------------------------------------------- A7：脱敏
def test_audit_redacts_secrets_and_workspace(tmp_path: Path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    log = AuditLog(tmp_path / "audit.jsonl", workspace)
    log.append(
        "run-a",
        "call_check",
        goal=f"读取 {workspace}/calc.py，使用 sk-ABCDEFGH12345678",
        command=["python3", "-c", "token=abcd1234"],
    )

    payload = log.read()[-1]["payload"]
    assert "sk-" not in payload["goal"]
    assert "<workspace>" in payload["goal"]
    assert "abcd1234" not in payload["command"][2]
    assert "calc.py" in payload["goal"]


# --------------------------------------------------------------------------- A6：写失败降级
def test_append_io_failure_marks_degraded(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    log = _seed(path)
    os.chmod(path, 0o444)
    try:
        assert log.append("run-a", "call_check") is None
        assert log.degraded
        assert "PermissionError" in log.last_error
    finally:
        os.chmod(path, 0o644)


def test_head_hash_tracks_last_record(tmp_path: Path):
    log = _seed(tmp_path / "audit.jsonl")
    assert log.head_hash == log.read()[-1]["hash"]
