"""One number form and one unit rule on every surface. ui/src/format.ts (run under Node's type
stripping) and its engine twin backpost/report_fmt.py shown_number and with_unit give the same text: the stat's
registry precision; a mean of a whole-number stat keeps one decimal under 10 ("0.7" stays, 19.8 reads "20"); ties
away from zero; a no-break space (U+00A0) before every unit but "%", so "54 km/h" and "412 /min" never split; "%"
joins; the dash for no number. The date inputs format.ts takes: a day, a time number, no date and this year (the
table of the date forms, both sides: test_date_forms.py).
ui/src/surfaces/change.ts formats a change through format.ts. backpost/highlights.py writes its texts through the
engine twin."""
from __future__ import annotations

import json

import pytest

from backpost import highlights, report, report_fmt, stat_list
from helpers_node_ts import run_ts

NBSP, MINUS, DASH = chr(0xA0), "−", "–"  # the no-break space as a code: the character is invisible

# (value, precision, mean, text): the decimal rule, the rounding and the grouping, the same in both languages
CASES = [
    (54.3, 0, False, "54"), (54, 0, False, "54"), (0.7, 0, True, "0.7"), (19.8, 0, True, "20"),
    (3.0, 0, True, "3"), (9.96, 0, True, "10"), (0.55, 0, True, "0.6"), (1.95, 0, True, "2"), (2.25, 0, True, "2.3"),
    (0.7, 0, False, "1"), (2.5, 0, False, "3"), (342.5, 0, False, "343"), (1204, 0, False, "1,204"),
    (1234.56, 1, False, "1,234.6"), (23.45, 1, False, "23.5"), (2.0, 1, False, "2.0"), (1.005, 2, False, "1.01"),
    (0.1 + 0.2, 1, False, "0.3"), (0.75, 1, True, "0.8"), (-3, 0, False, f"{MINUS}3"), (-0.4, 0, False, "0"),
    (-2.25, 0, True, f"{MINUS}2.3"), (5e-7, 0, False, "0"), (1e21, 0, False, "1,000,000,000,000,000,000,000"),
    # negative ties round away from zero too (the same table on both sides, ties and negatives)
    (-2.5, 0, False, f"{MINUS}3"), (-342.5, 0, False, f"{MINUS}343"), (-114.5, 0, False, f"{MINUS}115"),
    (114.5, 0, False, "115"), (-0.05, 1, False, f"{MINUS}0.1"), (-0.04, 1, False, "0.0"), (-0.55, 0, True, f"{MINUS}0.6"),
    (-1234.45, 1, False, f"{MINUS}1,234.5"), (-19.8, 0, True, f"{MINUS}20"),
    (2.5, None, False, "2.5"), (0.3333, None, False, "0.333"), (0.5, None, False, "0.5"), (150.6, None, False, "151"),
    (3, None, False, "3"), (12.25, -1, False, "12.3"), (None, 0, False, DASH), (float("nan"), 0, False, DASH),
    (float("inf"), 1, False, DASH), (float("-inf"), 0, False, DASH),
    # a precision that is not a finite number of 0 or more is no precision: the value decides (review S1)
    (5, float("inf"), False, "5"), (2.5, float("-inf"), False, "2.5"), (12.25, float("nan"), True, "12.3"),
    (0.3333, float("inf"), True, "0.333"),
]

