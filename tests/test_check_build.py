"""The release build check (tools/build_release.py check_build, run before any pack) reads the version resource and
the PE header of each exe: each exe needs a FileDescription of its own (FILE_DESCRIPTIONS) and a valid, non-zero PE
CheckSum. A stand-in reads the PE files; the onedir is an empty tmp folder, so no build and no PyInstaller run."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
VER = "0.2.1"
GOOD_META = {"Backpost.exe": {"FileVersion": VER, "ProductVersion": VER, "CompanyName": "Backpost",
                              "ProductName": "Backpost", "FileDescription": "Backpost"},
             "backpost-engine.exe": {"FileVersion": VER, "ProductVersion": VER, "CompanyName": "Backpost",
                                     "ProductName": "Backpost", "FileDescription": "Backpost engine"}}


@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))  # FEED under tmp, never the owner's data dir
    spec = importlib.util.spec_from_file_location("build_release_check_build", REPO / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def exe_problems(br, tmp_path, monkeypatch, meta, checksum_ok):
    """check_build's lines about the two exes, with `meta` and `checksum_ok` (exe name: bool) as the PE reads. The
    empty onedir also fails the spec, bundle and data checks; those lines do not name an exe and are left out."""
    # The source and scan checks open the exes with PyInstaller, which the documented test setup does not install.
    monkeypatch.setattr(br, "_source_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_scan_problems", lambda onedir: [])
    monkeypatch.setattr(br, "exe_metadata", lambda path: dict(meta[Path(path).name]))
    monkeypatch.setattr(br, "pe_checksum_ok", lambda path: checksum_ok[Path(path).name])
    onedir = tmp_path / "onedir"
    onedir.mkdir(exist_ok=True)
    problems = br.check_build(onedir, VER, "")
    return [p for p in problems if p.startswith(("Backpost.exe:", "backpost-engine.exe:", "FileDescription"))]


def test_a_clean_pair_of_exes_gives_no_exe_problem(br, tmp_path, monkeypatch):
    """The positive control: distinct descriptions and valid checksums."""
    ok = {"Backpost.exe": True, "backpost-engine.exe": True}
    assert exe_problems(br, tmp_path, monkeypatch, GOOD_META, ok) == []


def test_two_exes_with_one_file_description_fail_the_build(br, tmp_path, monkeypatch):
    meta = {**GOOD_META, "backpost-engine.exe": {**GOOD_META["backpost-engine.exe"], "FileDescription": "Backpost"}}
    ok = {"Backpost.exe": True, "backpost-engine.exe": True}
    assert exe_problems(br, tmp_path, monkeypatch, meta, ok) == [
        "FileDescription not distinct per exe: {'Backpost.exe': 'Backpost', 'backpost-engine.exe': 'Backpost'}"]


@pytest.mark.parametrize("bad", ["Backpost.exe", "backpost-engine.exe"])
def test_a_zero_or_invalid_pe_checksum_fails_the_build(br, tmp_path, monkeypatch, bad):
    ok = {"Backpost.exe": True, "backpost-engine.exe": True, bad: False}
    assert exe_problems(br, tmp_path, monkeypatch, GOOD_META, ok) == [f"{bad}: PE CheckSum zero or invalid"]
