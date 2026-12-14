"""The fact line of a goal on Home's live-only card (ui/src/shell/goalFacts.ts, used by controller.ts liveCard):
the goal speed with a no-break space between the number and "km/h", as every unit of the app."""
from helpers_node_ts import run_ts

NBSP = chr(0xA0)  # written as a code: the character is invisible


def test_a_goal_speed_has_a_no_break_space_before_km_h():
    got = run_ts("shell/goalFacts.ts", "out([m.goalFacts({speed_kmh: 81.0, assister: 'Mate One'}),"
                                       " m.goalFacts({speed_kmh: 64.5}), m.goalFacts({assister: 'Mate One'}),"
                                       " m.goalFacts({speed_kmh: null, assister: null})]);")
    assert got == [f"81{NBSP}km/h · assist Mate One", f"65{NBSP}km/h", "assist Mate One", ""], got
