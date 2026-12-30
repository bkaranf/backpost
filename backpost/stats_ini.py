"""The Setup "Turn on" button. Writes PacketSendRate, and WebPort when the file has no port, into the per-user
TAStatsAPI.ini (<Documents>/My Games/Rocket League/TAGame/Config) while Rocket League is closed, keeps a byte copy of
the old file (TAStatsAPI.ini.backpost-bak; the first copy wins, it is never overwritten) and undoes the change on
request.

The game install's DefaultStatsAPI.ini is never written. Every write goes through a flushed temp file in the same
folder and a replace. A small record in the state folder (stats-ini.json) says whether the app made the file and the
SHA-256 of the bytes it wrote, so the restore (Settings, Help, "Restore") removes an app-made file or puts the copy back
only while nobody changed the file since."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import winreg
from pathlib import Path

from backpost import app_settings, brand, frozen, fsutil, paths
from backpost.logutil import warn

SECTION = app_settings.STATS_SECTION
BAK_SUFFIX = ".backpost-bak"
STATE_NAME = "stats-ini.json"
CLOSE_FIRST = "Close Rocket League first."
CHANGED = "The file changed since; nothing restored."
WRITE_FAILED = "Couldn't write your Rocket League settings file. Nothing changed."
READ_ONLY = "Your Rocket League settings file is read-only. Nothing changed."
FOLDER_PROTECTED = "Windows blocked the write. Allow Backpost in Controlled folder access."
# Controlled folder access: the switch of Windows Security, of a group policy and of a managed PC. 1 blocks a write;
# 2 only logs it
_FOLDER_ACCESS_VALUE = "EnableControlledFolderAccess"
_FOLDER_ACCESS_KEYS = (
    r"SOFTWARE\Microsoft\Windows Defender\Windows Defender Exploit Guard\Controlled Folder Access",
    r"SOFTWARE\Policies\Microsoft\Windows Defender\Windows Defender Exploit Guard\Controlled Folder Access",
    r"SOFTWARE\Policies\Microsoft\Windows Defender\Policy Manager")

_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
_BOMS = ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"), (b"\xef\xbb\xbf", "utf-8"))


def user_ini(documents) -> Path:
    return Path(documents) / paths.TAGAME_SUBDIR / app_settings.STATS_USER_INI


def backup_path(ini) -> Path:
    ini = Path(ini)
    return ini.with_name(ini.name + BAK_SUFFIX)


def _state_path() -> Path:
    return frozen.state_dir() / STATE_NAME


def rl_running_now() -> bool:
    """A fresh process check (no cached answer): True while RocketLeague.exe runs, and also when the process list
    cannot be read (unknown is not closed)."""
    from backpost import opener
    try:
        return bool(opener.rl_running_strict())
    except Exception as exc:
        warn("stats_ini", exc, "Rocket League running check")
        return True


def _read_state() -> dict:
    path = _state_path()
    if not path.is_file():  # no record: no app-made file
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # a broken record counts as no app-made file
        warn("stats_ini", exc, "state record unreadable, read as no app-made file", once="stats-ini-state")
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(data: dict) -> None:
    fsutil.publish_text(_state_path(), json.dumps(data, sort_keys=True))


def _clear_state() -> None:
    _state_path().unlink(missing_ok=True)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _publish_bytes(path: Path, data: bytes) -> None:
    """`data` as the whole of `path`: a flushed temp file in the same folder, then a replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = fsutil.temp_path(path)
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        fsutil.replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def decode(data: bytes) -> tuple[str, bytes, str]:
    """(text, bom, codec) of an ini file: UTF-16 LE/BE with a BOM, UTF-8 with or without one. A file that is none
    of these raises ValueError."""
    for bom, codec in _BOMS:
        if data.startswith(bom):
            return data[len(bom):].decode(codec), bom, codec
    return data.decode("utf-8"), b"", "utf-8"


