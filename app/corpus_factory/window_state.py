"""Physical-pixel window state persistence, DPI awareness, tiny-screen clamping, and taskbar identity."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

SCHEMA_VERSION = 3
COORD_UNIT = "physical_px"
DEFAULT_MIN_WIDTH = 1180
DEFAULT_MIN_HEIGHT = 740
DEFAULT_TARGET_WIDTH = 1400
DEFAULT_TARGET_HEIGHT = 920
_DEFAULT_MAX_WORK_W_RATIO = 0.88
_DEFAULT_MAX_WORK_H_RATIO = 0.90
APP_USER_MODEL_ID = "D2Lab.YBDistill.Desktop.1"
_TITLEBAR_HEIGHT_PX = 36
_MIN_WORK_OVERLAP_RATIO = 0.75
_TITLEBAR_MIN_OVERLAP_W = 160
_TITLEBAR_MIN_OVERLAP_H = 32
_MONITORINFOF_PRIMARY = 1
_MDT_EFFECTIVE_DPI = 0
_WM_SETICON = 0x0080
_ICON_SMALL = 0
_ICON_BIG = 1
_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010


@dataclass(frozen=True)
class MonitorWorkArea:
    """Monitor rcWork bounds in physical pixels plus DPI scale."""

    left: int
    top: int
    right: int
    bottom: int
    dpi_scale: float = 1.0
    device_name: str = ""
    is_primary: bool = False

    @property
    def width(self) -> int:
        return max(1, int(self.right) - int(self.left))

    @property
    def height(self) -> int:
        return max(1, int(self.bottom) - int(self.top))

    @property
    def area(self) -> int:
        return self.width * self.height


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        with tmp.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _rect_intersection(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> tuple[int, int]:
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    return (max(0, ix), max(0, iy))


def enable_per_monitor_dpi_awareness() -> str:
    """Enable Per-Monitor V2 DPI awareness before creating any WinForms/WebView2 window."""
    if sys.platform != "win32":
        return "unsupported"
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per_monitor_v2"
    except Exception:
        pass
    try:
        shcore = ctypes.windll.shcore
        res = shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        if res == 0:
            return "per_monitor_v1"
    except Exception:
        pass
    try:
        if ctypes.windll.user32.SetProcessDPIAware():
            return "system_aware"
    except Exception:
        pass
    return "unaware"


def set_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Assign an explicit AppUserModelID for independent Windows taskbar grouping."""
    if sys.platform != "win32":
        return False
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        return int(shell32.SetCurrentProcessExplicitAppUserModelID(app_id)) == 0
    except Exception:
        return False


