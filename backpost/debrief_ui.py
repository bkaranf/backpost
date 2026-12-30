"""Debrief state, line protocol and physical placement; no window dependencies."""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

from backpost.guids import safe_guid
from backpost.live import TEAM_FACTS, FreePlaySnapshot, normalize_guid
from backpost.logutil import warn
from backpost.opener import front_words
from backpost.report_fmt import PLAYLIST_MODES as _PLAYLIST_MODES, playlist_label, score_text

# The brand pill, 360 x 96 24 px from the top-right of the 1080p
# stage, and the sheet, 720 x 820 docked right with a 24 px margin and centred (docs/design-system/mockups.html 01, 02)
PILL_READY_COMPACT = (1536, 24, 360, 96)
PILL_ANALYSING = (1536, 24, 360, 96)  # the small pill box (every state but ready; the window's start box)
SHEET = (1176, 130, 720, 820)
# The lobby, 312 stage px wide, on the right under the pill's place (top 132 = 24 + 96 + 12), its right
# edge at the pill's right edge; its height follows the drawn card (backpost.card). It never
# scales below 1 (its 14 px text stays 14 screen px on a 1280 x 800 screen) and grows with the screen height above
# 1080, capped so the card stays within LOBBY_MAX_WIDTH of the screen width (lobby_place).
# LOBBY_CARD_H is the usual card, a 3v3 with the key hint line (ui/src/surfaces/lobby.css; 176 for a 2v2, 192 and
# 148 with no key held and no button). The window's start box takes it, so the first lobby after an app start needs no
# second placement (debriefwin._reveal); another height still gets its own (debriefwin._card_rect).
LOBBY_CARD_H = 220
LOBBY = (1584, 132, 312, LOBBY_CARD_H)
LOBBY_MAX_WIDTH = 0.6
END_HOLD_S = 120  # The post-match hold without a Free Play session expires (never while a surface still has time)
# The pill shows 10 s. The 10 s are on-screen time. The count pauses while the
# pill is hidden (another app in front, the sheet open, not in Free Play) and resumes when it is on screen again.
PILL_SHOW_S = 10
PILL_SHOWN_WAIT_S = 5  # How long the count waits for the host to put the pill on screen before it starts anyway
PILL_TIMER_OP = "pill_timer"  # {"op", "ms": on-screen ms left, "total_ms"} each time the count starts or resumes
# The log names the real screen state, not the op ("pill shown <state>" stays the op line)
PILL_ON_SCREEN_LINE = "debrief: pill on screen{again} ({left:.1f} s left)"
PILL_COUNT_LINE = "debrief: pill count started{again} ({why}, {left:.1f} s left)"
# The pill's first mark is the mode. The live mode comes from the player count ("other" when it is not 2/4/6);
# a mode that is not "NvN" with N in 1-4 falls back to the playlist's mode, else none (never "0v0" or "other").
PLAYLIST_MODES = _PLAYLIST_MODES  # the one table (report_fmt.PLAYLIST_MODES)
UNSAVED_REPLAY_HINT = "No replay saved: live stats only"


# A replay's write time may lead the match end the watcher saw by this much (the game writes it at the end)
REPLAY_LEAD_S = 5.0


class ReplayFolder:
    """One listing of the replay folder: each `.replay` file's stem (hyphens out, lower case) and write time. The
    one rule of a saved replay (holds) for the post-match pill and the live note of the Matches and Session pages."""

    def __init__(self, files):
        self._stems = frozenset(stem for stem, _ in files)
        self._times = sorted(when for _, when in files if when is not None)

    def holds(self, match_guid, ended_at=None, until=None) -> bool:
        """True when a replay's stem is `match_guid` (case and hyphens aside), or a replay was written at or after
        `ended_at` - REPLAY_LEAD_S (a finite epoch). With `until` (the next match's end, an epoch) a replay
        written at or after `until` - REPLAY_LEAD_S is that match's, not this one's."""
        import bisect
        norm = str(match_guid).replace("-", "").lower() if isinstance(match_guid, str) and match_guid.strip() else ""
        if norm and norm in self._stems:
            return True
        if not _finite(ended_at):
            return False
        first = bisect.bisect_left(self._times, float(ended_at) - REPLAY_LEAD_S)
        if first >= len(self._times):
            return False
        return not _finite(until) or self._times[first] < float(until) - REPLAY_LEAD_S


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def read_replay_folder(demos_dir, skip=frozenset()) -> ReplayFolder | None:
    """`demos_dir` listed once (os.scandir, no recursion), leaving out the files in `skip` (paths as
    os.path.normcase(os.path.abspath(path))). An empty listing only when the folder does not exist (nothing was saved
    there); None when no folder is given or it cannot be listed for any other reason (a file in its place, a bad
    name, a broken cloud-folder link): then nothing shows whether a replay was saved."""
    if demos_dir is None:
        return None
    try:
        with os.scandir(demos_dir) as scan:
            entries = list(scan)
    except (OSError, ValueError) as exc:
        if isinstance(exc, FileNotFoundError):  # No folder: no replay was saved there
            return ReplayFolder([])
        warn("debrief", exc, "replay folder scan", once="debrief-replay-scan")
        return None
    files = []
    for entry in entries:
        if not entry.name.lower().endswith(".replay"):
            continue
        if skip and os.path.normcase(os.path.abspath(entry.path)) in skip:
            continue
        try:
            if not entry.is_file():
                continue
        except OSError as exc:
            warn("debrief", exc, f"replay check {entry.name}", once="debrief-replay-file")
            continue
        try:
            when = entry.stat().st_mtime
        except OSError as exc:  # The stem still names its match
            warn("debrief", exc, f"replay stat {entry.name}", once="debrief-replay-stat")
            when = None
        files.append((os.path.splitext(entry.name)[0].replace("-", "").lower(), when))
    return ReplayFolder(files)


