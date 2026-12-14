"""Compile the core backpost modules to native .pyd extensions with Cython.

Called by tools/build_release.py before PyInstaller runs. All build output (.c, .obj, .pyd) stays
under build/native/ and nothing is ever written inside backpost/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BUILD_DIR = ROOT / "build" / "native"
MANIFEST_NAME = "manifest.json"
EXT_SUFFIX = sysconfig.get_config_var("EXT_SUFFIX") or ".pyd"
# Pure Python semantics: language_level=3, and annotation_typing=False so PEP 484 type annotations stay
# documentation rather than turning into C type conversions or runtime TypeError guards.
COMPILER_DIRECTIVES: dict[str, object] = {
    "language_level": 3,
    "annotation_typing": False,
}

# Dev-only modules excluded from every release build (matches packaging/backpost.spec and
# tools/build_release.py EXCLUDED_OWNER_MODULES).
EXCLUDED_OWNER_MODULES = ("backpost.rank_refresh", "backpost.ssl_benchmarks")

# Shipped backpost modules kept as bytecode in the PYZ archive, each with its reason.
# Every other shipped module under backpost/ is compiled to a native .pyd automatically.
BYTECODE_MODULES: dict[str, str] = {
    "backpost": (
        "package __init__.py stays bytecode (backpost/__init__.py)"
    ),
    "backpost.__main__": (
        "package CLI entry run as __main__ via runpy (backpost/__main__.py:591)"
    ),
    "backpost.app": (
        "holds pywebview js_api class Api (backpost/app.py:1890-1891); pywebview inspects bridge methods"
    ),
    "backpost.debriefwin": (
        "run as __main__ via --module (backpost/overlay.py:1237, packaging/entry.py:198, "
        "backpost/debriefwin.py:1402) and holds pywebview js_api class _PageApi "
        "(backpost/debriefwin.py:350)"
    ),
    "backpost.subtr_probe": (
        "run as __main__ via --module (tools/replica_probes.py:298, packaging/entry.py:198, "
        "backpost/subtr_probe.py:89)"
    ),
    "backpost.detail_probe": (
        "run as __main__ via --module (tools/replica_probes.py:390, packaging/entry.py:198, "
        "backpost/detail_probe.py:101)"
    ),
}

MISSING_COMPILER_MSG = (
    "native build: C++ compiler not found; install Visual Studio C++ Build Tools "
    "(Desktop development with C++)"
)
MISSING_CYTHON_MSG = (
    "native build: Cython is not installed; install dev dependencies with: "
    "pip install -r requirements-dev.txt"
)


class NativeBuildError(RuntimeError):
    """Raised when native module compilation cannot start or fails for any module."""


class CompilerMissing(NativeBuildError):
    """Raised before any compilation when Cython or the C++ compiler is unavailable."""


def _is_excluded(module: str) -> bool:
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
        if not mod or _is_excluded(mod):
            continue
        found.append(mod)
    return sorted(set(found))


def compile_list(root: Path = ROOT) -> list[str]:
    """Shipped backpost modules compiled to .pyd (all shipped modules minus BYTECODE_MODULES)."""
    return [m for m in shipped_modules(root) if m not in BYTECODE_MODULES]


def bytecode_list(root: Path = ROOT) -> list[str]:
    """Shipped backpost modules left as bytecode in the PYZ archive."""
    return [m for m in shipped_modules(root) if m in BYTECODE_MODULES]


def pyd_filename(module: str, ext_suffix: str | None = None) -> str:
    """Output filename for a compiled backpost module (e.g. backpost.db -> db.cp312-win_amd64.pyd)."""
    leaf = module.rsplit(".", 1)[-1]
    return f"{leaf}{ext_suffix or EXT_SUFFIX}"


def module_from_pyd(filename: str) -> str | None:
    """Map a .pyd filename under _internal/backpost/ to its dotted module name, or None."""
    if not filename.lower().endswith(".pyd"):
        return None
    stem = filename.split(".", 1)[0]
    if not stem:
        return None
    return f"backpost.{stem}"


def _default_compiler_factory():
    from setuptools._distutils.ccompiler import new_compiler

    compiler = new_compiler()
    compiler.initialize()
    return compiler


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def check_compiler(compiler_factory: Callable | None = None):
    """Verify Cython and the C++ compiler (via setuptools) are available; return the initialized compiler."""
    if compiler_factory is None:
        try:
            import Cython  # noqa: F401
        except ImportError as exc:
            raise CompilerMissing(MISSING_CYTHON_MSG) from exc
    factory = compiler_factory or _default_compiler_factory
    try:
        compiler = factory()
    except Exception as exc:
        raise CompilerMissing(f"{MISSING_COMPILER_MSG} ({type(exc).__name__}: {_one_line(exc)})") from exc
    cc = getattr(compiler, "cc", None)
    if not cc:
        raise CompilerMissing(MISSING_COMPILER_MSG)
    if compiler_factory is None:
        linker = getattr(compiler, "linker", None) or str(Path(cc).with_name("link.exe"))
        if not Path(cc).is_file() or not Path(linker).is_file():
            raise CompilerMissing(MISSING_COMPILER_MSG)
    return compiler


def _last_lines(text: str, limit: int = 15) -> str:
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join(lines[-limit:]) if lines else "(no compiler output)"


def _python_lib_dirs() -> list[str]:
    dirs: list[str] = []
    for cand in (
        Path(sys.base_prefix) / "libs",
        Path(sys.prefix) / "libs",
        sysconfig.get_config_var("LIBDIR"),
    ):
        if cand:
            p = Path(cand)
            if p.is_dir() and str(p) not in dirs:
                dirs.append(str(p))
    return dirs


def _cython_to_c(root: Path, module: str, rel_py: str, c_file: Path) -> None:
    """Translate one .py module to C under build_dir using relative source path and language_level=3."""
    from Cython.Compiler import Main as cython_main
    from Cython.Compiler import Options as cython_options

    c_file.parent.mkdir(parents=True, exist_ok=True)
    opts = cython_main.CompilationOptions(
        cython_main.default_options,
        output_file=str(c_file),
        language_level=3,
        compiler_directives={
            **cython_options.get_directive_defaults(),
            **COMPILER_DIRECTIVES,
        },
        working_path=str(root),
        cplus=False,
    )
    prev_cwd = os.getcwd()
    try:
        os.chdir(root)
        result = cython_main.compile_single(rel_py, opts, full_module_name=module)
    except Exception as exc:
        raise NativeBuildError(f"native compile failed for {module} (Cython): {exc}") from exc
    finally:
        os.chdir(prev_cwd)
    if result.num_errors:
        raise NativeBuildError(
            f"native compile failed for {module}: Cython reported {result.num_errors} error(s)"
        )
    if not c_file.is_file():
        raise NativeBuildError(f"native compile failed for {module}: Cython produced no C file at {c_file}")


def _compile_and_link_one(
    c_dir: Path,
    module: str,
    c_file: Path,
    temp_dir: Path,
    lib_dir: Path,
    cc: str,
    linker: str,
    include_dirs: list[str],
    lib_dirs: list[str],
    env: dict[str, str],
) -> Path:
    """Compile one generated C file to .obj and link it into a .pyd under lib_dir/backpost/.

    Runs cl.exe from c_dir with a relative C source path (backpost/<mod>.c) so C's __FILE__ macro
    never embeds the build folder, repository path or user name in the .pyd binary.
    """
    leaf = module.rsplit(".", 1)[-1]
    obj_file = temp_dir / f"{leaf}.obj"
    pyd_file = lib_dir / "backpost" / pyd_filename(module)
    pyd_file.parent.mkdir(parents=True, exist_ok=True)

    c_arg = c_file.relative_to(c_dir).as_posix()
    try:
        obj_arg = os.path.relpath(obj_file, c_dir)
        pyd_arg = os.path.relpath(pyd_file, c_dir)
        implib_arg = os.path.relpath(temp_dir / f"{leaf}.lib", c_dir)
    except ValueError:
        obj_arg, pyd_arg, implib_arg = str(obj_file), str(pyd_file), str(temp_dir / f"{leaf}.lib")

    # CYTHON_COMPRESS_STRINGS=0 keeps Cython's string table plain (no lzss), so no back-reference cuts a literal
    # apart before the release scan reads the .pyd.
    cl_cmd = [
        cc, "/nologo", "/c", "/O2", "/MD", "/W0", "/DNDEBUG", "/DCYTHON_COMPRESS_STRINGS=0",
        *(f"/I{inc}" for inc in include_dirs),
        f"/Tc{c_arg}",
        f"/Fo{obj_arg}",
    ]
    res = subprocess.run(cl_cmd, cwd=c_dir, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        out = _last_lines((res.stdout or "") + "\n" + (res.stderr or ""))
        raise NativeBuildError(f"native compile failed for {module} (cl.exe exit {res.returncode}):\n{out}")

    link_cmd = [
        linker, "/nologo", "/DLL", "/INCREMENTAL:NO",
        *(f"/LIBPATH:{ld}" for ld in lib_dirs),
        f"/EXPORT:PyInit_{leaf}",
        obj_arg,
        f"/OUT:{pyd_arg}",
        f"/IMPLIB:{implib_arg}",
    ]
    res = subprocess.run(
        link_cmd, cwd=c_dir, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if res.returncode != 0:
        out = _last_lines((res.stdout or "") + "\n" + (res.stderr or ""))
        raise NativeBuildError(f"native link failed for {module} (link.exe exit {res.returncode}):\n{out}")
    if not pyd_file.is_file():
        raise NativeBuildError(f"native link failed for {module}: no output at {pyd_file}")
    return pyd_file


def _dedup_paths(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if p and p not in out:
            out.append(p)
    return out


def _source_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_manifest(
    root: Path,
    build_dir: Path,
    modules: list[str],
    *,
    ext_suffix: str | None = None,
    hashes: dict[str, str] | None = None,
) -> Path:
    """Atomically write `<build_dir>/manifest.json` recording EXT_SUFFIX and each compiled module's source SHA-256."""
    root = Path(root).resolve()
    out_dir = Path(build_dir).resolve()
    recorded = dict(hashes) if hashes is not None else {
        mod: _source_sha256(root / (mod.replace(".", "/") + ".py")) for mod in sorted(modules)
    }
    payload = {"ext_suffix": ext_suffix or EXT_SUFFIX, "modules": recorded}
    dest = out_dir / MANIFEST_NAME
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, dest)
    return dest


