"""Harness：模型、工具、Gate、Sandbox、State、Checkpoint、Audit、完成判定的唯一装配点。

对外只有一条运行入口：

    Harness(task, model, artifacts_dir=..., approver=...).run(resume=False)

业务规则只存在于各闸门内部：Harness 负责编排顺序与终态，
不在 handler 里写任何策略判断。

固定顺序（不可跳过）：
    admit → [ model.propose → gate.invoke → sandbox.execute ] × N
          → audit / checkpoint / state 每一步都落盘
          → completion（外部验收）→ summary
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .adapters.backend import AgentBackend, BackendError
from .audit import AuditLog
from .checkpoint import CheckpointStore
from .completion import (
    CompletionCheck,
    CompletionReport,
    CompletionVerifier,
    UnderstandVerifier,
    diff_manifest,
    manifest_digest,
    workspace_manifest,
)
from .gate import AdmissionGate, ToolGate
from .models import (
    ActionKind,
    CallOutcome,
    Decision,
    GateDecision,
    RunState,
    RunSummary,
    StepRecord,
    TaskKind,
    TaskSpec,
    ToolCall,
    ToolVerdict,
)
from .sandbox import Sandbox
from .state_store import StateStore

Approver = Callable[[ToolVerdict], bool]


class RunLockedError(RuntimeError):
    """同一 run 或同一工作区已有进程在跑：拒绝并发，避免状态撕裂。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def deny_all(verdict: ToolVerdict) -> bool:
    """默认审批策略：不批。需要放行时必须显式注入 approver。"""
    return False


