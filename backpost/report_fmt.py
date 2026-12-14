"""Report constants, number/label formatting and file naming (moved verbatim from backpost/report.py)."""
from __future__ import annotations

import math
import re
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from backpost import stat_list


PLAYED_AT_FORMAT = "%Y-%m-%d %H-%M-%S"
X_RANGE = (-4096.0, 4096.0)   # heatmap bins: 12 across x
Y_RANGE = (-5120.0, 5120.0)   # 16 along team-relative y (own goal at the bottom)
X_BINS, Y_BINS = 12, 16
SLOW_SPEED = 1410.0           # uu/s; the stat site's Slow/Fast border (boost speed is 1410-2200, supersonic >= 2200)
UU_TO_KMH = 0.036
REGULATION_S = 300
PAR_BAND = 0.05               # within +-5 % of the reference reads "On par"
TREND_GAMES = 10
# The one playlist-name map (labels only; what is analysed or counted follows cfg.playlists)
PLAYLIST_NAMES = {1: "Casual Duel", 2: "Casual Doubles", 3: "Casual Standard", 4: "Casual Chaos", 6: "Private Match",
                  10: "Ranked Duels", 11: "Ranked Doubles", 13: "Ranked Standard", 22: "Tournament",
                  27: "Ranked Hoops", 28: "Ranked Rumble", 29: "Ranked Dropshot", 30: "Ranked Snow Day",
                  34: "Auto Tournament"}
# The team size of each fixed-size playlist id. Private matches and tournaments vary (the replay or live mode).
PLAYLIST_MODES = {1: "1v1", 2: "2v2", 3: "3v3", 4: "4v4", 10: "1v1", 11: "2v2", 13: "3v3",
                  27: "2v2", 28: "3v3", 29: "3v3", 30: "3v3"}
# The standard playlists, whose label is the kind and the mode ("Ranked 3v3", never "Ranked Standard")
PLAYLIST_KIND = {1: "Casual", 2: "Casual", 3: "Casual", 10: "Ranked", 11: "Ranked", 13: "Ranked"}
_MODE_RE = re.compile(r"\b([1-4])v\1\b")


def _playlist_int(value) -> int | None:
    """A playlist id as a whole number (an int, or digits in a string); None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip() if isinstance(value, str) else ""
    return int(text) if text.isdigit() else None


def playlist_label(playlist_id=None, mode=None) -> str:
    """The one game label of the engine (ui/src/gameLabel.ts is its twin in the UI): "Ranked 2v2", "Ranked 3v3",
    "Ranked 1v1", "Casual 2v2"; other playlists keep their name and add the mode ("Tournament 3v3", "Private Match 2v2",
    "Ranked Hoops 2v2"); an unknown id reads "Playlist <id>" plus the mode. Never "Doubles", "Standard" or a bare
    "Ranked" for a standard playlist. `mode` ("1v1" to "4v4") counts only where the id fixes none; "" without both."""
    pid = _playlist_int(playlist_id)
    found = _MODE_RE.search(str(mode or "").lower())
    shown = PLAYLIST_MODES.get(pid) or (found.group(0) if found else None)
    kind = PLAYLIST_KIND.get(pid)
    if kind:
        return f"{kind} {shown}"
    name = PLAYLIST_NAMES.get(pid) or (f"Playlist {pid}" if pid is not None else "")
    return " ".join(filter(None, (name, shown)))


def playlist_id_of(text) -> int | None:
    """The playlist id of a stored label or name ("Ranked 2v2", "Ranked Doubles", "Private Match 3v3"); a stored
    live report from before playlist labels names the playlist, a newer one its label. None when nothing fits."""
    words = " ".join(str(text or "").split())
    if not words:
        return None
    for pid, name in PLAYLIST_NAMES.items():
        if words == name or words == playlist_label(pid):
            return pid
    bare = " ".join(_MODE_RE.sub("", words).split())
    return next((pid for pid, name in PLAYLIST_NAMES.items() if pid not in PLAYLIST_KIND and bare == name), None)
TEAM_NAMES = {0: "Blue", 1: "Orange"}

# The games-column metrics' labels. Each reads its stat's tile name from the one source (stat_list.SITE_STATS
# by its site key). boost.bpm and boost.avg_amount are outside the shown site set (stat_list.HIDDEN): their words stay
# here, unchanged, for the old pages that still name them.
_OFF_SITE = {"bpm": "Boost used per minute", "avg_amount": "Average boost"}
LABELS = {m: _OFF_SITE.get(m) or stat_list.metric_short_name(m)
          for m in ("goals", "shots", "saves", "assists", "score", "shooting_percentage", "bpm", "bcpm", "avg_amount",
                    "percent_zero_boost", "amount_stolen", "avg_speed", "percent_supersonic_speed",
                    "percent_behind_ball", "percent_defensive_half")}
_PCT = {"shooting_percentage", "percent_zero_boost", "percent_supersonic_speed", "percent_behind_ball",
        "percent_defensive_half"}
_COUNTS = {"goals", "shots", "saves", "assists", "score"}
_NEUTRAL_METRICS = {"bpm", "bcpm", "avg_amount", "amount_stolen"}
NBSP = chr(0xA0)  # (written as a code: the character is invisible) between a number and its unit, so "56 km/h"
#                   never splits over two lines (with_unit)
MINUS = "−"  # the true minus of every shown negative number
DASH = "–"   # no value
SCORE_SEP = "-"  # the one match score separator ("0-4"), twin of ui/src/format.ts SCORE_SEP


def display(metric: str, value) -> float:
    """A metric value in display units (speed in km/h)."""
    v = float(value)
    return v * UU_TO_KMH if metric == "avg_speed" else v


def whole_percent(value) -> int:
    """The one percent rounding rule. A whole number, ties away from zero; an int has no -0.
    Used by debrief._number; fmt_num rounds the same way (shown_number)."""
    return whole(value)


def _away(value: float, dp: int) -> Decimal:
    """`value` at `dp` decimals, ties away from zero (debrief.half_away's rule)."""
    return Decimal(str(value)).quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP)


