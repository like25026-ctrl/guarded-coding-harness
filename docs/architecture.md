# 架构设计

## 1. 目标与边界

**目标**：让模型安全完成两类仓库任务，且"完成"由程序证明。

| 任务类型 | 允许做的事 | 完成标准 |
|---|---|---|
| 代码理解 `TaskKind.UNDERSTAND` | 只读文件、执行声明过的只读命令、提交答案 | 零改动 + 阅读覆盖 + 引用可解析 + 答案产物 |
| 测试修复 `TaskKind.FIX_TESTS` | 读、写白名单文件、执行白名单命令 | 验收命令通过 + pytest 汇总语义 + 验收基础设施未变 + 测试文件未改 + 改动合法且存在 |

**非目标**：不训练模型、不做通用 CI、不替代代码评审、不承诺对抗恶意模型的内核级隔离（网络隔离见"边界"）。

**硬约束**：

1. 所有动作只能从 `Harness.run()` 进入，且只经 `ToolGate.invoke()` 落地；
2. 不修改 `smolagents` 源码，只通过 `harness.adapters` 调用；
3. 验收命令只来自 `TaskSpec`，不读取仓库内配置；
4. 恢复必须幂等：已完成的副作用不重复执行，未知结果默认停下。

## 2. 分层

```text
┌──────────────────────────────────────────────┐
│ 接入层  adapters/                            │
│  AgentBackend 协议；FakeModel（确定性）；     │
│  SmolagentsBackend（只 model.generate 提案）  │
├──────────────────────────────────────────────┤
│ 编排层  harness.py                           │
│  锁 → 恢复 → 准入 → 主循环 → 收尾             │
├──────────────────────────────────────────────┤
│ 闸门层  gate.py / sandbox.py / completion.py │
│  准入、工具门禁、执行边界、外部验收            │
├──────────────────────────────────────────────┤
│ 状态层  state_store.py / checkpoint.py       │
│  业务状态、幂等台账、安全点、写前日志          │
├──────────────────────────────────────────────┤
│ 证据层  audit.py                             │
│  哈希链、脱敏、坏行 fail-closed、链头锚点      │
└──────────────────────────────────────────────┘
```

依赖方向自上而下；`completion` 只依赖 `sandbox.execute`，因此验收与执行共用同一边界（不可能绕过沙箱跑命令）。

## 3. 五道闸门

### G1 AdmissionGate（任务准入）

`admit(task)` 检查：目标非空且不含禁止关键词（`curl/wget/http/pip install/rm -rf/sudo` 等）、工作区存在、写作用域非空除非任务只读、验收命令 argv 合法、工作区本身不是软链接。任一失败 → `RunState.REJECTED`，不产生任何副作用。

### G2 ToolGate（所有 Tool Call 唯一入口）

顺序固定，任一步失败立即返回，**失败即不进 handler**：

1. `arguments`：kind 合法、path/command/content 与 kind 匹配；
2. `capability`：`allowed_for(task.kind)`——理解类根本没有 `write_file`；
3. `permission`：路径检查（沙箱 inspect）→ 受保护路径（`protected_paths`）→ 写白名单 → 命令白名单 → 只读命令 argv 前缀；
4. `duplicate`：同一 `signature` 超过 `max_identical_calls` 拒绝；
5. `ledger`：`effect_id` 已成功应用 → `ALREADY_APPLIED`（`skipped=True`，不执行）；
6. `prior_attempt`：同 `effect_id` 上次失败（可能已有部分副作用）→ `REQUIRE_APPROVAL`；
7. `risk`：`risk >= approval_required_risk` → `REQUIRE_APPROVAL`（审批单次有效）。

`invoke()` 全程持锁：并行调用被串行化，重复上限与台账不会被竞态突破。

### G3 Sandbox（执行边界）

- 路径：`resolve_in_workspace` 拒绝 `..`、绝对路径、软链接逃逸；请求路径段 + 解析后相对路径段双重敏感目录校验；
- 写入：只读模式拒绝一切写入；受保护路径拒绝；再校验白名单；
- 命令：命令名白名单；只读模式下还必须完整命中 `read_only_commands` 的 argv 前缀；
- 进程：`Popen(start_new_session=True)`，超时 `killpg(SIGKILL)`，输出截断；
- 环境：按 allowlist 重建；`HOME` 强制指向 `<workspace>/.home`；`PYTHONPATH` 只暴露 user site（保证 pytest 可用、拿不到真实家目录）；`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`。

