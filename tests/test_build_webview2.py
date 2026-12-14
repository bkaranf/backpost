"""The release check (build_release._runtime_problems, run by check_build before the pack) wants all
three WebView2 loaders. pywebview's edgechromium adds runtimes/win-arm64, win-x64 and win-x86 to the path at import,
and the frozen app does not start without each. A fake _internal folder in tmp_path; no build."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LOADER = "webview/lib/runtimes/{}/native/WebView2Loader.dll"
MANAGED = ("webview/lib/Microsoft.Web.WebView2.Core.dll", "webview/lib/Microsoft.Web.WebView2.WinForms.dll")
PYSTRAY = ("pystray/__init__.py", "licenses/pystray/COPYING", "licenses/pystray/COPYING.LGPL",
           "licenses/pystray/SOURCE.txt")


@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))
    spec = importlib.util.spec_from_file_location("build_release_webview2", REPO / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tree(br, root: Path, platforms) -> tuple[Path, Path]:
    """A fake <onedir>/_internal with every other checked file, and the loaders of `platforms` only."""
    internal = root / "_internal"
    files = {**{rel: b"{}" for rel in br.RUNTIME_JSON}, **{rel: b"x" for rel in PYSTRAY + MANAGED},
             **{LOADER.format(p): b"dll" for p in platforms}}
    for rel, data in files.items():
        (internal / rel).parent.mkdir(parents=True, exist_ok=True)
        (internal / rel).write_bytes(data)
    static_src = root / "static_src"  # empty: the static check wants nothing
    static_src.mkdir()
    return internal, static_src


def test_the_three_loaders_pass(br, tmp_path):
    internal, static_src = _tree(br, tmp_path, ("win-x64", "win-arm64", "win-x86"))
    assert br._runtime_problems(internal, static_src) == []


@pytest.mark.parametrize("missing", ["win-arm64", "win-x86", "win-x64"])
def test_a_missing_loader_fails_the_build(br, tmp_path, missing):
    present = [p for p in ("win-x64", "win-arm64", "win-x86") if p != missing]
    internal, static_src = _tree(br, tmp_path, present)
    probs = br._runtime_problems(internal, static_src)
    assert probs == [f"webview2: {LOADER.format(missing)} missing in the build"], probs


def test_only_the_x64_loader_fails_the_build(br, tmp_path):
    """A build that carries the x64 loader only."""
    internal, static_src = _tree(br, tmp_path, ("win-x64",))
    probs = br._runtime_problems(internal, static_src)
    assert sorted(probs) == sorted(f"webview2: {LOADER.format(p)} missing in the build" for p in ("win-arm64", "win-x86"))