def has_replay_for_match(demos_dir, match_guid, ended_at=None) -> bool:
    """True when `demos_dir` holds a replay of the match (ReplayFolder.holds, no later match known). False when
    `demos_dir` is absent or cannot be listed."""
    listing = read_replay_folder(demos_dir)
    return listing is not None and listing.holds(match_guid, ended_at)


def mode_label(mode, playlist=None) -> str | None:
    """"1v1" to "4v4" for a valid `mode`, else the playlist's mode (PLAYLIST_MODES), else None."""
    if isinstance(mode, str) and len(mode) == 3 and mode[1] == "v" and mode[0] in "1234" and mode[2] in "1234":
        return mode
    if isinstance(playlist, int) and not isinstance(playlist, bool):
        return PLAYLIST_MODES.get(playlist)
    return None


def pill_fact(line, *, solo=False) -> str | None:
    """The pill's plain fact line of a live report: the owner's own counts. With solo (a 1v1 match) the line is
    goals, saves and shots, with no assists."""
    if not isinstance(line, dict):
        return None
    fields = (("goals", "goal"), ("saves", "save"), ("shots", "shot")) if solo else (
        ("goals", "goal"), ("assists", "assist"), ("saves", "save"), ("shots", "shot"))
    parts = []
    for key, noun in fields:
        value = line.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        parts.append(f"{value} {noun}{'' if value == 1 else 's'}")
    return ", ".join(parts)


def known_goals(goals, own, opp) -> list[dict] | None:
    """A live match's goals (the Stats API's goal list, or the live report's stored one read back by
    matches.live_fields) when they are known, else None. They are known from a list that holds at least as many
    goals as the score, or from an empty one at 0-0 (a match with no goal). A list shorter than the score is not
    known: Backpost joined after some or all of the goals. Anything but a list is not known either."""
    if not isinstance(goals, list):
        return None
    listed = [dict(goal) for goal in goals if isinstance(goal, dict)]
    return listed if len(listed) >= (own or 0) + (opp or 0) else None


# The live sheet shows the exact live counts only; the live rates (LIVE_RATES) are
# stored raw in the live file (live_metrics_raw) and shown only by the app's live-only card (rates=True)
LIVE_METRICS = ("score", "goals", "shots", "saves", "assists")
LIVE_RATES = ("avg_speed", "percent_supersonic_speed")
# The live sheet's meter floors report.METER_SCALE has no entry for (floors, not cuts: report_html.meter_axis)
_LIVE_FLOOR = {"goals": 3, "assists": 3}
# Per-game counts; below COUNT_GAP_BELOW a percent gap overstates, so the row shows
# "<value> vs <ref>"
COUNT_METRICS = frozenset({"goals", "assists", "saves", "shots", "demos"})
COUNT_GAP_BELOW = 5


def count_gap(metric, ref, shown, ref_shown) -> str | None:
    """"<value> vs <ref>" for a count metric whose reference is below COUNT_GAP_BELOW, else None
    (the caller keeps its percent gap); the overlay, the Home cards and the app's Session and Matches views share it."""
    if metric in COUNT_METRICS and ref is not None and abs(ref) < COUNT_GAP_BELOW:
        return f"{shown} vs {ref_shown}"
    return None


GC_REF_LABEL = "GC avg"  # The one GC fallback label (debrief.ref_label, report.py, overlay, app)


def band_reference(con, playlist, player_id=None):
    """The own band reference of the account `player_id` for the live rows, {"label": "<Band> median", "values":
    {metric: median}} (benchmarks.own_reference: the own band's site medians), or None when the band has no
    median for any live metric (the rows then keep the packaged GC benchmark)."""
    if con is None or not isinstance(playlist, int) or isinstance(playlist, bool):
        return None
    from backpost import benchmarks
    try:
        ref = benchmarks.own_reference(con, playlist, player_id=player_id)  # The own band, not re-derived here
    except Exception as exc:  # no thresholds for this playlist, or no readable table: GC as before
        warn("debrief", exc, "band reference", once="band-reference")
        return None
    if not ref:
        return None
    values = {metric: float(median) for metric, median in (ref.get("values") or {}).items()
              if metric in LIVE_METRICS and isinstance(median, (int, float)) and not isinstance(median, bool)}
    if not values:
        return None
    return {"label": f"{ref['label']} median", "values": values}


