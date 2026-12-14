# PyInstaller onedir of the Backpost core: one Analysis, two EXEs,
# one COLLECT folder dist\Backpost\. Build with tools/build_release.py (or: pyinstaller packaging/backpost.spec).
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent
PKG = ROOT / "backpost"
ICON = str(PKG / "static" / "app" / "icons" / "backpost.ico")

# Not core: torch, RocketSim, rlgym and the dev-only tooling (the Python sim modules are deleted).
EXCLUDES = sorted({
    "torch", "torchvision", "torchaudio", "RocketSim", "rocketsim", "rlgym", "rlgym_sim", "tensorboard",
    "matplotlib", "IPython", "jupyter", "notebook", "pytest", "_pytest",
    # numpy (about 29 MB with numpy.libs) is dev-only (requirements-dev.txt); no module under backpost/
    # imports it, and the replay parser needs no numpy.
    "numpy",
    # Pillow (about 14 MB). The tray icon is backpost.app.IcoImage, the bytes of the shipped .ico; pystray's
    # Windows backend only calls icon.save(file, format="ICO"). pystray imports PIL only in its macOS and X11 backends.
    "PIL",
    # Build-time and unused transitive packages. setuptools (with its vendored importlib_metadata, jaraco and
    # others), pkg_resources and packaging come only through cffi's compile helpers (cffi._shimmed_dist_utils, never
    # reached by clr_loader's cdef/dlopen use) and PyInstaller's run-time hooks for them; jinja2 and markupsafe only
    # through bottle's Jinja2Template adapter (a lazy import); pydoc_data only through pydoc's help topics (a guarded
    # import); _pydecimal only as decimal's fallback when _decimal.pyd is missing (it ships).
    "setuptools", "pkg_resources", "packaging", "jinja2", "markupsafe", "pydoc_data", "_pydecimal",
    # pywebview's non-Windows GUI back ends (webview.guilib imports them only on their own platform).
    "webview.platforms.cocoa", "webview.platforms.qt", "webview.platforms.gtk", "webview.platforms.android",
    # Dev-only modules (no file under backpost/ or packaging/ imports them; tools/ and tests/ use the source tree).
    "backpost.rank_refresh", "backpost.ssl_benchmarks",
})

# Files the x64 Windows build never reads: the Android .jar of pywebview and pythonnet's API doc XML. Matched
# on the destination path in the folder. The WebView2Loader.dll folders for win-arm64 and win-x86 must ship
# too: webview/platforms/edgechromium.py adds all three runtimes/<platform>/native folders to Path at import and
# webview.util.interop_dll_path raises FileNotFoundError for a missing one (the frozen app died at start).
DROP_FILES = ("webview/lib/pywebview-android.jar", "pythonnet/runtime/Python.Runtime.xml")


def _shipped(entry) -> bool:
    dest = str(entry[0]).replace("\\", "/").lower()
    return not any(dest.startswith(drop.lower()) for drop in DROP_FILES)

# Data the core reads through __file__: static/** (report, debrief, app page, icons) and the data files next to the
# modules (tools/build_release.py RUNTIME_JSON; check_build compares them with the files the code opens). The backpost
# modules ship as bytecode in the PYZ via module_collection_mode below. No *.md
# file is packaged.
datas = []
for folder, _dirs, files in os.walk(PKG / "static"):
    rel = Path(folder).relative_to(ROOT)
    datas += [(str(Path(folder) / f), str(rel)) for f in files]
datas += [(str(PKG / "benchmarks.json"), "backpost"), (str(PKG / "rank_thresholds.json"), "backpost")]
datas += [(str(PKG / "site_baseline.json"), "backpost")]  # band baseline (tools/band_baseline.py)
datas += [(str(PKG / "rank_distribution.json"), "backpost")]  # the Rank card's table (backpost/rank_percentile.py)
datas += [(str(ROOT / "THIRD_PARTY_NOTICES.md"), ".")]  # Rockpload (Apache-2.0) and rlapi (MIT) notices
datas += [(str(ROOT / "LICENSE"), ".")]  # Backpost GPL-3.0 licence (_internal/LICENSE)

# LGPLv3 section 4: pystray ships as plain .py files (module_collection_mode below) so a user can replace it;
# its licence texts (COPYING = GPLv3, COPYING.LGPL = LGPLv3) from the installed dist-info and a SOURCE.txt with
# its version and source location ship in licenses/pystray/. A missing licence file stops the build.
import importlib.metadata

_pystray = importlib.metadata.distribution("pystray")
_pystray_files = {Path(str(f)).name: Path(_pystray.locate_file(f)) for f in (_pystray.files or [])
                  if Path(str(f)).name in ("COPYING", "COPYING.LGPL")}
for _name in ("COPYING", "COPYING.LGPL"):
    _lic = _pystray_files.get(_name)
    if _lic is None or not _lic.is_file() or _lic.stat().st_size == 0:
        raise SystemExit(f"spec: pystray {_pystray.version}: licence file {_name} missing or empty in its "
                         f"dist-info ({_lic or 'not listed in RECORD'}); the build must ship it (LGPLv3)")
    datas += [(str(_lic), "licenses/pystray")]
