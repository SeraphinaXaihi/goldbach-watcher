# Goldbach Proofs 多研究台自动监控与攻关脚本 (`watch_tasks.py`)

一个零外部依赖的轻量级 Python 监控工具（Windows / Python 3.10+），用于并发轮询 [Goldbach Proofs](https://www.goldbach.tech) 平台的多个研究台，第一时间捕获新发布的基础支撑引理，并自动联动 **Antigravity CLI (`agy`)** 在后台完成 Lean 4 形式化证明与保密直传。

## 核心特性

- **零外部依赖**：仅使用 Python 标准库（Win32 剪贴板、弹窗与提示音均通过 `ctypes` / `winsound` 原生实现）。
- **多研究台并发轮询**：默认每 60 秒通过线程池并发扫描全部 11 个有效研究台，并按研究台独立维护已见题号基线（`.watch_tasks_seen.json`）。
- **双监控模式**：支持 `catalogue`（默认，官方推荐的缓存清单增量监控）与 `tasks`（按积分与并发度排序筛选）。
- **智能过滤**：默认过滤历史拆题（`-cut-`）及明显属于开放猜想/前沿题目的 ID。
- **无缝联动 Antigravity (`agy`)**：检测到 `agy` 时通过进程内锁 + 文件锁自动启动单并发后台攻关；未安装或锁占用时自动复制指令到剪贴板并弹窗提醒。
- **内置保密约束**：严禁在核验 `ACCEPTED` 前执行 `git push` 或创建 PR。

## 快速开始

确保 `watch_tasks.py` 与 `goldbach-proofs-cli/`、`goldbach-work/` 位于同一父目录下，然后运行：

```powershell
# 默认模式：每 60 秒并发扫描全部 11 个研究台
python watch_tasks.py

# 仅初始化基线（跑一轮后退出）
python watch_tasks.py --once

# 仅监控指定研究台（纯提醒模式，不自动调用 agy）
python watch_tasks.py --problems goldbach,erdos --notify-only
```
