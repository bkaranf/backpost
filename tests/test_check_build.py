"""The release build check (tools/build_release.py check_build, run before any pack) reads the fixed version resource,
PE CheckSum, build_info.json version, sidecar .pkg archives, and tracked start-file SHA-256 digests
(packaging/start_files.json). Uses small fake folders and real zip/CArchive files in tmp_path; no PyInstaller run."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
VER = "0.2.9007"
FIXED_VER = "0.2.7"
GOOD_META = {
    "Backpost.exe": {
        "FileVersion": FIXED_VER, "ProductVersion": FIXED_VER, "CompanyName": "Backpost",
        "ProductName": "Backpost", "FileDescription": "Backpost",
    },
    "backpost-engine.exe": {
        "FileVersion": FIXED_VER, "ProductVersion": FIXED_VER, "CompanyName": "Backpost",
        "ProductName": "Backpost", "FileDescription": "Backpost engine",
    },
}


@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))  # FEED under tmp, never the owner's data dir
    spec = importlib.util.spec_from_file_location("build_release_check_build", REPO / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_start_record(tmp_path: Path, app_bytes: bytes = b"app-exe", eng_bytes: bytes = b"eng-exe",
                       stub_bytes: bytes = b"stub-exe") -> Path:
    rec = tmp_path / "start_files.json"
    rec.write_text(json.dumps({
        "version_resource": FIXED_VER,
        "source_date_epoch": 1797811200,
        "files": {
            "Backpost.exe": hashlib.sha256(app_bytes).hexdigest(),
            "backpost-engine.exe": hashlib.sha256(eng_bytes).hexdigest(),
            "Backpost_ExecutionStub.exe": hashlib.sha256(stub_bytes).hexdigest(),
        },
    }) + "\n", encoding="utf-8")
    return rec


def exe_problems(br, tmp_path, monkeypatch, meta, checksum_ok):
    """check_build's lines about the two exes, with `meta` and `checksum_ok` (exe name: bool) as the PE reads."""
    monkeypatch.setattr(br, "_source_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_scan_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_sqlite_dll_problems", lambda onedir: [])
    monkeypatch.setattr(br, "exe_metadata", lambda path: dict(meta[Path(path).name]))
    monkeypatch.setattr(br, "pe_checksum_ok", lambda path: checksum_ok[Path(path).name])
    onedir = tmp_path / "onedir"
    onedir.mkdir(exist_ok=True)
    problems = br.check_build(onedir, VER, "")
    return [p for p in problems if p.startswith(("Backpost.exe:", "backpost-engine.exe:", "FileDescription"))]


def test_a_clean_pair_of_exes_gives_no_exe_problem(br, tmp_path, monkeypatch):
    """Positive control: fixed 0.2.7 version resource, distinct descriptions, and valid checksums."""
    ok = {"Backpost.exe": True, "backpost-engine.exe": True}
    assert exe_problems(br, tmp_path, monkeypatch, GOOD_META, ok) == []


def test_exe_version_resource_must_stay_fixed_at_record_version(br, tmp_path, monkeypatch):
    """Fixed version resource: exe FileVersion/ProductVersion must match the fixed 0.2.7 resource, not the build version."""
    bad_meta = {
        **GOOD_META,
        "Backpost.exe": {**GOOD_META["Backpost.exe"], "FileVersion": VER, "ProductVersion": VER},
    }
    ok = {"Backpost.exe": True, "backpost-engine.exe": True}
    got = exe_problems(br, tmp_path, monkeypatch, bad_meta, ok)
    assert got == [
        f"Backpost.exe: FileVersion {VER!r}, expected {FIXED_VER!r}",
        f"Backpost.exe: ProductVersion {VER!r}, expected {FIXED_VER!r}",
    ]


def test_two_exes_with_one_file_description_fail_the_build(br, tmp_path, monkeypatch):
    meta = {**GOOD_META, "backpost-engine.exe": {**GOOD_META["backpost-engine.exe"], "FileDescription": "Backpost"}}
    ok = {"Backpost.exe": True, "backpost-engine.exe": True}
    assert exe_problems(br, tmp_path, monkeypatch, meta, ok) == [
        "FileDescription not distinct per exe: {'Backpost.exe': 'Backpost', 'backpost-engine.exe': 'Backpost'}"]


@pytest.mark.parametrize("bad", ["Backpost.exe", "backpost-engine.exe"])
def test_a_zero_or_invalid_pe_checksum_fails_the_build(br, tmp_path, monkeypatch, bad):
    ok = {"Backpost.exe": True, "backpost-engine.exe": True, bad: False}
    assert exe_problems(br, tmp_path, monkeypatch, GOOD_META, ok) == [f"{bad}: PE CheckSum zero or invalid"]


