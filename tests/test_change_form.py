"""The engine writes a stat's change in one form, through one formatter
(report_fmt.change_text). A percent stat's change is a bare signed number ("+4", "−1"), never "+4%" (a relative
rise) or "+4 pts"; the value keeps its "%"; any other unit stays ("−12 km/h", after a no-break space); a true
minus sign."""
from backpost import highlights, report, report_fmt, stat_views

MINUS = "−"
NBSP = chr(0xA0)  # the no-break space as a code: the character is invisible


def test_change_text_is_the_one_form():
    assert report_fmt.change_text(4, 0, "%") == "+4"
    assert report_fmt.change_text(-1, 0, "%") == f"{MINUS}1"
    assert report_fmt.change_text(0, 0, "%") == "0" and report_fmt.change_text(0, 0, "%", plus_zero=True) == "+0"
    assert report_fmt.change_text(-12, 0, " km/h") == f"{MINUS}12{NBSP}km/h"
    assert report_fmt.change_text(4.25, 1, "/min") == f"+4.3{NBSP}/min"  # half away from zero; a no-break space
    assert report_fmt.change_text(1234, 0) == "+1,234"
    assert report_fmt.change_text(-3, 0, "%", sign=False) == "3"


def test_highlight_diff_text_is_bare_for_a_percent():
    """Home's and Session's stat highlights ("Behind ball 79% +8 vs your usual") and the pill."""
    assert highlights.diff_text({"unit": "%", "precision": 0}, 8) == "+8"
    assert highlights.diff_text({"unit": "%", "precision": 0}, -6) == f"{MINUS}6"
    assert highlights.diff_text({"unit": "%", "precision": 0}, 0) == "0"
    assert highlights.diff_text({"unit": "km/h", "precision": 0}, -12) == f"{MINUS}12{NBSP}km/h"


def test_shown_gap_is_bare_for_a_percent():
    """Matches' live rows, the live sheet, Home's stat tiles and the match view read report.shown_gap."""
    assert report.shown_gap("percent_supersonic_speed", "14%", "16%") == f"{MINUS}2"
    assert report.shown_gap("percent_behind_ball", "69%", "59%") == "+10"
    assert report.shown_gap("avg_speed", "50 km/h", "58 km/h") == f"{MINUS}8{NBSP}km/h"
    assert "%" not in report.gap_in_unit("shooting_percentage", 3.4) and "pts" not in report.gap_in_unit("shooting_percentage", 3.4)


def test_session_usual_change_and_gap_are_bare():
    """Session's "This session and your usual" card: the Change column and the "N under" gap of a percent stat."""
    key = "positioning.percent_behind_ball"
    assert stat_views._w(key)["unit"] == "%"
    assert stat_views._diff_text(key, 3, 0) == "+3"
    assert stat_views._diff_text(key, -4, 0) == f"{MINUS}4"
    row = stat_views.band_against(key, 40.0, 50.0, 5.0, 43.0, 0)
    assert row is not None and row["gap_text"] == "3 under", row
    speed = stat_views.band_against("movement.avg_speed", 1400.0, 1500.0, 50.0, 1600.0, 0)
    assert speed is None or "%" not in str(speed["gap_text"]), speed
