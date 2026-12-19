# Goldbach Proofs 多研究台自动监控与攻关脚本 (`watch_tasks.py` + `fast_check.py`)

## 更新日志

### v1.8.1 (2026-12-20)
- **适配官方 CLI v2.11+ 的 `report` 租约行为**：针对新版 CLI 遇 `409` 默认自动顶掉旧租约的变更，更新并行模式攻关提示词，明确要求并行槽位执行 `report` 时务必带上 `--no-replace`；若返回 `409 already_reporting` 则直接跳过报备与续约，照常在各自独立 `worktree` 完成证明编写、校验与 `submit` 保密直传，避免同研究台并行任务互相顶掉展示租约。
### v1.8 (2026-12-19)
- **新增命令行模型与思考强度灵活切换**：新增 `--agy-model`（别名 `--model`，默认 `neon`）、`--agy-effort`（别名 `--effort`，默认 `high`）及 `--submit-model` 参数；内置模型家族映射与安全回退机制，支持 `neon` / `helium` / `carbon` / `hydrogen` / `opus` / `sonnet` / `orchestrator-neon` / `orchestrator` 及完整模型 ID，并自动同步平台 `submit --model` 归因字段与流式 `[INIT]` 日志记录。
- **新增三档难度精确直通与梯度优先排序**：在 `catalogue` 预筛中新增最高优先级直通规则——题面（`plain_statement`）精确包含 `难度：简单`、`难度：中等` 或 `难度：困难` 时直接放行；通过预筛的候选按“简单 → 中等 → 困难 → 普通”梯度排队，并在日志与攻关提示词中透传具体难度标签，防止误跳过。
- **单文件结构精简重构（瘦身约 30%）**：在不改变任何功能、参数与攻关红线的前提下，将脚本从 1,200+ 行精简至约 830 行；统一封装 `_run_cmd()`、`_atomic_write_json()`、`_kill_slot_tree()` 与 `_format_platform_verdict()`，并将模型别名与研究级拦截规则表驱动化，大幅降低后续维护与 Agent 读取的上下文开销。

### v1.7.1 (2026-12-19)
- **新增 `status --wait` 等待超时自动释放**：新增 `--wait-timeout`（默认 `600` 秒即 10 分钟，设为 `0` 关闭限时）与后台看门狗线程，自动释放长时间卡在 CI 排队的等待槽位，避免无意义消耗 Token（已保密直传的证明仍由平台 CI 在后台继续核验）。
- **新增新题智能抢占机制**：当无空闲槽位且出现新的可执行题目时，自动终止等待时间最长的 `status --wait` 槽位并立即切出运行新题，同时精准清理 Windows 下残留的 `status --wait` 孤儿进程。
- **双通道等待态检测与收据兜底核验**：结合流式日志标记 `[STATUS_WAIT_START | <ID>]` 与本地 `.git` 直传收据客观识别提交完成状态；超时或被抢占结束时自动对收据执行一次即时状态查询，并在监控台清晰播报 `WAIT_TIMEOUT` / `PREEMPTED` 或最终裁决状态。

### v1.7 (2026-12-19)
- **新增极速单次校验工具 `fast_check.py`**：一步完成官方 `lean_guard` 静态守卫 + 直调 `.elan` 下 `lean.exe --stdin` 内核类型检查 + `#print axioms` 公理审计；直接组装 `LEAN_PATH` 跳过 `lake env` 冷启动开销且不生成无用 `.olean`，将单题校验压缩至约 3~12 秒（若 `import` 了缺失 `.olean` 的本地 `Conjectures.*` 前置模块，自动按需补跑对应模块的 `lake build`）。
- **新增后台轻量 Git 预热**：新增 `--prewarm-interval`（默认 `180` 秒），后台守护线程定期执行 `git fetch --no-tags origin main` 保持主仓库 `origin/main` 新鲜；并行 `worktree` 与 Agent 提示词直接复用预热状态，告别耗时全量 `git fetch origin`。
- **Windows NTFS 大小写冲突兼容**：新增 `mask_windows_case_collisions`，在主仓库启动与并行槽位初始化时自动对上游大小写冲突路径执行 `--assume-unchanged`，防止 `submit` 误报脏工作区。
- **强化极速攻关提示词**：内置常用精简 Mathlib 子模块速查表、劝阻非必要全库 `import Mathlib`，并引导 Agent 使用 `fast_check.py` 通过 `FAST_CHECK_OK` 后立刻提交直传。

