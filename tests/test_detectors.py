"""Tests of the kickoff and turnover detectors."""
import importlib.util
from pathlib import Path
import pytest
from backpost import db, detectors as det, pipeline, replay, stats_store
from backpost.constants import BOOST_MAX_RAW
from backpost.metrics import METRICS
from conftest import OWNER_ID, SAMPLE, sample_match_guid


# --- detectors ---
# Own kickoff and turnover detectors (backpost/detectors.py), their stat_values rows (source
# 'backpost'), the pipeline hook and the backfill (tools/detector_backfill.py). Synthetic frames for each kickoff type and each
# turnover rule; sample.replay for the real path.
TOOL = Path(__file__).resolve().parents[1] / "tools" / "detector_backfill.py"
# The stat keys the detectors write for every roster player (one row per player and key).
KEYS = (
    "kickoff.count", *(f"kickoff.{t}" for t in det.TYPES), "kickoff.first_touches", "kickoff.first_touch_pct",
    "kickoff.time_to_first_touch_mean_s", "kickoff.boost_used_mean", "kickoff.won", "kickoff.lost",
    "kickoff.neutral", "kickoff.goals_for", "kickoff.goals_against",
    "turnover.count", "turnover.own_half", "turnover.their_half", "turnover.won",
)
GUID = "560EB99AFA4E000048220A9899487819"  # a made-up match id; a sample.replay row takes the file's own
DT = 0.1
START = 5     # first active frame: the kickoff start
TOUCH = 25    # the first touch frame in the synthetic kickoff (2.0 s after the start)
N = 120

A, B, C, D, E, F = (f"Epic:{c * 8}" for c in "abcdef")
# player: (team, start (x, y), end (x, y) at TOUCH, boost raw at start, boost raw at TOUCH)
CARS = {
    A: (0, (2048, -2560), (60, -80), 85, 0),         # blue diagonal_left, the kicker: go_to_ball, first touch
    B: (0, (0, -4608), (300, -4300), 85, 85),        # blue far_back, stays in goal: defend
    C: (0, (256, -3840), (256, -3840), 85, 85),      # blue off_centre_left, never moves: afk
    D: (1, (-2048, 2560), (-200, 300), 85, 40),      # orange diagonal_left, near the ball, no touch: go_to_ball
    E: (1, (0, 4608), (3072, 4096), 85, 85),         # orange far_back, corner big pad: take_boost
    F: (1, (256, 3840), (100, 1500), 85, 85),        # orange off_centre_right, moves up: cheat
}
BIG_PAD = {"index": 0, "pad_id": "p0", "position": {"x": 3072.0, "y": 4096.0, "z": 73.0}, "size": "Big"}


def _rb(x, y, vel=True):
    return {"location": {"x": float(x), "y": float(y), "z": 17.0},
            "linear_velocity": {"x": 0.0, "y": 0.0, "z": 0.0} if vel else None}


def _car_frame(pid, i):
    team, (x0, y0), (x1, y1), b0, b1 = CARS[pid]
    k = min(1.0, max(0.0, (i - START) / (TOUCH - START)))
    boost = b0 + (b1 - b0) * k
    if pid == E and i >= 20:
        boost = BOOST_MAX_RAW  # the pad pickup
    return {"Data": {"boost_amount": boost, "rigid_body": _rb(x0 + (x1 - x0) * k, y0 + (y1 - y0) * k)}}


def _ball_frame(i):
    if i < TOUCH:
        return {"Data": {"rigid_body": {"location": {"x": 0.0, "y": 0.0, "z": 92.75}, "linear_velocity": None}}}
    return {"Data": {"rigid_body": {"location": {"x": 0.0, "y": 100.0 * (i - TOUCH), "z": 92.75},
                                    "linear_velocity": {"x": 0.0, "y": 1000.0, "z": 0.0}}}}


