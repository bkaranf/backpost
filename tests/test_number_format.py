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


@pytest.mark.parametrize("reference", (False, True))
@pytest.mark.parametrize("value, whole", EXAMPLES)
def test_report_fmt_percent_is_whole(reference, value, whole):
    assert report_fmt.fmt_num("percent_behind_ball", value, reference) == whole, (value, reference)
    assert report_fmt.fmt("percent_behind_ball", value, reference) == whole + "%", (value, reference)


@pytest.mark.parametrize("metric", PCT_METRICS)
def test_every_percent_metric_takes_the_rule(metric):
    # a tie away from zero and a negative value that rounds to zero, as own value and as reference
    assert report_fmt.fmt(metric, 6.5) == "7%" and report_fmt.fmt(metric, -0.4, True) == "0%", metric


@pytest.mark.parametrize("reference", (False, True))
@pytest.mark.parametrize("value, whole", EXAMPLES)
def test_debrief_number_percent_is_whole(reference, value, whole):
    assert debrief._number("percent_behind_ball", value, reference=reference) == whole + "%", (value, reference)


def test_both_sheet_percent_keys_take_the_rule():
    for key in PERCENT_KEYS:
        assert debrief._number(key, 99.5) == "100%" and debrief._number(key, -0.4, reference=True) == "0%", key


def test_other_units_keep_their_output():
    # report_fmt: the non-percent metrics
    assert report_fmt.fmt_num("bpm", 395.4) == "395"
    assert report_fmt.fmt("bpm", 395.4, True) == "395"
    assert report_fmt.fmt("avg_speed", 1450.0) == f"52{report_fmt.NBSP}km/h"
    assert report_fmt.fmt_num("goals", 0.55, True) == "0.6"  # an averaged count keeps 1 dp under 10
    assert report_fmt.fmt("score", 335.5, True) == "336"
    assert report_fmt.fmt("percent_behind_ball", None) == "–"
    # debrief._number: score and the count keys
    assert debrief._number("score", 183) == "183"
    assert debrief._number("score", 335.5, reference=True) == "336"
    assert debrief._number("shots", 2.47, reference=True) == "2.5"
    assert debrief._number("saves", 1) == "1"
    assert debrief._number("percent_behind_ball", None) == "–"
