# Guarded Coding Harness 文档

给代码生成 Agent 套上**外部闸门**的受控执行外壳：模型只负责"提出下一步动作"，门禁、执行边界、状态、审计、恢复与最终验收全部由程序负责。上游 `smolagents` 仅作为可选适配器，不修改其源码。

## 文档导航

| 文档 | 内容 | 适用读者 |
|---|---|---|
| [architecture.md](architecture.md) | 架构设计：分层、五道闸门、数据模型、两条任务时序、恢复与验收机制 | 架构师 / 维护者 |
| [review.md](review.md) | 对抗性评审与缺陷台账：三轮问题、PoC、修复状态、剩余风险 | 评审者 / 安全验收 |
| [plan.md](plan.md) | 执行清单计划：阶段、完成度、验收口径、后续 backlog | 项目负责人 |
| [playbook.md](playbook.md) | 可复用沉淀：架构模式、Prompt 模板、思考维度、避坑指南 | 新项目借鉴 |
| [arch_v1.md](arch_v1.md) | 历史版本（第一版设计草案，仅存档） | 追溯 |
| [prd.md](prd.md) | 需求与验收矩阵来源（G/S/C/A/H/T） | 追溯 |

## 30 秒理解

```text
模型（可替换） --提议 ToolCall--> ToolGate（唯一入口）
                                   ├─ 参数 / 能力面 / 权限 / 受保护路径 / 只读命令
                                   ├─ 重复与副作用台账（幂等）
                                   └─ 风险审批
                                        ↓
                                    Sandbox（路径/命令/超时/环境/输出）
                                        ↓
                         StateStore + Checkpoint + Audit（状态 / 安全点 / 哈希链）
                                        ↓
                            CompletionVerifier / UnderstandVerifier（外部验收）
```

核心立场：**Agent 说"做完了"不算完成**。完成判定只看外部证据：命令退出码 + pytest 汇总语义 + 工作区清单 + 测试文件未改动；理解类只看读取证据、引用可解析、零改动与答案产物。

## 快速开始

```bash
# 1. 跑全部测试（无需安装上游）
python3 -m pytest

# 2. 跑演示：先崩溃、再从检查点恢复成功
PYTHONPATH=src python3 -m harness.demo

# 3. 可选：接入真实模型（需要 smolagents 与凭据）
pip install -e ".[agent]"
python3 -m pytest -m live
```

当前基线：**118 passed, 1 skipped（live 默认跳过）**；演示终态 `success / recovered=true / seq=2`。

## 目录结构

```text
src/harness/
  models.py        数据模型：ToolCall / TaskSpec / ToolVerdict / StepRecord / RunSummary / TaskKind
  config.py        Policy：白名单、受保护路径、只读命令、预算、超时、环境变量
  gate.py          AdmissionGate（任务准入）+ ToolGate（所有 Tool Call 唯一入口）
  sandbox.py       路径沙箱：写白名单、敏感目录、命令、超时、HOME 隔离、输出截断
  state_store.py   业务状态 + 副作用台账（同时是 EffectLedger）
  checkpoint.py    安全点：原子写、revision 单调、.bak 兜底
  audit.py         append-only 哈希链：脱敏、坏行 fail-closed、写失败降级、链头锚点
  completion.py    验收：测试修复 6 项检查 / 代码理解 4 项检查
  harness.py       唯一入口 Harness.run()：锁、恢复、主循环、收尾
  tools.py         工具元数据与按任务类型裁剪的能力面
  demo.py          崩溃→恢复演示
  adapters/
    backend.py               AgentBackend 协议、FakeModel（脚本化模型）、解析
    smolagents_backend.py    只调用 model.generate() 的纯提案适配器

tests/             6 个测试文件，118 用例（含参数化）
docs/              本目录
artifacts/         pytest 结果、运行摘要、审计日志与锚点、检查点与恢复报告、答案产物
fixtures/mini_repo/ 演示用迷你仓库（calc 的实现是错的）
```

## 产物说明（artifacts/）

| 文件 | 作用 |
|---|---|
| `run_<id>_summary.json` | 运行摘要：终态、步数、改动、验收明细、审计链头、产物索引 |
| `audit_<id>.jsonl` | 审计日志：每条记录带 `seq/prev_hash/hash`，可校验篡改 |
| `audit_<id>.head` | 链头锚点：`{head, records, degraded}`，用于与外部存证比对 |
| `checkpoints/checkpoint_<id>.json` | 最近安全点（含 state、pending、revision） |
| `checkpoint_recovery_<id>.json` | 恢复报告：来源（main/bak）、seq、状态 |
| `state/state_<id>.json` | 业务全量状态：步骤、观察、证据、预算、台账、read_set、answer |
| `answers/<id>.md` | 代码理解任务的答案产物 |

## 当前边界（如实说明）

- 命令白名单降低了风险，但**未做内核级网络隔离**（需要 namespace / 容器）；
- 审计锚点只在本地，未推送外部存证；
- 对上游 pytest 配置只清理了 `addopts`，`testpaths/python_files` 等仍可能从上层目录继承；
- `SIGTERM` 为协作式停止，长命令要等超时或命令自身结束。

详细的缺陷状态、验证证据与后续计划见 [review.md](review.md) 与 [plan.md](plan.md)。
