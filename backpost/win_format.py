"""The user's Windows time and date form. Two facts from the Windows short time and short date pictures
(GetLocaleInfoEx, LOCALE_NAME_USER_DEFAULT): a 12-hour clock ('h:mm tt' holds an 'h'), and the month before the day
('M/d/yyyy'; a year-first picture such as 'yyyy-MM-dd' also has the month first). The words stay English whatever the
PC's language ("Sat", "Nov", "AM"); only the clock and the order follow Windows.

The form is read at app start and each time the window opens (app.py), and by the engine process at its start and for
each overlay sheet (debrief.py). Off Windows, or when the read fails (logged): today's form, 24-hour and day first.
The seam BACKPOST_TIME_FORM ("12" or "24", then "mdy" or "dmy": "12 mdy") sets the form without reading Windows; every
test runs with "24 dmy" (tests/conftest.py), so no test depends on this PC's setting."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass

from backpost.logutil import warn

SEAM = "BACKPOST_TIME_FORM"
FIELD = "time_form"  # The one answer field the pages read the form from (ui/src/format.ts setTimeForm)
LOCALE_SSHORTDATE = 0x1F  # winnls.h
LOCALE_SSHORTTIME = 0x79  # winnls.h


@dataclass(frozen=True)
class Form:
    hour12: bool = False
    month_first: bool = False

    def payload(self) -> dict:
        return {"hour12": self.hour12, "month_first": self.month_first}


DEFAULT = Form()
_lock = threading.Lock()
_current: Form | None = None


def _unquoted(picture: str) -> str:
    """The picture without its quoted literals ("h 'h' mm" -> "h  mm")."""
    out, quoted = [], False
    for ch in picture:
        if ch == "'":
            quoted = not quoted
        elif not quoted:
            out.append(ch)
    return "".join(out)


def from_pictures(time_picture: str, date_picture: str) -> Form:
    """The form of a Windows short time picture and short date picture."""
    clock = _unquoted(time_picture or "")
    day = _unquoted(date_picture or "")
    hour12 = "h" in clock and "H" not in clock
    m, d = day.find("M"), day.find("d")
    month_first = m >= 0 and (d < 0 or m < d)
    return Form(hour12=hour12, month_first=month_first)


def _from_seam(text: str) -> Form:
    words = text.lower().split()
    if not words or words[0] not in ("12", "24") or (len(words) > 1 and words[1] not in ("mdy", "dmy")):
        raise ValueError(f"{SEAM} is not '12|24 mdy|dmy': {text!r}")
    return Form(hour12=words[0] == "12", month_first=len(words) > 1 and words[1] == "mdy")


def _windows_pictures() -> tuple[str, str]:
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # own instance: argtypes stay local
    get = kernel.GetLocaleInfoEx
    get.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_int]
    get.restype = ctypes.c_int
    out = []
    for kind in (LOCALE_SSHORTTIME, LOCALE_SSHORTDATE):
        buf = ctypes.create_unicode_buffer(128)
        if not get(None, kind, buf, len(buf)):  # None: LOCALE_NAME_USER_DEFAULT
            raise OSError(ctypes.get_last_error(), f"GetLocaleInfoEx {kind:#x} failed")
        out.append(buf.value)
    return out[0], out[1]


def read(reader=None) -> Form:
    """The form now: the seam when set, else Windows (`reader` () -> (time picture, date picture) for a test);
    off Windows or on a failed read, DEFAULT (the failure is logged)."""
    seam = os.environ.get(SEAM)
    try:
        if seam:
            return _from_seam(seam)
        if reader is None:
            if os.name != "nt":
                return DEFAULT
            reader = _windows_pictures
        return from_pictures(*reader())
    except Exception as exc:
        warn("win_format", exc, "Windows time format read", once="win-format-read")
        return DEFAULT


def refresh(reader=None) -> Form:
    """Read the form again and keep it (app start, the window opens, an overlay sheet)."""
    global _current
    form = read(reader)
    with _lock:
        _current = form
    return form


def current() -> Form:
    """The kept form; read once when nothing was read yet."""
    with _lock:
        form = _current
    return form if form is not None else refresh()


def stamp(answer):
    """The answer with the form field the pages read (FIELD); an answer that is not a dict is returned as is."""
    return {**answer, FIELD: current().payload()} if isinstance(answer, dict) else answer
