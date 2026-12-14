"""The per-database lock of the developer's rank-median pull (tools/medians_pull.py; no engine verb).

The product never calls ballchasing. The engine no longer copies the shipped
rank_medians.json into rank_benchmarks at start, and the release no longer ships that file: no surface reads those
rows (every band value comes from the stat site's computed stats, benchmarks.own_reference over site_baseline.json).
The table stays (no table drop); only the owner's pull writes it, in the owner's own database.
"""
from __future__ import annotations


def lock_path(db_path) -> str:
    """The per-database lock of the rank data pull (tools/medians_pull.py; the engine's --rank-refresh left)."""
    return str(db_path) + ".rank-refresh.lock"
