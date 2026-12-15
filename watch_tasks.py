#!/usr/bin/env python3
"""多研究台新题监控脚本（Windows / Python 3.10+ 零外部依赖）。

特性：
1. 默认每 60 秒检查一次全部 11 个有效研究台，并自动设置 GOLDBACH_SITE=https://www.goldbach.tech。
2. 支持两种监控模式：
   - catalogue（默认，官方 join-zh.txt 推荐）：调用 `catalogue-status --problem <desk>`，
     复用本地清单缓存，且能捕获所有新发布的低分/基础题（避免 `tasks --limit` 因高分排序漏掉新题）。
   - tasks：直接调用 `tasks --problem <desk> --compact --limit <N>`，按低分/非 cut/非超难题筛选。
3. 使用线程池并发轮询多研究台，单轮检查仅需数秒；按研究台独立维护已见题号基线。
4. 发现新候选引理时：
   - 响 Windows 提示音并打印带时间戳日志；
   - 若本机检测到 `agy`（Antigravity CLI），通过文件锁 + 内存并发锁保证同一时刻仅启动一个
     `agy --dangerously-skip-permissions -p` 攻关任务，并在提示词中显式传入 `--problem <desk>`；
   - 若本机未安装 `agy`（或并发锁占用中），自动将抢题指令复制到 Windows 剪贴板并弹出非阻塞提示框。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import winsound
except ImportError:  # 非 Windows 兜底
    winsound = None  # type: ignore[assignment]


SCRIPT_DIR = Path(__file__).resolve().parent
CLI_SCRIPT = SCRIPT_DIR / "goldbach-proofs-cli" / "goldbach_cli.py"
WORK_DIR = SCRIPT_DIR / "goldbach-work"
STATE_FILE = SCRIPT_DIR / ".watch_tasks_seen.json"
LOCK_FILE = SCRIPT_DIR / ".watch_tasks_agy.lock"
LOG_DIR = SCRIPT_DIR / "watch_tasks_logs"
DEFAULT_SITE = "https://www.goldbach.tech"

DEFAULT_PROBLEMS = (
    "goldbach",
    "erdos",
    "odd-perfect",
    "quadratic-primes",
    "legendre",
    "twin-primes",
    "planar-jacobian",
    "no-three-in-line",
    "log-rank",
    "joshi-abc",
    "tfc",
)

# 默认过滤掉明显属于历史拆题或开放猜想的 ID 关键词
EXCLUDED_ID_SUBSTRINGS = (
    "-cut-",
    "conjecture",
    "-open",
    "frontier",
    "-research-",
)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{now_str()}] {msg}", flush=True)


def build_cli_env(site: str) -> dict[str, str]:
    env = os.environ.copy()
    env["GOLDBACH_SITE"] = site.rstrip("/")
    return env


def find_agy_executable() -> str | None:
    """检查 PATH 及 Windows 默认安装目录是否存在 agy。"""
    found = shutil.which("agy")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        default_win = Path(local_app_data) / "agy" / "bin" / "agy.exe"
        if default_win.is_file():
            return str(default_win)
    home_bin = Path.home() / ".local" / "bin" / "agy"
    if home_bin.is_file():
        return str(home_bin)
    return None


def beep_alert() -> None:
    """发出 Windows 提示音。"""
    if winsound is not None:
        try:
            winsound.Beep(1046, 180)
            winsound.Beep(1318, 240)
            return
        except RuntimeError:
            try:
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                return
            except RuntimeError:
                pass
    print("\a", end="", flush=True)


def copy_to_clipboard_windows(text: str) -> bool:
    """使用 Win32 API (CF_UNICODETEXT) 将 UTF-16 文本写入 Windows 剪贴板，避免中文乱码。"""
    if os.name != "nt":
        return False
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p

    data = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        return False
    hmem = None
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            return False
        hmem = None  # 所有权已移交剪贴板
        return True
    finally:
        if hmem:
            kernel32.GlobalFree(hmem)
        user32.CloseClipboard()


def popup_alert_async(title: str, message: str) -> None:
    """在后台线程弹出非阻塞 Windows 提示框，不阻塞主监控循环。"""
    if os.name != "nt":
        return

    def _show() -> None:
        try:
            MB_OK = 0x0
            MB_ICONINFORMATION = 0x40
            MB_TOPMOST = 0x40000
            ctypes.windll.user32.MessageBoxW(
                None, message, title, MB_OK | MB_ICONINFORMATION | MB_TOPMOST
            )
        except Exception as exc:
            log(f"弹窗提示失败: {exc}")

    threading.Thread(target=_show, daemon=True).start()


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        SYNCHRONIZE = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class AgyConcurrencyGuard:
    """进程内锁 + 文件锁，确保同一时间只运行一个 agy 攻关任务，并支持退出时级联终止 agy 进程树。"""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._thread_lock = threading.Lock()
        self._active_task: str | None = None
        self._active_proc: subprocess.Popen[str] | None = None

    def _write_lock(self, task_id: str, agy_pid: int | None = None) -> None:
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "task_id": task_id,
            "started_at": now_str(),
        }
        if agy_pid is not None:
            payload["agy_pid"] = agy_pid
        tmp = self._lock_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._lock_path)

    def try_acquire(self, task_id: str) -> bool:
        with self._thread_lock:
            if self._active_task is not None:
                return False
            if self._lock_path.exists():
                try:
                    info = json.loads(self._lock_path.read_text(encoding="utf-8"))
                    pid = int(info.get("pid", 0))
                    agy_pid = int(info.get("agy_pid", 0) or 0)
                    if is_pid_alive(pid) or is_pid_alive(agy_pid):
                        return False
                except (OSError, ValueError):
                    pass
                self._lock_path.unlink(missing_ok=True)
            self._write_lock(task_id)
            self._active_task = task_id
            return True

    def bind_process(self, proc: subprocess.Popen[str]) -> None:
        with self._thread_lock:
            self._active_proc = proc
            if self._active_task is not None:
                self._write_lock(self._active_task, agy_pid=proc.pid)

    def terminate_active(self) -> None:
        with self._thread_lock:
            proc = self._active_proc
            task = self._active_task
        if proc is not None and proc.poll() is None:
            log(f"正在结束关联的 agy 进程树（PID={proc.pid}, task={task}）...")
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=15,
                    )
                else:
                    proc.terminate()
            except Exception as exc:
                log(f"结束 agy 进程树失败（PID={proc.pid}）: {exc}")
        self.release()

    def release(self) -> None:
        with self._thread_lock:
            self._active_task = None
            self._active_proc = None
            self._lock_path.unlink(missing_ok=True)

    @property
    def active_task(self) -> str | None:
        with self._thread_lock:
            return self._active_task


def load_seen_state(path: Path) -> dict[str, set[str]]:
    """加载各研究台已记录题号；自动兼容旧版单研究台 seen_ids 格式。"""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        by_problem = data.get("seen_by_problem")
        if isinstance(by_problem, dict):
            return {
                str(prob): {str(x) for x in ids}
                for prob, ids in by_problem.items()
                if isinstance(ids, list)
            }
        # 兼容旧版格式
        legacy_ids = data.get("seen_ids")
        if isinstance(legacy_ids, list):
            legacy_prob = str(data.get("problem") or "goldbach")
            return {legacy_prob: {str(x) for x in legacy_ids}}
    except (OSError, ValueError) as exc:
        log(f"警告：读取历史记录 {path.name} 失败，将重新建立基线（{exc}）")
    return {}


def save_seen_state(path: Path, seen_by_problem: dict[str, set[str]], mode: str) -> None:
    counts = {prob: len(ids) for prob, ids in sorted(seen_by_problem.items())}
    payload = {
        "mode": mode,
        "updated_at": now_str(),
        "total_count": sum(counts.values()),
        "counts": counts,
        "seen_by_problem": {
            prob: sorted(ids) for prob, ids in sorted(seen_by_problem.items())
        },
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def run_goldbach_cli(
    cli_args: list[str],
    site: str,
    timeout: int = 60,
    cwd: Path | None = None,
) -> dict[str, Any]:
    cmd = [sys.executable, str(CLI_SCRIPT), *cli_args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=build_cli_env(site),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"CLI 执行失败 (exit={proc.returncode}): {err}")
    return json.loads(proc.stdout)


def evaluate_gap_prefilter(
    gap: dict[str, Any],
    *,
    proved_ids: set[str] | None = None,
    allow_research: bool = False,
    allow_target: bool = False,
) -> tuple[bool, str]:
    """根据 prepare 返回的 gap 元数据判断是否值得唤醒通知 / agy。"""
    if gap.get("hard_flag"):
        return False, "已标记超难题(hard_flag)"
    if gap.get("challenge_only"):
        return False, "开放挑战题(challenge_only)"

    role = str(gap.get("role") or "").strip().lower()
    if not allow_target and role == "target":
        return False, "终极总目标(role=target)"

    # 若前置依赖中存在尚未证完的题目，说明当前尚不具备直接装配条件
    deps = gap.get("depends_on") or []
    if proved_ids is not None and isinstance(deps, list) and deps:
        unproved = [str(d) for d in deps if str(d) not in proved_ids]
        if unproved:
            return False, f"前置依赖未证完({', '.join(unproved[:3])})"

    plain = gap.get("plain_statement")
    if isinstance(plain, dict):
        plain_zh = str(plain.get("zh") or "")
        plain_en = str(plain.get("en") or "")
    else:
        plain_zh = str(plain or "")
        plain_en = ""
    plain_low = f"{plain_zh}\n{plain_en}".lower()

    brief = gap.get("brief")
    if isinstance(brief, dict):
        brief_low = f"{brief.get('zh') or ''}\n{brief.get('en') or ''}".lower()
    else:
        brief_low = str(brief or "").lower()

    stmt = str(gap.get("statement") or "")
    stmt_low = stmt.lower()
    tid_low = str(gap.get("id") or "").lower()

    # 拦截超出 Lean 4 / CI 物理算力上限的超大区间二元哥德巴赫验证题
    # （例如 [6.25e11, 4e18] 内全部偶数写成两素数之和）
    is_binary_goldbach_range = (
        ("p.prime" in stmt_low and "q.prime" in stmt_low and "p + q = n" in stmt_low)
        or ("两个素数之和" in plain_zh and "区间" in plain_zh)
        or ("sum of two primes" in plain_low and "interval" in plain_low)
        or ("finite-standard-middle" in tid_low)
    )
    if is_binary_goldbach_range:
        nums = [int(x) for x in re.findall(r"\b\d{10,}\b", stmt)]
        if nums:
            span = (max(nums) - min(nums)) if len(nums) >= 2 else max(nums)
            if max(nums) > 10**13 or span > 10**12:
                return False, f"超大算力区间验证(跨度约 {span:.2e}，超出 CI 可行上限)"

    if not allow_research:
        combined_low = f"{plain_low}\n{brief_low}"
        if any(k in plain_low for k in ("猜想", "conjecture", "open problem", "未解决")):
            return False, "题面含开放猜想"
        is_conditional_reduction = any(
            k in combined_low for k in ("条件归约", "conditional reduction")
        )
        is_research_tagged = any(
            k in combined_low
            for k in (
                "【难度：研究级】",
                "【难度：研究】",
                "难度为研究级",
                "difficulty: research-level",
                "difficulty: research]",
                "research-level",
                "研究级",
            )
        )
        if is_research_tagged and not is_conditional_reduction:
            return False, "标注为研究级前沿难题"
        if not is_conditional_reduction and (
            re.search(r"(?:假设\s*\d|hypothesis\s+\d)", combined_low)
            or any(
                k in combined_low
                for k in (
                    "hecke ratios",
                    "zeta ratios",
                    "ratios conjecture",
                    "bombieri–lang",
                    "bombieri-lang",
                    "vojta",
                )
            )
        ):
            return False, "前沿未证假设/L函数比值猜想"

    return True, "通过预筛"


def prefilter_candidate(
    problem: str,
    task_id: str,
    site: str,
    *,
    proved_ids: set[str] | None = None,
    allow_research: bool = False,
    allow_target: bool = False,
) -> tuple[bool, str, dict[str, Any] | None]:
    """对单道新题调用 prepare 并执行规则预筛。"""
    try:
        data = run_goldbach_cli(
            ["prepare", task_id, "--problem", problem],
            site=site,
            timeout=30,
            cwd=WORK_DIR,
        )
    except Exception as exc:
        msg = str(exc)
        if "task_closed" in msg or "(409)" in msg:
            return False, "已关闭(409 task_closed)", None
        return False, f"prepare异常({msg[:100]})", None

    gap = data.get("gap") if isinstance(data.get("gap"), dict) else data
    if not isinstance(gap, dict):
        return False, "prepare返回格式异常", None
    ok, reason = evaluate_gap_prefilter(
        gap,
        proved_ids=proved_ids,
        allow_research=allow_research,
        allow_target=allow_target,
    )
    return ok, reason, gap


def prefilter_candidates_batch(
    problem: str,
    candidates: list[dict[str, Any]],
    args: argparse.Namespace,
    proved_ids: set[str] | None = None,
    max_checks: int = 20,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """并发对新发现的候选列表运行 prepare 预筛，返回 (通过列表, 被跳过列表[(id, reason)])。"""
    if args.no_prefilter or not candidates:
        return candidates, []

    to_check = candidates[:max_checks]
    passed_map: dict[str, dict[str, Any]] = {}
    skipped: list[tuple[str, str]] = []
    max_workers = max(1, min(args.workers, len(to_check)))

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_map = {
            pool.submit(
                prefilter_candidate,
                problem,
                c["id"],
                args.site,
                proved_ids=proved_ids,
                allow_research=args.allow_research,
                allow_target=args.allow_target,
            ): c
            for c in to_check
        }
        for fut in as_completed(fut_map):
            c = fut_map[fut]
            tid = c["id"]
            try:
                ok, reason, gap = fut.result()
            except Exception as exc:
                skipped.append((tid, f"预筛异常({exc})"))
                continue
            if not ok:
                skipped.append((tid, reason))
                continue
            enriched = dict(c)
            if gap:
                if enriched.get("points") is None:
                    enriched["points"] = gap.get("points_base")
                plain = gap.get("plain_statement")
                if isinstance(plain, dict):
                    enriched["plain_zh"] = str(plain.get("zh") or "")
                enriched["role"] = gap.get("role")
            passed_map[tid] = enriched

    passed = [passed_map[c["id"]] for c in to_check if c["id"] in passed_map]
    skipped.sort(key=lambda x: x[0])
    return passed, skipped


def is_candidate_id(task_id: str, include_conjectures: bool = False) -> bool:
    low = task_id.lower()
    if "-cut-" in low or low.startswith("l-goldbach-cut-"):
        return False
    if not include_conjectures:
        for kw in EXCLUDED_ID_SUBSTRINGS:
            if kw in low:
                return False
    return True


def fetch_poll_snapshot(
    mode: str,
    problem: str,
    limit: int,
    max_points: int,
    include_conjectures: bool,
    site: str,
) -> tuple[set[str], list[dict[str, Any]], set[str] | None]:
    """返回单个研究台的 (全量 ID 集合, 通过基础筛选的候选列表, 已证明 ID 集合或 None)。"""
    if mode == "catalogue":
        data = run_goldbach_cli(["catalogue-status", "--problem", problem], site=site)
        gaps = data.get("gaps") or []
        all_ids = {str(g["id"]) for g in gaps if isinstance(g, dict) and g.get("id")}
        proved_ids = {
            str(g["id"])
            for g in gaps
            if isinstance(g, dict) and g.get("id") and g.get("proved")
        }
        candidates: list[dict[str, Any]] = []
        for g in gaps:
            if not isinstance(g, dict):
                continue
            tid = str(g.get("id") or "")
            if not tid or g.get("proved") or g.get("generated"):
                continue
            if not is_candidate_id(tid, include_conjectures=include_conjectures):
                continue
            candidates.append({"id": tid, "points": None, "statement_chars": None})
        return all_ids, candidates, proved_ids

    # mode == "tasks"
    data = run_goldbach_cli(
        ["tasks", "--problem", problem, "--compact", "--limit", str(limit)],
        site=site,
    )
    tasks = data.get("tasks") or []
    all_ids = {str(t["id"]) for t in tasks if isinstance(t, dict) and t.get("id")}
    candidates = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "")
        if not tid or t.get("hard_flag") or t.get("challenge_only"):
            continue
        if not is_candidate_id(tid, include_conjectures=include_conjectures):
            continue
        pts = t.get("points")
        if isinstance(pts, int) and pts > max_points:
            continue
        candidates.append(
            {
                "id": tid,
                "points": pts,
                "statement_chars": t.get("statement_chars"),
                "reported_users": t.get("reported_users"),
                "pending_verifications": t.get("pending_verifications"),
                "track": t.get("track"),
            }
        )
    # 优先低分、低并发、短题面
    candidates.sort(
        key=lambda x: (
            x.get("points") if isinstance(x.get("points"), int) else 999999,
            x.get("pending_verifications") or 0,
            x.get("reported_users") or 0,
            x.get("statement_chars") or 999999,
        )
    )
    return all_ids, candidates, None


def build_attack_prompt(task_ids: list[str], problem: str, site: str) -> str:
    id_list = "、".join(task_ids[:5])
    first_id = task_ids[0]
    return (
        f"研究台 {problem} 刚刚出现通过预筛的新候选引理：{id_list}。\n"
        f"请立即在工作目录 {WORK_DIR} 中使用官方 CLI {CLI_SCRIPT}（环境变量 GOLDBACH_SITE={site}，所有命令均带上 --problem {problem}）按顺序处理：\n"
        f"1. 【必须先做可行性快检，严禁未评估就 report】对 {first_id} 运行 prepare <ID> --problem {problem} 核查冻结命题与依赖。"
        f"如果命中以下任一红线，立刻跳过并顺延列表下一题；若列表全部命中红线，则直接用中文简短说明原因并立刻结束退出（绝不报备、绝不写代码）：\n"
        f"   - 已关闭（409 task_closed）或带 hard_flag；\n"
        f"   - 属于无条件开放猜想（强哥德巴赫、Chowla、Morton-Silverman、全维 Merel、Vojta、Bombieri-Lang 等）或无前置拆解的前沿大定理；\n"
        f"   - 属于超出 Lean 4 / CI 算力与 16 MiB 体积上限的超大暴力验证（例如跨度 > 10^12 的强哥德巴赫偶数区间验证）；\n"
        f"   - 依赖的前置引理尚未在 origin/main 备齐且难以在 15 分钟内独立自证。\n"
        f"2. 只有确认该题具备 15 分钟内清晰可行的 Lean 4 证明路径后，才运行 report <ID> --problem {problem} 获取 lease_id，"
        f"并在实际研究进程存活期间每 60 秒运行 renew-report LEASE_ID --problem {problem}；\n"
        f"3. 从最新 origin/main 切出专用分支，优先使用精简 Mathlib 子模块导入加速编译，编写无 sorry、无新增公理且通过本地静态守卫与 lake build 编译的 Lean 4 证明并 git commit；\n"
        f"4. 使用 submit --problem {problem} --gap <ID> --model gemini-4-neon --harness antigravity --harness-version unknown 保密直传，"
        f"随后在同一提交运行 status --problem {problem} --gap <ID> --wait 查看权威核验裁决；\n"
        f"5. 严禁在核验 ACCEPTED 前执行 git push 到公开分支或创建 PR！\n"
        f"6. 最终回复的最后一行请务必用固定格式汇总结果（单行，便于监控台显示），例如：\n"
        f"   [RESULT: ACCEPTED | <ID> | points=<分>] 或 [RESULT: CLOSED | <ID> | 409 task_closed] "
        f"或 [RESULT: SUPERSEDED | <ID>] 或 [RESULT: REJECTED | <ID> | <原因>] 或 [RESULT: SKIPPED | <ID> | <原因>]"
    )


def _extract_summary_line(log_text: str) -> str:
    """从 agy 日志中提取最简洁的一行结论摘要。"""
    lines = [ln.strip() for ln in log_text.splitlines() if ln.strip()]
    # 过滤掉纯进度/分隔线
    useful = [
        ln
        for ln in lines
        if not ln.startswith(("root agent idle", "---", "===", "###", "> 注："))
    ]
    if not useful:
        return ""
    for ln in reversed(useful):
        if ln.startswith("[RESULT:"):
            return ln[:160]
    for ln in useful:
        if any(k in ln for k in ("ACCEPTED", "已关闭", "task_closed", "命中红线", "REJECTED", "superseded", "跳过")):
            return ln[:140]
    return useful[-1][:140]


def summarize_agy_outcome(
    problem: str,
    task_ids: list[str],
    rc: int,
    log_file: Path,
    site: str,
    elapsed_s: float,
) -> tuple[str, str]:
    """解析 agy 任务最终完成状态，返回 (简短状态标签, 一行中文说明)。"""
    try:
        log_text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""

    # 1. 优先识别显式 [RESULT: ...] 标签
    m_res = re.findall(r"\[RESULT:\s*([A-Z_]+)\s*\|\s*([^\]\n]+)\]", log_text)
    if m_res:
        tag, detail = m_res[-1]
        return tag.strip(), f"{detail.strip()}（耗时 {elapsed_s:.0f}s）"

    low = log_text.lower()

    # 2. 若日志提到 submit / submission_id，可向平台查一次权威 status --json
    if "submission" in low or "submit" in low or "accepted" in low or "superseded" in low:
        for tid in task_ids[:3]:
            if tid in log_text:
                try:
                    st = run_goldbach_cli(
                        ["status", "--problem", problem, "--gap", tid, "--json"],
                        site=site,
                        timeout=15,
                        cwd=WORK_DIR,
                    )
                    state = str(st.get("state") or "").lower()
                    pts = st.get("points")
                    reason = str(st.get("release_reason") or "")
                    if state == "accepted":
                        return "ACCEPTED", f"{tid} 权威核验通过！锁定积分={pts}（耗时 {elapsed_s:.0f}s）"
                    if state == "released" and reason == "superseded":
                        return "SUPERSEDED", f"{tid} 已被更早提交抢先通过（耗时 {elapsed_s:.0f}s）"
                    if state == "rejected":
                        return "REJECTED", f"{tid} 核验未通过（reason={reason or 'rejected'}，耗时 {elapsed_s:.0f}s）"
                except Exception:
                    pass

    # 3. 根据日志内容精准归类
    summary = _extract_summary_line(log_text)
    if re.search(r"accepted\s*\(accepted\)|\[leck\]\s*accepted|权威核验（\*{0,2}accepted\*{0,2}）|最终状态.*accepted", low):
        pts_m = re.search(r"锁定积分[^\d]{0,8}(\d+)|points[_ ]?locked[^\d]{0,8}(\d+)", low)
        pts_str = f"（+{pts_m.group(1) or pts_m.group(2)} 分）" if pts_m else ""
        return "ACCEPTED", f"权威核验通过{pts_str}（耗时 {elapsed_s:.0f}s） | {summary}"
    if "superseded" in low:
        return "SUPERSEDED", f"已被更早提交抢先通过（耗时 {elapsed_s:.0f}s） | {summary}"
    if re.search(r"\brejected\b|核验失败|核验未通过", low):
        return "REJECTED", f"核验未通过（耗时 {elapsed_s:.0f}s） | {summary}"
    if "task_closed" in low or "409" in low or "已关闭" in log_text:
        return "CLOSED", f"任务已被抢先关闭 (409 task_closed，耗时 {elapsed_s:.0f}s) | {summary}"
    if any(k in log_text for k in ("命中红线", "开放猜想", "已跳过", "跳过", "不可做")):
        return "SKIPPED", f"命中红线/主动跳过（耗时 {elapsed_s:.0f}s） | {summary}"
    if "no output produced" in low or "permission" in low:
        return "PERM_DENIED", f"权限/无头执行受阻（exit={rc}，耗时 {elapsed_s:.0f}s） | {summary}"
    if rc != 0:
        if "timeout" in low or "timed out" in low or elapsed_s >= 1490:
            return "TIMEOUT", f"执行超时中止（exit={rc}，耗时 {elapsed_s:.0f}s） | {summary}"
        return "ERROR", f"异常退出（exit={rc}，耗时 {elapsed_s:.0f}s） | {summary}"
    if not log_text.strip():
        return "EMPTY", f"无日志输出（exit={rc}，耗时 {elapsed_s:.0f}s）"
    return "DONE", f"已完成（exit={rc}，耗时 {elapsed_s:.0f}s） | {summary}"


def launch_agy_worker(
    agy_bin: str,
    problem: str,
    task_ids: list[str],
    prompt: str,
    guard: AgyConcurrencyGuard,
    site: str,
) -> None:
    lead_id = task_ids[0]
    if not guard.try_acquire(f"{problem}:{lead_id}"):
        log(f"并发锁占用中（当前正在攻关 {guard.active_task or '另一进程任务'}），跳过自动启动 agy，已改用剪贴板/提示通知。")
        copied = copy_to_clipboard_windows(prompt)
        log(f"抢题指令复制到剪贴板: {'成功' if copied else '失败'}")
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = LOG_DIR / f"{lead_id}_{ts}.log"

    def _run() -> None:
        log(f"启动 agy 自动攻关 [{problem}] {lead_id}，日志输出至: {log_file}")
        t_start = time.monotonic()
        try:
            with log_file.open("w", encoding="utf-8") as fh:
                proc = subprocess.Popen(
                    [
                        agy_bin,
                        "--dangerously-skip-permissions",
                        "--print-timeout",
                        "25m",
                        "-p",
                        prompt,
                    ],
                    cwd=str(SCRIPT_DIR),
                    env=build_cli_env(site),
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                guard.bind_process(proc)
                rc = proc.wait()
            elapsed_s = time.monotonic() - t_start
            status_tag, detail = summarize_agy_outcome(
                problem, task_ids, rc, log_file, site, elapsed_s
            )
            log(
                f"agy 任务结束 [{problem}] {lead_id} | 状态={status_tag} | {detail}\n"
                f"  日志: {log_file}"
            )
        except Exception as exc:
            log(f"启动或运行 agy 失败（[{problem}] {lead_id}）: {exc}")
        finally:
            guard.release()

    threading.Thread(target=_run, daemon=True).start()


def parse_problems(args: argparse.Namespace) -> list[str]:
    if args.problem:
        raw = args.problem
    elif args.problems:
        raw = args.problems
    else:
        return list(DEFAULT_PROBLEMS)
    items = [p.strip() for p in raw.split(",") if p.strip()]
    return items or list(DEFAULT_PROBLEMS)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="多研究台新题监控脚本（默认每 60 秒扫描全部 11 个有效研究台）。")
    parser.add_argument(
        "--problems",
        default=",".join(DEFAULT_PROBLEMS),
        help="逗号分隔的研究台列表，默认全部 11 个有效研究台",
    )
    parser.add_argument(
        "--problem",
        default=None,
        help="（兼容旧参数）若指定则仅监控该单个研究台（也支持逗号分隔）",
    )
    parser.add_argument(
        "--mode",
        choices=("catalogue", "tasks"),
        default="catalogue",
        help="catalogue=官方推荐的缓存清单增量监控（可捕获全部新题）；tasks=直接拉取 tasks --compact",
    )
    parser.add_argument("--limit", type=int, default=100, help="tasks 模式下的 --limit 参数，默认 100")
    parser.add_argument("--interval", type=int, default=60, help="轮询间隔（秒），默认 60")
    parser.add_argument("--max-points", type=int, default=500, help="tasks 模式下筛选候选的积分上限，默认 500")
    parser.add_argument("--workers", type=int, default=6, help="并发拉取研究台的线程数，默认 6")
    parser.add_argument("--site", default=DEFAULT_SITE, help=f"研究台 URL，默认 {DEFAULT_SITE}")
    parser.add_argument("--include-conjectures", action="store_true", help="不过滤 ID 中含 conjecture/open/frontier 的题目")
    parser.add_argument("--no-prefilter", action="store_true", help="禁用新增题的 prepare 自动预筛（恢复全量通知）")
    parser.add_argument("--allow-research", action="store_true", help="预筛时放行标注为研究级/前沿难题的题目")
    parser.add_argument("--allow-target", action="store_true", help="预筛时放行 role=target 的终极总目标")
    parser.add_argument("--notify-only", action="store_true", help="即使检测到 agy 也仅复制剪贴板并弹窗提醒")
    parser.add_argument("--no-popup", action="store_true", help="禁用 Windows 弹窗（仅提示音+日志+剪贴板）")
    parser.add_argument("--once", action="store_true", help="仅执行一轮检测后退出（用于初始化基线或测试）")
    return parser.parse_args()


def poll_all_problems(
    problems: list[str],
    args: argparse.Namespace,
) -> tuple[dict[str, tuple[set[str], list[dict[str, Any]], set[str] | None]], dict[str, str]]:
    results: dict[str, tuple[set[str], list[dict[str, Any]], set[str] | None]] = {}
    errors: dict[str, str] = {}
    max_workers = max(1, min(args.workers, len(problems)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_map = {
            pool.submit(
                fetch_poll_snapshot,
                args.mode,
                prob,
                args.limit,
                args.max_points,
                args.include_conjectures,
                args.site,
            ): prob
            for prob in problems
        }
        for fut in as_completed(fut_map):
            prob = fut_map[fut]
            try:
                results[prob] = fut.result()
            except Exception as exc:
                errors[prob] = str(exc)
    return results, errors


def main() -> int:
    args = parse_args()
    if not CLI_SCRIPT.is_file():
        log(f"错误：未找到官方 CLI 脚本 {CLI_SCRIPT}")
        return 1
    if args.interval < 60:
        log("警告：为遵守平台频率规范，已将轮询间隔下限修正为 60 秒。")
        args.interval = 60

    problems = parse_problems(args)
    agy_bin = find_agy_executable()
    log(
        f"监控启动 | problems={len(problems)} ({','.join(problems)}) | mode={args.mode} | "
        f"interval={args.interval}s | site={args.site} | "
        f"agy={'已找到: ' + agy_bin if agy_bin else '未安装（降级为剪贴板+弹窗）'}"
    )
    guard = AgyConcurrencyGuard(LOCK_FILE)
    seen_by_problem = load_seen_state(STATE_FILE)

    while True:
        try:
            t0 = time.monotonic()
            results, errors = poll_all_problems(problems, args)
            elapsed = time.monotonic() - t0
            for prob, err in errors.items():
                log(f"研究台 [{prob}] 检查异常（下一轮重试）: {err}")

            state_dirty = False
            initialized: list[str] = []
            triggered_count = 0
            prefilter_skipped_total = 0
            new_non_candidate_total = 0

            for prob in problems:
                if prob not in results:
                    continue
                all_ids, candidates, proved_ids = results[prob]
                if prob not in seen_by_problem:
                    seen_by_problem[prob] = set(all_ids)
                    state_dirty = True
                    initialized.append(f"{prob}={len(all_ids)}")
                    continue

                seen = seen_by_problem[prob]
                new_candidates = [c for c in candidates if c["id"] not in seen]
                new_all = all_ids - seen
                if new_all:
                    seen.update(new_all)
                    state_dirty = True
                if new_candidates:
                    passed, skipped = prefilter_candidates_batch(
                        prob, new_candidates, args, proved_ids=proved_ids
                    )
                    for stid, sreason in skipped:
                        prefilter_skipped_total += 1
                        log(f"[预筛跳过] [{prob}] {stid} | 原因: {sreason}")
                    if passed:
                        triggered_count += len(passed)
                        new_ids = [c["id"] for c in passed]
                        beep_alert()
                        log(f"[{prob}] 预筛通过 {len(new_ids)} 道新候选引理：{', '.join(new_ids[:8])}")
                        for c in passed[:8]:
                            summary = (c.get("plain_zh") or "").replace("\n", " ")[:90]
                            log(
                                f"  - [{prob}] {c['id']} (pts={c.get('points')}, role={c.get('role')}, "
                                f"rep={c.get('reported_users')}, pend={c.get('pending_verifications')})"
                                + (f" | {summary}" if summary else "")
                            )
                        prompt = build_attack_prompt(new_ids, prob, args.site)
                        if agy_bin and not args.notify_only:
                            launch_agy_worker(agy_bin, prob, new_ids, prompt, guard, args.site)
                        else:
                            copied = copy_to_clipboard_windows(prompt)
                            log(f"[{prob}] 已自动复制抢题指令到剪贴板: {'成功' if copied else '失败'}")
                            if not args.no_popup:
                                popup_alert_async(
                                    f"{prob} 发现 {len(new_ids)} 道新题",
                                    f"研究台 [{prob}] 新候选引理：\n"
                                    + "\n".join(f"• {tid}" for tid in new_ids[:6])
                                    + "\n\n抢题指令已自动复制到剪贴板，可直接粘贴给 Agent 开干！",
                                )
                else:
                    new_non_candidate_total += len(new_all)

            if state_dirty:
                save_seen_state(STATE_FILE, seen_by_problem, args.mode)

            if initialized:
                log(f"已为 {len(initialized)} 个新研究台建立基线（耗时 {elapsed:.1f}s）：{', '.join(initialized)}")
            elif triggered_count == 0:
                total_seen = sum(len(v) for v in seen_by_problem.values())
                log(
                    f"本轮扫描 {len(results)}/{len(problems)} 个研究台完成（耗时 {elapsed:.1f}s）："
                    f"无有效新候选（累计基线 {total_seen} 题，预筛跳过 {prefilter_skipped_total} 题，新增非候选 {new_non_candidate_total} 题）。"
                )
        except KeyboardInterrupt:
            log("收到中断信号，正在清理并退出...")
            guard.terminate_active()
            return 0
        except Exception as exc:
            log(f"本轮检查异常（将在下一轮重试）: {exc}")

        if args.once:
            return 0
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            log("收到中断信号，正在清理并退出...")
            guard.terminate_active()
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
