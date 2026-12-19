"""Package files for the release tool's tests: a zip that holds the build's backpost/build_info.json
(tools/build_release.py write_build_info) at the path a real package carries it. build_release.package_build_info
reads it; promote, github_stage, ship and install refuse a download that holds another build or none."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

# The member paths in the packages of a task build (staging read 2026-12-18): Setup.exe and the full nupkg carry the
# app under lib/app/, the Portable.zip under current/.
SETUP_MEMBER = "lib/app/_internal/backpost/build_info.json"
PORTABLE_MEMBER = "current/_internal/backpost/build_info.json"
SHA = "16448a5da"  # a short commit id, as git rev-parse --short gives it in write_build_info


def package_bytes(version: str, *, sha: str | None = SHA, member: str = SETUP_MEMBER, payload: bytes = b"") -> bytes:
    """The bytes of a package zip that holds the build_info.json of `version` built from `sha` (None: a record
    without the sha). A fixed entry date gives the same bytes on each call. `payload` gives packages of one build
    other bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        record = {"version": version, "pyinstaller": "6.0"} | ({} if sha is None else {"sha": sha})
        zf.writestr(zipfile.ZipInfo(member, date_time=(2026, 1, 1, 0, 0, 0)), json.dumps(record))
        if payload:
            zf.writestr(zipfile.ZipInfo("payload.bin", date_time=(2026, 1, 1, 0, 0, 0)), payload)
    return buf.getvalue()


def package(path, version: str, *, sha: str | None = SHA, member: str = SETUP_MEMBER, payload: bytes = b"") -> Path:
    """Write package_bytes at `path`. Returns the path."""
    path = Path(path)
    path.write_bytes(package_bytes(version, sha=sha, member=member, payload=payload))
    return path


def downloads(folder, pack_id: str, version: str, *, sha: str | None = SHA) -> tuple[Path, Path]:
    """Write the Setup.exe and the Portable.zip of one build into `folder`, as `pack` names them. Returns both."""
    folder = Path(folder)
    return (package(folder / f"{pack_id}-win-Setup.exe", version, sha=sha),
            package(folder / f"{pack_id}-win-Portable.zip", version, sha=sha, member=PORTABLE_MEMBER))
