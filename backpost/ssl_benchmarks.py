"""Offline SSL corpus medians; post-game consumers read only the stored snapshot."""
from __future__ import annotations


def load(con, playlist) -> dict:
    """Return every stored metric, including sample counts and refresh provenance."""
    cur = con.execute("SELECT metric, median, n_players, n_replays, corpus_hash, metrics_version, "
                      "computed_at FROM ssl_benchmarks WHERE playlist_id = ?", (playlist,))
    columns = [c[0] for c in cur.description]
    return {row[0]: dict(zip(columns[1:], row[1:])) for row in cur}