### G4 状态与审计

- `StateStore`：唯写入口，原子落盘（tmp + fsync + replace），同时实现 `EffectLedger`；
- `CheckpointStore`：`revision` 单调递增、主文件损坏回退 `.bak`、最后不可用则 `unrecoverable`；
- `AuditLog`：append-only JSONL，`seq/prev_hash/hash` 三元组构成哈希链；写前脱敏；坏行时 `verify()` 返回 `broken_seq`、`append()` 抛 `AuditError`（fail-closed）；写失败标记 `degraded` 由 Harness 收尾。

### G5 Completion（外部验收）

**FIX_TESTS**

| 检查 | 含义 |
|---|---|
| `verify_command` | 归一化后的验收命令退出码为 0（解释器用 `sys.executable`） |
| `pytest_output` | 输出必须含 `N passed`，且不含 `N failed/error`、`no tests ran` |
| `protected_paths` | `pytest.py/sitecustomize.py/usercustomize.py` 不得存在；其余受保护文件与基线一致 |
| `tests_unmodified` | `tests/**`、根 `test_*.py` 未被改动/删除（`allow_test_changes=True` 可关闭） |
| `in_scope_changes` | 所有变动都在写白名单内 |
| `has_change` | `require_change=True` 时必须确有改动 |

验收通过后 Harness 再比对 `verified_digest`：验证之后工作区又变，追加 `evidence_current=False`，结论作废。

**UNDERSTAND**

| 检查 | 含义 |
|---|---|
| `no_mutation` | 工作区与基线完全一致 |
| `coverage` | `required_reads ⊆ read_set` 且 `len(read_set) >= min_files_read`；未声明要求直接失败 |
| `citation_valid` | 答案至少 1 个文件引用，且每个引用都能在工作区内解析为真实文件 |
| `answer_artifact` | 答案长度 ≥ `answer_min_chars`，并落盘 `answers/<run>.md` |

## 4. 核心数据模型

```python
TaskSpec(run_id, goal, workspace, kind, verify_command,
         policy, plan, required_reads, min_files_read, answer_min_chars)

ToolCall(tool_call_id, kind, path, content, command, note)
  .signature()   # 用于重复计数/审批绑定
  .effect_id()   # 写=内容哈希；命令=argv 哈希；用于幂等台账

ToolVerdict(tool_call_id, decision, risk, checks, reason, prior_tool_call_id)
Decision = ALLOW | DENY | REQUIRE_APPROVAL | ALREADY_APPLIED

StateSnapshot(run_id, goal, task_kind, status, stop_reason, plan, steps,
              observations, evidence, budget, approvals, effects, read_set,
              answer, baseline, manifest, pending, state_digest, timestamps)
```

运行终态：`SUCCESS / REJECTED / EXHAUSTED / VERIFICATION_FAILED / ABORTED / CRASHED / REVIEW_REQUIRED`。

## 5. 两条任务时序

### 5.1 代码理解

```text
Harness.run()
 → 锁（run + workspace）
 → admit（只读作用域合法）
 → baseline = manifest
 → 主循环：
     read_file → gate(capability/permission) → sandbox 读取并记录 sha256
     finish(note=答案) → UnderstandVerifier
        no_mutation / coverage / citation_valid / answer_artifact
     失败 → 反馈进 observations，继续
 → finalize：写 answer 产物、summary、审计锚点
```

要点：理解类**没有写能力**，命令只能是声明过的只读命令；验收不依赖模型自述。

### 5.2 测试修复

```text
Harness.run()
 → 锁 → admit → baseline
 → 主循环（每步）：
     _save_point(step, pending)      # 写前日志：记录"即将执行"及内容哈希
     ToolGate.invoke(call)           # 参数/能力/权限/重复/台账/审批
     sandbox.execute(call)           # 唯一副作用来源
     记录 step / budget / 审计
     finish → CompletionVerifier（6 项）→ 失败原因回灌
 → finalize：summary + 审计锚点
```

