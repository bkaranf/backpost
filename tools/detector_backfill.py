"""One run fills, for every stored game, the kickoff and turnover stats (stat_values source 'backpost', current
detector version: backpost/detectors.py) from the stored replay files (read only).

Runs at idle priority, refuses while Rocket League runs (or when the process list cannot be read; the rule of
tools/subtr_backfill.py rl_up_real), stops before the next game when the game starts, and is resumable: a game whose
match already has 'backpost' rows of the current version is skipped, and each game commits on its own. The path to the
database is required (no default).

    python tools/detector_backfill.py --db <backpost.db> [--limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "tools"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from backpost import db, detectors, replay_stats  # noqa: E402
from backpost.logutil import warn  # noqa: E402
from subtr_backfill import rl_up_real  # noqa: E402


def main(argv=None, *, rl_up=rl_up_real) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", required=True, help="the backpost.db to fill")
    ap.add_argument("--limit", type=int, default=None, help="parse at most N games")
    ap.add_argument("--dry-run", action="store_true", help="list the games to parse; parse and write nothing")
    args = ap.parse_args(argv)
    path = Path(args.db)
    if not path.is_file():
        print(f"detector backfill: no database at {path}", flush=True)
        return 2
    if not args.dry_run and rl_up():
        print("detector backfill: Rocket League is running (or the process list is unreadable): refused", flush=True)
        return 3
    if not args.dry_run:
        try:
            replay_stats._idle_priority()
        except Exception as exc:
            warn("detector_backfill", exc, "idle priority")
    con = db.connect(path, timeout=30.0)
    try:
        result = detectors.backfill(con, limit=args.limit, dry_run=args.dry_run, rl_up=rl_up,
                                    out=lambda text: print(text, flush=True))
    finally:
        con.close()
    return 3 if result["stopped"] else 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