def _num(value):
    """A number as JS prints it in a template literal (155.0 -> "155")."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def live_headline(rows, result, line, *, solo=False):
    """The live sheet's headline band (formerly the overlay host (ui/src/overlay-host.ts) liveBand), built once here.
    The sheet shows the exact live counts only, so no stat leads. The line is the result ('Win 3-1' / 'Loss 1-5' /
    'Match abandoned'), never a diagnosis; the sub is the stat line alone, "" with no stat. {"line", "sub"}. `rows`
    is kept for the callers' shape. With solo (a 1v1 match) the sub leaves out assists."""
    from backpost import matches
    result = result if isinstance(result, dict) else {}
    own, opp = result.get("own"), result.get("opp")
    text = (f"{'Win' if str(result.get('word') or '').lower() == 'win' else 'Loss'} {'' if own is None else _num(own)}-"
            f"{'' if opp is None else _num(opp)}")
    if result.get("abandoned"):
        text = matches.ABANDONED_LINE
    stats = line if isinstance(line, dict) else {}
    sub = [f"Score {_num(stats['score'])}"] if stats.get("score") is not None else []
    fields = (("goals", "goal"), ("saves", "save"), ("shots", "shot")) if solo else (
        ("goals", "goal"), ("assists", "assist"), ("saves", "save"), ("shots", "shot"))
    for key, noun in fields:
        if stats.get(key) is not None:
            sub.append(f"{_num(stats[key])} {noun}{'' if stats[key] == 1 else 's'}")
    return {"line": text, "sub": " · ".join(sub)}


def live_rows(metrics, line, playlist, con=None, band=None, *, rates=False, solo=None):
    """The one live metric row builder {metric, label, value, ref, ref_label, delta,
    status, bar, tick}. Each metric is judged against the owner's own band median when the band has one (`band` as
    band_reference gives it, else read from `con`), else against the packaged GC benchmark; the replay report's
    labels and formatting helpers (speed shown in km/h). The live sheet's rows are the
    exact counts (LIVE_METRICS) only; `rates` (the app's live-only card, matches._live_reference) also builds the
    LIVE_RATES rows first. solo (None: from the playlist's fixed mode) leaves out the assists row in a 1v1 match.
    The rows stay the live counts here (the live report file and its pins); the app's payloads keep only the
    rows of kept stats (matches.live_card, matches.kept_metric)."""
    from backpost import benchmarks, report, report_html
    if solo is None:
        solo = (isinstance(playlist, int) and not isinstance(playlist, bool)
                and PLAYLIST_MODES.get(playlist) == "1v1")
    if band is None and con is not None:
        band = band_reference(con, playlist)
    band_values = band.get("values") if isinstance(band, dict) and isinstance(band.get("values"), dict) else {}
    benches = benchmarks.load()
    values = dict(metrics) if isinstance(metrics, dict) else {}
    line = line if isinstance(line, dict) else {}
    values.update({key: line.get(key) for key in ("score", "goals", "shots", "saves", "assists")})
    rows = []
    for metric in (LIVE_RATES if rates else ()) + LIVE_METRICS:
        if solo and metric == "assists":
            continue
        value = values.get(metric)
        value = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
        bench = benches.get(metric, {}).get(playlist) if isinstance(playlist, int) else None
        higher = bench.higher_is_better if bench else True
        if isinstance(band_values.get(metric), (int, float)):
            ref, ref_label = float(band_values[metric]), str(band.get("label") or "Band median")
        else:
            ref, ref_label = (bench.value if bench else None), GC_REF_LABEL
        raw = None if value is None or not ref else (value - ref) / abs(ref) * 100
        # The single meter's axis holds the value and the reference (goals, assists: the live floor)
        scale = report_html.meter_axis(metric, (value, ref), _LIVE_FLOOR.get(metric))
        shown, ref_shown = report.fmt(metric, value), report.fmt(metric, ref, True)
        if raw is None:
            delta = "–"  # – when empty
        else:
            delta = count_gap(metric, ref, shown, ref_shown) or report.shown_gap(metric, shown, ref_shown) or "–"
        rows.append({"metric": metric, "label": report.LABELS[metric], "value": shown,
                     "ref": ref_shown, "ref_label": ref_label, "delta": delta,
                     "status": (report._status(value, ref, higher, metric=metric)
                                if value is not None and ref is not None else "par"),
                     "bar": None if value is None else min(1, max(0, report.display(metric, value) / scale)),
                     "tick": None if ref is None else min(1, max(0, report.display(metric, ref) / scale))})
    return rows