UI_SCRIPT = r"""
const c = await import(new URL('./surfaces/change.ts', process.argv[1]).href);
const cases = __CASES__;
const dec = v => v === 'nan' ? NaN : v === 'inf' ? Infinity : v === '-inf' ? -Infinity : v;
const now = new Date(2026, 10, 26, 9, 0);
const d = new Date(2026, 10, 25, 10, 52);
const thisYear = new Date(new Date().getFullYear(), 0, 5, 18, 30);
// two means of a whole-number stat as the change tables print them, and the change beside them
const shown = (v, unit) => m.withUnit(m.num(v, 0, {mean: true}), unit);
const change = (now, before, unit) => c.statChange(shown(now, unit), shown(before, unit), unit);
out({
  num: cases.map(([v, p, mean]) => m.num(dec(v), dec(p), {mean})),
  signed: [m.signed(4, 0), m.signed(-12, 0), m.signed(0.4, 0), m.signed(0, 0, {zero: '±'}), m.signed(4.25, 1),
           m.signed(-0.04, 1), m.signed(0.7, 0, {mean: true}), m.signed(null, 0)],
  unit: [m.withUnit('54', 'km/h'), m.withUnit('79', '%'), m.withUnit('412', '/min'), m.withUnit('12', ' s'),
         m.withUnit(m.DASH, 'km/h'), m.withUnit('3', ''), m.withUnit('3', null), m.withUnit(m.num(54.3, 0), 'km/h')],
  dates: [m.dateShort('2026-11-25', now), m.dateShort(d.getTime(), now), m.dateShort(null, now), m.dateTime(NaN, now),
          m.dateShort('no date', now), m.dateShort(thisYear), m.dateTime(thisYear)],
  change: [change(54.3, 66.2, 'km/h'), change(41.2, 37, '%'), change(12.4, 11.6, ''), change(3, 2.6, ''),
           c.signedNumber(20), c.signedNumber(-9), c.signedNumber(0), c.changeText('-2%'),
           c.changeText('−12 km/h')],
  score: {
    sep: m.SCORE_SEP,
    text: [m.scoreText(0, 4), m.scoreText(10, 12), m.scoreText(null, 4), m.scoreText(NaN, Infinity)],
    parts: [m.scoreParts(0, 4, '9 : 9'), m.scoreParts(null, 2, '1-2'), m.scoreParts(undefined, undefined, ' 2 : 1 '),
            m.scoreParts(NaN, 2, '1 : 3'), m.scoreParts(undefined, undefined, '')],
    row: [m.rowScore(0, 4, '0 : 4'), m.rowScore(null, 2, '1-2'), m.rowScore(undefined, undefined, ' 2 : 1 '),
          m.rowScore(undefined, undefined, ''), m.rowScore(undefined, undefined, '–')],
  },
});
"""


def _json_value(v):
    """A value or a precision of the table as JSON can carry it (the script decodes 'nan', 'inf' and '-inf')."""
    if isinstance(v, float) and v != v:
        return "nan"
    return "inf" if v == float("inf") else "-inf" if v == float("-inf") else v


@pytest.fixture(scope="module")
def ui():
    cases = json.dumps([[_json_value(v), _json_value(p), mean] for v, p, mean, _ in CASES], allow_nan=False)
    return run_ts("format.ts", UI_SCRIPT.replace("__CASES__", cases))


def test_ui_decimal_rule(ui):
    """format.ts num: every case of the table."""
    assert ui["num"] == [text for *_, text in CASES]


def test_engine_decimal_rule():
    """report_fmt.shown_number: every case of the table, so the twins give one text."""
    assert [report_fmt.shown_number(v, p, mean=mean) for v, p, mean, _ in CASES] == [text for *_, text in CASES]
    assert report_fmt.shown_number(True, 0) == DASH and report_fmt.shown_number("54", 0) == DASH  # as the twin


def test_ui_signed_and_unit_rule(ui):
    """format.ts signed (a leading '+' or the true minus; a zero change bare or '±') and withUnit (U+00A0 between '54'
    and 'km/h', and before '/min'; '%' joins; the dash bare)."""
    assert ui["signed"] == ["+4", f"{MINUS}12", "0", "±0", "+4.3", "0.0", "+0.7", DASH]
    assert ui["unit"] == [f"54{NBSP}km/h", "79%", f"412{NBSP}/min", f"12{NBSP}s", DASH, "3", "3", f"54{NBSP}km/h"]


