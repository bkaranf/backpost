"""Replay-derived debrief facts. No rendering or UI state."""
from __future__ import annotations

import json
import re
import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from backpost import (benchmarks, focus, fsutil, metrics, rank_benchmarks, replay, report, report_fmt, report_html,
                      stat_list)
from backpost.debrief_ui import GC_REF_LABEL, count_gap
from backpost.replay import ParseError, roster
from backpost import timeutil
from backpost.timeutil import try_local
from backpost.logutil import warn
from backpost import brand  # The replay words

# The one set of empty-state strings. The app reads them through the Api (match detail, match
# list, Home); the overlay host (ui/src/overlay-host.ts) reads a payload's `empty` and otherwise keeps these same values as its defaults (the
# committed overlay payload fixtures stay unchanged).
EMPTY = {"no_goals": "No goals", "no_goals_yet": "No goals yet", "no_goals_against": "No goals against",
         # The match view's line under a part with no data (MatchView.tsx Flow, Boost, Positioning, Speed:
         # "Speed not available" over it); never a replay state word (the match view opens a read replay only)
         "no_replay": "The replay has no data for this.", "no_matches": "No matches yet"}

# Every report sentence the overlay (the overlay host (ui/src/overlay-host.ts)) and the app (the app controller (ui/src/shell/controller.ts)) print, beside EMPTY. Both
# travel in the payloads (`text` / `empty`); `{name}` fields are filled where the value is only known on the page
# (the goal being replayed), and game_model formats the rest per game (clean_sheet).
TEXT = {"report_ready": "Report ready",
        # The live pill's status until the report exists (brand.REPLAY_COMING, matches.LIVE_NOTE)
        "replay_pending": brand.REPLAY_COMING,
        # The verdict line of an abandoned game (the only verdict line)
        "abandoned": "Match abandoned. It stays off your record.",
        "tag_for": "Your team", "tag_against": "Against",
        "clean_sheet": "You made {saves}",
        "last": "your last {n}: {value}", "last_label": "your last {n}",
        "gc_label": GC_REF_LABEL,
        # The stat views (backpost/stat_views.py): Session's "your usual", Progress's band position and highest
        "usual_title": "This session and your usual",
        "usual_legend": "Usual: your mean per game in the {n} {mode} games of the 30 days before. Shaded: your usual "
                        "range (one standard deviation). Dots: the matches of this session, green won, red lost.",
        "usual_thin": "Your usual needs {need} {mode} matches from the 30 days before. You have {n}.",
        "usual_tonight": "This session", "usual_usual": "Usual", "usual_change": "Change",
        "new_highest": "New highest",
        "band_title": "You and {band}", "band_rank": "your rank band",
        "band_legend": "Shaded: the middle half of {band} {mode} players (25th to 75th percentile). Tick: their "
                       "median. Dot: your mean over {n} games.",
        "band_above": "above", "band_middle": "in the middle half", "band_below": "below", "band_of": "of {n} stats",
        "band_place_above": "Above the middle half", "band_place_middle": "In the middle half",
        "band_place_below": "Below the middle half", "band_range": "{band} {lo} to {hi}",
        "band_more": "Show all {n} stats", "band_less": "Show fewer stats",
        "band_none": "No analysed {mode} game in this range.",
        "band_no_band": "Your rank band has no {mode} baseline yet.",
        "records_title": "Your highest",
        "records_caption": "best single game of every analysed match, {n} games since {since}",
        "records_next": "Next best {value}", "records_session": "This session",
        "records_rest": "Every other stat", "records_all": "All",
        "records_none": "No analysed {mode} game yet."}

# The payload uses the design's short key; storage retains the metric's canonical key.
_METRIC_KEYS = {"percent_supersonic": "percent_supersonic_speed"}
# The "This game" rows' names are the stats' tile names from the one source (stat_list.SITE_STATS).
SHORT_LABELS = {key: stat_list.metric_short_name(_METRIC_KEYS.get(key, key))
                for key in ("shots", "score", "saves", "percent_behind_ball", "percent_supersonic")}
SHEET_MOVED_MAX = 5
_BANNED = re.compile(r"\b(?:because|led\s+to|cost|fault)\b", re.I)


