"""Tests of the replay pipeline: end to end, stats-only output, leaks table (slow tier). The tests on the real
replays are in test_pipeline_slow_private.py."""
import pytest
from backpost import debrief, game_clock, report

pytestmark = [pytest.mark.xdist_group("replays"), pytest.mark.slow]  # slow tier


# Shared goal numbers and clock labels (game_clock.goal_clock_label); the old goals-against pattern rules left.
def test_goal_numbers_and_clock_labels():
    def nums_of(all_clocks, against):
        num = debrief.goal_numbers(all_clocks)
        return {k: num[all_clocks.index(c)] for k, c in enumerate(against, 1)}

    # Sample OT match (L 3-4 OT): goals for at 4:40, 3:10 and 0:45
    ot_clocks = [game_clock.goal_clock_label({"seconds": s, "overtime": ot})
                 for s, ot in ((260.0, False), (125.0, False), (80.0, False), (34.62, True))]
    assert ot_clocks == ["4:20 left", "2:05 left", "1:20 left", "+0:35 OT"], ot_clocks
    assert nums_of(["4:40", "4:20", "3:10", "2:05", "1:20", "0:45", "+0:35 OT"],
                   ["4:20", "2:05", "1:20", "+0:35 OT"]) == {1: 2, 2: 4, 3: 5, 4: 7}
    assert nums_of(["4:30", "3:40", "3:20", "2:50", "1:05", "0:25", "0:10"],
                   ["3:40", "2:50", "0:25"]) == {1: 2, 2: 4, 3: 6}
    for gone in ("pattern_tag", "pattern_clause", "ga_pattern", "goal_facts", "goal_boost_facts"):
        assert not hasattr(debrief, gone), gone
    assert not hasattr(report, "_ga_title"), "the goals-against title left"
