"""Settings page back end: the owner-facing form over config.yaml,
the validated save path (temp file + config.load + .bak + os.replace) and the four read-only setup checks.
Nothing here edits the game's settings; secrets never leave this module."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from backpost import brand
from backpost import config, fsutil, paths
from backpost.logutil import warn

# `toast` left the form with its switch (config.yaml keeps the key)
# coach_voice left the form (an old key in config.yaml is ignored and never written)
# The `live` key left with its row (live match stats stay on; config.RETIRED_TO_DEFAULT)
FORM_KEYS = ("player_ids", "demos_dir", "overlay", "backup_dir", "backup")  # No overlay_style / position
SECRET_KEYS = ("ballchasing_token",)  # Never a form key; secrets.migrate moves the line out of config.yaml
# The setup checks in order; the replay source is the last.
CHECK_NAMES = ("config", "stats_api", "replays", "replay_source")
CHECK_LABELS = {"config": "Your settings", "stats_api": "Live match stats", "replays": "Replay folder",
                "replay_source": "Replay source", "rl_install": "Rocket League"}  # rl_install: Steam only
STATS_SECTION = "TAGame.MatchStatsExporter_TA"
STATS_USER_INI = Path("Config") / "TAStatsAPI.ini"            # under <Documents>/My Games/Rocket League/TAGame
STATS_DEFAULT_INI = Path("TAGame") / "Config" / "DefaultStatsAPI.ini"  # under the install folder
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_KEY_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)[ \t]*:(?=[ \t]|$)")
_PLAIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+/-]*")


@dataclass
class Check:
    name: str
    level: str  # ok | warning | problem | off | empty (nothing yet and nothing wrong, e.g. no replays yet)
    text: str
    title: str = ""  # A tooltip for the row (e.g. the ini path), never shown as row text
    fix: str = ""  # The one-click fix the row offers ("stats_api": Setup's "Turn on"), else empty
    undo: bool = False  # That fix can be put back (Settings, Help: the Restore row)


# ---------------------------------------------------------------- config text
def _split_value(rest: str) -> tuple[str, str]:
    """The text after `key:` as (value, comment); comment starts at the first ` #` outside quotes."""
    quote = None
    prev = ""  # last non-blank character outside quotes
    i = 0
    while i < len(rest):
        ch = rest[i]
        if quote == '"':
            if ch == "\\":
                i += 1
            elif ch == '"':
                quote = None
                prev = ch
        elif quote == "'":
            if ch == "'":
                if rest[i + 1:i + 2] == "'":
                    i += 1
                else:
                    quote = None
                    prev = ch
        elif ch in "'\"" and prev in ("", "[", "{", ",", ":"):
            quote = ch
        elif ch == "#" and (i == 0 or rest[i - 1] in " \t"):
            return rest[:i], rest[i:]
        elif ch not in " \t":
            prev = ch
        i += 1
    return rest, ""


def _roundtrips(out: str, value) -> bool:
    try:
        return yaml.safe_load(f"k: {out}\n") == {"k": value}
    except yaml.YAMLError:  # silent: parse probe: a value that does not round-trip
        return False


def _scalar(value) -> str:
    """YAML-safe text for one form value: plain when unambiguous, else single or double quoted."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(json.dumps(str(v), ensure_ascii=False) for v in value) + "]"
    s = str(value)
    if _PLAIN.fullmatch(s) and _roundtrips(s, s):
        return s
    single = "'" + s.replace("'", "''") + "'"
    if all(" " <= c != "\x7f" for c in s) and _roundtrips(single, s):
        return single
    return json.dumps(s, ensure_ascii=False)


