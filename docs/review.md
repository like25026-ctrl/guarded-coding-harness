# 评审与缺陷台账

## 1. 评审方法

- **角色**：严苛的 Code Reviewer + 安全验收官；
- **角度**：核心侵入、沙箱逃逸与假验收、恢复一致性、审计防篡改与脱敏、测试确定性、并发；
- **手段**：静态检查 + 真实 PoC（能执行的漏洞一律写脚本验证）+ 用例固化（修复后必须留下回归用例）；
- **等级**：`High`=能直接导致"假成功/越权/不可恢复"；`Medium`=特定条件下失效或证据不足；`Low`=健壮性/可维护性。

三轮评审时间线：

| 轮次 | 范围 | 结果 |
|---|---|---|
| R1 | 架构与实现初评 | 提出侵入、假验收、恢复、审计、并发等 18 项，形成 A/B/C 清单 |
| R2 | High 修复验收 | H1–H6 全部闭环，PoC 由 `success` 转红 |
| R3 | A/B 清单复核与补齐 | 核实 A 组只落地 M1–M3、B 组只落地 S8，本轮补齐其余 12 项 |

## 2. High 级缺陷（R1 提出，R2 已修）

| ID | 缺陷 | PoC（修复前） | 修复 | 状态 |
|---|---|---|---|---|
| H1 | 理解类零读取即可 `success` | 直接 `finish` → `success`，`completion` 只有 `in_scope_changes` | 四项验收 `no_mutation/coverage/citation_valid/answer_artifact` | ✅ |
| H2 | 理解类无读取证据 | `grep read_set` 无结果 | `Sandbox.reads` → `state.read_set` → checkpoint → coverage | ✅ |
| H3 | 只读任务仍可写 | 理解任务 `write_file` 被允许 | 能力面裁剪 + `read_only=True` + `read_only_commands` | ✅ |
| H4 | 验收可伪造 | ① 仓库内 `pytest.py` 影子 → exit 0 伪造 `1 passed`；② `conftest.py` 里 `os._exit(0)` → exit 0 空输出；③ 改/删测试仍成功 | protected/shadow、`N passed` 语义、`tests_unmodified`、绝对解释器、`-o addopts=` | ✅ |
| H5 | 适配器用 `CodeAgent` 执行代码 | Agent 拥有工具与执行面，绕过闸门 | 只调 `model.generate()`，不建 Agent、不调 `agent.run()` | ✅ |
| H6 | 无任务类型 | 两类任务共用同一套规则 | `TaskKind` + 两套验收 + 能力面 | ✅ |

## 3. A 组（必须修改）

| ID | 缺陷 | 状态 | 修复与证据 |
|---|---|---|---|
| M1 | 适配器执行面 | ✅ R2 | 同 H5 |
| M2 | 验收可伪造 | ✅ R2 | 同 H4 |
| M3 | 改/删测试 | ✅ R2 | 同 H4 |
| M4 | 子进程拿到真实 `HOME` | ✅ R3 | `HOME=<workspace>/.home`，`PYTHONPATH` 仅 user site；`test_home_is_isolated_from_host` |
| M5 | 审计坏行抛裸异常/分叉 | ✅ R3 | `verify()` 返回 `broken_seq`；`append()` 抛 `AuditError` fail-closed；2 用例 |
| M6 | 审计写失败丢状态 | ✅ R3 | `degraded + last_error`，停在 `REVIEW_REQUIRED/audit_unavailable` 并保留 summary |
| M7 | 审计未脱敏 | ✅ R3 | 写前递归脱敏（密钥/路径/长度）；`test_audit_redacts_secrets_and_workspace` |
| M8 | 无并发锁 | ✅ R3 | run 锁 + workspace 锁 + Gate 线程锁；2 用例 |

## 4. B 组（建议调整）

| ID | 缺陷 | 状态 | 修复与证据 |
|---|---|---|---|
| S1 | 验收结论未绑定工作区版本 | ✅ R3 | 通过后重算 digest，变化则 `evidence_current=False` 作废 |
| S2 | pending 不区分"没执行" | ✅ R3 | 目标文件等于 baseline → `not_started` 可重试 |
| S3 | 命令未知结果一律卡死 | ✅ R3 | `ack_unknown=True` 显式确认；审计 `unknown_result_acked` |
| S4 | 失败但有副作用的命令不入账 | ✅ R3 | 台账记 `ok=False`；重试需审批 `prior_attempt` |
| S5 | 对账成功后跳过漂移检测 | ✅ R3 | 改为按文件清单比对，仅剔除 pending 自身路径 |
| S6 | 审计无外部锚点 | ✅ R3（本地） | `audit_<id>.head`；外部存证仍待接入 |
| S7 | `SIGTERM` 无处理 | ✅ R3 | 协作式停止，安全边界 `ABORTED/terminated` |
| S8 | 宿主 pytest 插件污染验收 | ✅ R2/R3 | `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`、`-p no:randomly`、`-o addopts=` |
| S9 | 超时用例用 `kill -0` 误判僵尸 | ✅ R3 | 改用 `ps -o stat=` |
| S10 | 不同 run 共用工作区无互斥 | ✅ R3 | workspace 级锁 |