def test_build_info_version_check_reads_real_version(br, tmp_path, monkeypatch):
    """Real version check: check_build verifies the real build version in build_info.json."""
    monkeypatch.setattr(br, "_source_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_scan_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_sqlite_dll_problems", lambda onedir: [])
    monkeypatch.setattr(br, "exe_metadata", lambda path: dict(GOOD_META[Path(path).name]))
    monkeypatch.setattr(br, "pe_checksum_ok", lambda path: True)
    onedir = tmp_path / "onedir"
    info_dir = onedir / "_internal" / "backpost"
    info_dir.mkdir(parents=True)

    missing = [p for p in br.check_build(onedir, VER, "") if p.startswith("build_info:")]
    assert len(missing) == 1 and "missing" in missing[0], missing

    (info_dir / "build_info.json").write_text(json.dumps({"version": FIXED_VER, "sha": "abc1234"}), encoding="utf-8")
    wrong = [p for p in br.check_build(onedir, VER, "") if p.startswith("build_info:")]
    assert wrong == [f"build_info: version {FIXED_VER!r}, expected {VER!r}"]

    (info_dir / "build_info.json").write_text(json.dumps({"version": VER, "sha": "abc1234"}), encoding="utf-8")
    assert [p for p in br.check_build(onedir, VER, "") if p.startswith("build_info:")] == []


def test_start_file_hashes_and_sidecar_pkg_enforced(br, tmp_path, monkeypatch):
    """Tracked start files: check_build refuses missing .pkg sidecars or start exe bytes differing from the record."""
    monkeypatch.setattr(br, "_source_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_scan_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_sqlite_dll_problems", lambda onedir: [])
    monkeypatch.setattr(br, "exe_metadata", lambda path: dict(GOOD_META[Path(path).name]))
    monkeypatch.setattr(br, "pe_checksum_ok", lambda path: True)
    record = _make_start_record(tmp_path)
    onedir = tmp_path / "onedir"
    onedir.mkdir()
    (onedir / "Backpost.exe").write_bytes(b"app-exe")
    (onedir / "backpost-engine.exe").write_bytes(b"eng-exe")
    (onedir / "Backpost.pkg").write_bytes(b"pkg1")
    (onedir / "backpost-engine.pkg").write_bytes(b"pkg2")

    assert [p for p in br.check_build(onedir, VER, "", start_files=record) if p.startswith("start files:")] == []

    (onedir / "Backpost.pkg").unlink()
    missing_pkg = [p for p in br.check_build(onedir, VER, "", start_files=record) if p.startswith("start files:")]
    assert missing_pkg == ["start files: Backpost.pkg missing beside Backpost.exe"]
    (onedir / "Backpost.pkg").write_bytes(b"pkg1")

    (onedir / "Backpost.exe").write_bytes(b"different-app-exe")
    mismatch = [p for p in br.check_build(onedir, VER, "", start_files=record) if p.startswith("start files:")]
    assert len(mismatch) == 1 and "Backpost.exe sha256" in mismatch[0] and "differs from tracked" in mismatch[0]