def apply_form(text: str, form: dict) -> str:
    """`text` with each key of `form` set: only the value on the key's top-level line changes (its trailing
    comment, the line ending and the order are kept); a key not in the text is appended at the end."""
    lines = text.splitlines(True)
    newline = "\r\n" if "\r\n" in text else "\n"
    for key, value in form.items():
        val = _scalar(value)
        found = False
        out: list[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            body = line.rstrip("\r\n")
            ending = line[len(body):]
            m = _KEY_LINE.match(body)
            if not m or m.group(1) != key:
                out.append(line)
                i += 1
                continue
            found = True
            prefix = body[:m.end()]
            old_value, comment = _split_value(body[m.end():])
            head = f"{prefix} {val}"
            if comment:
                col = m.end() + len(old_value)
                head = head.ljust(col) if len(head) < col else head + "  "
            out.append(head + comment + ending)
            i += 1
            # the old value's continuation lines (block list, block scalar, wrapped scalar) go with it
            empty = not old_value.strip() or old_value.strip()[:1] in ("|", ">")
            while i < len(lines):
                nxt = lines[i].rstrip("\r\n")
                if nxt.strip() and (nxt[:1] in (" ", "\t") or (empty and nxt.startswith("-"))):
                    i += 1
                else:
                    break
        lines = out
        if not found:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += newline
            lines.append(f"{key}: {val}{newline}")
    return "".join(lines)


def strip_secret_lines(text: str) -> str:
    """`text` without the top-level line of every SECRET_KEYS key (and that value's continuation lines);
    every other line is kept byte for byte."""
    lines = text.splitlines(True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        body = lines[i].rstrip("\r\n")
        m = _KEY_LINE.match(body)
        if not m or m.group(1) not in SECRET_KEYS:
            out.append(lines[i])
            i += 1
            continue
        old_value = _split_value(body[m.end():])[0]
        i += 1
        empty = not old_value.strip() or old_value.strip()[:1] in ("|", ">")
        while i < len(lines):
            nxt = lines[i].rstrip("\r\n")
            if nxt.strip() and (nxt[:1] in (" ", "\t") or (empty and nxt.startswith("-"))):
                i += 1
            else:
                break
    return "".join(out)


def _secret_values(text: str) -> list[str]:
    found = set()
    for line in text.splitlines():
        m = _KEY_LINE.match(line)
        if m and m.group(1) in SECRET_KEYS:
            raw = _split_value(line[m.end():])[0].strip()
            inner = raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"" else raw
            if inner:
                found.update((raw, inner))
    return sorted(found, key=len, reverse=True)


def _redact(message: str, text: str) -> str:
    """A ConfigError (a YAML error quotes the offending line) never carries a secret value to the page."""
    for secret in _secret_values(text):
        message = message.replace(secret, "***")
    return message


# No Settings row names a config key any more (Your accounts and Replay folder left), so a problem line
# names the key as the settings text holds it, which is where the player fixes it (Fix settings, Help's Open)
_PATH_PREFIX = re.compile(r"^.*?\.ya?ml(?::\s*|\s+)")
_YAML_LINE = re.compile(r"\bline (\d+)")
_CONFIG_DEV_NOTE = re.compile(r"\s*\((?:see [^)]*|TAStatsAPI\.ini WebPort)\)")


def config_problem(message: str) -> str:
    """A ConfigError line (console words, `<path>: ...`) in player words: no file name or path.
    Secrets are redacted by the caller (_redact) first."""
    rest = _PATH_PREFIX.sub("", message.strip(), count=1).strip()
    if rest.startswith("not found"):
        return f"{brand.NAME} can't find its settings."
    if rest.startswith("is not valid YAML") or re.match(r"line \d+\b", rest):
        m = _YAML_LINE.search(rest)
        if m:
            return f"Line {m.group(1)} of your settings text has a typo. Check the colons and spaces."
        return "Your settings text has a typo."
    if rest.startswith("could not be read"):
        return "Your settings couldn't be read. Open them with Fix settings in Settings, then save them again."
    if rest.startswith("must be a mapping of keys"):
        return "Your settings text has a typo."
    rest = _CONFIG_DEV_NOTE.sub("", rest).strip()
    return rest if rest.endswith(".") else rest + "."


def io_problem(verb: str, exc: OSError) -> str:
    """An OSError in player words: "Couldn't <verb>" plus the OS reason when Windows gives one, never
    the path. io_problem("save your settings", exc) -> "Couldn't save your settings: Permission denied."."""
    reason = getattr(exc, "strerror", None)
    return f"Couldn't {verb}" + (f": {reason}" if reason else "") + "."


def read_text(config_path) -> str:
    """config.yaml as text, line endings as on disk."""
    return Path(config_path).read_bytes().decode("utf-8", errors="replace")


def form_values(config_path) -> dict:
    """The form keys from config.load (raises ConfigError); never a secret."""
    cfg = config.load(config_path)
    values = {key: getattr(cfg, key) for key in FORM_KEYS}
    values["player_ids"] = list(cfg.player_ids)
    values["demos_dir"] = cfg.demos_dir or ""
    values["backup_dir"] = cfg.backup_dir or ""  # Empty = the default OneDrive folder
    from backpost import backup  # The resolved state, so an install with copies and no key shows "on"
    values["backup"] = backup.enabled(cfg, Path(config_path).resolve().parent)
    return values


RESTORE_LINE = "config: restored config.yaml from config.yaml.bak (the file was damaged)"


def save_text(config_path, text: str) -> str | None:
    """Write `text` to config_path only when config.load accepts exactly these bytes: temp file in the same
    folder (flushed and fsynced), config.load(temp), copy the old file to <name>.bak (fsutil.publish_copy),
    replace. None when saved, else the error message (config.yaml, its .bak and the folder are left as they were)."""
    path = Path(config_path)
    data = text.encode("utf-8")
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    except OSError as exc:
        return io_problem("save your settings", exc)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())  # The bytes are on disk before they are validated and renamed
        try:
            config.load(tmp)
        except config.ConfigError as exc:
            return config_problem(_redact(str(exc).replace(str(tmp), str(path)), text))
        if path.exists():
            fsutil.publish_copy(path, path.with_name(path.name + ".bak"))
        fsutil.replace_with_retry(tmp, path)
        return None
    except OSError as exc:
        return io_problem("save your settings", exc)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:  # silent: cleanup: no temp file left
            pass
        except OSError:  # silent: cleanup: temp file removal
            pass


def cut_damaged(path) -> bool:
    """True when the file exists and a power cut emptied it: 0 bytes, a NUL byte, or bytes that are
    not UTF-8. A missing file and a file with a YAML typo are False. Never raises; changes nothing."""
    path = Path(path)
    if not path.is_file():
        return False
    try:
        data = path.read_bytes()
    except OSError as exc:
        warn("config", exc, "damage check")
        return False
    if not data or b"\x00" in data:
        return True
    return data.decode("utf-8", errors="ignore").encode("utf-8") != data  # bytes that are not UTF-8 drop out


def restore_config(path) -> str | None:
    """When `path` is cut-damaged (or missing) and <path>.bak loads, keep the damaged bytes as
    <path>.damaged and publish the .bak over `path`; returns RESTORE_LINE. In every other case (a YAML typo, a bad
    value, no loadable .bak) nothing changes and the answer is None. Never raises.
    Both writes are flushed-temp-then-replace copies (fsutil.publish_copy): `path` is never moved away, so a
    failed step leaves the original where it was."""
    path = Path(path)
    bak = path.with_name(path.name + ".bak")
    try:
        missing = not path.exists()
        if not missing and not cut_damaged(path):
            return None
        if not bak.is_file() or cut_damaged(bak):
            return None
        try:
            config.load(bak)
        except config.ConfigError as exc:
            warn("config", exc, "config.yaml is damaged and config.yaml.bak does not load")
            return None
        if not missing:
            fsutil.publish_copy(path, path.with_name(path.name + ".damaged"))  # replaces an older damaged copy
        fsutil.publish_copy(bak, path)
        return RESTORE_LINE
    except OSError as exc:
        warn("config", exc, "restore from config.yaml.bak")
        return None


# ---------------------------------------------------------------- checks
NO_ACCOUNT_TEXT = "No account yet."  # Setup's Your account card over the row says what to do


def check_config(config_path) -> Check:
    """The config row: a problem when config.yaml does not load; a warning (not a problem) while no account is
    picked (player_ids empty), so the engine runs and the Setup tab shows its amber dot."""
    try:
        cfg = config.load(config_path)
    except config.ConfigError as exc:
        try:
            text = read_text(config_path)
        except OSError as err:
            warn("app", err, "config read")
            text = ""
        return Check("config", "problem", config_problem(_redact(str(exc), text)), title=str(config_path))
    if not cfg.player_ids:
        return Check("config", "warning", NO_ACCOUNT_TEXT, title=str(config_path))
    return Check("config", "ok", "Your settings are fine.", title=str(config_path))


def _steam_install() -> Path | None:
    from backpost import steam
    return steam.install()


def _existing_dir(location, *, once: str | None = None) -> Path | None:
    if not isinstance(location, str) or not location:
        return None
    try:
        folder = Path(location)
        if folder.is_dir():
            return folder
    except (OSError, ValueError) as exc:
        warn("app", exc, "Epic install folder check", once=once)
    return None


def find_install(manifests_dir, default_roots=(), installs_file=None) -> Path | None:
    """Rocket League's Epic folder: the Epic manifest with AppName "Sugar", else the Epic install list entry with
    artifactId "Sugar", else the first existing default root; each only when the folder exists."""
    from backpost import rl_launch
    for data in rl_launch.sugar_manifests(manifests_dir, "app"):
        found = _existing_dir(data.get("InstallLocation"), once="app-epic-manifest-dir")
        if found is not None:
            return found
    for data in rl_launch.sugar_installs(installs_file, "app", once="app-epic-install-list"):
        found = _existing_dir(data.get("dir"), once="app-epic-install-list")
        if found is not None:
            return found
    for root in default_roots:
        if Path(root).is_dir():
            return Path(root)
    return None


def steam_only(manifests_dir, default_roots=(), steam=_steam_install, installs_file=None) -> bool:
    """True when a Steam install of Rocket League exists and no Epic install does (`steam`: a no-argument call,
    backpost/steam.py install). Backpost works with the Epic Games version only; with both installed it works as an
    Epic install and this is False. Never raises."""
    try:
        if find_install(manifests_dir, default_roots, installs_file=installs_file) is not None:
            return False
        return steam() is not None
    except Exception as exc:
        warn("app", exc, "Steam-only check")
        return False


def check_steam_only() -> Check:
    """The one Setup row of a PC with only the Steam version: a problem, the Epic-only sentence."""
    from backpost import steam
    return Check("rl_install", "problem", steam.EPIC_ONLY_TEXT)


def _ini_values(path: Path, section: str) -> dict:
    """key=value pairs of one [section]; tolerant of a BOM, CRLF/LF mixes and ; comments."""
    data = path.read_bytes()
    codec = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"  # A UTF-16 file reads too
    text = data.decode(codec, errors="replace")
    values, current = {}, None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in ";#":
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().lower()
        elif current == section.lower() and "=" in line:
            key, value = line.split("=", 1)
            values.setdefault(key.strip().lower(), value.strip())
    return values


def _int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):  # silent: parse fallback: not a number
        return None


