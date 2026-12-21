"""Build a Backpost release: PyInstaller onedir dist\\Backpost\\
(Backpost.exe + backpost-engine.exe) from packaging/backpost.spec, then a Velopack per-user package in the local
feed <data_dir>\\releases. Version 0.1.<git rev-list --count HEAD>, so each build is newer; when a
v0.x.y tag is reachable from HEAD (a public repo) the version is the tag at HEAD instead (version()). The build
ships build_info.json {version, sha, pyinstaller} and the React bundle backpost/static/ui, built here
before PyInstaller (`npm ci` when needed, typecheck, build in ui/; needs Node and npm on PATH); both EXEs carry a Windows version resource
and the onedir is checked (version, names, PE checksum, spec flags) before any pack. After a pack the feed
keeps only the newest 3 full packages. Toolchain pins: requirements-build.txt.

    python tools/build_release.py [--version 0.1.N] [--no-pack] [--output-dir DIR] [--install]
    python tools/build_release.py --install-only [SETUP] [--version 0.1.N]
    python tools/build_release.py --promote STAGING [--output-dir DIR]              (tested staging build -> feed)
    python tools/build_release.py --backup-owner-db DEST --release N    (dated copy of the live database)
    python tools/build_release.py --ship N [--staging DIR] [--backup-dir DIR]   (steps 3a to 5 in one)

Prints the Setup path, the onedir size in MB and the build time. No signing.
A build refuses a dirty tree: uncommitted or untracked changes exit 2 before any build step;
--promote and --install-only build nothing and stay allowed.
Band data age: next, a build that makes a package refuses (exit 2, no override) a backpost/site_baseline.json
whose built_at is older than 60 days, missing, unparseable or more than a day ahead (rank_medians.json pulled_at the
same while it is in the tree); 30 days on it warns, and the line also prints replay_dates.to. A --no-pack build prints
the line and goes on (nothing ships).
--promote, --install, --install-only and --ship refuse (exit 3) unless the three release checks pass on this checkout
(release_checks: the fast tests, the ui typecheck and the ui build); --ship runs them after its first Rocket League
check. Each of these commands runs the fast tests again: no saved result stands in for them. The fast tests here
drop PYTEST_ADDOPTS and PYTEST_PLUGINS, so they are the whole fast tier.
A task build (version <major>.<minor>.9000 or more, TASK_PATCH_MIN) never ships: --promote, --install, --install-only,
--ship and --github-stage refuse it, also as one package among release packages of a folder, and --install-only
refuses a Setup whose package holds a task build or another version than the expected one, or no usable
build_info.json. --promote, --ship and --github-stage refuse a folder with a full package that holds no usable
build_info.json or another version than its name, with two full packages of one version, or whose Setup or
Portable.zip holds another build than its newest full package (downloads_refusal). A task build packs only into a
folder of its own inside the replica root (task_output_refusal), never the feed or the shared staging.
--github-stage stages Portable.zip with the packages and Setup, writes release-notes.md (the CHANGELOG section of the
version, else its [Unreleased] section, and the SHA256 of each file it uploads as staged) and refuses while the feed
address is a placeholder."""
from __future__ import annotations

import argparse
import ctypes
import importlib.metadata
import json
import marshal
import re
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import types
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "packaging" / "backpost.spec"
DIST = ROOT / "dist"
ONEDIR = DIST / "Backpost"
ICON = ROOT / "backpost" / "static" / "app" / "icons" / "backpost.ico"
UI_DIR = ROOT / "ui"  # the React project; its build output backpost/static/ui is git-ignored, never committed
UI_BUNDLE = ("app.js", "app.css", "overlay.js", "overlay.css")  # the overlay page loads its bundle itself
UI_BASE_ENTRY, UI_BASE_CSS = "base-entry.ts", "base.css"  # the shared stylesheets, shipped once
UI_CHART_ENTRY, UI_CHART_JS = "chart-entry.ts", "chart.js"  # the chart engine: app.js loads it when a chart first shows


def ui_bundle_names(root: Path = ROOT) -> tuple[str, ...]:
    """The bundle files a build of `root` must hold in backpost/static/ui: UI_BUNDLE, plus base.css when the tree's
    ui/src has base-entry.ts and chart.js when it has chart-entry.ts (each a layout; a tree without the entry has no
    such file, and no layout fails)."""
    src = Path(root) / "ui" / "src"
    return UI_BUNDLE + tuple(name for entry, name in ((UI_BASE_ENTRY, UI_BASE_CSS), (UI_CHART_ENTRY, UI_CHART_JS))
                             if (src / entry).is_file())


# The surfaces show each stat beside the rank-band median of the shipped band
# data; an old file gives the user wrong reference values with no sign of it. One limit, 60 days, no
# override; from 30 days a warning line. (relative path, date key, must exist, the refresh tool). rank_medians.json
# no longer ships: it is checked only while it is in the tree.
BAND_MAX_DAYS, BAND_WARN_DAYS, BAND_SKEW_DAYS = 60, 30, 1
BAND_FILES = (("backpost/site_baseline.json", "built_at", True, "tools/band_weekly.py ship"),
              ("backpost/rank_medians.json", "pulled_at", False, "tools/medians_pull.py export"))


def _days(n: int) -> str:
    return f"{n} day{'' if n == 1 else 's'}"


def _newest_replay_date(data: dict) -> str | None:
    """Return replay_dates.to as a single-line string when present and non-empty, else None."""
    rd = data.get("replay_dates")
    if not isinstance(rd, dict):
        return None
    raw = rd.get("to")
    if not isinstance(raw, str):
        return None
    clean = " ".join(raw.strip().split())
    return clean[:40] if clean else None


def baseline_age(path, key: str, now: datetime, *, label: str | None = None,
                 fix: str = "tools/band_weekly.py ship") -> tuple[str, str]:
    """("ok" | "warn" | "refuse", one line) for the date `key` (ISO 8601; no offset reads as UTC) of the JSON
    object in `path` at `now`. Refused: a missing or unreadable file, no date or one that does not parse (a date is
    never guessed), a date more than BAND_SKEW_DAYS after `now`, an age over BAND_MAX_DAYS whole days. Warn: an age
    of BAND_WARN_DAYS whole days or more. For site_baseline.json (built_at), the line also prints replay_dates.to
    without changing the 60-day built_at refuse rule. Reads the file only."""
    path = Path(path)
    name = label or path.name

    def refuse(why: str) -> tuple[str, str]:
        return "refuse", (f"band data: refused: {name} {why}; fix: refresh the band data ({fix}) and commit the "
                          f"new file").replace("\n", " ")

    if not path.is_file():
        return refuse("missing")
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except OSError as exc:
        return refuse(f"unreadable ({exc})")
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return refuse("is not JSON")
    if not isinstance(data, dict):
        return refuse("is not a JSON object")
    raw = data.get(key)
    if raw is None or raw == "":
        return refuse(f"has no {key} date")
    if not isinstance(raw, str):
        return refuse(f"{key} {raw!r} is not a date")
    try:
        at = datetime.fromisoformat(raw.strip())
    except ValueError:
        return refuse(f"{key} {raw[:40]!r} is not a date")
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    day = at.astimezone(timezone.utc).date().isoformat()
    newest_replay = _newest_replay_date(data)
    if newest_replay is not None:
        replay_semi = f"; newest replay {newest_replay}"
        replay_paren = f" (newest replay {newest_replay})"
    elif key == "built_at":
        replay_semi = "; newest replay unknown"
        replay_paren = " (newest replay unknown)"
    else:
        replay_semi = ""
        replay_paren = ""
    if at - now > timedelta(days=BAND_SKEW_DAYS):
        return refuse(f"{key} {day} is {_days((at - now).days)} in the future (the clock or the file is wrong)"
                      f"{replay_paren}")
    days = max((now - at).days, 0)
    if days > BAND_MAX_DAYS:
        return refuse(f"{key} {day} is {_days(days)} old (limit {BAND_MAX_DAYS}{replay_semi})")
    if days >= BAND_WARN_DAYS:
        return "warn", (f"band data: WARNING {name} {key} {day} is {_days(days)} old{replay_paren}; a release is "
                        f"refused after {BAND_MAX_DAYS} days: refresh the band data ({fix})")
    return "ok", f"band data: ok {name} {key} {day} ({_days(days)} old{replay_semi})"


def band_data_check(root=None, now: datetime | None = None) -> tuple[list[str], list[str]]:
    """(refusal lines, other lines) of baseline_age for each BAND_FILES entry under `root` (default ROOT) at
    `now` (default the UTC clock). An entry that need not exist (rank_medians.json) is checked only while it is
    in the tree."""
    root = Path(root) if root is not None else ROOT
    now = now or datetime.now(timezone.utc)
    refused, lines = [], []
    for rel, key, required, fix in BAND_FILES:
        path = root / rel
        if not required and not os.path.lexists(path):
            lines.append(f"band data: {rel} not in the tree (no release ships it): not checked")
            continue
        verdict, line = baseline_age(path, key, now, label=rel, fix=fix)
        (refused if verdict == "refuse" else lines).append(line)
    return refused, lines


def data_dir() -> Path:
    """BACKPOST_DATA_DIR, else data_dir from config.yaml in the owner's data root (settings.json's
    folder, or the folder of a settings.json.bak that parses when settings.json does not, else this tool's checkout
    ROOT), else Config's default for ROOT. A dev tool that builds from another tree passes the owner's folder in
    BACKPOST_DATA_DIR (tools/replica.py build). It runs at import, also when tools/replica.py loads this tool, so it
    writes nothing: settings.json stays as it is (frozen.real_data_root_readonly)."""
    if os.environ.get("BACKPOST_DATA_DIR"):
        return Path(os.environ["BACKPOST_DATA_DIR"])
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backpost import config, frozen
    return Path(config.data_dir_at(frozen.real_data_root_readonly(ROOT)) or frozen.default_root(ROOT))


DATA_DIR = data_dir()
FEED = DATA_DIR / "releases"
# {version, sha} written before PyInstaller; packaging/backpost.spec ships it as backpost/build_info.json
BUILD_INFO_DIR = ROOT / "build" / "build_info"
FEED_KEEP = 3  # full packages kept in the feed (vpk 1.2.161 pack has no retention option)
# The app id: the install folder %LOCALAPPDATA%\BackpostApp, the Uninstall key and the feed names
# (backpost/brand.py INSTALL_FOLDER). Velopack names its shortcuts and the Uninstall DisplayName after the title.
PACK_ID, PACK_TITLE, PACK_AUTHORS, MAIN_EXE = "BackpostApp", "Backpost", "Backpost", "Backpost.exe"
SETUP_EXE = f"{PACK_ID}-win-Setup.exe"
EXES = ("Backpost.exe", "backpost-engine.exe")
# Must not be in the onedir or its PYZ archive: torch, RocketSim and the deleted sim / training modules
# (backpost ships as bytecode in the PYZ, so _source_problems checks FORBIDDEN_MODULES stems there too).
FORBIDDEN_PARTS = ("torch", "torchvision", "torchaudio", "rocketsim")
FORBIDDEN_MODULES = ("selfplay.py", "selfplay_dashboard.py", "selfplay_dashboard.html", "sim.py", "nexto.py",
                     "codex.py", "astra.py")
FORBIDDEN_MODULE_STEMS = tuple(sorted({Path(name).stem.lower() for name in FORBIDDEN_MODULES}))
# One list with _OWNER_ONLY in packaging/backpost.spec and the `!backpost/...` lines of tools/public_allow.txt.
EXCLUDED_OWNER_MODULES = ("backpost.rank_refresh", "backpost.ssl_benchmarks", "backpost.game_guard",
                          "backpost.detectors", "backpost.touches")
SHA256SUMS = "SHA256SUMS.txt"
WEBSITE_SRC = ROOT / "website"
WEBSITE_DIR = "website"
DOWNLOAD_URL_ENV = "BACKPOST_DOWNLOAD_URL"


# a public release is a v0.<minor>.<patch> tag; the version is the tag without the "v".
TAG_RE = re.compile(r"v(0\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))")


def release_tags(root: Path = ROOT, run=subprocess.run, rev: str = "HEAD") -> list[str]:
    """The v0.x.y tags reachable from `rev` (`git tag --list v* --merged <rev>`), newest version first. Other tag
    names (archive/..., parked/..., v1.2, v0.1.2-rc1) never count."""
    out = run(["git", "tag", "--list", "v*", "--merged", rev], cwd=root, capture_output=True, text=True,
              check=True).stdout
    tags = [t.strip() for t in (out or "").splitlines() if TAG_RE.fullmatch(t.strip())]
    return sorted(tags, key=lambda t: _version_key(t[1:]), reverse=True)


def past_release_tag(root: Path = ROOT, run=subprocess.run, rev: str = "HEAD") -> str | None:
    """The newest release tag reachable from `rev` when it points at another commit (a build of `rev` with no
    --version refuses), else None. tools/replica.py build asks it before it clears an output folder."""
    tags = release_tags(root, run, rev)
    if not tags:
        return None
    at_rev = run(["git", "tag", "--points-at", rev, "--list", "v*"], cwd=root, capture_output=True, text=True,
                 check=True).stdout
    return None if tags[0] in {t.strip() for t in (at_rev or "").splitlines()} else tags[0]


def version(root: Path = ROOT, run=subprocess.run) -> str:
    """The build version. No v0.x.y tag reachable from HEAD (the private repo): 0.1.<git rev-list --count HEAD>, the
    private release numbering, unchanged. With such a tag: its version, but only when the newest one points at
    HEAD; a HEAD past the newest tag refuses (tag the release commit, or pass --version), so two different
    commits never ship under one version."""
    tags = release_tags(root, run)
    if not tags:
        count = run(["git", "rev-list", "--count", "HEAD"], cwd=root, capture_output=True, text=True,
                    check=True).stdout.strip()
        return f"0.1.{int(count)}"
    newest = past_release_tag(root, run)
    if newest:
        raise SystemExit(f"version: refuse: HEAD is past the newest release tag {newest}; tag the release commit "
                         f"v0.x.y or pass --version")
    return tags[0][1:]


# A task build (docs/WORKFLOW.md, section 3) gets the version <major>.<minor>.9000 of the newest release: newer than
# that release, so the update proof of the release step installs it over the last version. It is no release: it
# never reaches a feed, an install or a GitHub release (task_build_refusal).
TASK_PATCH_MIN = 9000


def task_build_refusal(ver, what: str) -> str | None:
    """The refusal line of `what` for a task build's version (patch TASK_PATCH_MIN or more), else None. `ver` is a
    version text or a tuple of its numbers."""
    parts = tuple(ver) if isinstance(ver, tuple) else tuple(int(p) for p in str(ver).split(".") if p.isdigit())
    if len(parts) >= 3 and parts[2] >= TASK_PATCH_MIN:
        return (f"{what}: refuse {'.'.join(map(str, parts))}: a task build (patch {TASK_PATCH_MIN} or more) never "
                f"ships")
    return None


def task_folder_refusal(folder, what: str) -> str | None:
    """The refusal line of `what` when any package in `folder` (full or delta) is a task build, else None: a folder
    with one task package among release packages sends it on too. A missing folder holds none."""
    names = [p.name for p in Path(folder).glob("*.nupkg") if p.is_file()]
    task = [m.group(1) for m in map(_PKG_RE.match, names) if m and task_build_refusal(m.group(1), what)]
    return task_build_refusal(max(task, key=_version_key), what) if task else None


BUILD_INFO_MEMBER = "backpost/build_info.json"  # write_build_info's file, inside each package (packaging/backpost.spec)
_BUILD_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")
_BUILD_SHA_RE = re.compile(r"[0-9a-f]{4,40}")  # git rev-parse --short: 4 to 40 hex characters, by core.abbrev