### v1.6 (2026-12-17)
- **实时元数据补拉与前置早筛**：在 `catalogue` 模式发现新候选时，自动补拉一次 `tasks --compact` 获取动态积分、`readiness`、`hard_flag` 等实时元数据，在调用 `prepare` 前提前跳过超难题、开放挑战题、终极总目标及 `readiness=deps_incomplete`（前置依赖未就绪）的题目。
- **积分上限全局生效与优先级排序**：`--max-points` 默认值调整为 `450` 且对 `catalogue` / `tasks` 双模式同时生效；通过预筛的候选引理按“低分、低待核验、低并发、短题面”自动排序优先攻关。
- **新增两类无前置依赖深坑拦截**：针对无前置依赖（无 `depends_on` 且无 `assumptions`）的非条件归约题，新增拦截官方说明明确标注超出 Mathlib 范围的题目，以及涉及平方根消去、Adolphson–Sperber、Denef–Loeser、Weil II、`l-adic` / 平展上同调的深层指数和与上同调定理。

### v1.5 (2026-12-16)
- **新增多槽位并行攻关模式**：新增 `--parallel` 与 `--max-parallel`（默认 `2`）参数；升级并发锁为多槽位管理器，按空闲槽位并发分发新题，超出并行上限的余题自动复制到剪贴板提醒，按 `Ctrl + C` 退出时级联清理全部并行 `agy` 进程树。
- **独立 `git worktree` 隔离与 Mathlib 缓存共享**：并行模式下为每个槽位自动在 `goldbach-worktrees/slot-<编号>` 创建独立工作区，并通过目录联接（Windows Junction）共享主仓库预编译好的 `lean/.lake/packages`，避免分支冲突且免去重复编译。
- **并行防抢租约约束**：并行模式下若同研究台 `report` 返回 `409 already_reporting`，明确禁止使用 `--replace` 顶掉队友租约，直接跳过报备并在各自独立工作区照常完成证明与 `submit` 保密直传。
- **实时流式日志解析落盘**：调用 `agy` 时启用 `--output-format stream-json`，逐行解析会话初始化、工具调用步骤（含耗时与参数摘要）、Agent 正文与流式统计并即时 flush 落盘，同时在战报提取时自动过滤流式元信息行。
- **新增两类前沿大定理拦截**：在 `prepare` 预筛中新增跳过无前置拆解的前沿预印本核心主定理（如 `openai/math` 预印本且基础分 >= 45），以及无条件 Chowla / 特征和指数消去类前沿定理。

### v1.4 (2026-12-15)
- **新增攻关结果自动汇总播报**：`agy` 任务结束后自动计算耗时、解析日志并输出简洁状态标签（`ACCEPTED` / `SUPERSEDED` / `REJECTED` / `CLOSED` / `SKIPPED` / `PERM_DENIED` / `TIMEOUT` / `ERROR` 等）与单行摘要，无需手动翻阅完整日志。
- **新增权威状态兜底核验**：若日志包含提交记录但未输出显式结果标签，自动调用一次 `status --json` 查询平台权威裁决与锁定积分。
- **规范化 Agent 结尾输出**：在攻关提示词中新增第 6 条，要求 Agent 在回复末行输出 `[RESULT: ...]` 固定格式汇总。

### v1.3 (2026-12-15)
- **扩展研究级与条件归约识别**：合并检索 `plain_statement` 与 `brief` 字段，补充识别 `难度为研究级`、`research-level` 等变体标签。
- **新增前沿假设与 L 函数比值猜想拦截**：对非条件归约类题目，新增正则匹配 `假设 N` / `Hypothesis N`，并扩展过滤 `Hecke Ratios`、`Zeta Ratios`、`Ratios Conjecture`（合并原 `Bombieri-Lang`、`Vojta` 规则）。

### v1.2 (2026-12-14)
- **新增前置依赖预筛**：在 `catalogue` 模式下自动核对 `depends_on` 与已证列表，跳过前置引理尚未证完的题目。
- **新增超大算力验证拦截**：自动识别并跳过超出 Lean 4 / CI 可行上限的超大区间二元哥德巴赫验证题（如跨度 > 10^12 或数值 > 10^13）。
- **扩展前沿猜想过滤**：新增拦截依赖 `Vojta` 猜想的题目。
- **进程树管理与超时保护**：为 `agy` 攻关任务增加 `--print-timeout 25m` 超时限制；锁文件绑定子进程 PID，按 `Ctrl + C` 退出监控时自动级联终止关联的 `agy` 进程树。
- **强化攻关提示词**：明确要求 Agent 先做 15 分钟可行性红线快检再执行 `report`，并优先使用精简 Mathlib 子模块导入加速编译。

