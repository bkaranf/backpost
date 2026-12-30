"""Tests for tools/rank_distribution_build.py."""
from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = REPO / "tools" / "rank_distribution_build.py"

TIERS = (
    "bronze-1", "bronze-2", "bronze-3",
    "silver-1", "silver-2", "silver-3",
    "gold-1", "gold-2", "gold-3",
    "platinum-1", "platinum-2", "platinum-3",
    "diamond-1", "diamond-2", "diamond-3",
    "champion-1", "champion-2", "champion-3",
    "gc-1", "gc-2", "gc-3",
    "ssl",
)


def _valid_rows(playlists: tuple[str, ...] = ("10", "11", "13")) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for pl in playlists:
        for idx, tier in enumerate(TIERS):
            min_mmr = idx * 80
            # Strictly descending from 100.0 down to 0.05
            share_pct = round(100.0 * (0.72 ** idx), 3) if idx > 0 else 100.0
            rows.append(
                {
                    "playlist": pl,
                    "tier": tier,
                    "min_mmr": str(min_mmr),
                    "top_share_percent": f"{share_pct:.3f}",
                    "source_url": "https://example.invalid/source",
                }
            )
    return rows


def _write_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["playlist", "tier", "min_mmr", "top_share_percent", "source_url"],
        )
        writer.writeheader()
        writer.writerows(rows)
    return path


def _run_build(csv_path: Path, out_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(BUILD_SCRIPT),
            "--source",
            str(csv_path),
            "--season",
            "f23",
            "--season-end",
            "2026-09-23",
            "--out",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_valid_csv_builds_expected_json(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "source.csv", _valid_rows())
    out_path = tmp_path / "rank_distribution.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["season"] == "f23"
    assert data["season_end"] == "2026-09-23"
    assert data["built_at"].endswith("+00:00")
    assert data["source"] == "https://example.invalid/source"
    assert set(data["playlists"].keys()) == {"10", "11", "13"}
    for pl in ("10", "11", "13"):
        tiers = data["playlists"][pl]["tiers"]
        assert len(tiers) == 22
        assert tiers[0] == ["bronze-1", 0, 1.0]
        assert tiers[-1][0] == "ssl"
        assert 0.0 < tiers[-1][2] < 1.0


def test_the_source_label_names_each_page_that_the_rows_name(tmp_path: Path) -> None:
    """Reported fault: the label named Esports Tales for every table, also for one read from another page."""
    rows = _valid_rows()
    for row in rows[:44]:
        row["source_url"] = "https://www.rocketleague.com/rundown"
    out_path = tmp_path / "out.json"
    proc = _run_build(_write_csv(tmp_path / "two_pages.csv", rows), out_path)
    assert proc.returncode == 0, proc.stderr
    source = json.loads(out_path.read_text(encoding="utf-8"))["source"]
    assert source == "https://www.rocketleague.com/rundown; https://example.invalid/source"


def test_a_row_with_no_source_exits_1(tmp_path: Path) -> None:
    rows = _valid_rows()
    rows[2]["source_url"] = " "
    out_path = tmp_path / "out.json"
    proc = _run_build(_write_csv(tmp_path / "no_source.csv", rows), out_path)
    assert proc.returncode == 1
    assert "row 4" in proc.stderr and "source_url" in proc.stderr
    assert not out_path.exists()


def test_missing_tier_exits_1(tmp_path: Path) -> None:
    rows = [r for r in _valid_rows() if not (r["playlist"] == "11" and r["tier"] == "gc-2")]
    csv_path = _write_csv(tmp_path / "missing_tier.csv", rows)
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "gc-2" in proc.stderr
    assert not out_path.exists()


@pytest.mark.parametrize("missing_playlist", ["10", "11", "13"])
def test_missing_playlist_exits_1(tmp_path: Path, missing_playlist: str) -> None:
    rows = [r for r in _valid_rows() if r["playlist"] != missing_playlist]
    csv_path = _write_csv(tmp_path / f"missing_{missing_playlist}.csv", rows)
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert f"playlist {missing_playlist}" in proc.stderr
    assert not out_path.exists()


def test_non_ascending_mmr_exits_1(tmp_path: Path) -> None:
    rows = _valid_rows()
    rows[5]["min_mmr"] = rows[4]["min_mmr"]
    csv_path = _write_csv(tmp_path / "bad_mmr.csv", rows)
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "row 7" in proc.stderr
    assert not out_path.exists()


def test_non_descending_share_exits_1(tmp_path: Path) -> None:
    rows = _valid_rows()
    rows[10]["top_share_percent"] = rows[9]["top_share_percent"]
    csv_path = _write_csv(tmp_path / "bad_share.csv", rows)
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "row 12" in proc.stderr
    assert not out_path.exists()


@pytest.mark.parametrize("bad_share", ["0", "-1.5", "100.01", "nan"])
def test_share_out_of_range_exits_1(tmp_path: Path, bad_share: str) -> None:
    rows = _valid_rows()
    rows[21]["top_share_percent"] = bad_share
    csv_path = _write_csv(tmp_path / "range_share.csv", rows)
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "row 23" in proc.stderr
    assert not out_path.exists()


def test_unknown_playlist_exits_1(tmp_path: Path) -> None:
    rows = _valid_rows()
    rows[0]["playlist"] = "28"
    csv_path = _write_csv(tmp_path / "bad_pl.csv", rows)
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "row 2" in proc.stderr
    assert not out_path.exists()


def test_unknown_tier_exits_1(tmp_path: Path) -> None:
    rows = _valid_rows()
    rows[3]["tier"] = "grand-champ-1"
    csv_path = _write_csv(tmp_path / "bad_tier.csv", rows)
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "row 5" in proc.stderr
    assert not out_path.exists()


def test_comments_and_blank_lines_are_skipped(tmp_path: Path) -> None:
    base_csv = _write_csv(tmp_path / "base.csv", _valid_rows())
    lines = base_csv.read_text(encoding="utf-8").splitlines()
    annotated = [
        "# Top comment describing official source",
        "",
        lines[0],
        *lines[1:23],
        "",
        "# Mid-file comment between playlists",
        *lines[23:45],
        "   ",
        *lines[45:],
        "# Trailing comment",
        "",
    ]
    csv_path = tmp_path / "commented.csv"
    csv_path.write_text("\n".join(annotated) + "\n", encoding="utf-8", newline="\n")
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert set(data["playlists"].keys()) == {"10", "11", "13"}
    for pl in ("10", "11", "13"):
        assert len(data["playlists"][pl]["tiers"]) == 22


def test_comments_and_blank_lines_only_exits_1(tmp_path: Path) -> None:
    csv_path = tmp_path / "only_comments.csv"
    csv_path.write_text("# comment only\n\n# second comment\n", encoding="utf-8", newline="\n")
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "empty" in proc.stderr
    assert not out_path.exists()


def test_error_row_number_accounts_for_comments_and_blanks(tmp_path: Path) -> None:
    rows = _valid_rows()
    rows[0]["playlist"] = "28"
    base_csv = _write_csv(tmp_path / "base_err.csv", rows)
    lines = base_csv.read_text(encoding="utf-8").splitlines()
    csv_path = tmp_path / "commented_err.csv"
    csv_path.write_text(
        "\n".join(["# top comment", "", *lines]) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    out_path = tmp_path / "out.json"
    proc = _run_build(csv_path, out_path)
    assert proc.returncode == 1
    assert "row 4" in proc.stderr
    assert not out_path.exists()