def enumerate_monitor_work_areas() -> list[MonitorWorkArea]:
    """Enumerate active display rcWork bounds and effective DPI scales in physical pixels."""
    if sys.platform != "win32":
        return [MonitorWorkArea(0, 0, 1440, 900, dpi_scale=1.0, device_name="PRIMARY", is_primary=True)]

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class _MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    monitors: list[MonitorWorkArea] = []
    user32 = ctypes.windll.user32
    shcore = getattr(ctypes.windll, "shcore", None)
    MonitorEnumProc = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(_RECT), wintypes.LPARAM
    )

    def _callback(hmon, _hdc, _lprc, _data) -> bool:
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return True
        dpi_scale = 1.0
        if shcore is not None:
            dpi_x = wintypes.UINT(96)
            dpi_y = wintypes.UINT(96)
            try:
                if shcore.GetDpiForMonitor(hmon, _MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
                    if dpi_x.value > 0:
                        dpi_scale = round(float(dpi_x.value) / 96.0, 4)
            except Exception:
                dpi_scale = 1.0
        monitors.append(
            MonitorWorkArea(
                left=int(info.rcWork.left),
                top=int(info.rcWork.top),
                right=int(info.rcWork.right),
                bottom=int(info.rcWork.bottom),
                dpi_scale=dpi_scale,
                device_name=str(info.szDevice or ""),
                is_primary=bool(info.dwFlags & _MONITORINFOF_PRIMARY),
            )
        )
        return True

    cb = MonitorEnumProc(_callback)
    try:
        user32.EnumDisplayMonitors(None, None, cb, 0)
    except Exception:
        pass

    if not monitors:
        w = max(1, int(user32.GetSystemMetrics(0) or 1440))
        h = max(1, int(user32.GetSystemMetrics(1) or 900))
        monitors.append(MonitorWorkArea(0, 0, w, h, dpi_scale=1.0, device_name="PRIMARY", is_primary=True))
    return monitors


def get_monitor_info_for_hwnd(hwnd: int) -> MonitorWorkArea:
    """Return real-time rcWork, DPI scale, and device name for the monitor containing hwnd."""
    monitors = enumerate_monitor_work_areas()
    primary = next((m for m in monitors if m.is_primary), monitors[0])
    if sys.platform != "win32" or not hwnd:
        return primary

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class _MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    try:
        user32 = ctypes.windll.user32
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        hmon = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
        if not hmon:
            return primary
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return primary
        dpi_scale = 1.0
        shcore = getattr(ctypes.windll, "shcore", None)
        if shcore is not None:
            dpi_x = wintypes.UINT(96)
            dpi_y = wintypes.UINT(96)
            if shcore.GetDpiForMonitor(hmon, _MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
                if dpi_x.value > 0:
                    dpi_scale = round(float(dpi_x.value) / 96.0, 4)
        return MonitorWorkArea(
            left=int(info.rcWork.left),
            top=int(info.rcWork.top),
            right=int(info.rcWork.right),
            bottom=int(info.rcWork.bottom),
            dpi_scale=dpi_scale,
            device_name=str(info.szDevice or ""),
            is_primary=bool(info.dwFlags & _MONITORINFOF_PRIMARY),
        )
    except Exception:
        return primary


def _pick_target_monitor(saved: dict[str, Any] | None, monitors: list[MonitorWorkArea]) -> MonitorWorkArea:
    primary = next((m for m in monitors if m.is_primary), monitors[0])
    if not saved:
        return primary
    dev = str(saved.get("monitor_device") or "").strip()
    if dev:
        matched = next((m for m in monitors if m.device_name == dev), None)
        if matched is not None:
            return matched
    try:
        sx = int(saved.get("x", 0))
        sy = int(saved.get("y", 0))
        sw = max(1, int(saved.get("width", DEFAULT_TARGET_WIDTH)))
        sh = max(1, int(saved.get("height", DEFAULT_TARGET_HEIGHT)))
    except (TypeError, ValueError):
        return primary
    rect = (sx, sy, sx + sw, sy + sh)
    best_mon = primary
    best_area = 0
    for mon in monitors:
        iw, ih = _rect_intersection(rect, (mon.left, mon.top, mon.right, mon.bottom))
        area = iw * ih
        if area > best_area:
            best_area = area
            best_mon = mon
    return best_mon


def _has_valid_work_area_overlap(x: int, y: int, width: int, height: int, monitors: list[MonitorWorkArea]) -> bool:
    win_rect = (x, y, x + width, y + height)
    title_h = min(_TITLEBAR_HEIGHT_PX, height)
    title_rect = (x, y, x + width, y + title_h)
    win_area = max(1, width * height)
    req_title_w = min(_TITLEBAR_MIN_OVERLAP_W, width)
    req_title_h = min(_TITLEBAR_MIN_OVERLAP_H, height)
    for mon in monitors:
        m_rect = (mon.left, mon.top, mon.right, mon.bottom)
        ow, oh = _rect_intersection(win_rect, m_rect)
        if (ow * oh) / win_area < _MIN_WORK_OVERLAP_RATIO:
            continue
        tw, th = _rect_intersection(title_rect, m_rect)
        if tw >= req_title_w and th >= req_title_h:
            return True
    return False


def get_winforms_scale_factor() -> float:
    """Return the scale factor pywebview/winforms multiplies onto initial_x/initial_y."""
    if sys.platform != "win32":
        return 1.0
    try:
        shcore = getattr(ctypes.windll, "shcore", None)
        if shcore is not None:
            pct = float(shcore.GetScaleFactorForDevice(0))
            if pct > 0:
                return round(pct / 100.0, 4)
    except Exception:
        pass
    return 1.0


def compute_pywebview_create_args(
    init_rect: dict[str, Any],
    *,
    winforms_scale_factor: float | None = None,
) -> dict[str, Any]:
    """Pre-compensate physical_px bounds into DIPs for pywebview 6.1 BrowserForm.__init__."""
    dpi_scale = float(init_rect.get("dpi_scale") or 1.0)
    if dpi_scale <= 0:
        dpi_scale = 1.0
    loc_scale = (
        float(winforms_scale_factor)
        if (winforms_scale_factor is not None and winforms_scale_factor > 0)
        else dpi_scale
    )
    return {
        "x": int(round(int(init_rect["x"]) / loc_scale)),
        "y": int(round(int(init_rect["y"]) / loc_scale)),
        "width": max(1, int(round(int(init_rect["width"]) / dpi_scale))),
        "height": max(1, int(round(int(init_rect["height"]) / dpi_scale))),
        "min_size": (
            max(1, int(round(int(init_rect["eff_min_w"]) / dpi_scale))),
            max(1, int(round(int(init_rect["eff_min_h"]) / dpi_scale))),
        ),
        "maximized": bool(init_rect.get("maximized", False)),
    }


def _effective_min_size(mon: MonitorWorkArea) -> tuple[int, int]:
    scale = float(mon.dpi_scale if mon.dpi_scale and mon.dpi_scale > 0 else 1.0)
    cap_w = max(1, int(round(mon.width * _DEFAULT_MAX_WORK_W_RATIO)))
    cap_h = max(1, int(round(mon.height * _DEFAULT_MAX_WORK_H_RATIO)))
    eff_min_w = min(int(round(DEFAULT_MIN_WIDTH * scale)), cap_w, mon.width)
    eff_min_h = min(int(round(DEFAULT_MIN_HEIGHT * scale)), cap_h, mon.height)
    return (max(1, eff_min_w), max(1, eff_min_h))


def compute_safe_window_rect(
    saved: dict[str, Any] | None,
    monitors: list[MonitorWorkArea],
) -> dict[str, Any]:
    """Compute a DPI-scaled, clamped, guaranteed-visible window rect in physical_px.

    Tiny-screen invariant (P2-04): eff_min_w <= mon_w and eff_min_h <= mon_h always.
    """
    eff_monitors = list(monitors) if monitors else [
        MonitorWorkArea(0, 0, 1440, 900, dpi_scale=1.0, device_name="PRIMARY", is_primary=True)
    ]
    primary = next((m for m in eff_monitors if m.is_primary), eff_monitors[0])

    valid_saved = (
        isinstance(saved, dict)
        and int(saved.get("schema_version") or 0) == SCHEMA_VERSION
        and str(saved.get("coord_unit") or "") == COORD_UNIT
    )
    target = _pick_target_monitor(saved if valid_saved else None, eff_monitors)
    mon_w = target.width
    mon_h = target.height
    eff_min_w, eff_min_h = _effective_min_size(target)

    if valid_saved and saved is not None:
        try:
            saved_dpi = float(saved.get("dpi_scale") or 1.0)
            if saved_dpi <= 0:
                saved_dpi = 1.0
            ratio = float(target.dpi_scale or 1.0) / saved_dpi
            raw_w = int(round(float(saved["width"]) * ratio))
            raw_h = int(round(float(saved["height"]) * ratio))
            width = max(eff_min_w, min(raw_w, mon_w))
            height = max(eff_min_h, min(raw_h, mon_h))
            x = int(saved["x"])
            y = int(saved["y"])
            if _has_valid_work_area_overlap(x, y, width, height, eff_monitors):
                return {
                    "schema_version": SCHEMA_VERSION,
                    "coord_unit": COORD_UNIT,
                    "x": x,
                    "y": y,
                    "width": width,
                    "height": height,
                    "eff_min_w": eff_min_w,
                    "eff_min_h": eff_min_h,
                    "maximized": bool(saved.get("maximized", False)),
                    "dpi_scale": float(target.dpi_scale or 1.0),
                    "monitor_device": target.device_name,
                    "reset_reason": "",
                }
            reset_reason = "offscreen_or_low_overlap"
        except (KeyError, TypeError, ValueError):
            reset_reason = "corrupt_saved_bounds"
    elif saved is None:
        reset_reason = "initial_default"
    else:
        reset_reason = "schema_upgrade"

    p_w = primary.width
    p_h = primary.height
    p_scale = float(primary.dpi_scale if primary.dpi_scale and primary.dpi_scale > 0 else 1.0)
    p_min_w, p_min_h = _effective_min_size(primary)
    width = min(int(round(DEFAULT_TARGET_WIDTH * p_scale)), int(round(p_w * _DEFAULT_MAX_WORK_W_RATIO)))
    height = min(int(round(DEFAULT_TARGET_HEIGHT * p_scale)), int(round(p_h * _DEFAULT_MAX_WORK_H_RATIO)))
    width = max(p_min_w, min(width, p_w))
    height = max(p_min_h, min(height, p_h))
    x = primary.left + max(0, (p_w - width) // 2)
    y = primary.top + max(0, (p_h - height) // 2)
    return {
        "schema_version": SCHEMA_VERSION,
        "coord_unit": COORD_UNIT,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "eff_min_w": p_min_w,
        "eff_min_h": p_min_h,
        "maximized": False,
        "dpi_scale": float(primary.dpi_scale or 1.0),
        "monitor_device": primary.device_name,
        "reset_reason": reset_reason,
    }


class WindowStateStore:
    """Atomic persistence for physical-pixel desktop window geometry."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def save(
        self,
        rect: dict[str, Any] | None,
        *,
        minimized: bool = False,
        maximized: bool = False,
        restore_bounds: dict[str, Any] | None = None,
        dpi_scale: float = 1.0,
        monitor_device: str = "",
    ) -> bool:
        if minimized:
            return False
        source = restore_bounds if (maximized and isinstance(restore_bounds, dict)) else rect
        if not isinstance(source, dict):
            return False
        try:
            x = int(source["x"])
            y = int(source["y"])
            width = max(1, int(source["width"]))
            height = max(1, int(source["height"]))
        except (KeyError, TypeError, ValueError):
            return False
        payload = {
            "schema_version": SCHEMA_VERSION,
            "coord_unit": COORD_UNIT,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "maximized": bool(maximized),
            "dpi_scale": round(float(dpi_scale if dpi_scale > 0 else 1.0), 4),
            "monitor_device": str(monitor_device or ""),
            "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        _atomic_write_json(self.path, payload)
        return True


def _set_window_property_store(hwnd: int, app_id: str, icon_path: Path, relaunch_cmd: str) -> bool:
    """Bind PKEY_AppUserModel_ID via SHGetPropertyStoreForWindow on Windows (best effort)."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        import uuid

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

            @classmethod
            def from_uuid_str(cls, text: str) -> "_GUID":
                u = uuid.UUID(text)
                g = cls()
                g.Data1 = u.time_low
                g.Data2 = u.time_mid
                g.Data3 = u.time_hi_version
                for i, b in enumerate(u.bytes[8:]):
                    g.Data4[i] = b
                return g

        class _PROPERTYKEY(ctypes.Structure):
            _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]

        class _PROPVARIANT(ctypes.Structure):
            _fields_ = [
                ("vt", wintypes.WORD),
                ("wReserved1", wintypes.WORD),
                ("wReserved2", wintypes.WORD),
                ("wReserved3", wintypes.WORD),
                ("pwszVal", wintypes.LPWSTR),
                ("pad", ctypes.c_void_p),
            ]

        iid_ipropstore = _GUID.from_uuid_str("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99")
        pkey_aumid = _PROPERTYKEY(_GUID.from_uuid_str("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3"), 5)
        pkey_relaunch_cmd = _PROPERTYKEY(_GUID.from_uuid_str("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3"), 2)
        pkey_icon = _PROPERTYKEY(_GUID.from_uuid_str("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3"), 3)

        shell32 = ctypes.windll.shell32
        store_ptr = ctypes.c_void_p()
        hr = shell32.SHGetPropertyStoreForWindow(
            wintypes.HWND(hwnd), ctypes.byref(iid_ipropstore), ctypes.byref(store_ptr)
        )
        if hr != 0 or not store_ptr.value:
            return False

        vtable = ctypes.cast(
            ctypes.cast(store_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
            ctypes.POINTER(ctypes.c_void_p),
        )
        set_val_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
        )(vtable[6])
        commit_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[7])
        release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])

        def _write_str(pkey: _PROPERTYKEY, val: str) -> None:
            pv = _PROPVARIANT()
            pv.vt = 31  # VT_LPWSTR
            pv.pwszVal = val
            set_val_fn(store_ptr, ctypes.byref(pkey), ctypes.byref(pv))

        try:
            _write_str(pkey_aumid, app_id)
            if icon_path.is_file():
                _write_str(pkey_icon, f"{icon_path.resolve()},0")
            if relaunch_cmd:
                _write_str(pkey_relaunch_cmd, relaunch_cmd)
            commit_fn(store_ptr)
        finally:
            release_fn(store_ptr)
        return True
    except Exception:
        return False


def bind_window_taskbar_identity(
    hwnd: int,
    icon_path: Path,
    app_id: str = APP_USER_MODEL_ID,
    relaunch_cmd: str = "",
) -> bool:
    """Bind WM_SETICON and AppUserModelID property store to the live WinForms HWND."""
    if sys.platform != "win32" or not hwnd:
        return False
    ok = False
    if icon_path.is_file():
        try:
            user32 = ctypes.windll.user32
            user32.LoadImageW.restype = wintypes.HANDLE
            h_big = user32.LoadImageW(None, str(icon_path.resolve()), _IMAGE_ICON, 32, 32, _LR_LOADFROMFILE)
            h_small = user32.LoadImageW(None, str(icon_path.resolve()), _IMAGE_ICON, 16, 16, _LR_LOADFROMFILE)
            if h_big:
                user32.SendMessageW(wintypes.HWND(hwnd), _WM_SETICON, _ICON_BIG, h_big)
                ok = True
            if h_small:
                user32.SendMessageW(wintypes.HWND(hwnd), _WM_SETICON, _ICON_SMALL, h_small)
                ok = True
        except Exception:
            pass
    prop_ok = _set_window_property_store(hwnd, app_id, icon_path, relaunch_cmd)
    return ok or prop_ok
