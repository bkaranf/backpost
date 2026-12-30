"""system.txt of the diagnostics zip: the facts of the PC and of this copy of Backpost that a bug report needs.

Reads only, on this PC only. A fact that can't be read gives its reason in the same line and never stops the others.
The caller redacts the text (diagnostics.Redactor): the small state files can name a folder.
"""
from __future__ import annotations

import locale
import re
import shutil
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

from backpost import app_settings, display_scale, live, stats_ini, webview_check
from backpost.logutil import warn

STATE_FILES = (app_settings.ON_OFF_FILE, app_settings.STARTUP_CHOICE_FILE, stats_ini.STATE_NAME)
STATE_FILE_CAP = 2048  # bytes shown of one state file; the app writes under 400
PORTABLE_MARKER = ".portable"  # Velopack puts it beside Update.exe, above the folder that holds the exe
_JSON_CHAR = re.compile(r"(?<!\\)\\u([0-9a-fA-F]{4})")
_WINDOWS_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"


def app_copy(exe=None, frozen=None) -> str:
    """How this copy came to the PC: the Setup, the Portable zip or the source tree."""
    if not (getattr(sys, "frozen", False) if frozen is None else frozen):
        return "source"
    return "Portable" if (Path(exe or sys.executable).parent.parent / PORTABLE_MARKER).is_file() else "Setup"


def windows() -> str:
    """"10.0.26100.2314 (24H2)": the version, the build with its update number, and the name of the release."""
    import winreg
    version = sys.getwindowsversion()
    text = f"{version.major}.{version.minor}.{version.build}"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WINDOWS_KEY) as key:
        for value, form in (("UBR", ".{}"), ("DisplayVersion", " ({})")):
            try:
                text += form.format(winreg.QueryValueEx(key, value)[0])
            except FileNotFoundError:  # silent: an older Windows has no such value
                pass
    return text


def language() -> str:
    """The display language and the region format, which give the app's dates and numbers their form."""
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32")
    region = ctypes.create_unicode_buffer(85)  # LOCALE_NAME_MAX_LENGTH
    kernel32.GetUserDefaultLocaleName(region, len(region))
    code = kernel32.GetUserDefaultUILanguage() & 0xFFFF
    shown = locale.windows_locale.get(code, f"0x{code:04x}").replace("_", "-")
    return f"{shown}, region {region.value or 'unknown'}"


def screens() -> str:
    return "; ".join(f"{w} x {h}" + (f" at {round(dpi * 100 / 96)}%" if dpi else " at an unknown scale")
                     + (" (main)" if primary else "") for w, h, dpi, primary in display_scale.screens())


def _size(count: int) -> str:
    return f"{count / 1024 ** 3:.1f} GB" if count >= 1024 ** 3 else f"{count / 1024 ** 2:.1f} MB"


def free_disk(folder) -> str:
    usage = shutil.disk_usage(folder)
    return f"{_size(usage.free)} free of {_size(usage.total)} on the drive of the data folder"


def database(path) -> str:
    """The size of the file and of its -wal, and the schema version beside the one this build writes."""
    from backpost import db
    path = Path(path)
    if not path.is_file():
        return "none"
    text = _size(path.stat().st_size)
    wal = path.with_name(path.name + "-wal")
    if wal.is_file():
        text += f" and {_size(wal.stat().st_size)} in its -wal file"
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        version = db.schema_version(con)
    except sqlite3.Error as exc:
        return f"{text}, schema unreadable ({type(exc).__name__}: {exc})"
    finally:
        con.close()
    return f"{text}, schema {version} (this build writes {db.SCHEMA_VERSION})"


def state_file(path) -> str:
    """The text of a small state file in one line. JSON writes a letter outside ASCII as an escape: the letter comes
    back, so the Redactor knows the user name or the folder that holds it."""
    path = Path(path)
    if not path.is_file():
        return "none"
    with open(path, "rb") as fh:
        data = fh.read(STATE_FILE_CAP + 1)
    text = " ".join(data[:STATE_FILE_CAP].decode("utf-8", errors="replace").split())
    text = _JSON_CHAR.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # an emoji is a pair of escapes
    return text + (" (cut)" if len(data) > STATE_FILE_CAP else "") if text else "empty"


def text(*, state_dir, data_dir, db_path) -> str:
    """The lines of system.txt."""
    facts: list[tuple[str, Callable[[], str]]] = [
        ("Backpost copy", app_copy), ("Runtime", live.runtime_version), ("Windows", windows), ("Language", language),
        ("Screens", screens),
        ("WebView2", lambda: webview_check.webview2_version() or "not installed"),
        ("Disk", lambda: free_disk(data_dir)), ("Database", lambda: database(db_path)),
        *((name, lambda name=name: state_file(Path(state_dir) / name)) for name in STATE_FILES)]
    lines = []
    for label, read in facts:
        try:
            lines.append(f"{label}: {read()}")
        except Exception as exc:  # one broken fact never costs the player the zip
            warn("diagnostics", exc, f"system fact {label}", once=f"diagnostics-fact-{label}")
            lines.append(f"{label}: not read ({type(exc).__name__}: {exc})")
    return "\n".join(lines) + "\n"
