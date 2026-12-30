"""The app's native Matches view: JSON for the match list and one match.
Every number comes from the report's own helpers (backpost/report.py), so the view and the report agree.
Read-only: nothing here writes the database or the reports folder, and nothing parses replay frames
(match_detail reads the stored detail; a missing one is queued for the rebuild child, match_store.request)."""
from __future__ import annotations

from pathlib import Path

from backpost import brand
from backpost import (benchmarks, db, focus, lobby_baseline, rank_benchmarks, report, report_fmt,
                      stat_list)
from backpost.debrief_ui import GC_REF_LABEL, known_goals
from backpost.guids import safe_guid
from backpost.game_clock import goal_clock_label
from backpost.timeutil import clock_text, span_text, try_local
from backpost.constants import AVERAGE_MIN_SECONDS
from backpost.journal import READ_TIMEOUT_S
from backpost.logutil import warn

LIST_SUMMARY_GAMES = 10   # the band above the list: the last N ranked games of each filter
DEFAULT_PAGE_SIZE = 30    # rows per page of Api.matches (whole sessions only; a session is never split)
MMR_PLAYLISTS = {10: "1v1", 11: "2v2", 13: "3v3"}  # Ranked Duel (10) is a ranked playlist with MMR
TEAM = {0: "blue", 1: "orange"}


