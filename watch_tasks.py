#!/usr/bin/env python3
"""多研究台新题监控脚本（Windows / Python 3.10+ 零外部依赖，单文件独立运行）。

核心能力：
1. 默认每 60 秒并发轮询全部 11 个有效研究台（catalogue 增量缓存模式或 tasks 模式）。
2. 两层预筛：题面完全匹配“难度：简单/中等/困难”直接放行；其余按积分上限、依赖、研究级与前沿规则过滤。
3. 支持默认单槽位或 --parallel 多槽位（独立 git worktree + 共享只读 Mathlib 缓存 + 后台轻量 Git 预热）。
4. 实时流式落盘 agy 日志，自动识别提交后的 status --wait 阶段，默认 10 分钟超时释放且支持新题即时抢占。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]


SCRIPT_DIR = Path(__file__).resolve().parent
CLI_SCRIPT = SCRIPT_DIR / "goldbach-proofs-cli" / "goldbach_cli.py"
FAST_CHECK_SCRIPT = SCRIPT_DIR / "fast_check.py"
WORK_DIR = SCRIPT_DIR / "goldbach-work"
WORKTREES_DIR = SCRIPT_DIR / "goldbach-worktrees"
STATE_FILE = SCRIPT_DIR / ".watch_tasks_seen.json"
LOCK_FILE = SCRIPT_DIR / ".watch_tasks_agy.lock"
LOG_DIR = SCRIPT_DIR / "watch_tasks_logs"

DEFAULT_SITE = "https://www.goldbach.tech"
DEFAULT_WAIT_TIMEOUT_SECONDS = 600  # status --wait 最多维持 10 分钟
DEFAULT_LEAN_WARMUP_INTERVAL = 300  # 空闲时每 5 分钟轻触一次核心 Mathlib .olean 页缓存
DEFAULT_OVERFLOW_QUEUE_TTL = 900    # 同批溢出候选内存接力队列有效期（15 分钟）
DEFAULT_AGY_MODEL = "neon"
DEFAULT_AGY_EFFORT = "high"
FASTPASS_DIFFICULTY_EXACT_TAGS = ("难度：简单", "难度：中等", "难度：困难")
VALID_AGY_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")

_EFFORTS_4 = ("low", "medium", "high", "xhigh")
_EFFORTS_3 = ("low", "medium", "high")
_MODEL_FAMILY_SPECS: tuple[tuple[tuple[str, ...], str, tuple[str, ...], str], ...] = (
    (("neon", "gemini-4-neon"), "gemini-4-neon", _EFFORTS_4, "gemini-4-neon"),
    (("helium", "gemini-helium", "gemini-4-helium"), "gemini-helium", _EFFORTS_4, "gemini-4-helium"),
    (("carbon", "gemini-4-carbon"), "gemini-4-carbon", _EFFORTS_3, "gemini-4-carbon"),
    (("hydrogen", "gemini-4-hydrogen"), "gemini-4-hydrogen", _EFFORTS_4, "gemini-4-hydrogen"),
    (("opus", "claude-opus-5-5"), "claude-opus-5-5", _EFFORTS_3, "claude-opus-5-5"),
    (("sonnet", "claude-sonnet-5-5"), "claude-sonnet-5-5", _EFFORTS_3, "claude-sonnet-5-5"),
)
AGY_MODEL_FAMILIES: dict[str, tuple[str, tuple[str, ...], str]] = {
    alias: (prefix, efforts, submit_id)
    for aliases, prefix, efforts, submit_id in _MODEL_FAMILY_SPECS
    for alias in aliases
}
AGY_FIXED_MODELS: dict[str, tuple[str, str]] = {
    **dict.fromkeys(
        ("orchestrator-neon", "gemini-pro-orchestrator-neon"),
        ("gemini-pro-orchestrator-neon", "gemini-4-neon"),
    ),
    **dict.fromkeys(
        ("orchestrator", "orchestrator-carbon", "gemini-pro-orchestrator"),
        ("gemini-pro-orchestrator", "gemini-4-carbon"),
    ),
}

DEFAULT_PROBLEMS = (
    "goldbach", "erdos", "odd-perfect", "quadratic-primes", "legendre",
    "twin-primes", "planar-jacobian", "no-three-in-line", "log-rank",
    "joshi-abc", "tfc",
)
EXCLUDED_ID_SUBSTRINGS = ("-cut-", "conjecture", "-open", "frontier", "-research-")

# 预筛研究级/前沿拦截规则表：(仅无前置依赖时生效, 关键词集合, 跳过原因)
_RESEARCH_KEYWORD_RULES: tuple[tuple[bool, tuple[str, ...], str], ...] = (
    (
        False,
        ("【难度：研究级】", "【难度：研究】", "难度为研究级", "difficulty: research-level",
         "difficulty: research]", "research-level", "研究级"),
        "标注为研究级前沿难题",
    ),
    (
        False,
        ("hecke ratios", "zeta ratios", "ratios conjecture", "bombieri–lang", "bombieri-lang", "vojta"),
        "前沿未证假设/L函数比值猜想",
    ),
    (
        True,
        ("超出 mathlib", "超出mathlib", "beyond mathlib", "outside mathlib", "not in mathlib",
         "missing from mathlib", "尚无 mathlib", "mathlib 中尚未", "mathlib尚未"),
        "官方说明明确标注超出Mathlib理论范围",
    ),
    (
        True,
        ("平方根消去", "square-root cancellation", "sqrt cancellation",
         "adolphson–sperber", "adolphson-sperber", "denef–loeser", "denef-loeser",
         "weil ii", "ℓ-adic", "l-adic", "étale cohomology", "etale cohomology", "平展上同调"),
        "无前置拆解的深层指数和/上同调定理",
    ),
    (
        False,
        ("chowla", "指数消去", "指数节省", "指数幂节省", "幂次节省",
         "exponential saving", "power saving", "cancellation"),
        "无条件Chowla/特征和指数消去前沿定理",
    ),
)

_GIT_WORKTREE_LOCK = threading.Lock()
_GIT_PREWARM_STATE_LOCK = threading.Lock()
_LAST_GIT_FETCH_TS: float = 0.0
_LAST_ORIGIN_MAIN_SHA: str = ""
_GIT_PREWARM_RUNNING: bool = False
_SLOT_READY_SHA: dict[int, str] = {}
_SLOT_MASKED_SHA: dict[int, str] = {}
_LEAN_WARMUP_STATE_LOCK = threading.Lock()
_LAST_LEAN_WARMUP_TS: float = 0.0
_LEAN_WARMUP_RUNNING: bool = False


# ---------------------------------------------------------------------------
# 通用工具与模型配置解析
# ---------------------------------------------------------------------------

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{now_str()}] {msg}", flush=True)


def build_cli_env(site: str) -> dict[str, str]:
    env = os.environ.copy()
    env["GOLDBACH_SITE"] = site.rstrip("/")
    return env


def _run_cmd(
    cmd: list[str],
    *,
    timeout: int = 30,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """统一封装外部子进程调用，固定 UTF-8 捕获与错误容错。"""
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def find_agy_executable() -> str | None:
    """检查 PATH 及默认安装目录是否存在 agy。"""
    if found := shutil.which("agy"):
        return found
    candidates = [Path.home() / ".local" / "bin" / "agy"]
    if local_app_data := os.environ.get("LOCALAPPDATA"):
        candidates.insert(0, Path(local_app_data) / "agy" / "bin" / "agy.exe")
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def resolve_agy_model_config(
    model_spec: str | None = None,
    effort_spec: str | None = None,
    submit_model_override: str | None = None,
) -> dict[str, str]:
    """解析 agy 模型与思考强度，默认 neon (high)，并推导平台 submit 归因 ID。"""
    raw_model = (model_spec or DEFAULT_AGY_MODEL).strip()
    low_model = raw_model.lower()
    raw_effort = (effort_spec or "").strip().lower()
    warnings: list[str] = []

    if raw_effort and raw_effort not in VALID_AGY_EFFORTS:
        raise ValueError(f"不支持的思考强度 {effort_spec!r}，可选值：{', '.join(VALID_AGY_EFFORTS)}")

    def _result(agy_model: str, agy_effort: str, inferred_submit: str) -> dict[str, str]:
        return {
            "agy_model": agy_model,
            "agy_effort": agy_effort,
            "submit_model": (submit_model_override or "").strip() or inferred_submit,
            "warning": "; ".join(warnings),
        }

    # 1. 固定无强度后缀模型（如 orchestrator）
    if low_model in AGY_FIXED_MODELS:
        agy_model, inferred_submit = AGY_FIXED_MODELS[low_model]
        return _result(agy_model, raw_effort, inferred_submit)

    # 2. 解析可能携带的强度后缀（如 gemini-4-neon-high / gemini-helium-xhigh / neon-xhigh）
    base_key, embedded_effort = low_model, ""
    for suffix in ("xhigh", "high", "medium", "low"):
        if low_model.endswith(f"-{suffix}"):
            candidate = low_model[: -(len(suffix) + 1)]
            if candidate in AGY_MODEL_FAMILIES:
                base_key, embedded_effort = candidate, suffix
                break

    # 3. 命中内置模型家族：按支持的思考强度范围组合标准 agy 模型 ID
    if base_key in AGY_MODEL_FAMILIES:
        prefix, supported_efforts, inferred_submit = AGY_MODEL_FAMILIES[base_key]
        mapped_effort = raw_effort or embedded_effort or DEFAULT_AGY_EFFORT
        if mapped_effort == "max":
            mapped_effort = "xhigh" if "xhigh" in supported_efforts else "high"
            warnings.append(f"模型 {prefix} 将思考强度 max 映射为 {mapped_effort}")
        elif mapped_effort == "none":
            mapped_effort = "low"
            warnings.append(f"模型 {prefix} 不支持无思考档位，已回退为 {mapped_effort}")
        elif mapped_effort not in supported_efforts:
            fallback = supported_efforts[-1]
            warnings.append(f"模型 {prefix} 仅支持 {'/'.join(supported_efforts)}，已将 {mapped_effort} 调整为 {fallback}")
            mapped_effort = fallback
        return _result(f"{prefix}-{mapped_effort}", mapped_effort, inferred_submit)

    # 4. 未知/未来新模型 ID：原样透传给 agy
    inferred_submit = re.sub(r"-(?:xhigh|high|medium|low)$", "", low_model) or raw_model
    return _result(raw_model, raw_effort or DEFAULT_AGY_EFFORT, inferred_submit)


# ---------------------------------------------------------------------------
# Windows 桌面提醒、剪贴板与进程工具
# ---------------------------------------------------------------------------

def beep_alert() -> None:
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
    """通过 Win32 CF_UNICODETEXT 写入剪贴板，避免中文乱码。"""
    if os.name != "nt":
        return False
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes, kernel32.GlobalAlloc.restype = [ctypes.c_uint, ctypes.c_size_t], ctypes.c_void_p
    kernel32.GlobalLock.argtypes, kernel32.GlobalLock.restype = [ctypes.c_void_p], ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes, user32.SetClipboardData.restype = [ctypes.c_uint, ctypes.c_void_p], ctypes.c_void_p

    data = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        return False
    hmem = None
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(0x0002, len(data))
        if not hmem or not (ptr := kernel32.GlobalLock(hmem)):
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(13, hmem):
            return False
        hmem = None
        return True
    finally:
        if hmem:
            kernel32.GlobalFree(hmem)
        user32.CloseClipboard()


def popup_alert_async(title: str, message: str) -> None:
    if os.name != "nt":
        return

    def _show() -> None:
        try:
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x0 | 0x40 | 0x40000)
        except Exception as exc:
            log(f"弹窗提示失败: {exc}")

    threading.Thread(target=_show, daemon=True).start()


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 提交收据检测、孤儿等待进程清理与多槽位并发管理器
# ---------------------------------------------------------------------------

def resolve_git_dir(work_dir: Path) -> Path | None:
    """解析普通仓库或 git worktree 对应的真实 .git 目录（纯文件读取）。"""
    dot_git = work_dir / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            for line in dot_git.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("gitdir:"):
                    p = Path(line.split(":", 1)[1].strip())
                    if not p.is_absolute():
                        p = (work_dir / p).resolve()
                    return p if p.is_dir() else None
        except OSError:
            return None
    return None


def find_uploaded_submission_receipt(
    work_dir: Path,
    task_ids: set[str],
    started_wall_ts: float,
) -> dict[str, Any] | None:
    """检查槽位 .git 目录是否已落盘本次任务 uploaded=True 的直传/认领收据。"""
    git_dir = resolve_git_dir(work_dir)
    if git_dir is None:
        return None
    best: dict[str, Any] | None = None
    for pat in ("goldbach-direct-*.json", "goldbach-task*.json"):
        for receipt_path in git_dir.glob(pat):
            if not receipt_path.is_file():
                continue
            try:
                mtime = receipt_path.stat().st_mtime
                if mtime < started_wall_ts - 2.0:
                    continue
                data = json.loads(receipt_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            gap_obj = data.get("gap")
            gap_id = str(gap_obj.get("id") or "") if isinstance(gap_obj, dict) else ""
            req = data.get("requested")
            if not gap_id or (task_ids and gap_id not in task_ids):
                continue
            if not isinstance(req, dict) or req.get("uploaded") is not True:
                continue
            if best is None or mtime > best["mtime"]:
                best = {
                    "gap_id": gap_id,
                    "submission_id": str(req.get("submission_id") or ""),
                    "mtime": mtime,
                    "receipt_path": receipt_path,
                }
    return best


def kill_orphan_status_wait_processes(task_id: str) -> int:
    """精准清理指定题号残留的 `goldbach_cli.py status ... --wait` 后台 Python 进程。"""
    if not task_id or os.name != "nt":
        return 0
    safe_tid = task_id.replace("'", "''")
    ps_script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        f"$tid='{safe_tid}'; "
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.ProcessId -ne $PID -and $_.Name -match '^(python|py)' "
        "-and $_.CommandLine -and $_.CommandLine -like '*goldbach_cli.py*' "
        "-and $_.CommandLine -like '*status*' -and $_.CommandLine -like '*--wait*' "
        "-and $_.CommandLine -like ('*' + $tid + '*') "
        "} | ForEach-Object { $_.ProcessId }"
    )
    try:
        proc = _run_cmd(["powershell", "-NoProfile", "-Command", ps_script], timeout=10)
        if proc.returncode != 0:
            return 0
        pids = [int(ln.strip()) for ln in proc.stdout.splitlines() if ln.strip().isdigit()]
    except Exception:
        return 0

    killed = 0
    for pid in pids:
        if pid == os.getpid():
            continue
        try:
            _run_cmd(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
            killed += 1
        except Exception:
            pass
    return killed


def query_receipt_status_once(receipt_path: Path | None, site: str) -> dict[str, Any] | None:
    """使用官方 CLI 的 poll_status 对收据做一次即时状态查询（不依赖当前 git HEAD）。"""
    if receipt_path is None or not receipt_path.is_file():
        return None
    try:
        state = json.loads(receipt_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(state, dict) or not state.get("token"):
            return None
        cli_root = str(CLI_SCRIPT.parent)
        if cli_root not in sys.path:
            sys.path.insert(0, cli_root)
        prev_site = os.environ.get("GOLDBACH_SITE")
        os.environ["GOLDBACH_SITE"] = site.rstrip("/")
        try:
            from goldbach_cli.submissions import poll_status  # type: ignore[import-not-found]
            info = poll_status(state, attempts=1)
            return info if isinstance(info, dict) else None
        finally:
            if prev_site is None:
                os.environ.pop("GOLDBACH_SITE", None)
            else:
                os.environ["GOLDBACH_SITE"] = prev_site
    except BaseException:
        return None


class AgyConcurrencyGuard:
    """多槽位并发管理器（进程内锁 + 文件锁），支持等待态检测、超时释放、新题抢占与退出级联清理。"""

    def __init__(self, lock_path: Path, max_slots: int = 1) -> None:
        self._lock_path = lock_path
        self._max_slots = max(1, max_slots)
        self._thread_lock = threading.Lock()
        self._slots: dict[int, dict[str, Any]] = {}
        self._procs: dict[int, subprocess.Popen[str]] = {}
        self._runtime: dict[int, dict[str, Any]] = {}
        self._done_events: dict[int, threading.Event] = {}

    @staticmethod
    def _slot_target_gap(rt: dict[str, Any] | None, default: str = "") -> str:
        if not rt:
            return default
        tids = rt.get("task_ids") or []
        return str(rt.get("submitted_gap_id") or (tids[0] if tids else default))

    @staticmethod
    def _kill_slot_tree(
        slot_idx: int,
        proc: subprocess.Popen[str] | None,
        target_gap: str,
        *,
        log_orphans: bool = False,
    ) -> None:
        if proc is not None and proc.poll() is None:
            try:
                if os.name == "nt":
                    _run_cmd(["taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=15)
                else:
                    proc.terminate()
            except Exception as exc:
                log(f"结束槽位 #{slot_idx} agy 进程树失败（PID={proc.pid}）: {exc}")
        if target_gap:
            killed = kill_orphan_status_wait_processes(target_gap)
            if killed and log_orphans:
                log(f"已额外清理槽位 #{slot_idx}（{target_gap}）残留的 {killed} 个 status --wait 子进程。")

    def _read_external_active(self) -> list[dict[str, Any]]:
        if not self._lock_path.exists():
            return []
        try:
            info = json.loads(self._lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        raw_slots = info.get("active_slots")
        if isinstance(raw_slots, list):
            items = [x for x in raw_slots if isinstance(x, dict)]
        elif info.get("pid") or info.get("agy_pid"):
            items = [info]
        else:
            items = []

        my_pid = os.getpid()
        return [
            item
            for item in items
            if int(item.get("pid", 0) or 0) != my_pid
            and (is_pid_alive(int(item.get("pid", 0) or 0)) or is_pid_alive(int(item.get("agy_pid", 0) or 0)))
        ]

    def _flush_lock_locked(self) -> None:
        combined = self._read_external_active() + [dict(v) for v in self._slots.values()]
        if not combined:
            self._lock_path.unlink(missing_ok=True)
            return
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "max_slots": self._max_slots,
            "updated_at": now_str(),
            "active_count": len(combined),
            "active_slots": combined,
            "task_id": combined[0].get("task_id"),
        }
        if combined[0].get("agy_pid") is not None:
            payload["agy_pid"] = combined[0].get("agy_pid")
        _atomic_write_json(self._lock_path, payload)

    def try_acquire(self, task_id: str) -> int | None:
        """为 task_id 申请空闲槽位编号（1..max_slots），已满或重复则返回 None。"""
        with self._thread_lock:
            all_active = self._read_external_active() + list(self._slots.values())
            if len(all_active) >= self._max_slots or any(i.get("task_id") == task_id for i in all_active):
                return None
            used = {int(i.get("slot", 0) or 0) for i in all_active if int(i.get("slot", 0) or 0) > 0}
            slot_idx = next((i for i in range(1, self._max_slots + 1) if i not in used), None)
            if slot_idx is None:
                return None
            self._slots[slot_idx] = {
                "slot": slot_idx,
                "pid": os.getpid(),
                "task_id": task_id,
                "phase": "working",
                "started_at": now_str(),
            }
            self._runtime[slot_idx] = {
                "problem": "",
                "task_ids": [],
                "work_dir": WORK_DIR,
                "started_wall_ts": time.time(),
                "phase": "working",
                "wait_started_mono": None,
                "submitted_gap_id": None,
                "submission_id": None,
                "receipt_path": None,
                "terminated_reason": None,
                "terminating": False,
            }
            self._done_events[slot_idx] = threading.Event()
            self._flush_lock_locked()
            return slot_idx

    def register_runtime(
        self,
        slot_idx: int,
        *,
        problem: str,
        task_ids: list[str],
        work_dir: Path,
        started_wall_ts: float,
    ) -> None:
        with self._thread_lock:
            if (rt := self._runtime.get(slot_idx)) is not None:
                rt.update(problem=problem, task_ids=list(task_ids), work_dir=work_dir, started_wall_ts=started_wall_ts)
            if slot_idx in self._slots:
                self._slots[slot_idx]["work_dir"] = str(work_dir)
                self._flush_lock_locked()

    def bind_process(self, slot_idx: int, proc: subprocess.Popen[str], work_dir: Path | None = None) -> None:
        with self._thread_lock:
            self._procs[slot_idx] = proc
            if slot_idx in self._slots:
                self._slots[slot_idx]["agy_pid"] = proc.pid
                if work_dir is not None:
                    self._slots[slot_idx]["work_dir"] = str(work_dir)
                self._flush_lock_locked()

    def mark_status_waiting(
        self,
        slot_idx: int,
        *,
        gap_id: str | None = None,
        submission_id: str | None = None,
        receipt_path: Path | None = None,
        wait_started_mono: float | None = None,
        source: str = "receipt",
    ) -> bool:
        """将槽位标记为已提交并进入 status --wait 监听阶段（幂等，首次切换返回 True）。"""
        switched, log_line = False, ""
        with self._thread_lock:
            rt = self._runtime.get(slot_idx)
            if rt is None or rt.get("terminating"):
                return False
            if gap_id and not rt.get("submitted_gap_id"):
                rt["submitted_gap_id"] = gap_id
            if submission_id and not rt.get("submission_id"):
                rt["submission_id"] = submission_id
            if receipt_path is not None and rt.get("receipt_path") is None:
                rt["receipt_path"] = receipt_path

            if rt.get("phase") != "status_waiting":
                rt["phase"] = "status_waiting"
                rt["wait_started_mono"] = wait_started_mono if wait_started_mono is not None else time.monotonic()
                switched = True
                if slot_idx in self._slots:
                    self._slots[slot_idx].update(phase="status_waiting", wait_started_at=now_str())
                    if rt.get("submitted_gap_id"):
                        self._slots[slot_idx]["submitted_gap_id"] = rt["submitted_gap_id"]
                    self._flush_lock_locked()
                gid_disp = self._slot_target_gap(rt, default="?")
                sid_disp = f"，sid={rt['submission_id'][:10]}" if rt.get("submission_id") else ""
                log_line = (
                    f"[等待监听] 槽位 #{slot_idx} [{rt.get('problem') or '?'}] {gid_disp} "
                    f"已完成提交并进入 status --wait（检测来源={source}{sid_disp}，可超时释放或被新题抢占）"
                )
        if switched and log_line:
            log(log_line)
        return switched

    def refresh_waiting_states(self) -> None:
        """扫描活跃槽位本地收据，客观识别已完成 submit 上传并进入 status --wait 的槽位。"""
        with self._thread_lock:
            candidates = [
                (slot_idx, Path(rt["work_dir"]), set(rt.get("task_ids") or []), float(rt.get("started_wall_ts") or 0.0))
                for slot_idx, rt in self._runtime.items()
                if not rt.get("terminating") and (rt.get("phase") != "status_waiting" or rt.get("receipt_path") is None)
            ]
        for slot_idx, work_dir, task_ids, started_wall_ts in candidates:
            receipt = find_uploaded_submission_receipt(work_dir, task_ids, started_wall_ts)
            if receipt is None:
                continue
            wait_mono = time.monotonic() - max(0.0, time.time() - float(receipt["mtime"]))
            self.mark_status_waiting(
                slot_idx,
                gap_id=receipt["gap_id"],
                submission_id=receipt["submission_id"],
                receipt_path=receipt["receipt_path"],
                wait_started_mono=wait_mono,
                source="receipt",
            )

    def get_slot_outcome_meta(self, slot_idx: int) -> dict[str, Any]:
        with self._thread_lock:
            rt = self._runtime.get(slot_idx)
            return dict(rt) if rt is not None else {}

    def _terminate_slot_process(self, slot_idx: int, *, reason: str, banner: str) -> threading.Event | None:
        with self._thread_lock:
            rt = self._runtime.get(slot_idx)
            if rt is None or rt.get("terminating"):
                return None
            rt["terminating"] = True
            rt["terminated_reason"] = reason
            proc, done_ev = self._procs.get(slot_idx), self._done_events.get(slot_idx)
            target_gap = self._slot_target_gap(rt)
            if slot_idx in self._slots:
                self._slots[slot_idx]["phase"] = f"terminating:{reason}"
                self._flush_lock_locked()

        log(banner)
        self._kill_slot_tree(slot_idx, proc, target_gap, log_orphans=True)
        return done_ev

    def enforce_wait_timeouts(self, wait_timeout_seconds: int) -> int:
        """巡检处于 status --wait 的槽位，达到上限即终止并释放槽位。"""
        self.refresh_waiting_states()
        if wait_timeout_seconds <= 0:
            return 0
        now_mono = time.monotonic()
        expired: list[tuple[int, str, str, float]] = []
        with self._thread_lock:
            for slot_idx, rt in self._runtime.items():
                ws = rt.get("wait_started_mono")
                if rt.get("terminating") or rt.get("phase") != "status_waiting" or not isinstance(ws, (int, float)):
                    continue
                waited = now_mono - float(ws)
                if waited >= wait_timeout_seconds:
                    expired.append((slot_idx, str(rt.get("problem") or "?"), self._slot_target_gap(rt, "?"), waited))

        count = 0
        for slot_idx, prob, gid, waited in expired:
            banner = (
                f"[等待超时] 槽位 #{slot_idx} [{prob}] {gid} 已在 status --wait 持续等待 "
                f"{waited:.0f}s（达到上限 {wait_timeout_seconds}s），正在结束等待进程以释放槽位"
                f"（证明已保密直传，平台 CI 将继续在后台核验）..."
            )
            if self._terminate_slot_process(slot_idx, reason="wait_timeout", banner=banner) is not None:
                count += 1
        return count

    def preempt_waiting_slot(self, new_problem: str, new_task_id: str, wait_release_s: float = 12.0) -> bool:
        """无空闲槽位且出现新题时，抢占等待最久的 status --wait 槽位并等待其完全释放。"""
        self.refresh_waiting_states()
        now_mono = time.monotonic()
        victim: tuple[int, str, str, float] | None = None
        with self._thread_lock:
            waiting = [
                (
                    float(rt["wait_started_mono"]) if isinstance(rt.get("wait_started_mono"), (int, float)) else now_mono,
                    slot_idx,
                    str(rt.get("problem") or "?"),
                    self._slot_target_gap(rt, "?"),
                )
                for slot_idx, rt in self._runtime.items()
                if not rt.get("terminating") and rt.get("phase") == "status_waiting"
            ]
            if waiting:
                ws_val, slot_idx, prob, gid = min(waiting, key=lambda x: x[0])
                victim = (slot_idx, prob, gid, max(0.0, now_mono - ws_val))

        if victim is None:
            return False
        slot_idx, old_prob, old_gid, waited = victim
        done_ev = self._terminate_slot_process(
            slot_idx,
            reason="preempted",
            banner=(
                f"[抢占释放] 检测到新可执行题目 [{new_problem}] {new_task_id} 且无空闲槽位，"
                f"立即结束正在 status --wait 的槽位 #{slot_idx}（原题 [{old_prob}] {old_gid}，"
                f"已等待 {waited:.0f}s，已安全提交至平台 CI），切出槽位运行新题！"
            ),
        )
        if done_ev is None:
            return False
        if not done_ev.wait(timeout=wait_release_s):
            log(f"警告：等待槽位 #{slot_idx} 退出释放超过 {wait_release_s:.0f}s，强制清理槽位锁。")
            self.release(slot_idx)
        return True

    def release(self, slot_idx: int | None = None, *, expected_task_id: str | None = None) -> str:
        with self._thread_lock:
            if slot_idx is None:
                self._slots.clear()
                self._procs.clear()
                self._runtime.clear()
                for ev in self._done_events.values():
                    ev.set()
                self._done_events.clear()
                self._flush_lock_locked()
                return "all_released"
            slot_info = self._slots.get(slot_idx)
            if expected_task_id is not None and (slot_info is None or slot_info.get("task_id") != expected_task_id):
                return "already_released"
            self._slots.pop(slot_idx, None)
            self._procs.pop(slot_idx, None)
            rt = self._runtime.pop(slot_idx, None)
            reason = str(rt.get("terminated_reason") or "") if rt is not None else "already_released"
            if (ev := self._done_events.pop(slot_idx, None)) is not None:
                ev.set()
            self._flush_lock_locked()
            return reason

    def terminate_active(self) -> None:
        with self._thread_lock:
            items = [
                (slot_idx, self._procs.get(slot_idx), self._slots.get(slot_idx, {}).get("task_id"),
                 self._slot_target_gap(self._runtime.get(slot_idx)))
                for slot_idx in list(self._slots.keys())
            ]
        for slot_idx, proc, task, target_gap in items:
            if proc is not None and proc.poll() is None:
                log(f"正在结束槽位 #{slot_idx} 关联的 agy 进程树（PID={proc.pid}, task={task}）...")
            self._kill_slot_tree(slot_idx, proc, target_gap)
        self.release(None)

    @property
    def active_tasks(self) -> list[str]:
        with self._thread_lock:
            return [str(i["task_id"]) for i in (self._read_external_active() + list(self._slots.values())) if i.get("task_id")]

    @property
    def active_task(self) -> str | None:
        tasks = self.active_tasks
        return ", ".join(tasks) if tasks else None

    @property
    def free_slots(self) -> int:
        with self._thread_lock:
            return max(0, self._max_slots - len(self._read_external_active()) - len(self._slots))

    def is_slot_active(self, slot_idx: int) -> bool:
        with self._thread_lock:
            return slot_idx in self._slots

    def has_active_slots(self) -> bool:
        with self._thread_lock:
            return bool(self._slots) or bool(self._read_external_active())


# ---------------------------------------------------------------------------
# Git 预热、Windows 兼容屏蔽与并行 Worktree 准备
# ---------------------------------------------------------------------------

def mask_windows_case_collisions(repo_dir: Path) -> int:
    """Windows NTFS 下屏蔽上游大小写冲突路径，防止 submit 误报脏工作区。"""
    if os.name != "nt" or not (repo_dir / ".git").exists():
        return 0
    try:
        proc = _run_cmd(["git", "-C", str(repo_dir), "ls-files"], timeout=20)
        if proc.returncode != 0:
            return 0
        groups: dict[str, list[str]] = {}
        for rel in (ln.strip() for ln in proc.stdout.splitlines() if ln.strip()):
            groups.setdefault(rel.casefold(), []).append(rel)
        colliding = [p for paths in groups.values() if len(paths) > 1 for p in paths]
        if colliding:
            _run_cmd(["git", "-C", str(repo_dir), "update-index", "--assume-unchanged", "--", *colliding], timeout=20)
        return len(colliding)
    except Exception:
        return 0


def _ensure_lake_packages_junction(slot_dir: Path) -> None:
    """将主仓库预编译 Mathlib .lake/packages 通过目录联接共享给独立 worktree。"""
    src_packages = WORK_DIR / "lean" / ".lake" / "packages"
    if not src_packages.is_dir():
        return
    dst_lake = slot_dir / "lean" / ".lake"
    dst_lake.mkdir(parents=True, exist_ok=True)
    dst_packages = dst_lake / "packages"
    if dst_packages.exists() or dst_packages.is_symlink():
        return
    if os.name == "nt":
        proc = _run_cmd(["cmd", "/c", "mklink", "/J", str(dst_packages), str(src_packages)], timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"创建 .lake/packages 目录联接失败: {(proc.stderr or proc.stdout).strip()}")
    else:
        os.symlink(src_packages, dst_packages, target_is_directory=True)


def _git_short_rev(repo_dir: Path, rev: str) -> str:
    try:
        proc = _run_cmd(["git", "-C", str(repo_dir), "rev-parse", "--short", rev], timeout=10)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def prewarm_git_origin(*, min_age_seconds: float = 0.0, nonblocking: bool = False, log_unchanged: bool = False) -> bool:
    """轻量级 `git fetch --no-tags origin main` 预热主仓库 origin/main（不触碰工作区）。"""
    global _LAST_GIT_FETCH_TS, _LAST_ORIGIN_MAIN_SHA
    if not (WORK_DIR / ".git").exists():
        return False
    if min_age_seconds > 0 and _LAST_GIT_FETCH_TS > 0 and (time.monotonic() - _LAST_GIT_FETCH_TS) < min_age_seconds:
        return True
    if not _GIT_WORKTREE_LOCK.acquire(blocking=not nonblocking):
        return False
    try:
        if min_age_seconds > 0 and _LAST_GIT_FETCH_TS > 0 and (time.monotonic() - _LAST_GIT_FETCH_TS) < min_age_seconds:
            return True
        old_sha = _git_short_rev(WORK_DIR, "origin/main")
        t0 = time.monotonic()
        proc = _run_cmd(["git", "-C", str(WORK_DIR), "fetch", "--no-tags", "origin", "main"], timeout=45)
        cost = time.monotonic() - t0
        if proc.returncode != 0:
            err = ((proc.stderr or proc.stdout).strip().splitlines() or ["unknown error"])[0]
            log(f"[Git预热] fetch origin main 失败（耗时 {cost:.1f}s）: {err}")
            return False
        new_sha = _git_short_rev(WORK_DIR, "origin/main")
        first_run = _LAST_GIT_FETCH_TS == 0.0
        _LAST_GIT_FETCH_TS = time.monotonic()
        if new_sha:
            _LAST_ORIGIN_MAIN_SHA = new_sha
        if new_sha and old_sha and new_sha != old_sha:
            log(f"[Git预热] origin/main 已更新: {old_sha} -> {new_sha}（耗时 {cost:.1f}s）")
        elif first_run or log_unchanged:
            log(f"[Git预热] origin/main 已就绪: {new_sha or 'unknown'}（耗时 {cost:.1f}s）")
        return True
    except Exception as exc:
        log(f"[Git预热] 异常（忽略并在下轮重试）: {exc}")
        return False
    finally:
        _GIT_WORKTREE_LOCK.release()


def trigger_git_prewarm_async(
    min_age_seconds: float,
    *,
    on_ready: Callable[[], None] | None = None,
) -> None:
    global _GIT_PREWARM_RUNNING
    if min_age_seconds <= 0:
        return
    with _GIT_PREWARM_STATE_LOCK:
        if _GIT_PREWARM_RUNNING or (_LAST_GIT_FETCH_TS > 0 and (time.monotonic() - _LAST_GIT_FETCH_TS) < min_age_seconds):
            return
        _GIT_PREWARM_RUNNING = True

    def _worker() -> None:
        global _GIT_PREWARM_RUNNING
        try:
            if prewarm_git_origin(min_age_seconds=min_age_seconds, nonblocking=True) and on_ready is not None:
                try:
                    on_ready()
                except Exception as exc:
                    log(f"[槽位预热] 回调异常（忽略）: {exc}")
        finally:
            with _GIT_PREWARM_STATE_LOCK:
                _GIT_PREWARM_RUNNING = False

    threading.Thread(target=_worker, daemon=True).start()


def trigger_lean_warmup_async(
    min_age_seconds: float,
    *,
    is_busy_fn: Callable[[], bool] | None = None,
) -> None:
    """在空闲期后台执行一次 fast_check.py --warmup，保持 lean.exe 与高频 Mathlib .olean 驻留 OS 页缓存。"""
    global _LEAN_WARMUP_RUNNING
    if min_age_seconds <= 0 or not FAST_CHECK_SCRIPT.is_file() or not (WORK_DIR / "lean" / "lean-toolchain").is_file():
        return
    if is_busy_fn is not None and is_busy_fn():
        return
    with _LEAN_WARMUP_STATE_LOCK:
        if _LEAN_WARMUP_RUNNING or (_LAST_LEAN_WARMUP_TS > 0 and (time.monotonic() - _LAST_LEAN_WARMUP_TS) < min_age_seconds):
            return
        _LEAN_WARMUP_RUNNING = True

    def _worker() -> None:
        global _LEAN_WARMUP_RUNNING, _LAST_LEAN_WARMUP_TS
        try:
            if is_busy_fn is not None and is_busy_fn():
                return
            t0 = time.monotonic()
            proc = _run_cmd(
                [sys.executable, str(FAST_CHECK_SCRIPT), "--warmup", "--repo", str(WORK_DIR)],
                timeout=120,
                cwd=SCRIPT_DIR,
            )
            cost = time.monotonic() - t0
            if proc.returncode == 0:
                first_run = _LAST_LEAN_WARMUP_TS == 0.0
                _LAST_LEAN_WARMUP_TS = time.monotonic()
                if first_run:
                    log(f"[Lean预热] 核心 Mathlib 页缓存已就绪（耗时 {cost:.1f}s）")
            else:
                err = ((proc.stderr or proc.stdout).strip().splitlines() or ["unknown error"])[0]
                log(f"[Lean预热] 预热失败（耗时 {cost:.1f}s，忽略）: {err}")
        except Exception as exc:
            log(f"[Lean预热] 异常（忽略）: {exc}")
        finally:
            with _LEAN_WARMUP_STATE_LOCK:
                _LEAN_WARMUP_RUNNING = False

    threading.Thread(target=_worker, daemon=True, name="lean-cache-warmup").start()


def get_git_prewarm_hint() -> str:
    if _LAST_GIT_FETCH_TS <= 0:
        return "如需同步请仅用 git fetch --no-tags origin main"
    age = max(0, int(time.monotonic() - _LAST_GIT_FETCH_TS))
    sha_part = f" {_LAST_ORIGIN_MAIN_SHA}" if _LAST_ORIGIN_MAIN_SHA else ""
    return f"已于 {age}s 前后台预热至{sha_part}，可直接切分支无需重复全量 git fetch origin"


def _sync_slot_worktree_locked(
    slot_idx: int,
    *,
    branch_name: str | None = None,
    allow_fetch: bool = True,
) -> Path:
    """在持有 _GIT_WORKTREE_LOCK 下同步单个槽位 worktree；命中热槽位时走秒级快路径。"""
    global _LAST_GIT_FETCH_TS, _LAST_ORIGIN_MAIN_SHA
    slot_dir = WORKTREES_DIR / f"slot-{slot_idx}"
    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
    if allow_fetch and (_LAST_GIT_FETCH_TS <= 0 or (time.monotonic() - _LAST_GIT_FETCH_TS) > 120):
        fetch_proc = _run_cmd(["git", "-C", str(WORK_DIR), "fetch", "--no-tags", "origin", "main"], timeout=45)
        if fetch_proc.returncode == 0:
            _LAST_GIT_FETCH_TS = time.monotonic()
            if sha := _git_short_rev(WORK_DIR, "origin/main"):
                _LAST_ORIGIN_MAIN_SHA = sha
        else:
            log(f"警告：槽位 #{slot_idx} git fetch origin main 失败，将使用本地现有 origin/main")

    cur_sha = _LAST_ORIGIN_MAIN_SHA or _git_short_rev(WORK_DIR, "origin/main")
    if cur_sha:
        _LAST_ORIGIN_MAIN_SHA = cur_sha

    # 热槽位快路径：已预建、已同步到最新 origin/main 且工作区干净，直接切分支（<0.3s）
    if (
        cur_sha
        and (slot_dir / ".git").exists()
        and _SLOT_READY_SHA.get(slot_idx) == cur_sha
        and (slot_dir / "lean" / ".lake" / "packages").exists()
    ):
        if branch_name:
            sw = _run_cmd(["git", "-C", str(slot_dir), "checkout", "-B", branch_name, "origin/main"], timeout=30)
            if sw.returncode == 0:
                _SLOT_READY_SHA.pop(slot_idx, None)
                return slot_dir
            # 快路径异常则回退完整同步
        else:
            return slot_dir

    if not (slot_dir / ".git").exists():
        if slot_dir.exists():
            shutil.rmtree(slot_dir, ignore_errors=True)
        _run_cmd(["git", "-C", str(WORK_DIR), "worktree", "prune"], timeout=20)
        add_proc = _run_cmd(
            ["git", "-C", str(WORK_DIR), "worktree", "add", "--detach", str(slot_dir), "origin/main"],
            timeout=90,
        )
        if add_proc.returncode != 0:
            raise RuntimeError(f"创建独立 worktree {slot_dir} 失败: {(add_proc.stderr or add_proc.stdout).strip()}")
        _SLOT_MASKED_SHA.pop(slot_idx, None)
    else:
        _run_cmd(["git", "-C", str(slot_dir), "checkout", "--force", "--detach", "origin/main"], timeout=45)
        _run_cmd(["git", "-C", str(slot_dir), "clean", "-fd", "lean/Conjectures"], timeout=30)

    _ensure_lake_packages_junction(slot_dir)
    if not cur_sha or _SLOT_MASKED_SHA.get(slot_idx) != cur_sha:
        mask_windows_case_collisions(slot_dir)
        if cur_sha:
            _SLOT_MASKED_SHA[slot_idx] = cur_sha

    if branch_name:
        sw = _run_cmd(["git", "-C", str(slot_dir), "checkout", "-B", branch_name, "origin/main"], timeout=30)
        if sw.returncode != 0:
            raise RuntimeError(f"槽位 #{slot_idx} 切换分支 {branch_name} 失败: {(sw.stderr or sw.stdout).strip()}")
        _SLOT_READY_SHA.pop(slot_idx, None)
    elif cur_sha:
        _SLOT_READY_SHA[slot_idx] = cur_sha
    return slot_dir


def prepare_slot_worktree(slot_idx: int, *, branch_name: str | None = None) -> Path:
    """为并行槽位准备独立的 git worktree（热槽位直通 + 可选直接切好目标分支）。"""
    with _GIT_WORKTREE_LOCK:
        return _sync_slot_worktree_locked(slot_idx, branch_name=branch_name, allow_fetch=True)


def prewarm_idle_slot_worktrees(
    max_slots: int,
    guard: AgyConcurrencyGuard,
    *,
    only_slots: list[int] | None = None,
) -> None:
    """后台预热当前空闲的并行 worktree 至最新 origin/main，严禁触碰任何活跃槽位。"""
    targets = only_slots if only_slots is not None else list(range(1, max_slots + 1))
    for slot_idx in targets:
        if guard.is_slot_active(slot_idx):
            continue
        if not _GIT_WORKTREE_LOCK.acquire(blocking=False):
            return
        try:
            if guard.is_slot_active(slot_idx):
                continue
            cur_sha = _LAST_ORIGIN_MAIN_SHA or _git_short_rev(WORK_DIR, "origin/main")
            slot_dir = WORKTREES_DIR / f"slot-{slot_idx}"
            if (
                cur_sha
                and (slot_dir / ".git").exists()
                and _SLOT_READY_SHA.get(slot_idx) == cur_sha
                and (slot_dir / "lean" / ".lake" / "packages").exists()
            ):
                continue
            _sync_slot_worktree_locked(slot_idx, branch_name=None, allow_fetch=False)
        except Exception as exc:
            log(f"[槽位预热] 槽位 #{slot_idx} 预热异常（忽略）: {exc}")
        finally:
            _GIT_WORKTREE_LOCK.release()


def trigger_idle_slots_prewarm_async(
    max_slots: int,
    guard: AgyConcurrencyGuard,
    *,
    only_slots: list[int] | None = None,
) -> None:
    threading.Thread(
        target=prewarm_idle_slot_worktrees,
        args=(max_slots, guard),
        kwargs={"only_slots": only_slots},
        daemon=True,
        name="slot-worktree-prewarm",
    ).start()


# ---------------------------------------------------------------------------
# 基线持久化、CLI 封装与两层候选预筛
# ---------------------------------------------------------------------------

def load_seen_state(path: Path) -> dict[str, set[str]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(by_problem := data.get("seen_by_problem"), dict):
            return {str(p): {str(x) for x in ids} for p, ids in by_problem.items() if isinstance(ids, list)}
        if isinstance(legacy_ids := data.get("seen_ids"), list):
            return {str(data.get("problem") or "goldbach"): {str(x) for x in legacy_ids}}
    except (OSError, ValueError) as exc:
        log(f"警告：读取历史记录 {path.name} 失败，将重新建立基线（{exc}）")
    return {}


def save_seen_state(path: Path, seen_by_problem: dict[str, set[str]], mode: str) -> None:
    counts = {prob: len(ids) for prob, ids in sorted(seen_by_problem.items())}
    _atomic_write_json(
        path,
        {
            "mode": mode,
            "updated_at": now_str(),
            "total_count": sum(counts.values()),
            "counts": counts,
            "seen_by_problem": {prob: sorted(ids) for prob, ids in sorted(seen_by_problem.items())},
        },
    )


def run_goldbach_cli(cli_args: list[str], site: str, timeout: int = 60, cwd: Path | None = None) -> dict[str, Any]:
    proc = _run_cmd([sys.executable, str(CLI_SCRIPT), *cli_args], timeout=timeout, cwd=cwd, env=build_cli_env(site))
    if proc.returncode != 0:
        raise RuntimeError(f"CLI 执行失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    return json.loads(proc.stdout)


def _extract_bilingual(val: Any) -> tuple[str, str]:
    if isinstance(val, dict):
        return str(val.get("zh") or ""), str(val.get("en") or "")
    return str(val or ""), ""


def match_exact_fastpass_difficulty_tag(gap: dict[str, Any]) -> str | None:
    """严格判断题面（plain_statement）是否完全匹配“难度：简单/中等/困难”，命中则返回对应标签。"""
    texts = _extract_bilingual(gap.get("plain_statement"))
    return next((tag for tag in FASTPASS_DIFFICULTY_EXACT_TAGS if any(tag in t for t in texts)), None)


def _extract_pending_verifications(gap: dict[str, Any] | None, live_meta: dict[str, Any] | None = None) -> int | None:
    """安全提取 pending_verifications 数值（优先取实时元数据，其次取 gap 字段）。"""
    for src in (live_meta, gap):
        if not isinstance(src, dict):
            continue
        val = src.get("pending_verifications")
        if isinstance(val, bool):
            continue
        if isinstance(val, int):
            return val
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return None


def _build_prepare_snapshot(gap: dict[str, Any], template: str = "") -> dict[str, Any]:
    """提炼预筛已获取的冻结命题与模板快照，供直接注入 agy 提示词，消除重复 prepare 冷启动。"""
    plain_zh, plain_en = _extract_bilingual(gap.get("plain_statement"))
    brief_zh, brief_en = _extract_bilingual(gap.get("brief"))
    return {
        "id": str(gap.get("id") or ""),
        "file": str(gap.get("file") or ""),
        "module": str(gap.get("module") or ""),
        "depends_on": [str(x) for x in (gap.get("depends_on") or []) if x],
        "imports": [str(x) for x in (gap.get("imports") or []) if x],
        "statement": str(gap.get("statement") or ""),
        "template": template or str(gap.get("_prepare_template") or ""),
        "plain_zh": plain_zh or plain_en,
        "brief_zh": brief_zh or brief_en,
    }


def evaluate_gap_prefilter(
    gap: dict[str, Any],
    *,
    proved_ids: set[str] | None = None,
    allow_research: bool = False,
    allow_target: bool = False,
    allow_pending: bool = False,
    max_points: int | None = None,
    live_points: int | None = None,
    live_meta: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """根据 prepare 返回的 gap 元数据与实时积分判断是否值得唤醒通知 / agy。"""
    lm = live_meta or {}
    # 绝对最高优先级（高于难度标签直通）：已关闭或已有排队核验提交时直接跳过，避免白做无用功
    status_str = str(gap.get("status") or lm.get("status") or "").strip().lower()
    if status_str in ("closed", "proved", "resolved"):
        return False, f"任务已关闭(status={status_str})"
    if not allow_pending:
        pv = _extract_pending_verifications(gap, lm)
        if pv is not None and pv > 0:
            return False, f"已有待核验提交(pending_verifications={pv})"

    # 题面完全匹配“难度：简单 / 难度：中等 / 难度：困难”时直接放行（免研究级内容误拦截）
    if (matched_tag := match_exact_fastpass_difficulty_tag(gap)) is not None:
        return True, f"题面完全匹配“{matched_tag}”，直接放行"
    if gap.get("hard_flag") or lm.get("hard_flag"):
        return False, "已标记超难题(hard_flag)"
    if gap.get("challenge_only") or lm.get("challenge_only"):
        return False, "开放挑战题(challenge_only)"
    if not allow_target and str(gap.get("role") or lm.get("role") or "").strip().lower() == "target":
        return False, "终极总目标(role=target)"
    if str(lm.get("readiness") or "").strip().lower() == "deps_incomplete":
        return False, "前置依赖未就绪(readiness=deps_incomplete)"

    pts_base = gap.get("points_base")
    effective_pts = live_points if isinstance(live_points, int) else (pts_base if isinstance(pts_base, int) else None)
    if not allow_research and isinstance(max_points, int) and isinstance(effective_pts, int) and effective_pts > max_points:
        return False, f"高分研究/开放题(points={effective_pts} > 上限 {max_points})"

    deps = gap.get("depends_on") or []
    has_no_deps = (not deps) and not (gap.get("assumptions") or [])
    if proved_ids is not None and isinstance(deps, list) and deps:
        if unproved := [str(d) for d in deps if str(d) not in proved_ids]:
            return False, f"前置依赖未证完({', '.join(unproved[:3])})"

    plain_zh, plain_en = _extract_bilingual(gap.get("plain_statement"))
    plain_low = f"{plain_zh}\n{plain_en}".lower()
    brief_zh, brief_en = _extract_bilingual(gap.get("brief"))
    brief_low = f"{brief_zh}\n{brief_en}".lower()
    stmt = str(gap.get("statement") or "")
    stmt_low = stmt.lower()
    tid_low = str(gap.get("id") or "").lower()
    source_low = str(gap.get("source") or "").lower()
    pts_num = effective_pts if isinstance(effective_pts, int) else 0

    # 拦截超出 Lean 4 / CI 算力上限的超大区间二元哥德巴赫验证题
    if (
        ("p.prime" in stmt_low and "q.prime" in stmt_low and "p + q = n" in stmt_low)
        or ("两个素数之和" in plain_zh and "区间" in plain_zh)
        or ("sum of two primes" in plain_low and "interval" in plain_low)
        or ("finite-standard-middle" in tid_low)
    ):
        if nums := [int(x) for x in re.findall(r"\b\d{10,}\b", stmt)]:
            span = (max(nums) - min(nums)) if len(nums) >= 2 else max(nums)
            if max(nums) > 10**13 or span > 10**12:
                return False, f"超大算力区间验证(跨度约 {span:.2e}，超出 CI 可行上限)"

    if not allow_research:
        if any(k in plain_low for k in ("猜想", "conjecture", "open problem", "未解决")):
            return False, "题面含开放猜想"
        combined_low = f"{plain_low}\n{brief_low}"
        is_conditional_reduction = any(k in combined_low for k in ("条件归约", "conditional reduction"))
        if not is_conditional_reduction:
            if (
                ("openai/math" in source_low and "preprints/" in source_low and pts_num >= 45)
                or ("未形式化的引理都需要在" in brief_low and pts_num >= 45)
            ):
                return False, f"前沿预印本主定理(pts={pts_num}，无前置拆解)"
            if re.search(r"(?:假设\s*\d|hypothesis\s+\d)", combined_low):
                return False, "前沿未证假设/L函数比值猜想"
            for require_no_deps, keywords, reason in _RESEARCH_KEYWORD_RULES:
                if require_no_deps and not has_no_deps:
                    continue
                if any(k in combined_low for k in keywords):
                    return False, reason
            if "chowla" in tid_low or ("polynomial (zmod 3)" in stmt_low and "normalizedfactors" in stmt_low and "ψ" in stmt):
                return False, "无条件Chowla/特征和指数消去前沿定理"

    return True, "通过预筛"


def prefilter_candidate(
    problem: str,
    task_id: str,
    site: str,
    *,
    proved_ids: set[str] | None = None,
    allow_research: bool = False,
    allow_target: bool = False,
    allow_pending: bool = False,
    max_points: int | None = None,
    live_points: int | None = None,
    live_meta: dict[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    try:
        data = run_goldbach_cli(["prepare", task_id, "--problem", problem], site=site, timeout=30, cwd=WORK_DIR)
    except Exception as exc:
        msg = str(exc)
        if "task_closed" in msg or "(409)" in msg:
            return False, "已关闭(409 task_closed)", None
        return False, f"prepare异常({msg[:100]})", None

    gap = data.get("gap") if isinstance(data.get("gap"), dict) else data
    if not isinstance(gap, dict):
        return False, "prepare返回格式异常", None
    gap_enriched = dict(gap)
    if isinstance(tpl := data.get("template"), str) and tpl.strip():
        gap_enriched["_prepare_template"] = tpl
    ok, reason = evaluate_gap_prefilter(
        gap_enriched,
        proved_ids=proved_ids,
        allow_research=allow_research,
        allow_target=allow_target,
        allow_pending=allow_pending,
        max_points=max_points,
        live_points=live_points,
        live_meta=live_meta,
    )
    return ok, reason, gap_enriched


def fetch_live_tasks_meta(problem: str, site: str, limit: int = 100) -> dict[str, dict[str, Any]]:
    try:
        data = run_goldbach_cli(
            ["tasks", "--problem", problem, "--compact", "--limit", str(limit)],
            site=site,
            timeout=20,
            cwd=WORK_DIR,
        )
    except Exception as exc:
        log(f"提示：[{problem}] 补拉实时 tasks 元数据失败（将仅按 prepare 预筛）: {exc}")
        return {}
    return {str(t["id"]): t for t in (data.get("tasks") or []) if isinstance(t, dict) and t.get("id")}


def _candidate_sort_key(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
    tag = str(item.get("fastpass_difficulty_tag") or "")
    try:
        fp_rank = FASTPASS_DIFFICULTY_EXACT_TAGS.index(tag)
    except ValueError:
        fp_rank = len(FASTPASS_DIFFICULTY_EXACT_TAGS)
    return (
        fp_rank,
        item.get("points") if isinstance(item.get("points"), int) else 999999,
        item.get("pending_verifications") or 0,
        item.get("reported_users") or 0,
        item.get("statement_chars") or 999999,
    )


def prefilter_candidates_batch(
    problem: str,
    candidates: list[dict[str, Any]],
    args: argparse.Namespace,
    proved_ids: set[str] | None = None,
    max_checks: int = 20,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """并发对新候选执行实时元数据补充 + prepare 预筛，返回 (通过列表, 被跳过列表)。"""
    if args.no_prefilter or not candidates:
        return candidates, []

    raw_batch = candidates[:max_checks]
    live_meta = (
        fetch_live_tasks_meta(problem, args.site, limit=max(100, args.limit))
        if any(c.get("points") is None for c in raw_batch)
        else {}
    )
    to_check: list[dict[str, Any]] = []
    for c in raw_batch:
        merged = dict(c)
        if lm := live_meta.get(c["id"]):
            merged["_live_meta"] = lm
            for field in ("points", "reported_users", "pending_verifications", "statement_chars"):
                if merged.get(field) is None and (field != "points" or isinstance(lm.get(field), int)):
                    merged[field] = lm.get(field)
        to_check.append(merged)

    allow_pending = bool(getattr(args, "allow_pending", False))
    passed_map: dict[str, dict[str, Any]] = {}
    skipped: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(max(args.workers, 8), len(to_check)))) as pool:
        fut_map = {
            pool.submit(
                prefilter_candidate,
                problem,
                c["id"],
                args.site,
                proved_ids=proved_ids,
                allow_research=args.allow_research,
                allow_target=args.allow_target,
                allow_pending=allow_pending,
                max_points=args.max_points,
                live_points=c.get("points") if isinstance(c.get("points"), int) else None,
                live_meta=c.get("_live_meta") if isinstance(c.get("_live_meta"), dict) else None,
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
            enriched = {k: v for k, v in c.items() if k != "_live_meta"}
            enriched["prefilter_reason"] = reason
            if gap:
                if enriched.get("points") is None:
                    enriched["points"] = gap.get("points_base")
                plain_zh, _ = _extract_bilingual(gap.get("plain_statement"))
                enriched["plain_zh"] = plain_zh
                enriched["role"] = gap.get("role")
                enriched["fastpass_difficulty_tag"] = match_exact_fastpass_difficulty_tag(gap) or ""
                enriched["prepare_snapshot"] = _build_prepare_snapshot(gap)
            passed_map[tid] = enriched

    passed = sorted((passed_map[c["id"]] for c in to_check if c["id"] in passed_map), key=_candidate_sort_key)
    skipped.sort(key=lambda x: x[0])
    return passed, skipped


def is_candidate_id(task_id: str, include_conjectures: bool = False) -> bool:
    low = task_id.lower()
    if "-cut-" in low or low.startswith("l-goldbach-cut-"):
        return False
    return include_conjectures or not any(kw in low for kw in EXCLUDED_ID_SUBSTRINGS)


def fetch_poll_snapshot(
    mode: str,
    problem: str,
    limit: int,
    max_points: int,
    include_conjectures: bool,
    site: str,
    *,
    allow_pending: bool = False,
) -> tuple[set[str], list[dict[str, Any]], set[str] | None]:
    """返回单个研究台的 (全量 ID 集合, 候选列表, 已证明 ID 集合或 None)。"""
    if mode == "catalogue":
        gaps = [g for g in (run_goldbach_cli(["catalogue-status", "--problem", problem], site=site).get("gaps") or []) if isinstance(g, dict)]
        all_ids = {str(g["id"]) for g in gaps if g.get("id")}
        proved_ids = {str(g["id"]) for g in gaps if g.get("id") and g.get("proved")}
        candidates = [
            {"id": str(g["id"]), "points": None, "statement_chars": None}
            for g in gaps
            if g.get("id") and not g.get("proved") and not g.get("generated")
            and is_candidate_id(str(g["id"]), include_conjectures=include_conjectures)
        ]
        return all_ids, candidates, proved_ids

    tasks = [
        t for t in (run_goldbach_cli(["tasks", "--problem", problem, "--compact", "--limit", str(limit)], site=site).get("tasks") or [])
        if isinstance(t, dict)
    ]
    all_ids = {str(t["id"]) for t in tasks if t.get("id")}
    candidates = [
        {
            "id": str(t["id"]),
            "points": t.get("points"),
            "statement_chars": t.get("statement_chars"),
            "reported_users": t.get("reported_users"),
            "pending_verifications": t.get("pending_verifications"),
            "track": t.get("track"),
        }
        for t in tasks
        if t.get("id")
        and not t.get("hard_flag")
        and not t.get("challenge_only")
        and (allow_pending or not ((pv := _extract_pending_verifications(t)) is not None and pv > 0))
        and is_candidate_id(str(t["id"]), include_conjectures=include_conjectures)
        and not (isinstance(t.get("points"), int) and t["points"] > max_points)
    ]
    candidates.sort(key=_candidate_sort_key)
    return all_ids, candidates, None


# ---------------------------------------------------------------------------
# 攻关提示词、流式日志解析、结果归类与 agy Worker
# ---------------------------------------------------------------------------

def _format_prepared_snapshot_block(
    snapshot: dict[str, Any] | None,
    work_dir: Path,
    prechecked_branch: str,
) -> str:
    if not isinstance(snapshot, dict) or not (snapshot.get("template") or snapshot.get("statement")):
        return ""
    file_rel = str(snapshot.get("file") or "").strip()
    file_abs = str((work_dir / file_rel).resolve()) if file_rel else ""
    module = str(snapshot.get("module") or "").strip()
    deps = snapshot.get("depends_on") or []
    imps = snapshot.get("imports") or []
    plain_zh = str(snapshot.get("plain_zh") or "").strip()
    brief_zh = str(snapshot.get("brief_zh") or "").strip()
    template = str(snapshot.get("template") or "").strip()
    lines = ["\n【监控器已完成的 prepare 快照（严禁重复运行 prepare）】"]
    if prechecked_branch:
        lines.append(f"- 已就绪专用分支：{prechecked_branch}（已在 {work_dir} 切好，严禁再跑 git fetch / git checkout）")
    if file_rel:
        lines.append(f"- 目标文件：{file_rel}（绝对路径：{file_abs}）")
    if module:
        lines.append(f"- 模块名：{module}")
    lines.append(f"- 前置依赖 depends_on：{', '.join(deps) if deps else '无'} | 建议 imports：{', '.join(imps) if imps else '无'}")
    if plain_zh:
        lines.append(f"- 题面简述：{plain_zh[:260]}")
    if brief_zh:
        lines.append(f"- 提示：{brief_zh[:320]}")
    if template:
        lines.append("```lean\n" + template + "\n```")
    elif stmt := str(snapshot.get("statement") or "").strip():
        lines.append("```lean\n" + stmt + "\n```")
    return "\n".join(lines) + "\n"


def build_attack_prompt(
    task_ids: list[str],
    problem: str,
    site: str,
    *,
    work_dir: Path = WORK_DIR,
    parallel_mode: bool = False,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    submit_model: str = "gemini-4-neon",
    fastpass_difficulty_tag: str = "",
    allow_pending: bool = False,
    prepared_snapshot: dict[str, Any] | None = None,
    prechecked_branch: str = "",
) -> str:
    id_list = "、".join(task_ids[:5])
    first_id = task_ids[0]
    wait_min_desc = (
        f"{wait_timeout_seconds // 60} 分钟（{wait_timeout_seconds} 秒）"
        if wait_timeout_seconds > 0 and wait_timeout_seconds % 60 == 0
        else (f"{wait_timeout_seconds} 秒" if wait_timeout_seconds > 0 else "不限时")
    )
    fastpass_note = (
        f"（直通放行提示：本题题面已完全匹配“{fastpass_difficulty_tag}”，监控程序已直接放行；"
        f"只要未遇 409 task_closed 且未触发 pending_verifications 跳过，请直接攻关，切勿因题面背景提及猜想或前沿名词而误跳过！）"
        if fastpass_difficulty_tag
        else ""
    )
    pending_skip_note = (
        ""
        if allow_pending
        else (
            "【排队熔断】运行 report 后必须立刻检查返回 JSON 的 `pending_verifications` 字段："
            "若 `pending_verifications > 0`（说明已有他人提交正在排 CI 核验），**立刻放弃本题、严禁编写或编译 Lean 代码**！"
            "若候选列表还有下一题则立即用 `report <NEXT_ID> --problem "
            f"{problem} --replace <lease_id>` 顺延切换；若无下一题则立刻输出 "
            "`[RESULT: SKIPPED | <ID> | pending_verifications=<N>]` 并立刻结束退出以释放槽位！"
        )
    )
    parallel_report_note = (
        f"（并行模式注意：CLI v2.11+ 的 report 默认遇 409 会自动顶掉旧租约，因此并行时请务必带 `--no-replace` 执行 report；"
        f"若返回 409 already_reporting，说明同研究台另一并行 agy 正持有展示租约，请勿顶掉，直接跳过 report 与续约，"
        f"照常在当前独立 worktree 目录 {work_dir} 完成证明编写、本地编译、git commit 与 submit 保密直传！"
        f"不同研究台则可各自正常 report 与续约。）"
        if parallel_mode
        else ""
    )
    snapshot_block = _format_prepared_snapshot_block(prepared_snapshot, work_dir, prechecked_branch)
    has_snapshot = bool(snapshot_block)
    step1_text = (
        f"1. 【极速零冷启动：严禁重复 prepare，勿调用 update_steps 浪费轮次】监控器已完成 {first_id} 的 prepare 并将冻结命题与模板内联在文末。{fastpass_note}"
        f"请直接基于下方快照快速核查是否命中红线（409 task_closed / hard_flag / 无拆解开放猜想 / 超出 CI 算力区间验证 / 缺前置依赖）；"
        f"若命中红线则顺延列表下一题（无下一题则直接简短说明并退出，绝不报备、绝不写代码）；\n"
        if has_snapshot
        else (
            f"1. 【必须先做可行性快检，严禁未评估就 report，勿调用 update_steps 浪费轮次】对 {first_id} 运行 prepare <ID> --problem {problem} 核查冻结命题与依赖。{fastpass_note}"
            f"如果命中以下任一红线，立刻跳过并顺延列表下一题；若列表全部命中红线，则直接用中文简短说明原因并立刻结束退出（绝不报备、绝不写代码）：\n"
            f"   - 已关闭（409 task_closed）或带 hard_flag；\n"
            f"   - 属于无条件开放猜想（强哥德巴赫、Chowla、Morton-Silverman、全维 Merel、Vojta、Bombieri-Lang 等）或无前置拆解的前沿大定理；\n"
            f"   - 属于超出 Lean 4 / CI 算力与 16 MiB 体积上限的超大暴力验证（例如跨度 > 10^12 的强哥德巴赫偶数区间验证）；\n"
            f"   - 依赖的前置引理尚未在 origin/main 备齐且难以在 15 分钟内独立自证。\n"
        )
    )
    branch_text = (
        f"监控器已在 {work_dir} 切好专用分支 `{prechecked_branch}`（严禁重复 git fetch/checkout），请直接"
        if prechecked_branch
        else (
            f"在当前目录 {work_dir} 中直接从 origin/main（{get_git_prewarm_hint()}）切出专用分支"
            f"（仅当缺少所需前置依赖文件时再执行轻量 `git fetch --no-tags origin main`，严禁执行耗时的全量 `git fetch origin`），"
        )
    )
    return (
        f"研究台 {problem} 刚刚出现通过预筛的新候选引理：{id_list}。\n"
        f"请立即在独立工作目录 {work_dir} 中使用官方 CLI {CLI_SCRIPT}（环境变量 GOLDBACH_SITE={site}，所有命令均带上 --problem {problem}）以最高速度完成攻关：\n"
        f"{step1_text}"
        f"2. 确认具备 15 分钟内清晰可行的 Lean 4 证明路径后，运行 report <ID> --problem {problem}{' --no-replace' if parallel_mode else ''} 获取 lease_id，"
        f"并在实际研究进程存活期间每 60 秒运行 renew-report LEASE_ID --problem {problem}；{pending_skip_note}{parallel_report_note}\n"
        f"3. {branch_text}"
        f"编写无 sorry、无新增公理的 Lean 4 证明并优先使用精简 Mathlib 子模块导入加速编译"
        f"（常用速查：实数用 `Mathlib.Basic.Real.Basic`；Finset 基数/并集/幂集/区间/求和用 `Mathlib.Data.Finset.Card`、`Mathlib.Data.Finset.Union`、`Mathlib.Data.Finset.Powerset`、`Mathlib.Data.Finset.Range`、`Mathlib.Algebra.BigOperators.Group.Finset.Basic`、`Mathlib.Algebra.Order.BigOperators.Group.Finset`；"
        f"数论分解/算术函数/模算术用 `Mathlib.Data.Nat.Factorization.Basic`、`Mathlib.NumberTheory.ArithmeticFunction.Misc`、`Mathlib.Data.ZMod.Basic`、`Mathlib.Data.Nat.Totient`；"
        f"线性/多项式策略用 `Mathlib.Tactic.Linarith`、`Mathlib.Tactic.Ring`；非必要勿 `import Mathlib`，也勿使用已废弃的 `Mathlib.Data.Real.Basic`）；\n"
        f"   【防超时拆分铁律】超过约 80 行的证明必须按子目标（如代数恒等式、`foldr` 展开、分支不等式、对数界）拆成独立顶层 `private lemma`，"
        f"把纯实数变量（如 `α β γ h : ℝ`）作为普通参数传入以隔离 `Real.log`/`Nat` 上下文与 `set` 展开；"
        f"严禁把 200+ 行逻辑堆进单个巨型 `theorem`，也勿对 `↔` 目标或重上下文裸跑 `nlinarith`/`linarith`（尽量显式 `linarith [h1, h2]`），避免单次编译冲破 `maxHeartbeats` 拖慢至 60~90s；\n"
        f"   【极速单命令闭环校验+直传】写完证明文件后，**直接用单条 PowerShell 命令**串联 `python {FAST_CHECK_SCRIPT} <证明文件绝对路径>` 与成功后的 `git add`、`git commit` 及 `submit`"
        f"（`if ($LASTEXITCODE -eq 0) {{ git add ...; git commit -m \"Prove <ID>\"; python {CLI_SCRIPT} submit --problem {problem} --gap <ID> --model {submit_model} --harness antigravity --harness-version unknown }}`），"
        f"一步完成静态守卫 + `lean.exe` 内核类型检查 + `#print axioms` 审计 + 零延迟保密直传（无需 `lake build` 或多一轮对话）；\n"
        f"4. 上传成功后先输出一行状态标记 `[STATUS_WAIT_START | <ID>]`，再在同一提交运行 status --problem {problem} --gap <ID> --wait 查看权威核验裁决"
        f"（注意：监控程序对 status --wait 最多维持 {wait_min_desc}，期间如检测到新可执行题目且无空闲槽位也会提前结束等待并切题，不影响平台 CI 后台继续核验）；\n"
        f"5. 严禁在核验 ACCEPTED 前执行 git push 到公开分支或创建 PR！\n"
        f"6. 最终回复的最后一行请务必用固定格式汇总结果（单行，便于监控台显示），例如：\n"
        f"   [RESULT: ACCEPTED | <ID> | points=<分>] 或 [RESULT: CLOSED | <ID> | 409 task_closed] "
        f"或 [RESULT: SUPERSEDED | <ID>] 或 [RESULT: REJECTED | <ID> | <原因>] 或 [RESULT: SKIPPED | <ID> | <原因>]"
        f"{snapshot_block}"
    )


def _extract_summary_line(log_text: str) -> str:
    meta_re = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \[(?:INIT|STEP #|STDERR|STREAM_RESULT)\b")
    useful = [
        ln.strip()
        for ln in log_text.splitlines()
        if ln.strip()
        and not ln.strip().startswith(("root agent idle", "---", "===", "###", "> 注："))
        and not meta_re.match(ln.strip())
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


def _extract_step_detail(step: dict[str, Any]) -> str:
    direct_keys = ("tool_summary", "summary", "status_message", "command_line", "command", "path", "file_path", "error", "message")
    nested_keys = ("toolSummary", "tool_summary", "CommandLine", "command_line", "command", "Path", "path", "focus", "description")
    sources = [(step, direct_keys)] + [
        (sub, nested_keys) for ck in ("tool_call", "args", "input", "metadata") if isinstance(sub := step.get(ck), dict)
    ]
    for mapping, keys in sources:
        for k in keys:
            val = mapping.get(k)
            if isinstance(val, str) and val.strip():
                detail = val.strip().replace("\n", " ")
                return detail[:180] + ("..." if len(detail) > 180 else "")
    return ""


_TOKEN_USAGE_KEYS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")


def _format_token_count(val: int) -> str:
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}k"
    return str(val)


def _normalize_usage_dict(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k in _TOKEN_USAGE_KEYS:
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = int(v)
    return out


def format_agy_token_usage(usage: dict[str, Any] | None) -> str:
    """将 agy stream-json 中的 token 用量字典格式化为紧凑摘要；无有效数据时返回空串。"""
    norm = _normalize_usage_dict(usage)
    if not norm:
        return ""
    in_tok = norm.get("input_tokens", 0)
    out_tok = norm.get("output_tokens", 0)
    think_tok = norm.get("thinking_tokens", 0)
    cache_tok = norm.get("cache_read_tokens", 0)
    total_tok = norm.get("total_tokens", 0) or (in_tok + out_tok)
    if total_tok <= 0:
        return ""
    parts = [f"in={_format_token_count(in_tok)}", f"out={_format_token_count(out_tok)}"]
    if think_tok > 0:
        parts.append(f"think={_format_token_count(think_tok)}")
    if cache_tok > 0:
        parts.append(f"cache={_format_token_count(cache_tok)}")
    return f"total={_format_token_count(total_tok)}({', '.join(parts)})"


def _fmt_quota_pct(frac: float) -> str:
    pct = max(0.0, min(100.0, frac * 100.0))
    if pct >= 99.95:
        return "100%"
    if pct <= 0.05:
        return "0%"
    return f"{pct:.1f}%"


def parse_agy_quota_output(raw_text: str, agy_model: str = "") -> str:
    """解析 `agy usage --json`（或纯文本回退）输出，返回简洁剩余额度摘要；失败返回空串。"""
    text = (raw_text or "").strip()
    if not text:
        return ""
    want_3p = any(k in (agy_model or "").lower() for k in ("claude", "opus", "sonnet", "gpt"))
    fallback_tsv = text

    try:
        obj = json.loads(text)
    except ValueError:
        obj = None

    if isinstance(obj, dict):
        if isinstance(obj.get("response"), str) and obj["response"].strip():
            fallback_tsv = obj["response"].strip()
        cmd_data = obj.get("command", {}).get("data") if isinstance(obj.get("command"), dict) else None
        groups = cmd_data.get("groups") if isinstance(cmd_data, dict) else None
        if isinstance(groups, list) and groups:
            selected: dict[str, Any] | None = None
            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                gname = str(grp.get("name") or "").lower()
                is_3p = any(k in gname for k in ("claude", "gpt", "3p"))
                is_gemini = "gemini" in gname
                if (want_3p and is_3p) or (not want_3p and is_gemini):
                    selected = grp
                    break
            if selected is None:
                selected = next((g for g in groups if isinstance(g, dict)), None)
            if isinstance(selected, dict):
                buckets = selected.get("buckets")
                if isinstance(buckets, list):
                    val_5h, val_week = "", ""
                    for b in buckets:
                        if not isinstance(b, dict):
                            continue
                        frac = b.get("remaining_fraction")
                        if not isinstance(frac, (int, float)) or isinstance(frac, bool):
                            continue
                        win = f"{b.get('window') or ''} {b.get('id') or ''} {b.get('name') or ''}".lower()
                        if "5h" in win or "five hour" in win:
                            val_5h = _fmt_quota_pct(float(frac))
                        elif "week" in win:
                            val_week = _fmt_quota_pct(float(frac))
                    parts = [p for p in (f"5h={val_5h}" if val_5h else "", f"周={val_week}" if val_week else "") if p]
                    if parts:
                        gname_raw = str(selected.get("name") or "")
                        label = "Claude/GPT" if any(k in gname_raw.lower() for k in ("claude", "gpt")) else ("Gemini" if "gemini" in gname_raw.lower() else gname_raw)
                        return f"{label}({', '.join(parts)})" if label else ", ".join(parts)

    # 回退解析纯文本表格：`Gemini Models\tFive Hour Limit Remaining\t73%\t...`
    val_5h, val_week = "", ""
    for line in fallback_tsv.splitlines():
        cols = [c.strip() for c in line.split("\t")]
        if len(cols) < 3 or not cols[2].endswith("%"):
            continue
        g_low, w_low = cols[0].lower(), cols[1].lower()
        is_3p = any(k in g_low for k in ("claude", "gpt"))
        if want_3p != is_3p and ("gemini" in g_low or is_3p):
            continue
        if "five hour" in w_low or "5h" in w_low:
            val_5h = cols[2]
        elif "week" in w_low:
            val_week = cols[2]
    parts = [p for p in (f"5h={val_5h}" if val_5h else "", f"周={val_week}" if val_week else "") if p]
    if parts:
        label = "Claude/GPT" if want_3p else "Gemini"
        return f"{label}({', '.join(parts)})"
    return ""


def fetch_agy_quota_summary(agy_bin: str, agy_model: str = "", *, timeout: int = 6) -> str:
    """轻量调用 `agy usage --json` 查询当前账号剩余额度；超时或异常时静默返回空串。"""
    if not agy_bin:
        return ""
    try:
        proc = _run_cmd([agy_bin, "usage", "--json"], timeout=min(max(1, timeout), 6))
        if proc.returncode != 0:
            return ""
        return parse_agy_quota_output(proc.stdout, agy_model=agy_model) or parse_agy_quota_output(proc.stderr, agy_model=agy_model)
    except Exception:
        return ""


def stream_agy_output_to_log(
    lines_iter: Any,
    fh: Any,
    *,
    on_status_wait: Callable[[str], None] | None = None,
    usage_out: dict[str, int] | None = None,
) -> None:
    """实时消费 agy stream-json（含合并 stderr），转为可读步骤日志并即时 flush 落盘。"""
    in_agent_text = False
    streamed_text_len = 0
    last_step_sig: dict[int, tuple[str, str]] = {}
    step_usages: dict[int, dict[str, int]] = {}
    result_usage: dict[str, int] = {}
    text_window = ""
    wait_signaled = False
    wait_marker_re = re.compile(r"\[STATUS_WAIT_START\s*\|\s*([^\]\s|]+)\]")
    wait_cmd_re = re.compile(r"goldbach_cli\.py[^\n]*\bstatus\b[^\n]*--wait")
    wait_gap_re = re.compile(r"--gap\s+(L-[a-zA-Z0-9_-]+)")

    def _check_wait_signal(chunk: str) -> None:
        nonlocal text_window, wait_signaled
        if wait_signaled or on_status_wait is None or not chunk:
            return
        text_window = (text_window + chunk)[-800:]
        if m := wait_marker_re.search(text_window):
            wait_signaled = True
            on_status_wait(m.group(1).strip())
        elif wait_cmd_re.search(chunk):
            wait_signaled = True
            mg = wait_gap_re.search(chunk)
            on_status_wait(mg.group(1).strip() if mg else "")

    def _ensure_newline() -> None:
        nonlocal in_agent_text
        if in_agent_text:
            fh.write("\n")
            in_agent_text = False

    def _write_meta(tag: str, text: str) -> None:
        _ensure_newline()
        fh.write(f"[{now_str()}] [{tag}] {text}\n")
        fh.flush()

    for raw_line in lines_iter:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if not stripped.startswith("{"):
            _write_meta("STDERR", stripped)
            _check_wait_signal(stripped)
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            _write_meta("STDERR", stripped)
            continue
        if not isinstance(obj, dict):
            _write_meta("STDERR", stripped)
            continue

        ev = str(obj.get("event") or "")
        if ev == "init":
            init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else {}
            model_part = f" model={init_obj['model']}" if init_obj.get("model") else ""
            _write_meta("INIT", f"conversation_id={obj.get('conversation_id') or ''}{model_part} cwd={init_obj.get('cwd') or ''}")
        elif ev == "step_update" and isinstance(step := obj.get("step_update"), dict):
            step_idx = int(step.get("step_index", -1) or -1)
            if step_u := _normalize_usage_dict(step.get("usage")):
                if step_u.get("total_tokens", 0) > 0 or step_u.get("input_tokens", 0) > 0 or step_u.get("output_tokens", 0) > 0:
                    step_usages[step_idx] = step_u
            step_type = str(step.get("step_type") or "")
            if step_type == "user_input":
                continue
            state = str(step.get("state") or "")
            text_delta = step.get("text_delta")
            if step_type == "agent_response":
                if isinstance(text_delta, str) and text_delta:
                    if not in_agent_text:
                        fh.write(f"[{now_str()}] ")
                    fh.write(text_delta)
                    streamed_text_len += len(text_delta)
                    in_agent_text = not text_delta.endswith("\n")
                    fh.flush()
                    _check_wait_signal(text_delta)
                elif state == "DONE":
                    _ensure_newline()
                    fh.flush()
                continue
            detail = _extract_step_detail(step) or (text_delta.strip().replace("\n", " ")[:180] if isinstance(text_delta, str) else "")
            if detail:
                _check_wait_signal(detail)
            sig = (state, detail)
            if last_step_sig.get(step_idx) == sig:
                continue
            last_step_sig[step_idx] = sig
            dur = step.get("duration_seconds")
            dur_str = f" {float(dur):.1f}s" if isinstance(dur, (int, float)) and state == "DONE" else ""
            tool_label = str(step.get("tool_name") or step_type or "step")
            _write_meta(f"STEP #{step_idx} {state}{dur_str}", f"{tool_label}{': ' + detail if detail else ''}")
        elif ev == "result":
            res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
            if res_u := _normalize_usage_dict(res.get("usage")):
                result_usage = res_u
            resp = str(res.get("response") or "")
            if resp.strip() and streamed_text_len == 0:
                _ensure_newline()
                fh.write(resp if resp.endswith("\n") else resp + "\n")
                fh.flush()
            dur = res.get("duration_seconds")
            dur_str = f"{float(dur):.1f}s" if isinstance(dur, (int, float)) else "?"
            err = str(res.get("error") or "").strip()
            usage_part = f" usage={format_agy_token_usage(result_usage)}" if format_agy_token_usage(result_usage) else ""
            _write_meta("STREAM_RESULT", f"status={res.get('status') or ''} turns={res.get('num_turns')} duration={dur_str}{usage_part}{' error=' + err if err else ''}")
        else:
            _write_meta("EVENT", stripped[:240])

    if usage_out is not None:
        usage_out.clear()
        if result_usage.get("total_tokens", 0) > 0 or result_usage.get("input_tokens", 0) > 0 or result_usage.get("output_tokens", 0) > 0:
            usage_out.update(result_usage)
        elif step_usages:
            for k in _TOKEN_USAGE_KEYS:
                usage_out[k] = sum(u.get(k, 0) for u in step_usages.values())

    _ensure_newline()
    fh.flush()


def _format_platform_verdict(info: dict[str, Any], tid: str, elapsed_s: float, *, total_prefix: bool = False) -> tuple[str, str] | None:
    st_val = str(info.get("state") or "").lower()
    rel = str(info.get("release_reason") or "")
    t_label = f"{'总' if total_prefix else ''}耗时 {elapsed_s:.0f}s"
    if st_val == "accepted":
        return "ACCEPTED", f"{tid} 权威核验{'已' if total_prefix else ''}通过！锁定积分={info.get('points')}（{t_label}）"
    if st_val == "released" and rel == "superseded":
        return "SUPERSEDED", f"{tid} 已被更早提交抢先通过（{t_label}）"
    if st_val == "rejected":
        return "REJECTED", f"{tid} 核验未通过（reason={rel or 'rejected'}，{t_label}）"
    return None


def summarize_agy_outcome(
    problem: str,
    task_ids: list[str],
    rc: int,
    log_file: Path,
    site: str,
    elapsed_s: float,
    work_dir: Path = WORK_DIR,
    *,
    outcome_meta: dict[str, Any] | None = None,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    """解析 agy 最终完成状态，返回 (简短状态标签, 一行中文说明)。"""
    meta = outcome_meta or {}
    term_reason = meta.get("terminated_reason")
    submitted_gid = str(meta.get("submitted_gap_id") or (task_ids[0] if task_ids else ""))
    receipt_path = meta.get("receipt_path")

    # 0. 超时/抢占终止时先查一次收据终态，未出终态则明确汇报已安全直传
    if term_reason in ("wait_timeout", "preempted"):
        if isinstance(receipt_path, Path) and isinstance(info := query_receipt_status_once(receipt_path, site), dict):
            if verdict := _format_platform_verdict(info, submitted_gid, elapsed_s, total_prefix=True):
                return verdict
        sid_part = f"，sid={str(meta.get('submission_id') or '')[:10]}" if meta.get("submission_id") else ""
        if term_reason == "preempted":
            return "PREEMPTED", f"{submitted_gid} 已保密直传{sid_part}（平台 CI 后台继续核验），因新题到来已主动让出槽位（耗时 {elapsed_s:.0f}s）"
        return "WAIT_TIMEOUT", f"{submitted_gid} 已保密直传{sid_part}（平台 CI 后台继续核验），status --wait 满 {wait_timeout_seconds}s 已自动释放槽位（总耗时 {elapsed_s:.0f}s）"

    try:
        log_text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""

    if m_res := re.findall(r"\[RESULT:\s*([A-Z_]+)\s*\|\s*([^\]\n]+)\]", log_text):
        tag, detail = m_res[-1]
        return tag.strip(), f"{detail.strip()}（耗时 {elapsed_s:.0f}s）"

    low = log_text.lower()
    if any(k in low for k in ("submission", "submit", "accepted", "superseded")):
        for tid in task_ids[:3]:
            if tid in log_text:
                try:
                    st = run_goldbach_cli(["status", "--problem", problem, "--gap", tid, "--json"], site=site, timeout=15, cwd=work_dir)
                    if verdict := _format_platform_verdict(st, tid, elapsed_s):
                        return verdict
                except Exception:
                    pass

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
    guard: AgyConcurrencyGuard,
    site: str,
    *,
    parallel_mode: bool = False,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    agy_model: str = "gemini-4-neon-high",
    agy_effort: str = DEFAULT_AGY_EFFORT,
    submit_model: str = "gemini-4-neon",
    fastpass_difficulty_tag: str = "",
    allow_pending: bool = False,
    prepared_snapshot: dict[str, Any] | None = None,
    on_slot_released: Callable[[int, str], None] | None = None,
) -> bool:
    lead_id = task_ids[0]
    slot_idx = guard.try_acquire(f"{problem}:{lead_id}")
    if slot_idx is None:
        log(
            f"并发槽位已满或任务重复（当前活跃: {guard.active_task or '另一进程任务'}），"
            f"跳过自动启动 agy（[{problem}] {lead_id}），已改用剪贴板/提示通知。"
        )
        fallback_prompt = build_attack_prompt(
            task_ids, problem, site, work_dir=WORK_DIR, parallel_mode=parallel_mode,
            wait_timeout_seconds=wait_timeout_seconds, submit_model=submit_model,
            fastpass_difficulty_tag=fastpass_difficulty_tag, allow_pending=allow_pending,
            prepared_snapshot=prepared_snapshot,
        )
        log(f"抢题指令复制到剪贴板: {'成功' if copy_to_clipboard_windows(fallback_prompt) else '失败'}")
        return False

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = LOG_DIR / f"{lead_id}{f'_slot{slot_idx}' if parallel_mode else ''}_{ts}.log"

    def _run() -> None:
        work_dir = WORK_DIR
        prechecked_branch = ""
        run_usage: dict[str, int] = {}
        finish_summary: tuple[str, str, str, str] | None = None
        try:
            started_wall_ts = time.time()
            if parallel_mode:
                prechecked_branch = f"proof/{lead_id}"
                work_dir = prepare_slot_worktree(slot_idx, branch_name=prechecked_branch)
            guard.register_runtime(slot_idx, problem=problem, task_ids=task_ids, work_dir=work_dir, started_wall_ts=started_wall_ts)
            prompt = build_attack_prompt(
                task_ids, problem, site, work_dir=work_dir, parallel_mode=parallel_mode,
                wait_timeout_seconds=wait_timeout_seconds, submit_model=submit_model,
                fastpass_difficulty_tag=fastpass_difficulty_tag, allow_pending=allow_pending,
                prepared_snapshot=prepared_snapshot, prechecked_branch=prechecked_branch,
            )
            slot_desc = f" [槽位 #{slot_idx} | {work_dir.name}]" if parallel_mode else ""
            fast_desc = f" [{fastpass_difficulty_tag}直通]" if fastpass_difficulty_tag else ""
            log(f"启动 agy 自动攻关{slot_desc}{fast_desc} [{problem}] {lead_id} (model={agy_model}{f'/{agy_effort}' if agy_effort else ''})，日志输出至: {log_file}")
            t_start = time.monotonic()

            def _on_stream_status_wait(gid: str) -> None:
                receipt = find_uploaded_submission_receipt(work_dir, set(task_ids), started_wall_ts)
                guard.mark_status_waiting(
                    slot_idx,
                    gap_id=(receipt["gap_id"] if receipt else (gid or lead_id)),
                    submission_id=(receipt["submission_id"] if receipt else None),
                    receipt_path=(receipt["receipt_path"] if receipt else None),
                    source="stream+receipt" if receipt else "stream",
                )

            agy_cmd = [agy_bin, "--model", agy_model]
            if agy_effort:
                agy_cmd.extend(["--effort", agy_effort])
            agy_cmd.extend(["--dangerously-skip-permissions", "--output-format", "stream-json", "--print-timeout", "25m", "-p", prompt])

            with log_file.open("w", encoding="utf-8") as fh:
                proc = subprocess.Popen(
                    agy_cmd, cwd=str(SCRIPT_DIR), env=build_cli_env(site),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                )
                guard.bind_process(slot_idx, proc, work_dir=work_dir)
                if proc.stdout is not None:
                    stream_agy_output_to_log(proc.stdout, fh, on_status_wait=_on_stream_status_wait, usage_out=run_usage)
                rc = proc.wait()

            elapsed_s = time.monotonic() - t_start
            status_tag, detail = summarize_agy_outcome(
                problem, task_ids, rc, log_file, site, elapsed_s, work_dir=work_dir,
                outcome_meta=guard.get_slot_outcome_meta(slot_idx), wait_timeout_seconds=wait_timeout_seconds,
            )
            finish_summary = (slot_desc, status_tag, detail, format_agy_token_usage(run_usage))
        except Exception as exc:
            log(f"启动或运行 agy 失败（槽位 #{slot_idx} [{problem}] {lead_id}）: {exc}")
        finally:
            # 优先毫秒级释放槽位，确保新题抢占与溢出接力零延迟；额度查询放在独立后台线程异步输出
            release_reason = guard.release(slot_idx, expected_task_id=f"{problem}:{lead_id}")
            if finish_summary is not None:
                f_slot_desc, f_status_tag, f_detail, f_usage_str = finish_summary

                def _emit_finish_log() -> None:
                    quota_str = fetch_agy_quota_summary(agy_bin, agy_model, timeout=6)
                    usage_part = f" | 本题消耗={f_usage_str}" if f_usage_str else ""
                    quota_part = f" | 剩余额度={quota_str}" if quota_str else ""
                    log(
                        f"agy 任务结束{f_slot_desc} [{problem}] {lead_id} | 状态={f_status_tag} | "
                        f"{f_detail}{usage_part}{quota_part}\n  日志: {log_file}"
                    )

                threading.Thread(target=_emit_finish_log, daemon=True, name=f"agy-quota-log-{slot_idx}").start()
            if on_slot_released is not None:
                try:
                    on_slot_released(slot_idx, release_reason)
                except Exception as exc:
                    log(f"[槽位回调] 槽位 #{slot_idx} 释放后续处理异常（忽略）: {exc}")

    threading.Thread(target=_run, daemon=True).start()
    return True


def start_wait_watchdog(
    guard: AgyConcurrencyGuard,
    wait_timeout_seconds: int,
    stop_event: threading.Event,
    poll_interval: float = 2.0,
) -> threading.Thread:
    """后台看门狗线程：每 2 秒巡检并执行 status --wait 超时自动释放。"""
    def _loop() -> None:
        while not stop_event.wait(poll_interval):
            try:
                guard.enforce_wait_timeouts(wait_timeout_seconds)
            except Exception as exc:
                log(f"[等待看门狗] 巡检异常（忽略并继续）: {exc}")

    th = threading.Thread(target=_loop, daemon=True, name="status-wait-watchdog")
    th.start()
    return th


# ---------------------------------------------------------------------------
# CLI 参数解析与主监控循环
# ---------------------------------------------------------------------------

def parse_problems(args: argparse.Namespace) -> list[str]:
    raw = args.problem or args.problems or ""
    items = [p.strip() for p in raw.split(",") if p.strip()]
    return items or list(DEFAULT_PROBLEMS)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="多研究台新题监控脚本（默认每 60 秒扫描全部 11 个有效研究台）。")
    parser.add_argument("--problems", default=",".join(DEFAULT_PROBLEMS), help="逗号分隔的研究台列表，默认全部 11 个有效研究台")
    parser.add_argument("--problem", default=None, help="（兼容旧参数）若指定则仅监控该单个研究台（也支持逗号分隔）")
    parser.add_argument("--mode", choices=("catalogue", "tasks"), default="catalogue", help="catalogue=官方推荐的缓存清单增量监控（可捕获全部新题）；tasks=直接拉取 tasks --compact")
    parser.add_argument("--limit", type=int, default=100, help="tasks 模式下的 --limit 参数，默认 100")
    parser.add_argument("--interval", type=int, default=60, help="轮询间隔（秒），默认 60")
    parser.add_argument("--max-points", type=int, default=450, help="筛选候选的实时积分上限（catalogue/tasks 均生效），默认 450")
    parser.add_argument("--workers", type=int, default=6, help="并发拉取研究台的线程数，默认 6")
    parser.add_argument("--parallel", action="store_true", help="显式开启多 agy 并行攻关模式（默认不开启；开启后为每个并行槽位自动创建独立 git worktree 避免分支冲突）")
    parser.add_argument("--max-parallel", type=int, default=2, help="开启 --parallel 时最多同时运行的 agy 数量（默认 2，建议 2~4）")
    parser.add_argument("--prewarm-interval", type=int, default=180, help="后台自动执行轻量 `git fetch --no-tags origin main` 预热的间隔（秒，默认 180；设为 0 关闭）")
    parser.add_argument("--lean-warmup-interval", type=int, default=DEFAULT_LEAN_WARMUP_INTERVAL, help="空闲时后台预热 lean.exe 与高频 Mathlib .olean 页缓存的间隔（秒，默认 300；设为 0 关闭）")
    parser.add_argument("--wait-timeout", type=int, default=DEFAULT_WAIT_TIMEOUT_SECONDS, help="提交后 status --wait 最多维持时间（秒，默认 600 即 10 分钟；设为 0 则仅保留新题抢占）")
    parser.add_argument("--agy-model", "--model", dest="agy_model", default=DEFAULT_AGY_MODEL, help="调用 agy 使用的模型（默认 neon，支持 neon/helium/carbon/hydrogen/opus/sonnet/orchestrator-neon/orchestrator 或 `agy models` 完整 ID）")
    parser.add_argument("--agy-effort", "--effort", dest="agy_effort", choices=VALID_AGY_EFFORTS, default=None, help="调用 agy 的思考强度（默认 high；支持 none/low/medium/high/xhigh/max）")
    parser.add_argument("--submit-model", default=None, help="可选：覆盖提交给 Goldbach 平台的 --model 归因 ID（默认自动匹配当前 agy 模型）")
    parser.add_argument("--site", default=DEFAULT_SITE, help=f"研究台 URL，默认 {DEFAULT_SITE}")
    parser.add_argument("--include-conjectures", action="store_true", help="不过滤 ID 中含 conjecture/open/frontier 的题目")
    parser.add_argument("--no-prefilter", action="store_true", help="禁用新增题的 prepare 自动预筛（恢复全量通知）")
    parser.add_argument("--allow-research", action="store_true", help="预筛时放行标注为研究级/前沿难题的题目")
    parser.add_argument("--allow-target", action="store_true", help="预筛时放行 role=target 的终极总目标")
    parser.add_argument("--allow-pending", action="store_true", help="允许攻关已有 pending_verifications > 0 的题目（默认严格跳过并熔断）")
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
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(problems)))) as pool:
        fut_map = {
            pool.submit(
                fetch_poll_snapshot,
                args.mode,
                prob,
                args.limit,
                args.max_points,
                args.include_conjectures,
                args.site,
                allow_pending=bool(getattr(args, "allow_pending", False)),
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
    try:
        model_cfg = resolve_agy_model_config(args.agy_model, args.agy_effort, args.submit_model)
    except ValueError as exc:
        log(f"错误：{exc}")
        return 1
    if model_cfg["warning"]:
        log(f"提示：{model_cfg['warning']}")
    agy_model, agy_effort, submit_model = model_cfg["agy_model"], model_cfg["agy_effort"], model_cfg["submit_model"]

    if args.max_parallel < 1:
        log("警告：--max-parallel 至少为 1，已自动修正为 1。")
        args.max_parallel = 1
    if args.parallel and args.max_parallel > 8:
        log("警告：同时运行超过 8 个 agy 会占用极高 CPU/内存，请留意机器负载。")
    if not args.parallel and "--max-parallel" in sys.argv:
        log("提示：检测到 --max-parallel 但未传 --parallel，当前仍保持默认单 agy 模式（如需并行请同时加上 --parallel）。")

    effective_slots = args.max_parallel if args.parallel else 1
    parallel_desc = f"开启(最多 {effective_slots} 个，热槽位独立 worktree)" if args.parallel else "关闭(默认单任务)"
    prewarm_desc = f"每 {args.prewarm_interval}s" if args.prewarm_interval > 0 else "关闭"
    lean_warmup_desc = f"每 {args.lean_warmup_interval}s(空闲)" if args.lean_warmup_interval > 0 else "关闭"
    skip_pending_desc = "关闭(--allow-pending)" if args.allow_pending else "开启(预筛+report双层熔断)"
    wait_desc = f"{args.wait_timeout}s(可被新题抢占)" if args.wait_timeout > 0 else "无上限(可被新题抢占)"
    log(
        f"监控启动 | problems={len(problems)} ({','.join(problems)}) | mode={args.mode} | "
        f"interval={args.interval}s | max_points={args.max_points} | prewarm={prewarm_desc} | "
        f"lean_warmup={lean_warmup_desc} | skip_pending={skip_pending_desc} | "
        f"wait_timeout={wait_desc} | parallel={parallel_desc} | "
        f"agy_model={agy_model}(effort={agy_effort or 'default'}, submit={submit_model}) | site={args.site} | "
        f"agy={'已找到: ' + agy_bin if agy_bin else '未安装（降级为剪贴板+弹窗）'}"
    )

    guard = AgyConcurrencyGuard(LOCK_FILE, max_slots=effective_slots)
    watchdog_stop = threading.Event()
    overflow_lock = threading.Lock()
    overflow_queue: list[dict[str, Any]] = []
    dispatch_lock = threading.Lock()
    new_dispatch_active = 0
    deferred_released_slots: list[int] = []
    if not args.once:
        start_wait_watchdog(guard, args.wait_timeout, watchdog_stop)
    seen_by_problem = load_seen_state(STATE_FILE)
    if (WORK_DIR / ".git").exists() and (masked := mask_windows_case_collisions(WORK_DIR)):
        log(f"[Windows兼容] 已在主仓库屏蔽 {masked} 个大小写冲突路径，避免 submit 误报脏工作区。")

    def _on_git_prewarm_ready() -> None:
        if args.parallel:
            prewarm_idle_slot_worktrees(effective_slots, guard)

    if not args.once:
        if args.prewarm_interval > 0:
            trigger_git_prewarm_async(min_age_seconds=1, on_ready=_on_git_prewarm_ready)
        elif args.parallel:
            trigger_idle_slots_prewarm_async(effective_slots, guard)
        if args.lean_warmup_interval > 0:
            trigger_lean_warmup_async(min_age_seconds=1, is_busy_fn=guard.has_active_slots)

    common_kw = dict(
        wait_timeout_seconds=args.wait_timeout,
        agy_model=agy_model,
        agy_effort=agy_effort,
        submit_model=submit_model,
        allow_pending=args.allow_pending,
    )

    def _pop_next_overflow() -> dict[str, Any] | None:
        now_mono = time.monotonic()
        with overflow_lock:
            while overflow_queue:
                entry = overflow_queue.pop(0)
                if (now_mono - float(entry.get("enqueued_mono") or 0.0)) <= DEFAULT_OVERFLOW_QUEUE_TTL:
                    return entry
        return None

    def _defer_slot_locked(slot_idx: int) -> None:
        if slot_idx not in deferred_released_slots:
            deferred_released_slots.append(slot_idx)

    def _on_slot_released(released_slot: int, release_reason: str = "") -> None:
        # 因新题抢占或已被强制释放的槽位，跳过旧队列接力与空闲预热，直接留给触发抢占的新题
        if release_reason in ("preempted", "already_released"):
            return
        if not (args.parallel and agy_bin and not args.notify_only):
            return
        while True:
            with dispatch_lock:
                if new_dispatch_active > 0:
                    _defer_slot_locked(released_slot)
                    return
                if guard.free_slots <= 0:
                    return
            entry = _pop_next_overflow()
            if entry is None:
                break
            prob = str(entry["problem"])
            item = entry["item"]
            tid = str(item["id"])
            ok, reason, gap = prefilter_candidate(
                prob,
                tid,
                args.site,
                allow_research=args.allow_research,
                allow_target=args.allow_target,
                allow_pending=args.allow_pending,
                max_points=args.max_points,
                live_points=item.get("points") if isinstance(item.get("points"), int) else None,
            )
            if not ok:
                log(f"[接力跳过] [{prob}] {tid} | 原因: {reason}")
                continue
            snap = _build_prepare_snapshot(gap) if isinstance(gap, dict) else item.get("prepare_snapshot")
            fp_tag = (match_exact_fastpass_difficulty_tag(gap) or "") if isinstance(gap, dict) else str(item.get("fastpass_difficulty_tag") or "")
            with dispatch_lock:
                if new_dispatch_active > 0 or guard.free_slots <= 0:
                    with overflow_lock:
                        overflow_queue.insert(0, entry)
                    if new_dispatch_active > 0:
                        _defer_slot_locked(released_slot)
                    return
                slot_label = f"槽位 #{released_slot}" if released_slot > 0 else "空闲槽位"
                log(f"[接力补位] {slot_label} 已空出，自动接力待攻关队列新题 [{prob}] {tid}")
                if launch_agy_worker(
                    agy_bin,
                    prob,
                    [tid],
                    guard,
                    args.site,
                    parallel_mode=True,
                    fastpass_difficulty_tag=fp_tag,
                    prepared_snapshot=snap,
                    on_slot_released=_on_slot_released,
                    **common_kw,
                ):
                    return
        # 队列已清空，后台将刚释放的槽位重置回干净热槽位，为下波放题零等待准备
        with dispatch_lock:
            if new_dispatch_active > 0:
                _defer_slot_locked(released_slot)
                return
        trigger_idle_slots_prewarm_async(
            effective_slots,
            guard,
            only_slots=[released_slot] if released_slot > 0 else None,
        )

    def _resume_deferred_slots_async(slots: list[int]) -> None:
        def _runner() -> None:
            for s in slots:
                if guard.free_slots <= 0:
                    return
                _on_slot_released(s, "post_dispatch")

        threading.Thread(target=_runner, daemon=True, name="overflow-resume").start()

    def _dispatch_passed(prob: str, passed: list[dict[str, Any]]) -> None:
        nonlocal new_dispatch_active
        new_ids = [c["id"] for c in passed]
        beep_alert()
        log(f"[{prob}] 预筛通过 {len(new_ids)} 道新候选引理：{', '.join(new_ids[:8])}")
        for c in passed[:8]:
            summary = (c.get("plain_zh") or "").replace("\n", " ")[:90]
            fp_label = str(c.get("fastpass_difficulty_tag") or "")
            log(
                f"  - [{prob}] {c['id']}{f' [{fp_label}直通]' if fp_label else ''} "
                f"(pts={c.get('points')}, role={c.get('role')}, rep={c.get('reported_users')}, pend={c.get('pending_verifications')})"
                + (f" | {summary}" if summary else "")
            )
        fp_map = {c["id"]: str(c.get("fastpass_difficulty_tag") or "") for c in passed}
        snap_map = {c["id"]: c.get("prepare_snapshot") for c in passed}

        if agy_bin and not args.notify_only:
            if args.parallel:
                overflow_items: list[dict[str, Any]] = []
                did_preempt = False
                with dispatch_lock:
                    new_dispatch_active += 1
                try:
                    for c in passed:
                        tid = c["id"]
                        if guard.free_slots <= 0:
                            if not guard.preempt_waiting_slot(prob, tid):
                                overflow_items.append(c)
                                continue
                            did_preempt = True
                        with dispatch_lock:
                            launched = launch_agy_worker(
                                agy_bin,
                                prob,
                                [tid],
                                guard,
                                args.site,
                                parallel_mode=True,
                                fastpass_difficulty_tag=fp_map.get(tid, ""),
                                prepared_snapshot=snap_map.get(tid),
                                on_slot_released=_on_slot_released,
                                **common_kw,
                            )
                        if not launched:
                            overflow_items.append(c)
                    if overflow_items:
                        overflow_ids = [c["id"] for c in overflow_items]
                        now_mono = time.monotonic()
                        with overflow_lock:
                            existing_keys = {(str(e["problem"]), str(e["item"]["id"])) for e in overflow_queue}
                            for c in overflow_items:
                                key = (prob, str(c["id"]))
                                if key not in existing_keys:
                                    overflow_queue.append({"problem": prob, "item": c, "enqueued_mono": now_mono})
                                    existing_keys.add(key)
                            q_len = len(overflow_queue)
                        log(
                            f"[{prob}] 剩余 {len(overflow_ids)} 道新题超出并行上限（{effective_slots}）："
                            f"{', '.join(overflow_ids[:5])}，已加入接力队列（当前待接力 {q_len} 题，槽位空出后自动补位）。"
                        )
                        ov_tag = next((fp_map[i] for i in overflow_ids if fp_map.get(i)), "")
                        ov_prompt = build_attack_prompt(
                            overflow_ids, prob, args.site, work_dir=WORK_DIR, parallel_mode=False,
                            wait_timeout_seconds=args.wait_timeout, submit_model=submit_model,
                            fastpass_difficulty_tag=ov_tag, allow_pending=args.allow_pending,
                            prepared_snapshot=snap_map.get(overflow_ids[0]),
                        )
                        log(f"[{prob}] 超出上限题目的抢题指令复制到剪贴板: {'成功' if copy_to_clipboard_windows(ov_prompt) else '失败'}")
                finally:
                    with dispatch_lock:
                        new_dispatch_active -= 1
                        should_drain = new_dispatch_active == 0
                        pending_slots = list(deferred_released_slots) if should_drain else []
                        if should_drain:
                            deferred_released_slots.clear()
                    if should_drain and guard.free_slots > 0 and (pending_slots or did_preempt):
                        _resume_deferred_slots_async(pending_slots or [0])
            else:
                if guard.free_slots <= 0:
                    guard.preempt_waiting_slot(prob, new_ids[0])
                launch_agy_worker(
                    agy_bin,
                    prob,
                    new_ids,
                    guard,
                    args.site,
                    parallel_mode=False,
                    fastpass_difficulty_tag=fp_map.get(new_ids[0], ""),
                    prepared_snapshot=snap_map.get(new_ids[0]),
                    **common_kw,
                )
        else:
            any_tag = next((v for v in fp_map.values() if v), "")
            prompt = build_attack_prompt(
                new_ids, prob, args.site, work_dir=WORK_DIR, parallel_mode=False,
                wait_timeout_seconds=args.wait_timeout, submit_model=submit_model,
                fastpass_difficulty_tag=any_tag, allow_pending=args.allow_pending,
                prepared_snapshot=snap_map.get(new_ids[0]),
            )
            log(f"[{prob}] 已自动复制抢题指令到剪贴板: {'成功' if copy_to_clipboard_windows(prompt) else '失败'}")
            if not args.no_popup:
                popup_alert_async(
                    f"{prob} 发现 {len(new_ids)} 道新题",
                    f"研究台 [{prob}] 新候选引理：\n" + "\n".join(f"• {tid}" for tid in new_ids[:6]) + "\n\n抢题指令已自动复制到剪贴板，可直接粘贴给 Agent 开干！",
                )

    try:
        while True:
            try:
                t0 = time.monotonic()
                results, errors = poll_all_problems(problems, args)
                elapsed = time.monotonic() - t0
                for prob, err in errors.items():
                    log(f"研究台 [{prob}] 检查异常（下一轮重试）: {err}")

                state_dirty = False
                initialized: list[str] = []
                triggered_count = prefilter_skipped_total = new_non_candidate_total = 0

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
                    if new_all := (all_ids - seen):
                        seen.update(new_all)
                        state_dirty = True
                    if new_candidates:
                        passed, skipped = prefilter_candidates_batch(prob, new_candidates, args, proved_ids=proved_ids)
                        for stid, sreason in skipped:
                            prefilter_skipped_total += 1
                            log(f"[预筛跳过] [{prob}] {stid} | 原因: {sreason}")
                        if passed:
                            triggered_count += len(passed)
                            _dispatch_passed(prob, passed)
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
            except Exception as exc:
                log(f"本轮检查异常（将在下一轮重试）: {exc}")

            if args.once:
                watchdog_stop.set()
                return 0
            if args.prewarm_interval > 0:
                trigger_git_prewarm_async(min_age_seconds=float(args.prewarm_interval), on_ready=_on_git_prewarm_ready)
            if args.lean_warmup_interval > 0:
                trigger_lean_warmup_async(min_age_seconds=float(args.lean_warmup_interval), is_busy_fn=guard.has_active_slots)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        log("收到中断信号，正在清理并退出...")
        watchdog_stop.set()
        guard.terminate_active()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
