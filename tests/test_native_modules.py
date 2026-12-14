"""Native Cython module compilation list, compiler refusal, and PyInstaller spec rules.

No test here requires a C++ compiler or runs PyInstaller.
"""
from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SPEC = REPO / "packaging" / "backpost.spec"


@pytest.fixture
def nm():
    spec = importlib.util.spec_from_file_location("native_modules_under_test", REPO / "tools" / "native_modules.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _discover_runpy_targets(root: Path) -> set[str]:
    """Find every backpost.* module invoked via --module, module_command(), runpy.run_module(), -m, or __main__."""
    targets: set[str] = set()
    patterns = (
        re.compile(r"""--module["']?\s*,?\s*["']?(backpost(?:\.[A-Za-z0-9_]+)*)"""),
        re.compile(r"""module_command\(\s*["'](backpost(?:\.[A-Za-z0-9_]+)*)["']"""),
        re.compile(r"""run_module\(\s*["'](backpost(?:\.[A-Za-z0-9_]+)*)["']"""),
        re.compile(r"""["']-m["']\s*,\s*["'](backpost\.[A-Za-z0-9_.]+)["']"""),
    )
    for folder in (root / "backpost", root / "packaging", root / "tools"):
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for pat in patterns:
                targets.update(pat.findall(text))
    pkg = root / "backpost"
    if pkg.is_dir():
        for path in sorted(pkg.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if re.search(r"""^if\s+__name__\s*==\s*["']__main__["']\s*:""", text, re.MULTILINE):
                rel = path.relative_to(root).with_suffix("")
                parts = list(rel.parts)
                if parts[-1] == "__init__":
                    parts = parts[:-1]
                targets.add(".".join(parts))
    return targets


def test_compile_list_and_bytecode_table_partition_shipped_modules(nm):
    shipped = set(nm.shipped_modules(REPO))
    compiled = set(nm.compile_list(REPO))
    bytecode = set(nm.bytecode_list(REPO))
    assert shipped, "no shipped backpost modules discovered"
    assert compiled, "compile list is empty"
    assert compiled.isdisjoint(bytecode), compiled & bytecode
    assert compiled | bytecode == shipped
    for mod, reason in nm.BYTECODE_MODULES.items():
        assert isinstance(reason, str) and reason.strip(), f"{mod} lacks a reason"
        assert mod in shipped, f"stale BYTECODE_MODULES entry: {mod}"
    for excluded in nm.EXCLUDED_OWNER_MODULES:
        assert excluded not in shipped and excluded not in compiled and excluded not in bytecode


def test_new_module_in_backpost_lands_in_compile_list_without_edit(nm, tmp_path):
    pkg = tmp_path / "backpost"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text("", encoding="utf-8")
    (pkg / "brand_new_feature.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "rank_refresh.py").write_text("owner = True\n", encoding="utf-8")
    comp = nm.compile_list(tmp_path)
    bc = nm.bytecode_list(tmp_path)
    assert comp == ["backpost.brand_new_feature"]
    assert bc == ["backpost", "backpost.app"]


def test_runpy_targets_and_js_api_modules_stay_bytecode(nm):
    discovered = _discover_runpy_targets(REPO)
    assert {"backpost.__main__", "backpost.debriefwin", "backpost.subtr_probe", "backpost.detail_probe"} <= discovered
    for target in sorted(discovered):
        assert target in nm.BYTECODE_MODULES, f"runpy/__main__ target {target} must stay in BYTECODE_MODULES"
    for js_api_mod in ("backpost.app", "backpost.debriefwin"):
        assert js_api_mod in nm.BYTECODE_MODULES, f"js_api module {js_api_mod} must stay in BYTECODE_MODULES"
    assert "backpost" in nm.BYTECODE_MODULES


def test_new_module_caller_of_compiled_module_is_discovered(nm, tmp_path):
    """A new --module, run_module, or -m caller of a compiled module is discovered and missing from BYTECODE_MODULES."""
    for rel, code in (
        ("tools/new_tool.py", 'cmd = [exe, "--module", "backpost.db"]\n'),
        ("packaging/extra.py", 'runpy.run_module("backpost.replay")\n'),
        ("backpost/helper.py", 'cmd = [py, "-m", "backpost.config"]\n'),
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(code, encoding="utf-8")
    discovered = _discover_runpy_targets(tmp_path)
    assert {"backpost.db", "backpost.replay", "backpost.config"} <= discovered
    assert not (discovered <= set(nm.BYTECODE_MODULES))


def test_compiler_directives_preserve_python_semantics(nm):
    assert nm.COMPILER_DIRECTIVES["language_level"] == 3
    assert nm.COMPILER_DIRECTIVES["annotation_typing"] is False


def test_c_compile_keeps_string_tables_uncompressed(nm, tmp_path, monkeypatch):
    c_dir = tmp_path / "c"
    c_file = c_dir / "backpost" / "sample.c"
    c_file.parent.mkdir(parents=True)
    c_file.write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return types.SimpleNamespace(returncode=1, stdout="stop", stderr="")

    monkeypatch.setattr(nm.subprocess, "run", fake_run)
    with pytest.raises(nm.NativeBuildError):
        nm._compile_and_link_one(c_dir, "backpost.sample", c_file, tmp_path / "temp", tmp_path / "lib",
                                 "cl.exe", "link.exe", [], [], {})
    assert calls[0][0] == "cl.exe"
    assert "/DCYTHON_COMPRESS_STRINGS=0" in calls[0]


def test_missing_compiler_refuses_before_writing_anything(nm, tmp_path):
    build_dir = tmp_path / "native_out"

    def broken_factory():
        raise RuntimeError("Unable to find Visual Studio.\nInstall Build Tools.")

    with pytest.raises(nm.CompilerMissing) as exc_info:
        nm.compile_modules(tmp_path, build_dir, modules=["backpost.sample"], compiler_factory=broken_factory)
    msg = str(exc_info.value)
    assert "Visual Studio C++ Build Tools" in msg, msg
    assert "\n" not in msg, f"compiler refusal must stay one line: {msg!r}"
    assert not build_dir.exists(), "missing compiler must fail before creating build_dir"

    def empty_cc_factory():
        return types.SimpleNamespace(cc="")

    with pytest.raises(nm.CompilerMissing, match=r"Visual Studio C\+\+ Build Tools"):
        nm.check_compiler(compiler_factory=empty_cc_factory)


def test_missing_cython_refuses_with_clear_line_before_writing_anything(nm, tmp_path, monkeypatch):
    build_dir = tmp_path / "native_out"
    monkeypatch.setitem(sys.modules, "Cython", None)
    with pytest.raises(nm.CompilerMissing) as exc_info:
        nm.compile_modules(tmp_path, build_dir, modules=["backpost.sample"])
    msg = str(exc_info.value)
    assert "Cython" in msg and "requirements-dev.txt" in msg and "\n" not in msg, msg
    assert not build_dir.exists(), "missing Cython must fail before creating build_dir"


def test_locked_build_dir_raises_native_build_error(nm, tmp_path, monkeypatch):
    build_dir = tmp_path / "locked_native"
    build_dir.mkdir()
    fake_compiler = types.SimpleNamespace(cc="cl.exe", linker="link.exe", include_dirs=[], library_dirs=[], _paths="")

    def fail_rmtree(_path):
        raise PermissionError("file is locked by another process")

    monkeypatch.setattr(nm.shutil, "rmtree", fail_rmtree)
    with pytest.raises(nm.NativeBuildError, match=r"cannot prepare.*PermissionError"):
        nm.compile_modules(
            tmp_path, build_dir, modules=["backpost.sample"], compiler_factory=lambda: fake_compiler,
        )


def test_verify_compiled_checks_presence_tag_and_source_freshness(nm, tmp_path):
    pkg = tmp_path / "backpost"
    pkg.mkdir()
    src = pkg / "db.py"
    src.write_text("x = 1\n", encoding="utf-8")
    build_dir = tmp_path / "build" / "native"
    pyd = build_dir / "lib" / "backpost" / nm.pyd_filename("backpost.db")
    pyd.parent.mkdir(parents=True)
    pyd.write_bytes(b"MZ")

    # Missing manifest refuses
    with pytest.raises(nm.NativeBuildError, match=r"manifest missing"):
        nm.verify_compiled(tmp_path, build_dir, ["backpost.db"])

    # Fresh manifest passes
    nm.write_manifest(tmp_path, build_dir, ["backpost.db"])
    assert nm.verify_compiled(tmp_path, build_dir, ["backpost.db"]) == [pyd]

    # Wrong EXT_SUFFIX refuses
    nm.write_manifest(tmp_path, build_dir, ["backpost.db"], ext_suffix=".cp311-win_amd64.pyd")
    with pytest.raises(nm.NativeBuildError, match=r"cp311-win_amd64"):
        nm.verify_compiled(tmp_path, build_dir, ["backpost.db"])

    # Source modified after compile refuses as stale
    nm.write_manifest(tmp_path, build_dir, ["backpost.db"])
    src.write_text("x = 2\n", encoding="utf-8")
    with pytest.raises(nm.NativeBuildError, match=r"backpost\.db.*stale"):
        nm.verify_compiled(tmp_path, build_dir, ["backpost.db"])

    # Missing .pyd refuses naming module
    pyd.unlink()
    with pytest.raises(nm.NativeBuildError, match=r"backpost\.db.*missing"):
        nm.verify_compiled(tmp_path, build_dir, ["backpost.db"])


def test_missing_source_module_fails_naming_module(nm, tmp_path):
    (tmp_path / "backpost").mkdir()
    fake_compiler = types.SimpleNamespace(cc="cl.exe", linker="link.exe", include_dirs=[], library_dirs=[], _paths="")
    with pytest.raises(nm.NativeBuildError, match=r"backpost\.does_not_exist"):
        nm.compile_modules(
            tmp_path, tmp_path / "out", modules=["backpost.does_not_exist"],
            compiler_factory=lambda: fake_compiler,
        )


def test_spec_strips_compiled_modules_from_pyz_and_keeps_webview_pystray_modes(nm, tmp_path, monkeypatch):
    hooks = types.ModuleType("PyInstaller.utils.hooks")
    shipped = ["backpost", "backpost.__main__", "backpost.app", "backpost.debriefwin",
               "backpost.db", "backpost.replay", "backpost.rank_refresh"]
    hooks.collect_submodules = lambda name: list(shipped)
    for mod_name, mod in (("PyInstaller", types.ModuleType("PyInstaller")),
                          ("PyInstaller.utils", types.ModuleType("PyInstaller.utils")),
                          ("PyInstaller.utils.hooks", hooks)):
        monkeypatch.setitem(sys.modules, mod_name, mod)

    seen_analysis: dict = {}
    seen_pyz: list = []

    def analysis(scripts, **kw):
        seen_analysis.update(kw)
        pure = [(m, f"{m.replace('.', '/')}.py", "PYMODULE") for m in kw["hiddenimports"] if m.startswith("backpost")]
        pure.append(("urllib.request", "urllib/request.py", "PYMODULE"))
        return types.SimpleNamespace(pure=pure, scripts=[], binaries=[], datas=kw["datas"])

    def pyz(pure, *a, **k):
        seen_pyz.extend(pure)
        return None

    root = tmp_path / "root"
    (root / "packaging").mkdir(parents=True, exist_ok=True)
    glb = {"__name__": "__main__", "SPECPATH": str(root / "packaging"), "Analysis": analysis,
           "PYZ": pyz, "EXE": lambda *a, **k: None, "COLLECT": lambda *a, **k: None}
    exec(compile(SPEC.read_text(encoding="utf-8"), str(SPEC), "exec"), glb)

    modes = seen_analysis["module_collection_mode"]
    assert modes["webview"] == "pyz+py"
    assert modes["pystray"] == "py"
    assert modes["backpost"] == "pyz"
    pyz_names = {entry[0] for entry in seen_pyz}
    assert "backpost.db" not in pyz_names and "backpost.replay" not in pyz_names
    assert {"backpost", "backpost.__main__", "backpost.app", "backpost.debriefwin"} <= pyz_names
    assert "urllib.request" in pyz_names


def test_spec_adds_verified_pyds_and_refuses_missing_or_stale_pyd(nm, tmp_path, monkeypatch):
    hooks = types.ModuleType("PyInstaller.utils.hooks")
    shipped = ["backpost", "backpost.__main__", "backpost.app", "backpost.db"]
    hooks.collect_submodules = lambda name: list(shipped)
    for mod_name, mod in (("PyInstaller", types.ModuleType("PyInstaller")),
                          ("PyInstaller.utils", types.ModuleType("PyInstaller.utils")),
                          ("PyInstaller.utils.hooks", hooks)):
        monkeypatch.setitem(sys.modules, mod_name, mod)

    def run_spec_at(root: Path):
        binaries: list = []

        def analysis(scripts, **kw):
            pure = [
                (m, f"{m.replace('.', '/')}.py", "PYMODULE")
                for m in kw["hiddenimports"] if m.startswith("backpost")
            ]
            obj = types.SimpleNamespace(pure=pure, scripts=[], binaries=binaries, datas=kw["datas"])
            return obj

        glb = {"__name__": "__main__", "SPECPATH": str(root / "packaging"), "Analysis": analysis,
               "PYZ": lambda *a, **k: None, "EXE": lambda *a, **k: None, "COLLECT": lambda *a, **k: None}
        exec(compile(SPEC.read_text(encoding="utf-8"), str(SPEC), "exec"), glb)
        return binaries

    root = tmp_path / "root"
    (root / "packaging").mkdir(parents=True)
    (root / "backpost").mkdir(parents=True)
    (root / "backpost" / "db.py").write_text("v = 1\n", encoding="utf-8")

    # Missing .pyd stops the spec with one clear line
    with pytest.raises(SystemExit) as exc_missing:
        run_spec_at(root)
    assert "backpost.db" in str(exc_missing.value) and "missing" in str(exc_missing.value)

    # Fresh .pyd + manifest is added to a.binaries as EXTENSION
    pyd = root / "build" / "native" / "lib" / "backpost" / nm.pyd_filename("backpost.db")
    pyd.parent.mkdir(parents=True)
    pyd.write_bytes(b"MZ")
    nm.write_manifest(root, root / "build" / "native", ["backpost.db"])
    bins = run_spec_at(root)
    assert (f"backpost/{pyd.name}", str(pyd), "EXTENSION") in bins, bins

    # Stale .pyd after source edit stops the spec
    (root / "backpost" / "db.py").write_text("v = 2\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_stale:
        run_spec_at(root)
    assert "backpost.db" in str(exc_stale.value) and "stale" in str(exc_stale.value)
