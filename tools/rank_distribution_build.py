"""Build backpost/rank_distribution.json from its source CSV.

Offline only: reads the CSV, validates every row and playlist, and writes the
shipped JSON table. Exits 1 with a message naming the offending row on error.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

VALID_PLAYLISTS = ("10", "11", "13")
VALID_TIERS = (
    "bronze-1",
    "bronze-2",
    "bronze-3",
    "silver-1",
    "silver-2",
    "silver-3",
    "gold-1",
    "gold-2",
    "gold-3",
    "platinum-1",
    "platinum-2",
    "platinum-3",
    "diamond-1",
    "diamond-2",
    "diamond-3",
    "champion-1",
    "champion-2",
    "champion-3",
    "gc-1",
    "gc-2",
    "gc-3",
    "ssl",
)
_TIER_INDEX = {tier: idx for idx, tier in enumerate(VALID_TIERS)}
_REQUIRED_COLS = ("playlist", "tier", "min_mmr", "top_share_percent", "source_url")
_SEASON_RE = re.compile(r"^f(\d+)$", re.IGNORECASE)


class ValidationError(ValueError):
    """Raised when the source CSV fails any structural or domain check."""


def _source_label(season: str) -> str:
    """The table's `source`: where its numbers were read. The shares were read from the Esports
    Tales seasonal rank distribution page (the first source rows, 758a00d8), the tier floors from RLStats; the label
    names those pages, not a Psyonix release that no row was read from."""
    match = _SEASON_RE.match(season.strip())
    tag = f"s{match.group(1)}" if match else season.strip()
    return f"esportstales-{tag}-shares + rlstats-mmr"


def _parse_mmr(raw: str, row_num: int) -> int | float:
    text = (raw or "").strip()
    try:
        val = float(text)
    except ValueError as exc:
        raise ValidationError(f"row {row_num}: invalid min_mmr {raw!r}") from exc
    if not math.isfinite(val) or val < 0:
        raise ValidationError(f"row {row_num}: min_mmr must be finite and >= 0, got {raw!r}")
    return int(val) if val.is_integer() else val


def _parse_share_percent(raw: str, row_num: int) -> float:
    text = (raw or "").strip()
    try:
        val = float(text)
    except ValueError as exc:
        raise ValidationError(f"row {row_num}: invalid top_share_percent {raw!r}") from exc
    if not math.isfinite(val) or val <= 0.0 or val > 100.0:
        raise ValidationError(
            f"row {row_num}: top_share_percent must be in (0, 100], got {raw!r}"
        )
    return val


def build_table(
    source_path: Path,
    *,
    season: str,
    season_end: str,
    built_at: datetime | None = None,
) -> dict:
    """Read and validate source_path, returning the JSON-serializable table dict."""
    season = season.strip()
    if not season:
        raise ValidationError("season must be non-empty")
    try:
        date.fromisoformat(season_end.strip())
    except ValueError as exc:
        raise ValidationError(f"invalid --season-end date {season_end!r} (expected YYYY-MM-DD)") from exc

    try:
        text = source_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"cannot read source CSV {source_path}: {exc}") from exc

    kept: list[tuple[int, str]] = []
    for line_num, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        kept.append((line_num, raw_line))

    if not kept:
        raise ValidationError("source CSV is empty (missing header row)")

    header_line_num = kept[0][0]
    reader = csv.DictReader([line for _, line in kept])
    if reader.fieldnames is None:
        raise ValidationError("source CSV is empty (missing header row)")
    missing_cols = [c for c in _REQUIRED_COLS if c not in reader.fieldnames]
    if missing_cols:
        raise ValidationError(f"row {header_line_num}: missing required columns {missing_cols}")

    by_playlist: dict[str, dict[str, tuple[int, int | float, float]]] = {}
    for (row_num, _), row in zip(kept[1:], reader):
        playlist = (row.get("playlist") or "").strip()
        if playlist not in VALID_PLAYLISTS:
            raise ValidationError(
                f"row {row_num}: unknown playlist {playlist!r} (expected one of {VALID_PLAYLISTS})"
            )
        tier = (row.get("tier") or "").strip()
        if tier not in _TIER_INDEX:
            raise ValidationError(f"row {row_num}: unknown tier {tier!r}")
        min_mmr = _parse_mmr(row.get("min_mmr") or "", row_num)
        share_pct = _parse_share_percent(row.get("top_share_percent") or "", row_num)
        pl_rows = by_playlist.setdefault(playlist, {})
        if tier in pl_rows:
            raise ValidationError(f"row {row_num}: duplicate entry for playlist {playlist!r} tier {tier!r}")
        pl_rows[tier] = (row_num, min_mmr, share_pct)

    if not by_playlist:
        raise ValidationError("source CSV contains no data rows")

    playlists_out: dict[str, dict[str, list]] = {}
    for playlist in VALID_PLAYLISTS:
        pl_rows = by_playlist.get(playlist, {})
        missing_tiers = [t for t in VALID_TIERS if t not in pl_rows]
        if missing_tiers:
            raise ValidationError(
                f"playlist {playlist}: missing {len(missing_tiers)} tier(s): {', '.join(missing_tiers)}"
            )
        tiers_out: list[list] = []
        prev_mmr: int | float | None = None
        prev_share: float | None = None
        for tier in VALID_TIERS:
            row_num, min_mmr, share_pct = pl_rows[tier]
            if prev_mmr is not None and min_mmr <= prev_mmr:
                raise ValidationError(
                    f"row {row_num}: playlist {playlist} tier {tier}: min_mmr {min_mmr} "
                    f"is not strictly ascending (previous {prev_mmr})"
                )
            if prev_share is not None and share_pct >= prev_share:
                raise ValidationError(
                    f"row {row_num}: playlist {playlist} tier {tier}: top_share_percent {share_pct} "
                    f"is not strictly descending (previous {prev_share})"
                )
            prev_mmr = min_mmr
            prev_share = share_pct
            share_frac = round(share_pct / 100.0, 10)
            tiers_out.append([tier, min_mmr, share_frac])
        playlists_out[playlist] = {"tiers": tiers_out}

    ts = (built_at or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    return {
        "season": season,
        "season_end": season_end.strip(),
        "built_at": ts.isoformat(),
        "source": _source_label(season),
        "playlists": playlists_out,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Build backpost/rank_distribution.json from CSV.")
    parser.add_argument(
        "--source",
        type=Path,
        default=Path(__file__).with_name("rank_distribution_source.csv"),
        help="Path to the source CSV",
    )
    parser.add_argument("--season", default="f23", help="Season identifier, e.g. f23")
    parser.add_argument("--season-end", default="2026-09-23", help="Season end ISO date (YYYY-MM-DD)")
    parser.add_argument(
        "--out",
        type=Path,
        default=repo_root / "backpost" / "rank_distribution.json",
        help="Output JSON path",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        table = build_table(args.source, season=args.season, season_end=args.season_end)
    except ValidationError as exc:
        print(f"rank_distribution_build: {exc}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(table, indent=2) + "\n"
    args.out.write_text(payload, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
