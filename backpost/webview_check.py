"""Check that the Microsoft Edge WebView2 Runtime is installed before opening the desktop window."""
from __future__ import annotations

from collections.abc import Callable
import sys

from backpost import brand
from backpost.logutil import warn

WEBVIEW2_CLIENT_ID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
# Microsoft's own page, at its downloads; no language in the path: the site picks the reader's
WEBVIEW2_DOWNLOAD_URL = "https://developer.microsoft.com/microsoft-edge/webview2/#download"
MB_OK = 0x00000000
MB_YESNO = 0x00000004
MB_ICONERROR = 0x00000010
IDYES = 6

ASK_DOWNLOAD = f"{brand.NAME} needs Microsoft Edge WebView2. Open the download page?"


def _reg_locations(winreg_mod):
    return (
        (winreg_mod.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_ID}"),
        (winreg_mod.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_ID}"),
        (winreg_mod.HKEY_CURRENT_USER, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_ID}"),
    )


def webview2_version(*, _winreg=None) -> str:
    """The installed Microsoft Edge WebView2 Runtime's version (`pv` in the registry, never '0.0.0.0'), "" when none."""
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
            return pv.strip()
    return ""


def webview2_installed(*, _winreg=None) -> bool:
    """Return True on non-Windows or when Microsoft Edge WebView2 Runtime has a version (webview2_version)."""
    return sys.platform != "win32" or bool(webview2_version(_winreg=_winreg))


def _default_alert(title: str, body: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, body, title, MB_OK | MB_ICONERROR)
    except (OSError, AttributeError) as exc:
        warn("webview_check", exc, "MessageBoxW alert")


def _ask(title: str, body: str) -> bool:
    """A Yes/No box; True for Yes. False also when Windows cannot draw it."""
    try:
        import ctypes
        return ctypes.windll.user32.MessageBoxW(0, body, title, MB_YESNO | MB_ICONERROR) == IDYES
    except (OSError, AttributeError) as exc:
        warn("webview_check", exc, "MessageBoxW question")
        return False


def _engine_log(line: str) -> None:
    from backpost import app  # here, not at the top: a start with WebView2 never needs it for this check
    app.log_before_run(line)


def _open_page(url: str) -> bool:
    import webbrowser
    return bool(webbrowser.open(url))


def ensure_webview2(
    log: Callable[[str], object] = _engine_log,
    ask: Callable[[str, str], bool] = _ask,
    open_page: Callable[[str], object] = _open_page,
    argv: list[str] | None = None,
) -> bool:
    """True when the WebView2 Runtime is there. Without it the app cannot start: one line in the engine log, and on a
    start that shows a window (no --tray) the question whether to open the download page. The start at logon asks
    nothing, so the log line is all it leaves."""
    if sys.platform != "win32" or webview2_installed():
        return True
    log(f"app: not started: Microsoft Edge WebView2 is not installed ({WEBVIEW2_DOWNLOAD_URL})")
    args = list(sys.argv[1:]) if argv is None else list(argv)
    from backpost import rl_launch
    if rl_launch.launch_disabled() or "--tray" in args or not ask(brand.NAME, ASK_DOWNLOAD):
        return False
    try:
        problem = None if open_page(WEBVIEW2_DOWNLOAD_URL) else "no browser took it"
    except OSError as exc:
        problem = f"{type(exc).__name__}: {exc}"
    if problem:
        log(f"app: the WebView2 download page did not open: {problem}")
    return False
