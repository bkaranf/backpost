"""Fast gate test running tools/lint_silent_except.py against the checkout."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("lint_silent_except_tool", ROOT / "tools" / "lint_silent_except.py")
lint_tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lint_tool)


def test_checkout_passes_silent_except_lint(capsys):
    code = lint_tool.main(["--root", str(ROOT)])
    out = capsys.readouterr().out.strip()
    lines = out.splitlines()
    assert code == 0, out
    assert lines and lines[-1].startswith("silent except: ok"), out


def test_silent_except_fails_and_names_site(tmp_path, capsys):
    pkg = tmp_path / "backpost"
    pkg.mkdir()
    (pkg / "sample.py").write_text(
        "def swallow():\n"
        "    try:\n"
        "        return 1\n"
        "    except ValueError:\n"
        "        pass\n",
        encoding="utf-8",
    )
    allow = tmp_path / "empty.allow"
    allow.write_text("", encoding="utf-8")

    code = lint_tool.main(["--root", str(tmp_path), "--allow", str(allow)])
    out = capsys.readouterr().out.strip()
    assert code == 1, out
    assert "backpost/sample.py:4: swallow: except ValueError" in out, out
    assert "silent except: FAIL 1 new, 0 stale" in out, out


def test_an_allow_entry_for_an_absent_file_is_not_stale_but_one_for_a_present_file_is(tmp_path, capsys):
    pkg = tmp_path / "backpost"
    pkg.mkdir()
    (pkg / "present.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    allow = tmp_path / "one.allow"
    allow.write_text("backpost/gone.py | run | KeyboardInterrupt | an owner-only module the tree lacks\n", encoding="utf-8")
    assert lint_tool.main(["--root", str(tmp_path), "--allow", str(allow)]) == 0, capsys.readouterr().out
    allow.write_text("backpost/present.py | ok | OSError | no such handler\n", encoding="utf-8")
    assert lint_tool.main(["--root", str(tmp_path), "--allow", str(allow)]) == 1
    assert "silent except: FAIL 0 new, 1 stale" in capsys.readouterr().out