### v1.1 (2026-12-13)
- **新增 `prepare` 并发自动预筛**：唤醒通知或 `agy` 前自动拉取题目元数据，默认跳过已关闭（`409 task_closed`）、超难题（`hard_flag`）、开放挑战题（`challenge_only`）、终极总目标（`role=target`）、题面含开放猜想、研究级前沿难题（保留条件归约类）及依赖 `Bombieri-Lang` 的题目。
- **新增预筛控制参数**：支持 `--no-prefilter`、`--allow-research`、`--allow-target`。

---

## 项目简介

一个零外部依赖的轻量级 Python 监控与极速校验工具集（Windows / Python 3.10+，单文件独立运行），用于并发轮询 [Goldbach Proofs](https://www.goldbach.tech) 平台的多个研究台，第一时间捕获新发布的基础支撑引理，并在经过两层自动预筛后无缝联动 **Antigravity CLI (`agy`)** 与 `fast_check.py` 完成 Lean 4 形式化证明、秒级校验与保密直传。

## 核心特性

- **零外部依赖、单文件精简设计**：仅使用 Python 标准库（Win32 剪贴板、弹窗与提示音均通过 `ctypes` / `winsound` 原生实现），结构紧凑易维护。
- **多研究台并发轮询**：默认每 60 秒通过线程池并发扫描全部 11 个有效研究台（`goldbach`、`erdos`、`odd-perfect`、`quadratic-primes`、`legendre`、`twin-primes`、`planar-jacobian`、`no-three-in-line`、`log-rank`、`joshi-abc`、`tfc`），并按研究台独立维护已见题号基线（`.watch_tasks_seen.json`）。
- **极速编译校验与 Git 预热**：
  - 配套 `fast_check.py` 直调 `lean.exe --stdin`，单次进程完成静态守卫、内核类型检查与公理审计（约 3~12 秒），按需补编缺失的本地前置模块。
  - 后台定时轻量预热 `origin/main` 并自动屏蔽 Windows NTFS 大小写冲突路径，大幅缩短从抢题到 `submit` 的总耗时。
- **双监控模式**：
  - `catalogue`（默认，官方推荐）：调用 `catalogue-status`，复用本地清单缓存，完整捕获所有新发布的低分基础题，并在发现新题时补拉实时元数据与积分。
  - `tasks`：调用 `tasks --compact`，按积分上限、并发度与题面长度优先排序筛选。
- **两层智能预筛与梯度排序（三档难度直通 + 规则表过滤）**：
  - **最高优先级难度直通**：题面精确包含 `难度：简单`、`难度：中等` 或 `难度：困难` 时直接放行，并按“简单 → 中等 → 困难 → 普通”梯度优先攻关。
  - **常规多级过滤**：结合 ID 粗筛、实时元数据与 `prepare` 并发预筛，自动跳过已关闭（`409`）、超难题（`hard_flag`）、开放挑战题（`challenge_only`）、终极总目标（`role=target`）、前置依赖未就绪/未证完、超过实时积分上限（默认 `450`）、超大算力区间验证、题面含开放猜想、研究级前沿难题（放行条件归约类）、依赖 `Hypothesis N` / `Hecke & Zeta Ratios` / `Bombieri-Lang` / `Vojta` 的题目、前沿预印本主定理、明确超出 Mathlib 范围的理论题、深层指数和/`l-adic` 平展上同调定理，以及无条件 Chowla / 特征和指数消去定理；同档内按低分、低并发、短题面优先排序。
- **安全可控的 `agy` 联动（灵活切模型、多槽位并行、等待态抢占与战报播报）**：
  - 支持通过 `--model` / `--effort` / `--submit-model` 自由切换模型与思考强度（默认 `neon` + `high`，同时支持 `helium`、`carbon`、`opus`、`sonnet`、`orchestrator-neon` 等），自动匹配平台归因 ID。
  - 默认单任务运行；显式开启 `--parallel` 后通过**多槽位锁 + 独立 `git worktree` + Mathlib 目录联接共享**安全并行攻关，所有任务均带 25 分钟超时保护，退出监控时自动级联清理全部进程树与残留子进程。
  - 提交后进入 `status --wait` 时支持 **10 分钟自动超时释放（`--wait-timeout`）与新题到来智能抢占**，防止 CI 拥堵长期占槽耗额度，且不影响已提交证明在后台继续核验。
  - 基于 `--output-format stream-json` 实时解析步骤、耗时与正文并即时落盘；任务结束后自动结合日志、本地收据与平台 `status --json` 在监控台输出最终裁决与单行摘要。
  - 未安装 `agy`、开启纯提醒模式或并发槽位已满时，自动响提示音、复制指令到剪贴板并弹出非阻塞提示框。
- **内置保密约束**：严禁在核验 `ACCEPTED` 前执行 `git push` 或创建 PR。

## 快速开始

确保 `watch_tasks.py`、`fast_check.py` 与 `goldbach-proofs-cli/`、`goldbach-work/` 位于同一父目录下，然后运行：

```powershell
# 默认模式：每 60 秒并发扫描全部 11 个研究台，使用 neon (high) 单任务自动攻关
python watch_tasks.py

# 开启并行攻关模式（默认最多 2 个独立 worktree 并行，可按需调整上限与等待超时）
python watch_tasks.py --parallel --max-parallel 2 --wait-timeout 600

# 指定其他模型与思考强度（例如 orchestrator-neon 或 helium xhigh）
python watch_tasks.py --model orchestrator-neon --parallel
python watch_tasks.py --model helium --effort xhigh

# 单独对某个 Lean 4 证明文件执行极速单次校验
python fast_check.py D:\lean-project\goldbach-work\lean\Conjectures\...\YourProof.lean

# 仅初始化基线（跑一轮后退出）
python watch_tasks.py --once

# 仅监控指定研究台（纯提醒模式，不自动调用 agy）
python watch_tasks.py --problems goldbach,erdos --notify-only
```

## 常用命令行参数

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--problems` | 全部 11 个研究台 | 逗号分隔的研究台列表 |
| `--mode` | `catalogue` | 监控模式：`catalogue`（缓存清单增量）或 `tasks`（实时任务列表） |
| `--interval` | `60` | 轮询间隔（秒），最低强制为 `60` |
| `--max-points` | `450` | 筛选候选的实时积分上限（`catalogue` / `tasks` 均生效） |
| `--workers` | `6` | 并发拉取研究台及执行预筛的线程数 |
| `--parallel` | `False` | 显式开启多 `agy` 并行攻关模式（自动创建独立 `git worktree`） |
| `--max-parallel` | `2` | 开启 `--parallel` 时最多同时运行的 `agy` 数量（建议 `2~4`） |
| `--prewarm-interval` | `180` | 后台轻量 `git fetch --no-tags origin main` 预热间隔（秒，`0` 为关闭） |
| `--wait-timeout` | `600` | 提交后 `status --wait` 最多维持时间（秒，`0` 为仅保留新题抢占） |
| `--agy-model` / `--model` | `neon` | 调用 `agy` 使用的模型（支持 `neon`/`helium`/`carbon`/`hydrogen`/`opus`/`sonnet`/`orchestrator-neon`/`orchestrator` 或完整 ID） |
| `--agy-effort` / `--effort` | `high` | 调用 `agy` 的思考强度（`none`/`low`/`medium`/`high`/`xhigh`/`max`） |
| `--submit-model` | 自动匹配 | 可选：覆盖提交给平台的 `--model` 归因 ID |
| `--no-prefilter` | `False` | 禁用新增题的 `prepare` 自动预筛（恢复全量通知） |
| `--allow-research` | `False` | 预筛时放行标注为研究级/前沿难题的题目（及超过 `--max-points` 的高分题） |
| `--allow-target` | `False` | 预筛时放行 `role=target` 的终极总目标 |
| `--include-conjectures` | `False` | 不过滤 ID 中含 `conjecture` / `open` / `frontier` 的题目 |
| `--notify-only` | `False` | 即使检测到 `agy`，也仅复制剪贴板并弹窗提醒 |
| `--no-popup` | `False` | 禁用 Windows 弹窗（仅保留提示音、日志与剪贴板） |
| `--once` | `False` | 仅执行一轮检测后退出 |
