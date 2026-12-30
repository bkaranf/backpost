"""One warning line for every handler that swallows an exception, plus the bounded fault tally.

`print` stays the sink (the engine's drain stamps and files stdout); the line is lowercase `warning`, one line, and
sanitised so `playback._error_line` can never match it (no traceback, no error markers).

A fault is never dropped without a trace. `Tally` counts every occurrence of a fault kind (exception type + the
place it was caught + the place it was raised), with a cap on the number of kinds kept. `trace_lines` gives the full
traceback as sanitised, prefixed lines (`<head>| <text>`): the engine log holds the traceback, but no line starts
with a status prefix that `app_engine._apply_line` reads, and no line carries a `playback.ERROR_MARKERS` marker or the
`live: ... error ...` pattern, so a traceback never changes the app's state or the headless gate's verdict on its own.
Repeats of a `once` warning are counted and logged at the 10th, 100th, 1000th, ... occurrence (`MILESTONE`).
"""
from __future__ import annotations

from collections.abc import Callable
import os
import sys
import threading
import traceback

_MAX_TEXT = 300
_MAX_TRACE_LINE = 400  # one traceback line, after the prefix
_MAX_TRACE_LINES = 60  # a longer traceback keeps its head and tail with a cut note between
MAX_KINDS = 256  # fault kinds kept per tally; later new kinds share OTHER_KIND
OTHER_KIND = "(other kinds)"
# marker -> harmless spelling; applied to the whole line until nothing changes (playback.ERROR_MARKERS and the
# `live: ... error ...` rule)
_SANITISE = (("\r", " "), ("\n", " "), ("Traceback", "traceback"), ("ERROR ", "error "), (" error ", " err "),
             ("report failed", "report-failed"))
_seen: dict[str, int] = {}  # once key -> occurrences
_once_logged: dict[str, int] = {}  # once key -> the occurrence count of its last printed line
_once_latest: dict[str, str] = {}  # once key -> the latest warning line (for the counted lines)
_lock = threading.Lock()
_sink: Callable[[str], object] | None = None


def _clean(line: str) -> str:
    while True:
        before = line
        for old, new in _SANITISE:
            line = line.replace(old, new)
        if line == before:
            return line


def milestone(count: int) -> bool:
    """True at the 10th, 100th, 1000th, ... occurrence: the bounded rate of the counted repeat lines."""
    if count < 10:
        return False
    while count % 10 == 0:
        count //= 10
    return count == 1


def message(exc: BaseException) -> str:
    """The exception text on one line, cut to _MAX_TEXT; "?" when its __str__ fails."""
    try:
        text = str(exc)
    except Exception:  # silent: an exception whose __str__ fails still gets its type logged
        text = "?"
    return text.replace("\r", " ").replace("\n", " ")[:_MAX_TEXT]


def without_path(exc: BaseException) -> BaseException:
    """`exc` for a line that must not name a folder of the player, because the diagnostics zip holds the log: an OSError
    keeps its type and reason and loses its file."""
    return OSError(exc.errno, exc.strerror) if isinstance(exc, OSError) and exc.strerror else exc


def _site(tb) -> str:
    code = tb.tb_frame.f_code
    return f"{os.path.basename(code.co_filename)}:{tb.tb_lineno}"


def sites(exc: BaseException) -> tuple[str, str]:
    """(caught at, raised at) as `file.py:line`; ("", "") for an exception that was never raised."""
    tb = exc.__traceback__
    if tb is None:
        return "", ""
    caught = _site(tb)
    while tb.tb_next is not None:
        tb = tb.tb_next
    return caught, _site(tb)


def kind(where: str, exc: BaseException) -> str:
    """The fault kind: where + exception type + catch site + raise site (a never-raised exception: where + type)."""
    caught, raised = sites(exc)
    return f"{where}|{type(exc).__name__}|{caught}|{raised}"


def trace_lines(exc: BaseException, head: str) -> list[str]:
    """The full traceback of `exc` as sanitised lines `<head>| <text>` (bounded count and width)."""
    chunks = traceback.format_exception(type(exc), exc, exc.__traceback__)  # a failing __str__ prints a note
    flat = [part for chunk in chunks for part in chunk.rstrip("\n").split("\n")]
    if len(flat) > _MAX_TRACE_LINES:
        keep_tail = _MAX_TRACE_LINES - 11
        flat = flat[:10] + [f"... {len(flat) - 10 - keep_tail} lines cut ..."] + flat[-keep_tail:]
    return [_clean(f"{head}| {part.rstrip()[:_MAX_TRACE_LINE]}") for part in flat]