STATS_FAST_RATE = 10  # 10 Hz speed samples for park/drive-off
# The row in player words; the file, the section and the keys go to the row's tooltip
STATS_OFF_TEXT = "Live match stats are off in Rocket League. Close Rocket League, then press Turn on."
REPLAYS_EMPTY_TEXT = "No replays yet. Save one in Rocket League, or turn on replay download in Settings."
# The one signed-in sentence on Setup (the Replay source row); the page has no copy of it
REPLAY_SOURCE_SIGNED_IN_TEXT = "Signed in. Your replays download after you close Rocket League."
REPLAY_SOURCE_OFF_TEXT = "Replay download is off. Turn it on in Settings."
REPLAY_SOURCE_EXPIRED_TEXT = "Epic sign-in expired. Sign in again to get your replays."


def check_stats_api(cfg, documents, manifests_dir, default_roots=(), installs_file=None) -> Check:
    """The per-user TAStatsAPI.ini, else the install's DefaultStatsAPI.ini: PacketSendRate > 0 and WebPort ==
    cfg.stats_port. Reads only; a problem the button can fix carries fix="stats_api" (backpost/stats_ini.py
    writes the per-user file), and undo=True while that change can be put back (Settings' Help card shows its Restore row then)."""
    from backpost import stats_ini
    user = Path(documents) / paths.TAGAME_SUBDIR / STATS_USER_INI
    undo = stats_ini.can_undo(documents)
    source = user if user.is_file() else None
    if source is None:
        install = find_install(manifests_dir, default_roots, installs_file=installs_file)
        if install is not None and (install / STATS_DEFAULT_INI).is_file():
            source = install / STATS_DEFAULT_INI
    port = cfg.stats_port
    if source is None:
        return Check("stats_api", "problem", STATS_OFF_TEXT,
                     title=f"{user} not found and no Rocket League install found: with Rocket League closed, "
                           f"create it with [{STATS_SECTION}] PacketSendRate={STATS_FAST_RATE} and WebPort={port}.",
                     fix="stats_api", undo=undo)
    try:
        values = _ini_values(source, STATS_SECTION)
    except OSError as exc:
        # Player words on the row; the path and the exception go to the log and the tooltip
        import logging
        logging.getLogger(__name__).warning("stats api ini %s could not be read: %s", source, exc)
        return Check("stats_api", "problem",
                     "Couldn't read your Rocket League settings file. Close the game and try again.",
                     title=f"{source}: {exc}", undo=undo)
    rate, web = _int(values.get("packetsendrate")), _int(values.get("webport"))
    if rate is not None and rate > 0 and web == port:
        # Player copy, a fact with no advice; the ini path goes to the tooltip
        often = "once a second" if rate == 1 else f"{rate} times a second"
        return Check("stats_api", "ok", f"On. Rocket League sends live stats {often}.", title=str(source),
                     undo=undo)
    fixes = []
    if rate is None or rate <= 0:
        fixes.append(f"PacketSendRate={STATS_FAST_RATE}")  # The recommended rate in one edit
    if web != port:
        fixes.append(f"WebPort={port}")
    found = f"PacketSendRate={values.get('packetsendrate', 'missing')}, WebPort={values.get('webport', 'missing')}"
    return Check("stats_api", "problem", STATS_OFF_TEXT,
                 title=f"{source} has {found}: with Rocket League closed, set {' and '.join(fixes)} "
                       f"under [{STATS_SECTION}].", fix="stats_api", undo=undo)


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min"
    if seconds < 36 * 3600:
        return f"{round(seconds / 3600)} h"
    return f"{round(seconds / 86400)} days"


