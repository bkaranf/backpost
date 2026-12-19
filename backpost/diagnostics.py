"""The "Copy diagnostics" zip. Everything stays on the PC: nothing here uploads, mails or opens a socket.

`build` writes `<NAME>-diagnostics-<YYYYMMDD-HHMMSS>.zip` into a folder with only these members:
- `engine-YYYYMMDD.txt` of the last DAYS days (from `<data_dir>\\logs`),
- `crash-*.txt` (from `<state dir>\\logs`, written by packaging/entry.py `_crash_log`),
- `build_info.json` when found, `config.yaml` without its secret lines (app_settings.strip_secret_lines),
- `checks.txt` (the last check results the caller passes) and `manifest.txt` (members, sizes, redaction counts).
Never the database, replays, tokens, keys or any other file. Every text member is redacted first (`Redactor`):
account ids become `<id-1>`, `<id-2>`, ... (one tag per id across all members), the Windows user name and
user folders (including names with spaces) become `<user>`, `OneDrive - <Org>` folders become `OneDrive - <org>`,
custom path roots become `<path>`, and secret shapes (auth schemes, JWTs, GitHub/AWS keys, private key blocks, secret
key-value pairs) become `<secret>`. Player display names (every name column and stored `psynet_matches.entry` and
`match_detail.payload` payloads in the database, read-only, plus the names the caller passes) become "Player 1",
"Player 2", ... (one placeholder per name across all members; whole words, case kept; names shorter than NAME_MIN_LEN
or equal to a tag word stay). SIZE_CAP bytes of members at most: the oldest engine logs leave first, and the manifest
names them.
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
import zipfile
import zlib
from pathlib import Path

import yaml

from backpost import app_settings, brand
from backpost.logutil import warn

DAYS = 7  # engine logs of the last 7 days (today included), by the date in the file name
SIZE_CAP = 25 * 1024 * 1024  # bytes of member text in one zip
FOLDERID_DOWNLOADS = "{374DE290-123F-4565-9164-39C4925E467B}"
DONE_TEXT = "Saved to Downloads and copied. Attach it to a GitHub bug report."
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CLIP_ENV = "BACKPOST_DIAGNOSTICS_ZIP"  # the zip path reaches powershell through the environment, never the command text

NAME_MIN_LEN = 3  # a 1 or 2 letter name would hit "OK", "id" and the like in every line
_TAG_WORDS = {"epic", "steam", "user", "player", "secret", "org", "onedrive", "path"}  # never a name: the tags and placeholders use them
# Every display name column in backpost.db (backpost/db.py); a missing table or column is skipped
_NAME_COLUMNS = (("stat_values", "player_name"), ("live_scoreboard", "player_name"),
                 ("live_statfeed", "player_name"), ("live_statfeed", "other_name"), ("live_goals", "scorer_name"),
                 ("live_goals", "assister_name"), ("live_goals", "last_touch_name"), ("live_cars", "player_name"),
                 ("live_cars", "attacker_name"), ("live_hits", "player_name"),
                 ("live_crossbars", "last_touch_name"))
_MAX_DETAIL_BYTES = 16 * 1024 * 1024  # cap decompressed match_detail.payload to guard against corrupt blobs
_CONFIG_PATH_KEYS = ("data_dir", "demos_dir", "backup_dir")
_ONEDRIVE_ENV_VARS = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
_STANDARD_USER_FOLDERS = frozenset({"appdata", "desktop", "documents", "downloads", "onedrive"})
_USERS_PREFIX = re.compile(r"^[A-Za-z]:[\\/]+Users[\\/]+[^\\/]+(?:[\\/]+([^\\/]+))?", re.IGNORECASE)
_ONEDRIVE_ORG = re.compile(
    r"\b(?P<od>OneDrive)[ \t]++-[ \t]++(?!<org>(?![\w]))"
    r"(?:[^\\/:\*\?\"<>|\r\n']++(?=[\\/])|[^\\/:\*\?\"<>|\r\n'\"()\[\]{};]++)",
    re.IGNORECASE,
)
_ENGINE_LOG = re.compile(r"^engine-(\d{8})\.txt$")
# One pass, in this order: the Stats API form, the prefixed ids, then the bare ids
_IDS = re.compile(
    r"\b(?P<sp>Epic|Steam)\|(?P<sid>[^|\s]+)\|(?P<sn>\d+)"
    r"|\b(?P<ep>Epic):(?P<eid>[0-9a-fA-F]{8,})(?![0-9A-Za-z])"
    r"|\b(?P<stp>Steam):(?P<stid>\d{5,20})(?!\d)"
    r"|(?<![0-9A-Za-z])(?P<hex>[0-9a-fA-F]{32})(?![0-9A-Za-z])"
    r"|(?<!\d)(?P<steam>7656\d{13})(?!\d)")
# Private key block markers, scanned linearly so repeated unclosed BEGIN lines stay O(N)
_PEM_MARK = re.compile(r"-----(?P<kind>BEGIN|END) [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
# Standalone secret shapes replaced with <secret> (auth scheme, JWT, GitHub, AWS)
_SECRETS = re.compile(
    r"\b(?P<scheme>(?i:Bearer|Basic))(?P<sp>[ \t]+)(?P<sval>[A-Za-z0-9._~+/=-]{6,})"
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}={0,2}(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")
# Key=value, key: value, or "key": "value" for secret-named keys (any case); skips already-redacted values
_SECRET_KV = re.compile(
    r"(?P<head>(?P<kq>[\"']?)(?<![A-Za-z0-9_-])(?P<key>(?i:[A-Za-z0-9_-]{0,64}(?:token|secret|password|passwd|"
    r"api[_-]?key|authorization)))(?P=kq)[ \t]*+[:=][ \t]*+)"
    r"(?:"
    r'"(?P<dq>(?=[^"\r\n])[^"\r\n\\]*+(?:\\.[^"\r\n\\]*+)*+)"'
    r"|'(?P<sq>(?=[^'\r\n])[^'\r\n\\]*+(?:\\.[^'\r\n\\]*+)*+)'"
    r"|(?P<kvscheme>(?i:Bearer|Basic|Token|Digest|ApiKey|Bot|OAuth))(?P<kvsp>[ \t]++)(?P<kvval>[^\s\"',;&)\]}<>]++)"
    r"|(?!<secret>(?![^\s\"',;&)\]}<>])|(?i:Bearer|Basic|Token|Digest|ApiKey|Bot|OAuth)[ \t]+<secret>"
    r"(?![^\s\"',;&)\]}<>]))(?P<uv>[^\s\"',;&)\]}<>]++)"
    r")")
_AUTH_SCHEME_QUOTED = re.compile(r"^(?P<scheme>(?i:Bearer|Basic))(?P<sp>[ \t]+)(?P<val>.+)$")
_ALREADY_SECRET = re.compile(r"^(?:(?i:Bearer|Basic|Token|Digest|ApiKey|Bot|OAuth)[ \t]+)?<secret>$")


def _normalize_root(path) -> str:
    """Normalise one custom path root; "" when blank, relative, or a bare drive/UNC root."""
    if path is None:
        return ""
    raw = str(path).strip().strip("\"'")
    if not raw:
        return ""
    raw = raw.rstrip("\\/")
    if not raw or re.match(r"^[A-Za-z]:$", raw):
        return ""
    if raw.startswith(("\\\\", "//")):
        parts = [p for p in re.split(r"[\\/]+", raw.lstrip("\\/")) if p]
        return raw if len(parts) >= 2 else ""
    if re.match(r"^[A-Za-z]:[\\/]", raw):
        parts = [p for p in re.split(r"[\\/]+", raw) if p]
        return raw if len(parts) >= 2 else ""
    if raw.startswith("/"):
        parts = [p for p in raw.split("/") if p]
        return raw if len(parts) >= 2 else ""
    return ""


def _path_regex(raw: str) -> str:
    """Regex matching `raw` across single/double backslashes and forward slashes."""
    prefix = r"[\\/]+" if raw[0] in "\\/" else ""
    parts = [p for p in re.split(r"[\\/]+", raw.lstrip("\\/")) if p]
    return prefix + r"[\\/]+".join(re.escape(p) for p in parts) + r"(?![\w])"


def _norm_key(raw: str) -> str:
    """Slash-normalised lowercase path key for deduplication and prefix checks."""
    return re.sub(r"[\\/]+", "/", raw).rstrip("/").lower()


def _is_standard_user_path(raw: str, home=None) -> bool:
    """True when `raw` is `home` or a standard Windows user folder (<Users>\\<name>\\Documents|AppData|OneDrive...)
    already covered by `<user>` and `OneDrive - <org>` so its relative subfolder stays readable."""
    norm = _norm_key(raw)
    if home:
        home_norm = _norm_key(str(home))
        if norm == home_norm:
            return True
        if norm.startswith(home_norm + "/"):
            first = norm[len(home_norm) + 1:].split("/", 1)[0]
            if first in _STANDARD_USER_FOLDERS or first.startswith("onedrive - "):
                return True
    m = _USERS_PREFIX.match(raw)
    if m:
        first = (m.group(1) or "").lower()
        if not first or first in _STANDARD_USER_FOLDERS or first.startswith("onedrive - "):
            return True
    return False


def filter_custom_roots(roots, *, home=None) -> list[str]:
    """Return normalized absolute roots that lie outside `home` and standard Windows user folders."""
    out: list[str] = []
    seen: set[str] = set()
    for path in roots or ():
        norm = _normalize_root(path)
        if not norm or _is_standard_user_path(norm, home):
            continue
        key = _norm_key(norm)
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out


class Redactor:
    """Replaces account ids, user/org/custom paths, secrets, and player names in text; one id keeps one tag."""

    def __init__(self, user_name: str = "", home=None, player_names=(), path_roots=()):
        self.tags: dict[str, str] = {}
        self.ids = 0  # id occurrences replaced
        self.users = 0  # user name, user folder, OneDrive org, and custom path root occurrences replaced
        self.players: dict[str, str] = {}  # display name -> "Player N", in order of first sight
        self.names = 0  # display name occurrences replaced
        self.secrets = 0  # secret shape occurrences replaced
        names = sorted({n.strip() for n in player_names if isinstance(n, str)
                        and len(n.strip()) >= NAME_MIN_LEN and n.strip().lower() not in _TAG_WORDS},
                       key=lambda n: (-len(n), n))  # the longest first: "Mate One" before "Mate"
        self._names = (re.compile(r"(?<![\w])(?:" + "|".join(re.escape(n) for n in names) + r")(?![\w])")
                       if names else None)
        roots_by_key: dict[str, str] = {}
        for root in path_roots or ():
            norm = _normalize_root(root)
            if norm:
                roots_by_key.setdefault(_norm_key(norm), norm)
        ordered_roots = sorted(roots_by_key.values(), key=lambda r: (-len(r), r))
        self._roots = (re.compile("|".join(f"(?:{_path_regex(r)})" for r in ordered_roots), re.IGNORECASE)
                       if ordered_roots else None)
        user_names: list[str] = []
        name = (user_name or "").strip()
        if name:
            user_names.append(name)
        home_str = str(home).strip().rstrip("\\/") if home else ""
        if home_str:
            home_path = Path(home_str)
            if home_path.parent.name.lower() == "users":
                folder_name = home_path.name.strip()
                if folder_name and folder_name.lower() not in {u.lower() for u in user_names}:
                    user_names.append(folder_name)
        user_names.sort(key=lambda u: (-len(u), u))
        user_res = []
        if home_str:
            user_res.append(_path_regex(home_str))
        for uname in user_names:
            user_res.append(r"[A-Za-z]:[\\/]+Users[\\/]+" + re.escape(uname) + r"(?![\w])")
        # Other Windows user folders, including names with spaces when closed by a matching slash or quote.
        user_res.append(r"[A-Za-z]:\\++Users\\++(?!<user>)[^\\/:\*\?\"<>|\r\n';=()\[\]{}]++(?=\\)")
        user_res.append(r"[A-Za-z]:/++Users/++(?!<user>)[^\\/:\*\?\"<>|\r\n';=()\[\]{}]++(?=/)")
        user_res.append(r"[A-Za-z]:[\\/]++Users[\\/]++(?!<user>)[^\\/:\*\?\"<>|\r\n'\";=()\[\]{}]++(?=['\"])")
        user_res.append(r"[A-Za-z]:[\\/]++Users[\\/]++(?!<user>)[^\\/\s:*?\"<>|']++")
        for uname in user_names:
            if uname.lower() not in _TAG_WORDS:
                user_res.append(r"(?<![\w])" + re.escape(uname) + r"(?![\w])")
        self._user = re.compile("|".join(f"(?:{r})" for r in user_res), re.IGNORECASE)

    def _tag(self, value: str) -> str:
        key = value.lower()
        if key not in self.tags:
            self.tags[key] = f"<id-{len(self.tags) + 1}>"
        self.ids += 1
        return self.tags[key]

    def _id(self, m: re.Match) -> str:
        if m.group("sp"):
            return f"{m.group('sp')}|{self._tag(m.group('sid'))}|{m.group('sn')}"
        if m.group("ep"):
            return f"Epic:{self._tag(m.group('eid'))}"
        if m.group("stp"):
            return f"Steam:{self._tag(m.group('stid'))}"
        return self._tag(m.group("hex") or m.group("steam"))

    def _root_sub(self, m: re.Match) -> str:
        self.users += 1
        return "<path>"

    def _onedrive_sub(self, m: re.Match) -> str:
        self.users += 1
        return f"{m.group('od')} - <org>"

    def _user_sub(self, m: re.Match) -> str:
        self.users += 1
        return "<user>"

    def _name_sub(self, m: re.Match) -> str:
        name = m.group(0)
        if name not in self.players:
            self.players[name] = f"Player {len(self.players) + 1}"
        self.names += 1
        return self.players[name]

    def _redact_pem(self, text: str) -> str:
        if "PRIVATE KEY" not in text:
            return text
        out: list[str] = []
        pos = 0
        start: int | None = None
        for m in _PEM_MARK.finditer(text):
            if m.group("kind") == "BEGIN":
                if start is None:
                    start = m.start()
            elif start is not None:
                out.append(text[pos:start])
                out.append("<secret>")
                pos = m.end()
                start = None
                self.secrets += 1
        if not out:
            return text
        out.append(text[pos:])
        return "".join(out)

    def _secret_sub(self, m: re.Match) -> str:
        scheme = m.group("scheme")
        if scheme:
            val = m.group("sval")
            if scheme.lower() == "basic" and val.isalpha() and val.islower():
                return m.group(0)
            self.secrets += 1
            return f"{scheme}{m.group('sp')}<secret>"
        self.secrets += 1
        return "<secret>"

    def _secret_kv_sub(self, m: re.Match) -> str:
        head = m.group("head")
        is_auth = m.group("key").lower().endswith("authorization")
        for q, grp in (('"', "dq"), ("'", "sq")):
            val = m.group(grp)
            if val is not None:
                if _ALREADY_SECRET.match(val):
                    return m.group(0)
                self.secrets += 1
                sm = _AUTH_SCHEME_QUOTED.match(val) if is_auth else None
                if sm:
                    return f"{head}{q}{sm.group('scheme')}{sm.group('sp')}<secret>{q}"
                return f"{head}{q}<secret>{q}"
        scheme = m.group("kvscheme")
        if scheme:
            val = m.group("kvval")
            scheme_low = scheme.lower()
            is_basic_cred = (scheme_low == "basic" and not (val.isalpha() and val.islower())
                             and "=" not in val.rstrip("="))
            if is_auth or scheme_low == "bearer" or is_basic_cred:
                self.secrets += 1
                return f"{head}{scheme}{m.group('kvsp')}<secret>"
            self.secrets += 1
            return f"{head}<secret>{m.group('kvsp')}{val}"
        self.secrets += 1
        return f"{head}<secret>"

    def text(self, text: str) -> str:
        if self._roots is not None:
            text = self._roots.sub(self._root_sub, text)
        # Redact OneDrive - <Org> before _user so a username shared with the org does not break the folder match.
        text = _ONEDRIVE_ORG.sub(self._onedrive_sub, text)
        text = self._user.sub(self._user_sub, text)
        text = self._redact_pem(text)
        if ":" in text or "=" in text:
            text = _SECRET_KV.sub(self._secret_kv_sub, text)
        text = _SECRETS.sub(self._secret_sub, text)
        text = _IDS.sub(self._id, text)
        return self._names.sub(self._name_sub, text) if self._names else text


def config_and_local_names(config_path, *, logs_dir=None) -> list[str]:
    """Configured/local player display names from `config_path` (even before the first match is saved to backpost.db).
    Extracts non-empty string `player_name` and string items from `player_names` or `player_aliases` if present."""
    if config_path is None:
        return []
    path = Path(config_path)
    try:
        if not path.is_file():
            return []
        raw = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, yaml.YAMLError) as exc:
        warn("diagnostics", exc, f"local names from {path.name}", once="diagnostics-config-names")
        return []
    if not isinstance(raw, dict):
        return []
    names: set[str] = set()
    single = raw.get("player_name")
    if isinstance(single, str) and single.strip():
        names.add(single.strip())
    for key in ("player_names", "player_aliases"):
        items = raw.get(key)
        if isinstance(items, (list, tuple, set)):
            for item in items:
                if isinstance(item, str) and item.strip():
                    names.add(item.strip())
    return sorted(names)


def config_path_roots(config_path) -> list[str]:
    """Configured absolute path roots (`data_dir`, `demos_dir`, `backup_dir`) from `config_path`."""
    if config_path is None:
        return []
    path = Path(config_path)
    try:
        if not path.is_file():
            return []
        raw = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, yaml.YAMLError) as exc:
        warn("diagnostics", exc, f"path roots from {path.name}", once="diagnostics-config-roots")
        return []
    if not isinstance(raw, dict):
        return []
    roots: list[str] = []
    for key in _CONFIG_PATH_KEYS:
        val = raw.get(key)
        if isinstance(val, str):
            norm = _normalize_root(val)
            if norm:
                roots.append(norm)
    return roots


def _add_name(names: set[str], value) -> None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            names.add(text)


def _psynet_entry_names(raw) -> set[str]:
    """Player display names inside one psynet_matches.entry JSON string."""
    if not isinstance(raw, (str, bytes, bytearray)) or not raw:
        return set()
    data = json.loads(raw)
    if not isinstance(data, dict):
        return set()
    out: set[str] = set()
    for key in ("PlayerName", "VerifiedPlayerName", "player_name"):
        _add_name(out, data.get(key))
    for list_key in ("Players", "players"):
        players = data.get(list_key)
        if isinstance(players, list):
            for player in players:
                if isinstance(player, dict):
                    for key in ("PlayerName", "Name", "name", "player_name"):
                        _add_name(out, player.get(key))
    return out


def _match_detail_names(blob) -> set[str]:
    """Player display names inside one match_detail.payload zlib-compressed JSON blob."""
    if blob is None:
        return set()
    raw_bytes = bytes(blob) if isinstance(blob, (bytes, bytearray, memoryview)) else str(blob).encode("utf-8")
    if not raw_bytes:
        return set()
    dec = zlib.decompressobj()
    unpacked = dec.decompress(raw_bytes, _MAX_DETAIL_BYTES + 1)
    if len(unpacked) > _MAX_DETAIL_BYTES or dec.unconsumed_tail:
        raise ValueError("match_detail payload exceeds size cap")
    data = json.loads(unpacked.decode("utf-8"))
    if not isinstance(data, dict):
        return set()
    out: set[str] = set()
    for list_key in ("players", "boost_players", "heat_players", "marks"):
        items = data.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    _add_name(out, item.get("name"))
    goals = data.get("goals")
    if isinstance(goals, list):
        for goal in goals:
            if isinstance(goal, (list, tuple)) and len(goal) >= 2:
                _add_name(out, goal[1])
    return out


def player_names(db_path) -> tuple[list[str], str]:
    """The distinct display names in the database at `db_path`, opened read-only, and a note ("" when read).
    No database file or an unreadable one: no names and a note for the manifest (a broken database is when the
    zip matters most, so it still goes out; the manifest says the names were not read)."""
    path = Path(db_path)
    if not path.is_file():
        return [], f"no database at {path.name}"
    names: set[str] = set()
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            cols = {}
            for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                cols[table] = {row[1] for row in con.execute(f"PRAGMA table_info('{table}')")}
            for table, col in _NAME_COLUMNS:
                if col in cols.get(table, ()):
                    for (val,) in con.execute(f"SELECT DISTINCT {col} FROM {table}"):
                        _add_name(names, val)
            if "entry" in cols.get("psynet_matches", ()):
                for (raw,) in con.execute("SELECT entry FROM psynet_matches WHERE entry IS NOT NULL"):
                    try:
                        names.update(_psynet_entry_names(raw))
                    except (ValueError, TypeError) as exc:
                        warn("diagnostics", exc, "psynet_matches.entry names", once="diagnostics-psynet-names")
            if "payload" in cols.get("match_detail", ()):
                for (blob,) in con.execute("SELECT payload FROM match_detail WHERE payload IS NOT NULL"):
                    try:
                        names.update(_match_detail_names(blob))
                    except (ValueError, TypeError, zlib.error, UnicodeDecodeError) as exc:
                        warn("diagnostics", exc, "match_detail.payload names", once="diagnostics-detail-names")
        finally:
            con.close()
    except sqlite3.Error as exc:
        warn("diagnostics", exc, f"display names from {path.name}", once="diagnostics-names")
        return [], f"not read from {path.name} ({type(exc).__name__}: {exc}); names in the logs stay"
    return sorted(names), ""


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def _engine_logs(log_dir: Path, today: _dt.date) -> list[Path]:
    """engine-YYYYMMDD.txt of the last DAYS days, oldest first."""
    first = today - _dt.timedelta(days=DAYS - 1)
    found = []
    try:
        entries = list(log_dir.iterdir()) if log_dir.is_dir() else []
    except OSError as exc:
        raise OSError(f"engine log folder unreadable: {exc}") from exc
    for f in entries:
        m = _ENGINE_LOG.match(f.name)
        if not m or not f.is_file():
            continue
        try:
            day = _dt.datetime.strptime(m.group(1), "%Y%m%d").date()
        except ValueError as exc:  # an engine-99999999.txt is no day file: never added
            warn("diagnostics", exc, f"log name {f.name}", once="diagnostics-log-name")
            continue
        if first <= day <= today:
            found.append((day, f))
    return [f for _, f in sorted(found)]


def _crash_logs(state_dir: Path) -> list[Path]:
    folder = state_dir / "logs"
    if not folder.is_dir():
        return []
    return sorted(f for f in folder.glob("crash-*.txt") if f.is_file())


def default_build_info() -> Path | None:
    """The shipped build_info.json: <_MEIPASS>\\backpost frozen, the package folder in dev; None when absent."""
    base = Path(getattr(sys, "_MEIPASS", "")) / "backpost" if getattr(sys, "frozen", False) else Path(__file__).parent
    path = base / "build_info.json"
    return path if path.is_file() else None


def build(dest_folder, now=None, *, state_dir, data_dir, user_name, home, checks: str = "",
          config_path=None, build_info=None, db_path=None, names=(), path_roots=()) -> Path:
    """Write the diagnostics zip into `dest_folder` and return its path (module docstring). `now` is a local
    datetime (the name and the 7 days), `checks` the text of checks.txt, `config_path` defaults to
    <data_dir>\\config.yaml, `build_info` to default_build_info(), `db_path` (the display names) to backpost.db beside the config;
    `names` adds display names and `path_roots` adds custom absolute path roots to redact. Raises OSError when the zip can't be written."""
    now = now or _dt.datetime.now()
    state_dir, data_dir, dest = Path(state_dir), Path(data_dir), Path(dest_folder)
    config_path = Path(config_path) if config_path else data_dir / "config.yaml"
    build_info = Path(build_info) if build_info else default_build_info()
    db_path = Path(db_path) if db_path else config_path.parent / brand.DB_NAME
    members: list[tuple[str, str]] = []  # (name, redacted text), in zip order
    notes: list[str] = []
    found, note = player_names(db_path)
    if note:
        notes.append(f"display names: {note}")
    extra_names = config_and_local_names(config_path, logs_dir=data_dir / "logs")
    auto_roots = filter_custom_roots(
        [state_dir, data_dir, config_path.parent, db_path.parent,
         *config_path_roots(config_path), *(os.environ.get(k, "") for k in _ONEDRIVE_ENV_VARS)],
        home=home,
    )
    all_roots = [*auto_roots, *path_roots]
    red = Redactor(user_name, home, [*found, *extra_names, *names], path_roots=all_roots)

    engine = []
    for f in _engine_logs(data_dir / "logs", now.date()):
        try:
            engine.append((f.name, red.text(_read(f))))
        except OSError as exc:
            notes.append(f"left out (unreadable): {f.name}: {exc.strerror or type(exc).__name__}")
    others = []
    for f in _crash_logs(state_dir):
        try:
            others.append((f.name, red.text(_read(f))))
        except OSError as exc:
            notes.append(f"left out (unreadable): {f.name}: {exc.strerror or type(exc).__name__}")
    if build_info is not None and build_info.is_file():
        try:
            others.append(("build_info.json", red.text(_read(build_info))))
        except OSError as exc:
            notes.append(f"left out (unreadable): build_info.json: {exc.strerror or type(exc).__name__}")
    if config_path.is_file():
        try:
            others.append(("config.yaml", red.text(app_settings.strip_secret_lines(_read(config_path)))))
        except OSError as exc:
            notes.append(f"left out (unreadable): config.yaml: {exc.strerror or type(exc).__name__}")
    else:
        notes.append("left out (missing): config.yaml")
    others.append(("checks.txt", red.text(checks or "No check results yet.\n")))

    def size(items):
        return sum(len(text.encode("utf-8")) for _, text in items)

    while engine and size(engine) + size(others) > SIZE_CAP:
        name, _ = engine.pop(0)  # the oldest engine log leaves first
        notes.append(f"left out (size cap {SIZE_CAP // (1024 * 1024)} MB): {name}")
    members = engine + others

    lines = [f"{brand.NAME} diagnostics {now:%Y-%m-%d %H:%M:%S}", "", "files:"]
    lines += [f"  {name}  {len(text.encode('utf-8'))} bytes" for name, text in members]
    lines += ["", "redaction:", f"  account ids: {len(red.tags)} distinct, {red.ids} replaced",
              f"  user name, user folders and paths: {red.users} replaced",
              f"  player display names: {len(red.players)} distinct, {red.names} replaced",
              f"  secrets: {red.secrets} replaced"]
    if notes:
        lines += ["", "notes:"] + [f"  {n}" for n in notes]
    members.append(("manifest.txt", "\n".join(lines) + "\n"))

    dest.mkdir(parents=True, exist_ok=True)
    stem = f"{brand.NAME}-diagnostics-{now:%Y%m%d-%H%M%S}"
    target = dest / f"{stem}.zip"
    n = 1
    while target.exists():
        n += 1
        target = dest / f"{stem}-{n}.zip"
    part = target.with_name(target.name + ".part")
    try:
        with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, text in members:
                zf.writestr(name, text.encode("utf-8"))
        os.replace(part, target)
    except OSError:
        try:
            part.unlink(missing_ok=True)
        except OSError as cleanup:
            raise OSError(f"zip write failed; the part file stays: {cleanup}") from cleanup
        raise
    return target


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def downloads_dir() -> Path:
    """The Downloads known folder (follows a moved folder); ~\\Downloads when Windows can't say."""
    fallback = Path.home() / "Downloads"
    if sys.platform != "win32":
        return fallback
    guid = _GUID.from_buffer_copy(uuid.UUID(FOLDERID_DOWNLOADS).bytes_le)
    out = ctypes.c_wchar_p()
    hr = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
    try:
        return Path(out.value) if hr == 0 and out.value else fallback
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)


def copy_file_to_clipboard(path, run=subprocess.run) -> str | None:
    """Put `path` on the clipboard as a file (Explorer's Copy). None on success, else the reason in short words."""
    env = dict(os.environ, **{CLIP_ENV: str(path)})
    try:
        proc = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    f"Set-Clipboard -Path $env:{CLIP_ENV}"],
                   env=env, capture_output=True, timeout=20, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace") if isinstance(proc.stderr, bytes) else str(proc.stderr)
        return f"powershell exit {proc.returncode}: {err.strip()[:200]}"
    return None
