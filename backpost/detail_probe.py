"""Replica probe entry: the Match page's detail rebuild child, in the frozen build.

    backpost-engine.exe --module backpost.detail_probe --db <db> --replay <replay> --config <config.yaml> [--timeout S]

tools/replica_probes.py (the match detail probe) runs it from the STAGED build's current\\ folder in a probe sandbox.
One replay is stored through pipeline.process_game (subtr child off), then its detail row is removed: a game stored
before the match detail table. A Match page payload call on a read-only connection (the app's read, app._App._read) must
say "pending" and queue one rebuild; a second call while it runs queues nothing more. The child must start, exit 0 and
write the row; the next call must say "ready" with the detail a direct derivation from the frames gives. The child's
lifetime is bounded: wait(--timeout), else stop_child() kills it by its process. The queue's Rocket League wait is
turned off here, so the probe gives the same result while the game runs; its rule is unit-tested. The last stdout
line is `DETAILPROBE {json}`. """
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

RESULT_PREFIX = "DETAILPROBE "


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="backpost.detail_probe")
    ap.add_argument("--db", required=True)
    ap.add_argument("--replay", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args(argv)
    os.environ["BACKPOST_NO_SUBTR_STATS"] = "1"  # only the detail child runs in this probe
    os.environ.pop("BACKPOST_PLAYBACK", None)
    from backpost import config, db, match_store, matches, pipeline, replay
    os.environ.pop(match_store.DISABLE_ENV, None)  # the rebuild child is on for this run
    match_store.rl_up = lambda: False
    spawned = []
    real_spawn = match_store._spawn

    def spawn(db_path, game_id):
        proc = real_spawn(db_path, game_id)
        spawned.append(proc.pid)
        return proc
    match_store._spawn = spawn
    out = {"frozen": bool(getattr(sys, "frozen", False)), "executable": sys.executable}
    cfg = config.load(Path(args.config))
    reports = Path(args.db).resolve().parent / "reports"
    con = db.connect(args.db)
    try:
        result = pipeline.process_game(cfg, con, Path(args.replay), outputs=False, media=False)
        gid = result.game_id
        out.update(game_id=gid, qualifying=result.qualifying, reason=result.reason)
        out["stored_at_pipeline"] = con.execute("SELECT COUNT(*) FROM match_detail WHERE game_id = ?",
                                                (gid,)).fetchone()[0]
        con.execute("DELETE FROM match_detail WHERE game_id = ?", (gid,))  # a game stored before the match detail table
        con.commit()
        player_id = con.execute("SELECT player_id FROM games WHERE id = ?", (gid,)).fetchone()[0]
    finally:
        con.close()

    def page():
        ro = db.connect_readonly(Path(args.db), timeout=2.0)
        try:
            return matches.match_detail(ro, gid, reports, cfg)
        finally:
            ro.close()
    t0 = time.perf_counter()
    first = page()
    second = page()  # a poll while the rebuild runs: no second child
    out["first_state"], out["second_state"] = first.get("detail_state"), second.get("detail_state")
    out["pending_roster"] = sum(len(t["players"]) for t in first["scoreboard"]["teams"])
    for _ in range(500):  # the queue thread names the child as soon as it starts
        if match_store._current is not None or match_store.wait(0.0):
            break
        time.sleep(0.01)
    child = match_store._current
    out["child_pid"] = None if child is None else child.pid
    out["finished"] = match_store.wait(args.timeout)
    out["killed_pid"] = None if out["finished"] else match_store.stop_child()
    out["child_exit"] = None if child is None else child.exitcode
    out["child_seconds"] = round(time.perf_counter() - t0, 2)
    out["spawned"] = spawned
    after = page()
    out["after_state"] = after.get("detail_state")
    check = db.connect(args.db)
    try:
        state, stored = match_store.lookup(check, {"id": gid, "path": str(args.replay)})
        out["row_version"] = check.execute("SELECT detail_version FROM match_detail WHERE game_id = ?",
                                           (gid,)).fetchone()
    finally:
        check.close()
    direct = json.loads(json.dumps(match_store.derive(replay.load_frames(args.replay), player_id)))
    out["same_as_direct"] = state == match_store.READY and stored == direct
    out["page_series_same"] = after.get("flow", {}).get("series") == direct["boost"]
    out["row_version"] = None if out["row_version"] is None else out["row_version"][0]
    out["detail_version"] = match_store.DETAIL_VERSION
    print(RESULT_PREFIX + json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
