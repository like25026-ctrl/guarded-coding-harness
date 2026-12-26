# 执行清单计划

## 1. 当前状态

```text
测试：118 passed, 1 skipped（live 默认跳过）
演示：crashed（seq=2） → resume → success / recovered=true / steps=6
审计：44 条记录，哈希链完整；锚点 records=44，head 与 summary 一致
终态覆盖：SUCCESS / REJECTED / EXHAUSTED / VERIFICATION_FAILED / ABORTED / CRASHED / REVIEW_REQUIRED
```

## 2. 阶段与完成度

### P0 需求与数据模型

- [x] 五道闸门职责划分（准入 / 工具 / 执行 / 状态 / 验收）
- [x] `ToolCall/TaskSpec/ToolVerdict/StepRecord/RunSummary`
- [x] `TaskKind.{UNDERSTAND,FIX_TESTS}` 与两套能力面
- [x] `Policy`（白名单、受保护路径、只读命令、预算、超时、环境）
- [x] `Policy.fingerprint()` 进入审计与摘要

### P1 闸门与执行边界

- [x] `AdmissionGate.admit()` 5 项检查
- [x] `ToolGate.invoke()`：参数→能力面→权限→重复→台账→审批，全程持锁
- [x] `ALREADY_APPLIED`（恢复跳过不重复执行）
- [x] 失败尝试入账 + 重试审批（`prior_attempt`）
- [x] `Sandbox`：路径/软链接/敏感目录/写入白名单/受保护路径
- [x] 命令白名单、只读命令 argv 前缀、进程组超时终止
- [x] `HOME` 隔离、`PYTHONPATH` 仅 user site、插件自动加载关闭、输出截断

### P2 状态、恢复、审计

- [x] `StateStore` 原子写 + 幂等台账
- [x] `CheckpointStore` revision 单调 + `.bak` 兜底
- [x] 写前 pending、`applied/not_started/acked/unknown` 四分支对账
- [x] 按文件清单做漂移检测（仅剔除 pending 自身）
- [x] 审计哈希链、`run_id/tool_call_id` 双维度回溯
- [x] 坏行 fail-closed、写失败降级、写前脱敏、链头锚点
- [x] run 锁 + workspace 锁 + `SIGTERM` 协作式停止

### P3 完成判定

- [x] 修复类 6 项检查（命令、pytest 语义、受保护路径、测试未改、范围内、有改动）
- [x] 理解类 4 项检查（零改动、覆盖、引用、答案产物）
- [x] 验收证据绑定（`verified_digest` + `evidence_current`）
- [x] 验收命令归一（绝对解释器、`-p no:randomly`、`-o addopts=`）

### P4 测试与产物

- [x] 6 个测试文件、118 用例（含参数化），全部用脚本化 `FakeModel`，无网络
- [x] 崩溃→恢复演示 `demo.py`
- [x] 产物：summary / audit / anchor / checkpoint / recovery / state / answers
- [x] 交付文档：`docs/README.md`、`architecture.md`、`review.md`、`plan.md`、`playbook.md`

### P5 未完成（backlog）

- [ ] B1 网络内核级隔离（容器/namespace + egress 白名单）
- [ ] B2 审计锚点外部存证（WORM/对象存储）
- [ ] B3 pytest 配置彻底隔离（`-c` 固定空配置 + 固定 rootdir）
- [ ] B4 `SIGTERM` 抢占（保存进程组句柄，信号到达即 `killpg`）
- [ ] B5 live 用例夜间任务（凭据托管 + 模型链路回归）
- [ ] B6 多工作区并发压测（锁、台账、审计交错场景）
- [ ] B7 人工核对工作流（`REVIEW_REQUIRED` 的恢复入口与审批 UI）

## 3. 本轮（R3）新增/加固用例清单

| 用例 | 验证点 |
|---|---|
| `test_home_is_isolated_from_host` | HOME 指向假家目录，`~/.ssh` 不可见 |
| `test_broken_tail_is_reported_not_raised` | 坏行返回结构化失败 |
| `test_append_refuses_after_corruption` | 坏行后拒绝写入（fail-closed） |
| `test_audit_redacts_secrets_and_workspace` | 密钥打码、路径占位 |
| `test_append_io_failure_marks_degraded` | 写失败降级 |
| `test_head_hash_tracks_last_record` | 链头跟踪 |
| `test_gate_requires_approval_after_failed_attempt` | 失败重试需审批 |
| `test_gate_serializes_parallel_invocations` | 并发串行、重复上限不被突破 |
| `test_duplicate_run_lock_is_rejected` | run 锁 |
| `test_audit_failure_degrades_and_keeps_summary` | 审计不可写仍留 summary |
| `test_completion_evidence_invalidated_if_workspace_changes` | 证据失效 |
| `test_resume_retries_write_that_never_started` | `not_started` 可重试 |
| `test_resume_unknown_command_needs_ack` | 命令未知默认停、ack 才继续 |
| `test_resume_detects_other_file_drift_after_applied_write` | 对账后仍检测漂移 |
| `test_audit_anchor_is_written` | 锚点与链头一致 |
| `test_request_stop_aborts_at_safe_boundary` | 协作式终止 |
| `test_verify_ignores_inherited_pytest_config` | 上层 pytest 配置不污染验收 |

## 4. 验收口径（DoD）

一个改动只有同时满足以下条件才算完成：

1. `python3 -m pytest` 全绿（允许 1 个 live skip）；
2. 新增行为有**能失败的**回归用例（先红后绿）；
3. `PYTHONPATH=src python3 -m harness.demo` 仍为 `success / recovered=true / seq=2`；
4. 审计链 `verify().ok` 为真，锚点与 summary 的 `audit_head` 一致；
5. 失败路径有明确终态与 `stop_reason`，不允许静默吞错；
6. 不修改 `smolagents` 源码；执行副作用仍只经 `Sandbox.execute`。

## 5. 操作手册（常用命令）

```bash
# 全量测试
python3 -m pytest

# 单文件
python3 -m pytest tests/test_harness.py -q

# 演示（含崩溃与恢复）
rm -rf .harness_work && PYTHONPATH=src python3 -m harness.demo

# 校验审计链
python3 - <<'PY'
from harness.audit import AuditLog
print(AuditLog("artifacts/audit_demo-001.jsonl").verify())
PY
```

## 6. 排期建议（按依赖顺序）

```text
B3（配置隔离） → B4（抢占终止） → B1（网络隔离） → B2（外部存证）
B5（live 夜间） 可与 B1 并行
B6/B7 依赖人工核对流程先定稿
```

理由：B3/B4 改动局部、风险低；B1 需要基础设施；B2/B7 涉及组织流程。
