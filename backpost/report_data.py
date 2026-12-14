"""Report data from the replay frames, benchmarks, deltas and trends (moved verbatim from backpost/report.py). tab_model builds the Boost / Positioning / Speed tabs of matches.match_detail
from the frame helpers below, the one computation path for those numbers."""
from __future__ import annotations

import json
import math

from backpost import benchmarks as bm
from backpost.constants import BOOST_MAX_RAW, SUPERSONIC_SPEED
from backpost.metrics import METRICS, _body, _tracked
from backpost.debrief_ui import GC_REF_LABEL  # The one GC fallback label
from backpost.replay import remote_id_str
from backpost.report_fmt import (
    LABELS, REGULATION_S, SLOW_SPEED, TREND_GAMES, UU_TO_KMH, X_BINS, X_RANGE, Y_BINS, Y_RANGE, _NEUTRAL_METRICS,
    _status, display, fmt,
)
from backpost.logutil import warn


# ---------- data ----------

def _benchmarks(con) -> dict[str, dict[str, list]]:
    """Effective benchmarks as stored by leaks.recompute (config overrides included), else packaged."""
    row = con.execute("SELECT value FROM meta WHERE key = 'benchmarks'").fetchone()
    if row and row[0]:
        try:
            return json.loads(row[0])
        except ValueError as exc:
            warn("report", exc, "benchmarks row parse")
    return {m: {str(pl): [b.value, b.higher_is_better] for pl, b in per.items()} for m, per in bm.load().items()}


def _bench(benches, metric, playlist_id):
    """[value, higher_is_better] or None."""
    b = (benches.get(metric) or {}).get(str(playlist_id))
    return b if b and b[0] else None


def _player_frames(frames: dict, player_id: str) -> list:
    for rid, data in frames["frame_data"]["players"]:
        if remote_id_str(rid) == player_id:
            return data.get("frames") or []
    return []


def _data(frame) -> dict | None:
    return (frame.get("Data") or None) if isinstance(frame, dict) else None


def _times(frames: dict) -> list[float]:
    meta = frames["frame_data"]["metadata_frames"]
    t0 = meta[0]["time"] if meta else 0.0
    return [m["time"] - t0 for m in meta]


def _goal_frames(frames: dict, n: int) -> list[tuple[int, int, str]]:
    headers = dict(frames["meta"]["all_headers"])
    out = []
    for g in headers.get("Goals") or []:
        fr = g.get("frame")
        if isinstance(fr, int) and 0 <= fr < n:
            out.append((fr, int(g.get("PlayerTeam", 0)), str(g.get("PlayerName", ""))))
    return out


def _match_clock(frames: dict, times: list[float]) -> tuple[list[float] | None, bool]:
    """Elapsed match clock (s) per frame from seconds_remaining, and whether the game went to overtime.
    In overtime the replay counts seconds_remaining up again from 0, so the clock reads 5:00 + that count.
    None when the metadata frames carry no clock."""
    meta = frames["frame_data"]["metadata_frames"]
    rem = [m.get("seconds_remaining") for m in meta]
    if not rem or any(not isinstance(r, (int, float)) for r in rem):
        return None, False
    first_zero = next((i for i, r in enumerate(rem) if r <= 0), None)
    overtime = first_zero is not None and any(r > 0 for r in rem[first_zero:])
    out = []
    for i, r in enumerate(rem):
        if overtime and i >= first_zero:
            out.append(float(REGULATION_S + r))
        else:
            out.append(float(REGULATION_S - r))
    return out, overtime


def _boost_series(clock_s: list[float], pframes: list, in_play=None) -> list:
    """Last in-play boost per clock second; out-of-play frames seal the second against later updates."""
    last: dict[int, float] = {}
    sealed: set[int] = set()
    for i, (c, f) in enumerate(zip(clock_s, pframes)):
        second = int(c)
        if in_play is not None:
            if not in_play[i]:
                sealed.add(second)
                continue
            if second in sealed:
                continue
        d = _data(f)
        if d and d.get("boost_amount") is not None:
            last[second] = round(d["boost_amount"] * 100.0 / BOOST_MAX_RAW, 1)
    if not clock_s:
        return []
    out, held = [], None
    for s in range(int(max(clock_s)) + 1):
        held = last.get(s, held)
        out.append([s, held])
    return out