def verify_compiled(
    root: Path,
    build_dir: Path,
    modules: list[str],
    *,
    ext_suffix: str | None = None,
) -> list[Path]:
    """Verify every module in `modules` has a fresh `.pyd` for this Python matching `root`'s current `.py` source."""
    root = Path(root).resolve()
    out_dir = Path(build_dir).resolve()
    want_suffix = ext_suffix or EXT_SUFFIX
    pkg_dir = out_dir / "lib" / "backpost"
    manifest_path = out_dir / MANIFEST_NAME
    manifest_err: str | None = None
    recorded: dict[str, str] = {}
    if not manifest_path.is_file():
        manifest_err = f"manifest missing at {manifest_path}"
    else:
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            manifest_err = f"manifest unreadable ({type(exc).__name__}: {_one_line(exc)})"
        else:
            if not isinstance(data, dict) or not isinstance(data.get("modules"), dict):
                manifest_err = "manifest is malformed"
            elif data.get("ext_suffix") != want_suffix:
                manifest_err = f"built for {data.get('ext_suffix')!r}, expected {want_suffix!r}"
            else:
                recorded = data["modules"]

    verified: list[Path] = []
    for mod in sorted(modules):
        pyd = pkg_dir / pyd_filename(mod, ext_suffix=want_suffix)
        if not pyd.is_file():
            raise NativeBuildError(
                f"spec: compiled module {mod} missing at {pyd} (build with tools/build_release.py)"
            )
        if manifest_err is not None:
            raise NativeBuildError(
                f"spec: compiled module {mod} cannot be verified ({manifest_err}; rebuild with tools/build_release.py)"
            )
        src = root / (mod.replace(".", "/") + ".py")
        if not src.is_file():
            raise NativeBuildError(f"spec: source file missing for compiled module {mod} at {src}")
        if recorded.get(mod) != _source_sha256(src):
            raise NativeBuildError(
                f"spec: compiled module {mod} is stale or does not match source (rebuild with tools/build_release.py)"
            )
        verified.append(pyd)
    return verified


