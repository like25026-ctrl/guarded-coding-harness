# 可复用沉淀：架构模式 · Prompt · 思考维度 · 避坑指南

面向"给 LLM Agent 加受控执行外壳"的新项目，可直接搬运。

## 0. 适用与不适用

**适用**：模型需要在真实仓库里读文件、改代码、跑测试；你希望"完成"可验证、失败可复盘、崩溃可恢复。

**不适用**：纯对话/纯生成任务；完全可信的模型；已有强隔离（容器 + 只读挂载 + 网络白名单）且只缺编排的场景（可直接复用第 2、4 节）。

## 1. 八个可复用架构模式

### P1 单一漏斗（Gate as the only funnel）

- 问题：模型层/框架层各自持工具，权限分散，审计缺口。
- 做法：所有 Tool Call 只经一个 `invoke()`，按固定顺序裁决；框架不再直接执行。
- 最小实现：`arguments → capability → permission → duplicate → ledger → risk`，失败立即返回且**不进 handler**。
- 验收：拒绝用例断言 `executor.calls == []`。

### P2 能力面按任务类型裁剪

- 问题：同一套工具给所有任务，只读任务也能写。
- 做法：`TaskKind → allowed actions` 映射；工具描述也按 kind 渲染给模型。
- 要点：裁剪放在 Gate（硬约束），而不是只放在 prompt（软约束）。

### P3 副作用台账（Effect Ledger）

- 问题：崩溃恢复后重复执行写/命令。
- 做法：`signature()` 管重复计数，`effect_id()` 管幂等（写=内容哈希，命令=argv 哈希）；成功才记"已应用"，失败单独记 `ok=False`。
- 验收：恢复后同一 `effect_id` 返回 `ALREADY_APPLIED`，`skipped=True`。

### P4 写前日志 + 四分支对账

- 问题：只记"要执行"，崩溃后无法判断到底执行了没有。
- 做法：执行前把 `pending` 落盘（含内容哈希），恢复时四分支：
  - 内容 == 意图 → `applied`；
  - 内容 == 基线 → `not_started`（可重试）；
  - 命令 + 人工 ack → `acked`；
  - 其它 → `unknown`（停下，不重放）。

### P5 外部完成判定（Self-report is not completion）

- 问题：模型 `finish` 即成功。
- 做法：Verifier 只读外部证据：退出码、输出语义、工作区清单、测试文件是否被改、读取集合、引用可解析。
- 关键：`finish` 只是"申请验收"，失败原因回灌给模型继续。

### P6 确定性验收（语义优先于退出码）

- 问题：退出码 0 可被影子模块、`conftest` 提前退出、空输出伪造。
- 做法：
  - 绝对解释器 `sys.executable`；
  - `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`、`-p no:randomly`、`-o addopts=`；
  - 输出必须匹配 `N passed` 且无失败计数、无 `no tests ran`；
  - 禁止存在 `pytest.py/sitecustomize.py/usercustomize.py`；
  - 测试文件默认不可改。
- 验收：每个伪造手法一条用例，且用例在修复前必须是红的。

### P7 审计三件套（链 + 锚点 + 脱敏）

- 问题：日志可改、会泄密、坏一行就让程序崩。
- 做法：
  - `seq/prev_hash/hash` 链，`verify()` 返回结构化结果；
  - 坏行 → 拒绝继续写（fail-closed）；写失败 → 标记降级并收尾（fail-safe）；
  - 写前递归脱敏（密钥、绝对路径、长度）；
  - 收尾写链头锚点，供外部存证。

### P8 锁与协作式取消

- 做法：`run_id` 锁 + `workspace` 锁（`O_EXCL`），Gate 内线程锁；`SIGTERM` 只置位，主循环在步骤边界收尾。
- 注意：信号处理器里不做 IO、不写日志。

## 2. Prompt 模板

### 2.1 提案者契约（放在 system / 首条 user）

```text
你在受控环境中工作：你只能提出"一个"下一步动作，执行由外部闸门负责。

只输出 JSON，不要解释：
{"tool_call_id":"call-001","kind":"read_file","path":"src/a.py"}
{"tool_call_id":"call-002","kind":"write_file","path":"src/a.py","content":"完整文件内容"}
{"tool_call_id":"call-003","kind":"run_command","command":["python3","-m","pytest","-q"]}
{"tool_call_id":"call-004","kind":"finish","note":"结论/完成理由"}

可用动作：
{tools}

规则：路径必须相对；只能写白名单；只能执行白名单命令；
被拒绝时会返回带 tool_call_id 的结构化原因，不要原样重试同一个动作。
```

### 2.2 拒绝反馈（闸门 → 模型）

```text
[拒绝] tool_call_id=call-004 rule=permission
原因：写入不在白名单内: docs/x.md
建议：改为修改 src/ 下的文件，或先 read_file 确认目标位置。
```

要点：**带 rule 名称 + 可执行建议**，否则模型会复读同一动作，直到预算耗尽。

### 2.3 验收失败反馈

```text
[验收未通过] 失败项：pytest_output
明细：输出缺少 'N passed' 汇总行（可能未真正执行或输出被伪造）
要求：修好实现后重新运行验收；不要修改 tests/ 或 conftest.py。
```

### 2.4 理解类答案约定

