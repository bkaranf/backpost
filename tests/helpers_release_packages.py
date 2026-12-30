"""Package files for the release tool's tests: a zip that holds the build's backpost/build_info.json
(tools/build_release.py write_build_info) at the path a real package carries it. build_release.package_build_info
reads it; promote, github_stage, ship and install refuse a download that holds another build or none. indexes()
writes the update indexes beside the packages. describe() gives a staging the documents and the filled page that
github_stage asks for, and tagged() the release tag that all three ask for."""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import zipfile
from pathlib import Path

# The member paths in the packages of a task build (staging read 2026-12-18): Setup.exe and the full nupkg carry the
# app under lib/app/, the Portable.zip under current/.
SETUP_MEMBER = "lib/app/_internal/backpost/build_info.json"
PORTABLE_MEMBER = "current/_internal/backpost/build_info.json"
SHA = "16448a5da"  # a short commit id, as git rev-parse --short gives it in write_build_info
START_FILE_BYTES = {
    "Backpost.exe": b"fake-backpost-exe",
    "backpost-engine.exe": b"fake-engine-exe",
    "Backpost_ExecutionStub.exe": b"fake-stub-exe",
}
START_FILE_HASHES = {k: hashlib.sha256(v).hexdigest() for k, v in START_FILE_BYTES.items()}


def package_bytes(version: str, *, sha: str | None = SHA, member: str = SETUP_MEMBER, payload: bytes = b"",
                  start_files: dict[str, bytes] | None = None) -> bytes:
    """The bytes of a package zip that holds the build_info.json of `version` built from `sha` (None: a record
    without the sha) and the three start files. A fixed entry date gives the same bytes on each call. `payload`
    gives packages of one build other bytes."""
    sf = START_FILE_BYTES if start_files is None else start_files
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        record = {"version": version, "pyinstaller": "6.0"} | ({} if sha is None else {"sha": sha})
        zf.writestr(zipfile.ZipInfo(member, date_time=(2026, 1, 1, 0, 0, 0)), json.dumps(record))
        if member == PORTABLE_MEMBER:
            entries = {
                "Backpost.exe": sf["Backpost_ExecutionStub.exe"],
                "current/Backpost.exe": sf["Backpost.exe"],
                "current/backpost-engine.exe": sf["backpost-engine.exe"],
            }
        else:
            entries = {
                "lib/app/Backpost.exe": sf["Backpost.exe"],
                "lib/app/backpost-engine.exe": sf["backpost-engine.exe"],
                "lib/app/Backpost_ExecutionStub.exe": sf["Backpost_ExecutionStub.exe"],
            }
        for name, data in entries.items():
            zf.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), data)
        if payload:
            zf.writestr(zipfile.ZipInfo("payload.bin", date_time=(2026, 1, 1, 0, 0, 0)), payload)
    return buf.getvalue()


def package(path, version: str, *, sha: str | None = SHA, member: str = SETUP_MEMBER, payload: bytes = b"",
            start_files: dict[str, bytes] | None = None) -> Path:
    """Write package_bytes at `path`. Returns the path."""
    path = Path(path)
    path.write_bytes(package_bytes(version, sha=sha, member=member, payload=payload, start_files=start_files))
    return path


def downloads(folder, pack_id: str, version: str, *, sha: str | None = SHA,
              start_files: dict[str, bytes] | None = None) -> tuple[Path, Path]:
    """Write the Setup.exe and the Portable.zip of one build into `folder`, as `pack` names them. Returns both."""
    folder = Path(folder)
    return (package(folder / f"{pack_id}-win-Setup.exe", version, sha=sha, start_files=start_files),
            package(folder / f"{pack_id}-win-Portable.zip", version, sha=sha, member=PORTABLE_MEMBER,
                    start_files=start_files))


def _in_temp(path: Path) -> bool:
    resolved = Path(path).resolve()
    if resolved.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        return True
    return any(part.lower() in ("temp", "tmp") for part in resolved.parts)