def check_replays(folder, now=None) -> Check:
    """The replay folder exists and holds a .replay; OK shows the folder and the newest replay's age.
    A missing folder (Rocket League makes it with the first replay) or an empty one is no
    fault: level "empty", a quiet row, the folder in the tooltip."""
    folder = Path(folder)
    if not folder.is_dir():
        return Check("replays", "empty", REPLAYS_EMPTY_TEXT, title=f"{folder} (not made yet)")
    newest = None
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".replay"):
                    continue
                try:
                    mtime = entry.stat().st_mtime
                except OSError:  # silent: a replay deleted while scanning
                    continue
                if newest is None or mtime > newest:
                    newest = mtime
    except OSError as exc:
        if not folder.is_dir():
            return Check("replays", "empty", REPLAYS_EMPTY_TEXT, title=str(folder))
        warn("app", exc, "replay folder check", once="app-replay-folder-check")
        return Check("replays", "warning", "Couldn't read the replay folder.", title=f"{folder}: {exc}")
    if newest is None:
        return Check("replays", "empty", REPLAYS_EMPTY_TEXT, title=str(folder))
    now = time.time() if now is None else now
    return Check("replays", "ok", f"{folder} (newest replay {_age(now - newest)} ago)")


def replay_download_state(signed_in=None) -> str:
    """The Replay download state: "on" (a working Epic sign-in), "expired" (a stored sign-in Epic no longer
    takes) or "off" (no stored sign-in; a normal state). No network."""
    if signed_in is not None:
        return "on" if signed_in() else "off"
    from backpost import epic
    try:
        acct = epic.account()
        if acct is not None:
            return "expired" if acct.get("needs_sign_in") else "on"
        return "on" if epic.signed_in() else "off"
    except Exception as exc:
        warn("app", exc, "replay download state", once="app-replay-download-state")
        return "off"


