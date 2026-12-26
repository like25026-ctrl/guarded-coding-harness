# 架构 v1（已被 v2 取代，仅作评审基线）

> 本文是首版设计，保留原文以便对照 `review_v1.md` 的缺陷清单。
> 现行实现见 `arch_v2_frozen.md`。

## 1. 设计思路

单进程、顺序执行、四个组件：

```
用户任务 -> [Gate] -> [Loop] <-> [Agent]
                        |
                    [Sandbox] -> 工作区
                        |
                    [Checkpoint] -> artifacts/
```

主循环伪代码：

```text
1. gate(task)            # 目标非空、工作区存在
2. while step < max_steps:
     action = agent.propose(history)
     if action == finish: return success      # 由 Agent 自己宣布完成
     result = sandbox.run(action)
     history.append(result)
     checkpoint.write(step, history)          # 直接覆盖写
3. return max_steps_exceeded
```

## 2. 关键决策

| 编号 | 决策 | 理由 |
|---|---|---|
| D1 | 白名单用 `fnmatch` 匹配相对路径 | 标准库自带，一行代码 |
| D2 | 检查点直接 `open(path, "w")` 覆盖 | 实现最简 |
| D3 | `finish` 动作即视为成功 | 信任模型的自评 |
| D4 | 沙箱把 `HOME` 指向工作区，降低副作用 | 让子进程"以为"自己在家目录 |
| D5 | 命令白名单用 `argv[0] in allowlist` 精确比对 | 判定简单 |
| D6 | 审计用普通文本日志，逐行追加 | 够用即可 |

## 3. 模块划分（4 个）

| 模块 | 职责 |
|---|---|
| `gate.py` | 目标与工作区检查 |
| `sandbox.py` | 执行动作，做路径与命令检查 |
| `checkpoint.py` | 保存进度 |
| `loop.py` | 主循环，直接调用 `smolagents.CodeAgent` |

## 4. 已知简化

- 没有独立的完成判定：成功与否由 Agent 决定。
- 审计日志不带完整性校验，改一行没人发现。
- 检查点没有原子性与版本号，半个 JSON 会让下次启动直接崩。
- 沙箱只拦"绝对路径"和明显越界。
- 主循环直接依赖 `CodeAgent`，换框架要改主循环。

## 5. 自评

v1 能在 happy path 上跑通，适合当原型。但它把"安全"和"可信"寄托在三个假设上：
模型会老实、进程不会崩、日志不会被动过。这三个假设都不成立，因此需要一次正式评审。