def frames(goals=(), touch_events=(), pickups=True):
    meta = []
    for i in range(N):
        active = i >= START
        meta.append({"replicated_game_state_name": 51 if active else 50, "time": i * DT,
                     "seconds_remaining": 300 - (i - START) // 10 if active else 300})
    team = {0: "team_zero", 1: "team_one"}
    roster = {"team_zero": [], "team_one": []}
    for pid, (t, *_rest) in CARS.items():
        roster[team[t]].append({"remote_id": {"Epic": pid.split(":")[1]}, "name": pid[-1].upper(), "stats": {}})
    return {
        "frame_data": {"metadata_frames": meta, "ball_data": {"frames": [_ball_frame(i) for i in range(N)]},
                       "players": [({"Epic": pid.split(":")[1]}, {"frames": [_car_frame(pid, i) for i in range(N)]})
                                   for pid in CARS]},
        "meta": roster,
        "goal_events": [{"frame": f, "scoring_team_is_team_0": t == 0} for f, t in goals],
        "touch_events": list(touch_events),
        "boost_pads": [BIG_PAD],
        "boost_pad_events": [{"frame": 20, "kind": {"PickedUp": {"sequence": 1}}, "player": {"Epic": "eeeeeeee"},
                              "player_position": {"x": 3000.0, "y": 4100.0, "z": 17.0}}] if pickups else [],
    }


def touch(frame, pid, team=None):
    return {"frame": frame, "time": frame * DT, "player": pid, "team": CARS[pid][0] if team is None else team,
            "source": "impulse"}


# --- kickoffs ---------------------------------------------------------------------------------------------------------

def test_one_kickoff_gives_each_player_its_slot_type_and_the_team_outcome():
    f = frames(goals=[(60, 0)])
    (k,) = det.kickoffs(f, [touch(TOUCH, A)])
    assert k["frame"] == START and k["end_frame"] == TOUCH
    assert k["first_touch"]["player"] == A and k["time_to_first_touch_s"] == pytest.approx(2.0)
    got = {pid: (p["slot"], p["type"]) for pid, p in k["players"].items()}
    assert got == {A: ("diagonal_left", "go_to_ball"), B: ("far_back", "defend"), C: ("off_centre_left", "afk"),
                   D: ("diagonal_left", "go_to_ball"), E: ("far_back", "take_boost"),
                   F: ("off_centre_right", "cheat")}
    assert [pid for pid, p in k["players"].items() if p["first_touch"]] == [A]
    assert k["players"][A]["boost_used"] == pytest.approx(85 * 100 / BOOST_MAX_RAW)
    assert k["players"][E]["boost_used"] == 0.0  # a pickup adds; it is never counted as use
    assert k["outcome"] == {0: "won", 1: "lost"}  # ball y +2000 two seconds after the touch
    assert k["goal_team"] == 0  # frame 60: 3.5 s after the touch


def test_match_stats_count_types_first_touches_outcomes_and_kickoff_goals():
    f = frames(goals=[(60, 0)])
    result = {"kickoffs": det.kickoffs(f, [touch(TOUCH, A)]), "turnovers": []}
    stats = det.player_stats(result, replay.roster(f["meta"]))
    a, d = stats[A], stats[D]
    assert set(a) == set(KEYS)
    assert (a["kickoff.count"], a["kickoff.go_to_ball"], a["kickoff.first_touches"], a["kickoff.first_touch_pct"]) == (
        1.0, 1.0, 1.0, 100.0)
    assert (a["kickoff.won"], a["kickoff.goals_for"], a["kickoff.goals_against"]) == (1.0, 1.0, 0.0)
    assert (d["kickoff.lost"], d["kickoff.goals_for"], d["kickoff.goals_against"], d["kickoff.first_touch_pct"]) == (
        1.0, 0.0, 1.0, 0.0)
    assert stats[C]["kickoff.afk"] == 1.0 and stats[E]["kickoff.take_boost"] == 1.0 and stats[F]["kickoff.cheat"] == 1.0
    assert a["kickoff.time_to_first_touch_mean_s"] == pytest.approx(2.0)
    assert sum(stats[p][f"kickoff.{t}"] for p in CARS for t in det.TYPES) == 6  # exactly one type per player


def test_a_kickoff_with_no_touch_has_no_first_touch_outcome_or_time():
    f = frames()
    (k,) = det.kickoffs(f, [])
    assert k["first_touch"] is None and k["time_to_first_touch_s"] is None
    assert k["outcome"] == {0: None, 1: None} and k["goal_team"] is None
    assert k["end_frame"] == START + int(det.KICKOFF_MAX_S / DT)
    stats = det.player_stats({"kickoffs": [k], "turnovers": []}, replay.roster(f["meta"]))
    assert "kickoff.time_to_first_touch_mean_s" not in stats[A] and stats[A]["kickoff.first_touches"] == 0.0


def test_the_earlier_touch_event_of_the_other_team_is_the_first_touch():
    # touches.detect merges a 50/50 touch_event into its team's impulse touch a frame or two later
    f = frames(touch_events=[{"frame": TOUCH - 1, "team_is_team_0": False, "player": None}])
    (k,) = det.kickoffs(f, [touch(TOUCH, A), touch(TOUCH + 1, D)])
    assert k["first_touch"]["team"] == 1 and k["first_touch"]["player"] == D and k["first_touch"]["frame"] == TOUCH - 1
    assert k["players"][D]["first_touch"] and not k["players"][A]["first_touch"]


def test_a_touch_without_a_player_goes_to_the_nearest_car_of_its_team():
    f = frames()
    m = det._Match(f)
    (t,) = det.attribute(m, [{"frame": TOUCH, "time": TOUCH * DT, "player": None, "team": 0}])
    assert t["player"] == A
    far = det.attribute(m, [{"frame": START, "time": START * DT, "player": None, "team": 0}])
    assert far[0]["player"] is None  # no blue car within BALL_NEAR_UU of the ball at the start
    assert det.attribute(m, [{"frame": TOUCH, "time": 0, "player": None, "team": None}]) == []


def test_the_ball_must_rest_at_the_centre_for_a_kickoff_start():
    f = frames()
    f["frame_data"]["ball_data"]["frames"][START]["Data"]["rigid_body"]["location"]["x"] = 400.0
    assert det.kickoffs(f, [touch(TOUCH, A)]) == []


@pytest.mark.parametrize("loc,team,slot", [
    ((2048, -2560), 0, "diagonal_left"), ((-2048, -2560), 0, "diagonal_right"),
    ((-2048, 2560), 1, "diagonal_left"), ((2048, 2560), 1, "diagonal_right"),
    ((256, -3840), 0, "off_centre_left"), ((256, 3840), 1, "off_centre_right"),
    ((0, -4608), 0, "far_back"), ((0, 4608), 1, "far_back"),
    ((0, 4608), 0, "unknown"), ((1000, -1000), 0, "unknown"),
])
def test_spawn_slot_is_sign_normalised_to_the_player_side(loc, team, slot):
    assert det.spawn_slot({"x": loc[0], "y": loc[1], "z": 17.0}, team) == slot


def _p(x, y):
    return {"x": float(x), "y": float(y), "z": 17.0}


BALL = _p(0, 0)


@pytest.mark.parametrize("start,end,toucher,big,move,kind", [
    ((2048, -2560), (2048, -2560), False, False, 40.0, "afk"),
    ((2048, -2560), (1800, -2300), True, False, 300.0, "go_to_ball"),         # the team's kicker
    ((2048, -2560), (300, -400), False, False, 3000.0, "go_to_ball"),         # within 700 uu, closed in
    ((0, -4608), (100, -1500), False, False, 3100.0, "cheat"),
    ((0, -4608), (200, -4400), False, False, 300.0, "defend"),
    ((256, -3840), (2500, -3500), False, True, 2300.0, "take_boost"),        # picked a big pad up
    ((0, -4608), (3000, -4050), False, False, 3100.0, "take_boost"),         # path ends at the corner big pad
    ((0, -4608), (2000, -4300), False, True, 2000.0, "take_boost"),          # pad and goal area: left it
    ((0, -4608), (600, -4300), False, True, 700.0, "defend"),                # pad and goal area: still in it
    ((2048, -2560), (1500, 900), False, False, 3500.0, "other"),             # on the opponent side, far
    ((2048, -2560), (3500, -2000), False, False, 1550.0, "other"),           # out wide, away from ball and pads
    ((256, -3840), (256, -3700), False, False, 140.0, "defend"),             # barely moved, still in its goal area
])
def test_classify_gives_exactly_one_type(start, end, toucher, big, move, kind):
    pads = [_p(3072, -4096)]
    assert det.classify(_p(*start), _p(*end), BALL, 0, toucher, big, move, pads) == kind


def test_classify_mirrors_for_orange():
    assert det.classify(_p(0, 4608), _p(-100, 1500), BALL, 1, False, False, 3100.0) == "cheat"
    assert det.classify(_p(0, 4608), _p(-100, 4400), BALL, 1, False, False, 300.0) == "defend"
    assert det.classify(_p(0, 4608), _p(-100, -1500), BALL, 1, False, False, 6100.0) == "other"  # blue side


# --- turnovers --------------------------------------------------------------------------------------------------------

def _turnovers(seq, goals=()):
    f = frames(goals=goals)
    m = det._Match(f)
    kicks = det.kickoffs(f, seq, m)
    return det.turnovers(f, seq, kicks, m)


def test_two_opposing_touches_in_a_row_are_a_turnover_won_by_the_first():
    out = _turnovers([touch(TOUCH, A), touch(31, A), touch(33, D), touch(35, F)])
    assert [(t["frame"], t["player"], t["winner"], t["half"]) for t in out] == [(31, A, D, "their")]
    assert out[0]["ball_y"] == pytest.approx(600.0)


def test_half_is_sign_normalised_for_orange():
    out = _turnovers([touch(TOUCH, A), touch(34, F), touch(36, A), touch(38, B)])
    assert [(t["player"], t["winner"], t["half"], t["ball_y"]) for t in out] == [(F, A, "own", pytest.approx(-900.0))]


def test_an_answered_opposing_touch_is_a_challenge_not_a_turnover():
    assert _turnovers([touch(TOUCH, A), touch(31, A), touch(33, D), touch(35, B), touch(37, D)]) == []


def test_the_kickoff_first_touch_and_its_50_50_never_start_a_turnover():
    assert _turnovers([touch(TOUCH, A), touch(31, D), touch(33, F)]) == []  # A's kickoff touch
    assert _turnovers([touch(TOUCH, A), touch(TOUCH + 1, D), touch(31, A), touch(33, B)]) == []  # D's 50/50


def test_a_goal_between_ends_the_chain():
    assert _turnovers([touch(TOUCH, A), touch(31, A), touch(40, D), touch(42, F)], goals=[(33, 1)]) == []
    assert len(_turnovers([touch(TOUCH, A), touch(31, A), touch(40, D), touch(42, F)])) == 1  # the same, no goal


def test_a_touch_without_a_player_counts_for_its_team_but_starts_and_wins_nothing():
    nobody = {"frame": 33, "time": 3.3, "player": None, "team": 1, "source": "event"}
    out = _turnovers([touch(TOUCH, A), touch(31, A), nobody, touch(35, F)])
    assert [(t["player"], t["winner"]) for t in out] == [(A, None)]
    assert _turnovers([touch(TOUCH, A), {**nobody, "team": 0, "frame": 31, "time": 3.1}, touch(33, D),
                       touch(35, F)]) == []


def test_turnover_stats_count_halves_and_wins():
    f = frames()
    m = det._Match(f)
    seq = [touch(TOUCH, A), touch(31, A), touch(33, D), touch(35, F), touch(37, A), touch(39, B)]
    kicks = det.kickoffs(f, seq, m)
    result = {"kickoffs": kicks, "turnovers": det.turnovers(f, seq, kicks, m)}
    stats = det.player_stats(result, replay.roster(f["meta"]))
    assert (stats[A]["turnover.count"], stats[A]["turnover.their_half"], stats[A]["turnover.won"]) == (1.0, 1.0, 1.0)
    assert (stats[F]["turnover.count"], stats[F]["turnover.own_half"], stats[D]["turnover.won"]) == (1.0, 1.0, 1.0)


# --- the real replay, the rows, the pipeline and the backfill ---------------------------------------------------------

@pytest.fixture(scope="module")
def sample_frames():
    return replay.load_frames(SAMPLE)


def _game(con, path=SAMPLE):
    row = {m: 1.0 for m in METRICS}
    row.update(path=str(path), player_id=OWNER_ID, played_at="2026-10-05 21-00-00", playlist_id=11, team_size=2,
               duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0, match_guid=sample_match_guid(),
               game_key=f"guid:{sample_match_guid()}|{OWNER_ID}#1")
    gid = db.insert_game(con, row)
    con.commit()
    return gid


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


def _tool():
    spec = importlib.util.spec_from_file_location("detector_backfill", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tool_refuses_while_rocket_league_runs_and_needs_a_database(tmp_path, capsys):
    tool = _tool()
    assert tool.main(["--db", str(tmp_path / "none.db")], rl_up=lambda: False) == 2
    c = db.connect(tmp_path / "backpost.db")
    c.close()
    assert tool.main(["--db", str(tmp_path / "backpost.db")], rl_up=lambda: True) == 3
    assert "refused" in capsys.readouterr().out


def test_a_failed_detector_write_keeps_the_game(tmp_path, monkeypatch, capsys):
    con = db.connect(tmp_path / "backpost.db")
    gid = db.insert_game(con, {"path": "a.replay", "player_id": OWNER_ID, "match_guid": GUID})

    def boom(*a, **k):
        raise ValueError("store boom")

    monkeypatch.setattr(det, "store", boom)
    pipeline._store_detectors(con, gid, {"frame_data": {}})
    pipeline._store_detectors(con, gid, None)  # a resumed game has no frames: nothing runs
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    assert capsys.readouterr().out.count("detector stats not stored: ValueError: store boom") == 1
    con.close()
