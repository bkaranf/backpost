"""The "Copy diagnostics" zip. Everything stays on the PC: nothing here uploads, mails or opens a socket.

`build` writes `<NAME>-diagnostics-<YYYYMMDD-HHMMSS>.zip` into a folder with only these members:
- `engine-YYYYMMDD.txt` of the last DAYS UTC days (from `<data_dir>\\logs`),
- `crash-*.txt` (from `<state dir>\\logs`, written by packaging/entry.py `_crash_log`),
- `build_info.json` when found, `config.yaml` as config_redact shows it (no secret line, no name, no custom folder),
- `checks.txt` (the last check results the caller passes), `system.txt` (system_facts: Windows, screens, disk, the
  small state files) and `manifest.txt` (members, sizes, redaction counts).
Never the database, replays, tokens, keys or any other file. Every text member is redacted first (`Redactor`): account
ids become `<id-1>`, `<id-2>`, ... (one tag per id across all members), the Windows user name and user folders
(including names with spaces) become `<user>`, `OneDrive - <Org>` folders become `OneDrive - <org>`, custom path roots
become `<path>` (in the logs, checks.txt and system.txt every path outside the usual folders does), and secret shapes
(auth schemes, JWTs, GitHub/AWS keys, private key blocks, secret key-value pairs) become `<secret>`. Player display
names (every name column and stored `psynet_matches.entry` and `match_detail.payload` payloads in the database,
read-only, the names in config.yaml and its .bak, plus the names the caller passes) become "Player 1", "Player 2", ...
(one placeholder per name across all members; whole words, case kept; names shorter than NAME_MIN_LEN or equal to a tag
word stay). When names could not be read, `Built.names_left` is True and the manifest says so. The log lines of older
versions that name the program in front say "another app". SIZE_CAP bytes of members at most: each file is cut to the
space left before it is read, the newest lines of the newest files stay, and the manifest names what left.
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import json
import os
import re
import sqlite3
import sys
import time
import zipfile
import zlib
from ctypes import wintypes
from pathlib import Path
from typing import NamedTuple

from backpost import brand, config_redact, fsutil, opener, paths, system_facts
from backpost.config_redact import normalize_root
from backpost.db import readonly_uri
from backpost.logutil import warn

DAYS = 7  # engine logs of the last 7 UTC days (today included), by the date in the file name
SIZE_CAP = 25 * 1024 * 1024  # bytes of member text in one zip, the manifest included
CRASH_CAP = 5 * 1024 * 1024  # the share of the crash files; a full engine log (20 MB a day) fits beside it
CRASH_FILES = 20
SMALL_CAP = 256 * 1024  # bytes of build_info.json, checks.txt or system.txt
MANIFEST_ROOM = 64 * 1024  # kept free for manifest.txt, whose lines are bounded by DAYS and CRASH_FILES
MIN_PART = 64 * 1024  # a log cut shorter than this tells nothing: it is left out
FOLDERID_DOWNLOADS = "{374DE290-123F-4565-9164-39C4925E467B}"
DONE_TEXT = "Saved to Downloads and copied. Attach it to a GitHub bug report."
NAMES_LEFT_TEXT = "Saved to Downloads, but not copied. Some player names may still be in the zip."
CLIP_TRIES, CLIP_WAIT_S = 20, 0.1  # one program holds the clipboard at a time; most let go within milliseconds
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002  # SetClipboardData takes only a movable block
HWND_MESSAGE = -3  # the parent of a window that is never drawn and gets no broadcast

NAME_MIN_LEN = 3  # a 1 or 2 letter name would hit "OK", "id" and the like in every line
_TAG_WORDS = {"epic", "steam", "user", "player", "secret", "org", "onedrive", "path", "hidden"}  # never a name: the tags and placeholders use them
# Every display name column in backpost.db (backpost/db.py); a missing table or column is skipped
_NAME_COLUMNS = (("stat_values", "player_name"), ("live_scoreboard", "player_name"),
                 ("live_statfeed", "player_name"), ("live_statfeed", "other_name"), ("live_goals", "scorer_name"),
                 ("live_goals", "assister_name"), ("live_goals", "last_touch_name"), ("live_cars", "player_name"),
                 ("live_cars", "attacker_name"), ("live_hits", "player_name"),
                 ("live_crossbars", "last_touch_name"))
_MAX_DETAIL_BYTES = 16 * 1024 * 1024  # cap decompressed match_detail.payload to guard against corrupt blobs
_ONEDRIVE_ENV_VARS = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
_STANDARD_USER_FOLDERS = frozenset({"appdata", "desktop", "documents", "downloads", "onedrive"})
_USERS_PREFIX = re.compile(r"^[A-Za-z]:[\\/]+Users[\\/]+[^\\/]+(?:[\\/]+([^\\/]+))?", re.IGNORECASE)
_ONEDRIVE_ORG = re.compile(
    r"\b(?P<od>OneDrive)[ \t]++-[ \t]++(?!<org>(?![\w]))"
    r"(?:[^\\/:\*\?\"<>|\r\n']++(?=[\\/])|[^\\/:\*\?\"<>|\r\n'\"()\[\]{};]++)",
    re.IGNORECASE,
)
_LEADING_WORD = re.compile(r"[^\W_]+")  # without "_", which joins a name to other words in a file name
_ENGINE_LOG = re.compile(r"^engine-(\d{8})\.txt$")
# One pass, in this order: the Stats API form, the prefixed ids, then the bare ids
_IDS = re.compile(
    r"\b(?P<sp>Epic|Steam)\|(?P<sid>[^|\s]+)\|(?P<sn>\d+)"
    r"|\b(?P<ep>Epic):(?P<eid>[0-9a-fA-F]{8,})(?![0-9A-Za-z])"
    r"|\b(?P<stp>Steam):(?P<stid>\d{5,20})(?!\d)"
    rf"|(?<![0-9A-Za-z])(?P<hex>{config_redact.EPIC_ID})(?![0-9A-Za-z])"
    rf"|(?<!\d)(?P<steam>{config_redact.STEAM_ID})(?!\d)")
# The rest of a longer folder name behind a known one, up to its slash: " Box" of D:\Team Box\x when D:\Team is known.
# It ends on no space, quote or bracket: the slash behind one of these starts another path, which has to be seen.
_NAME_REST = r"(?:(?=[^\w\\/])[^\\/:\"<>|\r\n]*[^\s\\/:\"<>|'(\[{=,;](?=[\\/]))?"
# The folders of the user folder whose name says nothing about the player, also at the end of a sentence
_USUAL_IN_HOME = (rf"(?:{'|'.join(sorted(_STANDARD_USER_FOLDERS))})(?: - <org>)?"
                  r"(?![^\s\\/\"':,;.)\]}<>|]|\.\w| [^\\/:\"<>|\r\n]*[\\/])")
# A path from its drive, its share or its own folder in the user folder to the end of its line, a double quote or ": ",
# which no folder name holds. Nothing tells where a folder name with spaces ends inside a sentence, so the rest of the
# sentence goes with it. A drive alone ("D:\") names nobody and stays.
_LEFT_PATH = (r"(?:(?<![A-Za-z])[A-Za-z]:[\\/]++(?=[^\s\":])|(?<![\w>):\\/])[\\/]{2,}(?=[\w.?])"
              rf"|<user>[\\/]++(?=[^\s\":])(?!{_USUAL_IN_HOME}))(?:[^\":\r\n]|:(?!\s|$))*")
# Older versions wrote opener.window_desc of the window in front in these lines, and the zip of an updated app still takes
# their logs
_FRONT_LINE = re.compile(
    r"(?P<head>\b(?:debrief: (?:another app in front \(|chord gave the front back to |chord front back to "
    r"|focus back to |focus back refused \(|focus kept by |blur kept the sheet \(front "
    r"|page close \([^)\r\n]*\) front |hidden \(foreground\) )|report: chord opens the report \(front ))"
    r"(?P<desc>[^\r\n]*?)(?P<tail>\), hide in [^\r\n]*| failed \([^\r\n]*|\))?(?=\r?$)", re.MULTILINE)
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
        norm = normalize_root(path)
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
        # First word (or first character, for a name that starts with a sign) -> its names by length, the longest first.
        # A look-up per word and length costs the same for 10 names and for 10,000, also when all start with one team
        # tag; one pattern of every name does not.
        self._names: dict[str, dict[int, set[str]]] = {}
        for n in names:
            word = _LEADING_WORD.match(n)
            self._names.setdefault(word.group() if word else n[0], {}).setdefault(len(n), set()).add(n)
        signs = "".join(re.escape(head) for head in self._names if not _LEADING_WORD.match(head))
        self._name_starts = re.compile(r"(?<![^\W_])(?:[^\W_]+" + (f"|[{signs}]" if signs else "") + ")")
        roots_by_key: dict[str, str] = {}
        for root in path_roots or ():
            norm = normalize_root(root)
            if norm:
                roots_by_key.setdefault(_norm_key(norm), norm)
        ordered_roots = sorted(roots_by_key.values(), key=lambda r: (-len(r), r))
        self._roots = (re.compile("|".join(f"(?:{_path_regex(r)}{_NAME_REST})" for r in ordered_roots), re.IGNORECASE)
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
            user_res.append(_path_regex(home_str) + _NAME_REST)
        for uname in user_names:
            user_res.append(r"[A-Za-z]:[\\/]+Users[\\/]+" + re.escape(uname) + r"(?![\w])" + _NAME_REST)
        # Other Windows user folders, including names with spaces when closed by a matching slash or quote.
        user_res.append(r"[A-Za-z]:\\++Users\\++(?!<user>)[^\\/:\*\?\"<>|\r\n';=()\[\]{}]++(?=\\)")
        user_res.append(r"[A-Za-z]:/++Users/++(?!<user>)[^\\/:\*\?\"<>|\r\n';=()\[\]{}]++(?=/)")
        user_res.append(r"[A-Za-z]:[\\/]++Users[\\/]++(?!<user>)[^\\/:\*\?\"<>|\r\n'\";=()\[\]{}]++(?=['\"])")
        user_res.append(r"[A-Za-z]:[\\/]++Users[\\/]++(?!<user>)[^\\/\s:*?\"<>|']++")
        self._user = re.compile("|".join(f"(?:{r})" for r in user_res), re.IGNORECASE)
        words = "|".join(re.escape(uname) for uname in user_names if uname.lower() not in _TAG_WORDS)
        # The user name outside a path; a placeholder is matched first, so a user called "id" breaks no <id-1>
        self._user_word = (re.compile(rf"<(?:id-\d+|path|secret|user|org)>|(?<!\w)(?P<user>{words})(?!\w)",
                                      re.IGNORECASE) if words else None)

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

    def _player(self, name: str) -> str:
        if name not in self.players:
            self.players[name] = f"Player {len(self.players) + 1}"
        self.names += 1
        return self.players[name]

    def _name_spans(self, text: str) -> list[tuple[int, int, str]]:
        """(start, end, display name) of each name that stands as whole words in `text`, the longest at each start, and
        (start, end, "") of the Windows user name, by start."""
        spans = [] if self._user_word is None else [
            (*m.span(), "") for m in self._user_word.finditer(text) if m.group("user")]
        for m in self._name_starts.finditer(text) if self._names else ():
            start = m.start()
            for length, names in self._names.get(m.group(), {}).items():
                end = start + length
                name = text[start:end]
                if name in names and not _LEADING_WORD.match(text, end):
                    spans.append((start, end, name))
                    break
        return sorted(spans)

    def _hide_names(self, text: str) -> str:
        """`text` with a placeholder for each display name and each Windows user name. Names that overlap go as one, so
        no part of either stays: the longest gives the placeholder, and the user name wins a tie."""
        joined: list[tuple[int, int, int, str]] = []  # start, end, length of the longest name, that name
        for start, end, name in self._name_spans(text):
            length = end - start
            if joined and start < joined[-1][1]:
                first, last, longest, lead = joined.pop()
                if (longest, not lead) >= (length, not name):
                    length, name = longest, lead
                start, end = first, max(last, end)
            joined.append((start, end, length, name))
        out: list[str] = []
        done = 0
        for start, end, _, name in joined:
            if not name:
                self.users += 1
            out += (text[done:start], self._player(name) if name else "<user>")
            done = end
        return "".join(out) + text[done:] if out else text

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
        return self._hide_names(text)  # after the secrets: a name such as "Bearer" would hide what marks one

    def log(self, text: str, usual=()) -> str:
        """every_path of an engine or crash log, with no program name in the lines on the window in front."""
        return self.every_path(_FRONT_LINE.sub(
            lambda m: m["head"] + opener.front_words(m["desc"]) + (m["tail"] or ""), text), usual)

    def every_path(self, text: str, usual=()) -> str:
        """`text` redacted, then each path left in it hidden whole, except in a folder of `usual`. For facts that can be
        older than the settings: a log, a check or a state file can still name a folder that the player has moved."""
        roots = "|".join(_path_regex(str(root)) for root in usual)
        kept = rf"(?P<usual>(?:{roots})(?=[\\/\"']|: | \(|\s*$))|" if roots else "(?P<usual>(?!))|"
        return re.sub(kept + _LEFT_PATH, lambda m: m.group() if m.group("usual") else self._root_sub(m),
                      self.text(text), flags=re.IGNORECASE | re.MULTILINE)


def _add_name(names: set[str], value) -> None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            names.add(text)


def _psynet_entry_names(raw) -> set[str]:
    """Player display names inside one psynet_matches.entry JSON string."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("psynet_matches entry is not an object")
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
    raw_bytes = bytes(blob) if isinstance(blob, (bytes, bytearray, memoryview)) else str(blob).encode("utf-8")
    dec = zlib.decompressobj()
    unpacked = dec.decompress(raw_bytes, _MAX_DETAIL_BYTES + 1)
    if len(unpacked) > _MAX_DETAIL_BYTES or dec.unconsumed_tail:
        raise ValueError("match_detail payload exceeds size cap")
    data = json.loads(unpacked.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("match_detail payload is not an object")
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
    """The distinct display names in the database at `db_path`, opened read-only, and a note ("" when all were read).
    A broken database is when the zip matters most, so it still goes out: the names read before the fault count, and
    the note says what was not read. No database file: no names and a note."""
    path = Path(db_path)
    if not fsutil.is_file(path):
        return [], f"no database at {path.name}"
    names: set[str] = set()
    broken = 0  # stored matches whose names could not be read
    try:
        con = sqlite3.connect(readonly_uri(path), uri=True, timeout=5)
        try:
            cols = {}
            for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                cols[table] = {row[1] for row in con.execute(f"PRAGMA table_info('{table}')")}
            for table, col in _NAME_COLUMNS:
                if col in cols.get(table, ()):
                    for (val,) in con.execute(f"SELECT DISTINCT {col} FROM {table}"):
                        _add_name(names, val)
            for table, col, read in (("psynet_matches", "entry", _psynet_entry_names),
                                     ("match_detail", "payload", _match_detail_names)):
                if col not in cols.get(table, ()):
                    continue
                for (stored,) in con.execute(f"SELECT {col} FROM {table} WHERE {col} IS NOT NULL"):
                    try:
                        names.update(read(stored))
                    except (ValueError, TypeError, RecursionError, zlib.error) as exc:
                        warn("diagnostics", exc, f"{table}.{col} names", once=f"diagnostics-{table}-names")
                        broken += 1
        finally:
            con.close()
    except sqlite3.Error as exc:
        warn("diagnostics", exc, f"display names from {path.name}", once="diagnostics-names")
        return sorted(names), f"not read from {path.name} ({type(exc).__name__}: {exc}); names in the logs stay"
    note = f"not read from {broken} stored matches of {path.name}; their names in the logs stay" if broken else ""
    return sorted(names), note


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
    """crash-*.txt, the last written first."""
    folder = state_dir / "logs"
    found = []
    for f in folder.glob("crash-*.txt") if folder.is_dir() else ():
        try:
            if f.is_file():
                found.append((f.stat().st_mtime, f.name, f))
        except OSError as exc:  # a start of the app can roll or remove one at any time
            warn("diagnostics", exc, f"crash file {f.name}", once="diagnostics-crash-file")
    return [f for *_, f in sorted(found, reverse=True)]


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _last_lines(data: bytes, room: int) -> bytes:
    """The whole lines at the end of `data` that fit in `room` bytes."""
    if len(data) <= room:
        return data
    return data[data.find(b"\n", len(data) - room - 1) + 1:] if b"\n" in data[len(data) - room - 1:] else b""


def _newest(path: Path, room: int) -> tuple[str, bool]:
    """(text, cut): the file at `path`, or its newest whole lines when it is over `room` bytes. Only that part is read
    from the disk. A key block that the cut opened goes whole: without its first line no pattern would know it."""
    with open(path, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - room - 1))
        data = fh.read(min(size, room + 1))
    text = _last_lines(data, room).decode("utf-8", errors="replace")
    if size > room:
        mark = _PEM_MARK.search(text)
        if mark and mark.group("kind") == "END":
            text = text[mark.end():]
    return text, size > room