def check_replay_source(signed_in=None) -> Check:
    """Where replays come from: ok when Replay download is on (signed in to Epic), problem when the stored Epic
    sign-in is expired, else off (a normal state). No network."""
    state = replay_download_state(signed_in)
    if state == "on":
        return Check("replay_source", "ok", REPLAY_SOURCE_SIGNED_IN_TEXT)
    if state == "expired":
        return Check("replay_source", "problem", REPLAY_SOURCE_EXPIRED_TEXT)
    return Check("replay_source", "off", REPLAY_SOURCE_OFF_TEXT)


def _demos_folder(cfg, documents) -> Path:
    """paths.demos_dir(cfg), with the automatic folder under the given Documents: DemosEpic (the Epic version's
    folder, the only one)."""
    if cfg.demos_dir:
        return paths.demos_dir(cfg)
    return Path(documents) / paths.TAGAME_SUBDIR / paths.EPIC_DEMOS


def count_replays(cfg, documents) -> int | None:
    """The number of *.replay files in the folder check_replays scans (os.scandir, no recursion);
    None when that folder is missing or unreadable."""
    folder = _demos_folder(cfg, documents)
    try:
        with os.scandir(folder) as it:
            return sum(1 for e in it if e.name.lower().endswith(".replay") and e.is_file())
    except OSError as exc:
        warn("app", exc, "replay folder scan", once="app-replay-folder-scan")
        return None


# ---------------------------------------------------------------- data folder + start with Windows
NO_CONFIG = f"That folder has no {brand.NAME} data."
STARTUP_FOLDER = Path("Microsoft") / "Windows" / "Start Menu" / "Programs" / "Startup"
STARTUP_LNK = STARTUP_FOLDER / f"{brand.NAME}.lnk"
_SHORTCUT_PS = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:BACKPOST_LNK); "
                "$s.TargetPath = $env:BACKPOST_TARGET; $s.WorkingDirectory = $env:BACKPOST_DIR; "
                f"$s.IconLocation = $env:BACKPOST_TARGET + ',0'; $s.Description = '{brand.NAME}'; "
                "$s.Arguments = '--tray'; $s.Save()")  # A logon start goes to the tray
FIRST_RUN_MARKER = "first-run-done"  # In the state dir, never settings.json


def save_data_root(folder) -> str | None:
    """Store `folder` as the data root in settings.json (fsutil.publish_text: flushed temp + replace); a usable
    old file is first copied to settings.json.bak. None when saved, else the message; a folder without config.yaml
    is refused and nothing is written."""
    from backpost import frozen
    path = Path(folder).resolve()
    if frozen.valid_root(path) is None:
        return NO_CONFIG
    target = frozen.settings_path()
    try:
        state, root = frozen.settings_state()
        if state == "ok" and root is not None:  # Only a file naming a valid root is kept
            fsutil.publish_copy(target, target.with_name(target.name + ".bak"))
        fsutil.publish_text(target, json.dumps({"data_root": str(path)}))
        return None
    except OSError as exc:
        return io_problem("save the data folder choice", exc)


def first_run_pending() -> bool:
    """True while frozen.state_dir() has no first-run-done marker (Home shows the first-run card)."""
    from backpost import frozen
    return not (frozen.state_dir() / FIRST_RUN_MARKER).exists()


def mark_first_run_done() -> None:
    """"Got it" writes the marker; a failure leaves the card up."""
    _touch_marker(FIRST_RUN_MARKER, "first-run marker")


