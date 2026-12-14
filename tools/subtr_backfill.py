"""One run fills, for every stored game, the subtr-actor stats (stat_values source 'subtr', current parser
version) and the Match page detail (match_detail, current DETAIL_VERSION: backpost/match_store.py).

Runs at idle priority, refuses while Rocket League runs (or when the process list cannot be read; the replica
stand-in under <data folder>\\replica\\ is not Rocket League: rl_up_real), stops before the
next game when the game starts, and is resumable: a game whose match already has rows of the current source version
(or a detail row of the current version) is skipped, and each game commits on its own. The path to the database is
required (no default). `--what` picks one pass (default both: subtr first, then detail); `--limit` caps each pass.
`--what aligned` fills the site-rule stats (stat_values source 'site_aligned', backpost/site_stats.py) of every
game without rows of the current version; `--what all` runs subtr, detail, then aligned.

    python tools/subtr_backfill.py --db <backpost.db> [--limit N] [--dry-run] [--what both|subtr|detail|aligned|all]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backpost import db, match_store, opener, replay_stats, site_stats  # noqa: E402
from backpost.logutil import warn  # noqa: E402


def rl_up_real(procs=None, replica_root=None) -> bool:
    """Rocket League runs, or the answer is unknown: a RocketLeague.exe whose image is NOT under the replica root
    (<data folder>\\replica\\, the replica stand-in: the rule of replica.check),
    or an unreadable process list (replica._processes() empty, or a RocketLeague.exe whose path cannot be read).
    A tree with no tools/replica.py (the public tree, tools/public_allow.txt) has no replica stand-in: the
    product's own check, opener.rl_up_or_unknown (True while the game runs and when the answer is unknown), on a
    fresh snapshot; `procs` and `replica_root` belong to the replica rule and are not read there."""
    if not (ROOT / "tools" / "replica.py").is_file():
        return opener.rl_up_or_unknown(fresh=True)
    tools = str(ROOT / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import replica
    try:
        procs = replica._processes() if procs is None else procs
    except Exception as exc:
        warn("subtr_backfill", exc, "process list")
        return True
    if not procs:
        return True
    root = replica._resolve(Path(replica_root) if replica_root is not None else replica.REPLICA_ROOT)
    for p in procs:
        if str(p.get("name", "")).lower() != "rocketleague.exe":
            continue
        if not p.get("path") or not replica._under(replica._resolve(p["path"]), root):
            return True
    return False


def main(argv=None, *, rl_up=rl_up_real) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", required=True, help="the backpost.db to fill")
    ap.add_argument("--limit", type=int, default=None, help="parse at most N games per pass")
    ap.add_argument("--dry-run", action="store_true", help="list the games to parse; parse and write nothing")
    ap.add_argument("--what", choices=("both", "subtr", "detail", "aligned", "all"), default="both",
                    help="which pass to run (both = subtr and detail; all = subtr, detail and aligned)")
    args = ap.parse_args(argv)
    path = Path(args.db)
    if not path.is_file():
        print(f"subtr backfill: no database at {path}", flush=True)
        return 2
    if not args.dry_run and rl_up():
        print("subtr backfill: Rocket League is running (or the process list is unreadable): refused", flush=True)
        return 3
    if not args.dry_run:
        try:
            replay_stats._idle_priority()
        except Exception as exc:
            warn("subtr_backfill", exc, "idle priority")
    con = db.connect(path, timeout=30.0)
    results = []
    try:
        out = lambda text: print(text, flush=True)  # noqa: E731
        if args.what in ("both", "subtr", "all"):
            results.append(replay_stats.backfill(con, limit=args.limit, dry_run=args.dry_run, rl_up=rl_up, out=out))
        if args.what in ("both", "detail", "all") and not any(r["stopped"] for r in results):
            results.append(match_store.backfill(con, limit=args.limit, dry_run=args.dry_run, rl_up=rl_up, out=out))
        if args.what in ("aligned", "all") and not any(r["stopped"] for r in results):
            results.append(site_stats.backfill(con, limit=args.limit, dry_run=args.dry_run, rl_up=rl_up, out=out))
    finally:
        con.close()
    return 3 if any(r["stopped"] for r in results) else 1 if any(r["failed"] for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