def test_package_start_file_problems_refuses_altered_stub_or_exe(br, tmp_path):
    """Tracked start files: pack verification refuses any nupkg or Portable.zip whose start files differ from record."""
    record = _make_start_record(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    nupkg = out / f"BackpostApp-{VER}-full.nupkg"
    portable = out / "BackpostApp-win-Portable.zip"

    def write_archives(app_b=b"app-exe", eng_b=b"eng-exe", stub_b=b"stub-exe"):
        with zipfile.ZipFile(nupkg, "w") as zf:
            zf.writestr("lib/app/Backpost.exe", app_b)
            zf.writestr("lib/app/backpost-engine.exe", eng_b)
            zf.writestr("lib/app/Backpost_ExecutionStub.exe", stub_b)
        with zipfile.ZipFile(portable, "w") as zf:
            zf.writestr("Backpost.exe", stub_b)
            zf.writestr("current/Backpost.exe", app_b)
            zf.writestr("current/backpost-engine.exe", eng_b)

    write_archives()
    assert br.package_start_file_problems(out, VER, start_files=record) == []

    for kw, label in (({"stub_b": b"new-stub"}, "Backpost_ExecutionStub.exe"),
                      ({"app_b": b"new-app"}, "Backpost.exe"),
                      ({"eng_b": b"new-eng"}, "backpost-engine.exe")):
        write_archives(**kw)
        probs = br.package_start_file_problems(out, VER, start_files=record)
        assert len(probs) == 2 and all("differs from tracked" in line for line in probs), (kw, probs)
        assert any(nupkg.name in line and label in line for line in probs), probs
        assert any(portable.name in line for line in probs), probs


def test_pack_refuses_altered_start_file_before_writing_sha256sums(br, tmp_path, monkeypatch):
    """pack() refuses an altered start file and stops before writing SHA256SUMS.txt."""
    record = _make_start_record(tmp_path)
    monkeypatch.setattr(br, "vpk_exe", lambda: "vpk")
    monkeypatch.setattr(br, "WEBSITE_SRC", tmp_path / "no-web")

    def make_runner(target: Path, stub_bytes: bytes):
        def fake_run(cmd, cwd=None, check=True):
            (target / br.SETUP_EXE).write_bytes(b"setup-bytes")
            with zipfile.ZipFile(target / f"BackpostApp-{VER}-full.nupkg", "w") as zf:
                zf.writestr("lib/app/Backpost.exe", b"app-exe")
                zf.writestr("lib/app/backpost-engine.exe", b"eng-exe")
                zf.writestr("lib/app/Backpost_ExecutionStub.exe", stub_bytes)
            with zipfile.ZipFile(target / "BackpostApp-win-Portable.zip", "w") as zf:
                zf.writestr("Backpost.exe", stub_bytes)
                zf.writestr("current/Backpost.exe", b"app-exe")
                zf.writestr("current/backpost-engine.exe", b"eng-exe")
        return fake_run

    out_bad = tmp_path / "out-bad"
    with pytest.raises(SystemExit, match="differs from tracked"):
        br.pack(VER, out_bad, run=make_runner(out_bad, b"altered-stub"), start_files=record)
    assert not (out_bad / br.SHA256SUMS).exists()

    out_ok = tmp_path / "out-ok"
    setup = br.pack(VER, out_ok, run=make_runner(out_ok, b"stub-exe"), start_files=record)
    assert setup == out_ok / br.SETUP_EXE
    assert (out_ok / br.SHA256SUMS).is_file()


def test_spec_requires_append_pkg_false(br, tmp_path, monkeypatch):
    """Sidecar archive spec: check_build requires append_pkg=False on both EXE() calls in backpost.spec."""
    monkeypatch.setattr(br, "_source_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_scan_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_sqlite_dll_problems", lambda onedir: [])
    monkeypatch.setattr(br, "exe_metadata", lambda path: dict(GOOD_META[Path(path).name]))
    monkeypatch.setattr(br, "pe_checksum_ok", lambda path: True)
    onedir = tmp_path / "onedir"
    onedir.mkdir()
    spec_real = (REPO / "packaging" / "backpost.spec").read_text(encoding="utf-8")
    assert [p for p in br.check_build(onedir, VER, spec_real) if p.startswith("spec:")] == []
    spec_bad = spec_real.replace("append_pkg=False", "append_pkg=True")
    bad = [p for p in br.check_build(onedir, VER, spec_bad) if p.startswith("spec:")]
    assert bad == [
        "spec: EXE() call 1 lacks append_pkg=False",
        "spec: EXE() call 2 lacks append_pkg=False",
    ]


def test_sqlite_dll_problems_rejects_missing_duplicate_swapped_and_wrong_frozen_runtime(br, tmp_path):
    host = tmp_path / "host-sqlite3.dll"
    host.write_bytes(b"real-sqlite-3.53.4-bytes")
    onedir = tmp_path / "onedir"
    internal = onedir / "_internal"
    internal.mkdir(parents=True)
    good_probe = lambda _d: {"python": "3.15.3", "arch": "AMD64", "bits": "64",
                             "sqlite": "3.53.4", "sqlite_module": "3.53.4"}

    assert br._sqlite_dll_problems(onedir, host_dll=host, expected_sqlite="3.53.4", probe_frozen=good_probe) == [
        "sqlite3: sqlite3.dll missing in the build"]

    packed = internal / "sqlite3.dll"
    packed.write_bytes(b"old-sqlite-3.49.1-bytes")
    swapped = br._sqlite_dll_problems(onedir, host_dll=host, expected_sqlite="3.53.4", probe_frozen=good_probe)
    assert len(swapped) == 1 and "differs from build Python sqlite3.dll" in swapped[0], swapped

    packed.write_bytes(b"real-sqlite-3.53.4-bytes")
    dup = internal / "extra" / "sqlite3.dll"
    dup.parent.mkdir()
    dup.write_bytes(b"real-sqlite-3.53.4-bytes")
    ambiguous = br._sqlite_dll_problems(onedir, host_dll=host, expected_sqlite="3.53.4", probe_frozen=good_probe)
    assert len(ambiguous) == 1 and "multiple sqlite3.dll files" in ambiguous[0], ambiguous
    dup.unlink()

    bad_probe = lambda _d: {"python": "3.15.3", "arch": "AMD64", "bits": "64",
                            "sqlite": "3.49.1", "sqlite_module": "3.49.1"}
    old_loaded = br._sqlite_dll_problems(onedir, host_dll=host, expected_sqlite="3.53.4", probe_frozen=bad_probe)
    assert len(old_loaded) == 1 and "faulty or unreadable SQLite '3.49.1'" in old_loaded[0], old_loaded

    assert br._sqlite_dll_problems(onedir, host_dll=host, expected_sqlite="3.53.4", probe_frozen=good_probe) == []


def test_check_build_returns_sqlite_dll_problems(br, tmp_path, monkeypatch):
    monkeypatch.setattr(br, "_source_problems", lambda onedir: [])
    monkeypatch.setattr(br, "_scan_problems", lambda onedir: [])
    monkeypatch.setattr(br, "exe_metadata", lambda path: dict(GOOD_META[Path(path).name]))
    monkeypatch.setattr(br, "pe_checksum_ok", lambda path: True)
    onedir = tmp_path / "onedir"
    onedir.mkdir()
    problems = br.check_build(onedir, VER, "")
    assert "sqlite3: sqlite3.dll missing in the build" in problems, problems
