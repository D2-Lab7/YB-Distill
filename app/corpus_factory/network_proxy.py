"""System proxy detection helpers (Windows registry Internet Settings)."""

from __future__ import annotations

import sys
from typing import Any

_FALLBACK_DISABLED_MSG = (
    "未检测到系统代理；如已开 TUN 全局模式或身处海外可留空，"
    "否则请查看 Clash / v2rayN 设置中的混合端口。"
)


def parse_windows_proxy_server(proxy_server: str) -> str:
    """Normalize Windows Registry ProxyServer value into an http://host:port URL."""
    raw = (proxy_server or "").strip()
    if not raw:
        return ""

    # Registry format can be either "127.0.0.1:7890" or "http=127.0.0.1:7890;https=127.0.0.1:7890;socks=..."
    chosen = ""
    if "=" in raw:
        mapping: dict[str, str] = {}
        for part in raw.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            key, val = part.split("=", 1)
            k = key.strip().lower()
            v = val.strip()
            if k and v:
                mapping[k] = v
        chosen = mapping.get("https") or mapping.get("http") or mapping.get("socks") or ""
        if chosen and "://" not in chosen:
            if "https" not in mapping and "http" not in mapping and "socks" in mapping:
                return f"socks5://{chosen}"
    else:
        chosen = raw.split(";", 1)[0].strip()

    if not chosen:
        return ""
    if "://" in chosen:
        return chosen
    return f"http://{chosen}"


def detect_windows_system_proxy() -> dict[str, Any]:
    """Read HKCU Internet Settings to detect enabled system proxy without modifying any setting."""
    if sys.platform != "win32":
        return {
            "found": False,
            "enabled": False,
            "proxy_url": "",
            "raw_server": "",
            "message": "当前系统不是 Windows，暂不支持自动读取系统代理；请手动填写 http://127.0.0.1:端口。",
        }

    try:
        import winreg

        subkey = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            try:
                proxy_enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
            except FileNotFoundError:
                proxy_enable = 0
            try:
                proxy_server, _ = winreg.QueryValueEx(key, "ProxyServer")
            except FileNotFoundError:
                proxy_server = ""
    except OSError as exc:
        return {
            "found": False,
            "enabled": False,
            "proxy_url": "",
            "raw_server": "",
            "message": f"读取系统代理设置失败：{exc}。请手动填写代理地址。",
        }

    enabled = bool(int(proxy_enable or 0))
    raw_server = str(proxy_server or "").strip()
    if not enabled or not raw_server:
        return {
            "found": False,
            "enabled": enabled,
            "proxy_url": "",
            "raw_server": raw_server,
            "message": _FALLBACK_DISABLED_MSG,
        }

    proxy_url = parse_windows_proxy_server(raw_server)
    if not proxy_url:
        return {
            "found": False,
            "enabled": enabled,
            "proxy_url": "",
            "raw_server": raw_server,
            "message": _FALLBACK_DISABLED_MSG,
        }

    return {
        "found": True,
        "enabled": True,
        "proxy_url": proxy_url,
        "raw_server": raw_server,
        "message": f"已检测到本机系统代理：{proxy_url}（已自动填入，记得点击保存）。",
    }