def _take(files: list[Path], room: int, red: Redactor, notes: list[str], usual_roots=()) -> list[tuple[str, str]]:
    """(name, redacted text) of the logs `files`, the newest first, until `room` bytes are full. `notes` gets one line
    for each cut or unreadable file and one for all the files left out."""
    limit = f"size limit {SIZE_CAP // (1024 * 1024)} MB"
    taken: list[tuple[str, str]] = []
    left_out: list[str] = []
    for f in files:
        try:
            if left_out or room < min(MIN_PART, f.stat().st_size):
                left_out.append(f.name)
                continue
            text, was_cut = _newest(f, room)
        except OSError as exc:
            notes.append(f"left out (unreadable): {f.name}: {exc.strerror or type(exc).__name__}")
            continue
        text = red.log(text, usual_roots)
        if _size(text) > room:  # a placeholder can be longer than the name it hides
            text, was_cut = _last_lines(text.encode("utf-8"), room).decode("utf-8"), True
        if was_cut:
            notes.append(f"cut ({limit}): {f.name} holds its newest lines only")
        room -= _size(text)
        taken.append((f.name, text))
    if left_out:
        notes.append(f"left out ({limit}): {', '.join(left_out)}")
    return taken


def default_build_info() -> Path | None:
    """The shipped build_info.json: <_MEIPASS>\\backpost frozen, the package folder in dev; None when absent."""
    base = Path(getattr(sys, "_MEIPASS", "")) / "backpost" if getattr(sys, "frozen", False) else Path(__file__).parent
    path = base / "build_info.json"
    return path if path.is_file() else None