def test_engine_unit_rule():
    """U+00A0 between '54' and 'km/h': report_fmt.with_unit, report.fmt and the highlight texts (highlights.py)."""
    assert report_fmt.with_unit("54", "km/h") == f"54{NBSP}km/h"
    assert [report_fmt.with_unit("79", "%"), report_fmt.with_unit("412", "/min"), report_fmt.with_unit("12", " s"),
            report_fmt.with_unit(DASH, "km/h"), report_fmt.with_unit("3", ""), report_fmt.with_unit(None, "s")] == [
        "79%", f"412{NBSP}/min", f"12{NBSP}s", DASH, "3", None]
    speed = stat_list.SITE_STATS["movement.avg_speed"]
    assert highlights.number_text(speed, 1500.0) == f"54{NBSP}km/h"  # 1500 uu/s x 0.036
    assert report.fmt("avg_speed", 1500.0) == f"54{NBSP}km/h" and report.fmt("percent_zero_boost", 21.0) == "21%"
    assert highlights.number_text(stat_list.SITE_STATS["boost.bcpm"], 412.0) == f"412{NBSP}/min"  # as Progress
    assert highlights.number_text(stat_list.SITE_STATS["movement.time_powerslide"], 12.25) == f"12.3{NBSP}s"
    assert highlights.diff_text(speed, -12) == f"{MINUS}12{NBSP}km/h"
    assert report_fmt.change_text(4, 0, "km/h") == f"+4{NBSP}km/h" == report_fmt.change_text(4, 0, " km/h")
    assert report.shown_gap("avg_speed", f"50{NBSP}km/h", "58 km/h") == f"{MINUS}8{NBSP}km/h"


def test_engine_number_and_text_round_alike():
    """A highlight's numbers and its texts round the same way (ties away from zero): a reference of 2.5 goals
    reads 3 and the difference is taken from 3, never from 2; a mean (the usual) takes the mean decimal rule in its
    text and in its difference alike."""
    goals = stat_list.SITE_STATS["core.goals"]
    assert (highlights.number_text(goals, 2.5), highlights.shown_diff(goals, 5, 2.5)) == ("3", 2)
    assert (highlights.number_text(goals, -0.4), highlights.shown_diff(goals, 0, -0.4)) == ("0", 0)
    assert highlights.number_text(goals, None) is None and highlights.shown_diff(goals, 1, None) is None
    # the mean rule: 0.7 stays 0.7 in the text and in the difference; 2.96 reads 3 and the difference is whole
    assert highlights.number_text(goals, 0.7, mean=True) == report_fmt.shown_number(0.7, 0, mean=True) == "0.7"
    assert highlights.shown_diff(goals, 1, 0.7, mean=True) == 0.3 and highlights.diff_text(goals, 0.3) == "+0.3"
    assert highlights.number_text(goals, 2.96, mean=True) == "3"
    assert highlights.shown_diff(goals, 5, 2.96, mean=True) == 2
    assert highlights.diff_text(goals, 2) == "+2" and highlights.number_text(goals, 0.7) == "1"


def test_dates_in_ui_text(ui):
    """A day without a time is that local day; a time number is its date; the dash for no date; this year (the
    default 'now') has no year."""
    d = ui["dates"]
    assert d[:2] == ["Wed 25 Nov", "Wed 25 Nov"]
    assert d[2:5] == [DASH, DASH, DASH]
    assert d[5].endswith(" 5 Jan") and d[6].endswith(" 5 Jan 18:30"), d[5:]


def test_change_goes_through_the_one_form(ui):
    """change.ts: a stat change between two shown means with its unit after a no-break space; a percent change bare;
    null when the two read the same; the rank chip's sign; an engine text kept as written."""
    # the change of two shown numbers: 11.6 and 12.4 both read "12", so there is none; "3" against "2.6" is +0.4
    assert ui["change"] == [f"{MINUS}12{NBSP}km/h", "+4", None, "+0.4", "+20", f"{MINUS}9", "±0", f"{MINUS}2",
                            f"{MINUS}12 km/h"]


def test_score_form_in_ui_and_engine(ui):
    """One score form ("0-4", hyphen, no spaces) in both format.ts and report_fmt.py; missing or colon fallback
    strings stay well-formed."""
    s = ui["score"]
    assert s["sep"] == report_fmt.SCORE_SEP == "-"
    assert s["text"] == ["0-4", "10-12", f"{DASH}-4", f"{DASH}-{DASH}"]
    assert [report_fmt.score_text(a, b) for a, b in ((0, 4), (10, 12), (None, 4), (float("nan"), float("inf")))] == (
        s["text"]
    )
    assert s["parts"] == [["0", "4"], ["1", "2"], ["2", "1"], ["1", "3"], None]
    assert s["row"] == ["0-4", "1-2", "2-1", "", DASH]
