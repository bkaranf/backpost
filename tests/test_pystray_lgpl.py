"""pystray (LGPLv3) ships replaceable and with its licence texts.

The spec packaging/backpost.spec runs here without PyInstaller: its PyInstaller import is faked and Analysis, PYZ,
EXE and COLLECT only record their arguments (SPECPATH points into tmp, so the spec writes its SOURCE.txt there).
A fake onedir is then laid out from what the spec asked for: the datas under licenses/pystray/ are copied, and each
pystray module goes where PyInstaller's module_collection_mode puts it ('py' = the .py source as a file under
_internal, 'pyc' = a .pyc file, 'pyz' = only inside the PYZ archive, here a zip next to the exes). The release check
build_release._runtime_problems then reads that folder. No build, no PyInstaller run."""
from __future__ import annotations

import importlib.metadata
import importlib.util
import shutil
import sys
import types
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SPEC = REPO / "packaging" / "backpost.spec"
PYSTRAY_FILES = ("pystray/__init__.py", "licenses/pystray/COPYING", "licenses/pystray/COPYING.LGPL",
                 "licenses/pystray/SOURCE.txt")


@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))
    spec = importlib.util.spec_from_file_location("build_release_module", REPO / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_spec(root: Path, monkeypatch, spec_text: str | None = None) -> dict:
    """Execute the spec with SPECPATH = <root>/packaging and fake PyInstaller builders; the Analysis kwargs."""
    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_submodules = lambda name: []
    for name, mod in (("PyInstaller", types.ModuleType("PyInstaller")),
                      ("PyInstaller.utils", types.ModuleType("PyInstaller.utils")),
                      ("PyInstaller.utils.hooks", hooks)):
        monkeypatch.setitem(sys.modules, name, mod)
    seen = {}

    def analysis(scripts, **kw):
        seen.update(kw)
        return types.SimpleNamespace(pure=[], scripts=[], binaries=[], datas=kw["datas"])

    (root / "packaging").mkdir(parents=True, exist_ok=True)
    glb = {"__name__": "__main__", "SPECPATH": str(root / "packaging"), "Analysis": analysis,
           "PYZ": lambda *a, **k: None, "EXE": lambda *a, **k: None, "COLLECT": lambda *a, **k: None}
    exec(compile(spec_text if spec_text is not None else SPEC.read_text(encoding="utf-8"), str(SPEC), "exec"), glb)
    return seen


def collection_mode(mode_dict: dict, name: str) -> set[str]:
    """PyInstaller's rule (building/build_main.py _get_module_collection_mode): the last setting found top-down
    over the dotted name, default 'pyz'; 'pyz+py' and 'py+pyz' are both."""
    mode = "pyz"
    parts = name.split(".")
    for i in range(len(parts)):
        mode = mode_dict.get(".".join(parts[:i + 1]), mode)
    return set(mode.split("+"))


def lay_out(br, onedir: Path, analysis: dict) -> Path:
    """A fake onedir from the spec's Analysis kwargs: the pystray modules by their collection mode, the
    licenses/pystray datas, and the other run-time files, so only a pystray check can complain."""
    internal = onedir / "_internal"
    internal.mkdir(parents=True)
    src_root = Path(importlib.util.find_spec("pystray").origin).parent
    modes = analysis.get("module_collection_mode") or {}
    with zipfile.ZipFile(onedir / "fake.pyz", "w") as pyz:
        for py in sorted(src_root.rglob("*.py")):
            rel = py.relative_to(src_root.parent)
            name = ".".join(rel.with_suffix("").parts)
            name = name.removesuffix(".__init__")
            mode = collection_mode(modes, name)
            if "pyz" in mode:
                pyz.writestr(rel.with_suffix(".pyc").as_posix(), b"fake bytecode")
            if "pyc" in mode:
                (internal / rel).parent.mkdir(parents=True, exist_ok=True)
                (internal / rel.with_suffix(".pyc")).write_bytes(b"fake bytecode")
            if "py" in mode:
                (internal / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(py, internal / rel)
    for src, dest in analysis["datas"]:
        if Path(dest).as_posix().startswith("licenses/pystray"):
            (internal / dest).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, internal / dest / Path(src).name)
    for rel in br.RUNTIME_JSON:
        (internal / rel).parent.mkdir(parents=True, exist_ok=True)
        (internal / rel).write_text("{}", encoding="utf-8")
    for rel in br.RUNTIME_WEBVIEW2:
        (internal / rel).parent.mkdir(parents=True, exist_ok=True)
        (internal / rel).write_bytes(b"dll")
    return internal


def problems(br, internal: Path, tmp_path: Path) -> list[str]:
    static_src = tmp_path / "static_src"  # an empty static source: the static check has nothing to want
    static_src.mkdir(exist_ok=True)
    return br._runtime_problems(internal, static_src)


@pytest.fixture
def built(br, tmp_path, monkeypatch):
    analysis = run_spec(tmp_path / "root", monkeypatch)
    return lay_out(br, tmp_path / "onedir", analysis), analysis


def test_spec_built_folder_passes(br, built, tmp_path):
    internal, analysis = built
    assert problems(br, internal, tmp_path) == [], "the folder the spec asks for fails the check"
    assert (internal / "pystray" / "__init__.py").is_file() and (internal / "pystray" / "_win32.py").is_file()
    dist = importlib.metadata.distribution("pystray")
    for name in ("COPYING", "COPYING.LGPL"):
        shipped = (internal / "licenses" / "pystray" / name).read_bytes()
        assert shipped == Path(dist.locate_file(f"pystray-{dist.version}.dist-info/{name}")).read_bytes(), name
    source = (internal / "licenses" / "pystray" / "SOURCE.txt").read_text(encoding="utf-8")
    assert f"pystray {dist.version}" in source, source
    assert f"https://pypi.org/project/pystray/{dist.version}/" in source, source
    assert "replace" in source and "_internal\\pystray\\" in source, source
    with zipfile.ZipFile(internal.parent / "fake.pyz") as pyz:
        assert not [n for n in pyz.namelist() if n.startswith("pystray/")], "pystray still goes into the PYZ"


@pytest.mark.parametrize("rel", PYSTRAY_FILES)
def test_each_missing_file_is_one_problem(br, built, tmp_path, rel):
    internal, _ = built
    (internal / rel).unlink()
    probs = problems(br, internal, tmp_path)
    assert len(probs) == 1 and rel in probs[0], f"a missing {rel} is not one problem: {probs}"


@pytest.mark.parametrize("rel", PYSTRAY_FILES[1:])
def test_an_empty_licence_file_is_one_problem(br, built, tmp_path, rel):
    internal, _ = built
    (internal / rel).write_bytes(b"")
    probs = problems(br, internal, tmp_path)
    assert probs == [f"licence: {rel} is empty in the build"], probs


@pytest.mark.parametrize("mode", [None, "pyz", "pyc"], ids=["default", "pyz", "pyc"])
def test_pystray_only_in_the_pyz_fails(br, built, tmp_path, mode):
    """pystray inside the (fake) PYZ, or as .pyc only, has no replaceable source file: the check fails."""
    _, analysis = built
    modes = {k: v for k, v in analysis["module_collection_mode"].items() if k != "pystray"}
    if mode:
        modes["pystray"] = mode
    internal = lay_out(br, tmp_path / f"onedir_{mode}", {**analysis, "module_collection_mode": modes})
    assert not (internal / "pystray" / "__init__.py").exists()
    probs = problems(br, internal, tmp_path)
    assert len(probs) == 1 and "pystray/__init__.py" in probs[0], probs


def test_spec_stops_on_a_missing_licence_file(tmp_path, monkeypatch):
    """A pystray dist-info without COPYING.LGPL stops the spec with a message that names the file."""
    info = tmp_path / "site" / "pystray-9.9.9.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pystray\nVersion: 9.9.9\n", encoding="utf-8")
    (info / "COPYING").write_text("GPL text", encoding="utf-8")
    (info / "RECORD").write_text("pystray-9.9.9.dist-info/METADATA,,\npystray-9.9.9.dist-info/COPYING,,\n"
                                 "pystray-9.9.9.dist-info/RECORD,,\n", encoding="utf-8")
    fake = importlib.metadata.PathDistribution(info)
    real = importlib.metadata.distribution
    monkeypatch.setattr(importlib.metadata, "distribution", lambda name: fake if name == "pystray" else real(name))
    with pytest.raises(SystemExit) as exc:
        run_spec(tmp_path / "root", monkeypatch)
    assert "COPYING.LGPL" in str(exc.value) and "9.9.9" in str(exc.value), exc.value
