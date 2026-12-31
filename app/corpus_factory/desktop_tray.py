"""Two-phase desktop close state machine (incl. DRAIN_BLOCKED) and WinForms STA NotifyIcon tray."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Any, Callable

TRAY_TEXT_MAX_LEN = 63
DEFAULT_DRAIN_TIMEOUT_SEC = 15.0
DEFAULT_SHUTDOWN_BUDGET_SEC = 20.0
_CTRL_WS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")


class CloseState(str, Enum):
    RUNNING = "RUNNING"
    PROMPTING_CLOSE = "PROMPTING_CLOSE"
    SHUTTING_DOWN = "SHUTTING_DOWN"
    DRAIN_BLOCKED = "DRAIN_BLOCKED"
    READY_TO_DESTROY = "READY_TO_DESTROY"
    CLOSED = "CLOSED"


def truncate_tray_text(text: str, max_len: int = TRAY_TEXT_MAX_LEN) -> str:
    """Sanitize and clamp NotifyIcon.Text <= 63 chars to avoid WinForms ArgumentOutOfRangeException."""
    cleaned = _CTRL_WS_RE.sub(" ", str(text or "")).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(0, max_len - 3)].rstrip() + "..."


def _unlink_own_file(path: Path, expected_pid: int | None = None) -> None:
    if not path.exists():
        return
    if expected_pid is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if int(data.get("pid") or -1) != expected_pid:
                return
        except (OSError, ValueError, TypeError):
            return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logging.warning("清理桌面运行态文件失败 path=%s err=%s", path, exc)


def _describe_active_ops(ops: list[dict[str, Any]], lang: str) -> str:
    labels_zh = {
        "capture_job": "博主批量采集",
        "single_capture": "单条采集",
        "redownload_media": "补下原片",
        "distill_single": "单条精拆",
        "distill_batched": "批量蒸馏",
        "distill_fusion": "专题汇总",
    }
    labels_en = {
        "capture_job": "Channel harvest",
        "single_capture": "Single capture",
        "redownload_media": "Media download",
        "distill_single": "Single distill",
        "distill_batched": "Batch distill",
        "distill_fusion": "Topic fusion",
    }
    table = labels_en if lang == "en" else labels_zh
    counts: dict[str, int] = {}
    for op in ops:
        k = str(op.get("op_kind") or "task")
        counts[k] = counts.get(k, 0) + 1
    sep = ", " if lang == "en" else "、"
    parts = [f"{table.get(k, k)} x{v}" for k, v in counts.items()]
    return sep.join(parts) if parts else ("active tasks" if lang == "en" else "运行中任务")


def format_drain_blocked_summary(
    ops: list[dict[str, Any]],
    lingering_pids: list[int],
    block_reasons: list[str] | None,
    elapsed_sec: float,
    lang: str,
) -> str:
    """Build actionable bilingual DRAIN_BLOCKED diagnostic message (RFC P3-02)."""
    reason_labels_zh = {
        "active_ops": "在途任务未结束",
        "lingering_processes": "子进程树未退出",
        "douyin_verify_browser": "抖音验证浏览器线程未退出",
        "youtube_auth_browser": "YouTube 隔离登录浏览器未退出",
        "uvicorn_server_alive": "内部 HTTP 服务线程仍在运行",
        "wal_checkpoint_busy": "SQLite WAL 检查点繁忙或失败",
    }
    reason_labels_en = {
        "active_ops": "active tasks still running",
        "lingering_processes": "child processes still alive",
        "douyin_verify_browser": "Douyin verification browser thread still alive",
        "youtube_auth_browser": "YouTube isolated login browser still alive",
        "uvicorn_server_alive": "local HTTP server thread still alive",
        "wal_checkpoint_busy": "SQLite WAL checkpoint busy or failed",
    }
    rtable = reason_labels_en if lang == "en" else reason_labels_zh
    elapsed_txt = f"{max(0.0, float(elapsed_sec)):.1f}s"
    lines: list[str] = []
    if lang == "en":
        lines.append(f"Shutdown drain blocked after {elapsed_txt} (locks remain held for data safety).")
        if ops:
            lines.append(f"Tasks ({len(ops)}): {_describe_active_ops(ops, 'en')}")
            for op in ops[:5]:
                st = str(op.get("last_stage") or "-")
                lines.append(f"  - {op.get('op_kind')} | stage={st} | waited={float(op.get('elapsed_sec') or elapsed_sec):.1f}s")
        if lingering_pids:
            lines.append(f"Lingering processes ({len(lingering_pids)}): {lingering_pids}")
        if block_reasons:
            lines.append("Reasons: " + "; ".join(rtable.get(r, r) for r in block_reasons))
        lines.append("")
        lines.append("Retry: Wait another 15 seconds")
        lines.append("Ignore: Return to read-only window (close again once settled)")
        lines.append("Abort: Force terminate child processes and exit")
    else:
        lines.append(f"退出排空已等待 {elapsed_txt} 仍未收敛（为保护数据安全，锁文件与运行标记未释放）。")
        if ops:
            lines.append(f"阻塞任务（{len(ops)} 项）：{_describe_active_ops(ops, 'zh-CN')}")
            for op in ops[:5]:
                st = str(op.get("last_stage") or "-")
                lines.append(f"  - {_describe_active_ops([op], 'zh-CN')} | 阶段={st} | 已等待={float(op.get('elapsed_sec') or elapsed_sec):.1f}s")
        if lingering_pids:
            lines.append(f"残余进程（{len(lingering_pids)} 个）：{lingering_pids}")
        if block_reasons:
            lines.append("阻断项：" + "；".join(rtable.get(r, r) for r in block_reasons))
        lines.append("")
        lines.append("重试：继续等待 15 秒排空")
        lines.append("忽略：回到只读告警界面（任务结束后可再次关闭退出）")
        lines.append("中止：强杀受管子进程后立即退出")
    return "\n".join(lines)


class DesktopCloseCoordinator:
    """Thread-safe two-phase closing coordinator with DRAIN_BLOCKED safety guard (RFC P0-03)."""

    def __init__(
        self,
        *,
        active_work_registry: Any,
        proc_manager: Any = None,
        uvicorn_server: Any = None,
        uvicorn_thread: threading.Thread | None = None,
        db: Any = None,
        paths: Any = None,
        douyin_stop_fn: Callable[[float], Any] | None = None,
        youtube_browser_stop_fn: Callable[[float], Any] | None = None,
        save_window_state_fn: Callable[[], Any] | None = None,
        hide_window_fn: Callable[[], Any] | None = None,
        show_window_fn: Callable[[], Any] | None = None,
        update_tray_fn: Callable[[str], Any] | None = None,
        prompt_close_choice_fn: Callable[[list[dict[str, Any]], str, Callable[[str], None]], Any] | None = None,
        prompt_drain_blocked_fn: Callable[[list[dict[str, Any]], list[int], str, Callable[[str], None]], Any] | None = None,
        finalize_sta_close_fn: Callable[[], Any] | None = None,
        force_exit_fn: Callable[[int], Any] = os._exit,
        lang_getter: Callable[[], str] | None = None,
        drain_timeout_sec: float = DEFAULT_DRAIN_TIMEOUT_SEC,
        shutdown_budget_sec: float = DEFAULT_SHUTDOWN_BUDGET_SEC,
        own_pid: int | None = None,
    ) -> None:
        self.close_state_lock = threading.Lock()
        self._state = CloseState.RUNNING
        self._final_close_approved = False
        self._drain_thread: threading.Thread | None = None
        self._drain_worker_count = 0
        self._retry_requested = False
        self.last_blocked_ops: list[dict[str, Any]] = []
        self.last_lingering_pids: list[int] = []
        self.last_block_reasons: list[str] = []
        self.drain_elapsed_sec: float = 0.0
        self.locks_released_allowed = False

        self.registry = active_work_registry
        self.proc_manager = proc_manager
        self.uvicorn_server = uvicorn_server
        self.uvicorn_thread = uvicorn_thread
        self.db = db
        self.paths = paths
        self.douyin_stop_fn = douyin_stop_fn
        self.youtube_browser_stop_fn = youtube_browser_stop_fn
        self.save_window_state_fn = save_window_state_fn
        self.hide_window_fn = hide_window_fn
        self.show_window_fn = show_window_fn
        self.update_tray_fn = update_tray_fn
        self.prompt_close_choice_fn = prompt_close_choice_fn
        self.prompt_drain_blocked_fn = prompt_drain_blocked_fn
        self.finalize_sta_close_fn = finalize_sta_close_fn
        self.force_exit_fn = force_exit_fn
        self.lang_getter = lang_getter or (lambda: "zh-CN")
        self.drain_timeout_sec = float(drain_timeout_sec)
        self.shutdown_budget_sec = float(shutdown_budget_sec)
        self.own_pid = int(own_pid if own_pid is not None else os.getpid())

    @property
    def state(self) -> CloseState:
        with self.close_state_lock:
            return self._state

    @property
    def final_close_approved(self) -> bool:
        with self.close_state_lock:
            return self._final_close_approved

    def allows_native_dialogs(self) -> bool:
        with self.close_state_lock:
            return self._state == CloseState.RUNNING

    def approve_final_close(self) -> bool:
        """Called strictly on WinForms STA thread AFTER NotifyIcon hide/Dispose (RFC P1-03)."""
        with self.close_state_lock:
            if self._state != CloseState.READY_TO_DESTROY:
                return False
            self._final_close_approved = True
            self.locks_released_allowed = True
            return True

    def can_release_process_locks(self) -> bool:
        with self.close_state_lock:
            return self._state == CloseState.CLOSED or (
                self._state == CloseState.READY_TO_DESTROY and self._final_close_approved
            )

    def _safe_call(self, fn: Callable[..., Any] | None, *args: Any) -> None:
        if fn is None:
            return
        try:
            fn(*args)
        except Exception as exc:
            logging.warning("桌面关闭回调异常：%s", exc)

    def _prepare_drain_worker_locked(self) -> threading.Thread | None:
        """Ensure at most ONE background drain coordinator thread exists at any time."""
        if self._drain_thread is not None and self._drain_thread.is_alive():
            self._retry_requested = True
            return None
        self._retry_requested = False
        t = threading.Thread(target=self._run_shutdown_drain, name="yb-shutdown-drain", daemon=False)
        self._drain_thread = t
        self._drain_worker_count += 1
        return t

    def _enter_shutting_down(self, worker: threading.Thread | None, *, hide_window: bool = True) -> None:
        lang = self.lang_getter()
        self._safe_call(self.save_window_state_fn)
        if hide_window:
            self._safe_call(self.hide_window_fn)
        tip = "YB-Distill: Shutting down..." if lang == "en" else "YB-Distill: 正在安全退出..."
        self._safe_call(self.update_tray_fn, truncate_tray_text(tip))
        if worker is not None:
            worker.start()

    def handle_closing_event(self) -> bool:
        """Called on WinForms closing event. Always returns False except after STA approval."""
        worker: threading.Thread | None = None
        action = "ignore"
        active_ops: list[dict[str, Any]] = []
        # Strict lock order: close_state_lock -> active_work_registry_lock
        with self.close_state_lock:
            if self._final_close_approved:
                self._state = CloseState.CLOSED
                return True
            if self._state in (CloseState.PROMPTING_CLOSE, CloseState.SHUTTING_DOWN, CloseState.READY_TO_DESTROY):
                return False
            if self._state == CloseState.DRAIN_BLOCKED:
                # Re-evaluate all 4 convergence gates instead of trapping user in read-only dead end (P1-02)
                self._state = CloseState.SHUTTING_DOWN
                worker = self._prepare_drain_worker_locked()
                action = "drain"
            else:
                idle, active_ops = self.registry.try_begin_shutdown_if_idle()
                if idle:
                    self._state = CloseState.SHUTTING_DOWN
                    worker = self._prepare_drain_worker_locked()
                    action = "drain"
                else:
                    self._state = CloseState.PROMPTING_CLOSE
                    action = "prompt"

        if action == "drain":
            self._enter_shutting_down(worker, hide_window=True)
        elif action == "prompt" and self.prompt_close_choice_fn is not None:
            lang = self.lang_getter()
            self._safe_call(self.prompt_close_choice_fn, active_ops, lang, self._apply_close_choice)
        return False

    def _apply_close_choice(self, choice: str) -> None:
        """Handle user choice from the 3-way closing prompt."""
        norm = str(choice or "cancel").strip().lower()
        if norm == "minimize":
            with self.close_state_lock:
                if self._state != CloseState.PROMPTING_CLOSE:
                    return
                self._state = CloseState.RUNNING
            lang = self.lang_getter()
            tip = "YB-Distill: Running in background" if lang == "en" else "YB-Distill: 正在后台运行"
            self._safe_call(self.hide_window_fn)
            self._safe_call(self.update_tray_fn, truncate_tray_text(tip))
            return

        if norm == "stop_and_exit":
            worker: threading.Thread | None = None
            with self.close_state_lock:
                if self._state != CloseState.PROMPTING_CLOSE:
                    return
                self._state = CloseState.SHUTTING_DOWN
                with self.registry.active_work_registry_lock:
                    self.registry._accepting_new_work = False
                worker = self._prepare_drain_worker_locked()
            self.registry.cancel_all()
            self._enter_shutting_down(worker, hide_window=True)
            return

        with self.close_state_lock:
            if self._state == CloseState.PROMPTING_CLOSE:
                self._state = CloseState.RUNNING

    def request_tray_exit(self) -> bool:
        """Entry point for tray menu 'Exit YB-Distill' following the exact same 2-phase protocol."""
        return self.handle_closing_event()

    def request_idle_shutdown(self) -> dict[str, Any]:
        """Graceful shutdown hook for --restart (atomic single-transition, single worker)."""
        worker: threading.Thread | None = None
        with self.close_state_lock:
            if self._state == CloseState.DRAIN_BLOCKED:
                if self.registry.has_active_work():
                    return {
                        "ok": False,
                        "code": "DRAIN_BLOCKED",
                        "state": self._state.value,
                        "active_ops": self.registry.snapshot(),
                    }
                self._state = CloseState.SHUTTING_DOWN
                worker = self._prepare_drain_worker_locked()
            elif self._state != CloseState.RUNNING:
                return {"ok": False, "code": "SHUTDOWN_IN_PROGRESS", "state": self._state.value}
            else:
                idle, active_ops = self.registry.try_begin_shutdown_if_idle()
                if not idle:
                    return {
                        "ok": False,
                        "code": "ACTIVE_WORK_RUNNING",
                        "active_ops": active_ops,
                    }
                self._state = CloseState.SHUTTING_DOWN
                worker = self._prepare_drain_worker_locked()
        self._enter_shutting_down(worker, hide_window=True)
        return {"ok": True, "shutting_down": True}

    def apply_drain_blocked_decision(self, decision: str) -> None:
        """Handle user decision when DRAIN_BLOCKED occurs."""
        norm = str(decision or "return_readonly").strip().lower()
        if norm == "wait_more":
            worker: threading.Thread | None = None
            with self.close_state_lock:
                if self._state != CloseState.DRAIN_BLOCKED:
                    return
                self._state = CloseState.SHUTTING_DOWN
                worker = self._prepare_drain_worker_locked()
            if worker is not None:
                worker.start()
            return
        if norm == "force_exit":
            if self.proc_manager is not None:
                try:
                    self.proc_manager.stop_all(timeout=2.0)
                except Exception:
                    pass
            self.force_exit_fn(2)
            return
        # Keep DRAIN_BLOCKED (locks held); user may retry closing later or via tray exit (P1-02)
        self._safe_call(self.show_window_fn)

    def _enter_drain_blocked(
        self,
        still_alive_ops: list[dict[str, Any]],
        lingering_pids: list[int],
        block_reasons: list[str],
        elapsed_sec: float,
    ) -> None:
        with self.close_state_lock:
            self._state = CloseState.DRAIN_BLOCKED
            self.last_blocked_ops = still_alive_ops
            self.last_lingering_pids = lingering_pids
            self.last_block_reasons = list(block_reasons)
            self.drain_elapsed_sec = elapsed_sec
            self.locks_released_allowed = False
            self._final_close_approved = False
        logging.error(
            "优雅退出进入 DRAIN_BLOCKED：理由=%s 未收敛任务=%d 残留进程=%s 已等待=%.1fs（严禁释锁或删运行文件）",
            block_reasons,
            len(still_alive_ops),
            lingering_pids,
            elapsed_sec,
        )
        self._safe_call(self.show_window_fn)
        if self.prompt_drain_blocked_fn is not None:
            self._safe_call(
                self.prompt_drain_blocked_fn,
                still_alive_ops,
                lingering_pids,
                self.lang_getter(),
                self.apply_drain_blocked_decision,
            )

    def _run_shutdown_drain(self) -> None:
        while True:
            self._run_shutdown_drain_once()
            with self.close_state_lock:
                if self._retry_requested and self._state == CloseState.SHUTTING_DOWN:
                    self._retry_requested = False
                    continue
                if self._drain_thread is threading.current_thread():
                    self._drain_thread = None
                return

    def _run_shutdown_drain_once(self) -> None:
        start_mono = time.monotonic()
        budget_deadline = start_mono + self.shutdown_budget_sec
        drain_deadline = min(budget_deadline, start_mono + self.drain_timeout_sec)

        # Gate 1: Cancel all active registered operations & wait for cooperative drain
        try:
            self.registry.cancel_all()
        except Exception as exc:
            logging.warning("通知在途任务取消异常：%s", exc)

        while time.monotonic() < drain_deadline:
            if not self.registry.has_active_work():
                break
            time.sleep(0.05)

        # Gate 2: Terminate global proc_manager trees (incl. unsettled Win32 handles) & Douyin verify thread
        lingering_pids: list[int] = []
        block_reasons: list[str] = []
        if self.proc_manager is not None:
            rem = max(0.5, budget_deadline - time.monotonic())
            try:
                stop_res = self.proc_manager.stop_all(timeout=rem)
                lingering_pids = list(stop_res.get("lingering_pids") or [])
                if hasattr(self.proc_manager, "unsettled_pids"):
                    for upid in self.proc_manager.unsettled_pids():
                        if upid not in lingering_pids:
                            lingering_pids.append(upid)
                if not stop_res.get("stopped", True) and not lingering_pids:
                    lingering_pids = [-1]
            except Exception as exc:
                logging.warning("停止子进程树异常：%s", exc)
                lingering_pids = [-1]

        douyin_stopped = True
        if self.douyin_stop_fn is not None:
            rem_dy = max(0.5, min(3.0, budget_deadline - time.monotonic()))
            try:
                res_dy = self.douyin_stop_fn(rem_dy)
                douyin_stopped = True if res_dy is None else bool(res_dy)
            except Exception as exc:
                logging.warning("停止抖音验证浏览器异常：%s", exc)
                douyin_stopped = False

        youtube_stopped = True
        if self.youtube_browser_stop_fn is not None:
            rem_yt = max(0.5, min(3.0, budget_deadline - time.monotonic()))
            try:
                res_yt = self.youtube_browser_stop_fn(rem_yt)
                youtube_stopped = True if res_yt is None else bool(res_yt)
            except Exception as exc:
                logging.warning("停止 YouTube 隔离登录浏览器异常：%s", exc)
                youtube_stopped = False

        still_alive_ops = self.registry.snapshot()
        if still_alive_ops:
            block_reasons.append("active_ops")
        if lingering_pids:
            block_reasons.append("lingering_processes")
        if not douyin_stopped:
            block_reasons.append("douyin_verify_browser")
        if not youtube_stopped:
            block_reasons.append("youtube_auth_browser")

        if block_reasons:
            self._enter_drain_blocked(still_alive_ops, sorted(set(lingering_pids)), block_reasons, time.monotonic() - start_mono)
            return

        # Gate 3: Stop uvicorn and REQUIRE thread exit (P1-01)
        if self.uvicorn_server is not None:
            try:
                self.uvicorn_server.should_exit = True
            except Exception as exc:
                logging.warning("设置 uvicorn should_exit 异常：%s", exc)
        if self.uvicorn_thread is not None and self.uvicorn_thread.is_alive():
            rem_uv = max(0.2, budget_deadline - time.monotonic())
            self.uvicorn_thread.join(timeout=rem_uv)
            if self.uvicorn_thread.is_alive():
                self._enter_drain_blocked(
                    self.registry.snapshot(),
                    sorted(set(lingering_pids)),
                    ["uvicorn_server_alive"],
                    time.monotonic() - start_mono,
                )
                return

        # Gate 4: Autocommit WAL checkpoint TRUNCATE must return busy == 0 (P1-01)
        if self.db is not None or (self.paths is not None and Path(self.paths.state_db_path).is_file()):
            import sqlite3

            db_path = Path(self.paths.state_db_path) if self.paths is not None else Path(self.db.db_path)
            if db_path.is_file():
                try:
                    cp_con = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
                    try:
                        cp_row = cp_con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    finally:
                        cp_con.close()
                    if cp_row is None or int(cp_row[0]) != 0:
                        logging.error("WAL checkpoint 返回 busy=%s，阻断退出。", cp_row)
                        self._enter_drain_blocked(
                            self.registry.snapshot(),
                            sorted(set(lingering_pids)),
                            ["wal_checkpoint_busy"],
                            time.monotonic() - start_mono,
                        )
                        return
                except Exception as exc:
                    logging.warning("关闭前 WAL checkpoint 异常：%s", exc)
                    self._enter_drain_blocked(
                        self.registry.snapshot(),
                        sorted(set(lingering_pids)),
                        ["wal_checkpoint_busy"],
                        time.monotonic() - start_mono,
                    )
                    return

        # All 4 convergence gates satisfied: remove own instance files and request STA tray disposal.
        # _final_close_approved MUST stay False until STA finishes NotifyIcon.Dispose() (P1-03).
        if self.paths is not None:
            _unlink_own_file(self.paths.instance_file_path, expected_pid=self.own_pid)
            _unlink_own_file(self.paths.wake_key_path)

        with self.close_state_lock:
            self._state = CloseState.READY_TO_DESTROY
            self._final_close_approved = False
            self.locks_released_allowed = False
            self.last_block_reasons = []
            self.drain_elapsed_sec = time.monotonic() - start_mono

        self._safe_call(self.finalize_sta_close_fn)


class DesktopTrayController:
    """WinForms STA NotifyIcon + ContextMenuStrip controller (no pystray needed)."""

    def __init__(
        self,
        *,
        form: Any,
        icon_path: Path | None,
        coordinator: DesktopCloseCoordinator,
        on_show: Callable[[], Any],
        get_status_text: Callable[[], str],
        lang_getter: Callable[[], str],
    ) -> None:
        self.form = form
        self.icon_path = Path(icon_path) if icon_path else None
        self.coordinator = coordinator
        self.on_show = on_show
        self.get_status_text = get_status_text
        self.lang_getter = lang_getter
        self._notify_icon: Any = None
        self._menu: Any = None
        self._icon_obj: Any = None
        self._disposed = False

    def _begin_invoke(self, fn: Callable[[], Any]) -> None:
        try:
            if self.form is None or self.form.IsDisposed or not self.form.IsHandleCreated:
                return
            import System  # type: ignore

            self.form.BeginInvoke(System.Action(fn))
        except Exception:
            pass

    def init_on_sta(self) -> None:
        """Create NotifyIcon and ContextMenuStrip strictly on the WinForms STA thread."""
        import System.Drawing as Drawing  # type: ignore
        import System.Windows.Forms as WinForms  # type: ignore

        menu = WinForms.ContextMenuStrip()
        menu.Opening += self._on_menu_opening

        ni = WinForms.NotifyIcon()
        if self.icon_path and self.icon_path.is_file():
            self._icon_obj = Drawing.Icon(str(self.icon_path.resolve()))
            ni.Icon = self._icon_obj
        elif self.form is not None and getattr(self.form, "Icon", None) is not None:
            ni.Icon = self.form.Icon
        else:
            ni.Icon = Drawing.SystemIcons.Application
        ni.Text = truncate_tray_text("YB-Distill")
        ni.ContextMenuStrip = menu
        ni.DoubleClick += lambda _s, _e: self.on_show()
        ni.Visible = True

        self._menu = menu
        self._notify_icon = ni

    def _on_menu_opening(self, _sender: Any, _args: Any) -> None:
        import System.Windows.Forms as WinForms  # type: ignore

        if self._menu is None or self._disposed:
            return
        lang = self.lang_getter()
        self._menu.Items.Clear()

        item_show = WinForms.ToolStripMenuItem("Open YB-Distill" if lang == "en" else "打开主界面")
        item_show.Click += lambda _s, _e: self.on_show()
        self._menu.Items.Add(item_show)

        status_line = truncate_tray_text(self.get_status_text(), max_len=63)
        item_status = WinForms.ToolStripMenuItem(status_line)
        item_status.Enabled = False
        self._menu.Items.Add(item_status)

        self._menu.Items.Add(WinForms.ToolStripSeparator())

        item_exit = WinForms.ToolStripMenuItem("Exit YB-Distill" if lang == "en" else "退出 YB-Distill")
        item_exit.Click += lambda _s, _e: self.coordinator.request_tray_exit()
        self._menu.Items.Add(item_exit)

    def set_tooltip(self, text: str) -> None:
        clamped = truncate_tray_text(text, max_len=TRAY_TEXT_MAX_LEN)

        def _apply() -> None:
            if self._notify_icon is not None and not self._disposed:
                self._notify_icon.Text = clamped

        self._begin_invoke(_apply)

    def dispose_on_sta(self) -> None:
        """Destroy tray icon strictly on the STA thread prior to final form.Close()."""
        if self._disposed:
            return
        self._disposed = True
        try:
            if self._notify_icon is not None:
                self._notify_icon.Visible = False
                self._notify_icon.Dispose()
                self._notify_icon = None
        except Exception:
            pass
        try:
            if self._menu is not None:
                self._menu.Dispose()
                self._menu = None
        except Exception:
            pass
        try:
            if self._icon_obj is not None:
                self._icon_obj.Dispose()
                self._icon_obj = None
        except Exception:
            pass