def _touch_marker(name: str, what: str) -> None:
    from backpost import frozen
    marker = frozen.state_dir() / name
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        if marker.is_dir():
            raise IsADirectoryError(f"{marker} is a directory")
        marker.touch(exist_ok=True)
    except OSError as exc:
        warn("app", exc, what)


# The "still open in the tray, quit from the tray" balloon shows once per install. The flag is a marker in
# the state dir beside settings.json (an update keeps it; the uninstall's folder removal takes it)
TRAY_NOTICE_MARKER = "tray-notice-shown"


def tray_notice_due() -> bool:
    """True while frozen.state_dir() has no tray-notice marker: the next hide to the tray shows the balloon."""
    from backpost import frozen
    return not (frozen.state_dir() / TRAY_NOTICE_MARKER).exists()


def mark_tray_notice_shown() -> None:
    """The balloon showed: write the marker; a failure means it shows once more at a later start."""
    _touch_marker(TRAY_NOTICE_MARKER, "tray notice marker")


# A --tray start (Windows logon) shows the window at most once while the first run is not done. The marker lives in
# the state dir beside first-run-done: that first --tray start writes it, and every later --tray start goes to the
# tray whether or not the first run is done.
TRAY_SHOWN_MARKER = "tray-window-shown"


def tray_window_due() -> bool:
    """True while frozen.state_dir() has no tray-window-shown marker: a --tray start may still show once while the
    first run is pending. An unreadable state folder logs and returns True (the safe side: show the window)."""
    from backpost import frozen
    try:
        return not (frozen.state_dir() / TRAY_SHOWN_MARKER).is_file()
    except OSError as exc:
        warn("app", exc, "tray window marker check")
        return True


def mark_tray_window_shown() -> None:
    """A --tray start showed the window: write the marker; a failure logs and leaves the safe side (show again)."""
    _touch_marker(TRAY_SHOWN_MARKER, "tray window marker")


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")


def startup_shortcut() -> Path:
    """%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\Backpost.lnk"""
    return _appdata() / STARTUP_LNK


def startup_target() -> Path:
    """Velopack's stable root stub (not current\\, which changes per version): <install>\\Backpost.exe. Both
    update paths write it."""
    from backpost import backup
    return backup.install_root() / brand.APP_EXE


def startup_enabled() -> bool:
    """True while Startup\\Backpost.lnk exists."""
    return startup_shortcut().is_file()


_SHELL_FOLDERS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"


def _user_roaming() -> Path | None:
    """The user's real Roaming folder from HKCU ...\\Explorer\\Shell Folders "AppData" (stored expanded), which no
    environment variable changes (a probe showed it: SHGetKnownFolderPath expands %USERPROFILE% from the process
    environment, so it follows a sandbox). None when unreadable."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SHELL_FOLDERS) as key:
            value = winreg.QueryValueEx(key, "AppData")[0]
    except (ImportError, OSError) as exc:
        warn("app", exc, "user roaming folder")
        return None
    return Path(value) if isinstance(value, str) and value.strip() and os.path.isabs(value) else None


def startup_isolated() -> bool:
    """True when %APPDATA% (where the Startup shortcuts are looked up) is set, absolute and neither the user's
    real Roaming folder, inside it, nor around it. The replica sandbox sets APPDATA to <sbx>\\Roaming; this check
    keeps a replica run from ever reaching the owner's real Startup folder."""
    raw = (os.environ.get("APPDATA") or "").strip()
    real = _user_roaming()
    if not raw or not os.path.isabs(raw) or real is None:
        return False
    mine, theirs = (os.path.normcase(os.path.normpath(str(p))) for p in (raw, real))
    return mine != theirs and not mine.startswith(theirs + os.sep) and not theirs.startswith(mine + os.sep)


# The user's Start with Windows choice, kept apart from the shortcut file. The file lives in the state folder
# %LOCALAPPDATA%\Backpost (next to settings.json and the first-run marker): Velopack updates, the uninstall hook and a
# reinstall never touch that folder, so the choice outlives them. {"start_with_windows": "on" | "off"};
# no file means "never chosen", which counts as on for the installed app (on by default).
STARTUP_CHOICE_FILE = "startup.json"
STARTUP_CHOICE_KEY = "start_with_windows"
_STARTUP_LOCK = threading.RLock()  # the start check and the switches never make or remove the shortcut at once
_STARTUP_CHECKED = threading.Event()  # clear while the start check runs (Api.startup waits for it)
_STARTUP_CHECKED.set()


def startup_choice_path() -> Path:
    from backpost import frozen
    return frozen.state_dir() / STARTUP_CHOICE_FILE


