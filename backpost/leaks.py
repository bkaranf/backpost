"""The stored effective benchmarks (meta "benchmarks", report_data._benchmarks reads them), their hash and the meta key
helpers. The open-leak reader and the leak streaks (the leaks table and the stat rows' Leak flag)
left: no surface read them. A new database no longer creates the leaks table and step 15 drops it."""
from __future__ import annotations

import hashlib
import json
import sqlite3

_HASH_KEY = "benchmarks_hash"
_BENCH_KEY = "benchmarks"  # effective benchmarks as JSON (report_data._benchmarks)


def _effective(benchmarks) -> dict[str, dict[str, list]]:
    """metric -> str(playlist) -> [value, higher_is_better, context_only], stable for hashing."""
    return {m: {str(pl): [float(b.value), bool(b.higher_is_better), bool(b.context_only)]
                for pl, b in sorted(per_pl.items())}
            for m, per_pl in sorted(benchmarks.items())}


def benchmarks_hash(benchmarks) -> str:
    """sha256 of the effective benchmarks (after config overrides)."""
    return hashlib.sha256(json.dumps(_effective(benchmarks), sort_keys=True).encode("utf-8")).hexdigest()


def _get_meta(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def recompute(con: sqlite3.Connection, benchmarks) -> None:
    """Store the effective benchmarks and their benchmarks_hash in meta, and commit."""
    _set_meta(con, _HASH_KEY, benchmarks_hash(benchmarks))
    _set_meta(con, _BENCH_KEY, json.dumps(_effective(benchmarks), sort_keys=True))
    con.commit()


def recompute_if_changed(con: sqlite3.Connection, benchmarks) -> bool:
    """Recompute when the stored benchmarks_hash differs from the current one; True when it ran."""
    if _get_meta(con, _HASH_KEY) == benchmarks_hash(benchmarks):
        return False
    recompute(con, benchmarks)
    return True