def _rows(con, sql, args=()) -> list[dict]:
    cur = con.execute(sql, args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _report_url(game, reports_dir=None) -> str:
    """The in-app route of a game, '#match/<id>'; the app shell opens the match
    on it. No report file exists any more."""
    return f"#match/{int(game['id'])}"


def latest_game_id(db_path, *, timeout: float = READ_TIMEOUT_S) -> int | None:
    """The one "latest match" rule
    for Home's latest card, the tray and the overlay chord: the stored game played last by instant
    (timeutil.instant_key(played_at), id), read-only. None without a database file or a game; raises on a
    database read error."""
    from backpost import timeutil
    path = Path(db_path)
    if not path.is_file():
        return None
    con = db.connect_readonly(path, timeout=timeout)  # Never migrates; an old schema version is named once
    try:
        rows = con.execute("SELECT id, played_at FROM games").fetchall()
    finally:
        con.close()
    if not rows:
        return None
    best = max(rows, key=lambda r: (timeutil.instant_key(r[1]), int(r[0])))
    return int(best[0])


# The team size of each fixed-size playlist (report.PLAYLIST_NAMES ids). Private matches and tournaments vary.
PLAYLIST_MODES = report_fmt.PLAYLIST_MODES
playlist_label = report_fmt.playlist_label  # The one engine game label ("Ranked 3v3")
_MODE_WORDS = {f"{n}v{n}" for n in range(1, 5)}


def mode_of(playlist_id=None, team_size=None, live_mode=None) -> str | None:
    """The one game mode ("1v1", "2v2", "3v3"; "4v4" for Chaos): the playlist id first (PLAYLIST_MODES), then
    the replay's team size, then the live ledger's mode. Never "0v0" or "other": None when none of them knows."""
    try:
        found = PLAYLIST_MODES.get(int(playlist_id)) if playlist_id is not None else None
    except (TypeError, ValueError):  # silent: a bad id falls through to the team size
        found = None
    if found:
        return found
    try:
        size = int(team_size) if team_size is not None else 0
    except (TypeError, ValueError):  # silent: a bad size falls through to the live mode
        size = 0
    if 1 <= size <= 4:
        return f"{size}v{size}"
    text = str(live_mode or "").strip().lower()
    return text if text in _MODE_WORDS else None


def game_mode(game) -> str | None:
    """mode_of for a games row."""
    return mode_of(game.get("playlist_id"), game.get("team_size"))


RANKED_PLAYLISTS = {10, 11, 13}  # Was payload.RANKED_PLAYLISTS


def _playlist(game) -> str:
    """The game label of a games row (playlist_label: "Ranked 3v3", "Tournament 3v3", "Playlist <id> 2v2")."""
    return playlist_label(game["playlist_id"], game_mode(game))


ABANDONED = "Abandoned"
# The Matches list's "Stat that stood out" line of an abandoned game: it has no stat highlight (stat_highlights)
ABANDONED_LINE = "Match abandoned"


def abandoned_ids(con) -> set[int]:
    """Games whose live-ledger row (matches.game_id or the same MatchGuid) has outcome 'abandoned'
    (the owner left, the game cancelled the match, or its end was not seen; a forfeit is a win or a loss); empty
    without a ledger."""
    try:
        rows = con.execute("SELECT game_id, match_guid FROM matches WHERE outcome = 'abandoned'").fetchall()
        if not rows:
            return set()
        out: set[int] = set()
        direct = sorted({int(gid) for gid, _ in rows if gid is not None})
        for i in range(0, len(direct), 400):
            chunk = direct[i:i + 400]
            marks = ",".join("?" * len(chunk))
            out.update(int(r[0]) for r in con.execute(f"SELECT id FROM games WHERE id IN ({marks})", chunk))
        guids = {str(g).replace("-", "").upper() for _, g in rows if g}
        if guids:
            for gid, mg in con.execute("SELECT id, match_guid FROM games WHERE match_guid IS NOT NULL"):
                if str(mg).replace("-", "").upper() in guids:
                    out.add(int(gid))
        return out
    except Exception as exc:
        warn("matches", exc, "abandoned ids read")
        return set()


# A read game under constants.AVERAGE_MIN_SECONDS of play (a forfeit or another early end; owner 2026-12-11)
# keeps its stats, its result and its stand-out stat, but stays out of every average; its Matches row says so once
SHORT_NOTE = (f"Not in your averages: under {int(AVERAGE_MIN_SECONDS) // 60}:{int(AVERAGE_MIN_SECONDS) % 60:02d} "
              f"of play")


def short_ids(con) -> set[int]:
    """Games read with under constants.AVERAGE_MIN_SECONDS of play (games.duration_s; no length is a full game):
    out of every average (Progress, Trends, the band block, the usual a stand-out stat is measured against, the
    session means), never out of a W-L count. Empty when it cannot be read (logged)."""
    try:
        return {int(gid) for (gid,) in con.execute("SELECT id FROM games WHERE duration_s < ?",
                                                    (AVERAGE_MIN_SECONDS,))}
    except Exception as exc:
        warn("matches", exc, "short games read", once="matches-short-read")
        return set()


def average_out(con, abandoned=None) -> set[int]:
    """The games out of every average: the abandoned ones (`abandoned`, else abandoned_ids) and the short ones
    (short_ids)."""
    return set(abandoned_ids(con) if abandoned is None else abandoned) | short_ids(con)


def _result(game, abandoned=frozenset()) -> str:
    """'Win' / 'Loss'; 'Abandoned' (no W/L, left out of every W-L count) for an abandoned game."""
    if game.get("id") in abandoned:
        return ABANDONED
    return "Win" if game["won"] else "Loss"


def wins_losses(results) -> tuple[int, int]:
    """(wins, losses) of result words; 'Abandoned' counts in neither."""
    results = list(results)
    return sum(1 for r in results if r == "Win"), sum(1 for r in results if r == "Loss")


def tracked_playlists(cfg) -> set:
    """cfg.playlists (the analysed playlists), else DEFAULT_PLAYLISTS (names never decide what counts)."""
    from backpost.constants import DEFAULT_PLAYLISTS
    found = getattr(cfg, "playlists", None) if cfg is not None else None
    return set(found) if found else set(DEFAULT_PLAYLISTS)


def _part_of_day(hour: int) -> str:
    return "morning" if 5 <= hour < 12 else "afternoon" if 12 <= hour < 17 else "evening" if hour >= 17 else "night"


def _day(when, now=None) -> str:
    """A session's day as every surface writes it (debrief.day_text, the twin of format.ts dateShort):
    'Wed 25 Nov', the year only when it is not this year."""
    from backpost.debrief import day_text
    return day_text(when, now)


def _label_sessions(groups: list[dict]) -> None:
    """Each session's label from its first match (oldest first, `at`: its first played_at or live end): its day; two
    sessions on one day get the part of the day (else the time) to tell them apart. One wording for table, rail and
    the match hero."""
    days: dict[str, int] = {}
    parts: dict[str, int] = {}
    for s in groups:
        start = s["at"]
        days[_day(start)] = days.get(_day(start), 0) + 1
        part = f"{_day(start)}, {_part_of_day(start.hour)}"
        parts[part] = parts.get(part, 0) + 1
    for s in groups:
        start = s["at"]
        label = _day(start)
        if days[label] > 1:
            part = f"{label}, {_part_of_day(start.hour)}"
            label = part if parts[part] == 1 else f"{label}, from {clock_text(start)}"
        s["label"] = label


def _own_refs(con):
    """get(playlist, player_id, band=None): the own band reference of the account that played the match, or None
    (benchmarks.own_reference), read once per playlist, account and band."""
    cache: dict = {}

    def get(playlist, player_id=None, band=None):
        key = (playlist, player_id, band)
        if key not in cache:
            cache[key] = benchmarks.own_reference(con, playlist, band=band, player_id=player_id)
        return cache[key]
    return get


GC_WORDS = "GC average"  # The GC fallback in words on a live-only row


def _live_number(text) -> float | None:
    """A stored live row's shown value ('49 km/h', '11%', '64') back as a display-unit number."""
    import re
    m = re.match(r"\s*(-?[\d,]+(?:\.\d+)?)", str(text or "").replace("−", "-"))
    return float(m.group(1).replace(",", "")) if m else None


def _live_reference(rows, line, playlist, band) -> list[dict]:
    """A live-only match's rows judged against the own band's median when
    the band file has one for its playlist (named by the band, 'Champion'), else the stored GC rows labelled
    'GC average' in words. The band rows are rebuilt by the live sheet's own builder (debrief_ui.live_rows) from the
    stored line and shown values."""
    from backpost import debrief_ui
    values = {}
    stored = {r.get("metric"): r for r in rows}
    for metric in ("avg_speed", "percent_supersonic_speed"):
        shown = _live_number(stored.get(metric, {}).get("value"))
        if shown is not None:
            values[metric] = shown / report.UU_TO_KMH if metric == "avg_speed" else shown
    # The live sheet shows counts only, the live-only card keeps the stored rate rows
    medians = {m: v for m, v in ((band or {}).get("values") or {}).items()
               if m in debrief_ui.LIVE_RATES + debrief_ui.LIVE_METRICS}
    if medians and isinstance(playlist, int):
        rebuilt = {r["metric"]: r for r in debrief_ui.live_rows(values, line or {}, playlist, rates=True,
                                                                band={"label": band["label"], "values": medians})}
        out = []
        for row in rows:
            new = rebuilt.get(row.get("metric"))
            if new is not None and row.get("metric") in medians and new["ref_label"] == band["label"]:
                # The score's and the counts' axis holds the reference, so the bar moves with the new tick (the
                # exact value of the stored line); a line without the value keeps the stored bar (the rates always)
                exact = row["metric"] in debrief_ui.LIVE_METRICS and new["bar"] is not None
                keys = ("ref", "ref_label", "delta", "status", "tick") + (("bar",) if exact else ())
                row = {**row, **{k: new[k] for k in keys}}
            elif row.get("ref_label") == GC_REF_LABEL:
                row = {**_shown_delta(row), "ref_label": GC_WORDS}
            out.append(row)
        return out
    return [{**_shown_delta(row), "ref_label": GC_WORDS} if row.get("ref_label") == GC_REF_LABEL else row
            for row in rows]


def _shown_delta(row: dict) -> dict:
    """A stored live row's gap re-worked from its shown value and reference (older files stored the
    relative percent); a small count keeps its '<value> vs <ref>' text."""
    delta = row.get("delta")
    if not isinstance(delta, str) or " vs " in delta or delta == "\u2013":  # the placeholder dash, not a score
        return row
    gap = report.shown_gap(row.get("metric"), row.get("value"), row.get("ref"))
    return {**row, "delta": gap} if gap is not None else row


def kept_metric(metric) -> bool:
    """A games-column metric ('percent_supersonic_speed') whose site key (stat_list.REPLAY_KEYS) is a kept stat
    (stat_list.KEPT)."""
    return stat_list.REPLAY_KEYS.get(metric) in stat_list.KEPT_SET


def live_ended_early(reports_dir, match_guid) -> bool:
    """True when the match's stored live report (reports/debrief/live-<guid>.json) set the live sheet's "Ended
    early" (result.ended_early); False without one. An unreadable file is logged once."""
    import json
    from backpost.live import normalize_guid
    guid = safe_guid(normalize_guid(match_guid))
    if not guid or reports_dir is None:
        return False
    path = Path(reports_dir) / "debrief" / f"live-{guid}.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warn("matches", exc, "live report read", once="matches-live-ended-early")
        return False
    if not isinstance(data, dict) or data.get("live") is not True:
        return False
    result = data.get("result")
    return isinstance(result, dict) and result.get("ended_early") is True


def live_card(reports_dir, match_guid, band=None, *, judged=False) -> dict:
    """A live-only card's live rows and live goals, read from the overlay's stored live
    report (reports/debrief/live-<guid>.json) so the app shows exactly what the live sheet showed; {} when the
    match has no live report (the card then shows only its note; live_fields marks its goals not known). With
    `judged` (live_fields: the Matches list and Home; the Session card too) the rows name their reference in words
    and `band` (the
    playlist's benchmarks.own_reference) re-judges them against the band median (_live_reference); without it
    the rows stay exactly as stored."""
    import json
    from backpost import debrief_ui
    from backpost.live import normalize_guid
    guid = safe_guid(normalize_guid(match_guid))  # An id that cannot name a file has no live file
    if not guid or reports_dir is None:
        return {}
    try:
        data = json.loads((Path(reports_dir) / "debrief" / f"live-{guid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):  # silent: no readable live card yet: empty card
        return {}
    if not isinstance(data, dict) or data.get("live") is not True:
        return {}
    rows = [r for r in data.get("live_metrics") or [] if isinstance(r, dict)]
    line = data.get("line") if isinstance(data.get("line"), dict) else {}
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    # The stored id (newer files), else the stored label or name read back
    playlist = meta.get("playlist_id") if isinstance(meta.get("playlist_id"), int) else \
        report_fmt.playlist_id_of(meta.get("playlist"))
    raw = data.get("live_metrics_raw")
    if isinstance(raw, dict) and not any(r.get("metric") in debrief_ui.LIVE_RATES for r in rows):
        # The sheet stores counts only; the live-only card builds its rate rows from the raw
        # live rates (avg_speed, percent_supersonic_speed) against the GC benchmark, re-judged below when `judged`.
        # Older files without live_metrics_raw keep their stored rate rows (_live_reference rates=True).
        rates = [r for r in debrief_ui.live_rows(raw, line, playlist, rates=True)
                 if r["metric"] in debrief_ui.LIVE_RATES]
        rows = rates + rows
    if judged:
        rows = _live_reference(rows, line, playlist, band)
    rows = [r for r in rows if kept_metric(r.get("metric"))]  # The kept stats only (the counts are no stat)
    goals = [g for g in data.get("goals_live") or [] if isinstance(g, dict)]
    card = {"live_metrics": rows, "goals_live": goals}
    result = data.get("result")
    if isinstance(result, dict) and result.get("owner_team") in (0, 1):  # The colour of the goals' For and Against
        card["team"] = TEAM[result["owner_team"]]
    if isinstance(data.get("overtime"), bool):  # The live client's overtime flag (the "· OT" marker)
        card["overtime"] = bool(data["overtime"])
    if isinstance(data.get("result"), dict) and data["result"].get("ended_early") is True:
        card["ended_early"] = True  # The live sheet's "Ended early" sub-label (parity)
    head = data.get("live_headline")  # The live sheet's headline as stored; older files have none
    if isinstance(head, dict) and (head.get("line") or head.get("sub")):
        card["live_headline"] = {"line": head.get("line") or "", "sub": head.get("sub") or ""}
    return card




# The four replay states of a live-only match, one word set on every surface (brand.REPLAY_*)
LIVE_NOTE = brand.REPLAY_COMING  # Rocket League is open or replays are downloading; debrief.TEXT["replay_pending"]
ANALYSING_NOTE = brand.REPLAY_READING  # The run's close analysis is running
MISSING_NOTE = brand.REPLAY_NONE  # No replay read and none can come: the run is done, or the replay folder holds none
SKIPPED_NOTE = brand.REPLAY_SKIPPED  # A skipped replay: "Skipped: <reason>", or the word alone when it has no words
NOT_COUNTED_WORDS = f"{brand.NAME} reads Ranked 1v1, 2v2 and 3v3"
NOT_COUNTED_NOTE = f"Not counted: {NOT_COUNTED_WORDS}"
ACCOUNT_RETRY = "retry: "  # watcher.ACCOUNT_RETRY_PREFIX: a skip row marked for one more pass keeps its reason after it


def _live_playlist(playlist, mode=None) -> str:
    """The game label of a live ledger row (playlist_label; `mode` the live mode where the id fixes none)."""
    return playlist_label(playlist, mode_of(playlist, None, mode))


def skip_words(reason) -> str:
    """The engine's skip reason (replay.qualify, backfill, watcher) in words for the owner; "" when it has none
    (never the raw reason: it is a log line)."""
    import re
    text = str(reason or "").strip()
    if text.startswith(ACCOUNT_RETRY):
        text = text[len(ACCOUNT_RETRY):]
    found = re.match(r"playlist (\d+) not in \[([\d, ]*)\]", text)
    if found:  # Built from the counted ranked playlists, never the old stored list
        return NOT_COUNTED_WORDS
    found = re.match(r"too short: (\d+)s", text)
    if found:
        seconds = int(found.group(1))
        return f"Ended early ({seconds // 60}:{seconds % 60:02d})"
    if text.startswith("match type"):
        return "Not an online match"
    if text == "bot in lobby":
        return "Bots in the lobby"
    if (text.startswith("player ") and text.endswith("not on a roster")) or text.startswith("none of player_ids"):
        return "Your account is not in this replay"
    if text.startswith(("error:", "parse_error", "metrics failed")):  # backfill: the stats of the replay failed
        return "The replay could not be read"
    return ""


def skipped_note(reason) -> str:
    """The note of a skipped replay: "Skipped: <reason in words>", "Not counted: <words>" for a
    non-ranked playlist, or "Skipped" alone."""
    words = skip_words(reason)
    if words == NOT_COUNTED_WORDS:
        return NOT_COUNTED_NOTE
    return f"{SKIPPED_NOTE}: {words}" if words else SKIPPED_NOTE


def _skip_reason(con, match_guid) -> str | None:
    """The reason of a 'skipped' replays row for <guid>.replay, or for the file fetched_replays stored for the guid:
    the newest seen_at instant (timeutil.instant_key, mixed naive-local and +00:00 stamps)."""
    from backpost.live import normalize_guid
    from backpost.timeutil import instant_key
    guid = normalize_guid(match_guid)
    if not guid:
        return None
    try:
        rows = con.execute(
            "SELECT reason, seen_at FROM replays WHERE status = 'skipped' AND (UPPER(file_name) = ? OR path IN "
            "(SELECT path FROM fetched_replays WHERE REPLACE(UPPER(guid), '-', '') = ?)) ORDER BY seen_at DESC",
            (f"{guid}.REPLAY", guid)).fetchall()
    except Exception as exc:
        warn("matches", exc, "skip reason read")
        return None
    return max(rows, key=lambda row: instant_key(row[1]))[0] if rows else None


def _run_at(con, when) -> tuple[int, str] | None:
    """The id and state of the Rocket League run (rl_sessions) that holds a live match's end, or None.
    Ordered by (start, id) as focus.run_windows does, so ties and out-of-order ids match."""
    if when is None or con is None:
        return None
    try:
        rows = con.execute("SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id").fetchall()
    except Exception as exc:
        warn("matches", exc, "run state read")
        return None
    runs = []
    for sid, started_at, ended_at, state in rows:
        start = focus.stored_local(started_at)
        if start is not None:
            runs.append((start, sid, focus.stored_local(ended_at), state))
    runs.sort(key=lambda r: (r[0], r[1]))
    found = None
    for start, sid, end, state in runs:
        if start <= when and (end is None or when <= end + focus.RUN_END_PAD):
            found = (sid, state)
    return found


def run_state(con, when) -> str | None:
    """The state of the Rocket League run (rl_sessions) that holds a live match's end, or None."""
    found = _run_at(con, when)
    return found[1] if found else None


def _owed_marks(con) -> dict:
    """The marks of the runs with a replay that can still come (replay_fetch.owed_marks). One read; empty when there is
    none or they cannot be read."""
    from backpost import replay_fetch
    if con is None:
        return {}
    try:
        return replay_fetch.owed_marks(con)
    except Exception as exc:
        warn("matches", exc, "replay mark read")
        return {}


def _fetch_owed(con, m: dict, marks: dict | None = None) -> bool:
    """True when the replay of a live match can still come: the mark of the run that holds its end names it
    (replay_fetch.FETCH_OWED_KEY). `marks`: _owed_marks, when the caller read them once for its page."""
    when = m.get("ended_at")
    if con is None or when is None:
        return False
    marks = _owed_marks(con) if marks is None else marks
    if not marks:  # The usual case: the runs are not read again
        return False
    found = _run_at(con, when)
    mark = marks.get(found[0]) if found is not None else None
    return mark is not None and mark.holds(m.get("match_guid"))


_NO_STATE = object()


def _is_not_counted_playlist(playlist_id) -> bool:
    """True when a live row carries a playlist id outside RANKED_PLAYLISTS (1v1, 2v2, 3v3)."""
    if isinstance(playlist_id, bool) or playlist_id is None:
        return False
    if isinstance(playlist_id, int):
        return playlist_id not in RANKED_PLAYLISTS
    if isinstance(playlist_id, str) and playlist_id.strip().isdigit():
        return int(playlist_id.strip()) not in RANKED_PLAYLISTS
    return False


def _last_fetch_game_updated(con, data_dir=None) -> bool:
    """replay_fetch.game_update_stands for `data_dir`, or for the folder of the database `con`; False with neither."""
    from backpost import replay_fetch
    root = Path(data_dir) if data_dir else None
    if root is None and con is not None:
        try:
            fname = next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "") or ""
        except Exception as exc:
            warn("matches", exc, "database path read", once="matches-db-path")
            fname = ""
        if fname:
            root = Path(fname).parent
    if root is None:
        return False
    return replay_fetch.game_update_stands(root)


class LocalReplays:
    """The pill's evidence of a saved replay (debrief_ui.read_replay_folder: the replay folder of `cfg`, without the
    replays the engine already read or skipped) for the live note of a page. Each input is read at most once for the
    page and only when a note asks: the folder listing, the match ends and the download state. No folder is known
    without `cfg`."""

    def __init__(self, con, cfg):
        self._con, self._cfg = con, cfg
        self._listing = _NO_STATE
        self._ends: list[float] | None = None
        self._download: str | None = None

    def unsaved(self, m: dict, download_state: str | None = None) -> bool:
        """True when replay download is not on and the replay folder holds no replay of `m`: the pill's "No replay
        saved". False when download is on (Epic's copy can still come) or the folder is not known or cannot be
        listed: download off alone does not show that no replay was saved."""
        if download_state is None:
            if self._download is None:
                from backpost import app_settings
                self._download = app_settings.replay_download_state()
            download_state = self._download
        if download_state == "on":
            return False
        listing = self._folder()
        if listing is None:
            return False
        end = m.get("ended_at")
        when = end.timestamp() if end is not None else None
        return not listing.holds(m.get("match_guid"), when, self._next_end(when))

    def _folder(self):
        if self._listing is _NO_STATE:
            self._listing = None
            if self._cfg is not None:
                from backpost import debrief_ui, paths
                try:
                    folder = paths.demos_dir(self._cfg)
                except OSError as exc:  # The Documents folder lookup failed: no folder known
                    warn("matches", exc, "replay folder path", once="matches-demos-dir")
                    return None
                # A replay the engine already read or skipped is another match's (one saved later from the match
                # history, say): only an unread file can be this live-only match's
                try:
                    done = focus._done_all_paths(self._con)
                except Exception as exc:
                    warn("matches", exc, "read replays read", once="matches-done-replays")
                    done = set()
                self._listing = debrief_ui.read_replay_folder(folder, skip=done)
        return self._listing

    def _next_end(self, when) -> float | None:
        """The end of the first recorded match after `when` (epochs): a replay written from then on is that
        match's. None when there is none or the ends cannot be read."""
        import bisect
        if when is None:
            return None
        if self._ends is None:
            try:
                rows = self._con.execute("SELECT ended_at FROM matches").fetchall()
            except Exception as exc:
                warn("matches", exc, "match ends read", once="matches-ends")
                rows = []
            self._ends = sorted(t.timestamp() for t in (focus.stored_local(r[0]) for r in rows) if t is not None)
        at = bisect.bisect_right(self._ends, when)
        return self._ends[at] if at < len(self._ends) else None


def live_note(con, m: dict, state=_NO_STATE, owed: bool | None = None, *,
              download_state: str | None = None, game_updated: bool | None = None,
              data_dir=None, replays: LocalReplays | None = None) -> str:
    """The one note of a live-only match (Home, Matches list and rail, Session card). A non-ranked playlist
    says NOT_COUNTED_NOTE at read time; else a skipped replay says why ('Skipped: Ended early (2:01)',
    skipped_note); else by the run's state: playing and fetching -> LIVE_NOTE ("Replay coming"), or MISSING_NOTE
    when `replays` (LocalReplays, the pill's evidence) shows no saved replay with replay download not on, analysing ->
    ANALYSING_NOTE, ready while its own replay can still come after the close (_fetch_owed, or `owed` when the
    caller read the marks once for its page) -> LIVE_NOTE only when replay download is 'on' and no fetch ended on
    GameUpdated since PsyNet last answered one (else MISSING_NOTE), other ready / error / no run -> MISSING_NOTE."""
    if _is_not_counted_playlist(m.get("playlist_id")):
        return NOT_COUNTED_NOTE
    reason = _skip_reason(con, m.get("match_guid"))
    if reason is not None:
        return skipped_note(reason)
    if state is _NO_STATE:
        state = run_state(con, m.get("ended_at"))
    if state in ("playing", "fetching"):
        return MISSING_NOTE if replays is not None and replays.unsaved(m, download_state) else LIVE_NOTE
    if state == "analysing":
        return ANALYSING_NOTE
    if state == "ready" and (_fetch_owed(con, m) if owed is None else owed):
        if download_state is None:
            from backpost import app_settings
            download_state = app_settings.replay_download_state()
        if download_state != "on":
            return MISSING_NOTE
        if _last_fetch_game_updated(con, data_dir) if game_updated is None else game_updated:
            return MISSING_NOTE
        return LIVE_NOTE
    return MISSING_NOTE


# A lost match (matches.end_reason) in words. The line says the live stats of the match were not
# read to the end, in plain words: no defeat word ("Match lost"), no blame, no jargon ("Stats API link")
LOST_LEAD = "Live stats not read to the end"
LOST_WORDS = {"game_exited": "Rocket League closed", "link_lost": "the game stopped sending them",
              "superseded": "a new match started", "owner_left": "the match was left before its end",
              "engine_restart": f"{brand.NAME} restarted"}


def lost_text(reason, clock=None) -> str:
    """The one fact line of a lost match, e.g. 'Live stats not read to the end: Rocket League closed at 2:41'."""
    words = LOST_WORDS.get(str(reason or ""), "the match end was not seen")
    return f"{LOST_LEAD}: {words}" + (f" at {clock}" if clock else "")


def lost_matches(con) -> list[dict]:
    """Every lost match (outcome 'abandoned' with an end_reason) with no analysed game, oldest first: the
    live-only form plus lost True, reason, text, clock, overtime, line (the owner's last scoreboard line) and roster.
    [] without the column (a database before the step) or a ledger; raises on a busy or unreadable database."""
    import json
    import sqlite3
    try:
        found = con.execute(
            "SELECT match_guid, ended_at, playlist, own_score, opp_score, mode, end_reason, end_json FROM matches "
            "WHERE outcome = 'abandoned' AND end_reason IS NOT NULL AND game_id IS NULL "
            "AND REPLACE(UPPER(match_guid), '-', '') NOT IN "
            "(SELECT REPLACE(UPPER(match_guid), '-', '') FROM games WHERE match_guid IS NOT NULL) "
            "ORDER BY ended_at, id").fetchall()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "no such table" in msg or "no such column" in msg:
            warn("matches", exc, "lost matches read", once="matches-lost-read")
            return []
        raise
    out = []
    for guid, ended, playlist, own, opp, mode, reason, raw in found:
        when = focus.stored_local(ended)
        if when is None:
            continue
        try:
            detail = json.loads(raw) if raw else {}
        except (TypeError, ValueError):  # silent: an unreadable detail keeps the row and its reason
            detail = {}
        detail = detail if isinstance(detail, dict) else {}
        clock = detail.get("clock") if isinstance(detail.get("clock"), str) else None
        out.append({"match_guid": guid, "ended_at": when, "playlist_id": playlist, "own_score": own or 0,
                    "opp_score": opp or 0, "won": None, "mode": mode, "lost": True, "reason": reason,
                    "text": lost_text(reason, clock), "clock": clock, "overtime": detail.get("overtime") is True,
                    "line": detail.get("line") if isinstance(detail.get("line"), dict) else None,
                    "roster": [p for p in detail.get("roster") or [] if isinstance(p, dict)]})
    out.sort(key=lambda m: m["ended_at"])
    return out


def run_lost(con, started_at, ended_at) -> list[dict]:
    """The lost matches (lost_matches) whose end lies inside a Rocket League run (end padded as run_live_only)."""
    start, end = focus.stored_local(started_at), focus.stored_local(ended_at)
    if start is None:
        return []
    stop = None if end is None else end + focus.RUN_END_PAD
    return [m for m in lost_matches(con) if start <= m["ended_at"] and (stop is None or m["ended_at"] <= stop)]


def lost_fields(m: dict) -> dict:
    """A lost match (lost_matches) in live_fields' names: result ABANDONED (in no W-L count), won None, the fact
    line as note and lost_text, the reason, the last known clock and the owner's last scoreboard line; no rows,
    no report."""
    own, opp = m["own_score"], m["opp_score"]
    end = m["ended_at"]
    return {"game_id": None, "match_guid": m["match_guid"], "replay": False,
            "note": m["text"], "missing": True, "lost": True, "lost_reason": m["reason"], "lost_text": m["text"],
            "lost_clock": m.get("clock"), "lost_line": m.get("line"),
            "time": clock_text(end), "weekday": f"{end:%a}", "date": f"{end:%Y-%m-%d}",
            "playlist_id": m["playlist_id"], "playlist": _live_playlist(m["playlist_id"], m.get("mode")),
            "mode": mode_of(m["playlist_id"], None, m.get("mode")),
            "result": ABANDONED, "won": None, "own": own, "opp": opp, "score": report_fmt.score_text(own, opp),
            "report_url": None,
            "overtime": m.get("overtime") is True,
            "live_metrics": [], "goals_live": []}


def live_fields(m: dict, reports_dir, note=None, band=None) -> dict:
    """A live-only match (focus.live_only_matches) in the Session card's field names: no replay, no game, the
    note (live_note; m["note"] when the caller set it), result and score from the live ledger, the live sheet's rows
    and goals (live_card; `band` as live_card). Missing is True once no
    replay can come (MISSING_NOTE), so the app promises no report. The goals are the live sheet's rule
    (debrief_ui.known_goals) against the ledger's score: None when they are not known, that is no live report (the
    in-game overlay off writes none) or a live report with no goal under a scored match (Backpost joined after the
    goals; its rows and headline stay). A lost match is lost_fields."""
    if m.get("lost"):
        return lost_fields(m)
    own, opp = m["own_score"], m["opp_score"]
    note = note or m.get("note") or LIVE_NOTE
    end = m["ended_at"]
    card = live_card(reports_dir, m["match_guid"], band, judged=True)
    card = {**card, "goals_live": known_goals(card.get("goals_live"), own, opp)}
    return {"game_id": None, "match_guid": m["match_guid"], "replay": False,
            "note": note, "missing": note == MISSING_NOTE,
            # The day of the match end ("Wed", local ISO date) beside its time
            "time": clock_text(end), "weekday": f"{end:%a}", "date": f"{end:%Y-%m-%d}",
            "playlist_id": m["playlist_id"], "playlist": _live_playlist(m["playlist_id"], m.get("mode")),
            "mode": mode_of(m["playlist_id"], None, m.get("mode")),  # Never "other"
            "result": "Draw" if m["won"] is None else ("Win" if m["won"] else "Loss"),
            "won": None if m["won"] is None else bool(m["won"]),
            "own": own, "opp": opp, "score": report_fmt.score_text(own, opp), "report_url": None,
            "live_metrics": [], "goals_live": None, **card}


def latest_live(con, cfg=None) -> dict | None:
    """The newest counted live-only match (focus.live_only_matches; only cfg.playlists) when it
    ended after every analysed game started, else None, with its note (live_note); Home shows it as live_fields."""
    tracked = tracked_playlists(cfg)
    live = [m for m in focus.live_only_matches(con) + lost_matches(con) if m["playlist_id"] in tracked]
    if not live:
        return None
    m = dict(max(live, key=lambda x: x["ended_at"]))  # A newer lost match is the latest card (lost True)
    starts = [try_local(p) for (p,) in con.execute("SELECT played_at FROM games").fetchall()]
    newest = max((w for w in starts if w is not None), default=None)
    if newest is not None and newest >= m["ended_at"]:
        return None
    m["note"] = m["text"] if m.get("lost") else live_note(con, m, data_dir=getattr(cfg, "data_dir", None),
                                                          replays=LocalReplays(con, cfg))
    return m


def _span_of(group: list[dict]) -> tuple:
    """(start, end) of a game session: the first game's start (played_at, the match end, minus its
    duration_s) to the last game's played_at."""
    from datetime import timedelta
    first, last = group[0], group[-1]
    start = try_local(first["played_at"])
    if start is not None and first.get("duration_s"):
        start = start - timedelta(seconds=float(first["duration_s"]))
    return start, try_local(last["played_at"])


def _live_start(m: dict):
    """The start of a live-only match for session_bounds: its started_at by the one rule
    (focus._live_started_local), else its ended_at; None without an ended_at."""
    end = m.get("ended_at")
    if end is None:
        return None
    return focus._live_started_local(m.get("started_at"), end) or end


def session_bounds(games: list[dict], live: list[dict], lost: list[dict] = ()) -> tuple:
    """(start, end) of a session as shown: the first game's start to the last match's end. A live-only row starts
    at its started_at when readable and before ended_at, else at its ended_at (older rows hold NULL), and ends at
    its ended_at. A lost match (`lost`: listed, never counted) moves the end only, as the Session page holds no
    lost match in its start; it is the start only of a group with nothing else. (None, None) without any. The span
    and the Session duration both read it."""
    start, end = _span_of(games) if games else (None, None)
    live_starts = [t for m in live if (t := _live_start(m)) is not None]
    live_ends = [m["ended_at"] for m in live if m.get("ended_at") is not None]
    ends = [x for x in [end, *live_ends, *(m["ended_at"] for m in lost)] if x is not None]
    if not ends:
        return None, None
    starts = [x for x in [start, *live_starts] if x is not None] or ends
    return min(starts), max(ends)


def session_span(games: list[dict], live: list[dict], lost: list[dict] = ()) -> str:
    """The one span of Matches and Session, '20:42 to 21:36' or '8:42 PM to 9:36 PM' (session_bounds; the
    Windows form, timeutil.span_text)."""
    start, end = session_bounds(games, live, lost)
    if start is None or end is None:
        return ""
    return span_text(start, end)


def _mode_spans(s: dict) -> dict[str, str]:
    """The span of each playlist size's own matches in a group, for its heading while the page's filter hides the
    others; {} when one size holds them all (the group's own span says it)."""
    games = [(game_mode(g), g) for g in s["games"]]
    live, lost = ([(mode_of(m["playlist_id"], None, m.get("mode")), m) for m in s.get(key, [])]
                  for key in ("live", "lost"))
    modes = {mode for mode, _ in games + live + lost}
    if len(modes) < 2:
        return {}
    return {mode: session_span(*([m for own, m in part if own == mode] for part in (games, live, lost)))
            for mode in modes if mode}


def _placed_sessions(con, games: list[dict]) -> list[dict]:
    """One session per Rocket League run (focus.session_windows), holding the games and live-only
    matches inside its window (focus.run_holding), with its start and end (session_bounds) and label. Games and
    live-only matches outside every session are listed once, in a group per day with no session ("session": False:
    no label of its own, no W-L, no game numbers). Oldest first: the one grouping of the list and the match hero."""
    windows = focus.session_windows(con)
    runs: dict[int, dict] = {}
    loose: dict[str, dict] = {}

    def home(when):
        run = focus.run_holding(windows, when)
        if run is not None:
            return runs.setdefault(run["id"], {"games": [], "live": [], "lost": [], "session": True,
                                               "run_state": run["state"], "run_id": run["id"],
                                               "tie_key": (1, f"{run['id']:012d}")})
        key = _day(when) if when is not None else ""
        return loose.setdefault(key, {"games": [], "live": [], "lost": [], "session": False,
                                      "run_state": None, "label": key or None, "tie_key": (0, key)})

    for game in games:
        home(try_local(game["played_at"]))["games"].append(game)
    for m in focus.live_only_matches(con):
        home(m["ended_at"])["live"].append(m)
    for m in lost_matches(con):  # Listed, never counted or numbered
        home(m["ended_at"])["lost"].append(m)
    grouped = list(runs.values()) + list(loose.values())
    for s in grouped:
        s["start"], s["end"] = session_bounds(s["games"], s["live"], s["lost"])
        s["at"] = s["start"]
    grouped.sort(key=lambda s: (_session_ts_us(s), s["tie_key"]))
    _label_sessions([s for s in grouped if s["session"] and s["at"] is not None])
    for s in grouped:
        s.setdefault("label", None)
    return grouped


def _numbered(s: dict, tracked) -> dict:
    """The game number of each counted match in a session, in time order: its games and the live-only
    matches whose playlist is tracked (the others are listed, never counted).
    {("game", id) | ("live", guid): n}. A group outside every run is numbered not at all."""
    if not s.get("session", True):
        return {}
    timed = []
    for game in s["games"]:
        when = try_local(game["played_at"])
        timed.append((when.timestamp() if when else 0.0, 0, ("game", game["id"])))
    for m in s["live"]:
        if m["playlist_id"] in tracked:
            timed.append((m["ended_at"].timestamp(), 1, ("live", m["match_guid"])))
    timed.sort(key=lambda item: (item[0], item[1]))
    return {key: n for n, (_, _, key) in enumerate(timed, 1)}


_MAX_CURSOR_TS_US = 2_524_608_000_000_000  # 2050-01-01T00:00:00Z in microseconds


def _dt_to_us(when) -> int:
    """Aware datetime to integer UTC microseconds without Windows OSError on extreme years."""
    from datetime import datetime, timezone
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = when.astimezone(timezone.utc) - epoch if when.tzinfo is not None else (
        when.replace(tzinfo=timezone.utc) - epoch)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _session_ts_us(s: dict) -> int:
    """Sort/cursor timestamp of a placed session group in integer UTC microseconds (0 when start is unknown)."""
    start = s.get("start")
    return _dt_to_us(start) if start is not None else 0


def _cursor_of(s: dict) -> str:
    """Opaque cursor of the oldest session on a page: `<ts_us>|<kind>|<ident>` (ties broken by second key)."""
    ts_us = max(0, _session_ts_us(s))
    kind, ident = s.get("tie_key") or (0, "")
    return f"{ts_us}|{kind}|{ident}"


def _parse_cursor(before) -> tuple[int, tuple[int, str] | None] | None:
    """Parse a `before` cursor into `(ts_us, tie_key | None)`, or None when invalid. Accepts the opaque composite
    cursor `<ts_us>|<kind>|<ident>`, a bounded ISO-8601 timestamp (1971..2049), or a non-negative epoch number."""
    import calendar
    import math
    import re
    from datetime import datetime, timedelta, timezone
    if isinstance(before, str):
        text = before.strip()
        if not text:
            return None
        comp = re.fullmatch(r"(\d{1,18})\|([01])\|(.*)", text)
        if comp:
            ts_us = int(comp.group(1))
            if 0 <= ts_us <= _MAX_CURSOR_TS_US:
                return ts_us, (int(comp.group(2)), comp.group(3))
            return None
        iso = re.fullmatch(
            r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)(?::(\d\d)(?:\.(\d{1,6}))?)?(Z|z|[+-]\d\d:?\d\d)?",
            text,
        )
        if not iso:
            return None
        year, month, day = int(iso.group(1)), int(iso.group(2)), int(iso.group(3))
        hour, minute, sec = int(iso.group(4)), int(iso.group(5)), int(iso.group(6) or 0)
        usec = int((iso.group(7) or "").ljust(6, "0"))
        if not (1971 <= year < 2050 and 1 <= month <= 12 and 1 <= day <= calendar.monthrange(year, month)[1]):
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= sec <= 59):
            return None
        tz_raw = iso.group(8)
        if tz_raw is None:
            dt = datetime(year, month, day, hour, minute, sec, usec).astimezone()
        elif tz_raw in ("Z", "z"):
            dt = datetime(year, month, day, hour, minute, sec, usec, tzinfo=timezone.utc)
        else:
            sign = 1 if tz_raw[0] == "+" else -1
            digits = tz_raw[1:].replace(":", "")
            oh, om = int(digits[:2]), int(digits[2:])
            if oh > 23 or om > 59:
                return None
            dt = datetime(year, month, day, hour, minute, sec, usec,
                          tzinfo=timezone(timedelta(minutes=sign * (oh * 60 + om))))
        ts_us = _dt_to_us(dt)
        return (ts_us, None) if 0 <= ts_us <= _MAX_CURSOR_TS_US else None
    if not isinstance(before, bool) and isinstance(before, (int, float)) and math.isfinite(before):
        if 0 <= before <= _MAX_CURSOR_TS_US / 1_000_000:
            return int(round(before * 1_000_000)), None
    return None