def _goal_marks(frames: dict, clock_s: list[float]) -> list[dict]:
    return [{"s": round(clock_s[fr], 1), "team": team, "name": name}
            for fr, team, name in _goal_frames(frames, len(clock_s))]


def _boost_series_by_player(frames: dict, clock_s: list[float], in_play=None, *,
                            owner_id=None, owner_series: list | None = None) -> dict[str, list]:
    """Per-player boost series keyed by remote_id_str, using the same helper and rules as the owner's series.
    A player with no frames gets []. Reuses `owner_series` when `owner_id` matches and has frames."""
    from backpost import report
    out: dict[str, list] = {}
    for rid, data in (frames.get("frame_data") or {}).get("players") or []:
        pid = remote_id_str(rid)
        pf = (data.get("frames") or []) if isinstance(data, dict) else []
        if not pf:
            out[pid] = []
        elif owner_series is not None and pid == owner_id:
            out[pid] = owner_series
        else:
            out[pid] = report._boost_series(clock_s, pf, in_play)
    return out


def derived(frames: dict, player_id) -> dict:
    """The frame-derived bundle of one game, computed once and shared by
    matches.match_detail and debrief.game_model: times, clock (the match clock, else the frame times), overtime,
    in_play (metrics.in_play_mask), player_frames (the owner's), boost (_boost_series), boost_by_player
    (_boost_series_by_player: every player's series, [] for a player with no frames) and marks (_goal_marks; []
    on an empty clock, debrief's rule). The helpers run through the report facade (report._goal_marks, ...), so a
    patch there still applies."""
    from backpost import metrics, report  # report imports this module
    times = report._times(frames)
    clock, overtime = report._match_clock(frames, times)
    if clock is None:
        clock = times
    in_play = metrics.in_play_mask(frames)
    pframes = report._player_frames(frames, player_id)
    boost = report._boost_series(clock, pframes, in_play)
    boost_by_player = _boost_series_by_player(frames, clock, in_play, owner_id=player_id,
                                              owner_series=boost if pframes else None)
    return {"times": times, "clock": clock, "overtime": overtime, "in_play": in_play, "player_frames": pframes,
            "boost": boost, "boost_by_player": boost_by_player,
            "marks": report._goal_marks(frames, clock) if clock else []}


def _zero_spans(series: list) -> list[list[int]]:
    spans, start = [], None
    for s, v in series:
        if v is not None and v <= 0:
            start = s if start is None else start
        elif start is not None:
            spans.append([start, s])
            start = None
    if start is not None:
        spans.append([start, series[-1][0] + 1])
    return spans


def _tracked_pairs(times: list[float], pframes: list):
    """(earlier frame, seconds) for consecutive frames that are both tracked (tracked seconds)."""
    n = min(len(times), len(pframes))
    for i in range(n - 1):
        if _tracked(pframes[i]) and _tracked(pframes[i + 1]):
            yield pframes[i], times[i + 1] - times[i]