def package_build_info(path) -> dict | None:
    """The {version, sha} of the build in a package: a full nupkg, Portable.zip or Setup.exe (a zip reader opens
    each: Setup carries its full package). None when the file holds no usable build_info.json: none, an unreadable
    one, or one without a version of numbers and a commit id as write_build_info writes them (two records without a
    sha would compare equal)."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as zf:
            name = next((n for n in zf.namelist() if n.lower().endswith("/" + BUILD_INFO_MEMBER)), None)
            info = json.loads(zf.read(name).decode("utf-8")) if name else None
    except (OSError, zipfile.BadZipFile, ValueError, KeyError):
        return None
    if not isinstance(info, dict):
        return None
    ver, sha = info.get("version"), info.get("sha")
    if not (isinstance(ver, str) and _BUILD_VERSION_RE.fullmatch(ver)
            and isinstance(sha, str) and _BUILD_SHA_RE.fullmatch(sha)):
        return None
    return info


def setup_refusal(setup, expected: str | None) -> str | None:
    """Why `install` must not run this Setup, else None: a task build, by the expected version or by the package the
    Setup carries (package_build_info), a Setup with no usable build_info.json, or a package of another version
    than the expected one (None: not known yet). The expected version alone cannot name the Setup: Setup runs before
    the install reads the installed version."""
    refusal = task_build_refusal(expected or "", "install")
    if refusal:
        return refusal
    info = package_build_info(setup)
    if info is None:
        return f"install: refuse {Path(setup).name}: no usable {BUILD_INFO_MEMBER} in it"
    held = info["version"]
    refusal = task_build_refusal(held, "install")
    if refusal is None and expected is not None and held != expected:
        refusal = f"install: refuse {Path(setup).name}: it holds {held}, not {expected}"
    return refusal


def downloads_refusal(folder, what: str) -> str | None:
    """The refusal line of `what` when the release files of `folder` do not each hold the build their names show,
    else None. Each full package must hold a usable build_info.json (package_build_info) of the version in its
    name, and one version has one full package (never a plain and a -win name). The Setup and the Portable.zip
    must hold the build of the newest full package: the same version and sha. promote, github_stage and ship send
    these files on: a renamed package, a second package of one version or a download of another build would ship
    a build that the names do not show, a task build among them."""
    folder = Path(folder)
    fulls: dict[tuple[int, ...], tuple[Path, dict]] = {}
    for pkg in sorted(folder.glob("*.nupkg")):
        m = _PKG_RE.match(pkg.name)
        if not (m and m.group(2).lower() == "full" and pkg.is_file()):
            continue
        info = package_build_info(pkg)
        if info is None:
            return f"{what}: refuse {pkg.name}: no usable {BUILD_INFO_MEMBER} in it"
        if info["version"] != m.group(1):
            return f"{what}: refuse {pkg.name}: it holds {info['version']}, not the {m.group(1)} of its name"
        key = _version_key(m.group(1))
        if key in fulls:
            return f"{what}: refuse {pkg.name}: a second full package of {m.group(1)} beside {fulls[key][0].name}"
        fulls[key] = (pkg, info)
    if not fulls:
        return f"{what}: refuse {folder}: no full package in it"
    pkg, want = fulls[max(fulls)]
    for name in (f"{PACK_ID}-win-Setup.exe", f"{PACK_ID}-win-Portable.zip"):
        got = package_build_info(folder / name)
        if got is None:
            return f"{what}: refuse {name}: no usable {BUILD_INFO_MEMBER} in it"
        if (got["version"], got["sha"]) != (want["version"], want["sha"]):
            return (f"{what}: refuse {name}: it holds {got['version']} built from {got['sha']}, the full "
                    f"package {pkg.name} holds {want['version']} built from {want['sha']}")
    return None


def task_output_refusal(ver, out_dir) -> str | None:
    """The refusal line of a task build packed outside its own folder, else None. A task build (docs/WORKFLOW.md,
    section 3) packs only into a folder inside the replica root (tools/replica.py build --output-dir): never into
    the feed, the shared staging folder or a folder outside the replica root."""
    if not task_build_refusal(ver or "", "build"):
        return None
    out, rroot = Path(out_dir).resolve(), REPLICA_ROOT.resolve()
    if out.is_relative_to(rroot) and out != rroot and out.relative_to(rroot).parts[0].lower() != SHIP_STAGING.name:
        return None
    return (f"build: refuse {ver} into {out_dir}: a task build packs only into its own folder inside {REPLICA_ROOT} "
            "(tools/replica.py build --output-dir), never the feed or the shared staging")


def dirty_tree(root: Path = ROOT, run=subprocess.run) -> list[str]:
    """Lines of `git status --porcelain --untracked-files=normal` (tracked changes and untracked non-ignored
    files); [] when clean. A git failure returns one line so the build still refuses."""
    try:
        res = run(["git", "status", "--porcelain", "--untracked-files=normal"], cwd=root, capture_output=True,
                  text=True)
    except OSError as exc:
        return [f"git status failed: {exc}"]
    if res.returncode != 0:
        return [f"git status failed: {(res.stderr or '').strip()}"]
    return [line for line in (res.stdout or "").splitlines() if line.strip()]

def write_build_info(ver: str, dest_dir: Path) -> Path:
    """<dest_dir>/build_info.json {"version": ver, "sha": <git rev-parse --short HEAD>}; read by the frozen
    live.coach_version()."""
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.strip()
    try:
        pyinstaller = importlib.metadata.version("pyinstaller")
    except importlib.metadata.PackageNotFoundError:
        pyinstaller = "unknown"
    dest = Path(dest_dir) / "build_info.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps({"version": ver, "sha": sha, "pyinstaller": pyinstaller}) + "\n", encoding="utf-8")
    return dest


# --- version resource + build checks ------------------------------------------------------
VERSION_FIELDS = {"CompanyName": "Backpost", "ProductName": "Backpost"}
FILE_DESCRIPTIONS = {"Backpost.exe": "Backpost", "backpost-engine.exe": "Backpost engine"}
META_KEYS = ("FileVersion", "ProductVersion", "CompanyName", "ProductName", "FileDescription")

_VERSION_TEMPLATE = """# UTF-8
# PyInstaller version resource for {exe}, written by tools/build_release.py
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={vers},
    prodvers={vers},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        u'040904B0',
        [{strings}])
    ]),
    VarFileInfo([VarStruct(u'Translation', [1033, 1200])])
  ]
)
"""


def _version_tuple(ver: str) -> tuple[int, int, int, int]:
    parts = [int(part) for part in ver.split(".")]
    if not 1 <= len(parts) <= 4 or any(not 0 <= part <= 0xFFFF for part in parts):
        raise ValueError(f"version {ver!r}: needs 1-4 parts, each 0..65535 (16-bit version resource fields)")
    return tuple(parts + [0] * (4 - len(parts)))  # type: ignore[return-value]


def write_version_files(ver: str, dest_dir: Path) -> dict[str, Path]:
    """One PyInstaller version file per EXE in dest_dir (version-<stem>.txt); packaging/backpost.spec passes it
    as EXE(version=...). filevers/prodvers (0, 1, N, 0), FileVersion/ProductVersion = ver."""
    vers = _version_tuple(ver)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = {}
    for exe in EXES:
        stem = exe[:-4]
        fields = {**VERSION_FIELDS, "FileDescription": FILE_DESCRIPTIONS[exe], "FileVersion": ver,
                  "InternalName": stem, "OriginalFilename": exe, "ProductVersion": ver}
        strings = ",\n        ".join(f"StringStruct(u{k!r}, u{v!r})" for k, v in fields.items())
        dest = dest_dir / f"version-{stem}.txt"
        dest.write_text(_VERSION_TEMPLATE.format(exe=exe, vers=vers, strings=strings), encoding="utf-8")
        out[exe] = dest
    return out


def exe_metadata(path: Path) -> dict:
    """Version resource strings of a PE file (version.dll through ctypes): the META_KEYS present. Raises OSError
    when the file cannot be opened; {} when it has no version resource."""
    from ctypes import wintypes
    path = str(path)
    with open(path, "rb"):  # surface open errors (missing, WinError 225 Defender block) as OSError
        pass
    ver = ctypes.WinDLL("version", use_last_error=True)
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    ver.GetFileVersionInfoW.restype = wintypes.BOOL
    ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                   ctypes.POINTER(wintypes.UINT)]
    ver.VerQueryValueW.restype = wintypes.BOOL
    size = ver.GetFileVersionInfoSizeW(path, None)
    if not size:
        err = ctypes.get_last_error()
        if err in (1812, 1813):  # ERROR_RESOURCE_DATA_NOT_FOUND / ERROR_RESOURCE_TYPE_NOT_FOUND: no resource
            return {}
        raise ctypes.WinError(err)
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(path, 0, size, buf):
        raise ctypes.WinError(ctypes.get_last_error())

    def query(sub: str):
        ptr, length = ctypes.c_void_p(), wintypes.UINT()
        if ver.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(length)) and ptr.value:
            return ptr.value, length.value
        return None, 0

    tables = []
    ptr, length = query("\\VarFileInfo\\Translation")
    if ptr:
        words = (ctypes.c_uint16 * (length // 2)).from_address(ptr)
        tables += [f"{words[i]:04x}{words[i + 1]:04x}" for i in range(0, len(words) - 1, 2)]
    tables += ["040904b0", "040904e4", "04090000"]
    meta = {}
    for key in META_KEYS:
        for table in tables:
            ptr, length = query(f"\\StringFileInfo\\{table}\\{key}")
            if ptr:
                meta[key] = ctypes.wstring_at(ptr, length).rstrip("\0")
                break
    return meta


def pe_checksum_ok(path: Path) -> bool:
    """True only when the PE header CheckSum is non-zero and equals the one imagehlp computes. Raises OSError when
    the file cannot be opened."""
    from ctypes import wintypes
    with open(path, "rb"):
        pass
    imagehlp = ctypes.WinDLL("imagehlp", use_last_error=True)
    imagehlp.MapFileAndCheckSumW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD),
                                             ctypes.POINTER(wintypes.DWORD)]
    imagehlp.MapFileAndCheckSumW.restype = wintypes.DWORD
    header, computed = wintypes.DWORD(), wintypes.DWORD()
    rc = imagehlp.MapFileAndCheckSumW(str(path), ctypes.byref(header), ctypes.byref(computed))
    if rc != 0:  # not CHECKSUM_SUCCESS
        return False
    return header.value != 0 and header.value == computed.value


def _calls(spec_text: str, name: str) -> list[str]:
    """Argument text of each `name(...)` call in the spec (balanced parentheses, comments dropped)."""
    text = "\n".join(line.split("#", 1)[0] for line in spec_text.splitlines())
    out = []
    for m in re.finditer(rf"\b{name}\(", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        out.append(text[m.end():i - 1])
    return out


# Files the app reads at run time, relative to <onedir>/_internal (packaging/backpost.spec): the data files the code
# opens next to its module (code_data_files). rank_medians.json left (no surface reads the rank medians; the band
# values are site_baseline.json's). rank_distribution.json is the Rank card's table (backpost/rank_percentile.py).
RUNTIME_JSON = ("backpost/benchmarks.json", "backpost/rank_distribution.json", "backpost/rank_thresholds.json",
                "backpost/site_baseline.json")  # band baseline
# A data file the code opens: `Path(__file__).with_name("<name>")` in a backpost module.
CODE_DATA = re.compile(r"""Path\(__file__\)\.with_name\(["']([^"']+)["']\)""")
# The build output files of tools/build_release.py next to the data files (not a data file the code opens by name).
BUILD_DATA = ("backpost/build_info.json",)
# Dev files that may sit next to the modules and never ship (BAND_FILES checks rank_medians.json while it is there).
NOT_PACKED = ("backpost/rank_medians.json",)
# The folders next to the modules: static (packaging/backpost.spec packs it whole) and the bytecode cache.
PKG_FOLDERS = ("static", "__pycache__")
# Parts no built app holds: the dev folders, and any .md file but the notices (the licence texts of the parts).
DEV_PARTS = ("tests", "tools", "docs", ".codex")
SHIPPED_MD = ("THIRD_PARTY_NOTICES.md",)
# pywebview's edgechromium adds all three runtimes/<platform>/native folders to the path at import (a
# build without win-arm64 and win-x86 did not start), so the build carries the three loaders.
RUNTIME_WEBVIEW2 = ("webview/lib/runtimes/win-x64/native/WebView2Loader.dll",
                    "webview/lib/runtimes/win-arm64/native/WebView2Loader.dll",
                    "webview/lib/runtimes/win-x86/native/WebView2Loader.dll",
                    "webview/lib/Microsoft.Web.WebView2.Core.dll",
                    "webview/lib/Microsoft.Web.WebView2.WinForms.dll")
# LGPLv3: pystray as a plain source file (module_collection_mode "py", not only in the PYZ) and its texts.
RUNTIME_PYSTRAY = "pystray/__init__.py"
RUNTIME_PYSTRAY_LICENSES = ("licenses/pystray/COPYING", "licenses/pystray/COPYING.LGPL",
                            "licenses/pystray/SOURCE.txt")
STATIC_SRC = ROOT / "backpost" / "static"


def code_data_files(pkg: Path | None = None) -> tuple[str, ...]:
    """The data files the code opens next to its module (CODE_DATA in each backpost/*.py), as
    'backpost/<name>', sorted. RUNTIME_JSON must hold exactly these (check_build)."""
    pkg = Path(pkg) if pkg is not None else ROOT / "backpost"
    found = set()
    for src in sorted(pkg.glob("*.py")):
        found.update(f"backpost/{m.group(1)}" for m in CODE_DATA.finditer(src.read_text(encoding="utf-8")))
    return tuple(sorted(found))


def _is_excluded_owner_module(module: str) -> bool:
    low = module.lower()
    return any(low == ex.lower() or low.startswith(f"{ex.lower()}.") for ex in EXCLUDED_OWNER_MODULES)


def shipped_modules(root: Path = ROOT) -> list[str]:
    """Every backpost module the release build ships (backpost/**/*.py minus EXCLUDED_OWNER_MODULES)."""
    pkg = Path(root) / "backpost"
    if not pkg.is_dir():
        return []
    found: list[str] = []
    for path in sorted(pkg.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(Path(root)).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mod = ".".join(parts)
        if not mod or _is_excluded_owner_module(mod):
            continue
        found.append(mod)
    return sorted(set(found))


def _data_problems(internal: Path, pkg: Path | None = None) -> list[str]:
    """The packed data files against the files the code opens: RUNTIME_JSON lists exactly what the code opens and
    every data file next to the modules, and _internal/backpost holds no other data file (a .py/.pyc and the build's
    build_info.json are no data)."""
    problems = []
    opened, listed = set(code_data_files(pkg)), set(RUNTIME_JSON)
    for rel in sorted(opened - listed):
        problems.append(f"data: the code opens {rel}, RUNTIME_JSON does not list it")
    for rel in sorted(listed - opened):
        problems.append(f"data: RUNTIME_JSON lists {rel}, no code opens it")
    # A data file next to the modules that the code opens some other way (not CODE_DATA) is never missed silently:
    # each one is listed, or is a build output (BUILD_DATA), or is a dev file that never ships (NOT_PACKED). A new
    # folder there (but static, packed whole by the spec, and __pycache__) fails too.
    pkg = Path(pkg) if pkg is not None else ROOT / "backpost"
    known = listed | set(BUILD_DATA) | set(NOT_PACKED)
    for path in sorted(pkg.iterdir()):
        rel = f"backpost/{path.name}"
        if path.is_dir() and path.name not in PKG_FOLDERS:
            problems.append(f"data: {rel}/ sits next to the modules, the build check knows no such folder")
        elif path.is_file() and path.suffix not in (".py", ".pyc") and rel not in known:
            problems.append(f"data: {rel} sits next to the modules, RUNTIME_JSON does not list it")
    folder = Path(internal) / "backpost"
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            rel = f"backpost/{path.name}"
            if path.is_file() and path.suffix not in (".py", ".pyc") and rel not in listed | set(BUILD_DATA):
                problems.append(f"data: {rel} is packed, no code opens it")
    return problems


def _dev_part_problems(onedir: Path) -> list[str]:
    """One line per file of the built app under a dev folder (DEV_PARTS, any depth) or a .md file other than
    the notices (SHIPPED_MD at the top of _internal)."""
    problems = []
    root = Path(onedir)
    for folder, dirs, names in os.walk(root, onerror=_reraise):
        rel_dir = Path(folder).relative_to(root)
        for name in sorted(dirs):
            if name.lower() in DEV_PARTS:
                problems.append(f"built app: {(rel_dir / name).as_posix()}/ is a dev folder")
        dirs[:] = [d for d in dirs if d.lower() not in DEV_PARTS]
        for name in sorted(names):
            rel = (rel_dir / name).as_posix()
            if name.lower().endswith(".md") and rel not in {f"_internal/{n}" for n in SHIPPED_MD}:
                problems.append(f"built app: {rel} is a .md file (only the notices ship)")
    return problems


def _runtime_problems(internal: Path, static_src: Path | None) -> list[str]:
    """One problem line per failed check of the run-time files under
    <onedir>/_internal.
    An unreadable file gives '<path>: unreadable (<OSError>)'; nothing raises."""
    problems = []
    # 2. Data files: the JSON objects.
    for rel in RUNTIME_JSON:
        path = internal / rel
        if not path.is_file():
            problems.append(f"data: {rel} missing in the build")
            continue
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            problems.append(f"{rel}: unreadable ({exc})")
            continue
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except ValueError:  # JSONDecodeError and UnicodeDecodeError
            data = None
        if not isinstance(data, dict):
            problems.append(f"data: {rel} is not a JSON object")
    # 3. Static: every file of the source backpost/static is in the build at the same relative path. The walk
    # reads the source, so a file only in the build is no problem.
    src = Path(static_src) if static_src is not None else STATIC_SRC
    try:
        if not src.is_dir():
            raise NotADirectoryError(f"{src} is not a folder")
        wanted = sorted((Path(folder) / name).relative_to(src).as_posix()
                        for folder, _dirs, names in os.walk(src, onerror=_reraise) for name in names)
        missing = [rel for rel in wanted if not (internal / "backpost" / "static" / rel).is_file()]
    except OSError as exc:
        problems.append(f"static: source unreadable ({exc})")
    else:
        if missing:
            more = ", ..." if len(missing) > 3 else ""
            problems.append(f"static: {len(missing)} of {len(wanted)} source file(s) missing in the build: "
                            f"{', '.join(missing[:3])}{more}")
    # 4. WebView2: the three loaders (x64, arm64, x86) and the two managed assemblies pywebview loads.
    for rel in RUNTIME_WEBVIEW2:
        if not (internal / rel).is_file():
            problems.append(f"webview2: {rel} missing in the build")
    # 5. pystray (LGPLv3): a replaceable source file, and the licence texts and source note, not empty.
    if not (internal / RUNTIME_PYSTRAY).is_file():
        problems.append(f"pystray: {RUNTIME_PYSTRAY} missing as a file in the build (only in the PYZ, the user "
                        f"cannot replace it: spec module_collection_mode 'pystray': 'py')")
    for rel in RUNTIME_PYSTRAY_LICENSES:
        path = internal / rel
        if not path.is_file():
            problems.append(f"licence: {rel} missing in the build")
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            problems.append(f"{rel}: unreadable ({exc})")
            continue
        if size == 0:
            problems.append(f"licence: {rel} is empty in the build")
    return problems


def _reraise(exc: OSError) -> None:
    raise exc


_ABS_OR_DRIVE_RE = re.compile(r"^[A-Za-z]:|(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
_ROOT_DEV_RE = re.compile(r"^(?:[a-z]:[\\/]+|/(?:mnt/|cygdrive/)?[a-z]/+|/)?dev(?:/|\\|$)", re.IGNORECASE)


def _build_users(user: str | None = None) -> tuple[str, ...]:
    """Build user name(s) that must not leak into built bytecode or third-party files."""
    if user is not None:
        return (user.strip(),) if user.strip() else ()
    names: list[str] = []
    for cand in (os.environ.get("USERNAME"), Path.home().name):
        if cand and cand.strip() and cand.strip().lower() not in {n.lower() for n in names}:
            names.append(cand.strip())
    return tuple(names)


BUILD_USER_MIN_LEN = 4
GENERIC_BUILD_USERS = frozenset({
    "user", "username", "admin", "administrator", "root", "guest", "default", "public", "owner",
    "runner", "runneradmin", "build", "builder", "system", "test", "home", "local", "windows", "desktop",
})


def build_user_pattern(users) -> re.Pattern | None:
    """Compiled case-insensitive regex matching any non-empty build user name.
    Names of at least BUILD_USER_MIN_LEN chars outside GENERIC_BUILD_USERS match as standalone alphanumeric tokens;
    shorter or generic names (e.g. 'dev', 'user', 'tim') match only in a users/ or home/ path segment so they do
    not false-positive across third-party binaries or module names. Returns None when no non-empty name is given."""
    standalone: list[str] = []
    anchored: list[str] = []
    seen: set[str] = set()
    for u in users:
        s = str(u or "").strip()
        if not s or s.lower() in seen:
            continue
        seen.add(s.lower())
        if len(s) >= BUILD_USER_MIN_LEN and s.lower() not in GENERIC_BUILD_USERS:
            standalone.append(re.escape(s))
        else:
            anchored.append(re.escape(s))
    branches: list[str] = []
    if standalone:
        branches.append(rf"(?<![A-Za-z0-9])(?:{'|'.join(standalone)})(?![A-Za-z0-9])")
    if anchored:
        branches.append(rf"(?<![A-Za-z0-9])(?:users|home)[\\/](?:{'|'.join(anchored)})(?![A-Za-z0-9])")
    if not branches:
        return None
    return re.compile("|".join(branches), re.IGNORECASE)


def _iter_code_objects(code: types.CodeType):
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _iter_code_objects(const)


def _prep_roots(roots: list[Path]) -> tuple[tuple[str, str], ...]:
    """Pre-resolve repository/build roots once as (full_lower_posix, no_drive_lower_posix) pairs."""
    out: list[tuple[str, str]] = []
    for r in roots:
        r_norm = str(r.resolve()).replace("\\", "/").rstrip("/").lower()
        no_drive = re.sub(r"^[a-z]:/", "", r_norm)
        out.append((r_norm, no_drive if "/" in no_drive else ""))
    return tuple(out)


def _path_has_segment(low: str, seg: str) -> bool:
    return bool(seg) and (
        low == seg or low.startswith(f"{seg}/") or f"/{seg}/" in low or low.endswith(f"/{seg}")
    )


def _code_filename_problem(filename: str, roots: list[Path], users: tuple[str, ...], *,
                           prepped_roots: tuple[tuple[str, str], ...] | None = None,
                           user_pat: re.Pattern | None = None) -> str | None:
    """One reason string if a PYZ code object's co_filename leaks an absolute path, root dev folder, build user
    name or repository/build root; else None."""
    if not filename:
        return None
    norm = filename.replace("\\", "/")
    low = norm.lower()
    if os.path.isabs(filename) or norm.startswith("/") or _ABS_OR_DRIVE_RE.search(filename):
        return "absolute path"
    if low == "dev" or low.startswith("dev/") or _ROOT_DEV_RE.search(norm):
        return "root dev path"
    if user_pat is None and users:
        user_pat = build_user_pattern(users)
    if user_pat is not None and user_pat.search(filename):
        return "holds build user name"
    for r_norm, no_drive in (prepped_roots if prepped_roots is not None else _prep_roots(roots)):
        if _path_has_segment(low, r_norm) or _path_has_segment(low, no_drive):
            return "holds repository root"
    return None


def _open_pyz_archives(exe_path: Path):
    """List of (pyz_name, ZlibArchiveReader) embedded in a PyInstaller EXE."""
    from PyInstaller.archive import readers
    pkg = readers.CArchiveReader(str(exe_path))
    archives = []
    for name, entry in pkg.toc.items():
        if entry[4] == readers.PKG_ITEM_PYZ:
            archives.append((name, pkg.open_embedded_archive(name)))
    return archives


_BUILD_ARTIFACT_EXTS = (".c", ".pyx", ".pxd", ".pyi", ".obj", ".lib", ".exp", ".pdb")


def _source_problems(onedir: Path, *, repo_root: Path | None = None, user: str | None = None,
                     shipped: set[str] | None = None) -> list[str]:
    """Fail the build on: any _internal/backpost/**/*.py, .pyd or build artifact
    (.c/.pyx/.pxd/.pyi/.obj/.lib/.exp/.pdb) on disk; any shipped backpost module missing from the PYZ of either EXE;
    a PYZ entry for an excluded owner module or a FORBIDDEN_MODULES stem in any EXE of EXES; or any PYZ code object
    whose co_filename is absolute (drive letter or root dev folder) or holds the build user's name or the
    repository/build tree root."""
    problems: list[str] = []
    root_dir = Path(onedir)
    shipped_set = set(shipped_modules(ROOT)) if shipped is None else set(shipped)
    excluded_low = tuple(ex.lower() for ex in EXCLUDED_OWNER_MODULES)
    roots: list[Path] = []
    for cand in (Path(repo_root) if repo_root is not None else ROOT, ROOT):
        if cand not in roots:
            roots.append(cand)
    resolved_onedir = root_dir.resolve()
    if resolved_onedir.parent.name.lower() == "dist" and resolved_onedir.parent.parent not in roots:
        roots.append(resolved_onedir.parent.parent)
    prepped_roots = _prep_roots(roots)
    pkg_dir = root_dir / "_internal" / "backpost"
    if pkg_dir.is_dir():
        for folder, _dirs, names in os.walk(pkg_dir, onerror=_reraise):
            for name in sorted(names):
                low = name.lower()
                rel = (Path(folder) / name).relative_to(pkg_dir).as_posix()
                ext = Path(low).suffix
                if low.endswith(".py"):
                    problems.append(f"source: _internal/backpost/{rel} ships as plain .py source")
                elif low.endswith(".c"):
                    problems.append(f"source: _internal/backpost/{rel} ships as .c source")
                elif ext in _BUILD_ARTIFACT_EXTS:
                    problems.append(f"source: _internal/backpost/{rel} ships as build artifact ({ext})")
                elif low.endswith(".pyd"):
                    stem = name.split(".", 1)[0].lower()
                    rel_parts = rel.split("/")
                    rel_parts[-1] = stem
                    rel_mod_low = "backpost." + ".".join(p.lower() for p in rel_parts if p)
                    stem_mod_low = f"backpost.{stem}"
                    if (rel_mod_low in excluded_low or stem_mod_low in excluded_low
                            or any(rel_mod_low.startswith(f"{ex}.") for ex in excluded_low)):
                        problems.append(f"source: _internal/backpost/{rel} is an excluded owner module .pyd")
                    elif stem in FORBIDDEN_MODULE_STEMS or any(p.lower() in FORBIDDEN_MODULE_STEMS for p in rel_parts):
                        problems.append(f"source: _internal/backpost/{rel} is a forbidden module .pyd")
                    else:
                        problems.append(
                            f"source: _internal/backpost/{rel} ships as .pyd (backpost modules ship as bytecode in PYZ)"
                        )
    users = _build_users(user)
    user_pat = build_user_pattern(users) if users else None
    fn_cache: dict[str, str | None] = {}
    from PyInstaller.archive import readers
    open_errors = (OSError, ValueError, KeyError, TypeError, EOFError, struct.error, zlib.error,
                   readers.ArchiveReadError, readers.NotAnArchiveError)
    extract_errors = (OSError, ValueError, KeyError, TypeError, ImportError, EOFError, zlib.error)
    for exe in EXES:
        exe_path = root_dir / exe
        if not exe_path.is_file():
            problems.append(f"source: {exe} missing in {root_dir}")
            continue
        try:
            archives = _open_pyz_archives(exe_path)
        except open_errors as exc:
            problems.append(f"source: {exe}: unreadable PYZ archive ({type(exc).__name__}: {exc})")
            continue
        if not archives:
            problems.append(f"source: {exe}: no embedded PYZ archive")
            continue
        exe_pyz_mods: set[str] = set()
        for _pyz_name, pyz in archives:
            seen_bad: set[tuple[str, str]] = set()
            exe_pyz_mods.update(pyz.toc)
            for mod_name in sorted(pyz.toc):
                mod_low = mod_name.lower()
                if mod_low in excluded_low or any(mod_low.startswith(f"{ex}.") for ex in excluded_low):
                    problems.append(f"source: {exe}: excluded owner module {mod_name} in PYZ")
                parts = mod_low.split(".")
                if any(part in FORBIDDEN_MODULE_STEMS for part in parts):
                    problems.append(f"source: {exe}: forbidden module {mod_name} in PYZ")
                try:
                    code = pyz.extract(mod_name)
                except extract_errors as exc:
                    problems.append(f"source: {exe}: {mod_name}: unreadable PYZ entry ({exc})")
                    continue
                if not isinstance(code, types.CodeType):
                    continue
                for obj in _iter_code_objects(code):
                    fn = obj.co_filename
                    if fn in fn_cache:
                        why = fn_cache[fn]
                    else:
                        why = _code_filename_problem(fn, roots, users, prepped_roots=prepped_roots, user_pat=user_pat)
                        fn_cache[fn] = why
                    if why and (mod_name, fn) not in seen_bad:
                        seen_bad.add((mod_name, fn))
                        problems.append(f"source: {exe}: {mod_name} has bad co_filename ({why})")
        for mod in sorted(shipped_set - exe_pyz_mods):
            problems.append(f"source: {exe}: shipped module {mod} missing from PYZ")
    return problems


PUBLIC_COPY = ROOT / "tools" / "public_copy.py"  # private: the public tree holds neither it nor its scan rules
# Files the release list (tools/public_allow.txt) leaves out: any one of them marks a private tree, where a missing
# tools/public_copy.py is a fault and the scan is never skipped
PRIVATE_MARKS = ("tools/public_scan_rules.json", "tools/public_allow.txt", "tools/release_export.py")


def _public_copy():
    """tools/public_copy.py loaded by path; None in a tree without it (a checkout of the public tree)."""
    if not PUBLIC_COPY.is_file():
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("public_copy_build_release", PUBLIC_COPY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _code_scan_bytes(code: types.CodeType) -> bytes:
    """All string/bytes constants and names from a code object tree, one per line, for public_copy.scan_text."""
    parts: list[str] = []

    def walk(obj) -> None:
        if isinstance(obj, types.CodeType):
            parts.append(obj.co_filename)
            parts.extend(obj.co_names)
            parts.extend(obj.co_varnames)
            parts.extend(obj.co_freevars)
            parts.extend(obj.co_cellvars)
            for const in obj.co_consts:
                walk(const)
        elif isinstance(obj, str):
            parts.append(obj)
        elif isinstance(obj, bytes):
            parts.append(obj.decode("latin-1"))
        elif isinstance(obj, (tuple, frozenset)):
            for item in obj:
                walk(item)

    walk(code)
    return "\n".join(parts).encode("utf-8", "replace")


def _scan_problems(onedir: Path, *, user: str | None = None, rules_path: Path | None = None) -> list[str]:
    """Scan what the built onedir ships: full public_scan_rules + build user name over _internal/backpost/** (all
    files as bytes, binaries included), _internal/THIRD_PARTY_NOTICES.md, _internal/licenses/pystray/SOURCE.txt and
    the unpacked backpost.* PYZ entries; build user name + owner_dev_path only over third-party files. In a tree
    without tools/public_copy.py and every PRIVATE_MARKS file (the public tree) it prints one line and scans nothing:
    the owner's scan rules are not there; _source_problems still checks the build user name. A tree that holds a
    PRIVATE_MARKS file but not tools/public_copy.py gets one problem line instead."""
    pc = _public_copy()
    if pc is None:
        marks = [mark for mark in PRIVATE_MARKS if (ROOT / mark).exists()]
        if marks:
            return [f"scan: tools/public_copy.py missing in a private tree (it holds {', '.join(marks)})"]
        print("scan: skipped (tools/public_copy.py and its scan rules are not in this tree)", flush=True)
        return []
    rules, excs = pc.load_rules(rules_path or pc.RULES)
    user_pat = build_user_pattern(_build_users(user))
    user_rules = [pc.Rule("build_user", "regex", regex=user_pat)] if user_pat is not None else []
    full_rules = [*rules, *user_rules]
    third_party_rules = [r for r in rules if r.id == "owner_dev_path"] + user_rules
    full_exact = {"_internal/third_party_notices.md", "_internal/licenses/pystray/source.txt",
                  "licenses/pystray/source.txt"}
    root_dir = Path(onedir)
    problems: list[str] = []
    for folder, _dirs, names in os.walk(root_dir, onerror=_reraise):
        for name in sorted(names):
            path = Path(folder) / name
            rel = path.relative_to(root_dir).as_posix()
            rel_low = rel.lower()
            try:
                raw = path.read_bytes()
            except OSError as exc:
                problems.append(f"scan: {rel}: unreadable ({exc})")
                continue
            if rel_low.startswith("_internal/backpost/") or rel_low in full_exact:
                hits = pc.scan_text(rel, raw, full_rules, excs)
            else:
                hits = pc.scan_fast_regex(rel, raw, third_party_rules, excs)
            problems.extend(f"scan: {h.show()}" for h in hits)
    from PyInstaller.archive import readers
    from PyInstaller.loader.pyimod01_archive import PYZ_ITEM_PKG
    open_errors = (OSError, ValueError, KeyError, TypeError, EOFError, struct.error, zlib.error,
                   readers.ArchiveReadError, readers.NotAnArchiveError)
    extract_errors = (OSError, ValueError, KeyError, TypeError, ImportError, EOFError, zlib.error)
    seen_pyz: set[tuple[str, bytes]] = set()
    for exe in EXES:
        exe_path = root_dir / exe
        if not exe_path.is_file():
            problems.append(f"scan: {exe} missing in {root_dir}")
            continue
        try:
            archives = _open_pyz_archives(exe_path)
        except open_errors as exc:
            problems.append(f"scan: {exe}: unreadable PYZ archive ({type(exc).__name__}: {exc})")
            continue
        for _pyz_name, pyz in archives:
            for mod_name in sorted(pyz.toc):
                if mod_name != "backpost" and not mod_name.startswith("backpost."):
                    continue
                try:
                    raw = pyz.extract(mod_name, raw=True)
                except extract_errors as exc:
                    problems.append(f"scan: {exe}: {mod_name}: unreadable PYZ entry ({exc})")
                    continue
                if raw is None:
                    continue
                key = (mod_name, raw)
                if key in seen_pyz:
                    continue
                seen_pyz.add(key)
                typecode = pyz.toc[mod_name][0]
                suffix = "/__init__.py" if typecode == PYZ_ITEM_PKG else ".py"
                mod_path = mod_name.replace(".", "/") + suffix
                try:
                    code = marshal.loads(raw)
                except (ValueError, EOFError, TypeError) as exc:
                    problems.append(f"scan: {exe}: {mod_name}: unmarshal failed ({exc})")
                    continue
                payload = _code_scan_bytes(code) if isinstance(code, types.CodeType) else raw
                hits = pc.scan_text(mod_path, payload, full_rules, excs)
                problems.extend(f"scan: {h.show()}" for h in hits)
    return problems


def check_build(onedir: Path, ver: str, spec_text: str,
                static_src: Path | None = None) -> list[str]:
    """Problems of a built onedir and its spec ([] = pass). An exe that cannot be opened gives
    '<exe>: unreadable (<OSError>)' (WinError 225: Defender blocked it). Also the run-time files under
    _internal (the data files, static, WebView2); static_src None = the checkout's backpost/static. The packed data
    files equal the files the code opens (_data_problems), and the app holds no dev folder and no .md file but the
    notices (_dev_part_problems)."""
    problems = []
    descriptions = {}
    for exe in EXES:
        path = Path(onedir) / exe
        try:
            meta = exe_metadata(path)
            checksum = pe_checksum_ok(path)
        except OSError as exc:
            problems.append(f"{exe}: unreadable ({exc})")
            continue
        for key in ("FileVersion", "ProductVersion"):
            if meta.get(key) != ver:
                problems.append(f"{exe}: {key} {meta.get(key)!r}, expected {ver!r}")
        for key in ("CompanyName", "ProductName", "FileDescription"):
            if not (meta.get(key) or "").strip():
                problems.append(f"{exe}: {key} empty")
        descriptions[exe] = meta.get("FileDescription")
        if not checksum:
            problems.append(f"{exe}: PE CheckSum zero or invalid")
    if len(descriptions) == len(EXES) and len(set(descriptions.values())) < len(EXES):
        problems.append(f"FileDescription not distinct per exe: {descriptions}")
    exe_calls = _calls(spec_text, "EXE")
    if len(exe_calls) != len(EXES):
        problems.append(f"spec: {len(exe_calls)} EXE() calls, expected {len(EXES)}")
    for i, args in enumerate(exe_calls, 1):
        if not re.search(r"\bupx\s*=\s*False\b", args):
            problems.append(f"spec: EXE() call {i} lacks upx=False")
        if not re.search(r"\bexclude_binaries\s*=\s*True\b", args):
            problems.append(f"spec: EXE() call {i} lacks exclude_binaries=True")
        if not re.search(r"\bversion\s*=", args):
            problems.append(f"spec: EXE() call {i} lacks version=")
    collect = _calls(spec_text, "COLLECT")
    if not collect:
        problems.append("spec: no COLLECT( (onedir)")
    elif not all(re.search(r"\bupx\s*=\s*False\b", args) for args in collect):
        problems.append("spec: COLLECT() lacks upx=False")
    for name in ui_bundle_names():  # what the app page loads (../ui/app.js, app.css, base.css) and app.js (chart.js)
        if not (Path(onedir) / "_internal" / "backpost" / "static" / "ui" / name).is_file():
            problems.append(f"ui bundle: static/ui/{name} missing in the build")
    problems += _runtime_problems(Path(onedir) / "_internal", static_src)
    problems += _data_problems(Path(onedir) / "_internal")
    try:
        problems += _dev_part_problems(Path(onedir))
    except OSError as exc:
        problems.append(f"built app: unreadable ({exc})")
    try:
        problems += _source_problems(Path(onedir))
    except OSError as exc:
        problems.append(f"source: unreadable ({exc})")
    try:
        problems += _scan_problems(Path(onedir))
    except OSError as exc:
        problems.append(f"scan: unreadable ({exc})")
    return problems


def _ui_rule():
    """tools/ui_bundle_check.py loaded by path: the one ui build rule (ui_build_steps; also in the public tree)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ui_bundle_check_build_release",
                                                  ROOT / "tools" / "ui_bundle_check.py")
    rule = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rule)
    return rule


def ui_build(*, allow_npm_ci: bool | None = None) -> None:
    """Build the React bundle into backpost/static/ui before PyInstaller walks backpost/static, by the
    one ui build rule (tools/ui_bundle_check.py ui_build_steps: `npm ci` when needed and allowed, typecheck, build).
    A failure, or a build that leaves no bundle, stops the release."""
    why = _ui_rule().ui_build_steps(UI_DIR, allow_npm_ci=allow_npm_ci)
    if why:
        raise SystemExit(f"ui build failed: {why}")
    missing = [name for name in ui_bundle_names() if not (ROOT / "backpost" / "static" / "ui" / name).is_file()]
    if missing:
        raise SystemExit(f"ui build incomplete: {', '.join(missing)} missing in backpost/static/ui")


def vpk_exe() -> str:
    found = shutil.which("vpk")
    if found:
        return found
    default = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".dotnet" / "tools" / "vpk.exe"
    if default.is_file():
        return str(default)
    raise SystemExit("vpk not found: dotnet tool install -g vpk")


def folder_size(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())


def forbidden_files(folder: Path) -> list[str]:
    hits = []
    for p in folder.rglob("*"):
        parts = p.relative_to(folder).as_posix().lower().split("/")
        if any(part in FORBIDDEN_PARTS or part.startswith("rocketsim") for part in parts) or (
                "backpost" in parts and parts[-1] in FORBIDDEN_MODULES):
            hits.append("/".join(parts))
    return hits


def build() -> None:
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN",
                    "--distpath", str(DIST), "--workpath", str(ROOT / "build"), str(SPEC)], cwd=ROOT, check=True)
    missing = [exe for exe in EXES if not (ONEDIR / exe).is_file()]
    if missing:
        raise SystemExit(f"build incomplete: {', '.join(missing)} missing in {ONEDIR}")
    if not (ONEDIR / "_internal" / "velopack").is_dir():  # no update / uninstall hook without it
        raise SystemExit(f"build incomplete: velopack missing in {ONEDIR / '_internal'} "
                         f"(pip install -r requirements-build.txt)")
    hits = forbidden_files(ONEDIR)
    if hits:
        raise SystemExit("excluded modules in the onedir:\n  " + "\n  ".join(hits[:20]))


def _website_fill():
    """tools/website_fill.py loaded by path (lazy and cached per resolved path)."""
    import importlib.util
    path = (ROOT / "tools" / "website_fill.py").resolve()
    name = "website_fill_build_release"
    cached = sys.modules.get(name)
    cached_file = getattr(cached, "__file__", None)
    if cached is not None and cached_file and Path(cached_file).resolve() == path:
        return cached
    if not path.is_file():
        raise SystemExit(f"website: refuse: helper module missing at {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def fill_website(src, dest, *, version: str, sha256: str, url: str | None = None,
                 built_version: str | None = None, repo: str | None = None, copy=shutil.copy2) -> Path:
    """Write a verified filled copy of the website page to `dest` (delegates to tools/website_fill.py)."""
    return _website_fill().fill_website(
        src, dest, version=version, sha256=sha256, url=url,
        built_version=built_version, setup_name=SETUP_EXE, repo=repo, tracked_website=WEBSITE_SRC, copy=copy,
    )


def _built_version(onedir: Path) -> str:
    """Read the built version from <onedir>/_internal/backpost/build_info.json (written by write_build_info)."""
    info_path = Path(onedir) / "_internal" / "backpost" / "build_info.json"
    if not info_path.is_file():
        raise SystemExit(f"website: refuse: built version file missing at {info_path}")
    try:
        data = json.loads(info_path.read_bytes().decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"website: refuse: unreadable {info_path}: {exc}")
    ver = data.get("version") if isinstance(data, dict) else None
    if not isinstance(ver, str) or not ver.strip():
        raise SystemExit(f"website: refuse: {info_path} has no version")
    return ver


def _sha256sums_digest(sums_path: Path, filename: str, what: str = "pack") -> str:
    """Read the lowercase SHA-256 hex digest for `filename` from SHA256SUMS.txt (refusals start with `what`)."""
    try:
        lines = Path(sums_path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SystemExit(f"{what}: refuse: unreadable {sums_path}: {exc}")
    matches = [ln.split("  ", 1)[0] for ln in lines if ln.endswith(f"  {filename}") and "  " in ln]
    if len(matches) != 1:
        raise SystemExit(f"{what}: refuse: {filename} not uniquely listed in {sums_path}")
    return matches[0]


def write_sha256sums(ver: str, output: Path) -> Path:
    """Write SHA256SUMS.txt next to the packages: one line per file, lowercase hex, two spaces, file name; over
    this version's Setup, Portable, full and delta files only, using _sha256."""
    output = Path(output)
    names = [fixed for fixed in (SETUP_EXE, f"{PACK_ID}-win-Portable.zip")
             if (output / fixed).is_file()]
    for p in output.iterdir():
        m = _PKG_RE.match(p.name)
        if p.is_file() and m and m.group(1) == ver and m.group(2).lower() in ("full", "delta"):
            names.append(p.name)
    lines = [f"{_sha256(output / name).lower()}  {name}\n" for name in sorted(set(names))]
    dest = output / SHA256SUMS
    _write_index(dest, "".join(lines), bom=False)
    return dest


def pack(ver: str, output: Path, run=subprocess.run, *, download_url: str | None = None,
         website_src: Path | None = None, onedir: Path | None = None) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    pack_dir = Path(onedir) if onedir is not None else ONEDIR
    # --skip-updates: without it vpk asks api.nuget.org for a newer vpk on each run, a network call the build needs
    # no part of (a replica build runs with no network call)
    cmd = [vpk_exe(), "--skip-updates", "pack", "--packId", PACK_ID, "--packTitle", PACK_TITLE, "--packAuthors", PACK_AUTHORS,
           "--packVersion", ver,
           "--packDir", str(pack_dir), "--mainExe", MAIN_EXE, "--icon", str(ICON), "--runtime", "win-x64",
           "--framework", "webview2",
           "--outputDir", str(output)]
    try:
        run(cmd, cwd=ROOT, check=True)
    except subprocess.CalledProcessError as exc:  # delta creation can fail (Defender); delta is optional
        print(f"pack: vpk failed (exit {exc.returncode}); retrying without delta (--delta none)", flush=True)
        run(cmd + ["--delta", "none"], cwd=ROOT, check=True)
    setups = sorted(output.glob(f"{PACK_ID}*Setup*.exe"), key=lambda p: p.stat().st_mtime)
    if not setups:
        raise SystemExit(f"no Setup exe in {output}")
    setup_file = output / SETUP_EXE
    if not setup_file.is_file():
        raise SystemExit(f"pack: refuse: {SETUP_EXE} missing in {output} (cannot match {SHA256SUMS})")
    sums_path = write_sha256sums(ver, output)
    setup_sha = _sha256sums_digest(sums_path, SETUP_EXE)
    url = download_url if download_url is not None else (os.environ.get(DOWNLOAD_URL_ENV) or None)
    src_website = website_src if website_src is not None else WEBSITE_SRC
    if website_src is None and not src_website.is_dir():
        if download_url is not None:
            raise SystemExit(f"website: refuse: source {src_website} is not a folder")
        print(f"website: skipped ({src_website} not in this tree)", flush=True)
        return setup_file
    built_ver = (
        _built_version(pack_dir)
        if (onedir is not None or run is subprocess.run or pack_dir != DIST / "Backpost")
        else None
    )
    fill_website(
        src_website,
        output / WEBSITE_DIR,
        version=ver,
        sha256=setup_sha,
        url=url,
        built_version=built_ver,
    )
    return setup_file


_PKG_RE = re.compile(rf"^{re.escape(PACK_ID)}-(\d+(?:\.\d+)*)(?:-win)?-(full|delta)\.nupkg$", re.IGNORECASE)


def _version_key(ver: str) -> tuple[int, ...]:
    return tuple(int(part) for part in ver.split("."))


def _read_index(path: Path) -> tuple[str, bool]:
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    return raw[3 if bom else 0:].decode("utf-8"), bom


def _write_index(path: Path, text: str, bom: bool) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    os.replace(tmp, path)


def _dump_like(data, original: str) -> str:
    """JSON in the original's layout: indented when it spanned lines, compact otherwise."""
    return json.dumps(data, indent=2) if "\n" in original.strip() else json.dumps(data, separators=(",", ":"))


def prune_feed(feed: Path, keep: int = FEED_KEEP) -> None:
    """Keep the newest `keep` full packages and every delta newer than the oldest kept full;
    rewrite releases.win.json, assets.win.json and RELEASES (when present) without the dropped packages, then
    delete them. Setup.exe / Portable.zip are not touched. Prints one line with the count and bytes freed."""
    feed = _folder(feed, "prune")
    pkgs = []  # (version key, kind, path)
    for p in feed.iterdir():
        m = _PKG_RE.match(p.name)
        if m and p.is_file():
            pkgs.append((_version_key(m.group(1)), m.group(2).lower(), _child(feed, p.name, "prune")))
    fulls = sorted({k for k, kind, _ in pkgs if kind == "full"}, reverse=True)[:keep]
    if not fulls:
        print(f"prune: no full package in {feed}, nothing deleted", flush=True)
        return
    oldest = min(fulls)
    drop = [p for k, kind, p in pkgs if (kind == "full" and k not in fulls) or (kind == "delta" and k <= oldest)]
    dropped = {p.name.lower() for p in drop}

    def gone(name) -> bool:
        return isinstance(name, str) and Path(name).name.lower() in dropped

    # Indexes first: if a delete then fails, no index lists a missing package.
    releases = feed / "releases.win.json"
    if dropped and releases.is_file():
        text, bom = _read_index(releases)
        data = json.loads(text)
        assets = data.get("Assets") if isinstance(data, dict) else None
        if isinstance(assets, list):
            left = [a for a in assets if not (isinstance(a, dict) and gone(a.get("FileName")))]
            if len(left) != len(assets):
                data["Assets"] = left
                _write_index(releases, _dump_like(data, text), bom)
    assets_path = feed / "assets.win.json"
    if dropped and assets_path.is_file():
        text, bom = _read_index(assets_path)
        data = json.loads(text)
        if isinstance(data, list):
            left = [a for a in data if not (isinstance(a, dict) and gone(a.get("RelativeFileName")))]
            if len(left) != len(data):
                _write_index(assets_path, _dump_like(left, text), bom)
    legacy = feed / "RELEASES"
    if dropped and legacy.is_file():
        text, bom = _read_index(legacy)
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.split(newline)
        left = [ln for ln in lines if not (len(ln.split()) >= 2 and gone(ln.split()[1]))]
        if len(left) != len(lines):
            _write_index(legacy, newline.join(left), bom)
    sums = feed / SHA256SUMS
    if dropped and sums.is_file():
        text, bom = _read_index(sums)
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.split(newline)
        left = [ln for ln in lines if not (len(ln.split(None, 1)) == 2 and gone(ln.split(None, 1)[1].strip()))]
        if len(left) != len(lines):
            _write_index(sums, newline.join(left), bom)
    freed = 0
    for p in drop:
        p = _child(feed, p.name, "prune")  # never a delete outside the feed folder
        freed += p.stat().st_size
        p.unlink()
    n_full = sum(1 for p in drop if p.name.lower().endswith("-full.nupkg"))
    print(f"prune: deleted {len(drop)} packages ({n_full} full, {len(drop) - n_full} delta), freed {freed} bytes "
          f"({freed / 1e6:.0f} MB); kept the newest {len(fulls)} full in {feed}", flush=True)


def _folder(path, what: str) -> Path:
    """`path` as an existing folder, resolved; refuses an empty or "." path (an empty variable
    upstream never turns into the current directory)."""
    raw = str(path if path is not None else "").strip()
    if raw in ("", "."):
        raise SystemExit(f"{what}: refuse empty folder path {path!r}")
    real = Path(os.path.realpath(os.path.abspath(raw)))
    if not real.is_dir():
        raise SystemExit(f"{what}: refuse {raw}: not a folder")
    return real


def _child(folder: Path, name: str, what: str) -> Path:
    """<folder>/<name> when `name` is one plain file name that resolves directly inside `folder`, else refused."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or Path(name).name != name:
        raise SystemExit(f"{what}: refuse file name {name!r}")
    path = Path(folder) / name
    if Path(os.path.realpath(os.path.abspath(path))).parent != Path(folder):
        raise SystemExit(f"{what}: refuse {path}: outside {folder}")
    return path


def _sha256(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _newest_full(names) -> tuple[int, ...] | None:
    keys = [_version_key(m.group(1)) for m in map(_PKG_RE.match, names) if m and m.group(2).lower() == "full"]
    return max(keys) if keys else None


PREVIOUS_PREFIX = "previous-"  # a kept installer is previous-<PACK_ID>-<version or stamp>-win-<kind>


def previous_name(name: str, tag: str) -> str:
    """`BackpostApp-win-Setup.exe` + tag `0.1.5560` -> `previous-BackpostApp-0.1.5560-win-Setup.exe`. The name never
    matches newest_setup's `<PACK_ID>*Setup*.exe` glob or the package pattern, so no tool takes it for the new one."""
    head = f"{PACK_ID}-win-"
    if not name.startswith(head) or not re.fullmatch(r"[0-9A-Za-z.-]+", tag or ""):
        raise SystemExit(f"promote: refuse previous-name for {name!r} tag {tag!r}")
    return f"{PREVIOUS_PREFIX}{PACK_ID}-{tag}-win-{name[len(head):]}"


def keep_previous(feed: Path, names, version: str | None, *, now: float | None = None) -> list[Path]:
    """Before promote overwrites the fixed-name installers, copy each one the feed holds to
    previous_name(name, version) beside it (version: the feed's newest full, the release that Setup installs; else a
    yyyymmdd-HHMMSS stamp), then check the copy's size and sha256. Never overwrites, moves or deletes anything: a
    kept copy with the same bytes is reused, one with other bytes is refused. A missing previous file is not an
    error. Returns the kept copies."""
    feed = _folder(feed, "promote")
    tag = version or time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    kept = []
    for name in names:
        src = _child(feed, name, "promote")
        if not src.is_file():
            print(f"promote: no previous {name} in the feed: nothing to keep", flush=True)
            continue
        dst = _child(feed, previous_name(name, tag), "promote")
        want, size = _sha256(src), src.stat().st_size
        if dst.exists():
            if not dst.is_file() or _sha256(dst) != want:
                raise SystemExit(f"promote: refuse {dst.name} exists with other bytes than the feed's {name}")
            print(f"promote: previous {name} already kept as {dst.name} (sha256 {want[:12]})", flush=True)
            kept.append(dst)
            continue
        shutil.copyfile(src, dst)
        got, got_size = _sha256(dst), dst.stat().st_size
        if got != want or got_size != size:
            raise SystemExit(f"promote: FAILED keeping {name}: {dst.name} has other bytes "
                             f"({got_size} bytes, sha256 {got[:12]}; want {size}, {want[:12]}); nothing overwritten")
        print(f"promote: kept the previous installer as {dst.name} ({size} bytes, sha256 {want[:12]})", flush=True)
        kept.append(dst)
    return kept


def promote(staging, feed=FEED, *, copy=shutil.copyfile) -> list[str]:
    """Copy a tested staging build into the feed unchanged.
    Copies, through copy(staging / name, feed / name): every *-full/-delta.nupkg the feed does not hold yet
    (fulls first), then Setup.exe, Portable.zip and SHA256SUMS.txt, then RELEASES, releases.win.json and
    assets.win.json last; each copy is checked byte-equal (sha256) and printed as one line; then
    prune_feed(feed, FEED_KEEP). Refuses before any copy when staging lacks Setup, Portable, SHA256SUMS.txt or an
    index, when staging's indexes do not list every package it holds or list one it lacks, when the staging release
    is not newer than the feed's newest full, when the feed holds a package of the same name with other bytes, when
    staging holds a task build (task_folder_refusal), or when a full package of staging holds another version than
    its name, two full packages share a version, or staging's Setup or Portable holds another build than its newest
    full package (downloads_refusal).
    After those checks and before the first copy, keep_previous copies the feed's Setup and Portable to versioned
    names beside them (the rollback installer). Returns the names copied, in order."""
    staging_dir, feed_dir = Path(staging), Path(feed)
    real_staging, real_feed = _folder(staging, "promote"), _folder(feed, "promote")
    if real_staging == real_feed:
        raise SystemExit(f"promote: refuse staging and feed are the same folder: {real_staging}")
    refusal = task_folder_refusal(real_staging, "promote")
    if refusal:
        raise SystemExit(refusal)
    held = sorted(p.name for p in real_staging.iterdir() if p.is_file() and _PKG_RE.match(p.name))
    setup, portable = f"{PACK_ID}-win-Setup.exe", f"{PACK_ID}-win-Portable.zip"
    index = ("RELEASES", "releases.win.json", "assets.win.json")
    missing = [n for n in (setup, portable, SHA256SUMS, *index) if not (real_staging / n).is_file()]
    if missing or not held:
        raise SystemExit(f"promote: refuse staging {real_staging} without {', '.join(missing) or '*.nupkg'}")
    try:
        listed = {Path(a["FileName"]).name
                  for a in json.loads(_read_index(real_staging / "releases.win.json")[0])["Assets"]}
        listed_assets = {Path(a["RelativeFileName"]).name
                         for a in json.loads(_read_index(real_staging / "assets.win.json")[0])}
        legacy = {ln.split()[1] for ln in _read_index(real_staging / "RELEASES")[0].splitlines()
                  if len(ln.split()) >= 2}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SystemExit(f"promote: refuse unreadable staging index: {type(exc).__name__}: {exc}")
    unlisted = sorted(set(held) - listed)
    if unlisted:
        raise SystemExit(f"promote: refuse staging releases.win.json does not list {', '.join(unlisted)}")
    lacking = sorted(n for n in listed | legacy | {n for n in listed_assets if n.lower().endswith(".nupkg")}
                     if n not in held)
    if lacking:
        raise SystemExit(f"promote: refuse staging indexes list packages staging lacks: {', '.join(lacking)}")
    in_feed = {p.name for p in real_feed.iterdir() if p.is_file()}
    new_ver, feed_ver = _newest_full(held), _newest_full(in_feed)
    if new_ver is None or (feed_ver is not None and new_ver <= feed_ver):
        raise SystemExit(f"promote: refuse staging release {'.'.join(map(str, new_ver or ())) or '(no full)'} is "
                         f"not newer than the feed's newest {'.'.join(map(str, feed_ver or ()))}")
    for name in held:
        if name in in_feed and _sha256(real_feed / name) != _sha256(real_staging / name):
            raise SystemExit(f"promote: refuse {name} is in the feed with other bytes")
    refusal = downloads_refusal(real_staging, "promote")
    if refusal:
        raise SystemExit(refusal)
    new = sorted((n for n in held if n not in in_feed), key=lambda n: (_PKG_RE.match(n).group(2).lower() != "full", n))
    order = new + [setup, portable, SHA256SUMS, *index]
    for name in order:  # every derived path checked before the first copy
        _child(real_staging, name, "promote")
        _child(real_feed, name, "promote")
    keep_previous(real_feed, (setup, portable), ".".join(map(str, feed_ver)) if feed_ver else None)
    copied = []
    for name in order:
        copy(staging_dir / name, feed_dir / name)
        want, got = _sha256(real_staging / name), _sha256(real_feed / name)
        if want != got:
            raise SystemExit(f"promote: FAILED {name} copied with other bytes (sha256 {got[:12]} != {want[:12]})")
        copied.append(name)
        print(f"promote: copied {name} ({(real_feed / name).stat().st_size} bytes, sha256 {want[:12]})", flush=True)
    prune_feed(real_feed, FEED_KEEP)
    return copied


GITHUB_UPLOAD_NOTE = "upload-command.txt"


def _inside(path: Path, folder: Path) -> bool:
    real = Path(os.path.realpath(os.path.abspath(path)))
    base = Path(os.path.realpath(os.path.abspath(folder)))
    return real == base or real.is_relative_to(base)


def github_stage(staging, out_dir, *, feed=FEED, onedir=ONEDIR, repo: str | None = None) -> list[str]:
    """Stage the files a GitHub release needs from a `pack` output folder into <out_dir>\\<version>\\ and write
    upload-command.txt there: the `vpk upload github` line the owner runs (a draft release, tag v<version>). Copies
    the release's full package, its delta when present, Setup, Portable.zip, SHA256SUMS.txt, RELEASES and
    assets.win.json when present, and releases.win.json last; each copy is checked byte-equal (sha256). Runs nothing,
    uploads nothing. Refuses an out_dir inside the feed or the onedir, a staging without releases.win.json, a full
    package, a Setup, a Portable.zip or SHA256SUMS.txt, a SHA256SUMS.txt without the one right sha256 line of
    Setup and of Portable.zip, a task build (task_folder_refusal: any package of the staging has a patch of
    TASK_PATCH_MIN or more), a full package that holds another version than its name, two full packages of one
    version, a Setup or Portable.zip that holds another build than the newest full package (downloads_refusal), and
    a version folder that already holds files. Refuses first while the feed address is a placeholder (its upload
    line and the app's update feed would point nowhere), unless a valid `repo` (`https://github.com/<owner>/<repo>`)
    is given for a test repository. Returns the names staged."""
    target_repo = None
    if repo is not None:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from backpost import update_feed
        target_repo = update_feed.parse_github_repo(repo)
        if target_repo is None:
            raise SystemExit(f"github-stage: refuse: invalid repository address {repo!r} "
                             f"(want https://github.com/<owner>/<repo>)")
    else:
        feed_address = feed_placeholder()
        if feed_address:
            raise SystemExit(f"github-stage: refuse: {feed_address}")
    real_staging = _folder(staging, "github-stage")
    refusal = task_folder_refusal(real_staging, "github-stage")
    if refusal:
        raise SystemExit(refusal)
    raw = str(out_dir if out_dir is not None else "").strip()
    if raw in ("", "."):
        raise SystemExit(f"github-stage: refuse empty output folder {out_dir!r}")
    out = Path(os.path.realpath(os.path.abspath(raw)))
    for folder, what in ((feed, "the update feed"), (onedir, "the onedir")):
        if _inside(out, folder):
            raise SystemExit(f"github-stage: refuse {out}: inside {what} {folder}")
    if _inside(out, real_staging):
        raise SystemExit(f"github-stage: refuse {out}: inside the staging folder {real_staging}")
    fulls = {}
    for p in real_staging.iterdir():
        m = _PKG_RE.match(p.name)
        if p.is_file() and m:
            fulls.setdefault(m.group(1), {})[m.group(2).lower()] = p.name
    with_full = [v for v, kinds in fulls.items() if "full" in kinds]
    setup, portable = f"{PACK_ID}-win-Setup.exe", f"{PACK_ID}-win-Portable.zip"
    missing = [n for n in ("releases.win.json", setup, portable, SHA256SUMS) if not (real_staging / n).is_file()]
    if missing or not with_full:
        raise SystemExit(f"github-stage: refuse staging {real_staging} without "
                         f"{', '.join(missing + ([] if with_full else ['*-full.nupkg']))}")
    for name in (setup, portable):  # the two downloads a user checks by hand against the list
        listed, held = _sha256sums_digest(real_staging / SHA256SUMS, name, "github-stage"), _sha256(real_staging / name)
        if listed.lower() != held:
            raise SystemExit(f"github-stage: refuse: {SHA256SUMS} lists {name} with sha256 {listed[:12]}, "
                             f"the file has {held[:12]}")
    refusal = downloads_refusal(real_staging, "github-stage")
    if refusal:
        raise SystemExit(refusal)
    ver = max(with_full, key=_version_key)
    kinds = fulls[ver]
    names = [kinds["full"]] + ([kinds["delta"]] if "delta" in kinds else [])
    names += [setup, portable, SHA256SUMS]
    names += [n for n in ("RELEASES", "assets.win.json") if (real_staging / n).is_file()]
    names.append("releases.win.json")
    dest = out / ver
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise SystemExit(f"github-stage: refuse {dest}: already holds files (nothing overwritten)")
    for name in names:  # every derived path checked before the first copy
        _child(real_staging, name, "github-stage")
    dest.mkdir(parents=True, exist_ok=True)
    for name in names:
        target = _child(dest, name, "github-stage")
        shutil.copyfile(real_staging / name, target)
        want, got = _sha256(real_staging / name), _sha256(target)
        if want != got:
            raise SystemExit(f"github-stage: FAILED {name} copied with other bytes (sha256 {got[:12]} != {want[:12]})")
        print(f"github-stage: staged {name} ({target.stat().st_size} bytes, sha256 {want[:12]})", flush=True)
    notes = _child(dest, RELEASE_NOTES, "github-stage")
    notes.write_text(release_notes(ver, dest, names), encoding="utf-8", newline="\n")
    print(f"github-stage: wrote {notes} (the draft release's text, with the SHA256 of each file uploaded as staged)",
          flush=True)
    note = _child(dest, GITHUB_UPLOAD_NOTE, "github-stage")
    note.write_text(github_upload_command(dest, ver, repo=target_repo) + "\n", encoding="utf-8", newline="\n")
    print(f"github-stage: wrote {note} (nothing uploaded; the owner runs it)", flush=True)
    return names


RELEASE_NOTES = "release-notes.md"  # the draft release's body; `vpk upload github` has no notes option
CHANGELOG = ROOT / "CHANGELOG.md"


def changelog_section(ver: str, changelog: Path | None = None) -> str | None:
    """The body under CHANGELOG.md's `## [<ver>]` (or `## <ver>`) heading up to the next `## ` heading, stripped;
    None when the file or the heading is missing or the body is empty."""
    path = Path(changelog) if changelog is not None else CHANGELOG
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    head = re.compile(rf"##\s+\[?v?{re.escape(ver)}\]?(\s.*)?")
    for i, line in enumerate(lines):
        if head.fullmatch(line.strip()):
            body = []
            for rest in lines[i + 1:]:
                if rest.startswith("## "):
                    break
                body.append(rest)
            return "\n".join(body).strip() or None
    return None


# `vpk upload github` writes its own RELEASES and releases.win.json (the staged copies' size and hash do not hold
# on the release page) and uploads no assets.win.json: the notes give none of the three a row.
UPLOAD_WRITES = ("RELEASES", "releases.win.json")
NOT_UPLOADED = ("assets.win.json",)
UPLOAD_WRITES_LINE = "The upload writes its own RELEASES and releases.win.json, so they have no row here."


def release_notes(ver: str, folder: Path, names, changelog: Path | None = None) -> str:
    """The release text for a staged folder: the title, the CHANGELOG.md section of `ver` (else its
    `[Unreleased]` section, else a pointer to CHANGELOG.md), then one table row per staged file the upload puts on
    GitHub as staged: name, size in bytes, SHA256 of the staged copy. RELEASES and releases.win.json (the upload
    writes its own) and assets.win.json (not uploaded) get no row; one line names the two the upload writes."""
    folder = Path(folder)
    section = (changelog_section(ver, changelog) or changelog_section("Unreleased", changelog)
               or "See CHANGELOG.md for the changes in this release.")
    rows = [f"| {name} | {(folder / name).stat().st_size} | `{_sha256(folder / name)}` |" for name in names
            if name not in UPLOAD_WRITES + NOT_UPLOADED]
    return "\n".join([f"# {PACK_TITLE} {ver}", "", section, "", "## Files", "",
                      "| File | Size (bytes) | SHA256 |", "|---|---:|---|", *rows, "", UPLOAD_WRITES_LINE, "",
                      "Check a download in PowerShell: `Get-FileHash <file> -Algorithm SHA256`.", ""])


def github_upload_command(folder: Path, ver: str, repo: str | None = None) -> str:
    """The `vpk upload github` line for a staged folder (from `vpk upload github --help`: --outputDir, --repoUrl, --token,
    --releaseName, --tag; no --publish, so the release is a draft; no --pre). The token comes from the
    GITHUB_TOKEN environment variable at run time (PowerShell syntax); nothing here reads or stores a token.
    Optional `repo` targets another GitHub repository (https://github.com/<owner>/<repo>); default is GITHUB_REPO."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backpost import update_feed
    if repo is not None:
        target = update_feed.parse_github_repo(repo)
        if target is None:
            raise ValueError(f"invalid GitHub repository address: {repo!r}")
    else:
        target = update_feed.GITHUB_REPO
    return (f'vpk upload github --outputDir "{folder}" --repoUrl {target} '
            f'--token $env:GITHUB_TOKEN --releaseName "{PACK_TITLE} {ver}" --tag v{ver}')


# --- install ---------------------------------------------------------------------------------------------
INSTALL_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / PACK_ID
SETUP_TIMEOUT = 600.0  # seconds a single silent Setup run may take

# Start Setup through WMI Win32_Process.Create with a hidden Win32_ProcessStartup (the Setup is then a child of
# WmiPrvSE, not of this console / job object), wait for that pid, print its exit code as JSON. A silent Setup closes
# the app and does not start it again: install() starts it after, through start_app_wmi, when it ran before (ship
# installs with start=False and starts it itself).
_PS_RUN_SETUP = r"""
$ErrorActionPreference = 'Stop'
$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow = [uint16]0}
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $env:BACKPOST_SETUP_CMD; ProcessStartupInformation = $startup}
if ($r.ReturnValue -ne 0) { @{error = "Win32_Process.Create returned $($r.ReturnValue)"} | ConvertTo-Json -Compress; exit 0 }
$p = $null
try { $p = [System.Diagnostics.Process]::GetProcessById([int]$r.ProcessId); $null = $p.Handle } catch { }
if ($p -eq $null) { @{pid = $r.ProcessId; code = $null} | ConvertTo-Json -Compress; exit 0 }
if (-not $p.WaitForExit([int]$env:BACKPOST_SETUP_TIMEOUT_MS)) {
    @{pid = $r.ProcessId; error = 'timeout'} | ConvertTo-Json -Compress; exit 0 }
@{pid = $r.ProcessId; code = $p.ExitCode} | ConvertTo-Json -Compress
"""

# the one list of the app's process images; app_running_from (the install's wait) and tools/replica.py
# (PROCESS_IMAGES: owner guard, app and engine pids, stops) all derive from it.
APP_IMAGES = EXES
_PS_APP_PIDS = ("\n$names = \"" + " OR ".join(f"Name='{n}'" for n in APP_IMAGES) + "\"\n"
                "@(Get-CimInstance -ClassName Win32_Process -Filter $names | ForEach-Object { $_.ExecutablePath }) "
                "| ConvertTo-Json -Compress\n")


# Start the app through WMI Win32_Process.Create with a normal (visible) window, outside this console's job
# object; print the created pid as JSON.
_PS_START_APP = r"""
$ErrorActionPreference = 'Stop'
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine = $env:BACKPOST_APP_CMD}
if ($r.ReturnValue -ne 0) { @{error = "Win32_Process.Create returned $($r.ReturnValue)"} | ConvertTo-Json -Compress; exit 0 }
@{pid = $r.ProcessId} | ConvertTo-Json -Compress
"""


def _powershell(script: str, env: dict | None = None, timeout: float = 60.0) -> str:
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})},
                          creationflags=flags)
    if done.returncode != 0:
        raise RuntimeError(f"powershell failed ({done.returncode}): {done.stderr.strip()[:500]}")
    return done.stdout.strip()


def run_setup_wmi(setup: Path, timeout: float = SETUP_TIMEOUT) -> int | None:
    """Run Setup silently via WMI (hidden window), wait for that pid to exit; return its exit code (None if the
    process exited before its handle could be opened)."""
    out = _powershell(_PS_RUN_SETUP, env={"BACKPOST_SETUP_CMD": f'"{Path(setup)}" --silent',
                                          "BACKPOST_SETUP_TIMEOUT_MS": str(int(timeout * 1000))},
                      timeout=timeout + 60)
    data = json.loads(out.splitlines()[-1]) if out else {}
    if data.get("error"):
        raise RuntimeError(f"Setup run failed: {data['error']} ({setup})")
    return data.get("code")


def installed_version(install_dir: Path = INSTALL_DIR) -> str | None:
    """Installed version from <install>/current/sq.version (nuspec XML <version>), None if missing/unreadable."""
    path = install_dir / "current" / "sq.version"
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "version" and el.text:
            return el.text.strip()
    return None


def app_running_from(install_dir: Path = INSTALL_DIR) -> bool:
    """True while an APP_IMAGES exe runs from the install folder."""
    out = _powershell(_PS_APP_PIDS)
    paths = json.loads(out) if out else []
    if isinstance(paths, str):
        paths = [paths]
    base = os.path.normcase(str(install_dir.resolve()))
    return any(p and os.path.normcase(str(p)).startswith(base + os.sep) for p in paths)


def start_app_wmi(install_dir: Path = INSTALL_DIR) -> int | None:
    """Start <install_dir>/Backpost.exe (the Velopack stub; both update paths write it) via WMI Win32_Process.Create, visible window.
    Returns the created pid; raises RuntimeError when WMI refuses."""
    out = _powershell(_PS_START_APP, env={"BACKPOST_APP_CMD": f'"{Path(install_dir) / MAIN_EXE}"'})
    data = json.loads(out.splitlines()[-1]) if out else {}
    if data.get("error"):
        raise RuntimeError(f"app start failed: {data['error']} ({install_dir})")
    return data.get("pid")


def install_with_retry(setup, expected: str, *, run_setup: Callable, read_version: Callable,
                       app_running: Callable, sleep: Callable, clock: Callable, wait_timeout: float = 60.0,
                       poll: float = 1.0) -> str:
    """Run Setup; if the installed version is not `expected`, wait (up to wait_timeout) until the old app has
    exited, then run Setup once more. Returns the installed version or raises RuntimeError naming both versions.
    At the wait deadline Setup still runs once more."""
    installed = None
    for attempt in (1, 2):
        if attempt == 2:
            deadline = clock() + wait_timeout
            while app_running():
                if clock() >= deadline:
                    print(f"install: old app still running after {wait_timeout:.0f} s, retrying anyway", flush=True)
                    break
                sleep(poll)
        code = run_setup(setup)
        installed = read_version()
        print(f"install: attempt {attempt} exit code {code} installed {installed} (expected {expected})", flush=True)
        if installed == expected:
            print(f"install: OK {installed}", flush=True)
            return installed
    raise RuntimeError(f"install failed: installed version {installed}, expected {expected} (after 2 attempts)")


def newest_setup(feed: Path = FEED) -> Path:
    setups = sorted(feed.glob(f"{PACK_ID}*Setup*.exe"), key=lambda p: p.stat().st_mtime)
    if not setups:
        raise SystemExit(f"no {PACK_ID}*Setup*.exe in {feed}")
    return setups[-1]


def feed_version(feed: Path) -> str:
    """Version of the newest full package in the feed (<PACK_ID>-<version>-full.nupkg)."""
    pkgs = sorted(feed.glob(f"{PACK_ID}-*-full.nupkg"), key=lambda p: p.stat().st_mtime)
    for pkg in reversed(pkgs):
        m = re.match(rf"{re.escape(PACK_ID)}-(.+?)(?:-win)?-full\.nupkg$", pkg.name)
        if m:
            return m.group(1)
    raise SystemExit(f"cannot tell the package version from {feed}; pass --version")


REPLICA_ROOT = DATA_DIR / "replica"
GATE_EXIT = 3  # a release check refusal
FAST_TESTS = ("-m", "pytest", "-q", "-m", "not slow")  # the fast tier, run by this Python (the repo .venv)
FAST_TESTS_TIMEOUT = 3600
# pytest reads these from the environment: options (-k, -o ...) and plugins that can leave tests out of the fast run
PYTEST_ENV_OPTIONS = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")


def fast_tests_env() -> dict:
    """This process's environment for the fast run, without PYTEST_ENV_OPTIONS: the run is the whole fast tier."""
    return {k: v for k, v in os.environ.items() if k.upper() not in PYTEST_ENV_OPTIONS}


def pytest_temp_parent() -> Path:
    """%LOCALAPPDATA%\\Temp, made when missing: the parent of the fast run's --basetemp folder. Without --basetemp
    pytest puts its temp folders under TEMP. A task runner can set TEMP under %APPDATA%; there the replica Startup
    guard (app_settings.startup_isolated) refuses the test sandbox, and a fast test fails."""
    parent = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Temp"
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def release_checks(root: Path = ROOT, run=subprocess.run) -> str | None:
    """The three checks a release needs, run on `root`: the fast tests
    (`python -m pytest -q -m "not slow" --basetemp <folder>`; the folder is a new one under pytest_temp_parent,
    removed after the run), then `npm run typecheck` and `npm run build` in ui/ (ui_build_steps, with `npm ci` first
    when needed). None when all pass, else one refusal line that names the first check that failed. The fast
    tests run with fast_tests_env, so they are the whole fast tier. `run` is subprocess.run or a fake with its
    signature."""
    root = Path(root)
    print("release checks: fast tests, ui typecheck, ui build", flush=True)
    try:
        # A folder still in use after the run (a child a test left running) is no reason to refuse the release:
        # the cleanup error is let pass, and the line below names the folder left behind.
        with tempfile.TemporaryDirectory(prefix="backpost-release-checks-", dir=pytest_temp_parent(),
                                         ignore_cleanup_errors=True) as base:
            res = run([sys.executable, *FAST_TESTS, "--basetemp", base], cwd=root, capture_output=True, text=True,
                      encoding="utf-8", errors="replace", timeout=FAST_TESTS_TIMEOUT, env=fast_tests_env())
    except subprocess.TimeoutExpired:
        return f"release checks: refused: fast tests timed out after {FAST_TESTS_TIMEOUT} s"
    except OSError as exc:
        return f"release checks: refused: fast tests: {exc}"
    if Path(base).exists():
        print(f"release checks: could not remove the fast tests' temp folder {base}", flush=True)
    if res.returncode != 0:
        out = ((res.stdout or "") + (res.stderr or "")).strip().splitlines()
        return f"release checks: refused: fast tests exit {res.returncode}: {(out[-1] if out else 'no output')[-200:]}"
    why = _ui_rule().ui_build_steps(root / "ui", run=run)
    if why:
        return f"release checks: refused: {why}"
    return None


def _newest_version(feed: Path) -> str | None:
    found = [m.group(1) for m in (re.match(rf"{re.escape(PACK_ID)}-(\d+(?:\.\d+)*)(?:-win)?-full\.nupkg$", p.name)
                                  for p in Path(feed).glob(f"{PACK_ID}-*-full.nupkg")) if m]
    return max(found, key=lambda v: tuple(int(x) for x in v.split(".")), default=None)


# placeholders a public release must not carry. The feed address is backpost/update_feed.py's is_placeholder()
# rule; in the tree a placeholder is the placeholder owner before a repo name or a <..._URL> stand-in (README images).
# tools/public_scan_rules.json rule `placeholder` holds the same pattern for the public cut (Python syntax there).
PLACEHOLDER_GREP = r"(^|[^A-Za-z0-9_])OWNER/[A-Za-z0-9_.-]|<[A-Z][A-Z0-9_]*_URL>"


def feed_placeholder() -> str | None:
    """One line when the public feed address (backpost/update_feed.py GITHUB_REPO) is a placeholder, else
    None. Runs nothing."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backpost import update_feed
    if update_feed.is_placeholder(update_feed.GITHUB_REPO):
        return (f"the feed address {update_feed.GITHUB_REPO!r} is a placeholder; set PUBLIC_REPO in "
                "backpost/update_feed.py")
    return None


def tree_placeholders(root: Path = ROOT, run=subprocess.run) -> list[str]:
    """`path:line` of every line of a tracked text file at `root` that holds a placeholder (PLACEHOLDER_GREP,
    `git grep`); [] when none. A git failure (also a folder that is no repository) is one line, so a caller still
    refuses."""
    try:
        res = run(["git", "-c", "grep.fallbackToNoIndex=false", "grep", "-n", "-I", "-E", "-e", PLACEHOLDER_GREP],
                  cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"git grep failed: {exc}"]
    if res.returncode == 1:
        return []
    if res.returncode != 0:
        return [f"git grep failed: {(res.stderr or '').strip()}"]
    return [":".join(line.split(":", 2)[:2]) for line in (res.stdout or "").splitlines() if line.strip()]


def msix_shadow_dirs(local_appdata: Path | None = None) -> list[Path]:
    """Package-private MSIX copies of the install folder (<local_appdata>/Packages/*/LocalCache/Local/<PACK_ID>).
    A process inside such a package (a packaged desktop app, for example) reads that copy instead of INSTALL_DIR."""
    if local_appdata is None:
        local_appdata = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return sorted(p for p in Path(local_appdata).glob(f"Packages/*/LocalCache/Local/{PACK_ID}") if p.is_dir())


def install(setup: Path, expected: str, start: bool = True) -> int:
    print(f"install: {setup} -> {expected}", flush=True)
    refusal = setup_refusal(setup, expected)
    if refusal:
        print(refusal, flush=True)
        return 1
    shadows = msix_shadow_dirs()
    for shadow in shadows:  # never delete or move it: owner data
        print(f"install: FAILED stale package-private copy {shadow} shadows {INSTALL_DIR}; move it out of the "
              f"package folder (keep it: owner data) and re-run", flush=True)
    if shadows:
        return 1
    was_running = app_running_from()  # silent Setup closes the app and does not start it again
    try:
        install_with_retry(setup, expected, run_setup=run_setup_wmi, read_version=installed_version,
                           app_running=app_running_from, sleep=time.sleep, clock=time.monotonic)
    except RuntimeError as exc:
        print(f"install: FAILED {exc}", flush=True)
        return 1
    if was_running and start:
        try:
            pid = start_app_wmi(INSTALL_DIR)
            print(f"install: started Backpost (pid {pid})", flush=True)
        except Exception as exc:  # the install itself succeeded
            print(f"install: could not start Backpost: {exc}", flush=True)
    return 0


# --- owner database backup before an install -------------------------------------------
BACKUP_TABLES = ("games", "stat_values", "moments")


def _db_name() -> str:
    """The database file name (backpost/brand.py DB_NAME)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backpost import brand
    return brand.DB_NAME