def _games_by_ids(con, game_ids: list[int]) -> dict[int, dict]:
    """Full `games` rows for the given ids only, in chunks of 400."""
    if not game_ids:
        return {}
    out: dict[int, dict] = {}
    unique = list(dict.fromkeys(game_ids))
    for i in range(0, len(unique), 400):
        chunk = unique[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for row in _rows(con, f"SELECT * FROM games WHERE id IN ({marks})", chunk):
            out[row["id"]] = row
    return out


def _live_row_dict(con, reports_dir, data_dir, s: dict, m: dict, numbers: dict, own_ref,
                   owed: bool | None, dl_state: str | None, game_updated: bool | None, replays: LocalReplays,
                   kickoff: dict | None = None) -> dict:
    """One live-only row of match_list and live_match. live_note reads each of `owed`, `dl_state` and `game_updated`
    that is None; match_list reads them once for its page."""
    note = live_note(con, m, s.get("run_state"), owed, download_state=dl_state,
                     game_updated=game_updated, data_dir=data_dir, replays=replays)
    band = own_ref(m["playlist_id"], m["player_id"], kickoff["band"] if kickoff else None)
    row = live_fields(m, reports_dir, note, band)
    return {**row, "played_at": m["ended_at"].isoformat(timespec="minutes"),
            "n": numbers.get(("live", m["match_guid"])), "highlight": None}


def match_list(con, reports_dir, cfg=None, *, before=None, limit: int | None = None) -> dict:
    """{ok, sessions (newest first; rows newest first, n = game number in the session by time), has_more,
    next_cursor, summary}; with rank rows, bands = the own band per playlist ({playlist_id, mode, label}).
    When `before` or `limit` is given, returns whole sessions only (never cutting a session in two): newest first
    when `before` is None, else sessions strictly older than `before`; `next_cursor` is the opaque
    `<ts_us>|<kind>|<ident>` cursor of the oldest returned session when `has_more` is True, else None. Highlights and full row data are loaded and
    computed only for the sessions of the requested page. A replay row's stat is `highlight` (its first stat
    highlight, kept stats only, or None); no points, no goals-shots-saves-assists. A session is a Rocket League
    run (as match_detail); its live-only rows are counted in its W-L and numbered with its games only when their
    playlist is in cfg.playlists (else n None); an abandoned game reads 'Abandoned', is left out of the W-L and its
    row's note is ABANDONED_LINE (no highlight). `run_id` is the run's id, the one Api.session takes.
    Matches outside every run sit in day groups with "session": False (no W-L, numbers or run_id). Summaries holds the
    strip of each filter (strip_summaries); summary is its "all" strip, None with no ranked game (included on
    first-page and unpaged reads)."""
    paged = before is not None or limit is not None
    parsed_cursor: tuple[int, tuple[int, str] | None] | None = None
    if before is not None:
        parsed_cursor = _parse_cursor(before)
        if parsed_cursor is None:
            return {"ok": False, "error": "Invalid cursor."}
    if limit is not None and int(limit) <= 0:
        return {"ok": False, "error": "Invalid page size."}
    if paged:
        light_games = _rows(con, "SELECT id, played_at, duration_s, playlist_id, won FROM games ORDER BY played_at, id")
    else:
        light_games = _rows(con, "SELECT * FROM games ORDER BY played_at, id")
    own_ref = _own_refs(con)
    abandoned = abandoned_ids(con)
    short = short_ids(con) - abandoned
    tracked = tracked_playlists(cfg)
    grouped = _placed_sessions(con, light_games)
    ordered = list(reversed(grouped))  # newest first
    if parsed_cursor is not None:
        cursor_ts_us, cursor_tie = parsed_cursor
        if cursor_tie is not None:
            ordered = [s for s in ordered if (_session_ts_us(s), s["tie_key"]) < (cursor_ts_us, cursor_tie)]
        else:
            ordered = [s for s in ordered if _session_ts_us(s) < cursor_ts_us]
    if limit is not None:
        page_size = int(limit)
        page_groups = []
        row_count = 0
        idx = 0
        while idx < len(ordered):
            s = ordered[idx]
            page_groups.append(s)
            row_count += len(s["games"]) + len(s["live"]) + len(s.get("lost", []))
            idx += 1
            if row_count >= page_size:
                break
        has_more = idx < len(ordered)
        next_cursor = _cursor_of(page_groups[-1]) if has_more and page_groups else None
    else:
        page_groups = ordered
        has_more = False
        next_cursor = None
    if paged:
        by_id = _games_by_ids(con, [g["id"] for s in page_groups for g in s["games"]])
        for s in page_groups:
            s["games"] = [by_id[g["id"]] for g in s["games"] if g["id"] in by_id]
        page_games = [g for s in page_groups for g in s["games"]]
        firsts = _first_highlights_page(con, page_games, abandoned)
    else:
        page_games = light_games
        # The row's stat is its first stat highlight (kept stats only), one owner read for the list
        firsts = _first_highlights(con, page_games, abandoned)
    own_labels: dict = {}  # The own rank name per playlist and account (None with no rank reading), read once

    def band_label(playlist, player_id):
        key = (playlist, player_id)
        if key not in own_labels:
            try:
                own_labels[key] = rank_benchmarks.known_own_label(con, playlist, player_id)
            except Exception as exc:
                warn("matches", exc, "band label")
                own_labels[key] = None
        return own_labels[key]
    from backpost import app_settings
    data_dir = getattr(cfg, "data_dir", None)
    owed_marks: dict | None = None
    dl_state: str | None = None
    game_updated: bool | None = None
    replays = LocalReplays(con, cfg)  # The replay folder listed at most once for the page
    ko_map = rank_benchmarks.kickoff_ranks(con, page_games + [m for s in page_groups for m in s["live"]])
    sessions = []
    for s in page_groups:
        timed, results = [], []
        numbers = _numbered(s, tracked)
        for game in s["games"]:
            when = try_local(game["played_at"])
            result = _result(game, abandoned)
            results.append(result)
            ko = ko_map.get(rank_benchmarks.kickoff_key(game["playlist_id"], game["player_id"], game.get("match_guid")))
            row = {
                "replay": True, "match_guid": game.get("match_guid"),
                "game_id": game["id"], "played_at": when.isoformat(timespec="minutes") if when else "", "time": clock_text(when) if when else "",
                "n": numbers.get(("game", game["id"])), "playlist": _playlist(game),
                "playlist_id": game["playlist_id"], "mode": game_mode(game),
                "result": result, "own": game["own_score"], "opp": game["opp_score"],
                "score": report_fmt.score_text(game["own_score"], game["opp_score"]),
                "highlight": firsts.get(game["id"]),  # The first stat highlight, or None
                "report_url": _report_url(game, reports_dir),
                "overtime": list_overtime(game, reports_dir),  # The row's "· OT" marker (stored)
                "band_label": ko["label"] if ko else band_label(game["playlist_id"], game["player_id"])}  # The row's band chip
            if result == ABANDONED:  # No stat highlight: the line says why
                row["note"] = ABANDONED_LINE
            elif game["id"] in short:  # Read, out of the averages: its highlight stays, the line says so once
                row["note"] = SHORT_NOTE
                if live_ended_early(reports_dir, game.get("match_guid")):
                    row["ended_early"] = True  # The live report's "Ended early" label, kept
            if game.get("length_s") is not None:
                row["length_s"] = int(game["length_s"])
            timed.append((when.timestamp() if when else 0.0, 0, row))
        run_st = s.get("run_state")
        mark = None  # A 'ready' run's mark, from the one read of the page (no read per match)
        if s["live"] and run_st == "ready":
            if owed_marks is None:
                owed_marks = _owed_marks(con)
            mark = owed_marks.get(s["run_id"])
            if mark is not None:
                if dl_state is None:
                    dl_state = app_settings.replay_download_state()
                if game_updated is None and dl_state == "on":
                    game_updated = _last_fetch_game_updated(con, data_dir)
        for m in s["live"]:
            row = _live_row_dict(con, reports_dir, data_dir, s, m, numbers, own_ref,
                                 mark is not None and mark.holds(m["match_guid"]), dl_state, game_updated, replays,
                                 kickoff=ko_map.get(rank_benchmarks.kickoff_key(m["playlist_id"], m.get("player_id"),
                                                                                m.get("match_guid"))))
            if m["playlist_id"] in tracked:  # Outside cfg.playlists: listed, never counted
                results.append(row["result"])
            timed.append((m["ended_at"].timestamp(), 1, row))
        for m in s.get("lost", []):  # A lost match: in no W-L count, no game number
            row = lost_fields(m)
            timed.append((m["ended_at"].timestamp(), 1, {
                **row, "played_at": m["ended_at"].isoformat(timespec="minutes"), "n": None, "highlight": None}))
        timed.sort(key=lambda item: (item[0], item[1]))
        rows = [row for _, _, row in reversed(timed)]  # newest first, in time order
        wins, losses = wins_losses(results)
        abandoned_count = sum(1 for r in results if r == ABANDONED)
        lost_count = len(s.get("lost", []))
        counted_count = len(results) if s["session"] else len(rows)
        span = session_span(s["games"], s["live"], s.get("lost", []))
        spans = _mode_spans(s)
        sessions.append({"label": s["label"], "count": counted_count, "wins": wins, "losses": losses,
                         "abandoned": abandoned_count, "lost": lost_count,
                         "span": span, "rows": rows, "session": s["session"],
                         **({"spans": spans} if spans else {}),
                         **({"run_id": s["run_id"]} if s["session"] else {})})
    out: dict = {"ok": True, "sessions": sessions, "has_more": has_more, "next_cursor": next_cursor}
    if before is None:
        from backpost.debrief import EMPTY, TEXT
        strips = strip_summaries(light_games, abandoned, [m for s in grouped for m in s["live"]],
                                 [m for s in grouped for m in s.get("lost", [])] + left_early_unread(con))
        # One summary per filter; "summary" (the "all" one, None with no ranked game) stays for the page
        out.update({"summaries": strips,
                    "summary": strips["all"] if strips["all"]["games"] else None,
                    "empty": dict(EMPTY), "text": dict(TEXT)})  # The report sentences ride along
        # The own band per ranked playlist (3v3, 2v2, 1v1, then the others); its name only, no score median
        bands = []
        for playlist in sorted({g["playlist_id"] for g in light_games}, key=lambda p: (p not in (13, 11, 10), -p)):
            ref = own_ref(playlist)
            if ref:
                bands.append({"playlist_id": playlist,
                              "mode": rank_benchmarks.PLAYLIST_LABELS.get(playlist, str(playlist)),
                              "label": ref["label"]})
        if bands:
            out["bands"] = bands
    return out


def live_match(con, reports_dir: Path, cfg, guid: str) -> dict:
    """Look up a single live-only match by normalized GUID across the whole history (for opening older live matches
    directly from Session when page 1 of Matches does not hold them). Returns {ok, game_id} if the replay has already
    been read, or {ok, row, session} for a live-only match."""
    from backpost.live import normalize_guid
    key = normalize_guid(guid)
    if not key:
        return {"ok": False, "error": "This match wasn't found."}
    try:
        hit = con.execute(
            "SELECT id FROM games WHERE UPPER(REPLACE(COALESCE(match_guid, ''), '-', '')) = ? LIMIT 1",
            (key,),
        ).fetchone()
    except Exception as exc:
        warn("matches", exc, "live match game lookup")
        hit = None
    if hit is not None:
        return {"ok": True, "game_id": int(hit[0])}
    games = _rows(con, "SELECT * FROM games ORDER BY played_at, id")
    grouped = _placed_sessions(con, games)
    tracked = tracked_playlists(cfg)
    data_dir = getattr(cfg, "data_dir", None)
    replays = LocalReplays(con, cfg)
    own_ref = _own_refs(con)

    for s in grouped:
        numbers = _numbered(s, tracked)
        for m in s["live"]:
            if normalize_guid(m.get("match_guid", "")) != key:
                continue
            ko = rank_benchmarks.kickoff_rank(con, m["playlist_id"], m.get("player_id"), m.get("match_guid"))
            row = _live_row_dict(con, reports_dir, data_dir, s, m, numbers, own_ref, None, None, None, replays,
                                 kickoff=ko)
            return {"ok": True, "row": row, "session": str(s.get("label") or "")}
    return {"ok": False, "error": "This match wasn't found."}


def _first_highlights(con, games: list[dict], abandoned) -> dict:
    """{game id: the game's first stat highlight (highlights.first_highlights)}; {} when they cannot be read
    (logged: the list shows its rows without the line). The games out of the averages (average_out) are in no
    baseline; a short game keeps its own highlight."""
    from backpost import highlights
    try:
        return highlights.first_highlights(con, games, abandoned)
    except Exception as exc:
        warn("matches", exc, "list highlights", once="matches-list-highlights")
        return {}


def _first_highlights_page(con, games: list[dict], abandoned) -> dict:
    """{game id: the game's first stat highlight} for one page of games only, using highlights.session_highlights
    so stat_values is read only for the page's matches plus their OWN_GAMES baseline window."""
    if not games:
        return {}
    from backpost import highlights
    try:
        per_game = highlights.session_highlights(con, games, abandoned=abandoned)
        return {gid: (hl[0] if hl else None) for gid, hl in per_game.items()}
    except Exception as exc:
        warn("matches", exc, "list highlights", once="matches-list-highlights")
        return {}


def strip_label(count: int) -> str:
    """The label of a strip of `count` ranked matches: "Last 10 ranked matches", "Last 7 ranked matches", "Last ranked
    match"; zero matches keep the full label (the strip shows its empty squares)."""
    if count == 1:
        return "Last ranked match"
    return f"Last {count or LIST_SUMMARY_GAMES} ranked matches"


def _ranked_mode(playlist_id) -> str | None:
    """'1v1' / '2v2' / '3v3' for a ranked playlist id (int or digit text), else None."""
    if isinstance(playlist_id, (int, float)):
        return MMR_PLAYLISTS.get(int(playlist_id)) if float(playlist_id).is_integer() else None
    text = playlist_id.strip() if isinstance(playlist_id, str) else ""
    # a playlist that is no number (None, a name) is no ranked playlist; no exception is raised or dropped
    return MMR_PLAYLISTS.get(int(text)) if text.isdecimal() and text.isascii() else None


def left_early_unread(con) -> list[dict]:
    """The matches that the owner left early or that the game cancelled (ledger outcome 'abandoned' with no
    end_reason, so not a lost live link) whose replay is not read yet, as {match_guid, ended_at, playlist_id}, oldest
    first; the strip draws each as a dash. [] without a ledger or its column (one line)."""
    try:
        found = con.execute(
            "SELECT match_guid, ended_at, playlist FROM matches "
            "WHERE outcome = 'abandoned' AND end_reason IS NULL AND game_id IS NULL "
            "AND REPLACE(UPPER(match_guid), '-', '') NOT IN "
            "(SELECT REPLACE(UPPER(match_guid), '-', '') FROM games WHERE match_guid IS NOT NULL) "
            "ORDER BY ended_at, id").fetchall()
    except Exception as exc:
        warn("matches", exc, "left early matches read", once="matches-left-read")
        return []
    out = []
    for guid, ended, playlist in found:
        when = focus.stored_local(ended)
        if when is not None:
            out.append({"match_guid": guid, "ended_at": when, "playlist_id": playlist})
    return out


def strip_summaries(games, abandoned=frozenset(), live=(), lost=()) -> dict:
    """The strip above the list for each filter, {"all", "1v1", "2v2", "3v3": _summary}. Only the three
    ranked playlists count, whatever cfg.playlists admits. A game left early or cancelled (abandoned; in `lost`:
    a lost live match, or such a match with no replay read, left_early_unread) is ABANDONED, a grey dash in no W-L
    count; a live-only match counts from its live record, a dash with no known result. Games by played_at, live
    matches by ended_at (as _numbered)."""
    timed = []
    for game in games:
        mode = _ranked_mode(game.get("playlist_id"))
        if mode is None:
            continue
        when = try_local(game.get("played_at"))
        timed.append((when.timestamp() if when else 0.0, 0, mode, _result(game, abandoned)))
    for m in live:
        mode = _ranked_mode(m.get("playlist_id"))
        if mode is not None:
            won = m.get("won")
            result = ABANDONED if won is None else ("Win" if won else "Loss")
            timed.append((m["ended_at"].timestamp(), 1, mode, result))
    for m in lost:
        mode = _ranked_mode(m.get("playlist_id"))
        if mode is not None:
            timed.append((m["ended_at"].timestamp(), 1, mode, ABANDONED))
    timed.sort(key=lambda item: (item[0], item[1]))
    out = {"all": _summary([r for _, _, _, r in timed])}
    for mode in ("1v1", "2v2", "3v3"):
        out[mode] = _summary([r for _, _, m, r in timed if m == mode])
    return out


def _summary(results) -> dict:
    """One strip: the last LIST_SUMMARY_GAMES of `results` (oldest first) as W-L, form (newest first) and label;
    no games: 0 W, 0 L, an empty form. No score mean and no score reference (core.score is no kept stat)."""
    recent = list(results)[-LIST_SUMMARY_GAMES:]
    # The form reads newest first, left to right, as Home's strip
    form = list(reversed(recent))
    wins, losses = wins_losses(form)
    return {"games": len(recent), "wins": wins, "losses": losses, "form": form, "label": strip_label(len(recent))}
    # No goals-against total; the goals-against analysis left the product


# ---------------------------------------------------------------- one match

def _short(label: str) -> str:
    """'4:34 left' -> '4:34': the one clock label of every goal pin and goal card."""
    return label[:-5] if label.endswith(" left") else label


def _round(value):
    return round(value, 2) if value is not None else None


def list_overtime(game: dict, reports_dir) -> bool | None:
    """A list row's overtime from its games row (games.overtime, db step 9: 1 / 0); a row not filled yet
    (NULL, or a database before step 9 without the column) falls back to published_overtime's file read."""
    stored = game.get("overtime")
    if stored is not None:
        return bool(stored)
    return published_overtime(reports_dir, game.get("id"))


def published_overtime(reports_dir, game_id) -> bool | None:
    """A replay game's overtime for the Home and Session rows, read from its published
    debrief (reports/debrief/<game_id>.json, key result.overtime); None when the file is missing, unreadable or has no
    bool there (no "· OT" marker). No frames load."""
    import json
    if reports_dir is None or game_id is None:
        return None
    path = Path(reports_dir) / "debrief" / f"{game_id}.json"
    if not path.is_file():  # not published (yet): no marker
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warn("matches", exc, "published debrief overtime", once="matches-published-overtime")
        return None
    result = data.get("result") if isinstance(data, dict) else None
    value = result.get("overtime") if isinstance(result, dict) else None
    return value if isinstance(value, bool) else None


def played_text(con, game, looked=None) -> str | None:
    """The one match length of every page ("4:23 played": Home's card, the match view's hero). It is the stored
    detail's match clock (match_store, length_s: 300 less the seconds left at the end, overtime added; whole seconds),
    formatted by debrief.played_length as the sheet's meta.length. None without a stored detail (an older-version row
    returned as pending still carries its length_s): never the replay header's TotalSecondsPlayed (it runs on after
    0:00 until the ball lands, up to 11 s over the clock) and never the site's play time (the time base of the
    per-minute, per-five-minute and percent stats). `looked` is the caller's match_store.lookup answer (state, detail),
    so match_detail reads the row once. Read-only; never parses."""
    from backpost import debrief, match_store
    _state, detail = looked if looked is not None else match_store.lookup(con, game)
    return debrief.played_length((detail or {}).get("length_s"))


# The replay stats Home's last-game section shows, in this order. Controllable habits first (behind the ball
# and empty boost predict wins; supersonic and speed predict rank); goals, score, shots and saves follow the result and
# are never shown as a stat to improve. Boost collected stays neutral (no verdict), as everywhere. Boost stolen is
# not in it: the games column holds the whole game's total, and the stat is per five minutes (stat_list.PER_FIVE_KEYS).
INSIGHT_METRICS = ("percent_behind_ball", "percent_zero_boost", "percent_supersonic_speed", "avg_speed",
                   "percent_defensive_half", "bcpm")
_LOWER_IS_BETTER = {"percent_zero_boost", "percent_defensive_half"}  # Without a GC benchmark row to say it
WINS_MIN = 20  # Own wins needed before "your wins average" is shown
# The stat-site key of each stat tile (the games column a tile reads: Home's insight tiles above and the sheet and
# Home "This game" rows, debrief.SHORT_LABELS by their metric). A surface matches a tile against the highlights by
# this key, never by its label (the tiles keep their short labels, the highlights the registry's long ones).
# Only the columns whose site key is a kept stat (stat_list.KEPT); Home's insight tiles show those only.
TILE_KEYS = {m: k for m, k in stat_list.REPLAY_KEYS.items() if k in stat_list.KEPT_SET}


def tile_key(metric) -> str | None:
    """The site key of a tile's games column (TILE_KEYS); None for a column outside the site set."""
    return TILE_KEYS.get(metric)


def stat_highlights(con, game, *, abandoned=None, site=None, own=None, band: str | None = None,
                    left_out=None, player_ids=None) -> list[dict] | None:
    """The match's stat highlights (highlights.match_highlights), [] for an abandoned match, None when they
    cannot be built (logged). The usual it is measured against leaves out `left_out` (else average_out: abandoned
    and short games); a short game keeps its own highlights."""
    from backpost import highlights
    try:
        ab = abandoned_ids(con) if abandoned is None else abandoned
        if game.get("id") is not None and int(game["id"]) in ab:
            return []
        out = average_out(con, ab) if left_out is None else left_out
        return highlights.match_highlights(con, dict(game), abandoned=out, site=site, own=own, band=band,
                                           player_ids=player_ids)
    except Exception as exc:
        warn("matches", exc, "stat highlights", once="matches-highlights")
        return None


def home_insights(con, game) -> dict:
    """Home's last-game stats of a replay game, read from the database only (no frame parse).
    {"ref_label": the reference's name ("Champion"; "GC avg" without a band), "ref_kind": "band" | "gc" | None,
     "mode": "3v3", "stats": [one per INSIGHT_METRICS value present whose site key is kept (TILE_KEYS):
     {metric, key (its site key, TILE_KEYS), label,
     value (display units), value_text,
     ref, ref_text, ref_label (the band's name, else "GC avg"), gap_text, verdict "better" | "worse" | "par" | "neutral" | None
     (the stat against its reference, a number comparison), higher_is_better, wins_avg,
     wins_text, wins_n}], "highlights" (stat_highlights)}. No "fix" or "strength" key: no page reads one. The
     goals-against causes left with the analysis."""
    from backpost import report_fmt
    game = dict(game)
    playlist = game.get("playlist_id")
    kickoff = rank_benchmarks.kickoff_rank(con, playlist, game.get("player_id"), game.get("match_guid"))
    ko_band = kickoff["band"] if kickoff else None
    try:
        band = benchmarks.own_reference(con, playlist, band=ko_band, player_id=game.get("player_id"))
    except Exception as exc:  # no band table or thresholds: the GC avg
        warn("matches", exc, "own rank band")
        band = None
    benches = report._benchmarks(con)
    ref_kind = "band" if band else None
    present = [m for m in INSIGHT_METRICS if game.get(m) is not None and m in TILE_KEYS]  # Kept stats only
    ab = abandoned_ids(con)
    left_out = average_out(con, ab)
    win_stats: dict[str, tuple[float | None, int]] = {}
    if present and game.get("player_id") is not None:
        gid = game.get("id")
        excluded = sorted(left_out - ({int(gid)} if gid is not None else set()))
        if len(excluded) <= 500:
            cols = ", ".join(f"AVG({m}), COUNT({m})" for m in present)
            extra = f" AND id NOT IN ({','.join('?' * len(excluded))})" if excluded else ""
            row = con.execute(
                f"SELECT {cols} FROM games WHERE playlist_id = ? AND player_id = ? AND won = 1 AND id != ?{extra}",
                (playlist, game["player_id"], gid, *excluded)).fetchone()
            if row:
                for i, m in enumerate(present):
                    avg_v, cnt_v = row[2 * i], row[2 * i + 1]
                    if cnt_v and cnt_v >= WINS_MIN and avg_v is not None:
                        win_stats[m] = (float(avg_v), int(cnt_v))
        else:
            cols = ", ".join(present)
            totals = [[0.0, 0] for _ in present]
            for r in con.execute(
                    f"SELECT id, {cols} FROM games WHERE playlist_id = ? AND player_id = ? AND won = 1 AND id != ?",
                    (playlist, game["player_id"], gid)):
                if r[0] in left_out:
                    continue
                for i, v in enumerate(r[1:]):
                    if v is not None:
                        totals[i][0] += float(v)
                        totals[i][1] += 1
            for i, m in enumerate(present):
                if totals[i][1] >= WINS_MIN:
                    win_stats[m] = (totals[i][0] / totals[i][1], totals[i][1])
    stats = []
    for m in present:
        value = game.get(m)
        b = report._bench(benches, m, playlist)
        higher = bool(b[1]) if b else m not in _LOWER_IS_BETTER
        ref = (band or {}).get("values", {}).get(m) if band else None
        ref_label = band["label"] if ref is not None else None
        if ref is None and b:
            ref, ref_label = float(b[0]), GC_REF_LABEL
            ref_kind = ref_kind or "gc"
        value_text = report.fmt(m, value)
        ref_text = report.fmt(m, ref, True) if ref is not None else None
        verdict = report_fmt._status(value, ref, higher, metric=m) if ref is not None else None
        wins_avg, wins_n = win_stats.get(m, (None, 0))
        stats.append({"metric": m, "key": tile_key(m), "label": report.LABELS[m],
                      "value": _round(report_fmt.display(m, value)),
                      "value_text": value_text, "ref": None if ref is None else _round(report_fmt.display(m, ref)),
                      "ref_text": ref_text, "ref_label": ref_label,
                      "gap_text": report.shown_gap(m, value_text, ref_text) if ref_text else None,
                      "verdict": verdict, "higher_is_better": higher,
                      "wins_avg": None if wins_avg is None else _round(report_fmt.display(m, wins_avg)),
                      "wins_text": None if wins_avg is None else report.fmt(m, wins_avg, True), "wins_n": wins_n})
    ref_label = band["label"] if band else (GC_REF_LABEL if ref_kind == "gc" else None)
    return {"ref_label": ref_label, "ref_kind": ref_kind, "mode": game_mode(game), "stats": stats,
            "highlights": stat_highlights(con, game, abandoned=ab, left_out=left_out, band=ko_band)}


def _picked_band(con, game, band, player_ids=None) -> str | None:
    """The page's pick when the rank row has numbers for it: a rank key, or the lobbies with enough matches; else None
    (the row's own rank)."""
    if rank_benchmarks.is_valid_band(band) or lobby_baseline.picked(con, band, game["playlist_id"], game["player_id"],
                                                                    player_ids=player_ids):
        return band
    return None


def _rank_block(con, game, band: str | None = None, kickoff: dict | None = None, *, player_ids=None,
                abandoned=None) -> dict | None:
    """The Overview band selector. One band source for every surface, the stat site's computed stats
    (stat_list.band_baseline, single games). The own rank is that of the game's account: the rank as the match started
    (`kickoff`, rank_benchmarks.kickoff_rank), else its last reading. When neither exists, own and own_label are None
    and no picker item carries own=True. Gold..Grand Champion in 2v2 and 3v3 include step pills (I, II, III).
    `lobbies`: the row's one more choice (lobby_baseline.choice, less `player_ids`, the accounts ticked in Setup;
    `abandoned`: abandoned_ids, when the caller has read it); while it is the pick, no rank is `used`. None when
    band_baseline has none (casual, a playlist or band the file lacks)."""
    playlist, player_id = game["playlist_id"], game["player_id"]
    own_raw = kickoff["band"] if kickoff else rank_benchmarks.own_rank_key(con, playlist, player_id)
    own = stat_list.resolve_band(playlist, own_raw) if own_raw else None
    own_base_key = rank_benchmarks.base_band(own)
    picked = _picked_band(con, game, band, player_ids)
    default_key = own or "champion"
    used_base = stat_list.band_baseline(con, playlist, band=picked or default_key, player_id=player_id,
                                        player_ids=player_ids)
    if used_base is None and picked is not None:
        used_base = stat_list.band_baseline(con, playlist, band=default_key, player_id=player_id)
    if used_base is None:
        return None
    used = used_base["band"]
    used_base_key = rank_benchmarks.base_band(used)
    # The medians of the kept stats' games columns only (kept_metric)
    available = [{"band": b, "label": rank_benchmarks.LABELS[b], "values": values}
                 for b in rank_benchmarks.BAND_ORDER
                 if (values := {m: v for m, v in (benchmarks.band_values(playlist, b) or {}).items()
                                if kept_metric(m)})]
    picker = []
    for b in rank_benchmarks.BAND_ORDER:
        n = stat_list.band_replays(playlist, b)
        item: dict = {
            "band": b, "label": band_name(b),
            "own": own_base_key is not None and b == own_base_key,
            "used": b == used_base_key,
            "replays": n if n is not None and n < stat_list.MARK_REPLAYS else None,
            "dates": stat_list.band_dates(playlist, b),
        }
        if playlist in rank_benchmarks.STEP_PLAYLISTS and b in rank_benchmarks.STEP_PARENTS:
            steps = []
            for s in rank_benchmarks.STEPS_OF[b]:
                if not stat_list.band_cell(playlist, s):
                    continue
                sn = stat_list.band_replays(playlist, s)
                steps.append({
                    "band": s, "step": rank_benchmarks.band_step(s), "label": band_name(s),
                    "own": own is not None and s == own, "used": s == used,
                    "replays": sn if sn is not None and sn < stat_list.MARK_REPLAYS else None,
                    "dates": stat_list.band_dates(playlist, s),
                })
            if steps:
                item["steps"] = steps
        picker.append(item)
    detected = None if kickoff else rank_benchmarks.rank_read_at(con, playlist, player_id)
    own_label = kickoff["label"] if kickoff else rank_benchmarks.known_own_label(con, playlist, player_id)
    return {"available": available, "default": [used],
            "own": own, "own_label": own_label,
            "used": used, "used_label": band_name(used), "picker": picker,
            "reference": used, "reference_label": used_base["label"],
            "current": used, "current_label": used_base["label"],
            "replays": used_base["replays"], "dates": used_base.get("dates"),
            "detected_at": focus.shown(detected) if detected else None,
            "playlist_label": used_base["mode"],
            "lobbies": lobby_baseline.choice(con, playlist, player_id, player_ids=player_ids, abandoned=abandoned),
            "updated_at": (stat_list.baseline_data() or {}).get("built_at")}


# The match view's one stat table and the Home card's stat rows. One reference,
# the rank band's median of the stat site's computed stats (stat_list.band_baseline, the source of the highlights
# too); one own baseline, "your usual": the mean of your last highlights.OWN_GAMES values per stat on the
# playlist before this match (highlights.own_values, the highlight tiles' window). Only stats of the site set; boost
# used per minute is not in it (stat_list.HIDDEN).
# The match view's one table is the 13 kept stats, in KEPT order. The Home card keeps
# its stat highlights only: no stat rows (its old rows shots, score, saves and behind the ball are no kept stat, and
# Supersonic stays only as a highlight), so CARD_KEYS holds no key and stat_table answers None for it.
TABLE_KEYS = stat_list.KEPT
CARD_KEYS: tuple[str, ...] = ()


def band_name(band) -> str | None:
    """A band or exact step's name in full ('Grand Champion', 'Champion I', 'Grand Champion II'), or the lobbies'
    name; None for None."""
    if band == lobby_baseline.KEY:
        return lobby_baseline.LABEL
    return rank_benchmarks.band_label(band, full=True)


def _table_value(site: dict, game: dict, key: str) -> float | None:
    """The match's value of one site key: the owner's 'site_aligned' value, else the games column of that key. A
    per-five-minute stat has no column value (report.shown_value)."""
    from backpost import highlights
    if site.get(key) is not None:
        return site[key]
    column = next((m for m, k in stat_list.REPLAY_KEYS.items() if k == key), None)
    return highlights._num(report.shown_value(game, column)) if column else None


def stat_table(con, game, keys=TABLE_KEYS, *, abandoned=None, site=None, own=None,
               band: str | None = None, kickoff: dict | None = None, player_ids=None) -> dict | None:
    """One row per key of `keys` the match holds, in that order: {key, label (full name), short, unit, value,
    value_text, bar (0..1), band_median, band_text, band_tick, band_diff_text, side, usual, usual_text, usual_tick,
    usual_diff_text, usual_n, usual_series (the usual's games oldest first, this match last, stored units), usual_mean
    (stored units); better (stat_list.better_side of the playlist, "higher", "lower" or None)}; numbers in
    display units at the registry precision, with the mean rule for your usual (highlights.number_text). The table:
    {rows, band, band_label (in full), own_label (the own rank with its division, "Grand Champion I", from `kickoff` as
    in _rank_block), rank_known (an own rank exists), mode ("3v3"),
    scope (the usual's games: "3v3", or "Casual 3v3" off the ranked playlists), window (highlights.OWN_GAMES)}.
    No band fields without a band median; no usual fields under highlights.OWN_MIN_GAMES own values. None when the
    match holds none of the keys."""
    from backpost import highlights
    game = dict(game)
    site = highlights.match_values(con, game) if site is None else site
    values = {k: v for k in keys if (v := _table_value(site, game, k)) is not None}
    if not values:
        return None
    if own is None or not all(k in own for k in values):  # The usual leaves out every game out of the averages
        own = highlights.own_values(con, game, list(values), abandoned=average_out(con, abandoned))
    playlist = game.get("playlist_id")
    base = stat_list.band_baseline(con, playlist, band=band, player_id=game.get("player_id"), player_ids=player_ids)
    medians = (base or {}).get("values", {})
    lo_map, hi_map = (base or {}).get("lo", {}), (base or {}).get("hi", {})
    rows = []
    for key, value in values.items():
        w = stat_list.SITE_STATS[key]
        earlier = own.get(key, [])
        usual = sum(earlier) / len(earlier) if len(earlier) >= highlights.OWN_MIN_GAMES else None
        median = medians.get(key)
        shown = highlights._shown(w, value)
        shown_usual = highlights._shown(w, usual, mean=True)
        shown_median = highlights._shown(w, median)
        top = 100.0 if w.get("unit") == "%" else max(abs(shown), abs(shown_usual or 0), abs(shown_median or 0)) * 1.2

        def frac(v, top=top):
            return None if v is None or top <= 0 else round(min(1.0, max(0.0, v / top)), 4)

        better = stat_list.better_side(playlist, key) if isinstance(playlist, int) else None
        row = {"key": key, "label": w["label"], "short": w["short"], "unit": w.get("unit") or "",
               "value": shown, "value_text": highlights.number_text(w, value),
               "bar": frac(shown) or 0.0,
               "band_median": None, "band_text": None, "band_tick": None, "band_diff_text": None, "side": None,
               "usual": None, "usual_text": None, "usual_tick": None, "usual_diff_text": None,
               "usual_n": len(earlier), "usual_series": None, "usual_mean": None,
               "better": better}
        if median is not None:
            row.update(band_median=shown_median, band_text=highlights.number_text(w, median),
                       band_tick=frac(shown_median),
                       band_diff_text=highlights.diff_text(w, highlights.shown_diff(w, value, median)),
                       side=stat_list.range_side(value, lo_map.get(key), hi_map.get(key), better, w))
        if usual is not None:
            diff = highlights.shown_diff(w, value, usual, mean=True)
            row.update(usual=shown_usual, usual_text=highlights.number_text(w, usual, mean=True),
                       usual_tick=frac(shown_usual), usual_diff_text=highlights.diff_text(w, diff),
                       usual_series=[round(v, 4) for v in reversed(earlier)] + [round(value, 4)],
                       usual_mean=round(usual, 4))
        rows.append(row)
    mode = game_mode(game)
    band = base["band"] if base and medians else None
    try:
        own_label = (None if not band else kickoff["label"] if kickoff
                     else rank_benchmarks.known_own_label(con, playlist, game.get("player_id")))
    except Exception as exc:  # no rank table: the band name alone
        warn("matches", exc, "own rank label", once="matches-table-own-label")
        own_label = None
    return {"rows": rows, "band": band, "band_label": band_name(band), "own_label": own_label,
            "rank_known": bool(kickoff or base.get("rank_known")) if base else False,
            "mode": base["mode"] if base else mode,
            "scope": base["mode"] if base else playlist_label(playlist, mode),
            "window": highlights.OWN_GAMES}


def _flow_players_and_teams(detail: dict | None, owner_id) -> tuple[list[dict], dict[str, list]]:
    """Per-player and team-average boost series for `flow` from stored `boost_players`.
    Returns ([], {}) when `detail` has no `boost_players` (old row before rebuild, header-only, live-only)."""
    raw = (detail or {}).get("boost_players") or []
    if not raw:
        return [], {}
    flow_players = [
        {"id": bp["id"], "name": bp["name"], "team": TEAM.get(bp["team"], "blue"),
         "own": bool(owner_id and bp["id"] == owner_id), "series": bp["series"]}
        for bp in raw
    ]
    flow_teams: dict[str, list] = {}
    for team_name in ("blue", "orange"):
        series_list = [p["series"] for p in flow_players if p["team"] == team_name and p["series"]]
        if not series_list:
            flow_teams[team_name] = []
            continue
        sums: dict[int, float] = {}
        counts: dict[int, int] = {}
        max_s = 0
        for pts in series_list:
            for s, v in pts:
                si = int(s)
                if si > max_s:
                    max_s = si
                if v is not None:
                    sums[si] = sums.get(si, 0.0) + float(v)
                    counts[si] = counts.get(si, 0) + 1
        flow_teams[team_name] = [
            [s, round(sums[s] / counts[s], 1) if counts.get(s) else None]
            for s in range(max_s + 1)
        ]
    return flow_players, flow_teams


_THIRD_PCT_KEYS = (
    "positioning.percent_defensive_third",
    "positioning.percent_neutral_third",
    "positioning.percent_offensive_third",
)
_THIRD_TIME_KEYS = (
    "positioning.time_defensive_third",
    "positioning.time_neutral_third",
    "positioning.time_offensive_third",
)
_THIRD_ALL_KEYS = _THIRD_PCT_KEYS + _THIRD_TIME_KEYS


def _player_thirds_stats(con, game_id: int) -> dict[str, dict[str, float]]:
    """Stored site_aligned thirds (percent and time) per player id for one game; {} on error or missing rows."""
    import sqlite3
    from backpost import site_stats, stats_store
    try:
        key = stats_store.match_key_for_game(con, game_id)
        if not key:
            return {}
        marks = ",".join("?" * len(_THIRD_ALL_KEYS))
        rows = con.execute(
            f"SELECT player, stat_key, value FROM stat_values WHERE match_key = ? AND source = ? "
            f"AND player NOT LIKE 'team:%' AND player != 'match' AND stat_key IN ({marks})",
            (key, site_stats.SOURCE, *_THIRD_ALL_KEYS),
        ).fetchall()
    except sqlite3.Error as exc:
        warn("matches", exc, "positioning thirds read", once="matches-pos-thirds")
        return {}
    out: dict[str, dict[str, float]] = {}
    for player, stat_key, value in rows:
        if value is not None:
            out.setdefault(player, {})[stat_key] = float(value)
    return out


def _thirds_pct(stats: dict[str, float] | None) -> dict[str, float] | None:
    if not stats or not all(k in stats for k in _THIRD_PCT_KEYS):
        return None
    return {
        "defensive": round(stats[_THIRD_PCT_KEYS[0]], 1),
        "neutral": round(stats[_THIRD_PCT_KEYS[1]], 1),
        "offensive": round(stats[_THIRD_PCT_KEYS[2]], 1),
    }


def _team_thirds(player_ids: list[str], stats_by_player: dict[str, dict[str, float]]) -> dict[str, float] | None:
    sums = [0.0, 0.0, 0.0]
    for pid in dict.fromkeys(player_ids):
        st = stats_by_player.get(pid)
        if st and all(k in st for k in _THIRD_TIME_KEYS):
            for i, k in enumerate(_THIRD_TIME_KEYS):
                sums[i] += st[k]
    total = sum(sums)
    if total <= 0:
        return None
    return {
        "defensive": round(sums[0] / total * 100.0, 1),
        "neutral": round(sums[1] / total * 100.0, 1),
        "offensive": round(sums[2] / total * 100.0, 1),
    }


def _sum_heat_cells(cell_lists: list[list]) -> list:
    totals: dict[tuple[int, int], float] = {}
    for cl in cell_lists:
        for xi, yi, secs in cl:
            key = (int(xi), int(yi))
            totals[key] = totals.get(key, 0.0) + float(secs)
    return [[xi, yi, round(v, 1)] for (xi, yi), v in sorted(totals.items()) if v > 0]


def _positioning_players_and_teams(con, game: dict, detail: dict | None, detail_state: str,
                                   owner, own_team: int, own_known: bool, cells: list) -> dict:
    """Per-player and team heat grids and thirds for `positioning` from stored `heat_players` and site_aligned
    thirds. Missing, empty, or non-list `heat_players` (never decided by version) returns You only."""
    from backpost import match_store
    owner_id = game.get("player_id")
    stats = _player_thirds_stats(con, game["id"])
    raw_hp = (detail or {}).get("heat_players")
    raw = raw_hp if isinstance(raw_hp, list) else []
    pos_players = []
    for hp in raw:
        if not isinstance(hp, dict) or "id" not in hp:
            continue
        raw_cells = hp.get("cells")
        p_cells = raw_cells if isinstance(raw_cells, list) else []
        pid = hp["id"]
        pos_players.append({
            "id": pid,
            "name": hp.get("name") or "",
            "team": TEAM.get(hp.get("team")),
            "own": bool(owner_id and pid == owner_id),
            "heat_cells": p_cells,
            "max": max((c[2] for c in p_cells), default=0),
            "thirds": _thirds_pct(stats.get(pid)),
        })
    if not pos_players:
        reason = (
            "pending" if detail_state == match_store.PENDING else
            "unavailable" if detail_state == match_store.UNAVAILABLE else
            "no_heat_players"
        )
        you = {
            "id": getattr(owner, "remote_id", None) or (owner_id or ""),
            "name": getattr(owner, "name", None) or "You",
            "team": TEAM.get(own_team, "blue") if own_known else None,
            "own": True,
            "heat_cells": cells,
            "max": max((c[2] for c in cells), default=0),
            "thirds": _thirds_pct(stats.get(owner_id)) if owner_id else None,
        }
        return {"players": [you], "teams": [], "you_only": True, "you_only_reason": reason}
    own_side = TEAM.get(own_team, "blue")
    opp_side = TEAM.get(1 - own_team, "orange")
    pos_teams = []
    for tid, label, side in (("own", "Your team", own_side), ("opp", "Opponents", opp_side)):
        members = [p for p in pos_players if p["team"] == side]
        t_cells = _sum_heat_cells([p["heat_cells"] for p in members])
        pos_teams.append({
            "id": tid,
            "name": label,
            "team": side,
            "heat_cells": t_cells,
            "max": max((c[2] for c in t_cells), default=0),
            "thirds": _team_thirds([p["id"] for p in members], stats),
        })
    return {"players": pos_players, "teams": pos_teams, "you_only": False, "you_only_reason": None}


def _match_session_info(con, game: dict, when, tracked) -> tuple[str | None, int | None, int | None, list[dict], list[dict]]:
    """(session_label, session_game, session_games, run_games_rows, run_live_rows) for one opened match without
    loading every game or placing every session. Places only the target session (and any same-day sessions needed to
    disambiguate its label)."""
    import sqlite3
    from datetime import timedelta
    windows = focus.session_windows(con)
    run = focus.run_holding(windows, when)
    if run is None:
        return None, None, None, [], []
    run_games_rows = [g for g in focus.run_games(con, run["started_at"], run["ended_at"])
                      if focus.run_holding(windows, try_local(g["played_at"])) is run]
    day_lo = min(run["start"], when) - timedelta(days=1)
    day_hi = max(run["end"] or when, when) + timedelta(days=1)
    near_runs = [w for w in windows
                 if w["start"] <= day_hi and (w["end"] is None or w["end"] >= day_lo)]
    near_ids = {w["id"] for w in near_runs}
    win_start = min(w["start"] for w in near_runs)
    win_end = None if any(w["end"] is None for w in near_runs) else max(w["end"] for w in near_runs)
    runs_map: dict[int, dict] = {}

    def bucket(t):
        r = focus.run_holding(windows, t)
        if r is not None and r["id"] in near_ids:
            return runs_map.setdefault(r["id"], {"games": [], "live": [], "lost": [], "session": True,
                                                 "run_state": r["state"]})
        return None

    glo, ghi = focus._sql_window(win_start, win_end, utc=True)
    for g in _rows(con, f"SELECT id, played_at, duration_s, player_id FROM games "
                        f"WHERE {focus._range_sql('played_at', ghi)} ORDER BY played_at, id",
                   (glo,) if ghi is None else (glo, ghi)):
        b = bucket(try_local(g["played_at"]))
        if b is not None:
            b["games"].append(g)
    mlo, mhi = focus._sql_window(win_start, win_end, utc=False)
    m_args = (mlo,) if mhi is None else (mlo, mhi)
    live_tail = (
        f"FROM matches WHERE game_id IS NULL AND outcome != 'abandoned' AND {focus._range_sql('ended_at', mhi)} "
        "AND REPLACE(UPPER(match_guid), '-', '') NOT IN "
        "(SELECT REPLACE(UPPER(match_guid), '-', '') FROM games WHERE match_guid IS NOT NULL) "
        "ORDER BY ended_at, id"
    )
    try:
        live_rows = focus._select_live(
            con, "match_guid, ended_at, playlist, own_score, opp_score, won, mode", live_tail, m_args)
    except sqlite3.OperationalError as exc:
        if stat_list.is_missing_table(exc):
            warn("focus", exc, "live-only matches read", once="focus-live-only")
            live_rows = []
        else:
            raise
    live_parsed = []
    for guid, ended, playlist, own, opp, won, mode, began in live_rows:
        t = focus.stored_local(ended)
        if t is not None:
            live_parsed.append({"match_guid": guid, "ended_at": t,
                                "started_at": focus._live_started_local(began, t),
                                "playlist_id": playlist, "own_score": own, "opp_score": opp, "won": won,
                                "mode": mode})
    live_parsed.sort(key=lambda m: m["ended_at"])
    for m in live_parsed:
        b = bucket(m["ended_at"])
        if b is not None:
            b["live"].append(m)
    try:
        lost_rows = con.execute(
            "SELECT match_guid, ended_at FROM matches "
            f"WHERE outcome = 'abandoned' AND end_reason IS NOT NULL AND game_id IS NULL "
            f"AND {focus._range_sql('ended_at', mhi)} "
            "AND REPLACE(UPPER(match_guid), '-', '') NOT IN "
            "(SELECT REPLACE(UPPER(match_guid), '-', '') FROM games WHERE match_guid IS NOT NULL) "
            "ORDER BY ended_at, id", m_args).fetchall()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "no such table" in msg or "no such column" in msg:
            warn("matches", exc, "lost matches read", once="matches-lost-read")
            lost_rows = []
        else:
            raise
    lost_parsed = []
    for guid, ended in lost_rows:
        t = focus.stored_local(ended)
        if t is not None:
            lost_parsed.append({"match_guid": guid, "ended_at": t})
    lost_parsed.sort(key=lambda m: m["ended_at"])
    for m in lost_parsed:
        b = bucket(m["ended_at"])
        if b is not None:
            b["lost"].append(m)
    grouped = list(runs_map.values())
    for s in grouped:
        s["start"], s["end"] = session_bounds(s["games"], s["live"], s["lost"])
        s["at"] = s["start"]
    grouped.sort(key=lambda s: _session_ts_us(s))
    _label_sessions([s for s in grouped if s["session"] and s["at"] is not None])
    target = runs_map.get(run["id"])
    if target is None:
        return None, None, None, run_games_rows, []
    numbers = _numbered(target, tracked)
    counted_live = [m for m in target.get("live", []) if m.get("playlist_id") in tracked]
    return target.get("label"), numbers.get(("game", game["id"])), len(numbers), run_games_rows, counted_live


def _match_neighbors(con, game: dict, when) -> tuple[int | None, int | None]:
    """(older_game_id, newer_game_id) for the owner's games ordered by (try_local(played_at), id), using bounded
    queries instead of loading all games."""
    pid = game.get("player_id")
    gid = game["id"]
    if pid is None:
        return None, None
    if when is None:
        rows = con.execute("SELECT id, played_at FROM games WHERE player_id = ?", (pid,)).fetchall()
        def _key(r):
            t = try_local(r[1])
            return (0, t.timestamp(), r[0]) if t is not None else (1, 0.0, r[0])
        order = [r[0] for r in sorted(rows, key=_key)]
        at = order.index(gid) if gid in order else None
        older = order[at - 1] if at is not None and at > 0 else None
        newer = order[at + 1] if at is not None and at + 1 < len(order) else None
        return older, newer
    lo, hi = focus._sql_window(when, when, utc=True)
    mid_rows = con.execute(
        "SELECT id, played_at FROM games WHERE player_id = ? "
        "AND (played_at IS NULL OR (played_at >= ? AND played_at < ?))",
        (pid, lo, hi)).fetchall()
    mid = sorted(((try_local(p) or when, row_id) for row_id, p in mid_rows), key=lambda x: (x[0], x[1]))
    mid_ids = [row_id for _, row_id in mid]
    at = mid_ids.index(gid) if gid in mid_ids else None
    older = mid_ids[at - 1] if at is not None and at > 0 else None
    newer = mid_ids[at + 1] if at is not None and at + 1 < len(mid_ids) else None
    if older is None:
        prev_row = con.execute(
            "SELECT id, played_at FROM games WHERE player_id = ? AND played_at < ? "
            "ORDER BY played_at DESC, id DESC LIMIT 1", (pid, lo)).fetchone()
        if prev_row is not None:
            prev_t = try_local(prev_row[1])
            if prev_t is not None:
                p_lo, p_hi = focus._sql_window(prev_t, prev_t, utc=True)
                near = con.execute(
                    "SELECT id, played_at FROM games WHERE player_id = ? AND played_at >= ? "
                    "AND played_at < ? AND played_at < ?", (pid, p_lo, p_hi, lo)).fetchall()
            else:
                day = str(prev_row[1])[:10]
                near = con.execute(
                    "SELECT id, played_at FROM games WHERE player_id = ? AND played_at >= ? "
                    "AND played_at < ? AND played_at < ?", (pid, day, day + "\xff", lo)).fetchall()
            if near:
                older = max(((try_local(p) or when, row_id) for row_id, p in near), key=lambda x: (x[0], x[1]))[1]
            else:
                older = int(prev_row[0])
    if newer is None:
        next_row = con.execute(
            "SELECT id, played_at FROM games WHERE player_id = ? AND played_at >= ? "
            "ORDER BY played_at ASC, id ASC LIMIT 1", (pid, hi)).fetchone()
        if next_row is not None:
            next_t = try_local(next_row[1])
            if next_t is not None:
                n_lo, n_hi = focus._sql_window(next_t, next_t, utc=True)
                near = con.execute(
                    "SELECT id, played_at FROM games WHERE player_id = ? AND played_at >= ? "
                    "AND played_at < ? AND played_at >= ?", (pid, n_lo, n_hi, hi)).fetchall()
            else:
                day = str(next_row[1])[:10]
                near = con.execute(
                    "SELECT id, played_at FROM games WHERE player_id = ? AND played_at >= ? "
                    "AND played_at < ? AND played_at >= ?", (pid, day, day + "\xff", hi)).fetchall()
            if near:
                newer = min(((try_local(p) or when, row_id) for row_id, p in near), key=lambda x: (x[0], x[1]))[1]
            else:
                newer = int(next_row[0])
    return older, newer


def match_detail(con, game_id, reports_dir, cfg=None, band: str | None = None) -> dict:
    """One match for the native view: hero, verdict (the overlay's own builder), the stat highlights and the one
    stat table, every goal (for and against, numbered in match order), match flow,
    benchmark rows, scoreboard, empty-state strings; the Boost, Positioning and Speed tab model (boost,
    positioning, speed: report_data.tab_model) and report_url, the in-app route '#match/<id>'.
    Never parses replay frames (a game with no stored detail reads its roster from the stored subtr rows or the
    replay header: match_store.roster_without_detail). The frame-derived parts come from the stored detail
    (match_store, written when the pipeline processed the game); `detail_state` says "ready", "pending" (no detail of
    the current version yet: one rebuild is queued; a readable older row still supplies its old detail in the meantime)
    or "unavailable" (no replay file with no readable older detail, a file that is not shown to hold this match, or
    frames that the parser could not read: the header's roster only, match_store.header_detail)."""
    from backpost import debrief, live, match_store

    found = _rows(con, "SELECT * FROM games WHERE id = ?", (int(game_id),))
    if not found:
        return {"ok": False, "error": "This match wasn't found."}
    game = found[0]
    detail_state, detail = match_store.lookup(con, game)
    if detail_state == match_store.PENDING:
        match_store.request(con, game["id"])
    # the report's players: the stored roster; without a detail, the stored subtr rows or the replay HEADER (never
    # the frames), plus the live stream's overtime when no full frame detail already holds it
    players = match_store.players(detail) if detail is not None else match_store.roster_without_detail(con, game)
    overtime, length_s, series, marks, goal_rows, cells, speed = False, None, [], [], [], [], {}
    if detail is not None:
        overtime, length_s = detail["overtime"], detail["length_s"]
        series, marks, goal_rows = detail["boost"], detail["marks"], detail["goals"]
        # The Positioning heat cells and the Speed split (report_data._heat_and_speed at pipeline time)
        cells, speed = detail["cells"], detail["speed"]
    if detail is None or detail.get("frames") is False:
        guid = (detail or {}).get("match_guid") or game.get("match_guid")
        _live, live_ot = report._live_players(con, live.normalize_guid(guid) if guid else None)
        overtime = overtime or live_ot
    owner, own_team, mvp, team_score = report._scoreboard_facts(game, players, game["player_id"])
    if stat_list.is_solo(game.get("playlist_id"), game.get("team_size")):
        mvp = None  # Rocket League gives no MVP in 1v1 (the scoreboard tag and its label follow)
    own_known = owner is not None

    # hero
    when = try_local(game["played_at"])
    finish = None
    # No MVP or place on score in a 1v1 match: the hero finish is None
    if owner is not None and not stat_list.is_solo(game.get("playlist_id"), game.get("team_size")):
        rank = 1 + sum(1 for p in players if p.score > owner.score)
        finish = "you were MVP" if mvp is owner else f"you finished {report.ordinal(rank)} of {len(players)} on score"
    tracked = tracked_playlists(cfg)
    # Numbered as the list numbers it, placing only the run that holds this match
    label, number, count, run_games_rows, run_live_rows = _match_session_info(con, game, when, tracked)
    abandoned = abandoned_ids(con)
    # The run's games and tracked live-only matches (outside every run, no session line)
    session = report.session_line(run_games_rows, game["id"], abandoned, live=run_live_rows)
    older, newer = _match_neighbors(con, game, when)
    hero = {"result": _result(game, abandoned), "score": report_fmt.score_text(game["own_score"], game["opp_score"]),
            "own": game["own_score"], "opp": game["opp_score"],
            "team": TEAM.get(own_team) if own_known else None,
            "opp_team": TEAM.get(1 - own_team) if own_known else None,
            "playlist": _playlist(game), "playlist_id": game["playlist_id"],
            "date": report._when(when) if when else str(game["played_at"]),
            # The day played, without the time ("Sat, Nov 28"; the year only when it is not this year), the
            # only line under the result on the match page
            "day": _day(when) if when else None,
            # The stored match clock, the one length Home shows too (no header fallback while pending)
            "played": played_text(con, game, (detail_state, detail)), "overtime": bool(overtime),
            "finish": finish, "session_label": label, "session_game": number, "session_games": count,
            "session": session.removeprefix("Session: ") if session else None,
            "newer": newer,
            "older": older}

    # The one report model (verdict, rows, goal numbers, text) shared with the overlay
    model = debrief.game_model(con, game["id"], frames=False, cfg=cfg,
                               detail=detail if detail is not None and detail.get("frames") is not False else None)

    # match flow: boost held by match clock, every goal pinned with its clock label
    # `every` = all goals for and against in match-clock order
    goals, every, k, n = [], [], 0, 0
    # Every goal from the replay's goal events (clock, team side, scorer); goals against only when the games row
    # conceded (opp_score != 0, as debrief._goal_list)
    for mark, (team, _name, seconds, ot) in zip(marks, goal_rows):
        theirs = own_known and team != own_team
        clock_label = goal_clock_label({"seconds": seconds, "overtime": ot})
        pin = _short(clock_label)
        against_n = None
        if theirs and game["opp_score"] != 0:
            n += 1
            against_n = n
            every.append({"side": "against", "n": n, "clock": clock_label, "pin": pin, "scorer": mark["name"]})
        if own_known and not theirs:
            k += 1
            every.append({"side": "for", "n": k, "k": k, "clock": clock_label, "pin": pin, "scorer": mark["name"]})
        goals.append({"s": mark["s"], "team": TEAM.get(team, "blue"), "name": mark["name"], "pin": pin,
                      "against": bool(theirs), "n": against_n})
    # The model's goal numbering (every goal, for and against, in match order, the overlay's)
    nums = {(g["side"], g["n"]): g["num"] for g in model["goals"]}
    for entry in every:
        entry["num"] = nums.get((entry["side"], entry["n"]))
    zero = game["percent_zero_boost"]
    # Each team's scorers once, in order of that name's first goal
    scorers = {"blue": [], "orange": []}
    for g in goals:
        names = scorers.setdefault(g["team"], [])
        if g["name"] not in names:
            names.append(g["name"])
    flow_players, flow_teams = _flow_players_and_teams(detail, game["player_id"])
    flow = {"series": series, "players": flow_players, "teams": flow_teams,
            "goals": goals, "length": length_s or report.REGULATION_S,
            "zero": report.fmt("percent_zero_boost", zero) if zero is not None else None,
            "scorers": scorers, "goals_key": {k: list(v) for k, v in scorers.items()}}

    # The band rows: each games column of the site set with a band median, your value, the bar and per band the
    # median, its tick and the gap of the two values as shown (no GC average, no judging word, no tally)
    benches = report._benchmarks(con)
    kickoff = rank_benchmarks.kickoff_rank(con, game["playlist_id"], game["player_id"], game.get("match_guid"))
    ticked = getattr(cfg, "player_ids", None)
    rank = _rank_block(con, game, band=band, kickoff=kickoff, player_ids=ticked, abandoned=abandoned)
    used_band = rank["used"] if rank else None
    # The Boost / Positioning / Speed tabs from the helpers run once above
    tabs = report.tab_model(con, game, series, marks, cells, speed, benches,
                            report._own_ref(con, cfg, game["playlist_id"], band=used_band,
                                            player_id=game["player_id"]), abandoned=abandoned)
    tabs["positioning"].update(
        _positioning_players_and_teams(con, game, detail, detail_state, owner, own_team, own_known, cells)
    )

    # scoreboard
    teams = []
    for team in (0, 1):
        members = sorted((p for p in players if p.team == team), key=lambda p: -p.score)
        if members:
            teams.append({"team": TEAM[team], "name": report.TEAM_NAMES[team], "score": team_score.get(team),
                          "players": [{"name": p.name, "score": p.score, "goals": p.goals, "assists": p.assists,
                                       "saves": p.saves, "shots": p.shots, "owner": p is owner, "mvp": p is mvp}
                                      for p in members]})
    # The overlay's model fields under the app's keys (not its "This game" rows, which no app page draws any more;
    # the match view's stats are the one table, stat_table)
    from backpost import highlights
    try:
        site = highlights.match_values(con, game)
        need_keys = sorted((set() if game["id"] in abandoned else set(site))
                           | {k for k in TABLE_KEYS if _table_value(site, game, k) is not None})  # kept keys only
        left_out = average_out(con, abandoned)  # The usual leaves out every game out of the averages
        own = highlights.own_values(con, game, need_keys, abandoned=left_out) if need_keys else {}
    except Exception as exc:
        warn("matches", exc, "stat highlights", once="matches-highlights")
        site, own, left_out = None, None, None
    return {"ok": True, "game_id": game["id"], "hero": hero,
            "highlights": stat_highlights(con, game, abandoned=abandoned, site=site, own=own, band=used_band,
                                          left_out=left_out, player_ids=ticked),
            "verdict": model["verdict"],
            "empty": model["empty"], "text": model["text"],
            "goals": every,
            "flow": flow,
            "table": stat_table(con, game, abandoned=abandoned, site=site, own=own, band=used_band, kickoff=kickoff,
                                player_ids=ticked),
            **tabs,
            "scoreboard": {"teams": teams, "mvp": mvp.name if mvp else None},
            "report_url": _report_url(game, reports_dir), "rank": rank, "kickoff": kickoff,
            "detail_state": detail_state,
            "detail_reason": detail_reason(detail_state, game)}


DETAIL_REASONS = {"no_file": "The replay file is not on this PC.",
                  "frames": "The replay file could not be read for the match timeline."}


def detail_reason(state, game) -> str | None:
    """Why a match has no frame detail (match_store.lookup said UNAVAILABLE), in words for the match page: no
    replay file on this PC, or a file that gave no frames of this match. None for READY and PENDING."""
    from backpost import match_store
    if state != match_store.UNAVAILABLE:
        return None
    path = game.get("path")
    return DETAIL_REASONS["frames"] if path and Path(path).is_file() else DETAIL_REASONS["no_file"]
