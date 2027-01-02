"""Process tree termination guard (prevents WinError 32 file locks) and disk space breaker."""

from __future__ import annotations

import ctypes as ct
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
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


def _kill_process_tree(pid: int, *, deadline: float | None = None) -> list[int]:
    """Force-terminate a process and all descendants within an optional monotonic deadline."""
    def _rem(cap: float) -> float:
        if deadline is None:
            return cap
        return max(0.0, min(cap, deadline - time.monotonic()))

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
    _gone, alive = psutil.wait_procs(all_procs, timeout=_rem(1.5))
    for proc in alive:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            continue

    tk_timeout = _rem(5.0)
    if sys.platform == "win32" and alive and tk_timeout > 0.05:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                text=True,
                timeout=tk_timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            pass
    _gone2, still_alive = psutil.wait_procs(alive, timeout=_rem(2.5))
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
        self._active: dict[int, subprocess.Popen[Any] | Win32SuspendedProcess | DegradedManagedProcess] = {}
        self._unsettled: dict[int, Win32SuspendedProcess] = {}
        self.stop_event = threading.Event()
        self._watermark_callbacks: list[Callable[[], Any]] = []
        self._inflight_watermarks: dict[int, threading.Thread] = {}
        forced_degraded = os.environ.get("CF_FORCE_JOB_OBJECT_DEGRADED") == "1"
        self.job_object_mode = "degraded" if forced_degraded else "job_object"
        self.job_isolation_mode = "degraded_psutil_taskkill" if forced_degraded else "job_object"

    def unsettled_pids(self) -> list[int]:
        with self._lock:
            pids = set(self._unsettled.keys()) | set(_UNSETTLED.keys())
        return sorted(pids)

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

    def spawn_suspended(self, cmd, **kwargs):
        with self._lock:
            if self.stop_event.is_set():
                raise InterruptedError("任务已被用户停止。")
            if self.job_object_mode == "degraded":
                proc = DegradedManagedProcess(cmd, **kwargs)
                self._active[proc.pid] = proc
                return proc
            try:
                proc = Win32SuspendedProcess(cmd, **kwargs)
            except OSError as exc:
                result = getattr(exc, "stop_result", None)
                if result and result.still_alive:
                    for pid in result.lingering_pids:
                        if pid in _UNSETTLED:
                            self._active[pid] = _UNSETTLED[pid]
                            self._unsettled[pid] = _UNSETTLED[pid]
                    raise
                if getattr(exc, "assign_access_denied", False) and (result is None or (result.stopped and not result.still_alive)):
                    import logging
                    logging.warning("宿主拒绝嵌套 Job Object（ERROR_ACCESS_DENIED），显式降级至 degraded_psutil_taskkill。")
                    self.job_object_mode = "degraded"
                    self.job_isolation_mode = "degraded_psutil_taskkill"
                    proc = DegradedManagedProcess(cmd, **kwargs)
                    self._active[proc.pid] = proc
                    return proc
                raise
            self._active[proc.pid] = proc
            return proc

    def mark_unsettled(self, proc) -> None:
        with self._lock:
            self._active[proc.pid] = proc
            self._unsettled[proc.pid] = proc
            _UNSETTLED[proc.pid] = proc

    def unregister(self, proc: subprocess.Popen[Any] | Win32SuspendedProcess | DegradedManagedProcess) -> None:
        with self._lock:
            if isinstance(proc, (Win32SuspendedProcess, DegradedManagedProcess)):
                lr = getattr(proc, "last_result", None)
                has_handles = bool(
                    proc._has_open_handles()
                    if hasattr(proc, "_has_open_handles")
                    else getattr(proc, "hProcess", None)
                )
                if lr is None or not lr.stopped or lr.still_alive or has_handles:
                    self._active[proc.pid] = proc
                    self._unsettled[proc.pid] = proc
                    _UNSETTLED[proc.pid] = proc
                    return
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

    def stop_all(self, timeout: float = 5.0) -> dict[str, Any]:
        """Set stop flag, verify full tree termination, and execute watermark callbacks."""
        self.stop_event.set()
        with self._lock:
            items = dict(self._active)
            for pid, uproc in self._unsettled.items():
                items.setdefault(pid, uproc)
            for pid, uproc in _UNSETTLED.items():
                items.setdefault(pid, uproc)
            callbacks = list(self._watermark_callbacks)

        killed_pids: list[int] = []
        lingering_pids: list[int] = []
        io_warnings: list[str] = []
        deadline = time.monotonic() + timeout
        for pid, proc in list(items.items()):
            if isinstance(proc, (Win32SuspendedProcess, DegradedManagedProcess)):
                result = proc.stop(stop_deadline=deadline)
                has_open = bool(proc._has_open_handles()) if hasattr(proc, "_has_open_handles") else bool(getattr(proc, "hProcess", None))
                if result is not None and result.stopped and not has_open:
                    killed_pids.append(pid)
                    self.unregister(proc)
                    with self._lock:
                        self._unsettled.pop(pid, None)
                    _UNSETTLED.pop(pid, None)
                elif result is not None and not result.still_alive and not has_open and result.io_errors:
                    # Process confirmed dead and all handles closed; release historical IO-error record on explicit stop_all (H05)
                    try:
                        proc.close_after_io_error()
                    except Exception:
                        pass
                    io_warnings.append(f"pid={pid}: {'; '.join(result.io_errors)}")
                    killed_pids.append(pid)
                    with self._lock:
                        self._active.pop(pid, None)
                        self._unsettled.pop(pid, None)
                    _UNSETTLED.pop(pid, None)
                elif result is not None and not result.still_alive and result.io_errors and isinstance(proc, DegradedManagedProcess):
                    # Try releasing streams once on dead degraded process
                    try:
                        proc.close_after_io_error()
                    except Exception:
                        pass
                    if not proc._has_open_handles():
                        io_warnings.append(f"pid={pid}: {'; '.join(result.io_errors)}")
                        killed_pids.append(pid)
                        with self._lock:
                            self._active.pop(pid, None)
                            self._unsettled.pop(pid, None)
                        _UNSETTLED.pop(pid, None)
                    else:
                        with self._lock:
                            self._active[pid] = proc
                            self._unsettled[pid] = proc
                        _UNSETTLED[pid] = proc
                        lingering_pids.append(pid)
                else:
                    with self._lock:
                        self._active[pid] = proc
                        self._unsettled[pid] = proc
                    _UNSETTLED[pid] = proc
                    lingering_pids.append(pid)
                continue
            leftovers = _kill_process_tree(pid, deadline=deadline)
            try:
                proc.wait(timeout=max(0.0, min(2.0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                if pid not in leftovers:
                    leftovers.append(pid)
            if leftovers:
                lingering_pids.extend(leftovers)
            else:
                killed_pids.append(pid)
                self.unregister(proc)

        rem_unsettled = self.unsettled_pids()
        if rem_unsettled:
            lingering_pids.extend(rem_unsettled)

        watermark_saved = False
        watermark_errors: list[str] = []
        budget_exceeded = time.monotonic() > deadline
        for cb in callbacks:
            rem_cb = deadline - time.monotonic()
            cb_key = id(cb)
            with self._lock:
                existing = self._inflight_watermarks.get(cb_key)
                if existing is not None and not existing.is_alive():
                    self._inflight_watermarks.pop(cb_key, None)
                    existing = None
            if existing is not None:
                # Single-flight guard: never spawn duplicate concurrent threads for an already-hung callback (M05)
                if rem_cb > 0:
                    existing.join(timeout=rem_cb)
                if existing.is_alive():
                    budget_exceeded = True
                    watermark_errors.append("WATERMARK_TIMEOUT")
                    break
                continue
            if rem_cb <= 0:
                budget_exceeded = True
                watermark_errors.append("WATERMARK_BUDGET_EXCEEDED")
                break
            cb_err: list[BaseException] = []

            def _run_cb(
                target_cb: Callable[[], Any] = cb,
                err_box: list[BaseException] = cb_err,
                key: int = cb_key,
            ) -> None:
                try:
                    target_cb()
                except BaseException as exc:
                    err_box.append(exc)
                finally:
                    with self._lock:
                        if self._inflight_watermarks.get(key) is threading.current_thread():
                            self._inflight_watermarks.pop(key, None)

            t = threading.Thread(target=_run_cb, name="yb-watermark-cb", daemon=True)
            with self._lock:
                self._inflight_watermarks[cb_key] = t
            t.start()
            t.join(timeout=max(0.0, rem_cb))
            if t.is_alive():
                budget_exceeded = True
                watermark_errors.append("WATERMARK_TIMEOUT")
                break
            if cb_err:
                watermark_errors.append(str(cb_err[0]))
            else:
                watermark_saved = True
        if time.monotonic() > deadline:
            budget_exceeded = True

        return {
            "stopped": len(lingering_pids) == 0 and not budget_exceeded,
            "budget_exceeded": budget_exceeded,
            "killed_pids": killed_pids,
            "killed_count": len(killed_pids),
            "lingering_pids": sorted(set(lingering_pids)),
            "watermark_saved": watermark_saved,
            "watermark_errors": watermark_errors,
            "io_warnings": io_warnings,
        }

@dataclass(frozen=True)
class StopResult:
    stopped: bool
    still_alive: bool
    active_processes_remaining: int
    eof_ok: bool
    io_errors: tuple[str, ...]
    lingering_pids: tuple[int, ...]


WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
WAIT_FAILED = 0xFFFFFFFF
_UNSETTLED: dict[int, Win32SuspendedProcess] = {}


if sys.platform == "win32":
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPWSTR, WORD

    class SECURITY_ATTRIBUTES(ct.Structure):
        _fields_ = [("length", DWORD), ("descriptor", ct.c_void_p), ("inherit", BOOL)]

    class STARTUPINFOEXW(ct.Structure):
        _fields_ = [
            ("cb", DWORD), ("reserved", LPWSTR), ("desktop", LPWSTR), ("title", LPWSTR),
            ("geometry", DWORD * 7), ("flags", DWORD), ("show", WORD), ("reserved2", WORD),
            ("ptr", ct.c_void_p), ("stdin", HANDLE), ("stdout", HANDLE), ("stderr", HANDLE),
            ("attributes", ct.c_void_p),
        ]

    class PROCESS_INFORMATION(ct.Structure):
        _fields_ = [("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ct.Structure):
        _fields_ = [
            ("process_time", ct.c_int64), ("job_time", ct.c_int64), ("LimitFlags", DWORD),
            ("min_ws", ct.c_size_t), ("max_ws", ct.c_size_t), ("max_processes", DWORD),
            ("affinity", ct.c_size_t), ("priority", DWORD), ("scheduling", DWORD),
            ("io", ct.c_uint64 * 6), ("memory", ct.c_size_t * 4),
        ]

    class BASIC_ACCOUNTING(ct.Structure):
        _fields_ = [("times", ct.c_int64 * 4), ("faults", DWORD), ("total", DWORD),
                    ("ActiveProcesses", DWORD), ("terminated", DWORD)]

    _kernel = ct.WinDLL("kernel32", use_last_error=True)
    _ptr = ct.c_void_p
    _size = ct.c_size_t

    def _api(name, result, *args):
        fn = getattr(_kernel, name)
        fn.argtypes = args
        fn.restype = result
        return fn

    _close = _api("CloseHandle", BOOL, HANDLE)
    _pipe = _api("CreatePipe", BOOL, _ptr, _ptr, _ptr, DWORD)
    _set_handle = _api("SetHandleInformation", BOOL, HANDLE, DWORD, DWORD)
    _init_attrs = _api("InitializeProcThreadAttributeList", BOOL, _ptr, DWORD, DWORD, _ptr)
    _set_attr = _api("UpdateProcThreadAttribute", BOOL, _ptr, DWORD, _size, _ptr, _size, _ptr, _ptr)
    _del_attrs = _api("DeleteProcThreadAttributeList", None, _ptr)
    _create = _api("CreateProcessW", BOOL, LPWSTR, LPWSTR, _ptr, _ptr, BOOL, DWORD, _ptr, LPWSTR, _ptr, _ptr)
    _create_job = _api("CreateJobObjectW", HANDLE, _ptr, LPWSTR)
    _set_job = _api("SetInformationJobObject", BOOL, HANDLE, DWORD, _ptr, DWORD)
    _query_job = _api("QueryInformationJobObject", BOOL, HANDLE, DWORD, _ptr, DWORD, _ptr)
    _assign = _api("AssignProcessToJobObject", BOOL, HANDLE, HANDLE)
    _resume = _api("ResumeThread", DWORD, HANDLE)
    _terminate = _api("TerminateProcess", BOOL, HANDLE, DWORD)
    _terminate_job = _api("TerminateJobObject", BOOL, HANDLE, DWORD)
    _wait = _api("WaitForSingleObject", DWORD, HANDLE, DWORD)
    _exit_code = _api("GetExitCodeProcess", BOOL, HANDLE, _ptr)
    _read = _api("ReadFile", BOOL, HANDLE, _ptr, DWORD, _ptr, _ptr)

    def _require(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())


class Win32SuspendedProcess:
    """由 Job Object 持有整棵树。wait 等待自然排空，stop 主动终止并验证收敛。"""

    mode = "win32_job"
    unsettled = _UNSETTLED

    def __init__(self, cmd, *, cwd=None, env=None, tmp_dir=None, progress_callback=None, chunk_callback=None):
        if sys.platform != "win32" or ct.sizeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION) != 144:
            raise OSError("需要 Win64 Job Object 支持")
        self.cmd = list(cmd)
        self.tmp_dir = tmp_dir
        self.progress_callback = progress_callback
        self.chunk_callback = chunk_callback
        self.hJob = self.hProcess = self.hThread = self.out_r = self.err_r = None
        self.pid = self.returncode = None
        self.stdout_spill_path = None
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._threads = []
        self._eof = set()
        self._errors = []
        self._bound = False
        self._lock = threading.Lock()
        self.last_result = None
        try:
            self._launch(cwd, env)
            if not _assign(self.hJob, self.hProcess):
                assign_err = ct.get_last_error()
                err = ct.WinError(assign_err)
                err.assign_error = assign_err  # type: ignore[attr-defined]
                err.assign_access_denied = (assign_err == 5)  # type: ignore[attr-defined]
                raise err
            self._bound = True
            if _resume(self.hThread) == WAIT_FAILED:
                raise ct.WinError(ct.get_last_error())
            self._drop("hThread")
            for channel, handle in (("stdout", self.out_r), ("stderr", self.err_r)):
                thread = threading.Thread(target=self._pump, args=(channel, handle), daemon=True)
                thread.start()
                self._threads.append(thread)
        except BaseException as exc:
            if self.hProcess:
                result = self._finish(time.monotonic() + 3, kill=True, startup=True)
                exc.stop_result = result
            else:
                self._close_handles()
            raise

    def _has_open_handles(self):
        return any(bool(getattr(self, name, None)) for name in ("hThread", "hJob", "hProcess", "out_r", "err_r"))

    def _drop(self, name):
        handle = getattr(self, name)
        if handle:
            _require(_close(handle))
            setattr(self, name, None)

    def _close_handles(self):
        errors = []
        for name in ("hThread", "hJob", "hProcess", "out_r", "err_r"):
            if getattr(self, name, None):
                try:
                    self._drop(name)
                except OSError as exc:
                    errors.append(f"{name}: {exc}")
        if errors:
            raise OSError("; ".join(errors))

    def _launch(self, cwd, env):
        self.hJob = _create_job(None, None)
        _require(self.hJob)
        limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _require(_set_job(self.hJob, 9, ct.byref(limits), ct.sizeof(limits)))
        sa = SECURITY_ATTRIBUTES(ct.sizeof(SECURITY_ATTRIBUTES), None, True)
        writes = []
        attrs = None
        try:
            for name in ("out_r", "err_r"):
                r, w = HANDLE(), HANDLE()
                _require(_pipe(ct.byref(r), ct.byref(w), ct.byref(sa), 0))
                setattr(self, name, r.value)
                writes.append(w.value)
                _require(_set_handle(r, 1, 0))
            # 限定继承列表，避免并发启动的子进程持有彼此的管道写端。
            size = _size()
            _init_attrs(None, 1, 0, ct.byref(size))
            buf = ct.create_string_buffer(size.value)
            _require(_init_attrs(buf, 1, 0, ct.byref(size)))
            attrs = buf
            handles = (HANDLE * 2)(*writes)
            _require(_set_attr(attrs, 0, 0x20002, handles, ct.sizeof(handles), None, None))
            si = STARTUPINFOEXW()
            si.cb = ct.sizeof(si)
            si.flags = 0x100
            si.stdout, si.stderr = writes
            si.attributes = ct.addressof(attrs)
            pi = PROCESS_INFORMATION()
            command = ct.create_unicode_buffer(subprocess.list2cmdline(self.cmd))
            flags = 0x4 | 0x08000000 | 0x200 | 0x80000 | 0x400
            block = None
            if env is not None:
                entries = [f"{k}={v}" for k, v in sorted(env.items(), key=lambda x: x[0].upper())]
                block = ct.create_unicode_buffer("\0".join(entries) + "\0")
            _require(_create(None, command, None, None, True, flags, block,
                             os.fspath(cwd) if cwd else None, ct.byref(si), ct.byref(pi)))
            self.hProcess, self.hThread, self.pid = pi.process, pi.thread, pi.pid
        finally:
            for w in writes:
                _require(_close(w))
            if attrs is not None:
                _del_attrs(attrs)

    def _pump(self, channel, handle):
        spill = None
        buf = ct.create_string_buffer(65536)
        size = DWORD()
        try:
            while True:
                if not _read(handle, buf, len(buf), ct.byref(size), None):
                    error = ct.get_last_error()
                    if error == 109:  # ERROR_BROKEN_PIPE
                        break
                    raise ct.WinError(error)
                if not size.value:
                    break
                chunk = buf.raw[:size.value]
                if channel == "stderr":
                    self._stderr.extend(chunk)
                    del self._stderr[:-(2 << 20)]
                else:
                    if spill is None and len(self._stdout) + len(chunk) > 4 << 20:
                        spill = tempfile.NamedTemporaryFile(dir=self.tmp_dir, suffix=".stdout_spill.tmp", delete=False)
                        self.stdout_spill_path = Path(spill.name)
                        spill.write(self._stdout)
                        self._stdout.clear()
                    if spill:
                        spill.write(chunk)
                    else:
                        self._stdout.extend(chunk)
                if self.progress_callback:
                    self.progress_callback(channel, len(chunk))
                if self.chunk_callback:
                    try:
                        self.chunk_callback(channel, chunk)
                    except Exception:
                        pass
            self._eof.add(channel)
        except Exception as exc:
            self._errors.append(f"{channel}: {exc!r}")
        finally:
            if spill:
                try:
                    spill.close()
                except OSError as exc:
                    self._errors.append(f"stdout: {exc!r}")

    @property
    def stdout(self):
        return self.stdout_spill_path.read_bytes() if self.stdout_spill_path else bytes(self._stdout)

    @property
    def stderr(self):
        return bytes(self._stderr)

    def _active(self):
        info = BASIC_ACCOUNTING()
        _require(_query_job(self.hJob, 1, ct.byref(info), ct.sizeof(info), None))
        return info.ActiveProcesses

    def _pending(self, active, reason):
        _UNSETTLED[self.pid] = self
        self.last_result = StopResult(False, True, active, len(self._eof) == 2,
                                      (*self._errors, reason), (self.pid,))
        return self.last_result

    def _finish(self, deadline, *, kill, startup=False):
        active = -1
        if kill:
            if self._bound and not _terminate_job(self.hJob, 1):
                error = ct.get_last_error()
                if not startup:
                    return self._pending(active, f"TerminateJobObject: {error}")
            if startup or not self._bound:
                _terminate(self.hProcess, 1)
        if self._bound:
            while True:
                try:
                    active = self._active()
                except OSError as exc:
                    return self._pending(active, str(exc))
                if active == 0:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (self._errors and not kill):
                    return self._pending(active, "Job 尚未归零")
                time.sleep(min(0.05, remaining))
        ms = max(0, int((deadline - time.monotonic()) * 1000))
        result = _wait(self.hProcess, 3000 if startup else ms)
        if result == WAIT_FAILED:
            return self._pending(active, f"WAIT_FAILED: {ct.get_last_error()}")
        if result == WAIT_TIMEOUT:
            return self._pending(active, "WAIT_TIMEOUT")
        if result != WAIT_OBJECT_0:
            return self._pending(active, f"未知等待结果 {result}")
        code = DWORD()
        if not _exit_code(self.hProcess, ct.byref(code)):
            return self._pending(0, f"GetExitCodeProcess: {ct.get_last_error()}")
        self.returncode = code.value
        for thread in self._threads:
            thread.join(max(0, deadline - time.monotonic()))
        if any(t.is_alive() for t in self._threads):
            return self._pending(0, "读泵尚未退出")
        eof = len(self._eof) == len(self._threads)
        if not eof or self._errors:
            # 已确认进程退出，但输出不可信，待调用方确认错误后才释放现场。
            _UNSETTLED[self.pid] = self
            self.last_result = StopResult(False, False, 0, eof, tuple(self._errors), ())
            return self.last_result
        try:
            self._close_handles()
        except OSError as exc:
            _UNSETTLED[self.pid] = self
            self.last_result = StopResult(False, False, 0, eof, (*self._errors, f"CloseHandle: {exc}"), (self.pid,))
            return self.last_result
        _UNSETTLED.pop(self.pid, None)
        self.last_result = StopResult(True, False, 0, eof, (), ())
        return self.last_result

    def close_after_io_error(self):
        with self._lock:
            if not self.last_result or self.last_result.still_alive or not self.last_result.io_errors:
                raise RuntimeError("仅允许释放已退出且读泵报错的进程")
            self._close_handles()
            _UNSETTLED.pop(self.pid, None)

    def stop(self, timeout=5.0, *, stop_deadline=None):
        deadline = time.monotonic() + timeout if stop_deadline is None else stop_deadline
        with self._lock:
            if not self.hProcess:
                # Process already exited; retry closing any handles that failed previously (H05)
                if self._has_open_handles():
                    try:
                        self._close_handles()
                    except OSError as exc:
                        eof = len(self._eof) == len(self._threads) if self._threads else False
                        _UNSETTLED[self.pid] = self
                        self.last_result = StopResult(
                            False, False, 0, eof, (*self._errors, f"CloseHandle: {exc}"), (self.pid,)
                        )
                        return self.last_result
                    eof = len(self._eof) == len(self._threads) if self._threads else False
                    if self._errors:
                        _UNSETTLED[self.pid] = self
                        self.last_result = StopResult(False, False, 0, eof, tuple(self._errors), ())
                        return self.last_result
                    _UNSETTLED.pop(self.pid, None)
                    self.last_result = StopResult(True, False, 0, eof, (), ())
                return self.last_result
            return self._finish(deadline, kill=True)

    def wait(self, timeout=180.0):
        # 自然等待期间释放互斥锁，让另一线程可以在预算内急停。
        deadline = time.monotonic() + timeout
        try:
            while True:
                with self._lock:
                    if not self.hProcess:
                        return self.last_result
                    if not self._bound or self._errors or time.monotonic() >= deadline:
                        return self._finish(deadline, kill=False)
                    try:
                        if self._active() == 0:
                            return self._finish(deadline, kill=False)
                    except OSError as exc:
                        return self._pending(-1, str(exc))
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        except Exception as exc:
            with self._lock:
                if self.last_result is None or self.last_result.stopped:
                    self.last_result = StopResult(
                        stopped=False,
                        still_alive=bool(self.hProcess),
                        active_processes_remaining=1 if self.hProcess else 0,
                        eof_ok=False,
                        io_errors=tuple(self._errors) + (f"WAIT_ERROR: {exc!r}",),
                        lingering_pids=(self.pid,) if self.hProcess else (),
                    )
                _UNSETTLED[self.pid] = self
            raise


class DegradedManagedProcess:
    """Fallback managed subprocess when nested Job Objects are denied by the host environment."""

    mode = "degraded_psutil_taskkill"

    def __init__(self, cmd, *, cwd=None, env=None, tmp_dir=None, progress_callback=None, chunk_callback=None):
        self.cmd = list(cmd)
        self.tmp_dir = tmp_dir
        self.progress_callback = progress_callback
        self.chunk_callback = chunk_callback
        self.hProcess = None
        self.hJob = None
        self.stdout_spill_path = None
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._eof = set()
        self._errors = []
        self._lock = threading.Lock()
        self.last_result = None
        creationflags = 0
        if sys.platform == "win32":
            creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self._proc = subprocess.Popen(
            self.cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=os.fspath(cwd) if cwd else None,
            env=env,
            creationflags=creationflags,
        )
        self.pid = self._proc.pid
        self.returncode = None
        self._threads = []
        for channel, stream in (("stdout", self._proc.stdout), ("stderr", self._proc.stderr)):
            t = threading.Thread(target=self._pump, args=(channel, stream), daemon=True)
            t.start()
            self._threads.append(t)

    def _pump(self, channel, stream):
        spill = None
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if channel == "stderr":
                    self._stderr.extend(chunk)
                    del self._stderr[:-(2 << 20)]
                else:
                    if spill is None and len(self._stdout) + len(chunk) > 4 << 20:
                        spill = tempfile.NamedTemporaryFile(dir=self.tmp_dir, suffix=".stdout_spill.tmp", delete=False)
                        self.stdout_spill_path = Path(spill.name)
                        spill.write(self._stdout)
                        self._stdout.clear()
                    if spill:
                        spill.write(chunk)
                    else:
                        self._stdout.extend(chunk)
                if self.progress_callback:
                    self.progress_callback(channel, len(chunk))
                if self.chunk_callback:
                    try:
                        self.chunk_callback(channel, chunk)
                    except Exception:
                        pass
            self._eof.add(channel)
        except Exception as exc:
            self._errors.append(f"{channel}: {exc!r}")
        finally:
            if spill:
                try:
                    spill.close()
                except OSError as exc:
                    self._errors.append(f"stdout: {exc!r}")
            try:
                stream.close()
            except OSError:
                pass

    @property
    def stdout(self):
        return self.stdout_spill_path.read_bytes() if self.stdout_spill_path else bytes(self._stdout)

    @property
    def stderr(self):
        return bytes(self._stderr)

    def _has_open_handles(self):
        for stream_name in ("stdout", "stderr"):
            st = getattr(self._proc, stream_name, None)
            if st is not None and not getattr(st, "closed", True):
                return True
        return False

    def close_after_io_error(self):
        with self._lock:
            for stream_name in ("stdout", "stderr"):
                st = getattr(self._proc, stream_name, None)
                if st is not None and not getattr(st, "closed", True):
                    try:
                        st.close()
                    except OSError:
                        pass
            _UNSETTLED.pop(self.pid, None)

    def stop(self, timeout=5.0, *, stop_deadline=None):
        deadline = time.monotonic() + timeout if stop_deadline is None else stop_deadline
        with self._lock:
            already_exited = False
            try:
                already_exited = self._proc.poll() is not None
            except Exception:
                already_exited = False
            if already_exited:
                self.returncode = self._proc.returncode
                leftovers = []
            else:
                leftovers = _kill_process_tree(self.pid, deadline=deadline)
                try:
                    rem = max(0.0, deadline - time.monotonic())
                    self.returncode = self._proc.wait(timeout=rem)
                except subprocess.TimeoutExpired:
                    if self.pid not in leftovers:
                        leftovers.append(self.pid)
            for t in self._threads:
                t.join(max(0.0, deadline - time.monotonic()))
            eof = len(self._eof) == len(self._threads)
            stopped = not leftovers and not any(t.is_alive() for t in self._threads) and not self._errors
            self.last_result = StopResult(
                stopped=stopped,
                still_alive=bool(leftovers),
                active_processes_remaining=len(leftovers),
                eof_ok=eof,
                io_errors=tuple(self._errors),
                lingering_pids=tuple(sorted(set(leftovers))),
            )
            if not stopped or leftovers:
                _UNSETTLED[self.pid] = self
            else:
                _UNSETTLED.pop(self.pid, None)
            return self.last_result

    def wait(self, timeout=180.0):
        deadline = time.monotonic() + timeout
        try:
            try:
                self.returncode = self._proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self.last_result = StopResult(False, True, 1, False, ("WAIT_TIMEOUT",), (self.pid,))
                _UNSETTLED[self.pid] = self
                return self.last_result
            for t in self._threads:
                t.join(max(0.0, deadline - time.monotonic()))
            eof = len(self._eof) == len(self._threads)
            stopped = not any(t.is_alive() for t in self._threads) and not self._errors
            self.last_result = StopResult(stopped, False, 0, eof, tuple(self._errors), ())
            if not stopped:
                _UNSETTLED[self.pid] = self
            else:
                _UNSETTLED.pop(self.pid, None)
            return self.last_result
        except Exception as exc:
            try:
                self.stop(timeout=2.0)
            except Exception:
                pass
            alive = False
            try:
                alive = self._proc.poll() is None
            except Exception:
                alive = True
            if self.last_result is None or self.last_result.stopped:
                self.last_result = StopResult(
                    stopped=False,
                    still_alive=alive,
                    active_processes_remaining=1 if alive else 0,
                    eof_ok=False,
                    io_errors=tuple(self._errors) + (f"WAIT_ERROR: {exc!r}",),
                    lingering_pids=(self.pid,) if alive else (),
                )
            _UNSETTLED[self.pid] = self
            raise