def whole(value) -> int:
    """A whole number as every surface shows it, ties away from zero (a band median of 342.5 reads 343 on the
    sheet, the Matches row and the match view alike); an int has no -0."""
    return int(_away(value, 0))


def shown_number(value, precision, mean: bool = False) -> str:
    """A number as every surface shows it, the twin of ui/src/format.ts num. The decimal rule: the stat's
    registry precision, fixed decimals; a mean over games (`mean`) of a whole-number stat keeps one decimal under 10
    (0.7 stays "0.7", 19.8 reads "20"; a trailing ".0" goes: 3.0 reads "3"). No precision (None): the value decides
    (whole bare, else up to 3 decimals under 1, 1 under 100, none from 100, trailing zeros dropped). Ties away from
    zero on the shortest decimal form (_away), thousands grouped, a negative with the true minus; the dash for
    None, a bool, a text, NaN or anything else that is not a number (as the twin)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return DASH
    v = float(value)
    if not math.isfinite(v):
        return DASH
    given = (isinstance(precision, (int, float)) and not isinstance(precision, bool) and math.isfinite(precision)
             and precision >= 0)  # as the twin: anything else is no precision
    if not given:
        dp = 0 if v == int(v) else 3 if abs(v) < 1 else 1 if abs(v) < 100 else 0
        trim = dp > 0
    else:
        dp, trim = math.floor(precision), False
        if mean and dp == 0 and abs(v) < 10:
            dp, trim = 1, True
    q = _away(abs(v), dp)
    text = f"{q:,.{dp}f}"
    if trim:
        text = text.rstrip("0").rstrip(".")
    return f"{MINUS}{text}" if v < 0 and q != 0 else text


def score_text(own, opp) -> str:
    """The one match score form of every surface: own goals first, hyphen, opp goals, no spaces ("0-4");
    the twin of ui/src/format.ts scoreText."""
    return f"{shown_number(own, 0)}{SCORE_SEP}{shown_number(opp, 0)}"


def with_unit(text, unit) -> str:
    """A shown number and its unit, the twin of ui/src/format.ts withUnit: every unit but "%" (km/h, s, m,
    km, uu, /min) after a no-break space ("54 km/h", "412 /min": the two never split over two lines); "%" joins with
    no space ("79%"). `unit` may carry its own space (" km/h"); the dash, None and "" stay as they are."""
    u = str(unit or "").strip()
    if not u or not text or text == DASH:
        return text
    return f"{text}{u}" if u == "%" else f"{text}{NBSP}{u}"


def fmt_num(metric: str, value, reference: bool = False) -> str:
    """Rounded display number without unit (shown_number): % whole, own value and reference; others 0 dp; averaged
    counts (a benchmark or lobby average) keep 1 dp under 10 so 0.55 does not read as 1 (the mean rule). Every
    number rounds ties away from zero, as debrief._number (342.5 -> 343, never the float format's 342)."""
    return shown_number(display(metric, value), 0, mean=bool(reference) and metric in _COUNTS)


def fmt(metric: str, value, reference: bool = False) -> str:
    """Display value with unit: '21%', '56 km/h' (a no-break space), '458' (no space before %)."""
    if value is None:
        return DASH
    n = fmt_num(metric, value, reference)
    if metric in _PCT:
        return with_unit(n, "%")
    if metric == "avg_speed":
        return with_unit(n, "km/h")
    return n


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _status(value, reference, higher_is_better: bool = True, *, metric=None) -> str:
    """Report status against a reference; boost-use metrics carry no judgement."""
    if metric in _NEUTRAL_METRICS:
        return "neutral"
    if reference in (None, 0):
        return "par"
    rel = (float(value) - float(reference)) / abs(float(reference))
    if abs(rel) < PAR_BAND:
        return "par"
    return "better" if (rel > 0) == higher_is_better else "worse"


# ---------- gap wording ----------

_SHOWN_NUMBER = re.compile(r"[+\-−]?\d[\d,]*(?:\.\d+)?")


def number_in(text):
    """The number a shown value reads ('49 km/h', '12.6%', '1,234', '−5') as a Decimal, or None. Was named
    shown_number; that name is the formatter above now (the name the surface briefs fix)."""
    found = _SHOWN_NUMBER.search(str(text if text is not None else ""))
    return None if found is None else Decimal(found.group(0).replace(",", "").replace(MINUS, "-"))


def change_text(diff, precision: int, unit: str = "", plus_zero: bool = False, sign: bool = True) -> str:
    """The one Python formatter of a stat's change, the twin of ui/src/surfaces/change.ts.
    `diff` is in display units; `unit` is the shown unit ("%", "km/h", " km/h", "/min", ""). A percent stat's change
    is a bare signed number ("+4", "−1"): no "%" (that reads as a relative rise) and no "pts"; the value keeps its "%".
    Any other unit stays, by with_unit ("−12 km/h", "+4.3 /min": a no-break space). Thousands grouped, half away
    from zero, a true minus sign; zero has no sign ("0", or "+0" with plus_zero). sign=False gives the size only
    ("4", for "4 under")."""
    value = Decimal(str(diff))
    unit = "" if unit.strip() == "%" else unit
    text = format(abs(value).quantize(Decimal(1).scaleb(-int(precision)), rounding=ROUND_HALF_UP), ",f")
    if not sign:
        return with_unit(text, unit)
    if not Decimal(text.replace(",", "")):
        return with_unit(("+" if plus_zero else "") + text, unit)
    return with_unit(("+" if value > 0 else MINUS) + text, unit)


def gap_in_unit(metric, diff, plus_zero=False) -> str:
    """A signed difference already in display units as gap text (change_text): a percent stat whole and bare
    ('−7'), whole km/h, else a whole number (1 dp under 10 when it has a fraction)."""
    value, unit = Decimal(str(diff)), ""
    if metric in _PCT:
        dp, unit = 0, "%"
    elif metric == "avg_speed":
        dp, unit = 0, "km/h"
    else:
        dp = 0 if value == value.to_integral_value() or abs(value) >= 10 else 1
    return change_text(value, dp, unit, plus_zero=plus_zero)


def shown_gap(metric, value_text, ref_text) -> str | None:
    """The one gap every surface shows, worked out from the two values as shown: a percent stat
    the point difference as a bare number ('6.2%' vs '13%' -> '−7'), km/h, score, boost and counts the difference in the
    shown unit. None when either value is not shown. The status word and colour stay relative (_status, PAR_BAND)."""
    value, ref = number_in(value_text), number_in(ref_text)
    if value is None or ref is None:
        return None
    return gap_in_unit(metric, value - ref)


# ---------- naming ----------

def _when(d: datetime) -> str:
    """'Thu 26 Nov 2026, 14:13' or 'Thu, Nov 26, 2026, 2:13 PM' (timeutil.full_text, the Windows form)."""
    from backpost import timeutil
    return timeutil.full_text(d)
