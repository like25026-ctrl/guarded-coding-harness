"""业务状态仓库：Run、计划、步骤、证据、预算、审批、停止原因、副作用台账。

与 checkpoint 的分工：
- state_store 保存"业务全量状态"，回答"这个 run 现在处于什么状态"；
- checkpoint 保存"可恢复的安全点"，回答"从哪一步继续、哪些副作用已完成"。
两者都原子落盘，且状态里包含 effects，恢复后不会重复执行已完成的写入。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import StepRecord, TaskSpec, ToolVerdict


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


EMPTY_BUDGET = {
    "steps_used": 0,
    "denials": 0,
    "consecutive_failures": 0,
    "approvals_granted": 0,
    "approvals_denied": 0,
}


@dataclass
class StateSnapshot:
    """一次运行业务状态的完整快照（可直接 JSON 序列化）。"""

    run_id: str
    goal: str = ""
    task_kind: str = ""
    status: str = "running"
    stop_reason: str | None = None
    plan: list[str] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    budget: dict[str, int] = field(default_factory=lambda: dict(EMPTY_BUDGET))
    approvals: list[dict] = field(default_factory=list)
    effects: list[dict] = field(default_factory=list)
    read_set: dict[str, str] = field(default_factory=dict)
    answer: str = ""
    baseline: dict[str, str] = field(default_factory=dict)
    manifest: dict[str, str] = field(default_factory=dict)
    pending: dict | None = None
    state_digest: str = ""
    started_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "StateSnapshot":
        budget = dict(EMPTY_BUDGET)
        budget.update(data.get("budget") or {})
        return cls(
            run_id=str(data.get("run_id", "")),
            goal=str(data.get("goal", "")),
            task_kind=str(data.get("task_kind", "")),
            status=str(data.get("status", "running")),
            stop_reason=data.get("stop_reason"),
            plan=list(data.get("plan") or []),
            steps=list(data.get("steps") or []),
            observations=list(data.get("observations") or []),
            evidence=dict(data.get("evidence") or {}),
            budget=budget,
            approvals=list(data.get("approvals") or []),
            effects=list(data.get("effects") or []),
            read_set=dict(data.get("read_set") or {}),
            answer=str(data.get("answer", "")),
            baseline=dict(data.get("baseline") or {}),
            manifest=dict(data.get("manifest") or {}),
            pending=data.get("pending"),
            state_digest=str(data.get("state_digest", "")),
            started_at=str(data.get("started_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


class StateStore:
    """状态的唯一写入口，同时充当 Gate 的幂等台账（EffectLedger）。"""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._snapshot = StateSnapshot(run_id="")

    # ------------------------------------------------------------------ 生命周期
    def init(self, task: TaskSpec) -> StateSnapshot:
        now = _now()
        self._snapshot = StateSnapshot(
            run_id=task.run_id,
            goal=task.goal,
            task_kind=task.kind.value,
            status="running",
            budget=dict(EMPTY_BUDGET),
            started_at=now,
            updated_at=now,
        )
        self.save()
        return self.snapshot()

    def load(self) -> StateSnapshot:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self._snapshot = StateSnapshot.from_dict(data)
        return self.snapshot()

    def restore(self, payload: dict) -> StateSnapshot:
        """用检查点里的状态覆盖内存态（恢复入口）。"""
        self._snapshot = StateSnapshot.from_dict(payload)
        self._snapshot.updated_at = _now()
        return self.snapshot()

    def save(self) -> Path:
        self._snapshot.updated_at = _now()
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(self._snapshot.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        with tmp.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)
        return self.path

    # ------------------------------------------------------------------ 读
    def snapshot(self) -> StateSnapshot:
        return StateSnapshot.from_dict(self._snapshot.to_dict())

    def to_dict(self) -> dict:
        return self._snapshot.to_dict()

    @property
    def budget(self) -> dict[str, int]:
        return dict(self._snapshot.budget)

    @property
    def observations(self) -> list[str]:
        return list(self._snapshot.observations)

    @property
    def baseline(self) -> dict[str, str]:
        return dict(self._snapshot.baseline)

    @property
    def manifest(self) -> dict[str, str]:
        return dict(self._snapshot.manifest)

    @property
    def effects(self) -> list[dict]:
        return list(self._snapshot.effects)

    @property
    def pending(self) -> dict | None:
        return dict(self._snapshot.pending) if self._snapshot.pending else None

    @property
    def state_digest(self) -> str:
        return self._snapshot.state_digest

    @property
    def read_set(self) -> dict[str, str]:
        return dict(self._snapshot.read_set)

    @property
    def answer(self) -> str:
        return self._snapshot.answer

    # ------------------------------------------------------------------ 写
    def add_read(self, path: str, digest: str) -> None:
        self._snapshot.read_set[path] = digest

    def set_answer(self, answer: str) -> None:
        self._snapshot.answer = answer

    def set_pending(self, pending: dict | None) -> None:
        """写前日志：记录"正在执行、结果尚未落盘"的动作。"""
        self._snapshot.pending = dict(pending) if pending else None

    def set_state_digest(self, digest: str) -> None:
        self._snapshot.state_digest = digest

    def set_plan(self, plan: list[str]) -> None:
        self._snapshot.plan = list(plan)

    def set_baseline(self, baseline: dict[str, str]) -> None:
        self._snapshot.baseline = dict(baseline)

    def set_manifest(self, manifest: dict[str, str]) -> None:
        self._snapshot.manifest = dict(manifest)

    def add_observation(self, observation: str) -> None:
        self._snapshot.observations.append(observation)

    def record_step(self, record: StepRecord) -> None:
        self._snapshot.steps.append(record.to_dict())

    def add_evidence(self, name: str, value: Any) -> None:
        self._snapshot.evidence[name] = value

    def record_approval(self, verdict: ToolVerdict, granted: bool) -> None:
        self._snapshot.approvals.append(
            {
                "tool_call_id": verdict.tool_call_id,
                "risk": verdict.risk.value,
                "granted": granted,
                "reason": verdict.reason,
                "at": _now(),
            }
        )
        key = "approvals_granted" if granted else "approvals_denied"
        self._snapshot.budget[key] = self._snapshot.budget.get(key, 0) + 1

    def bump(self, field: str, delta: int = 1) -> int:
        value = int(self._snapshot.budget.get(field, 0)) + delta
        self._snapshot.budget[field] = value
        return value

    def reset_failures(self) -> None:
        self._snapshot.budget["consecutive_failures"] = 0

    def invalidate_approvals(self) -> None:
        """工作区已变化时，旧审批一律失效。"""
        for item in self._snapshot.approvals:
            item["invalidated"] = True

    def stop(self, reason: str, status: str = "stopped") -> None:
        self._snapshot.stop_reason = reason
        self._snapshot.status = status

    # ------------------------------------------------------------------ 幂等台账
    def has_effect(self, effect_id: str) -> bool:
        """只有成功的副作用才算"已应用"。"""
        return any(
            item.get("effect_id") == effect_id and item.get("ok", True)
            for item in self._snapshot.effects
        )

    def has_failed_attempt(self, effect_id: str) -> bool:
        """失败但可能已产生副作用的尝试，重放前需要审批。"""
        return any(
            item.get("effect_id") == effect_id and not item.get("ok", True)
            for item in self._snapshot.effects
        )

    def record_effect(
        self, effect_id: str, tool_call_id: str, signature: str, ok: bool = True
    ) -> None:
        if any(item.get("effect_id") == effect_id for item in self._snapshot.effects):
            return
        self._snapshot.effects.append(
            {
                "effect_id": effect_id,
                "tool_call_id": tool_call_id,
                "signature": signature,
                "ok": ok,
                "at": _now(),
            }
        )
