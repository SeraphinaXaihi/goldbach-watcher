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
from typing import Any, Callable

try:
    import winsound
except ImportError:  # 非 Windows 兜底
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

_GIT_WORKTREE_LOCK = threading.Lock()
_GIT_PREWARM_STATE_LOCK = threading.Lock()
_LAST_GIT_FETCH_TS: float = 0.0
_LAST_ORIGIN_MAIN_SHA: str = ""
_GIT_PREWARM_RUNNING: bool = False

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


def resolve_git_dir(work_dir: Path) -> Path | None:
    """解析普通 git 仓库或 git worktree 对应的真实 .git 元数据目录（纯文件读取，不启动子进程）。"""
    dot_git = work_dir / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        for line in text.splitlines():
            if line.lower().startswith("gitdir:"):
                raw_path = line.split(":", 1)[1].strip()
                p = Path(raw_path)
                if not p.is_absolute():
                    p = (work_dir / p).resolve()
                return p if p.is_dir() else None
    return None


def find_uploaded_submission_receipt(
    work_dir: Path,
    task_ids: set[str],
    started_wall_ts: float,
) -> dict[str, Any] | None:
    """检查该槽位对应的 git 目录中是否已落盘本次任务的“已上传”直传/认领收据（客观铁证）。"""
    git_dir = resolve_git_dir(work_dir)
    if git_dir is None:
        return None
    best: dict[str, Any] | None = None
    patterns = ("goldbach-direct-*.json", "goldbach-task*.json")
    for pat in patterns:
        for receipt_path in git_dir.glob(pat):
            if not receipt_path.is_file():
                continue
            try:
                mtime = receipt_path.stat().st_mtime
            except OSError:
                continue
            # 仅认定本次任务启动后新写入/更新的收据，避免误判同槽位历史残留收据
            if mtime < started_wall_ts - 2.0:
                continue
            try:
                data = json.loads(receipt_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            gap_obj = data.get("gap")
            gap_id = str(gap_obj.get("id") or "") if isinstance(gap_obj, dict) else ""
            if not gap_id or (task_ids and gap_id not in task_ids):
                continue
            req = data.get("requested")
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
    """精准清理指定题号残留的 `goldbach_cli.py status ... --wait` 后台子进程（避免 daemon 托管进程泄漏）。"""
    if not task_id or os.name != "nt":
        return 0
    safe_tid = task_id.replace("'", "''")
    ps_script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        f"$tid='{safe_tid}'; "
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.ProcessId -ne $PID "
        "-and $_.Name -match '^(python|py)' "
        "-and $_.CommandLine -and $_.CommandLine -like '*goldbach_cli.py*' "
        "-and $_.CommandLine -like '*status*' "
        "-and $_.CommandLine -like '*--wait*' "
        "-and $_.CommandLine -like ('*' + $tid + '*') "
        "} | ForEach-Object { $_.ProcessId }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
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
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
            )
            killed += 1
        except Exception:
            pass
    return killed