class Built(NamedTuple):
    path: Path
    names_left: bool  # some player names could not be read, so the zip can still show them


def build(dest_folder, now=None, *, state_dir, data_dir, user_name, home, checks: str = "",
          config_path=None, build_info=None, db_path=None, names=(), path_roots=(), usual_roots=(),
          names_problem: str = "") -> Built:
    """Write the diagnostics zip into `dest_folder` (module docstring). `now` is a local datetime, or one with its
    zone (the name), `checks` the text of checks.txt, `config_path` defaults to <data_dir>\\config.yaml, `build_info`
    to default_build_info(), `db_path` (the display names) to backpost.db beside the config; `names` adds display names
    and `path_roots` adds custom absolute path roots to redact; the logs, checks.txt and system.txt hide every other path
    too, except in a folder of `usual_roots`; `names_problem` says which names the caller could not read. Raises OSError
    when the zip can't be written."""
    now = now or _dt.datetime.now()
    state_dir, data_dir, dest = Path(state_dir), Path(data_dir), Path(dest_folder)
    config_path = Path(config_path) if config_path else data_dir / "config.yaml"
    build_info = Path(build_info) if build_info else default_build_info()
    db_path = Path(db_path) if db_path else config_path.parent / brand.DB_NAME
    notes: list[str] = []
    unread: list[str] = [names_problem] if names_problem else []  # where names could not be read
    found, note = player_names(db_path)
    if note:
        notes.append(f"display names: {note}")
        if fsutil.is_file(db_path):
            unread.append(db_path.name)
    settings = None
    if fsutil.is_file(config_path):
        try:
            settings = config_redact.read(config_path)
        except OSError as exc:
            notes.append(f"left out (unreadable): config.yaml: {exc.strerror or type(exc).__name__}")
            unread.append("config.yaml")
    else:
        notes.append("left out (missing): config.yaml")
    known = [settings] if settings else []
    try:
        known.append(config_redact.read_backup(config_path))
        if known[-1].cut:
            unread.append("the end of config.yaml.bak")
    except OSError as exc:
        notes.append(f"names and folders not read from config.yaml.bak: {exc.strerror or type(exc).__name__}")
        unread.append("config.yaml.bak")
    auto_roots = filter_custom_roots(
        [state_dir, data_dir, config_path.parent, db_path.parent,
         *(root for facts in known for root in facts.roots), *(os.environ.get(k, "") for k in _ONEDRIVE_ENV_VARS)],
        home=home,
    )
    red = Redactor(user_name, home, [*found, *(name for facts in known for name in facts.names), *names],
                   path_roots=[*auto_roots, *path_roots])

    small: list[tuple[str, str]] = []
    if build_info is not None and build_info.is_file():
        try:
            small.append(("build_info.json", red.text(_newest(build_info, SMALL_CAP)[0])))
        except OSError as exc:
            notes.append(f"left out (unreadable): build_info.json: {exc.strerror or type(exc).__name__}")
    if settings is not None:
        small.append(("config.yaml", red.text(settings.text)))
        if not settings.valid:
            where = f" (line {settings.line})" if settings.line else ""
            notes.append(f"config.yaml is not valid YAML{where}; {config_redact.HIDDEN} stands for each value that can "
                         "be a name or a folder")
        if settings.cut:
            notes.append(f"cut: config.yaml is over {config_redact.READ_CAP // 1024} KB; only its start was read")
            unread.append("the end of config.yaml")
    facts_text = system_facts.text(state_dir=state_dir, data_dir=data_dir, db_path=db_path)
    for name, text in (("checks.txt", checks or "No check results yet.\n"), ("system.txt", facts_text)):
        small.append((name, _last_lines(red.every_path(text, usual_roots).encode("utf-8"), SMALL_CAP).decode("utf-8")))

    room = SIZE_CAP - MANIFEST_ROOM - sum(_size(text) for _, text in small)
    crash_files = _crash_logs(state_dir)
    crashes = _take(crash_files[:CRASH_FILES], min(CRASH_CAP, room), red, notes, usual_roots)
    if len(crash_files) > CRASH_FILES:
        notes.append(f"left out: {len(crash_files) - CRASH_FILES} older crash files")
    room -= sum(_size(text) for _, text in crashes)
    utc_day = now.astimezone(_dt.timezone.utc).date()  # the engine names its log by the UTC day
    engine = _take(_engine_logs(data_dir / "logs", utc_day)[::-1], room, red, notes, usual_roots)
    members = [*engine[::-1], *crashes[::-1], *small]

    lines = [f"{brand.NAME} diagnostics {now:%Y-%m-%d %H:%M:%S}", "", "files:"]
    lines += [f"  {name}  {_size(text)} bytes" for name, text in members]
    lines += ["", "redaction:", f"  account ids: {len(red.tags)} distinct, {red.ids} replaced",
              f"  user name, user folders and paths: {red.users} replaced",
              f"  player display names: {len(red.players)} distinct, {red.names} replaced",
              f"  secrets: {red.secrets} replaced"]
    if unread:
        lines.append(f"  warning: some player names can still be in this zip, not read: {', '.join(unread)}")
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
    return Built(target, bool(unread))