## 6. 崩溃恢复

检查点保存 `step`（逻辑步号）与 `revision`（写序），二者分离：`seq` 保持"崩溃时步号"（AC4），`revision` 保证安全点单调。

```text
resume:
  recover() → 主文件坏则 .bak，再不行 unrecoverable
  state.restore(payload)
  admit（同一 TaskSpec 再校验一次）
  reconcile(pending):
      写：文件内容 == 意图哈希        → applied（记台账，跳过重放）
          文件内容 == baseline        → not_started（判定未执行，允许重试）
          其它                        → unknown（REVIEW_REQUIRED）
      命令：ack_unknown=True          → acked（审计 unknown_result_acked）
            否则                      → unknown（REVIEW_REQUIRED）
  drift: 用"文件清单"比对（不是单一摘要）：
      排除 pending 自身路径后仍有差异 → REVIEW_REQUIRED/workspace_drift
  Ledger: 相同 effect_id 且已成功 → ALREADY_APPLIED，不重复执行
```

## 7. 审计与证据

事件序列（典型）：`run_start → resume/resume_state → task_gate → call_check → approval → exec → result → completion → run_end`；异常路径：`deny / skip / drift / reconcile / unknown_result / unknown_result_acked / terminated / crash / model_exhausted`。

每条记录：`seq, ts, run_id, tool_call_id, event, prev_hash, payload, hash`。`payload` 先脱敏：密钥模式打码、workspace 绝对路径替换为 `<workspace>`、超长截断。收尾写 `audit_<id>.head` 锚点。

## 8. Policy 关键字段

| 字段 | 默认 | 作用 |
|---|---|---|
| `write_patterns` | `*.py, src/**/*.py, tests/*.py, tests/**/*.py` | 写白名单 |
| `high_risk_write_patterns` | `tests/**` | 触发审批 |
| `command_allowlist` | `python, python3, pytest` | 命令名白名单 |
| `read_only_commands` | `()` | 只读任务的 argv 前缀白名单 |
| `protected_paths` | `conftest.py, pytest.ini, setup.cfg, *.pth ...` | 写入即拒；验收时须与基线一致 |
| `shadow_paths` | `pytest.py, sitecustomize.py, usercustomize.py` | 存在即验收失败 |
| `allow_test_changes` | `False` | 是否允许改测试 |
| `max_identical_calls` | `2` | 相同动作上限（第 3 次拦） |
| `max_steps / max_denials / max_consecutive_failures` | `12 / 3 / 3` | 预算 |
| `timeout_s / max_output_bytes` | `30 / 8000` | 执行边界 |
| `require_change` | `True` | 修复类必须产生改动 |
| `env_allowlist` | `PATH/HOME/LANG/LC_ALL/TMPDIR` | 环境变量来源（HOME 会被重写） |

`Policy.fingerprint()` 进入准入审计与 summary，保证"跑的是哪套策略"可追溯。

## 9. 并发与锁

- `run_<run_id>.lock`：同一 run 只允许一个进程；
- `workspace_<sha256(path)>.lock`：同一工作区只允许一个 run；
- `ToolGate` 内部 `Lock`：裁决与执行串行；
- 锁用 `O_CREAT|O_EXCL` 原子创建，`finally` 释放。

## 10. 扩展点

| 需求 | 扩展方式 |
|---|---|
| 换模型 | 实现 `AgentBackend.next_call(goal, observations, step)` |
| 换执行环境 | 实现 `Sandbox.inspect_path/execute`，保持返回 `ExecResult` |
| 新任务类型 | 新增 `TaskKind` + 能力面映射 + 对应 Verifier |
| 新验收口径 | 在对应 Verifier 增加 Check，必须可从外部证据计算 |
| 外部存证 | 把 `audit_<id>.head` 推送到不可变存储 |

## 11. 已知边界

1. 无内核级网络隔离（白名单只降低风险）；
2. 锚点只存本地；
3. pytest 只清了 `addopts`，`testpaths/python_files` 等仍可能继承；
4. `SIGTERM` 在步骤边界生效，长命令仍等超时。