def watched(br, *, files: dict[str, str] | None = None, duration_seconds: float = 90000.0,
            post_setup_seconds: float = 600.0, startup_enabled: bool = True, clean: bool = True,
            started_at: str = "2026-12-27T00:00:00+00:00",
            last_checked_at: str = "2026-12-28T01:00:00+00:00",
            path: Path | None = None, sync_tracked: bool = True) -> Path:
    """Write a watched start-files JSON record at `path` (default: br.watched_start_files_path()). Refuses any path
    outside the system temporary folder so tests never write into a real data directory. When `sync_tracked` is True,
    also points `br.START_FILES_RECORD` at a test start_files.json matching START_FILE_HASHES."""
    dest = br.watched_start_files_path(path)
    if not _in_temp(dest):
        raise ValueError(f"refuse writing test watch record outside temp folder: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "version": "0.2.9007",
        "started_at": started_at,
        "last_checked_at": last_checked_at,
        "duration_seconds": duration_seconds,
        "post_setup_seconds": post_setup_seconds,
        "startup_enabled": startup_enabled,
        "clean": clean,
        "files": dict(START_FILE_HASHES if files is None else files),
    }
    dest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if sync_tracked and hasattr(br, "START_FILES_RECORD"):
        tracked_path = dest.parent / "test-start-files.json"
        tracked_record = {
            "version_resource": "0.2.7",
            "source_date_epoch": 1797811200,
            "files": dict(START_FILE_HASHES),
        }
        tracked_path.write_text(json.dumps(tracked_record, indent=2) + "\n", encoding="utf-8")
        br.START_FILES_RECORD = tracked_path
    return dest


def indexes(folder, *names: str) -> None:
    """Write the three update indexes of `folder` for its packages `names`, newest first, in the layout that vpk
    writes: releases.win.json lists each package, RELEASES (a BOM, no last newline) the full ones, assets.win.json
    those of the newest version."""
    folder = Path(folder)
    assets = [{"PackageId": n.split("-")[0], "Version": n.split("-")[1],
               "Type": "Full" if n.endswith("-full.nupkg") else "Delta", "FileName": n,
               "SHA1": hashlib.sha1((folder / n).read_bytes()).hexdigest().upper(),
               "SHA256": hashlib.sha256((folder / n).read_bytes()).hexdigest().upper(),
               "Size": (folder / n).stat().st_size} for n in names]
    newest = [{"RelativeFileName": a["FileName"], "Type": a["Type"]} for a in assets
              if a["Version"] == assets[0]["Version"]]
    legacy = "\n".join(f"{a['SHA1']} {a['FileName']} {a['Size']}" for a in reversed(assets) if a["Type"] == "Full")
    (folder / "releases.win.json").write_bytes(json.dumps({"Assets": assets}, separators=(",", ":")).encode("utf-8"))
    (folder / "assets.win.json").write_bytes(json.dumps(newest, separators=(",", ":")).encode("utf-8"))
    (folder / "RELEASES").write_bytes(b"\xef\xbb\xbf" + legacy.encode("utf-8"))


def tagged(br, sha: str = SHA) -> None:
    """Let `br` see each release tag, and the checkout, on the commit `sha`, and each short id as one commit: no
    repository holds the commit that the packages here name. Also writes a matching 24-hour watched start-files
    record when `br.DATA_DIR` lies inside the system temporary folder."""
    br.commit_of = lambda rev, root=None: (rev if set(rev) <= set("0123456789abcdef") else sha).ljust(40, "0")
    if hasattr(br, "watched_start_files_path") and _in_temp(br.DATA_DIR):
        watched(br)


def release_docs(version: str) -> dict[str, bytes]:
    """The three documents of a commit that describe `version`, as short as release_docs_problems accepts. The page
    holds the spots that a release build fills (tools/website_fill.py)."""
    series = ".".join(version.split(".")[:2])
    docs = {
        "CHANGELOG.md": f"# Changelog\n\n## [{version}] - 2026-12-22\n\n### Added\n\n- One new thing.\n",
        "README.md": f"# Backpost\n\n<a href=\"#whats-new-in-{series.replace('.', '')}\">What's new</a>\n\n"
                     f"## What's new in {series}\n",
        "website/index.html": '<main><a data-release="url" href="#">Download</a>\n'
                              '<b data-release="version">Version 0.1.0</b>\n'
                              f'<code data-release="sha256">{"0" * 64}</code>\n'
                              f"<h2>New in {series}</h2></main>\n",
    }
    return {name: text.encode("utf-8") for name, text in docs.items()}


def fill_page(br, staging, version: str, url: str | None = None) -> Path:
    """Fill the page of release_docs(version) into `staging` with the hash of its Setup, by the call `pack` uses.
    `url` is a custom download link. Returns the filled page."""
    staging = Path(staging)
    source = staging.parent / f"{staging.name}-page"
    source.mkdir()
    (source / "index.html").write_bytes(release_docs(version)["website/index.html"])
    setup_sha = hashlib.sha256((staging / br.SETUP_EXE).read_bytes()).hexdigest()
    return Path(br.fill_website(source, staging / br.WEBSITE_DIR, version=version, sha256=setup_sha,
                                url=url)) / "index.html"


def describe(br, staging, version: str, url: str | None = None) -> None:
    """fill_page and tagged, and let `br` read release_docs(version) as the documents of the packaged commit."""
    fill_page(br, staging, version, url)
    tagged(br)
    docs = release_docs(version)
    br.committed_file = lambda commit, name, root=None: docs[name]