class Harness:
    def __init__(
        self,
        task: TaskSpec,
        model: AgentBackend,
        artifacts_dir: Path | str = "artifacts",
        approver: Approver | None = None,
        sandbox: Sandbox | None = None,
        ack_unknown: bool = False,
        install_signals: bool = True,
    ):
        self.task = task
        self.model = model
        self.approver = approver or deny_all
        self.ack_unknown = ack_unknown
        self.install_signals = install_signals
        self._stop_requested = False
        self._stop_reason = "terminated"
        self._locks: list[Path] = []
        self.artifacts = Path(artifacts_dir)
        self.artifacts.mkdir(parents=True, exist_ok=True)

        policy = task.policy
        self.sandbox = sandbox or Sandbox(
            task.workspace, policy, read_only=task.kind is TaskKind.UNDERSTAND
        )
        self.state = StateStore(self.artifacts / "state" / f"state_{task.run_id}.json")
        self.audit = AuditLog(self.artifacts / f"audit_{task.run_id}.jsonl", task.workspace)
        self.checkpoints = CheckpointStore(self.artifacts / "checkpoints")

        self.gate = AdmissionGate(policy)
        self.tool_gate = ToolGate(policy, self.sandbox, self.state, kind=task.kind)
        self._revision = 0

    # ------------------------------------------------------------------ 入口
    def run(self, resume: bool = False) -> RunSummary:
        """唯一运行入口：先拿锁，再跑主循环，任何退出路径都释放锁。"""
        self._acquire_locks()
        previous = None
        if self.install_signals:
            previous = signal.signal(signal.SIGTERM, self._on_signal)
        try:
            return self._run(resume)
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)
            self._release_locks()

    def request_stop(self, reason: str = "terminated") -> None:
        """协作式停止：信号处理器只置位，由主循环在安全边界收尾。"""
        self._stop_requested = True
        self._stop_reason = reason

    def _on_signal(self, signum, frame) -> None:  # noqa: ANN001
        self.request_stop("terminated")

    def _acquire_locks(self) -> None:
        workspace_key = hashlib.sha256(str(self.task.workspace).encode("utf-8")).hexdigest()[:16]
        for name in (
            f"run_{self.task.run_id}.lock",
            f"workspace_{workspace_key}.lock",
        ):
            path = self.artifacts / "locks" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError as exc:
                self._release_locks()
                raise RunLockedError(f"已有进程持有锁: {path}") from exc
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            self._locks.append(path)

    def _release_locks(self) -> None:
        for path in self._locks:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        self._locks = []

    def _run(self, resume: bool = False) -> RunSummary:
        started = _now()
        run_id = self.task.run_id
        self.audit.append(
            run_id,
            "run_start",
            goal=self.task.goal,
            workspace=str(self.task.workspace),
            resume=resume,
            policy_fingerprint=self.task.policy.fingerprint(),
            verify_command=list(self.task.verify_command or ()),
            plan=list(self.task.plan),
        )

        step = 0
        recovered = False
        record = None
        if resume:
            record, report = self.checkpoints.recover(run_id)
            report.write(self.artifacts / f"checkpoint_recovery_{run_id}.json")
            self.audit.append(
                run_id, "resume", status=report.status, seq=report.seq, source=report.source
            )
        if resume and record is not None and record.payload.get("state"):
            self.state.restore(record.payload["state"])
            step = record.step
            self._revision = record.revision
            recovered = step > 0
            self.audit.append(
                run_id,
                "resume_state",
                step=step,
                effects=len(self.state.effects),
                observations=len(self.state.observations),
            )
        else:
            self.state.init(self.task)

        if not self.state.snapshot().plan and self.task.plan:
            self.state.set_plan(list(self.task.plan))
            self.state.save()

        if self.audit.degraded:
            return self._finalize(
                RunState.REVIEW_REQUIRED,
                step,
                GateDecision(True, ()),
                None,
                False,
                started,
                "audit_unavailable",
                self.audit.last_error,
            )

        decision = self.gate.admit(self.task)
        self.audit.append(
            run_id,
            "task_gate",
            allowed=decision.allowed,
            failed=[check.name for check in decision.checks if not check.passed],
            policy_fingerprint=self.task.policy.fingerprint(),
        )
        if not decision.allowed:
            return self._finalize(
                RunState.REJECTED, step, decision, None, recovered, started, "rejected_by_gate"
            )

        baseline = self.state.baseline or workspace_manifest(self.task.workspace)
        self.state.set_baseline(baseline)
        self.sandbox.written = []

        # 恢复对账：先处理"执行了但结果未落盘"的动作，再按清单比对工作区漂移
        reconciled_applied = False
        pending_path: str | None = None
        skip_drift = False
        if resume:
            pending = self.state.pending
            if pending is not None:
                reconciled = self._reconcile_pending(pending)
                if reconciled == "unknown":
                    self.state.stop("unknown_result", status="needs_review")
                    return self._finalize(
                        RunState.REVIEW_REQUIRED,
                        step,
                        decision,
                        None,
                        recovered,
                        started,
                        "unknown_result",
                    )
                reconciled_applied = reconciled in ("applied", "not_started")
                pending_path = pending.get("path")
                skip_drift = reconciled == "acked"

            expected_manifest = self.state.manifest
            current_manifest = workspace_manifest(self.task.workspace)
            drift = {
                rel
                for rel in set(expected_manifest) | set(current_manifest)
                if expected_manifest.get(rel) != current_manifest.get(rel)
            }
            if reconciled_applied and pending_path:
                drift.discard(pending_path)
            if expected_manifest and drift and not skip_drift:
                self.audit.append(run_id, "drift", changed=sorted(drift)[:20])
                self.state.add_evidence("drift", {"changed": sorted(drift)[:50]})
                self.state.invalidate_approvals()
                self.state.stop("workspace_drift", status="needs_review")
                return self._finalize(
                    RunState.REVIEW_REQUIRED,
                    step,
                    decision,
                    None,
                    recovered,
                    started,
                    "workspace_drift",
                )

        observations = self.state.observations
        status: RunState | None = None
        stop_reason: str | None = None
        completion: CompletionReport | None = None
        error: str | None = None
        finish_failed = False

        try:
            while step < self.task.policy.max_steps:
                if self._stop_requested:
                    status, stop_reason = RunState.ABORTED, self._stop_reason
                    self.audit.append(run_id, "terminated", step=step, reason=self._stop_reason)
                    break

                try:
                    call = self.model.next_call(self.task.goal, list(observations), step)
                except BackendError as exc:
                    self.audit.append(run_id, "model_exhausted", step=step, error=str(exc)[:300])
                    status = RunState.VERIFICATION_FAILED if finish_failed else RunState.EXHAUSTED
                    stop_reason = "model_exhausted"
                    error = str(exc)[:300]
                    break

                self._save_point(step, self._pending_payload(call, step))
                outcome = self._dispatch(call)
                verdict = outcome.verdict
                observation = outcome.observation()
                observations.append(observation)
                self.state.add_observation(observation)
                for rel, digest in self.sandbox.reads.items():
                    self.state.add_read(rel, digest)

                denied = not verdict.allowed
                ok = outcome.result.ok if outcome.executed else verdict.allowed
                self.state.record_step(
                    StepRecord(
                        index=step,
                        action=call.kind.value,
                        target=call.target(),
                        ok=ok,
                        detail=observation,
                        tool_call_id=call.tool_call_id,
                        decision=verdict.decision.value,
                    )
                )
                step += 1
                self.state.bump("steps_used", 1)
                if denied:
                    self.state.bump("denials", 1)

                if self.audit.degraded:
                    status, stop_reason = RunState.REVIEW_REQUIRED, "audit_degraded"
                    self._save_point(step)
                    break

                if call.kind is ActionKind.FINISH and verdict.allowed:
                    self.state.set_answer(call.note)
                    completion = self._completion_current(self._verify(baseline))
                    self.audit.append(
                        run_id,
                        "completion",
                        tool_call_id=call.tool_call_id,
                        step=step,
                        passed=completion.passed,
                        failed=completion.failed,
                        evidence=completion.evidence,
                    )
                    self.state.add_evidence("completion", completion.to_dict())
                    if not completion.passed:
                        feedback = "完成判定未通过：" + completion.detail
                        observations.append(feedback)
                        self.state.add_observation(feedback)

                failed_this_step = False
                if denied:
                    failed_this_step = verdict.decision is Decision.DENY
                elif outcome.executed and not outcome.result.ok:
                    failed_this_step = True
                elif call.kind is ActionKind.FINISH:
                    failed_this_step = not completion.passed if completion else True
                    finish_failed = failed_this_step

                if failed_this_step:
                    self.state.bump("consecutive_failures", 1)
                else:
                    self.state.reset_failures()

                if completion is not None and completion.passed:
                    status, stop_reason = RunState.SUCCESS, "completed"
                    self._save_point(step)
                    break

                if self.state.budget["denials"] >= self.task.policy.max_denials:
                    status, stop_reason = RunState.ABORTED, "denied_budget"
                    self._save_point(step)
                    break
                if self.state.budget["consecutive_failures"] >= self.task.policy.max_consecutive_failures:
                    status, stop_reason = RunState.ABORTED, "consecutive_failures"
                    self._save_point(step)
                    break

                self._save_point(step)
            else:
                status = RunState.VERIFICATION_FAILED if finish_failed else RunState.EXHAUSTED
                stop_reason = stop_reason or (
                    "completion_failed" if finish_failed else "max_steps_exceeded"
                )
        except Exception as exc:  # 崩溃也要留下证据：检查点已在上一轮落盘
            status = RunState.CRASHED
            stop_reason = "crashed"
            error = f"{type(exc).__name__}: {exc}"
            self.audit.append(run_id, "crash", error=error[:500])

        if status is None:
            status = RunState.CRASHED
            stop_reason = stop_reason or "unknown"

        return self._finalize(
            status, step, decision, completion, recovered, started, stop_reason, error
        )

    # ------------------------------------------------------------------ 单次调用
    def _dispatch(self, call) -> CallOutcome:
        run_id = self.task.run_id
        outcome = self.tool_gate.invoke(call)
        verdict = outcome.verdict
        self.audit.append(
            run_id,
            "call_check",
            tool_call_id=call.tool_call_id,
            tool=call.kind.value,
            target=call.target(),
            decision=verdict.decision.value,
            risk=verdict.risk.value,
            reason=verdict.reason,
            checks=[
                {"name": check.name, "passed": check.passed, "detail": check.detail}
                for check in verdict.checks
            ],
        )

        if verdict.decision is Decision.REQUIRE_APPROVAL:
            granted = bool(self.approver(verdict))
            self.state.record_approval(verdict, granted)
            self.audit.append(
                run_id,
                "approval",
                tool_call_id=call.tool_call_id,
                granted=granted,
                risk=verdict.risk.value,
                reason=verdict.reason,
            )
            if granted:
                outcome = self.tool_gate.invoke(call, approved=True)
                verdict = outcome.verdict

        if verdict.allowed:
            self.audit.append(
                run_id,
                "allow",
                tool_call_id=call.tool_call_id,
                decision=verdict.decision.value,
                target=call.target(),
                risk=verdict.risk.value,
            )
            if verdict.decision is Decision.ALREADY_APPLIED:
                self.audit.append(
                    run_id, "skip", tool_call_id=call.tool_call_id, target=call.target()
                )
            elif outcome.result is not None:
                self.audit.append(
                    run_id,
                    "exec",
                    tool_call_id=call.tool_call_id,
                    tool=call.kind.value,
                    target=call.target(),
                )
            if outcome.result is not None:
                self.audit.append(
                    run_id,
                    "result",
                    tool_call_id=call.tool_call_id,
                    **outcome.result.to_dict(),
                )
        else:
            failed_rule = next(
                (check.name for check in verdict.checks if not check.passed), ""
            )
            self.audit.append(
                run_id,
                "deny",
                tool_call_id=call.tool_call_id,
                decision=verdict.decision.value,
                risk=verdict.risk.value,
                rule=failed_rule,
                actor="approver" if verdict.decision is Decision.REQUIRE_APPROVAL else "gate",
                reason=verdict.reason,
                prior_tool_call_id=verdict.prior_tool_call_id,
            )
        self.state.save()
        return outcome

    # ------------------------------------------------------------------ 落盘
    def _save_point(self, step: int, pending: dict | None = None) -> None:
        """安全步骤边界落盘：写前日志(pending) 与 步骤落定(pending=None) 都走这里。"""
        self.state.set_pending(pending)
        manifest = workspace_manifest(self.task.workspace)
        self.state.set_manifest(manifest)
        self.state.set_state_digest(manifest_digest(manifest))
        self.state.save()
        self._revision += 1
        path = self.checkpoints.save(
            self.task.run_id,
            step,
            {"step": step, "state": self.state.to_dict()},
            revision=self._revision,
        )
        if path is not None:
            self.audit.append(
                self.task.run_id,
                "checkpoint",
                step=step,
                file=path.name,
                revision=self._revision,
                pending=bool(pending),
                effects=len(self.state.effects),
            )

    def _pending_payload(self, call: ToolCall, step: int) -> dict:
        """写前日志：崩溃后可判断"这个动作到底执行了没有"。"""
        return {
            "tool_call_id": call.tool_call_id,
            "kind": call.kind.value,
            "path": call.path,
            "content_sha256": (
                hashlib.sha256((call.content or "").encode("utf-8")).hexdigest()
                if call.content is not None
                else None
            ),
            "command": list(call.command or ()),
            "effect_id": call.effect_id(),
            "signature": call.signature(),
            "step": step,
            "phase": "in_flight",
        }

    def _reconcile_pending(self, pending: dict) -> str:
        """返回 applied / not_started / acked / unknown。

        - applied：写入内容与意图一致，记入台账后继续；
        - not_started：目标文件仍是基线内容，说明动作尚未执行，可安全重试；
        - acked：命令类未知结果，人工显式确认后跳过；
        - unknown：一律不自动重放。
        """
        run_id = self.task.run_id
        tool_call_id = str(pending.get("tool_call_id", ""))
        kind = pending.get("kind")

        if kind == ActionKind.WRITE_FILE.value and pending.get("content_sha256"):
            path = str(pending.get("path") or "")
            if self.sandbox.inspect_path(path) is None:
                target = (self.sandbox.root / path).resolve()
                actual = (
                    hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
                )
                if actual == pending["content_sha256"]:
                    effect_id = pending.get("effect_id")
                    if effect_id:
                        self.state.record_effect(
                            effect_id, tool_call_id, str(pending.get("signature", ""))
                        )
                    self.state.set_pending(None)
                    self.audit.append(
                        run_id, "reconcile", tool_call_id=tool_call_id, result="applied", path=path
                    )
                    return "applied"
                if actual == self.state.baseline.get(path):
                    self.state.set_pending(None)
                    self.audit.append(
                        run_id,
                        "reconcile",
                        tool_call_id=tool_call_id,
                        result="not_started",
                        path=path,
                    )
                    return "not_started"

        if kind == ActionKind.RUN_COMMAND.value and self.ack_unknown:
            self.state.set_pending(None)
            self.audit.append(
                run_id,
                "unknown_result_acked",
                tool_call_id=tool_call_id,
                command=list(pending.get("command") or ()),
            )
            return "acked"

        self.state.set_pending(None)
        self.audit.append(
            run_id,
            "unknown_result",
            tool_call_id=tool_call_id,
            kind=str(kind),
            detail="执行结果未落盘，禁止自动重放，等待人工核对",
        )
        self.state.add_evidence("unknown_result", pending)
        return "unknown"

    # ------------------------------------------------------------------ 验收
    def _verify(self, baseline: dict[str, str]) -> CompletionReport:
        """按任务类型选择验收策略；理解类用读取证据 + 答案 + 引用校验。"""
        if self.task.kind is TaskKind.UNDERSTAND:
            return UnderstandVerifier(
                self.task,
                self.sandbox,
                baseline,
                self.state.read_set,
                self.state.answer,
            ).verify()
        return CompletionVerifier(self.task, self.sandbox, baseline).verify()

    def _completion_current(self, completion: CompletionReport) -> CompletionReport:
        """S1：验收结论必须绑定验证时刻的工作区版本，落地前再比一次。"""
        if not completion.passed:
            return completion
        expected = completion.evidence.get("verified_digest")
        actual = manifest_digest(workspace_manifest(self.task.workspace))
        if expected and expected != actual:
            checks = tuple(completion.checks) + (
                CompletionCheck("evidence_current", False, "验收后工作区再次发生变化"),
            )
            return CompletionReport(
                passed=False,
                checks=checks,
                detail="验收证据已失效：验证之后工作区又发生变化，需要重跑验收",
                evidence={**completion.evidence, "current_digest": actual},
            )
        return completion

    def _finalize(
        self,
        status: RunState,
        step: int,
        decision: GateDecision,
        completion: CompletionReport | None,
        recovered: bool,
        started: str,
        stop_reason: str,
        error: str | None = None,
    ) -> RunSummary:
        run_id = self.task.run_id
        baseline = self.state.baseline
        current = workspace_manifest(self.task.workspace)
        diff = diff_manifest(baseline, current)
        changed = sorted(set(diff["added"]) | set(diff["modified"]) | set(diff["removed"]))

        self.state.add_evidence("changed_files", changed)
        self.state.stop(stop_reason, status=status.value)
        state_path = self.state.save()

        summary_path = self.artifacts / f"run_{run_id}_summary.json"
        self.audit.append(
            run_id,
            "run_end",
            state=status.value,
            stop_reason=stop_reason,
            steps=int(self.state.budget.get("steps_used", step)),
            changed=changed[:20],
            recovered=recovered,
        )
        audit_head = self.audit.head_hash
        anchor_path = self.artifacts / f"audit_{run_id}.head"
        anchor_path.write_text(
            json.dumps(
                {
                    "head": audit_head,
                    "records": len(self.audit.read()),
                    "degraded": self.audit.degraded,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        artifacts = {
            "summary": str(summary_path),
            "audit": str(self.audit.path),
            "audit_head": str(anchor_path),
            "state": str(state_path),
            "checkpoint": str(self.checkpoints.path(run_id)),
            "checkpoint_recovery": str(self.artifacts / f"checkpoint_recovery_{run_id}.json"),
        }
        if self.state.answer:
            answers_dir = self.artifacts / "answers"
            answers_dir.mkdir(parents=True, exist_ok=True)
            answer_path = answers_dir / f"{run_id}.md"
            answer_path.write_text(self.state.answer, encoding="utf-8")
            artifacts["answer"] = str(answer_path)
        summary = RunSummary(
            run_id=run_id,
            state=status,
            goal=self.task.goal,
            steps_used=int(self.state.budget.get("steps_used", step)),
            started_at=started,
            ended_at=_now(),
            changed_files=changed,
            plan=list(self.state.snapshot().plan),
            steps=_steps_from(self.state.to_dict()),
            gate=decision.to_dict(),
            completion=completion.to_dict() if completion else None,
            recovered=recovered,
            stop_reason=stop_reason,
            error=error,
            audit_degraded=self.audit.degraded,
            audit_head=audit_head,
            budget=self.state.budget,
            approvals=list(self.state.to_dict().get("approvals") or []),
            artifacts=artifacts,
        )
        summary.write(summary_path)
        return summary


def _steps_from(state: dict) -> list[StepRecord]:
    records = []
    for item in state.get("steps") or []:
        records.append(
            StepRecord(
                index=int(item.get("index", 0)),
                action=str(item.get("action", "")),
                target=item.get("target"),
                ok=bool(item.get("ok")),
                detail=str(item.get("detail", "")),
                tool_call_id=str(item.get("tool_call_id", "")),
                decision=str(item.get("decision", "")),
            )
        )
    return records