def compile_modules(
    root: Path = ROOT,
    build_dir: Path | None = None,
    *,
    modules: list[str] | None = None,
    workers: int | None = None,
    compiler_factory: Callable | None = None,
) -> list[Path]:
    """Compile all modules in `compile_list(root)` into `<build_dir>/lib/backpost/*.pyd`.

    Raises CompilerMissing before touching disk if Cython or the C++ compiler is unavailable.
    Raises NativeBuildError naming the failing module and the compiler's last lines on any error.
    """
    compiler = check_compiler(compiler_factory=compiler_factory)
    root = Path(root).resolve()
    out_dir = Path(build_dir).resolve() if build_dir is not None else (root / "build" / "native")
    targets = list(modules) if modules is not None else compile_list(root)

    try:
        if out_dir.exists():
            shutil.rmtree(out_dir)
        c_dir = out_dir / "c"
        temp_dir = out_dir / "temp"
        lib_dir = out_dir / "lib"
        for folder in (c_dir, temp_dir, lib_dir / "backpost"):
            folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise NativeBuildError(
            f"native build: cannot prepare {out_dir} ({type(exc).__name__}: {_one_line(exc)})"
        ) from exc

    cc = compiler.cc
    linker = getattr(compiler, "linker", None) or str(Path(cc).with_name("link.exe"))
    include_dirs = _dedup_paths([
        sysconfig.get_path("include"),
        *list(getattr(compiler, "include_dirs", ())),
        *list(getattr(type(compiler), "include_dirs", ())),
    ])
    lib_dirs = _dedup_paths([
        *_python_lib_dirs(),
        *list(getattr(compiler, "library_dirs", ())),
        *list(getattr(type(compiler), "library_dirs", ())),
    ])
    env = dict(os.environ)
    vc_paths = getattr(compiler, "_paths", "")
    if vc_paths:
        env["PATH"] = vc_paths + os.pathsep + env.get("PATH", "")

    # Phase 1: Cythonize sequentially (Cython shares global compiler state; cwd must stay at root).
    c_files: list[tuple[str, Path]] = []
    source_hashes: dict[str, str] = {}
    for mod in targets:
        rel_py = mod.replace(".", "/") + ".py"
        src_path = root / rel_py
        if not src_path.is_file():
            raise NativeBuildError(f"native compile failed for {mod}: source file {rel_py} missing")
        source_hashes[mod] = _source_sha256(src_path)
        c_file = c_dir / (mod.replace(".", "/") + ".c")
        _cython_to_c(root, mod, rel_py, c_file)
        c_files.append((mod, c_file))

    # Phase 2: Compile and link C files in parallel via subprocesses (no shared mutable state).
    max_workers = workers if workers is not None else min(4, max(1, os.cpu_count() or 2))
    built: list[Path] = []
    if max_workers <= 1 or len(c_files) <= 1:
        for mod, c_file in c_files:
            built.append(
                _compile_and_link_one(c_dir, mod, c_file, temp_dir, lib_dir, cc, linker, include_dirs, lib_dirs, env)
            )
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {
                pool.submit(
                    _compile_and_link_one, c_dir, mod, c_file, temp_dir, lib_dir, cc, linker, include_dirs, lib_dirs,
                    env,
                ): mod
                for mod, c_file in c_files
            }
            for fut in as_completed(futs):
                built.append(fut.result())
    write_manifest(root, out_dir, targets, hashes=source_hashes)
    return sorted(built)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile core backpost modules to native .pyd files.")
    parser.add_argument("--build-dir", type=Path, default=DEFAULT_BUILD_DIR,
                        help=f"Output build directory (default {DEFAULT_BUILD_DIR})")
    parser.add_argument("--workers", type=int, default=None, help="Parallel C compiler workers")
    parser.add_argument("--list", action="store_true", help="Print compile and bytecode lists without compiling")
    args = parser.parse_args(argv)
    if args.list:
        comp = compile_list(ROOT)
        bc = bytecode_list(ROOT)
        print(f"compiled ({len(comp)}): {', '.join(comp)}")
        print(f"bytecode ({len(bc)}):")
        for mod in bc:
            print(f"  {mod}: {BYTECODE_MODULES[mod]}")
        return 0
    t0 = time.monotonic()
    try:
        built = compile_modules(ROOT, args.build_dir, workers=args.workers)
    except NativeBuildError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1
    total = sum(p.stat().st_size for p in built)
    print(f"native: compiled {len(built)} modules ({total / 1e6:.2f} MB) in {time.monotonic() - t0:.1f} s",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