def _heat_and_speed(times: list[float], pframes: list, team: int):
    grid = [[0.0] * Y_BINS for _ in range(X_BINS)]
    speed = {"slow": 0.0, "boost": 0.0, "supersonic": 0.0}
    sign = 1.0 if team == 0 else -1.0
    for frame, dt in _tracked_pairs(times, pframes):
        body = _body(frame)
        loc, vel = body.get("location") or {}, body["linear_velocity"]
        if "x" in loc and "y" in loc:
            x, ty = loc["x"], sign * loc["y"]
            xi = min(X_BINS - 1, max(0, int((x - X_RANGE[0]) / (X_RANGE[1] - X_RANGE[0]) * X_BINS)))
            yi = min(Y_BINS - 1, max(0, int((ty - Y_RANGE[0]) / (Y_RANGE[1] - Y_RANGE[0]) * Y_BINS)))
            grid[xi][yi] += dt
        v = math.sqrt(vel["x"] ** 2 + vel["y"] ** 2 + vel["z"] ** 2)
        speed["supersonic" if v >= SUPERSONIC_SPEED else "boost" if v >= SLOW_SPEED else "slow"] += dt
    cells = [[xi, yi, round(grid[xi][yi], 1)] for xi in range(X_BINS) for yi in range(Y_BINS) if grid[xi][yi] > 0]
    return cells, {k: round(v, 1) for k, v in speed.items()}


def _heat_cells(times: list[float], pframes: list, team: int) -> list:
    """Sparse heat grid ([xi, yi, secs] of X_BINS x Y_BINS) oriented to `team`'s goal at row 0."""
    if not pframes:
        return []
    grid = [[0.0] * Y_BINS for _ in range(X_BINS)]
    sign = 1.0 if team == 0 else -1.0
    for frame, dt in _tracked_pairs(times, pframes):
        body = _body(frame)
        loc = body.get("location")
        if not isinstance(loc, dict):
            continue
        x, y = loc.get("x"), loc.get("y")
        if x is not None and y is not None:
            ty = sign * y
            xi = min(X_BINS - 1, max(0, int((x - X_RANGE[0]) / (X_RANGE[1] - X_RANGE[0]) * X_BINS)))
            yi = min(Y_BINS - 1, max(0, int((ty - Y_RANGE[0]) / (Y_RANGE[1] - Y_RANGE[0]) * Y_BINS)))
            grid[xi][yi] += dt
    return [[xi, yi, round(grid[xi][yi], 1)] for xi in range(X_BINS) for yi in range(Y_BINS) if grid[xi][yi] > 0]


def _heat_cells_by_player(frames: dict, times: list[float], team: int, *,
                          owner_id=None, owner_cells: list | None = None) -> dict[str, list]:
    """Per-player sparse heat grid keyed by remote_id_str, oriented to `team`'s goal at row 0.
    A player with no frames or unreadable frames gets [] (logged by index; never costs the owner's detail)."""
    from backpost import report
    out: dict[str, list] = {}
    for idx, (rid, data) in enumerate((frames.get("frame_data") or {}).get("players") or []):
        pid = remote_id_str(rid)
        pf = (data.get("frames") or []) if isinstance(data, dict) else []
        if not pf:
            out.setdefault(pid, [])
        elif owner_cells is not None and pid == owner_id:
            out[pid] = owner_cells
        else:
            try:
                out[pid] = report._heat_cells(times, pf, team)
            except Exception as exc:
                warn("report", exc, f"heat cells for player {idx}")
                out.setdefault(pid, [])
    return out


def shown_value(game, metric):
    """Display only: a game's stat as the pages show it; shooting with no shot taken is no value
    (metrics.py stores 0.0), so it reads '–' and stays unrated."""
    value = game.get(metric) if hasattr(game, "get") else game[metric]
    if metric == "shooting_percentage" and value is not None:
        shots = game.get("shots") if hasattr(game, "get") else game["shots"]
        if shots is not None and float(shots) == 0:
            return None
    return value


def _deltas(game, benches):
    pl = game["playlist_id"]
    rated, unrated = [], []
    for m in METRICS:
        value = shown_value(game, m)
        if value is None:
            if m == "avg_amount" or (m == "shooting_percentage" and game[m] is not None):
                unrated.append((m, None))
            continue
        b = _bench(benches, m, pl)
        if not b:
            unrated.append((m, float(value)))
            continue
        delta = (float(value) - b[0]) / b[0]
        neutral = m in _NEUTRAL_METRICS
        signed = delta if neutral or b[1] else -delta
        # "delta" is judged (positive = better); "raw" is the plain signed difference that every report chart,
        # number and word show (neutral deltas).
        rated.append({"metric": m, "delta": round(signed * 100, 1), "raw": round(delta * 100, 1), "value": float(value),
                      "bench": float(b[0]), "neutral": neutral, "higher": bool(b[1])})
    rated.sort(key=lambda r: r["delta"])
    return rated, unrated


