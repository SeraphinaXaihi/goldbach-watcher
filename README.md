# Goldbach Proofs 多研究台自动监控与攻关脚本 (`watch_tasks.py`)

## 更新日志

### v1.4 (2026-12-15)
- **新增攻关结果自动汇总播报**：`agy` 任务结束后自动计算耗时、解析日志并输出简洁状态标签（`ACCEPTED` / `SUPERSEDED` / `REJECTED` / `CLOSED` / `SKIPPED` / `PERM_DENIED` / `TIMEOUT` / `ERROR` 等）与单行摘要，无需手动翻阅完整日志。
- **新增权威状态兜底核验**：若日志包含提交记录但未输出显式结果标签，自动调用一次 `status --json` 查询平台权威裁决与锁定积分。
- **规范化 Agent 结尾输出**：在攻关提示词中新增第 6 条，要求 Agent 在回复末行输出 `[RESULT: ...]` 固定格式汇总。

### v1.3 (2026-12-15)
- **扩展研究级与条件归约识别**：合并检索 `plain_statement` 与 `brief` 字段，补充识别 `难度为研究级`、`research-level` 等变体标签。
- **新增前沿假设与 L 函数比值猜想拦截**：对非条件归约类题目，新增正则匹配 `假设 N` / `Hypothesis N`，并扩展过滤 `Hecke Ratios`、`Zeta Ratios`、`Ratios Conjecture`（合并原 `Bombieri-Lang`、`Vojta` 规则）。

### v1.2 (2026-12-14)
- **新增前置依赖预筛**：在 `catalogue` 模式下自动核对 `depends_on` 与已证列表，跳过前置引理尚未证完的题目。
- **新增超大算力验证拦截**：自动识别并跳过超出 Lean 4 / CI 可行上限的超大区间二元哥德巴赫验证题（如跨度 $> 10^{12}$ 或数值 $> 10^{13}$）。
- **扩展前沿猜想过滤**：新增拦截依赖 `Vojta` 猜想的题目。
- **进程树管理与超时保护**：为 `agy` 攻关任务增加 `--print-timeout 25m` 超时限制；锁文件绑定子进程 PID，按 `Ctrl + C` 退出监控时自动级联终止关联的 `agy` 进程树。
- **强化攻关提示词**：明确要求 Agent 先做 15 分钟可行性红线快检再执行 `report`，并优先使用精简 Mathlib 子模块导入加速编译。

### v1.1 (2026-12-13)
- **新增 `prepare` 并发自动预筛**：唤醒通知或 `agy` 前自动拉取题目元数据，默认跳过已关闭（`409 task_closed`）、超难题（`hard_flag`）、开放挑战题（`challenge_only`）、终极总目标（`role=target`）、题面含开放猜想、研究级前沿难题（保留条件归约类）及依赖 `Bombieri-Lang` 的题目。
- **新增预筛控制参数**：支持 `--no-prefilter`、`--allow-research`、`--allow-target`。

---

## 项目简介

一个零外部依赖的轻量级 Python 监控工具（Windows / Python 3.10+），用于并发轮询 [Goldbach Proofs](https://www.goldbach.tech) 平台的多个研究台，第一时间捕获新发布的基础支撑引理，并在经过多级自动预筛后无缝联动 **Antigravity CLI (`agy`)** 在后台完成 Lean 4 形式化证明与保密直传。

## 核心特性

- **零外部依赖**：仅使用 Python 标准库（Win32 剪贴板、弹窗与提示音均通过 `ctypes` / `winsound` 原生实现）。
- **多研究台并发轮询**：默认每 60 秒通过线程池并发扫描全部 11 个有效研究台（`goldbach`、`erdos`、`odd-perfect`、`quadratic-primes`、`legendre`、`twin-primes`、`planar-jacobian`、`no-three-in-line`、`log-rank`、`joshi-abc`、`tfc`），并按研究台独立维护已见题号基线（`.watch_tasks_seen.json`）。
- **双监控模式**：
  - `catalogue`（默认，官方推荐）：调用 `catalogue-status`，复用本地清单缓存，完整捕获所有新发布的低分基础题。
  - `tasks`：调用 `tasks --compact`，按积分上限、并发度与题面长度优先排序筛选。
- **两级智能过滤（ID 粗筛 + `prepare` 并发预筛）**：
  - **ID 粗筛**：默认过滤历史拆题（`-cut-`）及含 `conjecture`、`-open`、`frontier`、`-research-` 的题号。
  - **`prepare` 并发预筛**：自动检查题目元数据与前置依赖，默认跳过已关闭（`409`）、超难题（`hard_flag`）、开放挑战题（`challenge_only`）、终极总目标（`role=target`）、前置依赖未证完、超大算力区间验证、题面含开放猜想、研究级前沿难题（放行条件归约类）以及依赖 `Hypothesis N`、`Hecke/Zeta Ratios`、`Bombieri-Lang`、`Vojta` 等前沿未证假设的题目。
- **安全可控的 `agy` 联动与战报播报**：
  - 通过**进程内锁 + 文件锁（绑定 `agy_pid`）**确保同一时刻仅运行一个带 25 分钟超时保护的 `agy --dangerously-skip-permissions -p` 后台攻关任务，退出监控时自动级联清理进程树。
  - 任务结束后自动解析日志与平台 `status --json`，在监控台直接输出耗时、最终裁决状态与单行摘要。
  - 未安装 `agy`、开启纯提醒模式或并发锁占用中，自动响提示音、复制指令到剪贴板并弹出非阻塞提示框。
- **内置保密约束**：严禁在核验 `ACCEPTED` 前执行 `git push` 或创建 PR。

## 快速开始

确保 `watch_tasks.py` 与 `goldbach-proofs-cli/`、`goldbach-work/` 位于同一父目录下，然后运行：

```powershell
# 默认模式：每 60 秒并发扫描全部 11 个研究台并启用全套自动预筛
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