def set_values(text: str, values: dict) -> str:
    """`text` with each key of `values` set under [SECTION]: every line keeps its own line end, every other line
    stays; a missing key is added after the section's last line, a missing section at the end of the file. New lines
    take the file's first line end (CRLF when it has none)."""
    lines = _LINE.findall(text)
    ends = re.search(r"\r\n|\r|\n", text)
    eol = ends.group(0) if ends else "\r\n"
    wanted = {k.lower(): (k, str(v)) for k, v in values.items()}
    seen: set[str] = set()
    current = None
    last = None  # index of the last non-blank line of the first [SECTION]
    in_first = False
    for i, raw in enumerate(lines):
        body = raw.rstrip("\r\n")
        end = raw[len(body):]
        line = body.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().lower()
            in_first = current == SECTION.lower() and last is None
            if in_first:
                last = i
            continue
        if current != SECTION.lower():
            continue
        if in_first and line:
            last = i
        if not line or line[0] in ";#" or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key.lower() in wanted:
            lead = body[:len(body) - len(body.lstrip())]
            lines[i] = f"{lead}{key}={wanted[key.lower()][1]}{end}"
            seen.add(key.lower())
    missing = [f"{name}={value}{eol}" for low, (name, value) in wanted.items() if low not in seen]
    if not missing:
        return "".join(lines)
    if last is None:
        if lines and not lines[-1].endswith(("\r", "\n")):
            lines[-1] += eol
        if lines and lines[-1].strip():
            lines.append(eol)
        lines += [f"[{SECTION}]{eol}"] + missing
        return "".join(lines)
    if not lines[last].endswith(("\r", "\n")):
        lines[last] += eol
    return "".join(lines[:last + 1] + missing + lines[last + 1:])


def _folder_access_blocks() -> bool:
    """True while Windows' Controlled folder access is on. Reads the registry only; a value that is missing or cannot
    be read counts as off, so the app never names a cause that it did not see."""
    for name in _FOLDER_ACCESS_KEYS:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, name) as key:
                if winreg.QueryValueEx(key, _FOLDER_ACCESS_VALUE)[0] in (1, "1"):
                    return True
        except OSError:  # silent: the key or the value is not there, or this user may not read it
            continue
    return False


def _write_refused(ini: Path, exc: OSError) -> str:
    """The sentence for a write that failed: a cause that the player can remove, when the app sees one."""
    try:
        if ini.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            return READ_ONLY
    except OSError:  # silent: no file yet, so it is not read-only
        pass
    # Windows answers a write that it blocks in a protected folder with "access denied" or with "file not found"
    if isinstance(exc, (PermissionError, FileNotFoundError)) and _folder_access_blocks():
        return FOLDER_PROTECTED
    return WRITE_FAILED


def _drop_copy(bak: Path) -> None:
    try:
        bak.unlink(missing_ok=True)
    except OSError as exc:
        warn("stats_ini", exc, "stats api ini copy not removed")