def downloads_dir() -> Path:
    """The Downloads known folder (follows a moved folder); ~\\Downloads when Windows can't say. In a sandbox,
    paths.sandbox_folder."""
    sandbox = paths.sandbox_folder("Downloads")
    if sandbox is not None:
        return sandbox
    fallback = Path.home() / "Downloads"
    if sys.platform != "win32":
        return fallback
    return paths.known_folder(FOLDERID_DOWNLOADS, "Downloads", required=False) or fallback


class _DROPFILES(ctypes.Structure):
    """The head of a CF_HDROP block (shlobj_core.h). `files` is the offset of the paths."""
    _fields_ = [("files", wintypes.DWORD), ("pt", wintypes.POINT), ("nc", wintypes.BOOL), ("wide", wintypes.BOOL)]


def _file_drop(path) -> bytes:
    """`path` as a CF_HDROP block: the head, the path in UTF-16, then the empty string that ends the list."""
    head = _DROPFILES(files=ctypes.sizeof(_DROPFILES), wide=True)
    return bytes(head) + (str(path) + "\0\0").encode("utf-16-le")


def _clipboard_calls():
    """(user32, kernel32) of this module's own, with the types of the clipboard calls: a handle cut to 32 bits is a
    wrong handle."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                       wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    return user32, kernel32


def copy_file_to_clipboard(path, sleep=time.sleep) -> str | None:
    """Put `path` on the clipboard as a file (Explorer's Copy). None on success, else the reason in short words. While
    another program holds the clipboard it tries again for CLIP_TRIES * CLIP_WAIT_S."""
    user32, kernel32 = _clipboard_calls()
    data = _file_drop(path)
    block, owner, opened = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data)), None, False
    try:
        at = kernel32.GlobalLock(block) if block else None
        if not at:
            return f"no memory for the clipboard (error {ctypes.get_last_error()})"
        ctypes.memmove(at, data, len(data))
        kernel32.GlobalUnlock(block)
        # EmptyClipboard makes the window of OpenClipboard the owner, and SetClipboardData is refused without one: an
        # open with no window would clear what the user has on the clipboard and then put nothing there
        owner = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, HWND_MESSAGE, None, None, None)
        if not owner:
            return f"no window for the clipboard (error {ctypes.get_last_error()})"
        for left in range(CLIP_TRIES - 1, -1, -1):
            opened = bool(user32.OpenClipboard(owner))
            if opened or not left:
                break
            sleep(CLIP_WAIT_S)
        if not opened:
            return f"another program holds the clipboard (error {ctypes.get_last_error()})"
        if not user32.EmptyClipboard() or not user32.SetClipboardData(CF_HDROP, block):
            return f"the clipboard refused the file (error {ctypes.get_last_error()})"
        block = None  # the clipboard owns it from here; a free would pull it away from the next paste
        return None
    finally:
        if opened:
            user32.CloseClipboard()
        if owner:
            user32.DestroyWindow(owner)
        if block:
            kernel32.GlobalFree(block)
