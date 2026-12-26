"""Checkpoint：原子、单调、可回退，恢复后不重复已完成写入。"""

from __future__ import annotations

import json
from pathlib import Path

from harness.checkpoint import CheckpointStore


def _payload(step: int, effects: int = 0) -> dict:
    return {
        "step": step,
        "state": {
            "run_id": "c-001",
            "status": "running",
            "effects": [{"effect_id": f"write:{i}"} for i in range(effects)],
        },
    }


def test_save_then_recover_clean(tmp_path: Path):
    store = CheckpointStore(tmp_path)
    assert store.save("c-001", 2, _payload(2, effects=1)) is not None

    record, report = store.recover("c-001")
    assert record is not None and record.seq == 2 and record.step == 2
    assert report.status == "clean"
    assert report.source == "primary"
    assert len(record.payload["state"]["effects"]) == 1


def test_older_seq_is_ignored(tmp_path: Path):
    store = CheckpointStore(tmp_path)
    store.save("c-001", 3, _payload(3))
    assert store.save("c-001", 2, _payload(2)) is None
    record, _ = store.recover("c-001")
    assert record is not None and record.seq == 3


def test_corrupt_primary_falls_back_to_backup(tmp_path: Path):
    store = CheckpointStore(tmp_path)
    store.save("c-001", 1, _payload(1))
    store.save("c-001", 2, _payload(2))

    primary = store.path("c-001")
    primary.write_text("{ not json", encoding="utf-8")

    record, report = store.recover("c-001")
    assert report.status == "recovered_from_backup"
    assert report.source == "backup"
    assert record is not None and record.seq == 1


def test_corrupt_primary_without_backup_is_unrecoverable(tmp_path: Path):
    store = CheckpointStore(tmp_path)
    store.save("c-001", 1, _payload(1))
    store.path("c-001").write_text("{}", encoding="utf-8")

    record, report = store.recover("c-001")
    assert record is None
    assert report.status == "unrecoverable"


def test_tampered_payload_is_detected(tmp_path: Path):
    store = CheckpointStore(tmp_path)
    store.save("c-001", 2, _payload(2))
    path = store.path("c-001")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["payload"]["step"] = 99
    path.write_text(json.dumps(data), encoding="utf-8")

    _, report = store.recover("c-001")
    assert report.status == "unrecoverable"


def test_missing_checkpoint_is_reported(tmp_path: Path):
    record, report = CheckpointStore(tmp_path).recover("nope")
    assert record is None
    assert report.status == "missing"


def test_effects_survive_into_payload(make_task, tmp_path: Path):
    """检查点里必须带副作用台账，恢复后才知道哪些写入已完成。"""
    from harness.state_store import StateStore

    store = StateStore(tmp_path / "state.json")
    store.init(make_task(run_id="c-001"))
    store.record_effect("write:abc", "call-001", "sig")

    checkpoints = CheckpointStore(tmp_path / "checkpoints")
    checkpoints.save("c-001", 1, {"step": 1, "state": store.to_dict()})

    record, _ = checkpoints.recover("c-001")
    assert record is not None
    assert record.payload["state"]["effects"][0]["effect_id"] == "write:abc"


def test_checkpoint_carries_plan_budget_and_pending(make_task, tmp_path: Path):
    """C1：安全步骤检查点包含 run、计划、预算与待执行动作。"""
    from harness.state_store import StateStore

    store = StateStore(tmp_path / "state.json")
    store.init(make_task(run_id="c-002"))
    store.set_plan(["读代码", "改实现"])
    store.bump("steps_used", 2)
    store.set_pending({"tool_call_id": "call-003", "kind": "write_file", "step": 2})

    checkpoints = CheckpointStore(tmp_path / "checkpoints")
    checkpoints.save("c-002", 1, {"step": 2, "state": store.to_dict()})

    record, _ = checkpoints.recover("c-002")
    assert record is not None
    state = record.payload["state"]
    assert state["run_id"] == "c-002"
    assert state["plan"] == ["读代码", "改实现"]
    assert state["budget"]["steps_used"] == 2
    assert state["pending"]["tool_call_id"] == "call-003"
