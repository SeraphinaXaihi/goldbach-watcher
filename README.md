# Goldbach Proofs 多研究台自动监控与攻关脚本 (`watch_tasks.py`)

一个零外部依赖的轻量级 Python 监控工具（Windows / Python 3.10+），用于并发轮询 [Goldbach Proofs](https://www.goldbach.tech) 平台的多个研究台，第一时间捕获新发布的基础支撑引理，并在经过自动预筛后无缝联动 **Antigravity CLI (`agy`)** 在后台完成 Lean 4 形式化证明与保密直传。

## 核心特性

- **零外部依赖**：仅使用 Python 标准库（Win32 剪贴板、弹窗与提示音均通过 `ctypes` / `winsound` 原生实现）。
- **多研究台并发轮询**：默认每 60 秒通过线程池并发扫描全部 11 个有效研究台（`goldbach`、`erdos`、`odd-perfect`、`quadratic-primes`、`legendre`、`twin-primes`、`planar-jacobian`、`no-three-in-line`、`log-rank`、`joshi-abc`、`tfc`），并按研究台独立维护已见题号基线（`.watch_tasks_seen.json`）。
- **双监控模式**：
  - `catalogue`（默认，官方推荐）：调用 `catalogue-status`，复用本地清单缓存，完整捕获所有新发布的低分基础题。
  - `tasks`：调用 `tasks --compact`，按积分上限、并发度与题面长度优先排序筛选。
- **两级智能过滤（ID 过滤 + `prepare` 自动预筛）**：
  - **ID 粗筛**：默认过滤历史拆题（`-cut-`）及含 `conjecture`、`-open`、`frontier`、`-research-` 的题号。
  - **`prepare` 并发预筛**：对新发现的候选引理自动调用 `prepare` 检查元数据，默认跳过已关闭（`409 task_closed`）、超难题（`hard_flag`）、开放挑战题（`challenge_only`）、终极总目标（`role=target`）、题面含开放猜想、标注为研究级前沿难题（保留条件归约类题目）以及依赖 Bombieri–Lang 等未形式化前沿猜想的题目，避免无效提醒与额度消耗。
- **无缝联动 Antigravity (`agy`)**：
  - 检测到本机已安装 `agy` 时，通过**进程内锁 + 文件锁**确保同一时刻仅运行一个 `agy --dangerously-skip-permissions -p` 后台攻关任务，独立日志保存在 `watch_tasks_logs/`。
  - 若未安装 `agy`、开启了纯提醒模式或并发锁占用中，自动响提示音、将完整抢题指令写入 Windows 剪贴板并弹出非阻塞提示框。
- **内置保密约束**：严禁在核验 `ACCEPTED` 前执行 `git push` 或创建 PR。

## 快速开始

确保 `watch_tasks.py` 与 `goldbach-proofs-cli/`、`goldbach-work/` 位于同一父目录下，然后运行：

```powershell
# 默认模式：每 60 秒并发扫描全部 11 个研究台并启用 prepare 自动预筛
python watch_tasks.py

# 仅初始化基线（跑一轮后退出）
python watch_tasks.py --once

# 仅监控指定研究台（纯提醒模式，不自动调用 agy）
python watch_tasks.py --problems goldbach,erdos --notify-only

# 放行研究级题目或关闭自动预筛
python watch_tasks.py --allow-research
python watch_tasks.py --no-prefilter
```

## 常用命令行参数

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--problems` | 全部 11 个研究台 | 逗号分隔的研究台列表 |
| `--mode` | `catalogue` | 监控模式：`catalogue`（缓存清单增量）或 `tasks`（实时任务列表） |
| `--interval` | `60` | 轮询间隔（秒），最低强制为 `60` |
| `--workers` | `6` | 并发拉取研究台及执行预筛的线程数 |
| `--no-prefilter` | `False` | 禁用新增题的 `prepare` 自动预筛（恢复全量通知） |
| `--allow-research` | `False` | 预筛时放行标注为研究级/前沿难题的题目 |
| `--allow-target` | `False` | 预筛时放行 `role=target` 的终极总目标 |
| `--include-conjectures` | `False` | 不过滤 ID 中含 `conjecture` / `open` / `frontier` 的题目 |
| `--notify-only` | `False` | 即使检测到 `agy`，也仅复制剪贴板并弹窗提醒 |
| `--no-popup` | `False` | 禁用 Windows 弹窗（仅保留提示音、日志与剪贴板） |
| `--once` | `False` | 仅执行一轮检测后退出 |