class Tally:
    """Counts of fault kinds with a cap: `note` returns the new count of the kind (1 = first occurrence). When
    MAX_KINDS kinds are kept, a new kind is counted under OTHER_KIND. `pending` returns the kinds with occurrences
    after their last printed line and marks them printed (the session-close and shutdown totals)."""

    def __init__(self, max_kinds: int = MAX_KINDS):
        self.max_kinds = max_kinds
        self._lock = threading.Lock()
        self._kinds: dict[str, list] = {}  # key -> [count, last printed count, latest message, label]

    def note(self, key: str, latest: str, label: str = "") -> tuple[str, int]:
        """Count one occurrence; returns (the key it was counted under, its new count)."""
        with self._lock:
            if key not in self._kinds and len(self._kinds) >= self.max_kinds:
                key = OTHER_KIND
            entry = self._kinds.setdefault(key, [0, 0, "", label])
            entry[0] += 1
            entry[2] = latest
            if entry[0] == 1 or milestone(entry[0]):
                entry[1] = entry[0]
            return key, entry[0]

    def pending(self) -> list[tuple[str, int, str, str]]:
        """(key, count, latest message, label) of every kind with unprinted occurrences; marks them printed."""
        out = []
        with self._lock:
            for key, entry in self._kinds.items():
                if entry[0] > entry[1]:
                    out.append((key, entry[0], entry[2], entry[3]))
                    entry[1] = entry[0]
        return out

    def count(self, key: str) -> int:
        with self._lock:
            entry = self._kinds.get(key)
            return entry[0] if entry else 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._kinds)


def line(where: str, exc: BaseException, what: str = "") -> str:
    """The warning line `warn` prints (no newline)."""
    text = message(exc)
    head = f"{where}: warning {what}: " if what else f"{where}: warning "
    return _clean(f"{head}{type(exc).__name__}: {text}")


def set_sink(fn: Callable[[str], object] | None) -> None:
    """Register an optional extra sink called by `emit` after printing, or None to clear it."""
    global _sink
    with _lock:
        _sink = fn


def get_sink() -> Callable[[str], object] | None:
    """Return the currently registered sink, or None."""
    with _lock:
        return _sink


def emit(text: str) -> None:
    """Print one log line; a closed or unencodable stdout is ignored. Forward to the sink when set."""
    try:
        print(text, flush=True)
    except (OSError, ValueError):  # silent: a closed or unencodable stdout must never break the caller's fallback
        pass
    with _lock:
        sink = _sink
    if sink is not None:
        try:
            sink(text)
        except Exception as exc:
            msg = line("logutil", exc, "log sink")
            err = sys.__stderr__
            if err is not None:
                try:
                    err.write(msg + "\n")
                    err.flush()
                except (OSError, ValueError):  # silent: closed or unencodable stderr; sink error already formatted
                    pass


def warn(where: str, exc: BaseException, what: str = "", *, once: str | None = None) -> None:
    """Print one warning line for a swallowed exception. A `once` key prints its first occurrence per process; later
    occurrences are counted and one line gives the count and the latest text at the 10th, 100th, 1000th, ..."""
    text = line(where, exc, what)
    if once is not None:
        with _lock:
            if once not in _seen and len(_seen) >= MAX_KINDS:
                once = OTHER_KIND
            count = _seen.get(once, 0) + 1
            _seen[once] = count
            _once_latest[once] = text
            due = count == 1 or milestone(count)
            if due:
                _once_logged[once] = count
        if count > 1:
            if due:
                emit(_clean(f"{text} (repeat count {count}, key {once})"))
            return
    emit(text)


def warn_totals() -> None:
    """One line per `once` key with occurrences after its last printed line: the count and the latest text."""
    with _lock:
        rows = [(key, count, _once_latest.get(key, "")) for key, count in _seen.items()
                if count > _once_logged.get(key, count)]
        for key, count, _ in rows:
            _once_logged[key] = count
    for key, count, text in rows:
        emit(_clean(f"{text} (total count {count}, key {key})"))


def reset() -> None:
    """Clear the `once` registry (tests)."""
    with _lock:
        _seen.clear()
        _once_logged.clear()
        _once_latest.clear()
