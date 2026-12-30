"""The "Your account" pick list for a first start with no account (reads only, writes nothing).

candidates() lists the Epic players the user may be (Epic ids only): the signed-in Epic account first, then the
players of the newest live match in backpost.db (live_scoreboard: every player the Stats API listed, stored with or without an owner id), then the
players of the newest .replay header in the replay folder. De-duplicated by id, at most MAX_CANDIDATES.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from pathlib import Path

from backpost import db, stat_list
from backpost.journal import READ_TIMEOUT_S
from backpost.logutil import warn

MAX_CANDIDATES = 8
SAVED_NOW = "Saved now"
SIGNED_IN = "Signed in to Epic"
LIVE = "Last live match"
REPLAY = "Last replay"
# The id forms of replay.remote_id_str and live.primary_to_player_id: "<Platform>:<value>"; a splitscreen guest
# ("...#1") is never an account
_ID = re.compile(r"^[A-Za-z0-9]+:[^\s#]+$")
# Backpost works with the Epic Games version only, so the user is an Epic account: only Epic ids are offered
_PLATFORM = {"epic": "Epic"}
_header_lock = threading.Lock()
_header_cache: dict = {}  # {"key": (path, size, mtime_ns), "players": [...]}: the newest replay's header, parsed once


def platform_of(player_id: str) -> str:
    """The platform word of an Epic id ("Epic:..." -> "Epic"); "" for any other form (never offered)."""
    head = str(player_id or "").split(":", 1)[0].strip().lower()
    return _PLATFORM.get(head, "")


def _usable(player_id: str) -> bool:
    return bool(_ID.match(str(player_id or ""))) and platform_of(player_id) != ""


def signed_in_player(account) -> dict | None:
    """The stored Epic sign-in ({account_id, display_name}, epic.account()) as a candidate, or None."""
    if not isinstance(account, dict):
        return None
    raw = str(account.get("account_id") or "").strip()
    if not raw:
        return None
    pid = raw if raw.startswith("Epic:") else f"Epic:{raw}"
    name = str(account.get("display_name") or "").strip() or "Epic account"
    return {"id": pid, "name": name, "platform": "Epic", "source": SIGNED_IN}


def live_players(con) -> list[dict]:
    """The players of the newest live match in live_scoreboard (the newest received_at), each with the name of its
    latest row; [] without a database, a table or a row. Raises on a busy or unreadable database."""
    if con is None:
        return []
    try:
        row = con.execute("SELECT match_key FROM live_scoreboard ORDER BY received_at DESC LIMIT 1").fetchone()
        if row is None:
            return []
        rows = con.execute("SELECT player, player_name, team, MAX(received_at) FROM live_scoreboard "
                           "WHERE match_key = ? GROUP BY player ORDER BY team, player_name", (row[0],)).fetchall()
    except sqlite3.OperationalError as exc:
        if stat_list.is_missing_table(exc):
            warn("roster", exc, "live roster read", once="roster.live")
            return []
        raise
    return [{"id": str(pid), "name": str(name or "") or str(pid), "platform": platform_of(pid), "source": LIVE}
            for pid, name, _team, _at in rows if _usable(pid)]


def newest_replay(folder, strict: bool = False) -> Path | None:
    """The newest .replay (by mtime) in `folder`, or None. `strict`: a folder that can't be read raises OSError; a
    missing one gives None. One scan, since isdir and glob answer "nothing there" for a folder that refuses the read."""
    if not folder:
        return None
    try:
        with os.scandir(folder) as entries:
            files = [e for e in entries if e.name.lower().endswith(".replay") and e.is_file()]
        return Path(max(files, key=lambda e: e.stat().st_mtime).path) if files else None
    except OSError as exc:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            return None
        warn("roster", exc, "replay folder scan", once="roster.scan")
        if strict:
            raise
        return None


def replay_players(folder, load_info=None, strict: bool = False) -> list[dict]:
    """The Epic players (no bots) of the newest .replay header in `folder`; the header of one file is parsed once. A
    replay that can't be read gives no players. `strict`: it raises, and the players of every platform count."""
    def listed(players: list[dict]) -> list[dict]:
        return [dict(p) for p in players if strict or _usable(p["id"])]

    path = newest_replay(folder, strict)
    if path is None:
        return []
    try:
        st = path.stat()
    except OSError as exc:
        warn("roster", exc, "replay stat", once="roster.stat")
        if strict:
            raise
        return []
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _header_lock:
        if _header_cache.get("key") == key and load_info is None:
            return listed(_header_cache["players"])
    if load_info is None:
        from backpost.replay import load_info
    try:
        info = load_info(path)
    except Exception as exc:  # a replay the parser cannot read gives no names
        warn("roster", exc, "replay header read", once="roster.header")
        if strict:
            raise
        return []
    players = [{"id": p.remote_id, "name": p.name or p.remote_id, "platform": platform_of(p.remote_id), "source": REPLAY}
               for p in sorted(info.players, key=lambda p: (p.team, p.name)) if not p.is_bot]
    with _header_lock:
        _header_cache.update(key=key, players=players)
    return listed(players)