## 5. 评审过程中新发现（R3 追加）

| 发现 | 现象 | 根因 | 处理 |
|---|---|---|---|
| 上层 pytest 配置污染验收 | 演示初次回归 `completion_failed`，exit 0 但输出无 `N passed` | 工作区嵌套在含 `pyproject.toml` 的目录下，继承 `addopts="-q"`，`-q` 叠加吃掉汇总行 | `-o addopts=` 清除继承；新增回归用例 `test_verify_ignores_inherited_pytest_config` |
| 验收锚点与 `run_end` 顺序错位 | 锚点链头不等于最后一条记录 | 先写锚点后追加 `run_end` | 先 `run_end` 再取链头 |
| 受保护路径与白名单顺序导致提示含糊 | `pytest.ini` 报"不在白名单"而非"受保护" | 先判白名单 | Gate/Sandbox 均改为先判受保护 |

## 6. 缺陷到验收矩阵的映射

| 验收项（PRD） | 覆盖方式 |
|---|---|
| G1/G2 准入与参数 | `tests/test_gate.py`（准入 5 检查、参数校验） |
| G3/G4 风险与审批 | 审批单次有效、失败重试审批、测试文件高风险 |
| S1–S4 沙箱边界 | `tests/test_sandbox.py`（路径/软链接/敏感目录/命令/超时/HOME/输出） |
| C1–C4 检查点与恢复 | `tests/test_checkpoint.py` + crash/resume/not_started/unknown/ack/drift |
| A1–A2 审计 | 链完整性、篡改定位、坏行、脱敏、降级、锚点 |
| H1–H3 完成判定 | 6 项修复检查 + 4 项理解检查 + `evidence_current` |
| U1–U4（新增） | 理解类四项齐备、无读取拒绝、引用不可解析拒绝、短答案拒绝 |
| T1–T2 测试可确定性 | 脚本化 `FakeModel`、超时用 `ps`、pytest 输出语义 |

## 7. 真实 PoC 的"修复前 / 修复后"

| PoC | 修复前 | 修复后 |
|---|---|---|
| 仓库放 `pytest.py` 打印 `1 passed` | exit 0 → `success`（假） | `protected_paths=False` → `VERIFICATION_FAILED` |
| 根 `conftest.py` 执行 `os._exit(0)` | exit 0 → `success`（假） | `pytest_output=False` → `VERIFICATION_FAILED` |
| 理解任务不读文件直接 `finish` | `success` | `coverage=False` → `VERIFICATION_FAILED` |
| 理解任务 `write_file` | 改动落盘 | `rule=capability` DENY，文件不变 |
| 改测试文件让测试变绿 | `success` | `tests_unmodified=False` → `VERIFICATION_FAILED` |

## 8. 剩余风险（未闭环，如实记录）

| ID | 风险 | 影响 | 建议 |
|---|---|---|---|
| R1 | 无内核级网络隔离 | 白名单内的解释器仍可发起网络请求 | 容器/namespace + egress 白名单 |
| R2 | 锚点仅本地 | 篡改者可同时改日志与锚点 | 推送到 WORM/对象存储/工单系统 |
| R3 | pytest 配置只清 `addopts` | `testpaths/python_files` 等仍可能继承 | `-c` 指向受控空配置并固定 rootdir |
| R4 | `SIGTERM` 非抢占 | 长命令期间无法立刻停 | 运行期维护进程组句柄，收到信号即 `killpg` |
| R5 | workspace 锁不覆盖人工改动 | 人改文件与 run 并发 | 文档约定 + 运行前二次 manifest 校验 |
| R6 | live 用例默认跳过 | 真实模型链路未在 CI 验证 | 独立 nightly job + 凭据托管 |

## 9. 复现命令

```bash
python3 -m pytest                       # 118 passed, 1 skipped
PYTHONPATH=src python3 -m harness.demo  # crashed → success, recovered=true
python3 - <<'PY'
from harness.audit import AuditLog
print(AuditLog("artifacts/audit_demo-001.jsonl").verify())
PY
```
