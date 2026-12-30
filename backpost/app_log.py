"""The app's log: its lines, the lines of a start that has no engine log yet, and the folder that they go to."""
from __future__ import annotations

import collections
import threading
from pathlib import Path

from backpost import frozen, logutil, timeutil
from backpost.frozen import REPO
from backpost.logutil import warn


def _default_data_dir() -> str:
    """Config's default data_dir (frozen.default_root(), read at call time)."""
    return str(frozen.default_root(REPO))


def _data_dir(root=None) -> Path:
    from backpost import config
    root = frozen.data_root(REPO) if root is None else Path(root)
    try:
        return Path(config.load(root / "config.yaml").data_dir or _default_data_dir())
    except Exception:  # silent: the engine reports a config error itself (exit 2)
        return Path(_default_data_dir())


def _logs_dir(root) -> Path:
    """The engine log folder for data root `root`: <data_dir>\\logs; under playback <root>\\logs."""
    from backpost import playback
    return Path(root) / "logs" if playback.active() else _data_dir(root) / "logs"


def _say(text: str) -> None:
    logutil.emit(text)


def _log_exc(where: str, exc: BaseException) -> None:
    """The exception class and text go to the log only, never to the player.
    One warning format everywhere (logutil.warn; it never raises)."""
    warn("app", exc, where)


def _app_log(sup, text: str) -> None:
    """One line in the app log (the supervisor's), else on stdout (a test's stand-in supervisor has no log)."""
    log = getattr(sup, "_log", None)
    (log if callable(log) else _say)(text)


class _LogBuffer:
    """Buffers logutil lines emitted during app startup until Supervisor._log is ready.
    Bounded to max_lines; when full, drops the oldest lines and prepends one counted line on flush.
    On the normal path (hand_off) lines keep the flush stamp of Supervisor._log; only the early-exit
    flush (drain) keeps the write stamp."""

    def __init__(self, max_lines: int = 200) -> None:
        self._lock = threading.Lock()
        self._max_lines = max(1, int(max_lines))
        self._lines: collections.deque[tuple[str, str]] | None = collections.deque()
        self._dropped = 0
        self._target = None

    def write(self, text: str) -> None:
        with self._lock:
            if self._lines is not None:
                if len(self._lines) >= self._max_lines:
                    self._lines.popleft()
                    self._dropped += 1
                self._lines.append((timeutil.now_iso(), text))
                return
            target = self._target
        if target is not None:
            target(text)

    def active(self) -> bool:
        with self._lock:
            return self._lines is not None

    def _take_batch_locked(self) -> list[tuple[str, str]]:
        batch: list[tuple[str, str]] = []
        if self._dropped:
            batch.append((timeutil.now_iso(),
                          f"app: startup log buffer full; dropped {self._dropped} older line(s)"))
            self._dropped = 0
        if self._lines:
            batch.extend(self._lines)
            self._lines.clear()
        return batch

    def drain(self) -> list[tuple[str, str]]:
        with self._lock:
            if self._lines is None:
                return []
            batch = self._take_batch_locked()
            self._lines = None
            return batch

    def hand_off(self, target) -> None:
        while True:
            with self._lock:
                if self._lines is None:
                    return
                batch = self._take_batch_locked()
                if not batch:
                    self._lines = None
                    self._target = target
                    logutil.set_sink(target)
                    return
            for _stamp, line in batch:
                target(line)


def _flush_early_log(early_log: _LogBuffer, root: Path | None) -> None:
    """Flush buffered startup lines to the engine log file on an early exit before Supervisor is ready."""
    entries = early_log.drain()
    if not entries:
        return
    try:
        from backpost.app_engine import LOG_CAP_BYTES, LOG_CAP_LINE
        log_dir = _logs_dir(frozen.data_root(REPO) if root is None else root)
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"engine-{entries[0][0][:10].replace('-', '')}.txt"
        if path.is_file() and path.stat().st_size >= LOG_CAP_BYTES:
            with open(path, "rb") as fh:
                fh.seek(max(0, path.stat().st_size - len(LOG_CAP_LINE) - 2))
                capped = fh.read().rstrip(b"\r\n").endswith(LOG_CAP_LINE.encode("utf-8"))
            if not capped:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(f"{entries[0][0]} {LOG_CAP_LINE}\n")
            return
        with open(path, "a", encoding="utf-8") as fh:
            for stamp, line in entries:
                fh.write(f"{stamp} {line}\n")
    except Exception as exc:
        warn("app", exc, "early log flush")


def log_before_run(line: str) -> None:
    """One line in the engine log for a start that ends before run() (no WebView2): that start has no log yet."""
    early_log = _LogBuffer(1)
    early_log.write(line)
    _flush_early_log(early_log, None)
