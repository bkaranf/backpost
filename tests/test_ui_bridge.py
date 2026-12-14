"""Tests of the UI bridge and the surface error boundary."""
import re
import shutil
import subprocess
from pathlib import Path
import pytest


# --- surface boundary ---
# one error boundary per surface (ui/src/SurfaceBoundary.tsx, wrapped in by ui/src/mount.ts in the slot path
# and the own-root path). tools/ui_boundary.mjs drives the built bundles in a real browser engine: a surface that
# throws shows the fallback card ("This page hit a fault.", the message as text, "Reload this page"), the other
# surfaces and the tab bar live on, the button mounts the surface again, an overlay surface draws nothing and does not
# paint. Reset rule: the button and also new props; one try and one log line per faulting update;
# a faulted overlay surface draws again at the host's next update.
ROOT = Path(__file__).resolve().parents[1]
# the pins on mount.ts, overlay-entry.tsx, SurfaceBoundary.tsx, bridge.ts, MatchCard.tsx, match-card.css and
# controller.ts left. The boundary as it behaves: tools/ui_boundary.mjs (test_ui_bridge_slow.py
# test_boundary_catches_a_faulting_surface); the wrapper's rule, the card states and the hidden window: tools/ui_bridge.mjs
# (test_wrapper_*, test_settle_properties, test_card_states_*, test_no_bridge_call_while_hidden).


def _bridge_timer(name: str) -> int | None:
    """timeoutOf(name) of ui/src/bridge.ts, run in node (types stripped)."""
    import json
    node = shutil.which("node")
    assert node, "node is not on PATH"
    url = (ROOT / "ui" / "src" / "bridge.ts").as_uri()
    script = (f"globalThis.window = {{}}; const b = await import({json.dumps(url)}); "
              f"console.log(JSON.stringify(b.timeoutOf({json.dumps(name)})));")
    run = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_set_startup_timer_outlasts_the_shortcut_powershell():
    """Api.set_startup runs PowerShell with a 30 s limit (app_settings.set_startup); the page's timer must not
    end first, or a slow start shows "Not saved" while the shortcut is made."""
    assert _bridge_timer("set_startup") >= 35000
    assert _bridge_timer("startup") == 8000  # the other calls keep the "*" timer


def test_journal_bridge_methods_require_object_shape():
    """Every journal_* bridge method rejects null and array answers as bad_shape (ui/src/bridge.ts SHAPES)."""
    import json
    node = shutil.which("node")
    assert node, "node is not on PATH"
    url = (ROOT / "ui" / "src" / "bridge.ts").as_uri()
    methods = ("journal_today", "journal_save", "journal_add_name", "journal_rename_name",
               "journal_remove_name", "journal_stats")
    script = (
        f"const b = await import({json.dumps(url)});\n"
        f"const methods = {json.dumps(list(methods))};\n"
        "const out = {};\n"
        "for (const bad of [null, []]) {\n"
        "  globalThis.window = {pywebview: {api: Object.fromEntries(methods.map(m => [m, () => bad]))}};\n"
        "  for (const m of methods) {\n"
        "    const r = await b.callWith({log: false}, m);\n"
        "    out[`${m}:${bad === null ? 'null' : 'arr'}`] = r.ok ? 'ok' : r.kind;\n"
        "  }\n"
        "}\n"
        "console.log(JSON.stringify(out));\n"
    )
    run = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout.strip().splitlines()[-1])
    assert all(v == "bad_shape" for v in got.values()) and len(got) == len(methods) * 2, got


# --- bridge ---
# ---------------------------------------------------------------- the real-window tray check (tools/win_tray.py)
def _tool(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"bridge_{name}", ROOT / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tray_check_verdict():
    tray = _tool("win_tray")
    ok = {"ok": True, "detail": "no call while hidden, one refresh on each show"}
    assert tray.judge({"shown": ok, "hidden-start": ok}) == "tray: ok"
    assert tray.judge({}) == "tray: FAIL no result"
    line = tray.judge({"shown": {"ok": False, "detail": "10 calls in 12 s in the tray"}, "hidden-start": ok})
    assert line == "tray: FAIL shown: 10 calls in 12 s in the tray"
    assert tray.judge({"shown": ok, "hidden-start": None}).startswith("tray: FAIL hidden-start: ")
    assert tray.HIDDEN_S == 12.0
    # the stub answers every method the engine's bridge offers the page (in place of a read of bridge.ts; every
    # call the drawn pages make: test_ui_bridge_slow.py test_tray_check_verdict)
    from backpost import app
    offered = {n for n in dir(app.Api) if not n.startswith("_") and callable(getattr(app.Api, n))}
    assert set(tray.API_NAMES) <= offered, set(tray.API_NAMES) - offered
