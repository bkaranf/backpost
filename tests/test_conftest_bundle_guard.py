"""tests/conftest.py refuses a run whose built ui bundle is older than the
ui sources (a stale bundle makes the tests that load it fail falsely). Temp trees only."""
from __future__ import annotations

import importlib.util
import os
import shutil
from pathlib import Path

import conftest

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ("app.js", "app.css", "overlay.js", "overlay.css")


def _tree(tmp_path, bundle_age, source_age, extra=()):
    root = tmp_path / "tree"
    (root / "tools").mkdir(parents=True)
    shutil.copy(ROOT / "tools" / "ui_bundle_check.py", root / "tools" / "ui_bundle_check.py")
    ui = root / "backpost" / "static" / "ui"
    ui.mkdir(parents=True)
    src = root / "ui" / "src" / "app-entry.tsx"
    src.parent.mkdir(parents=True)
    src.write_text("x", encoding="utf-8")
    os.utime(src, (1_700_000_000 - source_age,) * 2)
    # Plus every file the copied tool's own BUNDLE names (base.css too), so its STALE line is not MISSING
    tool = importlib.util.spec_from_file_location("ui_bundle_check_tree", root / "tools" / "ui_bundle_check.py")
    check = importlib.util.module_from_spec(tool)
    tool.loader.exec_module(check)
    for name in dict.fromkeys(BUNDLE + tuple(check.BUNDLE) + tuple(extra)):
        (ui / name).write_text("b", encoding="utf-8")
        os.utime(ui / name, (1_700_000_000 - bundle_age,) * 2)
    return root


def test_stale_bundle_is_refused(tmp_path):
    line = conftest.stale_bundle_refusal(_tree(tmp_path, bundle_age=3600, source_age=60))
    assert line.startswith("ui bundle: STALE ui/src/app-entry.tsx"), line
    assert line.endswith("(a stale bundle makes the tests that load it fail falsely)")


def test_fresh_bundle_passes(tmp_path):
    assert conftest.stale_bundle_refusal(_tree(tmp_path, bundle_age=60, source_age=3600)) is None


def test_both_bundle_layouts(tmp_path):
    """The release ships the shared stylesheets once as base.css beside the four bundle files: the guard
    holds for that layout too (stale refused, fresh passes), with no file list of its own to update."""
    base = ("base.css",)
    assert conftest.stale_bundle_refusal(_tree(tmp_path / "a", 3600, 60, extra=base)).startswith("ui bundle: STALE")
    assert conftest.stale_bundle_refusal(_tree(tmp_path / "b", 60, 3600, extra=base)) is None
    source = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    guard = source[source.index("def stale_bundle_refusal"):source.index("def pytest_sessionstart")]
    assert "app.css" not in guard and "overlay.js" not in guard, "the guard pins no bundle file list"


def test_missing_bundle_or_tool_has_no_guard(tmp_path):
    root = _tree(tmp_path, bundle_age=3600, source_age=60)
    (root / "backpost" / "static" / "ui" / "overlay.css").unlink()
    assert conftest.stale_bundle_refusal(root) is None  # a fresh checkout has no bundle: the gate builds it
    root = _tree(tmp_path / "b", bundle_age=3600, source_age=60)
    (root / "tools" / "ui_bundle_check.py").unlink()
    assert conftest.stale_bundle_refusal(root) is None
    root = _tree(tmp_path / "c", bundle_age=3600, source_age=60)
    shutil.rmtree(root / "backpost" / "static" / "ui")  # a tmp tree of this test only
    assert conftest.stale_bundle_refusal(root) is None


def test_this_tree_passes_the_guard():
    """The run that holds this test passed pytest_sessionstart: the bundle here is missing or fresh."""
    assert conftest.stale_bundle_refusal(ROOT) is None