def query_receipt_status_once(receipt_path: Path | None, site: str) -> dict[str, Any] | None:
    """使用官方 CLI 的 poll_status 对已落盘收据做一次轻量即时状态查询（不依赖当前 git HEAD）。"""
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
    """多槽位并发管理器（进程内锁 + 文件锁），支持等待态检测、10 分钟超时释放、新题抢占与退出级联清理。"""

    def __init__(self, lock_path: Path, max_slots: int = 1) -> None:
        self._lock_path = lock_path
        self._max_slots = max(1, max_slots)
        self._thread_lock = threading.Lock()
        self._slots: dict[int, dict[str, Any]] = {}
        self._procs: dict[int, subprocess.Popen[str]] = {}
        self._runtime: dict[int, dict[str, Any]] = {}
        self._done_events: dict[int, threading.Event] = {}

    def _read_external_active(self) -> list[dict[str, Any]]:
        """读取锁文件中仍存活的外部进程占用记录。"""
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
        external_alive: list[dict[str, Any]] = []
        for item in items:
            owner_pid = int(item.get("pid", 0) or 0)
            agy_pid = int(item.get("agy_pid", 0) or 0)
            if owner_pid == my_pid:
                continue
            if is_pid_alive(owner_pid) or is_pid_alive(agy_pid):
                external_alive.append(item)
        return external_alive

    def _flush_lock_locked(self) -> None:
        external = self._read_external_active()
        combined = external + [dict(v) for v in self._slots.values()]
        if not combined:
            self._lock_path.unlink(missing_ok=True)
            return
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "max_slots": self._max_slots,
            "updated_at": now_str(),
            "active_count": len(combined),
            "active_slots": combined,
        }
        # 保留顶层字段以兼容旧工具读取
        if combined:
            payload["task_id"] = combined[0].get("task_id")
            if combined[0].get("agy_pid") is not None:
                payload["agy_pid"] = combined[0].get("agy_pid")
        tmp = self._lock_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._lock_path)

    def try_acquire(self, task_id: str) -> int | None:
        """尝试为 task_id 申请一个槽位编号（1..max_slots），已满或重复则返回 None。"""
        with self._thread_lock:
            external = self._read_external_active()
            all_active = external + list(self._slots.values())
            if any(item.get("task_id") == task_id for item in all_active):
                return None
            if len(all_active) >= self._max_slots:
                return None
            used_slots = {
                int(item.get("slot", 0) or 0)
                for item in all_active
                if int(item.get("slot", 0) or 0) > 0
            }
            slot_idx = next(
                (i for i in range(1, self._max_slots + 1) if i not in used_slots),
                None,
            )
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
            rt = self._runtime.get(slot_idx)
            if rt is not None:
                rt["problem"] = problem
                rt["task_ids"] = list(task_ids)
                rt["work_dir"] = work_dir
                rt["started_wall_ts"] = started_wall_ts
            if slot_idx in self._slots:
                self._slots[slot_idx]["work_dir"] = str(work_dir)
                self._flush_lock_locked()

    def bind_process(
        self,
        slot_idx: int,
        proc: subprocess.Popen[str],
        work_dir: Path | None = None,
    ) -> None:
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
        """将指定槽位标记为已提交并进入 status --wait 监听阶段（幂等，首次切换返回 True）。"""
        switched = False
        log_line = ""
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
                rt["wait_started_mono"] = (
                    wait_started_mono if wait_started_mono is not None else time.monotonic()
                )
                switched = True
                if slot_idx in self._slots:
                    self._slots[slot_idx]["phase"] = "status_waiting"
                    self._slots[slot_idx]["wait_started_at"] = now_str()
                    if rt.get("submitted_gap_id"):
                        self._slots[slot_idx]["submitted_gap_id"] = rt["submitted_gap_id"]
                    self._flush_lock_locked()
                gid_disp = rt.get("submitted_gap_id") or (rt["task_ids"][0] if rt["task_ids"] else "?")
                sid_disp = f"，sid={rt['submission_id'][:10]}" if rt.get("submission_id") else ""
                log_line = (
                    f"[等待监听] 槽位 #{slot_idx} [{rt.get('problem') or '?'}] {gid_disp} "
                    f"已完成提交并进入 status --wait（检测来源={source}{sid_disp}，可超时释放或被新题抢占）"
                )
        if switched and log_line:
            log(log_line)
        return switched

    def refresh_waiting_states(self) -> None:
        """扫描本进程活跃槽位的本地直传收据，客观检测已完成 submit 上传并进入 status --wait 的槽位。"""
        with self._thread_lock:
            candidates = [
                (
                    slot_idx,
                    Path(rt["work_dir"]),
                    set(rt.get("task_ids") or []),
                    float(rt.get("started_wall_ts") or 0.0),
                    str(rt.get("phase") or "working"),
                    rt.get("receipt_path"),
                )
                for slot_idx, rt in self._runtime.items()
                if not rt.get("terminating") and (rt.get("phase") != "status_waiting" or rt.get("receipt_path") is None)
            ]
        for slot_idx, work_dir, task_ids, started_wall_ts, _phase, _receipt in candidates:
            receipt = find_uploaded_submission_receipt(work_dir, task_ids, started_wall_ts)
            if receipt is None:
                continue
            age = max(0.0, time.time() - float(receipt["mtime"]))
            wait_mono = time.monotonic() - age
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

    def _terminate_slot_process(
        self,
        slot_idx: int,
        *,
        reason: str,
        banner: str,
    ) -> threading.Event | None:
        """内部统一终止单个槽位的 agy 进程树与残留 status --wait 子进程。"""
        with self._thread_lock:
            rt = self._runtime.get(slot_idx)
            if rt is None or rt.get("terminating"):
                return None
            rt["terminating"] = True
            rt["terminated_reason"] = reason
            proc = self._procs.get(slot_idx)
            done_ev = self._done_events.get(slot_idx)
            target_gap = str(
                rt.get("submitted_gap_id")
                or (rt["task_ids"][0] if rt.get("task_ids") else "")
            )
            if slot_idx in self._slots:
                self._slots[slot_idx]["phase"] = f"terminating:{reason}"
                self._flush_lock_locked()

        log(banner)
        if proc is not None and proc.poll() is None:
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
                log(f"结束槽位 #{slot_idx} agy 进程树失败（PID={proc.pid}）: {exc}")
        if target_gap:
            killed_orphans = kill_orphan_status_wait_processes(target_gap)
            if killed_orphans:
                log(f"已额外清理槽位 #{slot_idx}（{target_gap}）残留的 {killed_orphans} 个 status --wait 子进程。")
        return done_ev

    def enforce_wait_timeouts(self, wait_timeout_seconds: int) -> int:
        """巡检所有处于 status --wait 的槽位，若等待时长达到上限则自动终止并释放槽位。"""
        self.refresh_waiting_states()
        if wait_timeout_seconds <= 0:
            return 0
        now_mono = time.monotonic()
        expired: list[tuple[int, str, str, float]] = []
        with self._thread_lock:
            for slot_idx, rt in self._runtime.items():
                if rt.get("terminating") or rt.get("phase") != "status_waiting":
                    continue
                ws = rt.get("wait_started_mono")
                if not isinstance(ws, (int, float)):
                    continue
                waited = now_mono - float(ws)
                if waited >= wait_timeout_seconds:
                    gid = str(rt.get("submitted_gap_id") or (rt["task_ids"][0] if rt.get("task_ids") else "?"))
                    prob = str(rt.get("problem") or "?")
                    expired.append((slot_idx, prob, gid, waited))

        count = 0
        for slot_idx, prob, gid, waited in expired:
            ev = self._terminate_slot_process(
                slot_idx,
                reason="wait_timeout",
                banner=(
                    f"[等待超时] 槽位 #{slot_idx} [{prob}] {gid} 已在 status --wait 持续等待 "
                    f"{waited:.0f}s（达到上限 {wait_timeout_seconds}s），正在结束等待进程以释放槽位"
                    f"（证明已保密直传，平台 CI 将继续在后台核验）..."
                ),
            )
            if ev is not None:
                count += 1
        return count

    def preempt_waiting_slot(self, new_problem: str, new_task_id: str, wait_release_s: float = 12.0) -> bool:
        """当无空闲槽位且出现新可执行题目时，抢占并结束等待最久的 status --wait 槽位，等待其完全释放。"""
        self.refresh_waiting_states()
        victim: tuple[int, str, str, float] | None = None
        now_mono = time.monotonic()
        with self._thread_lock:
            waiting_candidates: list[tuple[float, int, str, str]] = []
            for slot_idx, rt in self._runtime.items():
                if rt.get("terminating") or rt.get("phase") != "status_waiting":
                    continue
                ws = rt.get("wait_started_mono")
                ws_val = float(ws) if isinstance(ws, (int, float)) else now_mono
                gid = str(rt.get("submitted_gap_id") or (rt["task_ids"][0] if rt.get("task_ids") else "?"))
                prob = str(rt.get("problem") or "?")
                waiting_candidates.append((ws_val, slot_idx, prob, gid))
            if waiting_candidates:
                waiting_candidates.sort(key=lambda x: x[0])
                ws_val, slot_idx, prob, gid = waiting_candidates[0]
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
        released = done_ev.wait(timeout=wait_release_s)
        if not released:
            log(f"警告：等待槽位 #{slot_idx} 退出释放超过 {wait_release_s:.0f}s，强制清理槽位锁。")
            self.release(slot_idx)
        return True

    def release(self, slot_idx: int | None = None) -> None:
        with self._thread_lock:
            if slot_idx is None:
                self._slots.clear()
                self._procs.clear()
                self._runtime.clear()
                for ev in self._done_events.values():
                    ev.set()
                self._done_events.clear()
            else:
                self._slots.pop(slot_idx, None)
                self._procs.pop(slot_idx, None)
                self._runtime.pop(slot_idx, None)
                ev = self._done_events.pop(slot_idx, None)
                if ev is not None:
                    ev.set()
            self._flush_lock_locked()

    def terminate_active(self) -> None:
        with self._thread_lock:
            items = [
                (
                    slot_idx,
                    self._procs.get(slot_idx),
                    self._slots.get(slot_idx, {}).get("task_id"),
                    str(
                        self._runtime.get(slot_idx, {}).get("submitted_gap_id")
                        or (
                            self._runtime.get(slot_idx, {}).get("task_ids", [""])[0]
                            if self._runtime.get(slot_idx, {}).get("task_ids")
                            else ""
                        )
                    ),
                )
                for slot_idx in list(self._slots.keys())
            ]
        for slot_idx, proc, task, target_gap in items:
            if proc is not None and proc.poll() is None:
                log(f"正在结束槽位 #{slot_idx} 关联的 agy 进程树（PID={proc.pid}, task={task}）...")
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
                    log(f"结束槽位 #{slot_idx} agy 进程树失败（PID={proc.pid}）: {exc}")
            if target_gap:
                kill_orphan_status_wait_processes(target_gap)
        self.release(None)

    @property
    def active_tasks(self) -> list[str]:
        with self._thread_lock:
            external = self._read_external_active()
            return [
                str(item.get("task_id"))
                for item in (external + list(self._slots.values()))
                if item.get("task_id")
            ]

    @property
    def active_task(self) -> str | None:
        tasks = self.active_tasks
        return ", ".join(tasks) if tasks else None

    @property
    def free_slots(self) -> int:
        with self._thread_lock:
            external = self._read_external_active()
            return max(0, self._max_slots - len(external) - len(self._slots))