```text
finish.note 必须是最终答案，且满足：
1) 至少 80 字；
2) 至少引用 1 个真实文件，格式 path.py 或 path.py:行号；
3) 不得改动任何文件（写了会被直接拒绝）。
```

## 3. 思考维度（设计/评审 checklist）

设计时先回答 10 问：

1. 谁拥有执行权？是否存在第二条执行路径？
2. 能力的**硬边界**在哪一层？prompt 之外的强制点是什么？
3. 每个副作用是否有可计算的 `effect_id`？
4. 崩溃发生在"执行前/执行中/执行后"，分别如何判定？
5. "完成"的证据是什么？能否被模型或仓库内容伪造？
6. 验收命令来自哪里？会不会继承环境/仓库配置？
7. 日志被改一行会怎样？坏了能不能继续写？
8. 并发两个进程/两个线程会发生什么？
9. 终止信号在哪生效？长命令怎么办？
10. 所有失败是否都有明确终态与 `stop_reason`？

评审六维（按此顺序找问题）：

```text
侵入面 → 假验收 → 恢复一致性 → 审计可信 → 测试确定性 → 并发
```

每条问题必须给出：可执行 PoC、最小修法、能失败的回归用例。

## 4. 避坑指南

| # | 症状 | 根因 | 修法 |
|---|---|---|---|
| 1 | 模型说完成就成功 | 把 `finish` 当完成 | 外部 Verifier，失败回灌 |
| 2 | 测试全绿但实现没改 | 改测试/删测试 | 测试文件默认禁改 + 比对基线 |
| 3 | exit 0 却是假通过 | 仓库内 `pytest.py` 影子 | 影子模块存在即失败 |
| 4 | 空输出也通过 | 只看退出码 | 要求 `N passed` 汇总语义 |
| 5 | 输出忽有忽无 | 继承上层 `addopts`（`-q` 叠加） | `-o addopts=` + 固定解释器 |
| 6 | 插件导致结果漂移 | 宿主插件自动加载 | `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` |
| 7 | 恢复后重复写文件 | 只记"已执行"没记内容 | 内容哈希 + 台账 + `ALREADY_APPLIED` |
| 8 | 崩溃后不知道该不该重试 | pending 无状态 | 四分支对账（applied/not_started/acked/unknown） |
| 9 | 对账后漏掉其它漂移 | 单一摘要整体对比 | 按文件清单对比，仅剔除 pending 路径 |
| 10 | 验收后文件又变了仍成功 | 结论未绑定版本 | `verified_digest` + `evidence_current` |
| 11 | 模型可读 `~/.ssh` | 继承真实 HOME | HOME 指向工作区假目录 |
| 12 | 装了 pytest 却 import 失败 | 隔离 HOME 顺带丢了 user site | `PYTHONPATH` 显式指向 user site |
| 13 | 日志坏一行程序崩 | 直接 `json.loads` | 结构化失败 + fail-closed |
| 14 | 磁盘满导致丢 summary | 异常直接冒泡 | 审计降级标记 + 照常收尾 |
| 15 | 日志里出现密钥/绝对路径 | 原样落盘 | 写前递归脱敏 |
| 16 | 两个进程同时改状态 | 无锁 | run/workspace `O_EXCL` 锁 |
| 17 | 重复上限被并发突破 | 计数无锁 | Gate 内 `Lock` |
| 18 | 超时用例偶发失败 | `kill -0` 对僵尸返回成功 | `ps -o stat=` 判活 |
| 19 | 适配器“顺手”执行了代码 | 用了自带工具的 Agent | 只调 `model.generate()` |
| 20 | 审批后同一动作反复执行 | 审批长期有效 | 审批单次有效（`_approved_used`） |

## 5. 移植到新项目的 10 步

1. 定义 `ToolCall` 与 `TaskKind`，先冻结 JSON 契约；
2. 写 `Policy`（白名单/受保护/预算/超时）并计算 fingerprint；
3. 实现 Gate 的固定顺序裁决，拒绝路径必须有用例；
4. 实现 Sandbox（先本地目录，后容器），统一 `ExecResult`；
5. 加 `StateStore` + `CheckpointStore`，先做写前 pending；
6. 写 Verifier（先做"能失败"的最小检查，再补防伪）；
7. 接审计哈希链，再加脱敏与锚点；
8. 加锁与终止；
9. 用脚本化 FakeModel 覆盖全部失败路径；
10. 最后才接真实模型（只做提案，不碰执行）。

**最小测试集**（缺一不可）：

```text
正常成功 / 闸门拒绝 / 重复拦截 / 审批通过 / 审批拒绝
验收失败 / 伪验收（影子模块）/ 改测试
崩溃 → 恢复成功 / 未执行 → 重试 / 未知结果 → 停下 / 漂移 → 停下
审计篡改 / 坏行 / 降级 / 并发锁
理解类：四项齐备 / 缺读取 / 引用无效 / 短答案
```

## 6. 反模式

- 把权限校验写在 prompt 里，而不是 Gate 里；
- 让框架 Agent 持有工具，再"希望"它走你的封装；
- 用 `agent.run()` 的最终文本当验收结论；
- 用 `git diff` 而非内容哈希判断"是否已应用"；
- 失败时静默重试同一动作；
- 审计只写不校验，或校验失败只 `print`；
- 只跑一次就宣称确定：所有测试必须能在没有网络、没有真实模型的机器上复现。