def _own_ref(con, cfg, playlist, band: str | None = None) -> dict | None:
    """The band's reference (benchmarks.own_reference) plus its caption
    "<Label> · <3v3> median", or None: every report surface then stays on the GC avg."""
    from backpost import rank_benchmarks
    ref = bm.own_reference(con, playlist, band=band)
    if ref is None:
        return None
    mode = rank_benchmarks.PLAYLIST_LABELS.get(playlist)
    return dict(ref, caption=f"{ref['label']} · {mode} median" if mode else f"{ref['label']} median")


def _band_value(band_ref, metric):
    value = (band_ref or {}).get("values", {}).get(metric)
    return None if value is None else float(value)


def _band_rated(rated, band_ref) -> list[dict]:
    """The rated rows re-based on the own band's median (bench and raw gap); the judged delta stays GC-based.
    Metrics without an own band median are left out."""
    out = []
    for r in rated:
        ref = _band_value(band_ref, r["metric"])
        if ref in (None, 0):
            continue
        out.append(dict(r, bench=ref, raw=round((r["value"] - ref) / abs(ref) * 100, 1)))
    return out


def _trends(con, game, benches, metrics, band_ref=None):
    from backpost import matches
    short = matches.short_ids(con)
    pl = game["playlist_id"]
    out = []
    for m in metrics:
        if m not in METRICS:
            continue
        rows = [
            r for r in con.execute(
                f"SELECT id, played_at, {m} FROM games WHERE playlist_id = ? AND player_id = ? AND {m} IS NOT NULL "
                "AND (played_at < ? OR (played_at = ? AND id <= ?)) ORDER BY played_at DESC, id DESC LIMIT ?",
                (pl, game["player_id"], game["played_at"], game["played_at"], game["id"],
                 TREND_GAMES + len(short))).fetchall()
            if r[0] not in short
        ][:TREND_GAMES]
        b = _bench(benches, m, pl)
        ref = _band_value(band_ref, m) if band_ref else (float(b[0]) if b else None)
        out.append({"metric": m, "values": [float(r[2]) for r in reversed(rows)],
                    "bench": ref, "higher": bool(b[1]) if b else True,
                    "includes_this": bool(rows) and rows[0][0] == game["id"]})
    return out


# ---------- The Boost / Positioning / Speed tab model (matches.match_detail) ----------

# Each category carries its own recent-games trend. The Boost and Speed
# trends repeated Overview numbers and are gone; positioning.trends holds the behind-the-ball row,
# speed.trends stays an (empty) list.
CAT_TREND_METRICS = {"boost": (),
                     "positioning": ("percent_defensive_half", "percent_behind_ball"),
                     "speed": ()}
TREND_MIN_GAMES = 5  # Fewer games than this draw no sparkline, only the wait line


def _trend_wait(n: int, newer: bool = False) -> str:
    """The wait line under the 'Trend' kicker; `newer` when the stat has fewer games than the charts beside
    it (a newer stat)."""
    text = f"{n} game{'' if n == 1 else 's'} so far. The chart starts at {TREND_MIN_GAMES}."
    return f"Newer stat. {text}" if newer else text