def mask_windows_case_collisions(repo_dir: Path) -> int:
    """Windows NTFS 下屏蔽上游大小写冲突文件（如 DataPhi*/Dataphi*），防止 submit 误报脏工作区。"""
    if os.name != "nt" or not (repo_dir / ".git").exists():
        return 0
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "ls-files"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if proc.returncode != 0:
            return 0
        groups: dict[str, list[str]] = {}
        for rel in proc.stdout.splitlines():
            rel = rel.strip()
            if not rel:
                continue
            groups.setdefault(rel.casefold(), []).append(rel)
        colliding = [p for paths in groups.values() if len(paths) > 1 for p in paths]
        if not colliding:
            return 0
        subprocess.run(
            ["git", "-C", str(repo_dir), "update-index", "--assume-unchanged", "--", *colliding],
            capture_output=True,
            timeout=20,
        )
        return len(colliding)
    except Exception:
        return 0


def _ensure_lake_packages_junction(slot_dir: Path) -> None:
    """将主仓库预编译好的 Mathlib .lake/packages 缓存通过目录联接共享给独立 worktree。"""
    src_packages = WORK_DIR / "lean" / ".lake" / "packages"
    if not src_packages.is_dir():
        return
    dst_lake = slot_dir / "lean" / ".lake"
    dst_lake.mkdir(parents=True, exist_ok=True)
    dst_packages = dst_lake / "packages"
    if dst_packages.exists() or dst_packages.is_symlink():
        return
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(dst_packages), str(src_packages)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"创建 .lake/packages 目录联接失败: {(proc.stderr or proc.stdout).strip()}")
    else:
        os.symlink(src_packages, dst_packages, target_is_directory=True)