def enable(documents, port, rate=app_settings.STATS_FAST_RATE, running=None) -> dict:
    """Turn the Stats API on: PacketSendRate=rate under [SECTION] of the per-user file, and WebPort=port only when the
    file has no port of its own: another live-stats tool can listen on that one, and Backpost follows it.
    {ok, text, result}; result is "written" or "refused". `running`: the process check (None: rl_running_now)."""
    def refused(text):
        return {"ok": False, "text": text, "result": "refused"}

    running = running or rl_running_now
    if running():
        return refused(CLOSE_FIRST)
    ini = user_ini(documents)
    bak = backup_path(ini)
    state = _read_state()
    try:
        old = ini.read_bytes() if fsutil.is_file(ini) else None
    except OSError as exc:
        warn("stats_ini", exc, "stats api ini read")
        return refused("Couldn't read your Rocket League settings file. Nothing changed.")
    if old is None:
        text, bom, codec = "", b"", "utf-8"
    else:
        try:
            text, bom, codec = decode(old)
        except ValueError as exc:
            warn("stats_ini", exc, "stats api ini decode")
            return refused("Your Rocket League settings file is not plain text. Nothing changed.")
    values = {"PacketSendRate": int(rate)}
    if app_settings.web_port(app_settings.ini_text_values(text, SECTION)) is None:
        values["WebPort"] = int(port)
    new = bom + set_values(text, values).encode(codec)
    # the app's own file from an earlier press stays app-made (no copy of it is kept)
    ours = (old is not None and state.get("created") is True and state.get("ini") == str(ini)
            and state.get("sha256") == _sha(old))
    created = old is None or ours
    copied = False
    try:
        if old is not None and not ours and not fsutil.exists(bak):
            fsutil.publish_copy(ini, bak)
            copied = True
            if bak.read_bytes() != old:
                bak.unlink(missing_ok=True)
                return refused("Couldn't keep a copy of your Rocket League settings file. Nothing changed.")
        # A copy that stays with nothing changed would be older than the player's next edit: both ways out drop it
        if running():  # checked again right before the write
            if copied:
                _drop_copy(bak)
            return refused(CLOSE_FIRST)
        _publish_bytes(ini, new)
    except OSError as exc:
        warn("stats_ini", exc, "stats api ini write")
        if copied:
            _drop_copy(bak)
        return refused(_write_refused(ini, exc))
    try:
        _write_state({"created": created, "sha256": _sha(new), "ini": str(ini)})
    except OSError as exc:  # The file is written, so live stats are on: the answer below stays true
        warn("stats_ini", exc, "stats api ini record")
    return {"ok": True, "text": "Done. Rocket League sends live stats the next time it starts.", "result": "written"}


def _changed_since(ini: Path, saved: bytes, state: dict) -> bool:
    """True when the file at `ini` can hold more than the app's own change of the copy `saved`, so the copy would drop
    an edit. The record of the last write must name this file and these bytes: with no record, a broken one or one of
    another file, nothing says who set the two keys. Each line except the two keys must also be as in the copy: a
    second "Turn on" after an edit makes a record that fits a file with that edit in it."""
    if not fsutil.is_file(ini):
        return False
    data = ini.read_bytes()
    if data == saved:
        return False
    if state.get("ini") != str(ini) or state.get("sha256") != _sha(data):
        return True
    same = {"PacketSendRate": 0, "WebPort": 0}
    try:
        return set_values(decode(data)[0], same) != set_values(decode(saved)[0], same)
    except ValueError:  # silent: not plain text any more, so not what the app wrote
        return True


def undo(documents, running=None) -> dict:
    """Put the file back as it was: the .backpost-bak copy back over the ini, or an app-made ini removed, each only
    while nobody changed the file since. {ok, text, result}; result is "restored" or "refused". `running` as in
    enable."""
    def refused(text):
        return {"ok": False, "text": text, "result": "refused"}

    running = running or rl_running_now
    if running():
        return refused(CLOSE_FIRST)
    ini = user_ini(documents)
    bak = backup_path(ini)
    state = _read_state()
    try:
        if fsutil.is_file(bak):
            saved = bak.read_bytes()
            if _changed_since(ini, saved, state):
                return refused(CHANGED)
            _publish_bytes(ini, saved)
            if ini.read_bytes() != saved:
                return refused("Couldn't put your earlier settings file back.")
            bak.unlink()
            _clear_state()
            return {"ok": True, "text": "Restored. The original live-stats file is back.", "result": "restored"}
        if state.get("created") is True and state.get("ini") == str(ini):
            if not fsutil.is_file(ini):
                _clear_state()
                return {"ok": True, "text": "Restored.", "result": "restored"}
            if _sha(ini.read_bytes()) != state.get("sha256"):
                return refused(CHANGED)
            ini.unlink()
            _clear_state()
            return {"ok": True, "text": f"Restored. The file {brand.NAME} made is gone.", "result": "restored"}
    except OSError as exc:
        warn("stats_ini", exc, "stats api ini undo")
        return refused("Couldn't restore the file. Close Rocket League and try again.")
    return refused("Nothing to restore.")


def can_undo(documents) -> bool:
    """A copy to put back, or an app-made file still in place."""
    ini = user_ini(documents)
    if backup_path(ini).is_file():
        return True
    state = _read_state()
    return state.get("created") is True and state.get("ini") == str(ini) and ini.is_file()