def pill_box(state, payload):
    """Every ready pill is PILL_READY_COMPACT, with or without a line 2; every other
    state is PILL_ANALYSING."""
    if state == "ready":
        return PILL_READY_COMPACT
    return PILL_ANALYSING


def encode(op) -> str:
    """One UTF-8 JSON object per line, including its terminating newline."""
    return json.dumps(op, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"


def _round(value):
    return math.floor(value + .5) if value >= 0 else math.ceil(value - .5)


def place(box, monitor):
    """Scale a 1920 x 1080 stage to monitor height and centre it horizontally; on a monitor narrower than 16:9 keep
    the box's scaled size and its scaled margin to the nearer stage edge, clamped to the monitor (from its left edge
    when wider than the monitor)."""
    left, top, width, height = monitor
    x, y, w, h = box
    base = height / 1080
    bw, bh = _round(w * base), _round(h * base)
    if width * 9 >= height * 16:
        return (_round(left + (width - 1920 * base) / 2 + x * base),
                _round(top + y * base), bw, bh)
    ry = top + _round(y * base)
    left_margin, right_margin = x, 1920 - (x + w)
    if right_margin < left_margin:
        rx = left + width - _round(right_margin * base) - bw
    elif left_margin < right_margin:
        rx = left + _round(left_margin * base)
    else:
        rx = left + _round((width - bw) / 2)
    rx = max(left, min(rx, left + width - bw))
    return (rx, ry, bw, bh)


def lobby_scale(monitor) -> float:
    """The lobby's stage-to-screen scale: the screen height over 1080, never under 1 (the overlay floor of 14 px is
    screen px), and above 1 never wider than LOBBY_MAX_WIDTH of the screen."""
    _, _, width, height = monitor
    grown = min(height / 1080, LOBBY_MAX_WIDTH * width / LOBBY[2])
    return max(1.0, grown)


def lobby_place(box, monitor):
    """The lobby's window rect for `box` (LOBBY with the card's height): its right edge where `place` puts the
    pill's (the stage scaled to the screen height and centred; on a screen narrower than 16:9 the stage's right
    margin from the screen's edge); its top at the stage's 132 px scaled with the screen height; its size at
    lobby_scale."""
    left, top, width, height = monitor
    scale = lobby_scale(monitor)
    w, h = _round(box[2] * scale), _round(box[3] * scale)
    stage = height / 1080
    right = left + min((width + 1920 * stage) / 2, width) - (1920 - box[0] - box[2]) * stage
    return (_round(max(left, right - w)), _round(top + box[1] * stage), w, h)


class DebriefController:
    """Messages change intent; only step emits ops after checking surface gates.
    While Rocket League runs the debrief shows only the live report; a replay report then is
    held (one line per game id). `rl_running`: () -> bool, None = opener.rl_running looked up at call time.
    The sheet opens by the toggle chord (or the report chord) only; a park
    opens nothing and there is no park ring. An open sheet stays until the owner closes it (the chord, Esc or
    Close on the sheet, the report chord) or a new match starts; nothing else closes it (it hides, and comes back,
    while another app is in front). No drive-off close."""

    def __init__(self, clock, sink, playlists, chords=None):
        self.clock, self.sink = clock, sink
        self.rl_running = None
        self.pill_shown = None  # () -> bool | None, the host's pill window is on screen (overlay sets it)
        # () -> bool, the user's "Pause Free Play when the report opens" setting (overlay sets it).
        # Fallback is False when no config path is given.
        self.pause_allowed = lambda: False
        self.playlists = set(playlists)
        self.chords = dict(chords or {})
        self.monitor = None
        self._last_ops = {}
        self._visible = False
        self._sheet_visible = False
        self._pause_rl = False  # The open sheet asked the host to pause Rocket League (Free Play)
        self._rl_paused = False  # The latest Free Play snapshot is paused (sent with every close op)
        self._blocked_phase = False
        self._quit = False
        self._reset_view = False
        self._stale = set()
        self._held = set()  # Game ids whose replay report was held while Rocket League ran
        self._close_reason = "user"  # why an open sheet closes on this step (the report chord, else the owner)
        self._logged = None  # The surface last logged as shown ("pill <state>" / "sheet"), None hidden
        self._clear()

    def _clear(self):
        self.state = "hidden"
        self.match_guid = None
        self.ended = None
        self.payload = None
        self.path = None
        self._live = False  # the payload is the live report from `ended`, not the replay's
        self._shown_at = None  # when the pill first showed
        self.user_hidden = False
        self._chord_ignored = None  # The empty state whose dropped chord was already logged
        self._eligible = True
        self._expect = True
        self._payload_revision = 0
        self._payload_sent = -1
        self._end_hold = False  # Shown from `ended` without a Free Play snapshot (post-match screen, menu)
        self._trigger = "chord"
        self._resume_owed = False  # Every close of a pausing sheet owes the host one rl resume nudge, sent with RL's main window in front, owed again if it leaves while RL stays paused
        self._resume_sent = False  # A nudge is out and Free Play has not run since
        self._pill_left = float(PILL_SHOW_S)  # On-screen seconds the pill has left, as of _pill_since
        self._pill_since = None  # The clock time the pill's on-screen count last started or resumed; None paused
        self._pill_op_at = None  # The clock time of the pill op the count waits on (the wait for `pill_shown` is bounded)
        self._pill_runs = 0  # How often the count started (0: never on screen yet), for the log line

    def _replace_match(self, guid):
        self._reset_view = True
        self._drop_resume("new match")  # Backstop
        self._clear()
        self.match_guid = guid

    def on_message(self, msg):
        if not msg:
            return
        kind = msg[0]
        if kind == "ended":
            info = dict(msg[1])
            guid = normalize_guid(info.get("match_guid"))
            if guid != self.match_guid:
                self._replace_match(guid)
            self.ended = info
            self._eligible = info.get("playlist") in self.playlists
            # The owner who left sees no pill; a cancelled match ends with the owner still in it
            self._expect = not info.get("abandoned") or info.get("no_contest") is True
            if not self._eligible:
                self.state = "hidden"
                self.payload, self.path = None, None
            elif self.payload is None:
                self.state = "hidden"  # No live report (yet): nothing to show, no waiting state
            if self._eligible and self._expect and (self.payload is None or self._live):
                self._write_live(info)
                if self._live and self.state == "hidden":
                    self.state = "ready"  # The live report is a finished report
            if self._eligible and self._expect and not self.user_hidden:
                # Show at once on match end (post-match screen or menu): the ready pill when there
                # is a report; offer, never open. The sheet opens only by the toggle chord.
                self._end_hold = True
        elif kind == "debrief":
            if self._rl_is_running():
                # live report only while Rocket League runs; the replay report waits for its close
                gid = msg[2] if len(msg) > 2 else None
                if gid not in self._held:
                    self._held.add(gid)
                    print("debrief: replay report held (Rocket League running)", flush=True)
                return
            path = Path(msg[1])
            path = path if path.is_absolute() else path.resolve()  # the window process runs elsewhere
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                warn("debrief", exc, "report read")
                return  # an unreadable report leaves the current state intact
            if not isinstance(data, dict) or data.get("coaching") not in ("pending", "ready", "none", "error"):
                return
            if self.ended is None:
                # No live match end for this report, so no pill or sheet will ever show it (the
                # overlay wants the debrief only after a live end): no ready state; the app still lists the report
                return
            guid = normalize_guid(data.get("match_guid"))
            if guid != self.match_guid:
                gid = msg[2]
                if gid not in self._stale:
                    self._stale.add(gid)
                    print(f"debrief: stale report {gid}", flush=True)
                return
            if not self._eligible:
                return
            self.payload, self.path, self._live = data, str(path), False
            self._payload_revision += 1
            open_now = self.state == "sheet"
            if not open_now:
                self.state = "ready"  # The replay report is ready to show
        elif kind == "toggle":
            self._toggle()
        elif kind == "report" and not self.user_hidden and self._eligible:
            self._end_hold = False
            if self.state == "sheet":
                self._close_reason = "report chord"
                self.state = self._pill_state()
            elif self.payload is not None:
                self._open_sheet("chord")
        elif kind == "chords":
            self.chords = dict(msg[1])
        elif kind == "monitor":
            self.monitor = list(msg[1])
        elif kind == "quit":
            self._quit = True
        # stage is informational: it does not change the ETA or reveal a surface.

    def _write_live(self, info):
        """The live report at match end (Stats API), absolute under the data root; only with the owner's
        line and a match guid. The replay report replaces it in place."""
        line = info.get("line")
        if not self.match_guid or not isinstance(line, dict):
            return
        if safe_guid(self.match_guid) is None:  # An id that cannot name a file gets no live sheet
            print("debrief: live report skipped: unusable match id", flush=True)
            return
        try:
            from backpost import debrief, matches, report
            own, opp = int(info.get("own") or 0), int(info.get("opp") or 0)
            won = info.get("won")  # The known winner; the score decides only without one
            cancelled = info.get("no_contest") is True
            word = None if cancelled else "Win" if (own > opp if won is None else won) else "Loss"  # Sentence case
            early = " · Ended early" if info.get("ended_early") is True else ""
            team, playlist = info.get("owner_team"), info.get("playlist")
            pl_int = playlist if isinstance(playlist, int) and not isinstance(playlist, bool) else None
            fixed = PLAYLIST_MODES.get(pl_int) if pl_int is not None else None
            solo = (fixed or mode_label(info.get("mode"), playlist)) == "1v1"
            ended_at = info.get("ended_at")
            saves = int(line.get("saves") or 0)
            data = {"version": 1, "game_id": None, "match_guid": self.match_guid, "live": True,
                    "coaching": "live",  # The live pill, never pending
                    "result": {"word": word, "own": own, "opp": opp, "overtime": bool(info.get("overtime")),
                               "abandoned": cancelled, "owner_team": team,
                               "team_name": report.TEAM_NAMES.get(team)},
                    # The label ("Ranked 2v2") and the id; matches.live_card reads the id back
                    "meta": {"playlist": playlist_label(playlist, mode_label(info.get("mode"), playlist)),
                             "playlist_id": playlist if isinstance(playlist, int) else None,
                             "mode": mode_label(info.get("mode"), playlist), "map": None, "length": None,
                             "ended_at_epoch": int(ended_at) if isinstance(ended_at, (int, float)) else None},
                    "when": None, "pill_lead": (matches.ABANDONED_LINE if cancelled
                                                else f"{word} {score_text(own, opp)}{early}"),
                    "pill_fact": pill_fact(line, solo=solo),  # The pill's line 2: the owner's counts
                    "next": None, "verdict": {"line": None, "sub": None},  # No carried-over line 2
                    "goals": [], "goals_for": [],
                    "clean_sheet": {"saves": saves} if opp == 0 else None,
                    # No assists on a 1v1 surface
                    "line": {key: line.get(key) for key in (("score", "goals", "saves", "shots") if solo
                                                            else ("score", "goals", "assists", "saves", "shots"))},
                    "series": [], "session": None,
                    # live stats against the own band (the engine's band_ref), else
                    # the GC benchmark, and every goal of the match (None: not known, known_goals). The rows are
                    # the exact counts; the raw live rates stay in the file as the engine sent them
                    "live_metrics": live_rows(info.get("live_metrics"), line, playlist,
                                              band=info.get("band_ref"), solo=solo),
                    "live_metrics_raw": (dict(info["live_metrics"]) if isinstance(info.get("live_metrics"), dict)
                                         else None),
                    "goals_live": known_goals(info.get("goals") or [], own, opp),
                    "empty": dict(debrief.EMPTY),  # The overlay's empty-state strings
                    # And its report sentences (the clean sheet formatted as the replay does)
                    "text": dict(debrief.TEXT, clean_sheet=debrief.clean_sheet_text(opp, saves))}
            if info.get("replay_saved") is False:
                data["unsaved_replay"] = True
                data["replay_hint"] = UNSAVED_REPLAY_HINT
            if early:
                data["result"]["ended_early"] = True  # Decided by the score after a teammate left
            for key in TEAM_FACTS:  # The live pass's team facts (as the BackpostShort row)
                if key in info:
                    data["result"][key] = info[key]
            # The headline band over those rows, built here once (overlay and app card render it)
            data["live_headline"] = live_headline(data["live_metrics"], data["result"], data["line"], solo=solo)
            path = debrief.write(data, Path("reports").resolve(), name=f"live-{self.match_guid}")
        except Exception as exc:  # the live sheet never stops the pill
            print(f"debrief: live report failed: {type(exc).__name__}", flush=True)
            return
        if isinstance(ended_at, (int, float)):
            print(f"TIMING live {self.match_guid} live_report={max(0.0, time.time() - ended_at):.2f}", flush=True)
        self.payload, self.path, self._live = data, str(path), True
        self._payload_revision += 1

    def _toggle(self):
        """Ctrl+Shift+F8 shows or hides the sheet, whether the pill still shows or its 10 s are
        over; with nothing to show it does nothing. The pill never comes back by the chord."""
        if not self._eligible:
            return
        if self.state == "hidden" and not self.user_hidden:
            # One console line per empty state (a new match, report or state re-arms it)
            key = (self.match_guid, self._payload_revision, self.ended is not None)
            if self._chord_ignored != key:
                self._chord_ignored = key
                print("debrief: chord ignored (nothing to show yet)", flush=True)
            return
        self._chord_ignored = None
        if self.user_hidden:
            self.user_hidden = False
            if self.payload is not None:
                self._open_sheet("chord")
            elif self.state == "sheet":
                self.state = self._pill_state()
        elif self.state == "sheet":
            self.user_hidden = True
        elif self.payload is not None:
            self._open_sheet("chord")

    def host_closed(self):
        """The host closed the focused sheet itself (Esc, a key, a click outside) and handed the
        foreground back to Rocket League: the controller follows to the pill without a sheet op or a log line
        (the host already logged it and shows the pill). The next chord reopens the sheet."""
        if self.state != "sheet":
            return
        self.state = self._pill_state()
        if self._sheet_visible and self._pause_rl:
            self._resume_owed = True  # Every close of a pausing sheet; the host acts only if it deferred
        self._sheet_visible = self._pause_rl = False
        self._last_ops.pop("sheet", None)
        self._last_ops.pop("rl", None)
        self._last_ops.pop("pill", None)
        if self._visible:
            self._logged = f"pill {self.state}"  # the pill the host already shows: no second log line

    def rl_closed(self):
        """Rocket League closed: hide whatever shows and forget the match (no stale pill at the
        next launch)."""
        self._drop_resume("Rocket League closed")
        self._hide(reason="Rocket League closed")
        self._clear()
        self._reset_view = False

    def host_restarted(self):
        """The host died and a new one starts. The new host never sent the pause, so it cannot resume RL, and the
        replayed sheet carries no pause_rl (overlay._send_debrief). An owed resume is dropped with one line."""
        if self._sheet_visible and self._pause_rl:
            self._resume_owed = True
        self._drop_resume("host restarted")

    def _pill_state(self):
        return "ready"  # The live report or (Rocket League closed) the replay report

    def _pill_seen(self):
        """`pill_shown` () -> True (the pill window is on screen), False (not yet) or None (unknown). No probe
        or a failing one: None, so the count starts at the op."""
        fn = self.pill_shown
        if fn is None:
            return None
        try:
            seen = fn()
        except Exception as exc:
            warn("debrief", exc, "pill window check", once="debrief-pill-shown")
            return None
        return seen if seen is None else bool(seen)

    def _rl_is_running(self) -> bool:
        """Rocket League is running; an error counts as running (live report only)."""
        fn = self.rl_running
        if fn is None:
            from backpost import opener
            fn = opener.rl_up_or_unknown  # An unknown answer counts as running
        try:
            return bool(fn())
        except Exception as exc:
            warn("debrief", exc, "Rocket League check", once="debrief-rl-running")
            return True

    def _open_sheet(self, trigger):
        self.state = "sheet"
        self._trigger = trigger

    def _pill_remaining(self, now) -> float:
        """The pill's on-screen seconds left at `now` (the count runs only between a start and a pause)."""
        if self._pill_since is None:
            return self._pill_left
        return self._pill_left - max(0.0, now - self._pill_since)

    def _pill_pause(self, now):
        """The pill left the screen (a hide, the sheet opened): the on-screen count stops where it is."""
        if self._pill_since is not None:
            self._pill_left = max(0.0, self._pill_remaining(now))
            self._pill_since = None
        self._pill_op_at = None

    def _emit(self, op, **fields):
        value = {"op": op, **fields}
        if self._last_ops.get(op) != value:
            self.sink(value)
            self._last_ops[op] = value

    def _log(self, shown, line):
        """One engine-log line per show/hide transition (stdout reaches the engine log)."""
        if shown != self._logged:
            self._logged = shown
            print(f"debrief: {line}", flush=True)

    def _hide(self, force=False, reason=None, detail=""):
        self._pill_pause(self.clock())
        if self._visible and reason:
            self._log(None, f"hidden ({reason})" + (" " + detail if detail else ""))
        if self._visible or force:
            self.sink({"op": "hide", "rl_paused": self._rl_paused})  # The host may resume RL
        if self._visible:
            self._logged = None
        if self._sheet_visible and self._pause_rl:
            self._resume_owed = True  # Every close of a pausing sheet; the host acts only if it deferred
        self._visible = self._sheet_visible = self._pause_rl = False
        self._last_ops.clear()

    def _drop_resume(self, reason):
        """A new match, quit or RL exit drops a pending resume nudge, with one line."""
        self._resume_sent = False  # A nudge already out is dropped silently; the host logged its outcome
        if self._resume_owed:
            self._resume_owed = False
            print(f"debrief: rl resume dropped ({reason})", flush=True)

    def step(self, phase, snap, foreground=True, front_desc="", rl_front=True):
        now = self.clock()
        self._rl_paused = bool(snap is not None and snap.active and snap.paused)
        free_play = snap is not None and snap.active and not snap.paused  # Eligible for the pause
        forbidden = phase in ("live", "countdown", "replay")
        if self._quit or forbidden:
            self._drop_resume("quit" if self._quit else "new match")
            if self._quit or not self._blocked_phase or self.state != "hidden":
                self._hide(force=True, reason="quit" if self._quit else "new match")
                self.sink({"op": "quit"})
            self._clear()
            self._reset_view = False
            self._blocked_phase = forbidden
            self._quit = False
            return
        self._blocked_phase = False
        if self._reset_view:
            self._hide(reason="new match")
            self._reset_view = False
        if self._resume_sent and not self._rl_paused:
            self._resume_sent = False  # Free Play runs again: RL resumed (the host's Esc or the owner's)
        elif self._resume_sent and not rl_front:
            self._resume_owed, self._resume_sent = True, False  # RL's main window left while RL stays paused; the host may have deferred
        if not foreground:
            # Nothing on top of another app; state, payload and user_hidden stay as they are.
            self._hide(reason="foreground", detail=front_words(front_desc))
            return
        sheet_open = self.state == "sheet" and not self.user_hidden
        if self._resume_owed and rl_front and not sheet_open and not self._sheet_visible:
            # Only with RL's main window in front (overlay.rl_main_front) and the sheet really gone
            self._resume_owed, self._resume_sent = False, True  # Out, not spent
            self.sink({"op": "rl", "paused": self._rl_paused, "resume": True})
        if self._end_hold and (
                (snap is not None and snap.offline_gameplay)
                or (self._shown_at is not None and now - self._shown_at >= END_HOLD_S
                    and (snap is None or snap.session_id is None)
                    and not sheet_open and self._pill_remaining(now) <= 0)):
            # Offline gameplay with an empty MatchGuid (exhibition, custom training, workshop)
            # ends the hold like a forbidden phase; so does 120 s after the pill showed with no Free Play session,
            # once the pill has used its on-screen time and no sheet is open
            self._end_hold = False
        # An open sheet is held whatever the phase, the Free Play state or the hold: only the owner closes it
        # (and a sheet that paused Rocket League is not closed by the pause it caused)
        if not sheet_open and (phase == "unknown" or self.user_hidden or self.state == "hidden"
                               or (not self._end_hold and (snap is None or not snap.active or snap.paused))):
            self._hide(reason="user" if self.user_hidden else "no report" if self.state == "hidden" else
                       f"phase {phase}" if phase == "unknown" else "paused" if snap is not None and snap.paused
                       else "not in free play")
            return
        if snap is None:
            snap = FreePlaySnapshot()  # The post-match screen and menu gap have no Free Play sample

        if self.monitor is not None:
            self._emit("monitor", rect=self.monitor)
        self._emit("chords", report=self.chords.get("report"), hide=self.chords.get("hide"))  # No park_s / park
        if self.path is not None and self._payload_sent != self._payload_revision:
            self.sink({"op": "payload", "path": self.path})
            self._payload_sent = self._payload_revision

        if self._shown_at is None:
            self._shown_at = now
        if self._sheet_visible and self.state != "sheet":
            self._emit("sheet", open=False, trigger=self._trigger, interactive=False, rl_paused=self._rl_paused)
            if self._sheet_visible and self._pause_rl:
                self._resume_owed = True  # Every close of a pausing sheet; the host acts only if it deferred
            self._sheet_visible = self._pause_rl = False
            self._last_ops.pop("rl", None)
            self._log(None, f"hidden ({self._close_reason})")
        self._close_reason = "user"
        if self.state != "sheet" and self._pill_remaining(now) <= 0:
            # The pill has had its PILL_SHOW_S on screen; it leaves at once (no fade: the host form behind the page
            # is black); the report stays one chord away
            if self._visible:  # once: a hide clears the sent ops, and they must not go out again every tick
                self._hide(reason="pill timer")
            return
        self._visible = True
        if self.state == "sheet":
            self._pill_pause(now)  # The sheet covers the pill: its on-screen count waits for the sheet to close
            # The open sheet takes the mouse (never the focus); it gives it back when it closes.
            if not self._sheet_visible:  # Decided once per open (Free Play active, not paused, the setting on)
                allowed = False
                if free_play:
                    try:
                        allowed = bool(self.pause_allowed())
                    except Exception as exc:  # A broken reader counts as off: no key goes to the game
                        warn("debrief pause setting", exc, "no pause", once="pause-allowed")
                self._pause_rl = free_play and allowed
            fields = {"pause_rl": True} if self._pause_rl else {}
            if self._resume_owed:  # The host needs the latest paused state before a re-show (or a failed show)
                self._emit("rl", paused=self._rl_paused)
            self._emit("sheet", open=True, trigger=self._trigger, interactive=True, **fields)
            self._sheet_visible = True
            if self._pause_rl:  # The host keeps the latest paused state for its own close paths
                self._emit("rl", paused=self._rl_paused)
            self._log("sheet", f"sheet shown ({self._trigger})")
            self._last_ops.pop("pill", None)  # the pill must be revealed again when the sheet closes
            return
        self._emit("pill", state=self.state)
        self._log(f"pill {self.state}", f"pill shown {self.state}")  # The op; the next line is the screen
        if self._pill_since is None:
            # The count runs only while the pill is on screen, as `pill_shown` reports it (a cold host start shows
            # it about 2 s after the op; every reveal fades in from alpha 0 after the page paints); with no probe, or
            # none after PILL_SHOWN_WAIT_S, from here
            if self._pill_op_at is None:
                self._pill_op_at = now
            seen = self._pill_seen()
            if seen is not False or now - self._pill_op_at >= PILL_SHOWN_WAIT_S:
                self._pill_since, self._pill_op_at = now, None
                self._pill_runs += 1
                # The ring fills over the on-screen time left, from the engine's clock
                self.sink({"op": PILL_TIMER_OP, "ms": max(0, round(self._pill_left * 1000)),
                           "total_ms": PILL_SHOW_S * 1000})
                again = " again" if self._pill_runs > 1 else ""
                if seen is True:
                    line = PILL_ON_SCREEN_LINE.format(again=again, left=self._pill_left)
                else:
                    why = "on screen unknown" if seen is None else f"not seen on screen in {PILL_SHOWN_WAIT_S} s"
                    line = PILL_COUNT_LINE.format(again=again, why=why, left=self._pill_left)
                print(line, flush=True)
