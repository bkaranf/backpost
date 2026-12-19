"""The small text rules of the sheet and the match view (backpost/debrief.py): display numbers round half away from
zero with no negative zero and no trailing .0; a count's noun; the goal clock."""
from backpost import debrief


def test_half_away_rounds_ties_away_from_zero():
    # The only fast guard of debrief.half_away: a tie at .5 goes up for a positive value and down for a negative
    # one; the minus sign is U+2212, as every number of the app
    values = [(335.5, 0, "336"), (328.5, 0, "329"), (71.25, 1, "71.3"),
              (2.47, 1, "2.5"), (1.22, 1, "1.2"), (10.8507, 1, "10.9"),
              (68.9558, 0, "69"), (-152.5, 0, "−153"), (-0.4, 0, "0"), (3.0, 1, "3")]
    assert [debrief.half_away(x, dp) for x, dp, _ in values] == [want for _, _, want in values]


def test_plural_takes_es_after_ch_sh_s_and_x():
    # One of a noun reads bare; more take "s", or "es" after ch, sh, s and x ("2 matchs" read as a typo)
    assert [debrief.plural(1, "save"), debrief.plural(2, "save"), debrief.plural(0, "save")] == [
        "1 save", "2 saves", "0 saves"]
    assert [debrief.plural(1, "goal against"), debrief.plural(2, "goal against")] == ["1 goal against",
                                                                                   "2 goals against"]
    assert [debrief.plural(1, "match"), debrief.plural(2, "match"), debrief.plural(2, "crash"),
            debrief.plural(2, "pass"), debrief.plural(2, "box")] == [
        "1 match", "2 matches", "2 crashes", "2 passes", "2 boxes"]


def test_clock_text_is_minutes_and_seconds_never_below_zero():
    # The goal clock reads m:ss and "+m:ss OT" in overtime; a clock under zero reads 0:00, never a minus
    assert debrief.clock_text({"seconds": 148, "overtime": False}) == "2:28"
    assert debrief.clock_text({"seconds": 15, "overtime": True}) == "+0:15 OT"
    assert debrief.clock_text({"seconds": -3, "overtime": False}) == "0:00"
    assert debrief.clock_text({"seconds": None}) is None and debrief.clock_text(None) is None