def owner_db_path() -> Path:
    """The live database: <owner data root>\\backpost.db (settings.json's folder, else this tool's checkout ROOT)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backpost import frozen
    return Path(frozen.real_data_root(ROOT)) / _db_name()


def _ro(path: Path):
    import sqlite3
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def _counts(con) -> dict:
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: (con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] if t in have else None)
            for t in BACKUP_TABLES}


def backup_owner_db(dest, release: int, *, source=None, today: str | None = None) -> Path:
    """`--backup-owner-db DEST --release N`: the SQLite backup API from the live database (a read-only
    connection: nothing written there) to DEST\\backpost.db.pre-r<N>-<yyyymmdd>. Refuses a missing or relative
    DEST, a missing source and an existing copy (never overwrites). Then PRAGMA quick_check on the copy and the row
    counts of BACKUP_TABLES for source and copy, printed; SystemExit when the check or a count differs. Returns the
    copy."""
    import sqlite3
    raw = str(dest if dest is not None else "").strip()
    if not raw or not os.path.isabs(raw):
        raise SystemExit(f"backup: refuse destination {dest!r}: give an absolute folder")
    folder = _folder(raw, "backup")
    if not isinstance(release, int) or isinstance(release, bool) or release <= 0:
        raise SystemExit(f"backup: refuse release number {release!r}")
    src = Path(source) if source is not None else owner_db_path()
    if not src.is_file():
        raise SystemExit(f"backup: refuse: no database at {src}")
    stamp = today or time.strftime("%Y%m%d")
    if not re.fullmatch(r"\d{8}", stamp):
        raise SystemExit(f"backup: refuse date {stamp!r}")
    copy = _child(folder, f"{_db_name()}.pre-r{release}-{stamp}", "backup")
    if os.path.lexists(copy) or os.path.lexists(str(copy) + "-wal") or os.path.lexists(str(copy) + "-journal"):
        raise SystemExit(f"backup: refuse {copy} exists: nothing overwritten")
    if Path(os.path.realpath(src)) == Path(os.path.realpath(copy)):
        raise SystemExit(f"backup: refuse source and copy are the same file: {src}")
    print(f"backup: {src} -> {copy} (SQLite backup API, source read only)", flush=True)
    source_con = _ro(src)
    try:
        target = sqlite3.connect(copy)  # absence checked above; sqlite3 makes the file
        try:
            source_con.backup(target)
        finally:
            target.close()
        before = _counts(source_con)
    finally:
        source_con.close()
    check_con = _ro(copy)
    try:
        check = check_con.execute("PRAGMA quick_check").fetchone()[0]
        after = _counts(check_con)
    finally:
        check_con.close()
    for table in BACKUP_TABLES:
        print(f"backup: {table}: source {before[table]}, copy {after[table]}", flush=True)
    print(f"backup: quick_check {check}; {copy.stat().st_size} bytes", flush=True)
    if check != "ok":
        raise SystemExit(f"backup: FAILED quick_check of {copy}: {check}")
    if before != after:
        raise SystemExit(f"backup: FAILED row counts differ: source {before}, copy {after}")
    print(f"backup: OK {copy}", flush=True)
    return copy


# --- one-command ship (release.md steps 3a, 4, 5 and the close and relaunch around them) ------------------
SHIP_STAGING = REPLICA_ROOT / "staging"
SHIP_BACKUP_ENV = "BACKPOST_BACKUP_DIR"  # the owner database backup folder for --ship (release.md step 3a)
SHIP_BACKUP_DEFAULT = Path(os.environ.get("USERPROFILE") or str(Path.home())) / "OneDrive" / "BackpostBackup-manual"


def _app_module():
    """backpost.app of this tree (its quit message, the sender, the target's key folder and pipe, and the
    app's own engine wait on Quit)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backpost import app
    return app


APP_CLOSE_MARGIN = 15.0  # s the close waits beyond the app's own engine stop on a quit


def app_close_wait() -> float:
    """s for the app to end after the quit (or CloseMainWindow), and again after Stop-Process. On a quit the app
    stops its engine for up to backpost.app.QUIT_ENGINE_SECONDS, then closes its window and exits; the close waits
    that plus APP_CLOSE_MARGIN (45 s), so an app inside its own clean stop is never hard-stopped. Read at call time
    from this tree's app (a module-level import would break the public tree's ui build, which has no backpost/)."""
    return _app_module().QUIT_ENGINE_SECONDS + APP_CLOSE_MARGIN


RL_IMAGE = "RocketLeague.exe"

# The pids of the app images (APP_IMAGES) and of Rocket League, with their paths, as JSON [{pid, name, path}].
_PS_PROCS = ("\n$names = \"" + " OR ".join(f"Name='{n}'" for n in (*APP_IMAGES, RL_IMAGE)) + "\"\n"
             "@(Get-CimInstance -ClassName Win32_Process -Filter $names | ForEach-Object { "
             "@{pid = [int]$_.ProcessId; name = $_.Name; path = $_.ExecutablePath} }) | ConvertTo-Json -Compress\n")
# release.md: close the app by its exact pid, never by name; CloseMainWindow is the fallback after the pipe quit.
_PS_CLOSE = r"""
$ErrorActionPreference = 'Stop'
$p = $null
try { $p = Get-Process -Id ([int]$env:BACKPOST_CLOSE_PID) } catch { @{gone = $true} | ConvertTo-Json -Compress; exit 0 }
@{gone = $false; sent = $p.CloseMainWindow()} | ConvertTo-Json -Compress
"""
_PS_STOP = r"""
$ErrorActionPreference = 'Stop'
try { Stop-Process -Id ([int]$env:BACKPOST_CLOSE_PID) -Force } catch { }
@{done = $true} | ConvertTo-Json -Compress
"""


def processes() -> list[dict]:
    """[{pid, name, path}] of the running app images and Rocket League (CIM, read only)."""
    out = _powershell(_PS_PROCS)
    data = json.loads(out) if out else []
    return [data] if isinstance(data, dict) else list(data or [])


def _inside_norm(path, folder) -> bool:
    return bool(path) and os.path.normcase(os.path.abspath(str(path))).startswith(
        os.path.normcase(os.path.abspath(str(folder))).rstrip("\\/") + os.sep)


def rl_pids(procs) -> list[int]:
    """Rocket League pids, every RocketLeague.exe whatever its path."""
    return sorted(int(p["pid"]) for p in procs if str(p.get("name", "")).lower() == RL_IMAGE.lower())


def app_pids(procs, install_dir: Path = INSTALL_DIR) -> list[int]:
    """The pids of the app images running from the install folder (the owner's app, never a sandbox's)."""
    names = {n.lower() for n in APP_IMAGES}
    return sorted(int(p["pid"]) for p in procs if str(p.get("name", "")).lower() in names
                  and _inside_norm(p.get("path"), install_dir))


class AppStillAlive(RuntimeError):
    """close_app: app pids still alive after Stop-Process (the app runs; nothing was installed)."""


def _one_line(text) -> str:
    """`text` with each run of whitespace (newlines too) as one space: an error text stays on one output line."""
    return " ".join(str(text).split())


def close_app(pids, *, alive, close, stop, send_quit=None, sleep=time.sleep, clock=time.monotonic,
              wait: float | None = None) -> list[str]:
    """release.md: first ask the app to quit over its own pipe (`send_quit()` -> (taken, reason); the tray
    Quit path: the engine stops and closes its database, then the window closes); when no app takes it,
    CloseMainWindow to each pid (the old close, kept as the fallback). Then wait up to `wait` s for all pids to
    end, Stop-Process -Id each one still alive and wait again. The close is judged by the pids' exit only, never by
    `send_quit`'s answer: an app built before the quit message takes it and does nothing, so its
    pids reach Stop-Process. A taken quit gets no CloseMainWindow: on a quitting app it would only hide the window.
    `alive(pid)`, `close(pid)` and `stop(pid)` act on that exact pid only. `wait` defaults to app_close_wait().
    Returns the lines; raises AppStillAlive when a pid is still alive at the end. Any exception it raises carries
    the lines written so far as `close_lines` (the caller prints them before its FAILED line)."""
    wait = app_close_wait() if wait is None else wait
    lines = []
    try:
        return _close_app_steps(pids, lines, alive=alive, close=close, stop=stop, send_quit=send_quit, sleep=sleep,
                                clock=clock, wait=wait)
    except Exception as exc:  # not silent: the lines ride on the error, which goes on up
        exc.close_lines = list(lines)
        raise


def _close_app_steps(pids, lines, *, alive, close, stop, send_quit, sleep, clock, wait) -> list[str]:
    taken = False
    if send_quit is not None and any(alive(pid) for pid in pids):  # nothing to quit when no pid is the app's now
        taken, reason = send_quit()
        lines.append("ship: quit sent over the app pipe" if taken
                     else f"ship: quit not taken over the app pipe ({reason})")
    if not taken:
        for pid in pids:
            if alive(pid):  # still the app's pid (a pid reused by another process is never touched)
                close(pid)
                lines.append(f"ship: CloseMainWindow sent to pid {pid}")

    def left():
        return [pid for pid in pids if alive(pid)]

    for phase in ("close", "stop"):
        deadline = clock() + wait
        while left() and clock() < deadline:
            sleep(0.5)
        still = left()
        if not still:
            lines.append(f"ship: app closed ({phase}) pids {list(pids)}")
            return lines
        if phase == "close":
            for pid in still:
                stop(pid)
            how = "the quit" if taken else "CloseMainWindow"
            lines.append(f"ship: Stop-Process -Id {still} ({how} did not end them in {wait:.0f} s)")
    raise AppStillAlive(f"ship: app pids {left()} still alive after Stop-Process")


def app_target(env=None) -> dict:
    """The app that runs under `env` (default this process's environment: the owner's installed app):
    {install_dir, key_dir, pipe}. install_dir <LOCALAPPDATA>\\BackpostApp holds the only pids the close may touch;
    key_dir and pipe (backpost.app.instance_target: <LOCALAPPDATA>\\Backpost and \\\\.\\pipe\\backpost-app-<USERNAME>)
    are where its quit message goes. A replica sandbox app runs under tools/replica.py env(sbx, user): pass that env,
    so the quit reaches the sandbox's app and never the owner's."""
    env = os.environ if env is None else env
    key_dir, pipe = _app_module().instance_target(env)
    return {"install_dir": key_dir.parent / PACK_ID, "key_dir": key_dir, "pipe": pipe}


def pipe_quit(target: dict) -> Callable[[], tuple[bool, str]]:
    """close_app's `send_quit` for `target` (app_target): backpost.app.signal_quit with the target's own key
    folder and pipe, never signal_quit's defaults (the caller's own app). Returns (taken, last_signal_reason)."""
    key_dir, pipe = target.get("key_dir"), target.get("pipe")
    if not key_dir or not pipe:
        raise ValueError(f"ship: refuse a quit with no key folder or pipe: {target!r}")

    def send() -> tuple[bool, str]:
        app = _app_module()
        taken = app.signal_quit(dir=key_dir, pipe=pipe)
        return taken, app.last_signal_reason
    return send


def close_target(pids, target: dict) -> list[str]:
    """close_app on the app of `target` (app_target): the quit over its pipe, and CloseMainWindow and Stop-Process
    only on pids that are still app images under its install folder."""
    install_dir = target["install_dir"]
    return close_app(pids, alive=lambda pid: _ps_alive(pid, install_dir), close=_ps_close, stop=_ps_stop,
                     send_quit=pipe_quit(target))


def _ps_alive(pid: int, install_dir: Path = INSTALL_DIR) -> bool:
    """True while `pid` is still an app image under `install_dir`: a pid reused by any other process (Rocket
    League too) is never closed or stopped."""
    return int(pid) in app_pids(processes(), install_dir)


def _ps_close(pid: int) -> None:
    _powershell(_PS_CLOSE, env={"BACKPOST_CLOSE_PID": str(int(pid))})


def _ps_stop(pid: int) -> None:
    _powershell(_PS_STOP, env={"BACKPOST_CLOSE_PID": str(int(pid))})


def process_in_job(pid: int) -> bool | None:
    """IsProcessInJob for `pid` (opened with PROCESS_QUERY_LIMITED_INFORMATION); None when it cannot be read."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    k32.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    try:
        result = ctypes.c_int(0)
        if not k32.IsProcessInJob(handle, None, ctypes.byref(result)):
            return None
        return bool(result.value)
    finally:
        k32.CloseHandle(handle)


def ship(release: int, *, staging=None, backup_dir=None, feed=FEED, deps: dict | None = None) -> int:
    """`--ship N`, release.md steps 3a to 5 in one command with the same
    refusals, in this order: a staging that holds a task build or whose Setup or Portable holds another build than
    its newest full package (exit 1); Rocket League running (exit 2); the release checks
    (release_checks, exit 3); the owner database backup (step 3a, `backup: OK` or stop); promote (step 4); Rocket League checked again (exit 2,
    the app left alone); the owner's app closed by exact pid (the quit over the app's own pipe, else
    CloseMainWindow; then Stop-Process -Id); Rocket League checked a third time; install (step 5) with no relaunch; the
    installed version read back; the app relaunched through WMI only when it ran before, and IsProcessInJob false.
    `deps` replaces any of: procs() -> [{pid,name,path}], checks() -> refusal|None, backup(dir, n),
    promote(staging, feed), close(pids) -> lines, setup(feed) -> path, install(setup, ver) -> code,
    installed() -> version, start() -> pid, in_job(pid) -> bool|None. Returns the exit code; prints one line per
    step and last `ship: OK release <N> <version>` or `ship: FAILED ...`. A stop after the close and before the
    install step ran (no Setup in the feed, an error) relaunches the owner's app as it was, unless Rocket League
    runs (then a line says it stays closed: no app start mid-match); after a failed install step a line says the
    app is closed (the install is checked first). The close: pids still alive after Stop-Process
    (AppStillAlive: the app runs) stop with `ship: FAILED <text>; nothing installed`; any other close error (a
    PowerShell RuntimeError too) may come after the quit, so it stops with one `ship: FAILED close error <Type>:
    <text>; nothing installed; the app may be closed: start it with start_app_wmi() ...` line and no relaunch. Both
    print the close lines written so far (quit sent, Stop-Process) first. An unexpected exception is one
    `ship: FAILED <Type>: <text>` line, exit 1. Error text is collapsed to one line."""
    state = {"closed": False, "setup_ran": False}
    try:
        return _ship(release, staging=staging, backup_dir=backup_dir, feed=feed, deps=deps, state=state)
    except Exception as exc:
        print(f"ship: FAILED {type(exc).__name__}: {_one_line(exc)}"[:500], flush=True)
        _after_stop(state, deps)
        return 1


def _ship_deps(deps: dict | None) -> dict:
    d = {"procs": processes,
         "checks": release_checks,
         "backup": lambda folder, n: backup_owner_db(folder, n),
         "promote": lambda s, f: promote(s, f),
         "close": lambda pids: close_target(pids, app_target()),  # the installed app (this user's env)
         "setup": newest_setup,
         "install": lambda setup, ver: install(setup, ver, start=False),
         "installed": installed_version,
         "start": start_app_wmi,
         "in_job": process_in_job}
    d.update(deps or {})
    return d


def _after_stop(state: dict, deps: dict | None) -> None:
    """A ship that stops after it closed the owner's app: relaunch it when the install step never ran (nothing
    changed in the install folder) and Rocket League does not run (no app start mid-match);
    else one line says that it stays closed and why. Never raises."""
    if not state.get("closed"):
        return
    if state.get("setup_ran"):
        print("ship: the app stays closed (the install step ran and failed); check the install, then start it "
              "with start_app_wmi()", flush=True)
        return
    d = _ship_deps(deps)
    try:
        rl = rl_pids(d["procs"]())
    except Exception as exc:
        print(f"ship: the app stays closed (processes not read: {type(exc).__name__}: {exc}); start it with "
              f"start_app_wmi() while Rocket League is closed", flush=True)
        return
    if rl:
        print(f"ship: the app stays closed: Rocket League runs (pid {', '.join(map(str, rl))}); start it after "
              f"the match with start_app_wmi()", flush=True)
        return
    try:
        pid = d["start"]()
        print(f"ship: relaunched the app as it was (pid {pid}); nothing installed", flush=True)
    except Exception as exc:
        print(f"ship: relaunch failed ({type(exc).__name__}: {exc}); start the app by hand", flush=True)


def _ship(release, *, staging, backup_dir, feed, deps, state) -> int:
    staging = Path(staging) if staging is not None else SHIP_STAGING
    backup_dir = backup_dir or os.environ.get(SHIP_BACKUP_ENV) or str(SHIP_BACKUP_DEFAULT)
    d = _ship_deps(deps)
    say = lambda text: print(text, flush=True)  # noqa: E731
    if not isinstance(release, int) or isinstance(release, bool) or release <= 0:
        say(f"ship: FAILED refuse release number {release!r}")
        return 1
    ver = _newest_version(staging)
    if not ver:
        say(f"ship: FAILED no full package in {staging}")
        return 1
    refusal = task_folder_refusal(staging, "ship") or downloads_refusal(staging, "ship")
    if refusal:
        say(refusal)
        return 1
    rl = rl_pids(d["procs"]())
    if rl:
        say(f"ship: refused: Rocket League runs (pid {', '.join(map(str, rl))}); never mid-match")
        return 2
    refusal = d["checks"]()
    if refusal:
        say(refusal)
        return GATE_EXIT
    try:
        d["backup"](backup_dir, release)
        d["promote"](staging, feed)
    except SystemExit as exc:
        say(f"ship: FAILED {exc}")
        return 1
    procs = d["procs"]()
    rl = rl_pids(procs)
    if rl:  # Never close the app while Rocket League runs (it may have started since the check)
        say(f"ship: FAILED Rocket League started (pid {', '.join(map(str, rl))}); promoted, the app not closed, "
            f"nothing installed")
        return 2
    running = app_pids(procs)
    if running:
        try:
            lines = d["close"](running)
        except AppStillAlive as exc:  # the app runs: nothing changed
            for line in getattr(exc, "close_lines", []):
                say(line)
            say(f"ship: FAILED {_one_line(exc)}; nothing installed")
            return 1
        except Exception as exc:  # any other error (a PowerShell RuntimeError too) may come after the quit
            for line in getattr(exc, "close_lines", []):  # so the operator sees whether the quit was sent
                say(line)
            say(f"ship: FAILED close error {type(exc).__name__}: {_one_line(exc)}; nothing installed; the app may "
                f"be closed: start it with start_app_wmi() while Rocket League is closed"[:500])
            return 1
        for line in lines:
            say(line)
        state["closed"] = True
    else:
        say("ship: the app does not run")
    procs = d["procs"]()
    rl, still = rl_pids(procs), app_pids(procs)
    if rl or still:
        say(f"ship: FAILED before the install: Rocket League {rl or 'closed'}, app {still or 'closed'}")
        if not still:  # nothing installed: the app back as it was, or a line why not (never mid-match)
            _after_stop(state, deps)
        return 1
    try:
        setup = d["setup"](feed)
    except SystemExit as exc:  # newest_setup: no Setup in the feed
        say(f"ship: FAILED {exc}")
        _after_stop(state, deps)
        return 1
    state["setup_ran"] = True
    code = d["install"](setup, ver)
    if code:
        say(f"ship: FAILED install exit {code}")
        _after_stop(state, deps)
        return code
    got = d["installed"]()
    if got != ver:
        say(f"ship: FAILED installed version {got}, expected {ver}")
        _after_stop(state, deps)
        return 1
    if running:
        try:
            pid = d["start"]()
        except Exception as exc:  # the install itself succeeded
            say(f"ship: FAILED relaunch: {type(exc).__name__}: {exc} (installed {ver}; start the app by hand)")
            return 1
        state["closed"] = False  # relaunched: nothing more to say about the app on a later error
        job = d["in_job"](pid) if pid else None
        say(f"ship: relaunched pid {pid}; IsProcessInJob {job}")
        if job:
            say("ship: FAILED the relaunched app is in a job (it would end with this console); restart it by hand")
            return 1
    say(f"ship: OK release {release} {ver}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", help="override the version (the v0.x.y tag at HEAD, else 0.1.<commit count>)")
    parser.add_argument("--no-pack", action="store_true", help="PyInstaller only, no Velopack package")
    parser.add_argument("--no-npm-ci", action="store_true",
                        help="refuse npm ci if ui/node_modules is missing or does not match package-lock.json")
    parser.add_argument("--output-dir", type=Path, default=FEED, help=f"Velopack feed folder (default {FEED})")
    parser.add_argument("--install", action="store_true", help="silently install the Setup just built")
    parser.add_argument("--install-only", nargs="?", const="", default=None, metavar="SETUP",
                        help="install an existing Setup without building (default: newest in the feed)")
    parser.add_argument("--no-start", action="store_true",
                        help="do not relaunch Backpost after the install (default: relaunch if it was running)")
    parser.add_argument("--promote", type=Path, metavar="STAGING",
                        help="copy a tested staging build into the feed (--output-dir), indexes last; no build")
    parser.add_argument("--backup-owner-db", type=str, metavar="DEST",
                        help="copy the live database to DEST\\backpost.db.pre-r<N>-<yyyymmdd> (needs --release N); "
                             "no build, no install")
    parser.add_argument("--release", type=int, metavar="N", help="the release number for --backup-owner-db")
    parser.add_argument("--github-stage", nargs=2, type=Path, metavar=("STAGING", "OUT_DIR"),
                        help="copy a pack output folder's release files to OUT_DIR\\<version> and write the "
                             "'vpk upload github' command there (draft release); uploads nothing, no build")
    parser.add_argument("--repo", default=None, metavar="URL",
                        help="with --github-stage: target GitHub repository URL (default PUBLIC_REPO)")
    parser.add_argument("--ship", type=int, metavar="N",
                        help="release N in one command: checks, backup, promote, close the app by pid, install, "
                             "relaunch; no build")
    parser.add_argument("--staging", type=Path, help=f"with --ship: the staging folder (default {SHIP_STAGING})")
    parser.add_argument("--backup-dir", type=str,
                        help=f"with --ship: the backup folder (default ${SHIP_BACKUP_ENV}, else {SHIP_BACKUP_DEFAULT})")
    parser.add_argument("--download-url", dest="download_url", default=None,
                        help=f"with pack: HTTPS download URL for the filled website page "
                             f"(default ${DOWNLOAD_URL_ENV}, else '#')")
    args = parser.parse_args(argv)
    if args.ship is not None:
        if args.download_url is not None:
            parser.error("--download-url cannot be used with --ship")
        if (args.promote is not None or args.install or args.install_only is not None or args.version
                or args.backup_owner_db is not None or args.github_stage is not None or args.no_pack
                or args.no_npm_ci or args.repo is not None):
            parser.error("--ship takes only --staging, --backup-dir and --output-dir")
        return ship(args.ship, staging=args.staging, backup_dir=args.backup_dir, feed=args.output_dir)
    if (args.staging is not None or args.backup_dir is not None) and args.ship is None:
        parser.error("--staging and --backup-dir go only with --ship")
    if args.repo is not None and args.github_stage is None:
        parser.error("--repo goes only with --github-stage")
    if args.github_stage is not None:
        if args.download_url is not None:
            parser.error("--download-url cannot be used with --github-stage")
        if (args.promote is not None or args.install or args.install_only is not None or args.version
                or args.backup_owner_db is not None or args.no_npm_ci):
            parser.error("--github-stage takes only STAGING OUT_DIR (and optional --repo)")
        if args.repo is not None:
            github_stage(*args.github_stage, repo=args.repo)
        else:
            github_stage(*args.github_stage)
        return 0
    if args.backup_owner_db is not None:
        if args.release is None:
            parser.error("--backup-owner-db needs --release N")
        if args.download_url is not None:
            parser.error("--download-url cannot be used with --backup-owner-db")
        if (args.promote is not None or args.install or args.install_only is not None or args.version
                or args.no_npm_ci):
            parser.error("--backup-owner-db takes only --release")
        backup_owner_db(args.backup_owner_db, args.release)
        return 0
    if args.promote is not None:
        if args.download_url is not None:
            parser.error("--download-url cannot be used with --promote")
        if args.install or args.install_only is not None or args.no_pack or args.no_npm_ci or args.version:
            parser.error("--promote takes only --output-dir")
        refusal = task_folder_refusal(args.promote, "promote") or release_checks()
        if refusal:
            print(refusal, file=sys.stderr)
            return GATE_EXIT
        promote(args.promote, args.output_dir)
        return 0
    if args.install_only is not None:
        if args.download_url is not None:
            parser.error("--download-url cannot be used with --install-only")
        if args.no_npm_ci:
            parser.error("--no-npm-ci cannot be used with --install-only")
        setup = Path(args.install_only) if args.install_only else newest_setup(args.output_dir)
        # install() checks the Setup again against the feed's version, when --version is not given
        refusal = setup_refusal(setup, args.version) or release_checks()
        if refusal:
            print(refusal, file=sys.stderr)
            return GATE_EXIT
        return install(setup, args.version or feed_version(setup.parent), start=not args.no_start)
    if args.install and args.no_pack:
        parser.error("--install needs a package (drop --no-pack)")
    if args.no_pack and args.download_url is not None:
        parser.error("--download-url needs a package (drop --no-pack)")
    refusal = None if args.no_pack else task_output_refusal(args.version, args.output_dir)
    if refusal:  # before any step writes: a task build never packs into the feed or the shared staging
        print(refusal, file=sys.stderr)
        return 2
    dirty = dirty_tree()
    if dirty:  # release only from a committed tree
        print(f"refusing to build: {len(dirty)} uncommitted change(s)", file=sys.stderr)
        for line in dirty[:20]:
            print(f"  {line}", file=sys.stderr)
        return 2
    band_refused, band_lines = band_data_check(ROOT)
    for line in band_lines:
        print(line, flush=True)
    if band_refused and args.no_pack:  # no package is made, so nothing ships; the line still shows
        for line in band_refused:
            print(f"{line} [--no-pack: no package, the build goes on]", flush=True)
    elif band_refused:  # no release with stale band data; no override
        for line in band_refused:
            print(line, file=sys.stderr)
        return 2
    if args.install:  # the release checks on this clean tree, before any build step
        refusal = task_build_refusal(args.version or "", "install") or release_checks()
        if refusal:
            print(refusal, file=sys.stderr)
            return GATE_EXIT
    start = time.monotonic()
    ver = args.version or version()
    print(f"build: Backpost {ver}", flush=True)
    info = write_build_info(ver, BUILD_INFO_DIR)
    print(f"build info: {info}", flush=True)
    write_version_files(ver, BUILD_INFO_DIR)
    ui_build(allow_npm_ci=False if args.no_npm_ci else None)  # the bundle is built, never committed; no release without it
    print("ui bundle: built (backpost/static/ui)", flush=True)
    build()
    built = time.monotonic()
    size_mb = folder_size(ONEDIR) / 1e6
    print(f"onedir: {ONEDIR} {size_mb:.0f} MB (PyInstaller {built - start:.0f} s)", flush=True)
    problems = check_build(ONEDIR, ver, SPEC.read_text(encoding="utf-8"))
    if problems:  # no package from an unchecked build
        for line in problems:
            print(f"metadata: {line}", flush=True)
        raise SystemExit(f"metadata: {len(problems)} problem(s), no package made")
    print(f"metadata: ok ({', '.join(EXES)})", flush=True)
    if not args.no_pack:
        setup = pack(ver, args.output_dir, download_url=args.download_url)
        print(f"setup: {setup} ({setup.stat().st_size / 1e6:.0f} MB)", flush=True)
        try:  # a prune failure never fails a build whose pack succeeded
            prune_feed(args.output_dir)
        except Exception as exc:
            print(f"prune: FAILED, feed left as is: {exc}".replace("\n", " "), flush=True)
    print(f"build time: {time.monotonic() - start:.0f} s", flush=True)
    if args.install:
        return install(setup, ver, start=not args.no_start)
    return 0


if __name__ == "__main__":
    sys.exit(main())