def _trend_rows(trends, band_ref=None) -> list[dict]:
    """The trend rows of one tab (_trends rows: metric, values, bench, higher, includes_this) with what the app
    draws: label, the values as shown (text), the display values for the sparkline, and either the reference line
    ("Last 9 games; GC avg 71%, dashed") or, under TREND_MIN_GAMES games, the wait line (no 'last N' count then)."""
    rows = [t for t in trends or [] if t["values"]]
    most = max((len(t["values"]) for t in rows if len(t["values"]) >= TREND_MIN_GAMES), default=0)
    name = band_ref["label"] if band_ref else GC_REF_LABEL
    out = []
    for tr in rows:
        m, n, bench = tr["metric"], len(tr["values"]), tr["bench"]
        ref = f"{name} {fmt(m, bench, True)}, dashed" if bench is not None else (
            f"no {band_ref['label']} median" if band_ref else f"no {GC_REF_LABEL}")
        out.append(dict(tr, label=LABELS[m], n=n, text=[fmt(m, v) for v in tr["values"]],
                        shown=[round(display(m, v), 2) for v in tr["values"]],
                        bench_shown=round(display(m, bench), 2) if bench is not None else None,
                        ref=f"Last {n} games; {ref}" if n >= TREND_MIN_GAMES else None,
                        wait=_trend_wait(n, newer=bool(most) and n < most) if n < TREND_MIN_GAMES else None))
    return out


def _boost_tab(game, series, marks) -> dict:
    """Boost held per match second with the zero-boost spans shaded and the goal marks (team and clock only:
    no scorer names); no Overview rows, no trend."""
    zero = game["percent_zero_boost"]
    if not series:
        title = "Boost timeline not available"
    elif zero is not None:
        title = f"You spent {fmt('percent_zero_boost', zero)} at zero boost"
    else:
        title = "Your boost through the match"
    return {"title": title, "series": series, "zero_spans": _zero_spans(series),
            "goals": [{"s": g["s"], "team": g["team"]} for g in marks]}


_SPEED_KEYS = {"slow": "movement.percent_slow_speed",
               "boost": "movement.percent_boost_speed",
               "supersonic": "movement.percent_supersonic_speed"}


