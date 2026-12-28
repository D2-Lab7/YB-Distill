"""Process tree termination guard (prevents WinError 32 file locks) and disk space breaker."""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import psutil


class DiskSpaceLowError(RuntimeError):
    """Fail-Loud error raised when free disk space drops below the safety threshold."""


def _decode_process_bytes(data: bytes | str | None) -> str:
    """Decode subprocess stdout/stderr robustly across UTF-8 and Windows GB18030 consoles."""
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if not data:
        return ""
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def check_disk_free_space(target_dir: Path, min_free_gb: float = 2.0) -> dict[str, float]:
    """Check free space on target_dir's volume; raise DiskSpaceLowError if below threshold."""
    probe_dir = target_dir.resolve()
    while not probe_dir.exists() and probe_dir.parent != probe_dir:
        probe_dir = probe_dir.parent
    usage = shutil.disk_usage(probe_dir)
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)
    threshold = float(min_free_gb)
    if free_gb < threshold:
        raise DiskSpaceLowError(
            f"目标磁盘剩余空间不足（当前 {free_gb:.2f} GB < 安全阈值 {threshold:.2f} GB，路径：{target_dir}）。"
            "任务已暂停，请清理空间或调低阈值后重试。"
        )
    return {"free_gb": round(free_gb, 2), "total_gb": round(total_gb, 2), "min_free_gb": threshold}


def check_all_target_volumes(*target_dirs: Path, min_free_gb: float = 2.0) -> dict[str, Any]:
    """Check free space across distinct mounted volumes for all write target directories (M01)."""
    checked: list[dict[str, Any]] = []
    seen_anchors: set[str] = set()
    for target in target_dirs:
        resolved = target.resolve()
        anchor = (resolved.anchor or str(resolved)).lower()
        if anchor in seen_anchors:
            continue
        seen_anchors.add(anchor)
        info = check_disk_free_space(resolved, min_free_gb=min_free_gb)
        checked.append({"path": str(resolved), **info})
    min_free = min((c["free_gb"] for c in checked), default=0.0)
    return {"free_gb": min_free, "min_free_gb": float(min_free_gb), "volumes": checked}


def _kill_process_tree(pid: int) -> list[int]:
    """Force-terminate a process and all descendants; return list of PIDs still alive (empty == clean)."""
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []

    children: list[psutil.Process] = []
    try:
        children = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        pass

    for proc in reversed(children):
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            continue

    try:
        parent.terminate()
    except psutil.NoSuchProcess:
        pass

    all_procs = children + [parent]
    _gone, alive = psutil.wait_procs(all_procs, timeout=1.5)
    for proc in alive:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            continue

    if sys.platform == "win32" and alive:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    _gone2, still_alive = psutil.wait_procs(alive, timeout=2.5)
    remaining: list[int] = []
    for p in still_alive:
        try:
            if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                remaining.append(p.pid)
        except psutil.NoSuchProcess:
            continue
    return remaining


class ProcessTreeManager:
    """Tracks active subprocesses (ffmpeg/ffprobe/yt-dlp) for clean tree-wide emergency stop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[int, subprocess.Popen[Any]] = {}
        self.stop_event = threading.Event()
        self._watermark_callbacks: list[Callable[[], Any]] = []

    def reset_stop(self) -> None:
        self.stop_event.clear()

    def register_watermark_callback(self, cb: Callable[[], Any]) -> None:
        with self._lock:
            self._watermark_callbacks.append(cb)

    def clear_watermark_callbacks(self) -> None:
        with self._lock:
            self._watermark_callbacks.clear()

    def spawn(self, cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        creationflags = int(kwargs.pop("creationflags", 0))
        if sys.platform == "win32":
            creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(cmd, creationflags=creationflags, **kwargs)
        with self._lock:
            self._active[proc.pid] = proc
        return proc

    def unregister(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._active.pop(proc.pid, None)

    def run_managed(
        self,
        cmd: list[str],
        *,
        timeout: float = 180.0,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a subprocess under process-tree tracking so stop_all() kills it cleanly."""
        if self.stop_event.is_set():
            raise InterruptedError("任务已被用户停止。")

        proc = self.spawn(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd) if cwd else None,
            env=env,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                if self.stop_event.is_set():
                    leftovers = _kill_process_tree(proc.pid)
                    if leftovers:
                        raise RuntimeError(f"急停后仍存在未退出子进程：{leftovers}")
                    raise InterruptedError("任务已被用户停止，已清理子进程树。")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _kill_process_tree(proc.pid)
                    raise TimeoutError(f"子进程超时（{timeout}s）：{cmd[0]}")
                try:
                    raw_out, raw_err = proc.communicate(timeout=min(0.2, remaining))
                    stdout = _decode_process_bytes(raw_out)
                    stderr = _decode_process_bytes(raw_err)
                    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            self.unregister(proc)

    def active_pids(self) -> list[int]:
        with self._lock:
            return list(self._active.keys())

    def stop_all(self) -> dict[str, Any]:
        """Set stop flag, verify full tree termination, and execute watermark callbacks."""
        self.stop_event.set()
        with self._lock:
            items = list(self._active.items())
            callbacks = list(self._watermark_callbacks)

        killed_pids: list[int] = []
        lingering_pids: list[int] = []
        for pid, proc in items:
            leftovers = _kill_process_tree(pid)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                if pid not in leftovers:
                    leftovers.append(pid)
            if leftovers:
                lingering_pids.extend(leftovers)
            else:
                killed_pids.append(pid)
                self.unregister(proc)

        watermark_saved = False
        watermark_errors: list[str] = []
        for cb in callbacks:
            try:
                cb()
                watermark_saved = True
            except Exception as exc:
                watermark_errors.append(str(exc))

        return {
            "stopped": len(lingering_pids) == 0,
            "killed_pids": killed_pids,
            "killed_count": len(killed_pids),
            "lingering_pids": sorted(set(lingering_pids)),
            "watermark_saved": watermark_saved,
            "watermark_errors": watermark_errors,
        }
