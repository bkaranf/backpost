"""The app window's WebView2 rests while the window is in the tray.

Hidden (the tray close, the hidden --tray start): the page's control is already invisible (app._page_shown), so
the WebView2 can drop to the low memory target (CoreWebView2.MemoryUsageTargetLevel = Low) and suspend
(CoreWebView2.TrySuspendAsync; the runtime refuses it while the control is visible). Shown again: Resume() and the
Normal target before the form shows, so the page (its open tab and scroll) comes back as it was. The bundled SDK
(pywebview's Microsoft.Web.WebView2.Core.dll, 1.0.3856) has both calls.

Only the app window rests. The overlay host's windows (backpost/debriefwin.py: the pill, the sheet, the lobby) must
show at once during a match and never come here.

Every call runs on the form's thread (WebView2 refuses its CoreWebView2 on any other). A failure is logged once per
kind and ignored: the window works as before, only without the saving. A page that is still loading when the window
hides (the --tray start at login) rests when its navigation completes (one handler per control)."""
from __future__ import annotations

import threading

from backpost.logutil import message, warn

SUSPEND_WAIT_S = 10.0  # how long the watcher waits for TrySuspendAsync's answer
_lock = threading.Lock()
_said: set[str] = set()  # the one-time lines already logged
_hooked: set[int] = set()  # id() of the controls that carry the NavigationCompleted handler


def _once(log, key: str, line: str) -> None:
    with _lock:
        if key in _said:
            return
        _said.add(key)
    try:
        log(line)
    except Exception as exc:
        warn("app", exc, "page rest log", once="webview-rest-log")


def _fault(log, key: str, what: str, exc: BaseException) -> None:
    """A failed call: one line per kind in the engine log (`log`, app._App._nav_log), the place a frozen app's faults
    can be read (its windowed exe has no stdout, so `warn` alone reaches no file); without a log, `warn` once."""
    if log is None:
        warn("app", exc, what, once=f"webview-{key}")
        return
    _once(log, f"fault-{key}", f"app: page rest: {what} failed ({type(exc).__name__}: {message(exc)})")


def _level(name: str):
    from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel
    return getattr(CoreWebView2MemoryUsageTargetLevel, name)


def _hidden(view, log) -> bool:
    try:
        return not bool(view.Visible)
    except Exception as exc:
        _fault(log, "visible", "visibility read", exc)
        return False


def _watch(task, log) -> None:
    """Wait off the form's thread for TrySuspendAsync (its message loop completes the task); a refusal or a fault is
    logged once."""
    def wait():
        try:
            if not task.Wait(round(SUSPEND_WAIT_S * 1000)):
                _once(log, "slow", f"app: page suspend gave no answer in {SUSPEND_WAIT_S:g} s")
            elif not bool(task.Result):
                _once(log, "refused", "app: page suspend refused by WebView2 (low memory target kept)")
            else:
                _once(log, "ok", "app: page rests in the tray (low memory target, suspended)")
        except Exception as exc:
            _fault(log, "answer", "suspend answer", exc)

    try:
        threading.Thread(target=wait, name="backpost-page-rest", daemon=True).start()
    except Exception as exc:
        _fault(log, "thread", "suspend watcher", exc)


def _apply_rest(view, log) -> None:
    core = view.CoreWebView2
    if core is None or not _hidden(view, log):
        return
    try:
        core.MemoryUsageTargetLevel = _level("Low")
    except Exception as exc:
        _fault(log, "low", "low memory target", exc)
    try:
        if not bool(core.IsSuspended):
            _watch(core.TrySuspendAsync(), log)
    except Exception as exc:
        _fault(log, "suspend", "suspend", exc)


def _hook_loads(view, log) -> None:
    """One NavigationCompleted handler per control: a page that finishes loading (or reloads) while the window is
    hidden rests then. Before WebView2 is up the hookup waits for its initialisation."""
    key = id(view)
    with _lock:
        if key in _hooked:
            return
        _hooked.add(key)

    def completed(sender=None, args=None):
        try:
            _apply_rest(view, log)
        except Exception as exc:
            _fault(log, "load", "rest after a load", exc)

    def attach(sender=None, args=None):
        try:
            core = view.CoreWebView2
            if core is not None:
                core.NavigationCompleted += completed
        except Exception as exc:
            _fault(log, "attach", "load hookup", exc)

    if view.CoreWebView2 is not None:
        attach()
    else:
        view.CoreWebView2InitializationCompleted += attach


def rest(view, log) -> None:
    """The hidden window's page: low memory target and suspended. Call on the form's thread after the control went
    invisible (view.Visible False). Never raises."""
    try:
        _hook_loads(view, log)
        _apply_rest(view, log)
    except Exception as exc:
        _fault(log, "rest", "rest", exc)


def wake(view, log=None) -> None:
    """The page before the form shows: Resume() when suspended, then the Normal target. On the form's thread. Never
    raises; a control that is not up yet has nothing to wake. The two calls fail apart: a failed Resume() still sets
    the Normal target (WebView2 resumes a suspended page itself when the control shows, but a Low target stays)."""
    try:
        core = view.CoreWebView2
    except Exception as exc:
        _fault(log, "wake", "wake", exc)
        return
    if core is None:
        return
    try:
        if bool(core.IsSuspended):
            core.Resume()
    except Exception as exc:
        _fault(log, "resume", "resume", exc)
    try:
        core.MemoryUsageTargetLevel = _level("Normal")
    except Exception as exc:
        _fault(log, "normal", "normal memory target", exc)
