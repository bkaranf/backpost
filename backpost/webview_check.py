"""Check that the Microsoft Edge WebView2 Runtime is installed before opening the desktop window."""
from __future__ import annotations

from collections.abc import Callable
import sys

from backpost.logutil import warn

WEBVIEW2_CLIENT_ID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_DOWNLOAD_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
MB_OK = 0x00000000
MB_ICONERROR = 0x00000010

ALERT_TITLE = "Backpost — Microsoft Edge WebView2 Runtime required"
ALERT_BODY = (
    "Backpost requires the Microsoft Edge WebView2 Runtime to display its window.\n\n"
    "Download and install the Evergreen Bootstrapper from:\n"
    f"{WEBVIEW2_DOWNLOAD_URL}\n\n"
    "Then start Backpost again."
)


def _reg_locations(winreg_mod):
    return (
        (winreg_mod.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_ID}"),
        (winreg_mod.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_ID}"),
        (winreg_mod.HKEY_CURRENT_USER, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_ID}"),
    )


def webview2_installed(*, _winreg=None) -> bool:
    """Return True on non-Windows or when Microsoft Edge WebView2 Runtime has a non-empty pv != '0.0.0.0'."""
    if sys.platform != "win32":
        return True
    if _winreg is None:
        import winreg as _winreg
    for hive, subkey in _reg_locations(_winreg):
        try:
            with _winreg.OpenKey(hive, subkey) as key:
                pv, _kind = _winreg.QueryValueEx(key, "pv")
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                warn("webview_check", exc, f"winreg read {subkey}")
            continue
        if isinstance(pv, str) and pv.strip() and pv.strip() != "0.0.0.0":
            return True
    return False


def _default_alert(title: str, body: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, body, title, MB_OK | MB_ICONERROR)
    except (OSError, AttributeError) as exc:
        warn("webview_check", exc, "MessageBoxW alert")


def ensure_webview2(
    log: Callable[[str], object] | None = None,
    alert: Callable[[str, str], object] | None = None,
    argv: list[str] | None = None,
) -> bool:
    """Verify WebView2 Runtime is available; log and optionally show an error dialog when missing."""
    if sys.platform != "win32" or webview2_installed():
        return True
    msg = (
        "webview2: Microsoft Edge WebView2 Runtime is not installed; "
        f"install from {WEBVIEW2_DOWNLOAD_URL}"
    )
    if log is not None:
        log(msg)
    else:
        print(msg, file=sys.stderr, flush=True)
    args = list(sys.argv[1:]) if argv is None else list(argv)
    from backpost import rl_launch
    if not rl_launch.launch_disabled() and "--tray" not in args:
        show = _default_alert if alert is None else alert
        show(ALERT_TITLE, ALERT_BODY)
    return False