def startup_choice() -> str | None:
    """The stored choice: "on", "off", None (never chosen: no file) or "unreadable" (a file without a valid value;
    the start check then leaves the shortcut as it is)."""
    path = startup_choice_path()
    if not path.exists():  # never chosen
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:  # also a file removed between the check and the read
        warn("app", exc, "startup choice")
        return "unreadable"
    try:
        value = json.loads(raw).get(STARTUP_CHOICE_KEY)
    except (ValueError, AttributeError) as exc:
        warn("app", exc, "startup choice")
        return "unreadable"
    return value if value in ("on", "off") else "unreadable"


def save_startup_choice(on: bool) -> str | None:
    """Store the choice (fsutil.publish_text: flushed temp + replace). None when stored, else the message."""
    try:
        fsutil.publish_text(startup_choice_path(), json.dumps({STARTUP_CHOICE_KEY: "on" if on else "off"}))
        return None
    except OSError as exc:
        warn("app", exc, "startup choice")
        return io_problem("save the Start with Windows choice", exc)


# The user's On/Off choice (the status chip and the tray). One field in the state
# folder beside startup.json, so an app restart, a PC restart and an update keep it. {"on_off": "on" | "off"}; no file
# (a PC that never chose, an older release) or a file without a valid value means On: Off is only ever the user's click.
ON_OFF_FILE = "on-off.json"
ON_OFF_KEY = "on_off"


def on_off_path() -> Path:
    from backpost import frozen
    return frozen.state_dir() / ON_OFF_FILE


def off_stored() -> bool:
    """True when the stored choice is Off. No file, an unreadable file or another value: False (On), with a warning
    for a file that is there but unreadable."""
    path = on_off_path()
    if not path.exists():
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get(ON_OFF_KEY)
    except (OSError, ValueError, AttributeError) as exc:
        warn("app", exc, "on/off choice read")
        return False
    return value == "off"


def save_on_off(on: bool) -> str | None:
    """Store the choice (fsutil.publish_text: flushed temp + replace). None when stored, else the message."""
    try:
        fsutil.publish_text(on_off_path(), json.dumps({ON_OFF_KEY: "on" if on else "off"}))
        return None
    except OSError as exc:
        warn("app", exc, "on/off choice save")
        return io_problem("save the On/Off choice", exc)


# Saved main-window rect in the state folder beside startup.json and on-off.json.
WINDOW_RECT_FILE = "window.json"
_WINDOW_RECT_KEYS = ("x", "y", "width", "height")


def window_rect_path() -> Path:
    from backpost import frozen
    return frozen.state_dir() / WINDOW_RECT_FILE


def load_window_rect() -> tuple[int, int, int, int] | None:
    """Read the saved main-window rect from window.json; None when missing or invalid. Never raises or deletes."""
    path = window_rect_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("window.json is not a JSON object")
        vals = []
        for key in _WINDOW_RECT_KEYS:
            if key not in data:
                raise ValueError(f"window.json missing {key}")
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"window.json {key} is not an int")
            vals.append(val)
        x, y, width, height = vals
        if width <= 0 or height <= 0:
            raise ValueError("window.json width and height must be positive")
        return (x, y, width, height)
    except (OSError, ValueError) as exc:
        warn("app", exc, "window.json not read", once="app.window_rect")
        return None


def save_window_rect(rect: tuple[int, int, int, int]) -> str | None:
    """Store the main-window rect in window.json (fsutil.publish_text). None on success, else the error text."""
    try:
        x, y, width, height = rect
        if (any(isinstance(v, bool) or not isinstance(v, int) for v in (x, y, width, height))
                or width <= 0 or height <= 0):
            raise ValueError("invalid window rect")
        payload = json.dumps({"x": x, "y": y, "width": width, "height": height})
        fsutil.publish_text(window_rect_path(), payload)
        return None
    except OSError as exc:
        warn("app", exc, "window.json save")
        return io_problem("save the window position", exc)
    except (TypeError, ValueError) as exc:
        warn("app", exc, "window.json save")
        return f"Couldn't save the window position: {exc}."


def startup_check_wait(timeout: float) -> bool:
    """Wait up to `timeout` s for a running start check (ensure_startup); True when none runs (any more)."""
    return _STARTUP_CHECKED.wait(timeout)


def launch_startup_check(log) -> None:
    """Run ensure_startup in a background thread; Api.startup waits for it (startup_check_wait)."""
    _STARTUP_CHECKED.clear()

    def run():
        try:
            ensure_startup(log)
        finally:
            _STARTUP_CHECKED.set()
    try:
        threading.Thread(target=run, name="backpost-startup-check", daemon=True).start()
    except RuntimeError:
        _STARTUP_CHECKED.set()
        raise