def half_away(x, dp=0) -> str:
    """Round display numbers away from zero at ties, without negative zero or trailing .0."""
    value = Decimal(str(x)).quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP)
    if not value:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace("-", "\u2212")


def _whole(value) -> int:
    return int(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def ref_label(source) -> str:
    text = str(source or "").strip()
    if re.search(r"\bSSL\b", text, re.I):
        return "SSL median"
    if text.lower().endswith("median"):
        return text
    return GC_REF_LABEL  # The one GC fallback label (overlay, app, report tabs)


def _now():
    """The clock of "this year" (day_text); a test or a recorded run may put its own here."""
    from datetime import datetime
    return datetime.now()


def day_text(dt, now=None) -> str:
    """The day of `dt` as given in the user's Windows order (timeutil.day_text): 'Wed 25 Nov' or
    'Wed, Nov 25'; the year only when it is not this year. The engine twin of ui/src/format.ts dateShort."""
    return timeutil.day_text(dt, now if now is not None else _now())


def when_text(dt, now=None) -> str:
    """'Wed 25 Nov 10:52' (24 h, day first) or 'Wed, Nov 25, 10:52 AM' (12 h, month first): timeutil.when_text,
    format.ts dateTime's twin."""
    return timeutil.when_text(dt, now if now is not None else _now())


def format_hotkey(chord) -> list[str]:
    return [key.strip().capitalize() for key in str(chord or "").split("+") if key.strip()]


def plural(n, noun) -> str:
    if n == 1:
        word = noun
    elif noun == "goal against":
        word = "goals against"
    else:  # "match" -> "matches"
        word = noun + ("es" if noun.endswith(("ch", "sh", "s", "x")) else "s")
    return f"{n} {word}"


def clock_text(clock) -> str | None:
    if not clock or clock.get("seconds") is None:
        return None
    seconds = max(0, _whole(clock["seconds"]))
    text = f"{seconds // 60}:{seconds % 60:02d}"
    return f"+{text} OT" if clock.get("overtime") else text


def played_length(seconds) -> str | None:
    """The one match length text of every page ("4:23 played", also in overtime): the sheet's meta.length, and
    Home's card and the match view's hero through matches.played_text. `seconds` is the match clock's end (300 less
    the seconds left, overtime added), whole seconds by clock_text. None without a length above 0."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not seconds > 0:
        return None
    return f"{clock_text({'seconds': seconds})} played"


def safe(text) -> str | None:
    """A generated fact sentence, or None when it reads as a cause ("because", "led to", "cost", "fault")."""
    if _BANNED.search(text):
        print("debrief sentence dropped", flush=True)
        return None
    return text


def verdict(game, players, *, abandoned=False) -> dict:
    """The match's fact lines under the result: `line` says an abandoned game is abandoned (TEXT["abandoned"]) and
    is None otherwise; `sub` holds the parts "2nd of 6 on score (412)", "3 saves",
    "clean sheet" (no goal conceded) joined by the middle dot (the pages split them back into parts); players = the
    replay roster (the owner found by games.player_id)."""
    owner = next((p for p in players if p.remote_id == game["player_id"]), None)
    sub = []
    if owner and not stat_list.is_solo(game["playlist_id"], game["team_size"]):  # No place in 1v1
        rank = 1 + sum(p.score > owner.score for p in players)
        sub.append(f"{report.ordinal(rank)} of {len(players)} on score ({owner.score})")
    if game["saves"] is not None:
        sub.append(plural(int(game["saves"]), "save"))
    if game["opp_score"] == 0:
        sub.append("clean sheet")
    return {"line": TEXT["abandoned"] if abandoned else None, "sub": safe(" · ".join(sub))}


def _clock_order(clock):
    """Sort key of a goal clock label ("4:34", "4:34 left", "+0:12 OT"): regulation counts down, overtime after."""
    found = re.match(r"^(\+)?(\d+):(\d{2})", str(clock or ""))
    if not found:
        return float("inf")
    seconds = int(found[2]) * 60 + int(found[3])
    return 10000 + seconds if found[1] or "OT" in str(clock) else -seconds


def goal_numbers(clocks) -> list[int]:
    """Goal numbers 1..N in match order for goals given by their clock labels (input order kept for ties and
    unknown clocks), the overlay's numbering of every goal, for and against."""
    order = sorted(range(len(clocks)), key=lambda i: (_clock_order(clocks[i]), i))
    out = [0] * len(clocks)
    for num, i in enumerate(order, 1):
        out[i] = num
    return out


def _number(key, value, *, reference=False) -> str:
    if value is None:
        return "\u2013"
    if key.startswith("percent_"):  # Whole, own value and reference, by the one rule
        return half_away(report_fmt.whole_percent(value)) + "%"
    dp = (0 if key == "score" else 1) if reference else 0
    return half_away(value, dp)


def _own_band(con, game):
    """The owner's own band reference for the game's playlist, or None (the rows then stay on the GC
    avg)."""
    return benchmarks.own_reference(con, game["playlist_id"])


def _references(con, game, cfg, refs=True):
    """(benchmarks, own band) of one game, read once for its rows and its Home stat cards."""
    if not refs:
        return {}, None
    return benchmarks.load(cfg, con=con), _own_band(con, game)


def reference(con, game, cfg=None, references=None) -> dict:
    """The game's reference label, built once: the own band when the playlist has one
    ({label, legend "<Band> · 3v3 median", mode}), else the one GC fallback label (GC_REF_LABEL)."""
    _, band = references if references is not None else _references(con, game, cfg)
    if band is not None:
        mode = rank_benchmarks.PLAYLIST_LABELS.get(game["playlist_id"], game["playlist_id"])
        return {"label": band["label"], "legend": f"{band['label']} · {mode} median",
                "mode": rank_benchmarks.PLAYLIST_LABELS.get(game["playlist_id"])}
    return {"label": GC_REF_LABEL, "legend": GC_REF_LABEL, "mode": None}


def this_game_rows(con, game, cfg, *, refs=True, references=None) -> list[dict]:
    """The overlay's 5 "This game" rows (label, value, reference, your last N) for the app and the overlay."""
    return [{**row, "line": safe(row["line"])} for row in _rows(con, game, cfg, refs=refs, references=references)]


def _rows(con, game, cfg, *, refs=True, references=None):
    benches, band = references if references is not None else _references(con, game, cfg, refs)
    if not refs:
        benches, band = {}, None
    legend = reference(con, game, cfg, (benches, band))["legend"] if band else None
    from backpost.matches import short_ids, tile_key  # site keys + short-game average filter
    metric_names = [_METRIC_KEYS.get(k, k) for k in SHORT_LABELS]
    cur = con.execute(
        f"SELECT id, {', '.join(metric_names)} FROM games WHERE playlist_id = ? AND player_id = ? "
        "AND (played_at < ? OR (played_at = ? AND id <= ?)) ORDER BY played_at DESC, id DESC LIMIT -1",
        (game["playlist_id"], game["player_id"], game["played_at"], game["played_at"], game["id"]))
    try:
        short = short_ids(con)
        series_rows = []
        for row in cur:
            if row[0] not in short:
                series_rows.append(row[1:])
                if len(series_rows) == 10:
                    break
    finally:
        cur.close()
    series_rows.reverse()
    rows = []
    for idx, (key, label) in enumerate(SHORT_LABELS.items()):
        metric = metric_names[idx]
        value = game[metric]
        bench = benches.get(metric, {}).get(game["playlist_id"])
        series = [r[idx] for r in series_rows]  # Oldest to newest, anchored on game (short games under 3:00 omitted)
        average, slots, known = report.trend_average(series), len(series), sum(v is not None for v in series)
        ref_value = bench.value if bench else None
        source = ref_label(bench.source) if bench else None
        if band is not None:  # The own band's median replaces the GC avg on the sheet (display only)
            ref_value = band["values"].get(metric)
            bench = ref_value is not None
            source = band["label"] if bench else None
        last = TEXT["last"].format(n=slots, value=_number(key, average, reference=True)) if known >= 3 else None
        segments = [f"{label} {_number(key, value)}"]
        if bench:
            segments.append(f"{source} {_number(key, ref_value, reference=True)}")
        if last:
            segments.append(last)
        scale = report_html.meter_axis(metric, (value, ref_value))  # One axis that holds the value and its tick
        # Every row carries ref_label and ref_legend (the band legend, else the row's own label)
        rows.append({"key": key, "site_key": tile_key(metric), "label": label, "value": _number(key, value),
                     "ref": _number(key, ref_value, reference=True) if bench else None,
                     "ref_label": source, "ref_legend": legend if band is not None else source,
                     "last10": _number(key, average, reference=True) if known >= 3 else None,
                     "last_slots": slots, "last_text": last, "line": " · ".join(segments),
                     # The trend of the last N full games (raw values, oldest to newest; a short game under 3:00 is
                     # omitted) and its average; set with last10 only
                     "last_series": [None if v is None else round(float(v), 4) for v in series] if last else None,
                     "last_mean": round(average, 4) if last else None,
                     "bar": min(1, max(0, value / scale)) if value is not None else None,
                     "tick": min(1, max(0, ref_value / scale)) if ref_value is not None else None,
                     "scale_max": scale})
    return rows


def stat_cards(con, game, cfg=None, *, rows=None, references=None) -> list[dict]:
    """The "This game" rows as the app's Home stat cards: {label, value, ref, ref_label, ref_legend, bar, tick, delta},
    delta being the gap of the value and the reference as shown (report.shown_gap; a small count
    "<value> vs <ref>"). With the own band's medians: ref is that median, ref_label the band, ref_mode
    2v2/3v3."""
    benches, band = references if references is not None else _references(con, game, cfg)
    cards = []
    for row in rows if rows is not None else _rows(con, game, cfg, references=(benches, band)):
        metric = _METRIC_KEYS.get(row["key"], row["key"])
        value = game[metric]
        if band is not None:
            shown = report.fmt(metric, value) if value is not None else row["value"]
            delta = report.shown_gap(metric, shown, row["ref"]) if value is not None and row["ref"] else None
            cards.append({"label": row["label"], "site_key": row.get("site_key"), "value": shown,
                          "ref": row["ref"] or "–",  # The rows' 1 dp (overlay parity)
                          "ref_label": band["label"], "ref_legend": row["ref_legend"],
                          "ref_mode": rank_benchmarks.PLAYLIST_LABELS.get(game["playlist_id"]),
                          "bar": row["bar"] or 0, "tick": row["tick"] or 0, "delta": delta or "–"})
            continue
        bench = benches.get(metric, {}).get(game["playlist_id"])
        ref_value = bench.value if bench else None
        gap = None if value is None or ref_value in (None, 0) else (value - ref_value) / abs(ref_value) * 100
        if gap is None:
            delta = "–"
        else:
            delta = (count_gap(metric, ref_value, row["value"], row["ref"])
                     or report.shown_gap(metric, row["value"], row["ref"]) or "–")
        cards.append({"label": row["label"], "site_key": row.get("site_key"), "value": row["value"],
                      "ref": row["ref"] or "–",
                      "ref_label": row["ref_label"], "ref_legend": row["ref_legend"],
                      "bar": row["bar"] or 0, "tick": row["tick"] or 0, "delta": delta})
    return cards


def _usual_values(con: sqlite3.Connection, mks: list[str], this_mk: str | None) -> tuple[list[dict], dict]:
    """(the owner's values of the last USUAL_LAST games of `mks` that have values, oldest first; the owner's values
    of `this_mk`, {} without them). `mks` are the earlier games' match keys, oldest first; a key can repeat.

    The read walks back from the newest key in batches that double from USUAL_LAST and stops once USUAL_LAST games
    have values, so a dense history reads USUAL_LAST keys and a sparse one a few more batches; only a history with
    fewer than USUAL_LAST games with values reads every key. A key's values do not depend on the other keys of its batch (owner_match_values reads each match
    alone), so the games kept are the ones a read of every key keeps."""
    from backpost import stat_views
    by_mk: dict[str, dict | None] = {}
    newest_first: list[dict] = []
    end, size = len(mks), stat_views.USUAL_LAST
    pending = [this_mk] if this_mk else []  # The current game rides in the first batch: one query fewer
    while pending or (end > 0 and len(newest_first) < stat_views.USUAL_LAST):
        batch = mks[max(0, end - size):end]
        unread = [mk for mk in pending + batch if mk not in by_mk]
        pending = []
        if unread:
            by_mk.update(dict.fromkeys(unread))
            by_mk.update(stat_list.owner_match_values(con, unread))
        for mk in reversed(batch):
            if by_mk[mk]:
                newest_first.append(by_mk[mk])
                if len(newest_first) == stat_views.USUAL_LAST:
                    break
        end -= len(batch)
        size *= 2
    # Oldest first, as a read of every key gives them: the mean and the sd sum in this order, and a float sum in
    # another order can differ in its last digit.
    return newest_first[::-1], (by_mk.get(this_mk) or {}) if this_mk else {}


def sheet_moved(con: sqlite3.Connection, game: dict) -> dict | None:
    """The sheet's two lists "Moved toward SSL" and "Moved away from SSL" — this game against the usual of the 20
    earlier same-playlist games, largest move first, up to SHEET_MOVED_MAX (5) rows each; the rest (rows past the
    first five and the stats that did not move) on one line "About the same as your usual". A list row carries the word
    "Higher" or "Lower" (this game against SSL). A stat without an SSL median is in no list and not on that line.
    1v1 has no SSL side at all: None (the sheet keeps its 13-stat block). With fewer than 10 earlier games, carries
    "Your usual needs 10 games of <playlist>. You have N." """
    from backpost import matches, stat_views, stats_store
    pid = game.get("playlist_id")
    tsize = game.get("team_size")
    if stat_list.is_solo(pid, tsize) or pid is None:
        return None
    mode = rank_benchmarks.PLAYLIST_LABELS.get(pid) or (f"{tsize}v{tsize}" if tsize else "match")
    left_out = matches.average_out(con)
    this_id = game.get("id")
    this_when = try_local(game.get("played_at"))
    this_mk = stats_store.match_key(game.get("match_guid")) or stats_store.match_key(game.get("game_key"))
    player_id = game.get("player_id")
    candidates = []
    for gid, played, guid, gkey in con.execute(
            "SELECT id, played_at, match_guid, game_key FROM games WHERE playlist_id IS ? AND player_id IS ?",
            (pid, player_id)):
        if gid == this_id or gid in left_out:
            continue
        when = try_local(played)
        mk = stats_store.match_key(guid) or stats_store.match_key(gkey)
        if when is None or not mk:
            continue
        if this_when is not None and (when, gid) >= (this_when, this_id or 0):
            continue
        candidates.append((when, gid, mk))
    candidates.sort()
    earlier, this_vals = _usual_values(con, [mk for _, _, mk in candidates], this_mk)
    head = {"mode": mode, "n": len(earlier), "need": stat_views.USUAL_MIN,
            "toward_label": "Moved toward SSL", "away_label": "Moved away from SSL",
            "same_label": "About the same as your usual"}
    if len(earlier) < stat_views.USUAL_MIN:
        return {**head, "state": "thin",
                "text": f"Your usual needs {stat_views.USUAL_MIN} games of {mode}. You have {len(earlier)}.",
                "toward": [], "away": [], "same": []}
    ssl_cell = stat_list.band_cell(pid, "ssl")
    toward, away, same = [], [], []
    for key in stat_list.KEPT:
        val = this_vals.get(key)
        ssl_med = (ssl_cell.get(key) or {}).get("median")
        if val is None or ssl_med is None:
            continue
        u_vals = [v[key] for v in earlier if key in v]
        if len(u_vals) < stat_views.USUAL_MIN:
            continue
        u_mean = stat_views._mean(u_vals)
        sd = stat_views._sd(u_vals, u_mean)
        v_shown, u_shown = stat_views._mean_show(key, val), stat_views._mean_show(key, u_mean)
        change = stat_views._mean_diff(key, v_shown, u_shown)
        side = stat_views._change_side(val, u_mean, sd, ssl_med, change)
        if side not in ("toward", "away"):
            same.append({"key": key, "label": stat_list.full_name(key), "short": stat_list.short_name(key)})
            continue
        z = abs(val - u_mean) / sd
        scale = stat_views._scale(key)
        pr = int(stat_views._w(key).get("precision") or 0)
        p = stat_views._precision(key, val, u_mean)
        row = {"key": key, "label": stat_list.full_name(key), "short": stat_list.short_name(key),
               "unit": stat_views._w(key).get("unit") or "",
               "value": v_shown, "value_text": stat_views._text(key, val, pr),
               "usual": u_shown, "usual_text": stat_views._mean_text(key, u_mean),
               "change": change, "change_text": stat_views._diff_text(key, change, pr),
               "ssl": round(ssl_med * scale, 4), "ssl_text": stat_views._text(key, ssl_med, p),
               "ssl_word": stat_views._ssl_word(val, ssl_med), "z": round(z, 3), "side": side}
        (toward if side == "toward" else away).append(row)
    toward.sort(key=lambda r: (-r["z"], r["key"]))
    away.sort(key=lambda r: (-r["z"], r["key"]))
    rest = [{k: r[k] for k in ("key", "label", "short")} for r in toward[SHEET_MOVED_MAX:] + away[SHEET_MOVED_MAX:]]
    return {**head, "state": "ready", "text": None,
            "toward": toward[:SHEET_MOVED_MAX], "away": away[:SHEET_MOVED_MAX], "same": same + rest}


def _session(con, game_id):
    """The sheet's session line of the Rocket League run holding the game: "Session", then
    the app's wording "Game N" and from game 2 "2W 1L so far"; None outside every run."""
    rows = focus.run_rows(con, game_id)
    current = next((i for i, row in enumerate(rows, 1) if row["id"] == game_id), None)
    if current is None:
        return None
    from backpost import matches
    abandoned = matches.abandoned_ids(con)  # An abandoned game is in no W-L count
    rows = [row for row in rows[:current] if row["id"] not in abandoned]
    wins = sum(bool(row["won"]) for row in rows)
    losses = len(rows) - wins
    line = f"Session \u00b7 Game {current}"
    if current > 1:
        line += f" \u00b7 {wins}W {losses}L so far"
    return {"game": current, "wins": wins, "losses": losses, "line": line}


def is_abandoned(con, game_id) -> bool:
    """The one abandoned lookup (overlay, app match, Home card): the match's stored outcome is 'abandoned'."""
    row = con.execute("SELECT outcome FROM matches WHERE game_id = ?", (game_id,)).fetchone()
    return row is not None and row[0] == "abandoned"


def _goal_for(k, mark, overtime):
    second = mark["s"]
    clock = {"seconds": second - 300, "overtime": True} if overtime and second > 300 else {"seconds": 300 - second}
    return {"side": "for", "n": k, "k": k, "clock": clock_text(clock), "scorer": mark["name"]}


def _goal_list(game, frames, clock, overtime, team, derived=None) -> list[dict]:
    """Every goal, for and against, in match order, each with its shared `num` (goal_numbers), from the replay's
    goal marks: clock, team side and scorer (no per-goal analysis). `derived` (report_data.derived) gives the
    marks; None computes them here."""
    if derived is not None:
        marks = derived["marks"]
    else:
        marks = report._goal_marks(frames, clock) if frames is not None and clock else []
    out, k, n = [], 0, 0
    conceded = dict(game).get("opp_score")
    for mark in marks:
        if team is not None and mark["team"] == team:
            k += 1
            out.append(_goal_for(k, mark, overtime))
        elif team is not None and conceded != 0:  # none when the games row says no goal was conceded
            n += 1
            second = mark["s"]
            at = {"seconds": second - 300, "overtime": True} if overtime and second > 300 else {"seconds": 300 - second}
            out.append({"side": "against", "n": n, "clock": clock_text(at), "scorer": mark["name"],
                        "scorer_team": 1 - team})
    for entry, num in zip(out, goal_numbers([entry["clock"] for entry in out])):
        entry["num"] = num
    return sorted(out, key=lambda entry: entry["num"])


def clean_sheet_text(opp, saves) -> str | None:
    """The clean-sheet sentence ("You made 1 save") when no goal was conceded and saves were made, else None."""
    return TEXT["clean_sheet"].format(saves=plural(saves, "save")) if opp == 0 and saves else None


def _game_text(game) -> dict:
    """The payload's `text`: TEXT, with the sentences whose values this game knows formatted."""
    text = dict(TEXT)
    saves = int(game["saves"] or 0)
    text["clean_sheet"] = clean_sheet_text(game["opp_score"], saves)
    return text


def _safe_strings(value):
    """Guard generated sentences while preserving replay metadata and asset URIs."""
    generated = {("pill_lead",), ("verdict", "line"), ("verdict", "sub"),
                 ("rows", "*", "line"), ("session", "line")}

    def walk(item, path=()):
        if isinstance(item, str):
            return safe(item) if path in generated else item
        if isinstance(item, list):
            return [walk(child, path + ("*",)) for child in item]
        if isinstance(item, dict):
            return {key: walk(child, path + (key,)) for key, child in item.items()}
        return item

    return walk(value)


def _model(con, game_id, frames=None, cfg=None, *, derived=None, detail=None):
    cur = con.cursor()
    cur.row_factory = sqlite3.Row
    row = cur.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        raise KeyError(f"game {game_id} not found")
    game = dict(row)
    if frames is None:
        try:
            frames = replay.load_frames(game["path"])
        except (ParseError, OSError) as exc:
            warn("debrief", exc, "replay frames")
            frames = None
    elif frames is False:  # the Home card: stored facts only, no replay parse
        frames = None
    if frames is None:
        derived = None
    players, series, headers, boost_series = [], [], {}, []
    clock, length, overtime = None, None, False
    if frames is not None:
        headers = dict(frames["meta"].get("all_headers") or [])
        players = roster(frames["meta"])
        if derived is not None:  # The caller's report_data.derived bundle (matches.match_detail)
            clock, overtime, boost_series = derived["clock"], derived["overtime"], derived["boost"]
        else:
            times = report._times(frames)
            clock, overtime = report._match_clock(frames, times)
            if clock is None:
                clock = times
            boost_series = report._boost_series(clock, report._player_frames(frames, game["player_id"]),
                                                metrics.in_play_mask(frames))
        length = played_length(max(clock)) if clock else None
        series = [_whole(value) if value is not None else None for _, value in boost_series]
    elif detail is not None:  # The stored detail (match_store) of matches.match_detail, no parse
        from backpost import match_store
        headers = {"MapName": detail["map"]} if detail.get("map") else {}
        players = match_store.players(detail)
        overtime, boost_series = detail["overtime"], detail["boost"]
        clock = [detail["length_s"]] if detail["length_s"] is not None else None  # only its max is read here
        derived = {"marks": detail["marks"]}  # _goal_list's marks
        length = played_length(detail["length_s"])
        series = [_whole(value) if value is not None else None for _, value in boost_series]
    owner =next((p for p in players if p.remote_id == game["player_id"]), None)
    team = owner.team if owner else None
    abandoned = is_abandoned(con, game_id)
    goals = _goal_list(game, frames, clock, overtime, team, derived)
    references = _references(con, game, cfg)
    own, opp = game["own_score"], game["opp_score"]
    model = {"game_id": game_id,
             "result": {"word": "Win" if game["won"] else "Loss", "own": own, "opp": opp,  # Sentence case
                        "overtime": overtime, "abandoned": abandoned, "owner_team": team,
                        "team_name": report.TEAM_NAMES.get(team)},
             "won": None if abandoned or own == opp or game["won"] is None else bool(game["won"]),
             "abandoned": abandoned,
             "verdict": verdict(game, players, abandoned=abandoned),
             # The five "This game" rows left the sheet; Home keeps its stat cards (same rows)
             "goals": goals, "rows": [],
             "stat_cards": stat_cards(con, game, cfg, references=references),
             "ref": reference(con, game, cfg, references),
             "empty": dict(EMPTY), "text": _game_text(game)}
    context = {"game": game, "headers": headers, "length": length, "series": series}
    return model, context


def game_model(con, game_id, frames=None, cfg=None, *, derived=None, detail=None) -> dict:
    """The one report model of a game, every field the overlay sheet and the app
    (Home, Overview) show: result, abandoned, pending (always False), lead (always None), verdict,
    goals (every goal, for and against, match order, each with its shared `num`), rows (this game), stat_cards, ref
    (the reference label), empty and text. frames=None reads the replay, False skips it.
    debrief.build, matches.match_detail and the app's Home card only add their own fields to it. Derived =
    report_data.derived of the caller's frames, so the frame helpers run once; None computes here. `detail` (with
    frames=False) is the stored match_store detail of matches.match_detail: the frame parts without a parse."""
    return _model(con, game_id, frames, cfg, derived=derived, detail=detail)[0]


def build(con, game_id, frames=None, cfg=None, *, derived=None) -> dict:
    """Build one self-contained descriptive debrief from stored facts and replay evidence: game_model plus the
    overlay-only fields (meta, hotkeys, session, series, pill, the stat highlights). No text
    line; `coaching` stays "none" (the overlay host accepts a replay report by that key), `next` and `voice` None."""
    model, context = _model(con, game_id, frames, cfg, derived=derived)
    game = context["game"]
    abandoned = model["abandoned"]
    against = sorted((g for g in model["goals"] if g["side"] == "against"), key=lambda g: g["n"])
    goals = [{key: value for key, value in g.items() if key != "side"} for g in against]
    goals_for = [{"k": g["k"], "clock": g["clock"], "scorer": g["scorer"], "num": g["num"]}
                 for g in model["goals"] if g["side"] == "for"]
    when = try_local(game["played_at"])
    word = model["result"]["word"]
    data = {"version": 1, "game_id": game_id, "match_guid": game.get("match_guid"),
            "coaching": "none",  # The overlay host takes a replay report by this key
            "result": model["result"],
            # The game label ("Ranked 3v3", report_fmt.playlist_label) and the id
            "meta": {"playlist": report_fmt.playlist_label(game["playlist_id"], f"{game['team_size']}v{game['team_size']}"),
                     "playlist_id": game["playlist_id"],
                     "mode": f"{game['team_size']}v{game['team_size']}",
                     "map": arena_name(context["headers"].get("MapName")),
                     "length": context["length"], "ended_at_epoch": int(when.timestamp()) if when else None},
            "when": when_text(when) if when else None,
            "pill_lead": ("Match abandoned" if abandoned
                          else f"{word} {report_fmt.score_text(game['own_score'], game['opp_score'])}"),
            "next": None, "verdict": model["verdict"],  # No pill line 2 from the engine (empty until the UI stream)
            "goals": goals,
            "goals_for": goals_for,
            "clean_sheet": {"saves": int(game["saves"] or 0)} if game["opp_score"] == 0 else None,
            "rows": model["rows"], "series": context["series"], "session": _session(con, game_id),
            "hotkeys": {"report": format_hotkey(getattr(cfg, "overlay_hotkey_report", "ctrl+shift+r")),
                        "hide": format_hotkey(getattr(cfg, "overlay_hotkey_toggle", "ctrl+shift+f8"))},
            "empty": model["empty"],  # The overlay's empty-state strings travel with the payload
            "text": model["text"]}  # And its report sentences
    from backpost.matches import stat_highlights
    data["highlights"] = stat_highlights(con, game)  # The match's stat highlights (None when not built)
    from backpost.stat_list import owner_summary
    try:  # The owner's stored stats through the registry; a failed read costs only the stats tiles
        data["stats"] = owner_summary(con, [game_id])
    except Exception as exc:
        warn("debrief", exc, "sheet stats read")
        data["stats"] = {"error": True}  # the sheet shows "Stats unavailable" in place of the tiles
    try:  # The sheet's two lists (Moved toward SSL / Moved away from SSL)
        data["moved"] = sheet_moved(con, game)
    except Exception as exc:
        warn("debrief", exc, "sheet moved read")
        data["moved"] = None
    data["voice"] = None  # The key stays null for the pages (empty until the UI stream)
    return _safe_strings(data)


def write(payload, reports_dir="reports", name=None) -> Path:
    """Publish a debrief payload; the path is absolute (resolved against the data root, the engine's cwd),
    because the debrief window process runs in the bundle folder."""
    path = Path(reports_dir).resolve() / "debrief" / f"{name or payload['game_id']}.json"
    fsutil.publish_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path


# Lighting and weather variants use the same arena display name.
_ARENAS = {
    "stadium": "DFH Stadium",
    "eurostadium": "Mannfield",
    "trainstation": "Urban Central",
    "uf": "Beckwith Park",
    "neotokyo": "Neo Tokyo",
}
_VARIANTS = {"day", "night", "dusk", "dawn", "rainy", "stormy", "foggy", "standard"}


def arena_name(map_name) -> str | None:
    """Display a replay MapName, prettifying unknown codes and omitting absent ones."""
    if not map_name or not str(map_name).strip():
        return None
    code = re.sub(r"_p$", "", str(map_name).strip(), flags=re.I)
    parts = code.lower().split("_")
    if parts[0] in _ARENAS and all(part in _VARIANTS for part in parts[1:]):
        return _ARENAS[parts[0]]
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", code)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return " ".join(name.replace("_", " ").split()).title() or None
