"""Every percent value shows as a whole number,
ties away from zero, never -0, then '%' with no space. One rule for report_fmt.fmt / fmt_num and debrief._number,
own value and reference alike. Other units keep their output."""
import pytest

from backpost import debrief, report_fmt

# The six examples (value, whole text)
EXAMPLES = [(6.4, "6"), (6.5, "7"), (0.4, "0"), (-0.4, "0"), (99.5, "100"), (71.3, "71")]
PCT_METRICS = ("shooting_percentage", "percent_zero_boost", "percent_supersonic_speed", "percent_behind_ball",
               "percent_defensive_half")
PERCENT_KEYS = ("percent_behind_ball", "percent_supersonic")  # the sheet's row keys (debrief._number)


@pytest.mark.parametrize("metric", PCT_METRICS)
@pytest.mark.parametrize("reference", (False, True))
@pytest.mark.parametrize("value, whole", EXAMPLES)
def test_report_fmt_percent_is_whole(metric, reference, value, whole):
    assert metric in report_fmt._PCT
    assert report_fmt.fmt_num(metric, value, reference) == whole, (metric, value, reference)
    assert report_fmt.fmt(metric, value, reference) == whole + "%", (metric, value, reference)


@pytest.mark.parametrize("key", PERCENT_KEYS)
@pytest.mark.parametrize("reference", (False, True))
@pytest.mark.parametrize("value, whole", EXAMPLES)
def test_debrief_number_percent_is_whole(key, reference, value, whole):
    assert debrief._number(key, value, reference=reference) == whole + "%", (key, value, reference)


def test_other_units_keep_their_output():
    # report_fmt: non-percent metrics as today (backpost/report_fmt.py:68-91 on main 51ab0a4b)
    assert report_fmt.fmt_num("bpm", 395.4) == "395"
    assert report_fmt.fmt("bpm", 395.4, True) == "395"
    assert report_fmt.fmt("avg_speed", 1450.0) == f"52{report_fmt.NBSP}km/h"
    assert report_fmt.fmt_num("goals", 0.55, True) == "0.6"  # an averaged count keeps 1 dp under 10
    assert report_fmt.fmt("score", 335.5, True) == "336"
    assert report_fmt.fmt("percent_behind_ball", None) == "–"
    # debrief._number: score and the count keys as today (backpost/debrief.py:245-250 on main 51ab0a4b)
    assert debrief._number("score", 183) == "183"
    assert debrief._number("score", 335.5, reference=True) == "336"
    assert debrief._number("shots", 2.47, reference=True) == "2.5"
    assert debrief._number("saves", 1) == "1"
    assert debrief._number("percent_behind_ball", None) == "–"
# The coach's own number format and its version left with coach_rules.