def _positioning_tab(game, cells, benches, band_ref, trends) -> dict:
    """The heat grid ([xi, yi, secs] per cell of X_BINS x Y_BINS, your goal at yi 0) and the
    title "You spent N% of play in your own half, above / below / close to the <band> median of Y" and the rows
    Time in your half and Time behind the ball against the reference (with ref_value, diff, diff_text, side)."""
    from backpost import highlights, stat_list
    half = game["percent_defensive_half"]
    pl = game["playlist_id"]
    if half is not None:
        b = _bench(benches, "percent_defensive_half", pl)
        ref = _band_value(band_ref, "percent_defensive_half") if band_ref else b[0] if b else None
        title = f"You spent {fmt('percent_defensive_half', half)} of play in your own half"
        if ref is not None:
            st = _status(half, ref, True)
            rel = "close to" if st == "par" else "above" if half > ref else "below"
            name = f"{band_ref['label']} median" if band_ref else GC_REF_LABEL
            title += f", {rel} the {name} of {fmt('percent_defensive_half', ref, True)}"
    elif cells:
        own = sum(c[2] for c in cells if c[1] < Y_BINS // 2)
        title = f"You spent {own / sum(c[2] for c in cells) * 100:.0f}% of play in your own half"
    else:
        title = "Positioning not available"
    cell = stat_list.band_cell(pl, band_ref["band"]) if band_ref else {}
    rows = []
    for m in ("percent_defensive_half", "percent_behind_ball"):
        if game[m] is None:
            continue
        b = _bench(benches, m, pl)
        site_key = stat_list.REPLAY_KEYS[m]
        w = stat_list.SITE_STATS[site_key]
        ref_value = diff = diff_text = side = None
        if band_ref:
            value = _band_value(band_ref, m)
            ref = f"{band_ref['label']} {fmt(m, value, True)}" if value is not None else ""
            if value is not None:
                entry = cell.get(site_key) or {}
                lo, hi = stat_list._num(entry.get("p25")), stat_list._num(entry.get("p75"))
                better = stat_list.better_side(pl, site_key) if isinstance(pl, int) else None
                ref_value = highlights._shown(w, value)
                diff = highlights.shown_diff(w, game[m], value)
                diff_text = highlights.diff_text(w, diff)
                side = stat_list.range_side(game[m], lo, hi, better, w)
        else:
            ref = f"{GC_REF_LABEL} {fmt(m, b[0], True)}" if b else ""
        rows.append({"metric": m, "label": LABELS[m], "value": fmt(m, game[m]), "ref": ref,
                     "ref_value": ref_value, "diff": diff, "diff_text": diff_text, "side": side})
    return {"title": title, "heat_cells": cells, "max": max((c[2] for c in cells), default=0),
            "x_bins": X_BINS, "y_bins": Y_BINS, "rows": rows, "trends": _trend_rows(trends, band_ref)}


def _speed_tab(game, speed, band_ref=None) -> dict:
    """Seconds slow / fast (boost speed) / supersonic and their shares (the title is the game's
    percent_supersonic_speed; no vs-rank clause, no Average speed row, no trend). With `band_ref`, each bar carries
    ref_share, ref_pct, diff (in points), diff_text and side against the chosen rank's middle half."""
    from backpost import highlights, stat_list
    speed = {k: float((speed or {}).get(k) or 0.0) for k in ("slow", "boost", "supersonic")}
    total = sum(speed.values())
    pl = game["playlist_id"]
    cell = stat_list.band_cell(pl, band_ref["band"]) if band_ref else {}
    slow, sonic = SLOW_SPEED * UU_TO_KMH, SUPERSONIC_SPEED * UU_TO_KMH
    bars = []
    for key, name, rng in (("slow", "Slow", f"under {slow:.0f} km/h"),
                           ("boost", "Fast", f"{slow:.0f} to {sonic:.0f} km/h"),
                           ("supersonic", "Supersonic", f"{sonic:.0f} km/h and up")):
        pct = speed[key] / total * 100 if total else 0.0
        ref_share = ref_pct = diff = diff_text = side = None
        if band_ref and total:
            site_key = _SPEED_KEYS[key]
            w = stat_list.SITE_STATS[site_key]
            entry = cell.get(site_key) or {}
            med = stat_list._num(entry.get("median"))
            if med is not None:
                lo, hi = stat_list._num(entry.get("p25")), stat_list._num(entry.get("p75"))
                better = stat_list.better_side(pl, site_key) if isinstance(pl, int) else None
                ref_share = round(med, 2)
                ref_pct = fmt("percent_supersonic_speed", med, True)
                diff = highlights.shown_diff(w, pct, med)
                diff_text = highlights.diff_text(w, diff)
                side = stat_list.range_side(pct, lo, hi, better, w)
        bars.append({"key": key, "name": name, "range": rng, "secs": speed[key], "share": round(pct, 2),
                     "pct": fmt("percent_supersonic_speed", pct), "ref_share": ref_share, "ref_pct": ref_pct,
                     "diff": diff, "diff_text": diff_text, "side": side})
    if not total:
        return {"title": "Speed not available", **speed, "bars": [], "trends": []}
    stat = game["percent_supersonic_speed"]
    share = float(stat) if stat is not None else speed["supersonic"] / total * 100
    return {"title": f"Supersonic for {fmt('percent_supersonic_speed', share)} of play", **speed, "bars": bars,
            "trends": []}


def tab_model(con, game, series, marks, cells, speed, benches, band_ref) -> dict:
    """matches.match_detail's boost, positioning and speed keys from the frame
    helpers (_boost_series, _goal_marks, _heat_and_speed) the caller ran once, the stored benchmarks and the rank
    reference (_own_ref; None: the GC avg)."""
    trends = _trends(con, game, benches, CAT_TREND_METRICS["positioning"], band_ref)
    return {"boost": _boost_tab(game, series, marks),
            "positioning": _positioning_tab(game, cells, benches, band_ref, trends),
            "speed": _speed_tab(game, speed, band_ref)}
