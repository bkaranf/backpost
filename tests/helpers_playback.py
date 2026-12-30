"""Test helper for in-process playback runs (moved out of backpost/playback.py)."""
from __future__ import annotations

from backpost import playback


def replay_headless(rec, tmp) -> dict:
    """The recording replayed in-process (no sockets, no Rocket League) into a fresh engine under `tmp`."""
    return playback._run(rec, tmp)[0]