def ensure_startup(log=print) -> str:
    """At every frozen app start (in the background): the stored choice. "off": nothing is made. "on" or never
    chosen: a missing Startup\\Backpost.lnk is made again with one `startup:` log line. A dev run makes nothing
    ("dev"); the replica sandbox only on its own APPDATA ("sandbox"). Returns "dev", "sandbox", "off",
    "unreadable", "present", "made" or "failed". Never raises."""
    from backpost import frozen
    try:
        if not frozen.is_frozen():
            return "dev"
        if os.environ.get("BACKPOST_REPLICA") == "1" and not startup_isolated():
            log("startup: shortcut migration off: replica sandbox whose APPDATA is the user's own")
            return "sandbox"
        with _STARTUP_LOCK:
            choice = startup_choice()
            if choice == "off":
                return "off"
            if choice == "unreadable":
                log(f"startup: choice file {startup_choice_path()} unreadable; the shortcut is left as it is")
                return "unreadable"
            if startup_enabled():
                return "present"
            lnk = startup_shortcut()
            why = "the choice is on" if choice == "on" else "never chosen: on by default"
            problem = _apply_startup(True)
            if problem is None and lnk.is_file():
                log(f"startup: made {lnk} ({why})")
                return "made"
            log(f"startup: {lnk} not made ({why}): {problem or 'no file'}")
            return "failed"
    except Exception as exc:  # never into the app start
        log(f"startup: start check failed: {type(exc).__name__}: {exc}")
        return "failed"


def set_startup(on: bool) -> str | None:
    """The user's switch (Settings, first-run card): store the choice, then make or remove the shortcut.
    None when both are done, else the first message. The choice is stored even when the shortcut step fails, so
    the next start tries again ("on") or never makes it ("off")."""
    with _STARTUP_LOCK:
        problem = save_startup_choice(on)
        error = _apply_startup(on)
        return error or problem


def _apply_startup(on: bool) -> str | None:
    """Create (on) or delete (off) the Startup shortcut to the stub. None when done, else the message."""
    lnk = startup_shortcut()
    if not on:
        try:
            lnk.unlink()
        except FileNotFoundError:  # silent: already off: no shortcut to remove
            pass
        except OSError as exc:
            return io_problem("turn off Start with Windows", exc)
        return None
    target = startup_target()
    if not target.is_file():
        return f"Start with Windows works only in the installed {brand.NAME}."
    env = dict(os.environ, BACKPOST_LNK=str(lnk), BACKPOST_TARGET=str(target), BACKPOST_DIR=str(target.parent))
    try:
        lnk.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-Command", _SHORTCUT_PS], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30, creationflags=NO_WINDOW)
    except OSError as exc:
        return io_problem("turn on Start with Windows", exc)
    except subprocess.SubprocessError as err:
        warn("app", err, "startup shortcut")
        return "Couldn't turn on Start with Windows. Try again."
    if proc.returncode != 0 or not lnk.is_file():
        # The PowerShell reason goes to the log, never the screen
        import logging
        detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
        logging.getLogger(__name__).warning("startup shortcut %s not created (exit %s): %s", lnk, proc.returncode,
                                            detail[0] if detail else "")
        return "Couldn't turn on Start with Windows. Try again."
    return None


# The step a broken check row names: Setup has no Run checks button; the checks run each time Setup opens (the
# Setup tab, also while Setup shows, and the bar's Open Setup)
CHECK_AGAIN = "Open Setup again to check again; the log has details."


def _guard(name: str, fn) -> Check:
    try:
        return fn()
    except Exception as exc:  # a check never takes the thread down; the exception goes to the log only
        try:
            print(f"app: {name} check failed: {type(exc).__name__}: {exc}", flush=True)
        except Exception:  # silent: the log line itself failed: nowhere else to report
            pass
        return Check(name, "problem", f"This check broke. {CHECK_AGAIN}")


def run_checks(config_path, documents, manifests_dir, default_roots=(), on_result=None,
               steam=_steam_install, installs_file=None) -> list[Check]:
    """The four checks in order (config, stats_api, replays, replay_source);
    on_result(check) after each. On a PC with only the Steam version (steam_only) the one rl_install row
    instead: the other checks would only send the player to fix things Backpost cannot use."""
    results: list[Check] = []

    def add(check: Check) -> None:
        results.append(check)
        if on_result is not None:
            on_result(check)

    if steam_only(manifests_dir, default_roots, steam, installs_file=installs_file):
        add(check_steam_only())
        return results
    add(_guard("config", lambda: check_config(config_path)))
    try:
        cfg = config.load(config_path)
    except Exception:  # silent: the engine reports a config error itself
        cfg = None
    if cfg is None:
        for name in ("stats_api", "replays"):
            add(Check(name, "off", "Fix your settings first."))
    else:
        add(_guard("stats_api", lambda: check_stats_api(cfg, documents, manifests_dir, default_roots,
                                                        installs_file=installs_file)))
        add(_guard("replays", lambda: check_replays(_demos_folder(cfg, documents))))
    add(_guard("replay_source", check_replay_source))
    return results