def candidates(con, demos_folder, signed_in_account, load_info=None) -> list[dict]:
    """[{id, name, platform, source}]: the signed-in Epic account first (when present), then the newest live match's
    players, then the newest replay header's; de-duplicated by id (case ignored), at most MAX_CANDIDATES."""
    out: list[dict] = []
    seen: set[str] = set()
    signed = signed_in_player(signed_in_account)
    for player in ([signed] if signed else []) + live_players(con) + replay_players(demos_folder, load_info):
        key = player["id"].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(player)
        if len(out) >= MAX_CANDIDATES:
            break
    return out


# The account's newest match by its one row per match, then that match's name through the stat table's primary key. No
# index of the stat tables holds the player, so a read by the player alone goes through every row of every match.
_NAME_READS = (
    "SELECT player_name FROM live_scoreboard WHERE match_key = (SELECT match_guid FROM matches WHERE player_id = ?1 "
    "ORDER BY ended_at DESC LIMIT 1) AND player = ?1 AND TRIM(player_name) != '' ORDER BY received_at DESC LIMIT 1",
    "SELECT player_name FROM stat_values WHERE match_key = (SELECT COALESCE(match_guid, game_key) FROM games "
    "WHERE player_id = ?1 ORDER BY played_at DESC LIMIT 1) AND player = ?1 AND TRIM(player_name) != '' LIMIT 1",
)


def db_player_names(con, player_ids: list[str]) -> dict[str, str]:
    """{lower-case id: name} from the newest stored match of each account; an account without one is left out. A busy or
    unreadable database gives no names."""
    names: dict[str, str] = {}
    for pid in player_ids if con is not None else []:
        for read in _NAME_READS:
            try:
                row = con.execute(read, (pid,)).fetchone()
            except sqlite3.Error as exc:
                if not stat_list.is_missing_table(exc):
                    warn("roster", exc, "saved account name lookup", once="roster.saved_names")
                continue
            if row is not None:
                names[pid.lower()] = str(row[0]).strip()
                break
    return names


def saved_accounts(con, player_ids: list[str], demos_folder, signed_in_account, load_info=None) -> list[dict]:
    """Resolve each configured player_id to {id, name, platform, source: SAVED_NOW}, preserving config order."""
    ids = [str(pid).strip() for pid in (player_ids or []) if str(pid).strip()]
    if not ids:
        return []
    known_names: dict[str, str] = {}
    signed = signed_in_player(signed_in_account)
    if signed is not None:
        known_names[signed["id"].lower()] = signed["name"]
    known_names.update({k: v for k, v in db_player_names(con, ids).items() if k not in known_names})
    if any(pid.lower() not in known_names for pid in ids):
        for p in replay_players(demos_folder, load_info):
            known_names.setdefault(p["id"].lower(), p["name"])
    out: list[dict] = []
    seen: set[str] = set()
    for pid in ids:
        low = pid.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append({
            "id": pid,
            "name": known_names.get(low) or pid,
            "platform": platform_of(pid) or "Epic",
            "source": SAVED_NOW,
        })
    return out


def open_readonly(db_path, *, timeout: float = READ_TIMEOUT_S) -> sqlite3.Connection | None:
    """backpost.db opened read-only (no schema step, no file made); None when there is no database yet.
    Raises on a busy or unreadable database."""
    path = str(db_path or "")
    if not path or not os.path.isfile(path):
        return None
    return db.connect_readonly(path, timeout=timeout)