def _git_short_rev(repo_dir: Path, rev: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", rev],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def prewarm_git_origin(
    *,
    min_age_seconds: float = 0.0,
    nonblocking: bool = False,
    log_unchanged: bool = False,
) -> bool:
    """使用轻量级 `git fetch --no-tags origin main` 预热主仓库 origin/main（不触碰工作区和当前分支）。"""
    global _LAST_GIT_FETCH_TS, _LAST_ORIGIN_MAIN_SHA
    if not (WORK_DIR / ".git").exists():
        return False
    now_mono = time.monotonic()
    if min_age_seconds > 0 and _LAST_GIT_FETCH_TS > 0 and (now_mono - _LAST_GIT_FETCH_TS) < min_age_seconds:
        return True

    acquired = _GIT_WORKTREE_LOCK.acquire(blocking=not nonblocking)
    if not acquired:
        return False
    try:
        now_mono = time.monotonic()
        if min_age_seconds > 0 and _LAST_GIT_FETCH_TS > 0 and (now_mono - _LAST_GIT_FETCH_TS) < min_age_seconds:
            return True
        old_sha = _git_short_rev(WORK_DIR, "origin/main")
        t0 = time.monotonic()
        proc = subprocess.run(
            ["git", "-C", str(WORK_DIR), "fetch", "--no-tags", "origin", "main"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
        )
        cost = time.monotonic() - t0
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip().splitlines()[:1]
            log(f"[Git预热] fetch origin main 失败（耗时 {cost:.1f}s）: {err[0] if err else 'unknown error'}")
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


def trigger_git_prewarm_async(min_age_seconds: float) -> None:
    """在后台守护线程异步执行 Git 预热，不阻塞 60 秒轮询与新题抢跑。"""
    global _GIT_PREWARM_RUNNING
    if min_age_seconds <= 0:
        return
    with _GIT_PREWARM_STATE_LOCK:
        if _GIT_PREWARM_RUNNING:
            return
        if _LAST_GIT_FETCH_TS > 0 and (time.monotonic() - _LAST_GIT_FETCH_TS) < min_age_seconds:
            return
        _GIT_PREWARM_RUNNING = True

    def _worker() -> None:
        global _GIT_PREWARM_RUNNING
        try:
            prewarm_git_origin(min_age_seconds=min_age_seconds, nonblocking=True)
        finally:
            with _GIT_PREWARM_STATE_LOCK:
                _GIT_PREWARM_RUNNING = False

    threading.Thread(target=_worker, daemon=True).start()


def get_git_prewarm_hint() -> str:
    """生成给 agy 的 origin/main 预热新鲜度提示。"""
    if _LAST_GIT_FETCH_TS <= 0:
        return "如需同步请仅用 git fetch --no-tags origin main"
    age = max(0, int(time.monotonic() - _LAST_GIT_FETCH_TS))
    sha_part = f" {_LAST_ORIGIN_MAIN_SHA}" if _LAST_ORIGIN_MAIN_SHA else ""
    return f"已于 {age}s 前后台预热至{sha_part}，可直接切分支无需重复全量 git fetch origin"


def prepare_slot_worktree(slot_idx: int) -> Path:
    """为并行槽位准备独立的 git worktree（基线同步至 origin/main 且共享只读 Mathlib 缓存）。"""
    global _LAST_GIT_FETCH_TS, _LAST_ORIGIN_MAIN_SHA
    slot_dir = WORKTREES_DIR / f"slot-{slot_idx}"
    with _GIT_WORKTREE_LOCK:
        WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
        # 若后台预热已于 120s 内完成则直接复用，否则仅轻量拉取 origin main
        if _LAST_GIT_FETCH_TS <= 0 or (time.monotonic() - _LAST_GIT_FETCH_TS) > 120:
            fetch_proc = subprocess.run(
                ["git", "-C", str(WORK_DIR), "fetch", "--no-tags", "origin", "main"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
            if fetch_proc.returncode == 0:
                _LAST_GIT_FETCH_TS = time.monotonic()
                sha = _git_short_rev(WORK_DIR, "origin/main")
                if sha:
                    _LAST_ORIGIN_MAIN_SHA = sha
            else:
                log(f"警告：槽位 #{slot_idx} git fetch origin main 失败，将使用本地现有 origin/main")

        git_marker = slot_dir / ".git"
        if not git_marker.exists():
            if slot_dir.exists():
                shutil.rmtree(slot_dir, ignore_errors=True)
            subprocess.run(
                ["git", "-C", str(WORK_DIR), "worktree", "prune"],
                capture_output=True,
                timeout=20,
            )
            add_proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(WORK_DIR),
                    "worktree",
                    "add",
                    "--detach",
                    str(slot_dir),
                    "origin/main",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
            if add_proc.returncode != 0:
                raise RuntimeError(
                    f"创建独立 worktree {slot_dir} 失败: {(add_proc.stderr or add_proc.stdout).strip()}"
                )
        else:
            subprocess.run(
                ["git", "-C", str(slot_dir), "checkout", "--force", "--detach", "origin/main"],
                capture_output=True,
                timeout=45,
            )
            subprocess.run(
                ["git", "-C", str(slot_dir), "clean", "-fd", "lean/Conjectures"],
                capture_output=True,
                timeout=30,
            )
        _ensure_lake_packages_junction(slot_dir)
        mask_windows_case_collisions(slot_dir)
    return slot_dir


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
    max_points: int | None = None,
    live_points: int | None = None,
) -> tuple[bool, str]:
    """根据 prepare 返回的 gap 元数据与实时积分判断是否值得唤醒通知 / agy。"""
    if gap.get("hard_flag"):
        return False, "已标记超难题(hard_flag)"
    if gap.get("challenge_only"):
        return False, "开放挑战题(challenge_only)"

    role = str(gap.get("role") or "").strip().lower()
    if not allow_target and role == "target":
        return False, "终极总目标(role=target)"

    pts_base = gap.get("points_base")
    effective_pts = (
        live_points
        if isinstance(live_points, int)
        else (pts_base if isinstance(pts_base, int) else None)
    )
    if (
        not allow_research
        and isinstance(max_points, int)
        and isinstance(effective_pts, int)
        and effective_pts > max_points
    ):
        return False, f"高分研究/开放题(points={effective_pts} > 上限 {max_points})"

    # 若前置依赖中存在尚未证完的题目，说明当前尚不具备直接装配条件
    deps = gap.get("depends_on") or []
    assumptions = gap.get("assumptions") or []
    has_no_deps = (not deps) and (not assumptions)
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
    source_low = str(gap.get("source") or "").lower()
    pts_num = effective_pts if isinstance(effective_pts, int) else 0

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
        # 拦截无前置拆解的前沿预印本核心主定理（如 OpenAI preprints Theorem 1.x）
        if not is_conditional_reduction and (
            ("openai/math" in source_low and "preprints/" in source_low and pts_num >= 45)
            or (
                "未形式化的引理都需要在" in brief_low
                and pts_num >= 45
            )
        ):
            return False, f"前沿预印本主定理(pts={pts_num}，无前置拆解)"
        # 拦截无前置依赖时官方 brief 明确自承“超出 Mathlib”的深层理论题
        if has_no_deps and not is_conditional_reduction and any(
            k in combined_low
            for k in (
                "超出 mathlib",
                "超出mathlib",
                "beyond mathlib",
                "outside mathlib",
                "not in mathlib",
                "missing from mathlib",
                "尚无 mathlib",
                "mathlib 中尚未",
                "mathlib尚未",
            )
        ):
            return False, "官方说明明确标注超出Mathlib理论范围"
        # 拦截无前置拆解的深层 l-adic 上同调 / 平方根指数和消去定理
        if has_no_deps and not is_conditional_reduction and any(
            k in combined_low
            for k in (
                "平方根消去",
                "square-root cancellation",
                "sqrt cancellation",
                "adolphson–sperber",
                "adolphson-sperber",
                "denef–loeser",
                "denef-loeser",
                "weil ii",
                "ℓ-adic",
                "l-adic",
                "étale cohomology",
                "etale cohomology",
                "平展上同调",
            )
        ):
            return False, "无前置拆解的深层指数和/上同调定理"
        # 拦截无条件 Chowla / 特征和指数消去类前沿大定理（含"前两问初等+第三问无条件消去"打包题）
        if not is_conditional_reduction and (
            "chowla" in tid_low
            or "chowla" in combined_low
            or any(
                k in combined_low
                for k in (
                    "指数消去",
                    "指数节省",
                    "指数幂节省",
                    "幂次节省",
                    "exponential saving",
                    "power saving",
                    "cancellation",
                )
            )
            or (
                "polynomial (zmod 3)" in stmt_low
                and "normalizedfactors" in stmt_low
                and "ψ" in stmt
            )
        ):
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
    max_points: int | None = None,
    live_points: int | None = None,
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
        max_points=max_points,
        live_points=live_points,
    )
    return ok, reason, gap


def fetch_live_tasks_meta(problem: str, site: str, limit: int = 100) -> dict[str, dict[str, Any]]:
    """在发现新候选时补拉一次 tasks --compact，以获取动态积分、readiness、hard_flag 等实时元数据。"""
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
    tasks = data.get("tasks") or []
    return {
        str(t["id"]): t
        for t in tasks
        if isinstance(t, dict) and t.get("id")
    }


def prefilter_candidates_batch(
    problem: str,
    candidates: list[dict[str, Any]],
    args: argparse.Namespace,
    proved_ids: set[str] | None = None,
    max_checks: int = 20,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """并发对新发现的候选列表运行实时积分校验 + prepare 预筛，返回 (通过列表, 被跳过列表[(id, reason)])。"""
    if args.no_prefilter or not candidates:
        return candidates, []

    raw_batch = candidates[:max_checks]
    live_meta: dict[str, dict[str, Any]] = {}
    if any(c.get("points") is None for c in raw_batch):
        live_meta = fetch_live_tasks_meta(problem, args.site, limit=max(100, args.limit))

    to_check: list[dict[str, Any]] = []
    skipped: list[tuple[str, str]] = []
    for c in raw_batch:
        tid = c["id"]
        merged = dict(c)
        lm = live_meta.get(tid)
        if lm:
            if merged.get("points") is None and isinstance(lm.get("points"), int):
                merged["points"] = lm["points"]
            if merged.get("reported_users") is None:
                merged["reported_users"] = lm.get("reported_users")
            if merged.get("pending_verifications") is None:
                merged["pending_verifications"] = lm.get("pending_verifications")
            if merged.get("statement_chars") is None:
                merged["statement_chars"] = lm.get("statement_chars")
            if lm.get("hard_flag"):
                skipped.append((tid, "已标记超难题(hard_flag)"))
                continue
            if lm.get("challenge_only"):
                skipped.append((tid, "开放挑战题(challenge_only)"))
                continue
            lm_role = str(lm.get("role") or "").strip().lower()
            if not args.allow_target and lm_role == "target":
                skipped.append((tid, "终极总目标(role=target)"))
                continue
            if str(lm.get("readiness") or "").strip().lower() == "deps_incomplete":
                skipped.append((tid, "前置依赖未就绪(readiness=deps_incomplete)"))
                continue
        live_pts = merged.get("points")
        if (
            not args.allow_research
            and isinstance(live_pts, int)
            and live_pts > args.max_points
        ):
            skipped.append((tid, f"高分研究/开放题(points={live_pts} > 上限 {args.max_points})"))
            continue
        to_check.append(merged)

    if not to_check:
        skipped.sort(key=lambda x: x[0])
        return [], skipped

    passed_map: dict[str, dict[str, Any]] = {}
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
                max_points=args.max_points,
                live_points=c.get("points") if isinstance(c.get("points"), int) else None,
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
    passed.sort(
        key=lambda x: (
            x.get("points") if isinstance(x.get("points"), int) else 999999,
            x.get("pending_verifications") or 0,
            x.get("reported_users") or 0,
            x.get("statement_chars") or 999999,
        )
    )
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


def build_attack_prompt(
    task_ids: list[str],
    problem: str,
    site: str,
    *,
    work_dir: Path = WORK_DIR,
    parallel_mode: bool = False,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
) -> str:
    id_list = "、".join(task_ids[:5])
    first_id = task_ids[0]
    wait_min_desc = (
        f"{wait_timeout_seconds // 60} 分钟（{wait_timeout_seconds} 秒）"
        if wait_timeout_seconds > 0 and wait_timeout_seconds % 60 == 0
        else (f"{wait_timeout_seconds} 秒" if wait_timeout_seconds > 0 else "不限时")
    )
    parallel_report_note = (
        f"（并行模式注意：若 report 返回 409 already_reporting，说明同研究台另一并行 agy 正持有展示租约，"
        f"严禁使用 --replace 顶掉其租约；请直接跳过 report 与续约，照常在当前独立 worktree 目录 {work_dir} "
        f"完成证明编写、本地编译、git commit 与 submit 保密直传！不同研究台则可各自正常 report 与续约。）"
        if parallel_mode
        else ""
    )
    return (
        f"研究台 {problem} 刚刚出现通过预筛的新候选引理：{id_list}。\n"
        f"请立即在独立工作目录 {work_dir} 中使用官方 CLI {CLI_SCRIPT}（环境变量 GOLDBACH_SITE={site}，所有命令均带上 --problem {problem}）按顺序处理：\n"
        f"1. 【必须先做可行性快检，严禁未评估就 report】对 {first_id} 运行 prepare <ID> --problem {problem} 核查冻结命题与依赖。"
        f"如果命中以下任一红线，立刻跳过并顺延列表下一题；若列表全部命中红线，则直接用中文简短说明原因并立刻结束退出（绝不报备、绝不写代码）：\n"
        f"   - 已关闭（409 task_closed）或带 hard_flag；\n"
        f"   - 属于无条件开放猜想（强哥德巴赫、Chowla、Morton-Silverman、全维 Merel、Vojta、Bombieri-Lang 等）或无前置拆解的前沿大定理；\n"
        f"   - 属于超出 Lean 4 / CI 算力与 16 MiB 体积上限的超大暴力验证（例如跨度 > 10^12 的强哥德巴赫偶数区间验证）；\n"
        f"   - 依赖的前置引理尚未在 origin/main 备齐且难以在 15 分钟内独立自证。\n"
        f"2. 只有确认该题具备 15 分钟内清晰可行的 Lean 4 证明路径后，才运行 report <ID> --problem {problem} 获取 lease_id，"
        f"并在实际研究进程存活期间每 60 秒运行 renew-report LEASE_ID --problem {problem}；{parallel_report_note}\n"
        f"3. 在当前目录 {work_dir} 中直接从 origin/main（{get_git_prewarm_hint()}）切出专用分支"
        f"（仅当缺少所需前置依赖文件时再执行轻量 `git fetch --no-tags origin main`，严禁执行耗时的全量 `git fetch origin`），"
        f"编写无 sorry、无新增公理的 Lean 4 证明并优先使用精简 Mathlib 子模块导入加速编译"
        f"（常用速查：Finset 基数/并集/幂集/区间/求和用 `Mathlib.Data.Finset.Card`、`Mathlib.Data.Finset.Union`、`Mathlib.Data.Finset.Powerset`、`Mathlib.Data.Finset.Range`、`Mathlib.Algebra.BigOperators.Group.Finset.Basic`；"
        f"数论分解/算术函数/模算术用 `Mathlib.Data.Nat.Factorization.Basic`、`Mathlib.NumberTheory.ArithmeticFunction.Misc`、`Mathlib.Data.ZMod.Basic`；"
        f"线性/多项式策略用 `Mathlib.Tactic.Linarith`、`Mathlib.Tactic.Ring`；非必要勿 `import Mathlib`）；\n"
        f"   【极速单次校验】请直接使用 `python {FAST_CHECK_SCRIPT} <证明文件绝对路径>` 一步完成官方静态守卫 + 直调 `lean.exe` 内核类型检查 + `#print axioms` 审计（约 3~12 秒，且 `submit` 不依赖本地 `.olean`，**无需再单独运行耗时的 `lake build` 或第二次 `lake env lean`**）；通过看到 `FAST_CHECK_OK` 后立刻只 `git add` 该证明文件并 `git commit`；\n"
        f"4. 使用 submit --problem {problem} --gap <ID> --model gemini-4-neon --harness antigravity --harness-version unknown 保密直传；"
        f"上传成功后请先输出一行状态标记 `[STATUS_WAIT_START | <ID>]`，再在同一提交运行 status --problem {problem} --gap <ID> --wait 查看权威核验裁决"
        f"（注意：监控程序对 status --wait 最多维持 {wait_min_desc}，期间如检测到新可执行题目且无空闲槽位也会提前结束等待并切题，不影响平台 CI 后台继续核验）；\n"
        f"5. 严禁在核验 ACCEPTED 前执行 git push 到公开分支或创建 PR！\n"
        f"6. 最终回复的最后一行请务必用固定格式汇总结果（单行，便于监控台显示），例如：\n"
        f"   [RESULT: ACCEPTED | <ID> | points=<分>] 或 [RESULT: CLOSED | <ID> | 409 task_closed] "
        f"或 [RESULT: SUPERSEDED | <ID>] 或 [RESULT: REJECTED | <ID> | <原因>] 或 [RESULT: SKIPPED | <ID> | <原因>]"
    )


def _extract_summary_line(log_text: str) -> str:
    """从 agy 日志中提取最简洁的一行结论摘要。"""
    lines = [ln.strip() for ln in log_text.splitlines() if ln.strip()]
    # 过滤掉纯进度/分隔线与流式事件元信息行
    meta_re = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \[(?:INIT|STEP #|STDERR|STREAM_RESULT)\b")
    useful = [
        ln
        for ln in lines
        if not ln.startswith(("root agent idle", "---", "===", "###", "> 注："))
        and not meta_re.match(ln)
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
    """从 agy stream-json 的 step_update 中提取可读的工具/状态摘要。"""
    candidates: list[str] = []
    for key in (
        "tool_summary",
        "summary",
        "status_message",
        "command_line",
        "command",
        "path",
        "file_path",
        "error",
        "message",
    ):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip().replace("\n", " "))
            break
    if not candidates:
        for container_key in ("tool_call", "args", "input", "metadata"):
            sub = step.get(container_key)
            if isinstance(sub, dict):
                for key in ("toolSummary", "tool_summary", "CommandLine", "command_line", "command", "Path", "path", "focus", "description"):
                    val = sub.get(key)
                    if isinstance(val, str) and val.strip():
                        candidates.append(val.strip().replace("\n", " "))
                        break
            if candidates:
                break
    if not candidates:
        return ""
    detail = candidates[0]
    return detail[:180] + ("..." if len(detail) > 180 else "")


def stream_agy_output_to_log(
    lines_iter: Any,
    fh: Any,
    *,
    on_status_wait: Callable[[str], None] | None = None,
) -> None:
    """实时消费 agy --output-format stream-json（含合并 stderr）的逐行输出，解析为可读中文/步骤日志并即时 flush 落盘。"""
    in_agent_text = False
    streamed_text_len = 0
    last_step_sig: dict[int, tuple[str, str]] = {}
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
        m = wait_marker_re.search(text_window)
        if m:
            wait_signaled = True
            on_status_wait(m.group(1).strip())
            return
        if wait_cmd_re.search(chunk):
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
            cid = str(obj.get("conversation_id") or "")
            init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else {}
            cwd = str(init_obj.get("cwd") or "")
            _write_meta("INIT", f"conversation_id={cid} cwd={cwd}")
            continue

        if ev == "step_update":
            step = obj.get("step_update")
            if not isinstance(step, dict):
                continue
            step_type = str(step.get("step_type") or "")
            state = str(step.get("state") or "")
            step_idx = int(step.get("step_index", -1) or -1)
            text_delta = step.get("text_delta")
            if step_type == "user_input":
                continue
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

            # 工具调用或其他步骤（run_command / view_file / write_to_file / schedule 等）
            detail = _extract_step_detail(step)
            if not detail and isinstance(text_delta, str) and text_delta.strip():
                detail = text_delta.strip().replace("\n", " ")[:180]
            if detail:
                _check_wait_signal(detail)
            sig = (state, detail)
            if last_step_sig.get(step_idx) == sig:
                continue
            last_step_sig[step_idx] = sig
            dur = step.get("duration_seconds")
            dur_str = f" {float(dur):.1f}s" if isinstance(dur, (int, float)) and state == "DONE" else ""
            tool_label = str(step.get("tool_name") or step_type or "step")
            suffix = f": {detail}" if detail else ""
            _write_meta(f"STEP #{step_idx} {state}{dur_str}", f"{tool_label}{suffix}")
            continue

        if ev == "result":
            res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
            status = str(res.get("status") or "")
            turns = res.get("num_turns")
            dur = res.get("duration_seconds")
            err = str(res.get("error") or "").strip()
            resp = str(res.get("response") or "")
            if resp.strip() and streamed_text_len == 0:
                _ensure_newline()
                fh.write(resp if resp.endswith("\n") else resp + "\n")
                fh.flush()
            dur_str = f"{float(dur):.1f}s" if isinstance(dur, (int, float)) else "?"
            msg = f"status={status} turns={turns} duration={dur_str}"
            if err:
                msg += f" error={err}"
            _write_meta("STREAM_RESULT", msg)
            continue

        # 未知 JSON 事件保底记录
        _write_meta("EVENT", stripped[:240])

    _ensure_newline()
    fh.flush()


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
    """解析 agy 任务最终完成状态，返回 (简短状态标签, 一行中文说明)。"""
    meta = outcome_meta or {}
    term_reason = meta.get("terminated_reason")
    submitted_gid = str(meta.get("submitted_gap_id") or (task_ids[0] if task_ids else ""))
    receipt_path = meta.get("receipt_path")

    # 0. 若由监控器的 10 分钟等待上限或新题抢占主动终止，先查一次收据权威状态，未出终态则明确汇报已安全提交
    if term_reason in ("wait_timeout", "preempted"):
        info = query_receipt_status_once(receipt_path, site) if isinstance(receipt_path, Path) else None
        if isinstance(info, dict):
            st_val = str(info.get("state") or "").lower()
            pts = info.get("points")
            rel = str(info.get("release_reason") or "")
            if st_val == "accepted":
                return "ACCEPTED", f"{submitted_gid} 权威核验已通过！锁定积分={pts}（总耗时 {elapsed_s:.0f}s）"
            if st_val == "released" and rel == "superseded":
                return "SUPERSEDED", f"{submitted_gid} 已被更早提交抢先通过（总耗时 {elapsed_s:.0f}s）"
            if st_val == "rejected":
                return "REJECTED", f"{submitted_gid} 核验未通过（reason={rel or 'rejected'}，总耗时 {elapsed_s:.0f}s）"
        sid_part = f"，sid={str(meta.get('submission_id') or '')[:10]}" if meta.get("submission_id") else ""
        if term_reason == "preempted":
            return (
                "PREEMPTED",
                f"{submitted_gid} 已保密直传{sid_part}（平台 CI 后台继续核验），因新题到来已主动让出槽位（耗时 {elapsed_s:.0f}s）",
            )
        return (
            "WAIT_TIMEOUT",
            f"{submitted_gid} 已保密直传{sid_part}（平台 CI 后台继续核验），status --wait 满 {wait_timeout_seconds}s 已自动释放槽位（总耗时 {elapsed_s:.0f}s）",
        )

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
                        cwd=work_dir,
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
    guard: AgyConcurrencyGuard,
    site: str,
    *,
    parallel_mode: bool = False,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
) -> bool:
    lead_id = task_ids[0]
    task_key = f"{problem}:{lead_id}"
    slot_idx = guard.try_acquire(task_key)
    if slot_idx is None:
        log(
            f"并发槽位已满或任务重复（当前活跃: {guard.active_task or '另一进程任务'}），"
            f"跳过自动启动 agy（[{problem}] {lead_id}），已改用剪贴板/提示通知。"
        )
        fallback_prompt = build_attack_prompt(
            task_ids,
            problem,
            site,
            work_dir=WORK_DIR,
            parallel_mode=parallel_mode,
            wait_timeout_seconds=wait_timeout_seconds,
        )
        copied = copy_to_clipboard_windows(fallback_prompt)
        log(f"抢题指令复制到剪贴板: {'成功' if copied else '失败'}")
        return False

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    slot_tag = f"_slot{slot_idx}" if parallel_mode else ""
    log_file = LOG_DIR / f"{lead_id}{slot_tag}_{ts}.log"

    def _run() -> None:
        work_dir = WORK_DIR
        try:
            started_wall_ts = time.time()
            if parallel_mode:
                work_dir = prepare_slot_worktree(slot_idx)
            guard.register_runtime(
                slot_idx,
                problem=problem,
                task_ids=task_ids,
                work_dir=work_dir,
                started_wall_ts=started_wall_ts,
            )
            prompt = build_attack_prompt(
                task_ids,
                problem,
                site,
                work_dir=work_dir,
                parallel_mode=parallel_mode,
                wait_timeout_seconds=wait_timeout_seconds,
            )
            slot_desc = f" [槽位 #{slot_idx} | {work_dir.name}]" if parallel_mode else ""
            log(f"启动 agy 自动攻关{slot_desc} [{problem}] {lead_id}，日志输出至: {log_file}")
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

            with log_file.open("w", encoding="utf-8") as fh:
                proc = subprocess.Popen(
                    [
                        agy_bin,
                        "--dangerously-skip-permissions",
                        "--output-format",
                        "stream-json",
                        "--print-timeout",
                        "25m",
                        "-p",
                        prompt,
                    ],
                    cwd=str(SCRIPT_DIR),
                    env=build_cli_env(site),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                guard.bind_process(slot_idx, proc, work_dir=work_dir)
                if proc.stdout is not None:
                    stream_agy_output_to_log(
                        proc.stdout,
                        fh,
                        on_status_wait=_on_stream_status_wait,
                    )
                rc = proc.wait()
            elapsed_s = time.monotonic() - t_start
            outcome_meta = guard.get_slot_outcome_meta(slot_idx)
            status_tag, detail = summarize_agy_outcome(
                problem,
                task_ids,
                rc,
                log_file,
                site,
                elapsed_s,
                work_dir=work_dir,
                outcome_meta=outcome_meta,
                wait_timeout_seconds=wait_timeout_seconds,
            )
            log(
                f"agy 任务结束{slot_desc} [{problem}] {lead_id} | 状态={status_tag} | {detail}\n"
                f"  日志: {log_file}"
            )
        except Exception as exc:
            log(f"启动或运行 agy 失败（槽位 #{slot_idx} [{problem}] {lead_id}）: {exc}")
        finally:
            guard.release(slot_idx)

    threading.Thread(target=_run, daemon=True).start()
    return True


def start_wait_watchdog(
    guard: AgyConcurrencyGuard,
    wait_timeout_seconds: int,
    stop_event: threading.Event,
    poll_interval: float = 2.0,
) -> threading.Thread:
    """后台看门狗线程：每 2 秒刷新各槽位收据状态并执行 status --wait 超时自动释放。"""
    def _loop() -> None:
        while not stop_event.wait(poll_interval):
            try:
                guard.enforce_wait_timeouts(wait_timeout_seconds)
            except Exception as exc:
                log(f"[等待看门狗] 巡检异常（忽略并继续）: {exc}")

    th = threading.Thread(target=_loop, daemon=True, name="status-wait-watchdog")
    th.start()
    return th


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
    parser.add_argument("--max-points", type=int, default=450, help="筛选候选的实时积分上限（catalogue/tasks 均生效），默认 450")
    parser.add_argument("--workers", type=int, default=6, help="并发拉取研究台的线程数，默认 6")
    parser.add_argument(
        "--parallel",
        action="store_true",
        help="显式开启多 agy 并行攻关模式（默认不开启；开启后为每个并行槽位自动创建独立 git worktree 避免分支冲突）",
    )
    parser.add_argument(
        "--max-parallel",
        type=int,
        default=2,
        help="开启 --parallel 时最多同时运行的 agy 数量（默认 2，建议 2~4）",
    )
    parser.add_argument(
        "--prewarm-interval",
        type=int,
        default=180,
        help="后台自动执行轻量 `git fetch --no-tags origin main` 预热的间隔（秒，默认 180；设为 0 关闭）",
    )
    parser.add_argument(
        "--wait-timeout",
        type=int,
        default=DEFAULT_WAIT_TIMEOUT_SECONDS,
        help="提交后 status --wait 最多维持时间（秒，默认 600 即 10 分钟；设为 0 则仅保留新题抢占）",
    )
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
    if args.max_parallel < 1:
        log("警告：--max-parallel 至少为 1，已自动修正为 1。")
        args.max_parallel = 1
    if args.parallel and args.max_parallel > 8:
        log("警告：同时运行超过 8 个 agy 会占用极高 CPU/内存，请留意机器负载。")
    if not args.parallel and "--max-parallel" in sys.argv:
        log("提示：检测到 --max-parallel 但未传 --parallel，当前仍保持默认单 agy 模式（如需并行请同时加上 --parallel）。")
    effective_slots = args.max_parallel if args.parallel else 1
    parallel_desc = f"开启(最多 {effective_slots} 个，独立 worktree)" if args.parallel else "关闭(默认单任务)"
    prewarm_desc = f"每 {args.prewarm_interval}s" if args.prewarm_interval > 0 else "关闭"
    wait_desc = f"{args.wait_timeout}s(可被新题抢占)" if args.wait_timeout > 0 else "无上限(可被新题抢占)"
    log(
        f"监控启动 | problems={len(problems)} ({','.join(problems)}) | mode={args.mode} | "
        f"interval={args.interval}s | max_points={args.max_points} | prewarm={prewarm_desc} | "
        f"wait_timeout={wait_desc} | parallel={parallel_desc} | site={args.site} | "
        f"agy={'已找到: ' + agy_bin if agy_bin else '未安装（降级为剪贴板+弹窗）'}"
    )
    guard = AgyConcurrencyGuard(LOCK_FILE, max_slots=effective_slots)
    watchdog_stop = threading.Event()
    if not args.once:
        start_wait_watchdog(guard, args.wait_timeout, watchdog_stop)
    seen_by_problem = load_seen_state(STATE_FILE)
    if (WORK_DIR / ".git").exists():
        masked = mask_windows_case_collisions(WORK_DIR)
        if masked:
            log(f"[Windows兼容] 已在主仓库屏蔽 {masked} 个大小写冲突路径，避免 submit 误报脏工作区。")
    if not args.once and args.prewarm_interval > 0:
        trigger_git_prewarm_async(min_age_seconds=1)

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
                        if agy_bin and not args.notify_only:
                            if args.parallel:
                                overflow_ids: list[str] = []
                                for tid in new_ids:
                                    if guard.free_slots <= 0:
                                        if not guard.preempt_waiting_slot(prob, tid):
                                            overflow_ids.append(tid)
                                            continue
                                    launched = launch_agy_worker(
                                        agy_bin,
                                        prob,
                                        [tid],
                                        guard,
                                        args.site,
                                        parallel_mode=True,
                                        wait_timeout_seconds=args.wait_timeout,
                                    )
                                    if not launched:
                                        overflow_ids.append(tid)
                                if overflow_ids:
                                    log(
                                        f"[{prob}] 剩余 {len(overflow_ids)} 道新题超出并行上限（{effective_slots}）："
                                        f"{', '.join(overflow_ids[:5])}，已跳过自动启动。"
                                    )
                                    overflow_prompt = build_attack_prompt(
                                        overflow_ids,
                                        prob,
                                        args.site,
                                        work_dir=WORK_DIR,
                                        parallel_mode=False,
                                        wait_timeout_seconds=args.wait_timeout,
                                    )
                                    copied = copy_to_clipboard_windows(overflow_prompt)
                                    log(f"[{prob}] 超出上限题目的抢题指令复制到剪贴板: {'成功' if copied else '失败'}")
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
                                    wait_timeout_seconds=args.wait_timeout,
                                )
                        else:
                            prompt = build_attack_prompt(
                                new_ids,
                                prob,
                                args.site,
                                work_dir=WORK_DIR,
                                parallel_mode=False,
                                wait_timeout_seconds=args.wait_timeout,
                            )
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
            watchdog_stop.set()
            guard.terminate_active()
            return 0
        except Exception as exc:
            log(f"本轮检查异常（将在下一轮重试）: {exc}")

        if args.once:
            watchdog_stop.set()
            return 0
        if args.prewarm_interval > 0:
            trigger_git_prewarm_async(min_age_seconds=float(args.prewarm_interval))
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            log("收到中断信号，正在清理并退出...")
            watchdog_stop.set()
            guard.terminate_active()
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
