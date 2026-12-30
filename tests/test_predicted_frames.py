"""Tests of the car frames a stat may count: the parser predicts a car's place after its last update in the replay, and
the replay site does not count those frames."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backpost import replay

STILL = {"x": 0.0, "y": 0.0, "z": 0.0}
FAST = {"x": 0.0, "y": 1500.0, "z": 0.0}  # 50 a frame at 30 frames a second
SLOW = {"x": 0.0, "y": 900.0, "z": 0.0}
GONE = "Empty"


def _car(y, velocity, **data):
    return {"Data": {"is_team_0": True, "boost_amount": 80.0, "boost_active": False, "camera": {"yaw": 128},
                     "input": {"steer": 128}, **data,
                     "rigid_body": {"sleeping": velocity is None, "location": {"x": 0.0, "y": y, "z": 17.0},
                                    "linear_velocity": velocity}}}


@pytest.mark.parametrize("track, kept", [
    # the goal replay follows: the parser moved the car on for two frames
    ([(0, SLOW), (50, FAST), (100, FAST), (150, FAST), GONE], [0, 50, GONE, GONE, GONE]),
    # the match ends with the car on the field
    ([(0, SLOW), (50, FAST), (100, FAST)], [0, 50, GONE]),
    # a parked car, and a sleeping one (no velocity)
    ([(0, SLOW), (50, STILL), (50, STILL), GONE], [0, 50, GONE, GONE]),
    ([(0, SLOW), (50, None), (50, None), GONE], [0, 50, GONE, GONE]),
    # an update still follows: an even speed and a car that waits at kickoff both count
    ([(0, FAST), (50, FAST), (100, FAST), (150, SLOW), GONE], [0, 50, 100, 150, GONE]),
    ([(0, STILL), (0, STILL), (0, STILL), (50, FAST), GONE], [0, 0, 0, 50, GONE]),
    # each time the car is on the field has its own last update
    ([(0, FAST), (50, FAST), GONE, GONE, (0, STILL), (50, FAST), (100, FAST), GONE],
     [0, GONE, GONE, GONE, 0, 50, GONE, GONE]),
    ([GONE, GONE], [GONE, GONE]),
    # an update can repeat the velocity: the car is at another place than the last velocity gives
    ([(0, SLOW), (50, FAST), (102, FAST), (152, FAST), GONE], [0, 50, 102, GONE, GONE]),
    # or its boost changed: used, or picked up by a parked car
    ([(0, SLOW), (50, FAST), (100, FAST, 70.0), (150, FAST, 70.0), GONE], [0, 50, 100, GONE, GONE]),
    ([(0, SLOW), (50, STILL), (50, STILL, 92.0), (50, STILL, 92.0), GONE], [0, 50, 50, GONE, GONE]),
])
def test_a_car_counts_up_to_its_last_update(monkeypatch, replay_cache, track, kept):
    cars = [f if f == GONE else _car(*f[:2], boost_amount=f[2] if len(f) > 2 else 80.0) for f in track]
    frames = {"frame_data": {"metadata_frames": [{"time": 7.0 + i / 30} for i in range(len(track))],
                             "players": [[{"Epic": "a"}, {"frames": cars}]]}}
    monkeypatch.setattr(replay, "subtr_actor", SimpleNamespace(get_replay_frames_data=lambda path: frames))
    (_, player), = replay_cache.real_frames("any.replay")["frame_data"]["players"]
    assert [f if f == GONE else f["Data"]["rigid_body"]["location"]["y"] for f in player["frames"]] == kept


def test_the_camera_and_the_held_keys_go_on_without_the_car(monkeypatch, replay_cache):
    """The player looks around and steers after the car's last update: still a predicted car."""
    cars = [_car(0, SLOW), _car(50, FAST), _car(100, FAST, camera={"yaw": 200}), _car(150, FAST, input={"steer": 0})]
    frames = {"frame_data": {"metadata_frames": [{"time": i / 30} for i in range(4)],
                             "players": [[{"Epic": "a"}, {"frames": cars}]]}}
    monkeypatch.setattr(replay, "subtr_actor", SimpleNamespace(get_replay_frames_data=lambda path: frames))
    (_, player), = replay_cache.real_frames("any.replay")["frame_data"]["players"]
    assert [f == GONE for f in player["frames"]] == [False, False, True, True]