_pystray_source = ROOT / "build" / "build_info" / "pystray" / "SOURCE.txt"
_pystray_source.parent.mkdir(parents=True, exist_ok=True)
_pystray_source.write_text(
    f"pystray {_pystray.version}\n"
    "Licence: GNU Lesser General Public License v3 (COPYING.LGPL), which builds on the GNU General Public\n"
    "License v3 (COPYING).\n"
    f"Source: https://pypi.org/project/pystray/{_pystray.version}/ (source distribution of this exact version)\n"
    f"Project: {_pystray.metadata.get('Home-page') or 'https://github.com/moses-palmer/pystray'}\n"
    "Backpost loads pystray from the plain .py files in _internal\\pystray\\. To run Backpost with a changed\n"
    "pystray, replace those files with your own version and start Backpost again.\n",
    encoding="utf-8", newline="\n")
datas += [(str(_pystray_source), "licenses/pystray")]

# tools/build_release.py writes build/build_info/build_info.json {version, sha} before PyInstaller; it
# ships as backpost/build_info.json, which the frozen live.coach_version() reads ('0.1.N+sha').
_build_info = ROOT / "build" / "build_info" / "build_info.json"
if _build_info.is_file():
    datas += [(str(_build_info), "backpost")]
else:
    print(f"warning: {_build_info} missing (build with tools/build_release.py); coach_version falls back")

# tools/build_release.py writes build/build_info/version-<exe stem>.txt, a PyInstaller version
# file per EXE (FileVersion = the build version); without it the EXE builds with no version resource.
_versions = {}
for _stem in ("Backpost", "backpost-engine"):
    _vf = ROOT / "build" / "build_info" / f"version-{_stem}.txt"
    if _vf.is_file():
        _versions[_stem] = str(_vf)
    else:
        print(f"warning: {_vf} missing (build with tools/build_release.py); {_stem}.exe has no version resource")

# Dev-only modules left out of the build (no file under backpost/ or packaging/ imports them; tools/ and tests/
# import them from the source tree). These four stay in the build:
# - secrets: imported at the top of app.py, by __main__.py and config.py
# - replica_hook: debriefwin.py, app.py and tools/replica.py use it (gated on BACKPOST_REPLICA=1)
# - subtr_probe and detail_probe: the release smoke runs them inside the Portable (tools/replica_probes.py,
#   tools/replica.py)
_OWNER_ONLY = ("backpost.rank_refresh", "backpost.ssl_benchmarks")
# runpy targets (--module) and other modules only reached by name.
hiddenimports = [m for m in collect_submodules("backpost")
                 if m not in _OWNER_ONLY and not m.startswith(tuple(f"{x}." for x in _OWNER_ONLY))]
hiddenimports += ["webview.platforms.winforms", "webview.platforms.edgechromium", "pystray._win32", "clr",
                  "subtr_actor.subtr_actor"]  # the replay parser's extension, imported through importlib

# Native Cython modules (tools/native_modules.py): Analysis still reads backpost/*.py for the full import graph so no
# third-party or stdlib import is missed; then compiled modules are stripped from a.pure (never in the PYZ) and their
# pre-built .pyd files under build/native/lib/backpost/ are added to a.binaries.
import importlib.util as _importlib_util

_nm_path = next((base / "tools" / "native_modules.py" for base in (ROOT, Path.cwd())
                 if (base / "tools" / "native_modules.py").is_file()), None)
if _nm_path is None:
    raise SystemExit("spec: tools/native_modules.py not found")
_nm_spec = _importlib_util.spec_from_file_location("native_modules_spec", _nm_path)
_nm = _importlib_util.module_from_spec(_nm_spec)
_nm_spec.loader.exec_module(_nm)
_BYTECODE_BACKPOST = set(_nm.BYTECODE_MODULES)
_COMPILED_BACKPOST = {m for m in hiddenimports
                      if (m == "backpost" or m.startswith("backpost.")) and m not in _BYTECODE_BACKPOST}

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT)],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=EXCLUDES,
    # Bytecode-table backpost modules ship in the PYZ (compiled modules are stripped from a.pure below and ship as
    # .pyd in _internal/backpost/). debriefwin patches pywebview from inspect.getsource ("pyz+py"). pystray (LGPLv3)
    # ships only as .py files next to the exes, never in the PYZ, so a user can replace it.
    module_collection_mode={"backpost": "pyz", "webview": "pyz+py", "pystray": "py"},
    noarchive=False,
)
a.pure = [entry for entry in a.pure if entry[0] not in _COMPILED_BACKPOST]
_native_dir = ROOT / "build" / "native"
if PKG.is_dir():
    try:
        _verified_pyds = _nm.verify_compiled(ROOT, _native_dir, sorted(_COMPILED_BACKPOST))
    except _nm.NativeBuildError as _exc:
        raise SystemExit(str(_exc)) from _exc
    for _pyd in _verified_pyds:
        a.binaries.append((f"backpost/{_pyd.name}", str(_pyd), "EXTENSION"))
a.datas = [entry for entry in a.datas if _shipped(entry)]
a.binaries = [entry for entry in a.binaries if _shipped(entry)]
pyz = PYZ(a.pure)

app_exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Backpost",
    icon=ICON,
    console=False,  # windowed: the app (window + tray)
    version=_versions.get("Backpost"),
    upx=False,
)
engine_exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="backpost-engine",
    icon=ICON,
    console=True,  # always started with CREATE_NO_WINDOW (or inheriting the engine's hidden console)
    version=_versions.get("backpost-engine"),
    upx=False,
)
coll = COLLECT(app_exe, engine_exe, a.binaries, a.datas, name="Backpost", upx=False)
