"""Replica probe entry: one replay through pipeline.process_game with the subtr child on, in the frozen build.

    backpost-engine.exe --module backpost.subtr_probe --db <db> --replay <replay> --config <config.yaml> [--timeout S]

tools/replica_probes.py (the stat table probe) runs it from the STAGED build's current\\ folder in a probe sandbox. A
ticker thread stands in for the live thread: it wakes every 10 ms, and the largest gap between its wakes while the child
runs shows whether the engine process stayed responsive. The child's lifetime is bounded: wait(--timeout), else
stop_child() kills it by its process. The last stdout line is `SUBTRPROBE {json}`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

RESULT_PREFIX = "SUBTRPROBE "
TICK_S = 0.01


def _until(cond, limit_s: float = 2.0) -> None:
    """Poll `cond` every TICK_S until true or `limit_s` passed."""
    deadline = time.perf_counter() + limit_s
    while not cond() and time.perf_counter() < deadline:
        time.sleep(TICK_S)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="backpost.subtr_probe")
    ap.add_argument("--db", required=True)
    ap.add_argument("--replay", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args(argv)
    from backpost import config, db, pipeline, replay_stats
    for key in (replay_stats.DISABLE_ENV, "BACKPOST_PLAYBACK"):  # the child is on for this run
        os.environ.pop(key, None)
    ticks: list[float] = []
    stop = threading.Event()

    def tick() -> None:
        while not stop.is_set():
            ticks.append(time.perf_counter())
            time.sleep(TICK_S)
    ticker = threading.Thread(target=tick, name="backpost-live-probe", daemon=True)
    ticker.start()
    _until(lambda: bool(ticks))  # a tick before the child starts: the window below opens on one
    out = {"frozen": bool(getattr(sys, "frozen", False)), "executable": sys.executable}
    cfg = config.load(Path(args.config))
    con = db.connect(args.db)
    run = None
    try:
        result = pipeline.process_game(cfg, con, Path(args.replay), outputs=False, media=False)
        out.update(game_id=result.game_id, qualifying=result.qualifying, reason=result.reason)
        out["finished"] = replay_stats.wait(args.timeout)
        out["killed_pid"] = None if out["finished"] else replay_stats.stop_child()
        if not out["finished"]:
            replay_stats.wait(10)  # the queue thread records the killed child
        # The queue thread's record, not a look at the running child: a child that ended before process_game
        # returned is still reported.
        last = replay_stats.last_child()
        run = last if last is not None and last["game_id"] == result.game_id else None
        if run is not None:
            _until(lambda: ticks[-1] >= run["ended"])  # a tick after the child ended closes the window
    finally:
        con.close()
        stop.set()
        ticker.join(2)
    out["child_pid"] = None if run is None else run["pid"]
    out["child_exit"] = None if run is None else run["exitcode"]
    out["child_seconds"] = None if run is None else round(run["ended"] - run["started"], 2)
    # The ticks that span the child's life: the last one at or before its start to the first one at or after its end,
    # so the gaps cover the whole time the child ran.
    during = []
    if run is not None:
        first = max((i for i, t in enumerate(ticks) if t <= run["started"]), default=0)
        last_i = next((i for i, t in enumerate(ticks) if t >= run["ended"]), len(ticks) - 1)
        during = ticks[first:last_i + 1]
    gaps = [b - a for a, b in zip(during, during[1:])]
    out["ticks"] = len(during)
    out["max_tick_gap_s"] = round(max(gaps), 3) if gaps else None
    print(RESULT_PREFIX + json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
