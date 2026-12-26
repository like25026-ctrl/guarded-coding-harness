"""StateStore：完成或中断后都能读回完整业务状态。"""

from __future__ import annotations

import json
from pathlib import Path

from harness.models import Decision, RiskLevel, StepRecord, ToolVerdict
from harness.state_store import StateStore


def _verdict() -> ToolVerdict:
    return ToolVerdict(
        tool_call_id="call-002",
        decision=Decision.REQUIRE_APPROVAL,
        risk=RiskLevel.HIGH,
        checks=(),
        reason="改测试需要审批",
    )


def test_roundtrip_keeps_full_business_state(make_task, tmp_path: Path):
    task = make_task(run_id="state-001")
    path = tmp_path / "state" / "state_state-001.json"
    store = StateStore(path)
    store.init(task)
    store.set_plan(["读 calc.py", "修 add", "跑测试"])
    store.set_baseline({"calc.py": "sha-old"})
    store.record_step(StepRecord(0, "read_file", "calc.py", True, "ok", "call-000", "allow"))
    store.add_observation("[read_file] ok")
    store.add_evidence("verify_exit_code", 0)
    store.record_approval(_verdict(), granted=True)
    store.record_effect("write:abc", "call-002", "sig-2")
    store.bump("steps_used", 3)
    store.stop("completed", status="success")
    store.save()

    reloaded = StateStore(path).load()
    assert reloaded.status == "success"
    assert reloaded.stop_reason == "completed"
    assert reloaded.plan == ["读 calc.py", "修 add", "跑测试"]
    assert reloaded.steps[0]["tool_call_id"] == "call-000"
    assert reloaded.observations == ["[read_file] ok"]
    assert reloaded.evidence["verify_exit_code"] == 0
    assert reloaded.budget["steps_used"] == 3
    assert reloaded.budget["approvals_granted"] == 1
    assert reloaded.approvals[0]["granted"] is True
    assert reloaded.effects[0]["effect_id"] == "write:abc"
    assert reloaded.baseline == {"calc.py": "sha-old"}


def test_effect_ledger_is_idempotent(make_task, tmp_path: Path):
    store = StateStore(tmp_path / "state.json")
    store.init(make_task())
    assert not store.has_effect("write:abc")
    store.record_effect("write:abc", "call-1", "sig")
    store.record_effect("write:abc", "call-1", "sig")
    assert store.has_effect("write:abc")
    assert len(store.effects) == 1


def test_save_is_atomic_and_valid_json(make_task, tmp_path: Path):
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.init(make_task())
    store.bump("denials", 2)
    store.save()
    assert not path.with_name(path.name + ".tmp").exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["budget"]["denials"] == 2


def test_restore_from_checkpoint_payload(make_task, tmp_path: Path):
    store = StateStore(tmp_path / "state.json")
    store.init(make_task())
    payload = store.to_dict()
    payload["budget"]["steps_used"] = 5
    payload["stop_reason"] = "crashed"

    restored = StateStore(tmp_path / "other.json").restore(payload)
    assert restored.budget["steps_used"] == 5
    assert restored.stop_reason == "crashed"


def test_pending_action_and_digest_are_persisted(make_task, tmp_path: Path):
    """C1：待执行/待审批动作与工作区指纹必须能落盘并读回。"""
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.init(make_task())
    store.set_pending({"tool_call_id": "call-003", "kind": "write_file", "step": 2})
    store.set_state_digest("digest-abc")
    store.save()

    reloaded = StateStore(path).load()
    assert reloaded.pending["tool_call_id"] == "call-003"
    assert reloaded.state_digest == "digest-abc"

    reopened = StateStore(path)
    reopened.load()
    reopened.set_pending(None)
    reopened.save()
    assert StateStore(path).load().pending is None


def test_approvals_can_be_invalidated(make_task, tmp_path: Path):
    """C4：工作区漂移后旧审批必须可标记失效。"""
    store = StateStore(tmp_path / "state.json")
    store.init(make_task())
    store.record_approval(_verdict(), granted=True)
    store.invalidate_approvals()
    store.save()

    approvals = StateStore(tmp_path / "state.json").load().approvals
    assert approvals[0]["granted"] is True
    assert approvals[0]["invalidated"] is True
