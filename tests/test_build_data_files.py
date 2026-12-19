"""The built app holds the data files the code opens and no dev part (tools/build_release.py check_build:
code_data_files, _data_problems, _dev_part_problems; packaging/backpost.spec packs the data files).
Fake onedir folders in tmp_path; no build, no PyInstaller run."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))  # FEED under tmp, never the owner's data dir
    spec = importlib.util.spec_from_file_location("build_release_data_files", REPO / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _internal(br, root: Path, extra: dict[str, bytes] = {}) -> Path:
    internal = root / "_internal"
    for rel, data in {**{rel: b"{}" for rel in br.RUNTIME_JSON}, "backpost/build_info.json": b"{}",
                      "backpost/app.py": b"", "THIRD_PARTY_NOTICES.md": b"notices", **extra}.items():
        (internal / rel).parent.mkdir(parents=True, exist_ok=True)
        (internal / rel).write_bytes(data)
    return internal


def test_the_build_packs_every_data_file_the_code_opens_the_rank_table_too(br):
    opened = br.code_data_files()
    assert "backpost/rank_distribution.json" in opened  # the Rank card's table (backpost/rank_percentile.py)
    assert set(opened) == set(br.RUNTIME_JSON)
    assert all((REPO / rel).is_file() for rel in opened), opened
    spec = (REPO / "packaging" / "backpost.spec").read_text(encoding="utf-8")
    packed = set(re.findall(r'PKG / "([^"/]+\.json)"\), "backpost"\)', spec))
    assert {f"backpost/{name}" for name in packed} == set(opened)


def test_a_full_data_set_passes_and_an_extra_or_unlisted_file_fails(br, tmp_path):
    internal = _internal(br, tmp_path / "a")
    assert br._data_problems(internal) == []
    internal = _internal(br, tmp_path / "a_bad_pyd", {
        "backpost/db.cp312-win_amd64.pyd": b"MZ",
        "backpost/stray_extra.cp312-win_amd64.pyd": b"MZ",
        "backpost/app.cp312-win_amd64.pyd": b"MZ",
        "backpost/db.cp311-win_amd64.pyd": b"MZ",
        "backpost/replay.cp312-win_amd64.PYD": b"MZ",
        "backpost/db.c": b"/* c */",
        "backpost/db.pdb": b"pdb",
    })
    probs = br._data_problems(internal)
    for bad in (
        "backpost/db.cp312-win_amd64.pyd",
        "backpost/stray_extra.cp312-win_amd64.pyd",
        "backpost/app.cp312-win_amd64.pyd",
        "backpost/db.cp311-win_amd64.pyd",
        "backpost/replay.cp312-win_amd64.PYD",
        "backpost/db.c",
        "backpost/db.pdb",
    ):
        assert f"data: {bad} is packed, no code opens it" in probs, (bad, probs)
    internal = _internal(br, tmp_path / "b", {"backpost/rank_medians.json": b"{}"})
    assert br._data_problems(internal) == ["data: backpost/rank_medians.json is packed, no code opens it"]
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text('X = Path(__file__).with_name("new_table.json")\n', encoding="utf-8")
    problems = br._data_problems(_internal(br, tmp_path / "c"), pkg)
    assert "data: the code opens backpost/new_table.json, RUNTIME_JSON does not list it" in problems
    assert "data: RUNTIME_JSON lists backpost/rank_distribution.json, no code opens it" in problems
    # a data file the code opens another way (no with_name) still fails: it sits next to the modules, unlisted
    (pkg / "b.py").write_text('Y = Path(__file__).parent / "other.json"\n', encoding="utf-8")
    (pkg / "other.json").write_text("{}", encoding="utf-8")
    problems = br._data_problems(_internal(br, tmp_path / "d"), pkg)
    assert "data: backpost/other.json sits next to the modules, RUNTIME_JSON does not list it" in problems
    (pkg / "tables").mkdir()
    (pkg / "static").mkdir()
    (pkg / "rank_medians.json").write_text("{}", encoding="utf-8")  # a dev file, never packed
    problems = br._data_problems(_internal(br, tmp_path / "e"), pkg)
    assert "data: backpost/tables/ sits next to the modules, the build check knows no such folder" in problems
    assert not [p for p in problems if "static" in p or "rank_medians" in p], problems

def test_a_clean_app_passes_the_dev_part_check(br, tmp_path):
    _internal(br, tmp_path)
    (tmp_path / "Backpost.exe").write_bytes(b"MZ")
    assert br._dev_part_problems(tmp_path) == []


@pytest.mark.parametrize("rel, line", [
    ("_internal/tests/test_x.py", "built app: _internal/tests/ is a dev folder"),
    ("_internal/backpost/tools/x.py", "built app: _internal/backpost/tools/ is a dev folder"),
    ("_internal/Docs/a.txt", "built app: _internal/Docs/ is a dev folder"),
    ("_internal/ui/.CoDeX/x.json", "built app: _internal/ui/.CoDeX/ is a dev folder"),
    ("_internal/backpost/notes.md", "built app: _internal/backpost/notes.md is a .md file (only the notices ship)"),
    ("_internal/x/THIRD_PARTY_NOTICES.md",
     "built app: _internal/x/THIRD_PARTY_NOTICES.md is a .md file (only the notices ship)"),
])
def test_a_dev_folder_or_another_md_file_in_the_app_fails(br, tmp_path, rel, line):
    _internal(br, tmp_path)
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_bytes(b"x")
    assert br._dev_part_problems(tmp_path) == [line]
