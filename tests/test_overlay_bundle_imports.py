"""The built overlay bundle carries no Astryx component it never draws.

backpost/static/ui/overlay.js reaches the theme wrapper (ui/src/theme.tsx) only; the app's fault card
(ui/src/FaultCard.tsx: Astryx Card, Button, Text and VStack) ships in backpost/static/ui/app.js alone. The card as the
app draws it: tools/ui_boundary.mjs (tests/test_ui_bridge_slow.py)."""
from __future__ import annotations

from helpers_node_ts import ROOT

BUILT_UI = ROOT / "backpost" / "static" / "ui"
SMOKE_BUNDLE = ROOT / "ui" / "dist" / "smoke.js"
PROBE_MARKERS = ("__probe", "data-probe")
SHIPPED_APP_FILES = ("app.js", "app.css", "base.css", "chart.js", "overlay.js", "overlay.css")

# Markers of FaultCard and its Astryx components: each must be present in app.js (positive control) and absent from
# overlay.js. If an Astryx upgrade renames a marker, the app.js check fails instead of letting overlay.js pass silently.
FORBIDDEN = {
    "fault card": ("Reload this page", "This page hit a fault.", "data-surface-fault"),
    "Astryx Button": ("isInterruptible", "astryx-pressable"),
    "Astryx Card": ("astryx-card-padding",),
    "Astryx Text": ("astryx-text-overflow-wrap",),
}


def _check_bundles(overlay: str, app: str) -> None:
    assert "data-astryx-theme" in overlay, "overlay.js lacks the Astryx theme wrapper"
    missing = {what: [m for m in markers if m not in app] for what, markers in FORBIDDEN.items()}
    missing = {what: hits for what, hits in missing.items() if hits}
    assert not missing, f"app.js positive control lacks expected markers: {missing}"
    leaked = {what: [m for m in markers if m in overlay] for what, markers in FORBIDDEN.items()}
    leaked = {what: hits for what, hits in leaked.items() if hits}
    assert not leaked, f"overlay.js carries app-only fault card or Astryx component code: {leaked}"


def test_overlay_bundle_imports_no_astryx_component():
    overlay_path = BUILT_UI / "overlay.js"
    app_path = BUILT_UI / "app.js"
    assert overlay_path.is_file(), "overlay.js is not built (ui: npm run build)"
    assert app_path.is_file(), "app.js is not built (ui: npm run build)"
    _check_bundles(overlay_path.read_text(encoding="utf-8"), app_path.read_text(encoding="utf-8"))


def test_shipped_bundles_hold_no_probe_code():
    """The diagnostic __probe surface lives only in the check entry (ui/dist/smoke.js), never in shipped files."""
    assert SMOKE_BUNDLE.is_file(), "ui/dist/smoke.js is not built (ui: npm run build)"
    smoke_text = SMOKE_BUNDLE.read_text(encoding="utf-8")
    missing = [m for m in PROBE_MARKERS if m not in smoke_text]
    assert not missing, f"ui/dist/smoke.js positive control lacks probe markers: {missing}"
    assert not list(BUILT_UI.glob("smoke.*")), "check-only smoke bundle must not be written into backpost/static/ui"
    for name in SHIPPED_APP_FILES:
        path = BUILT_UI / name
        assert path.is_file(), f"{name} is not built (ui: npm run build)"
        text = path.read_text(encoding="utf-8")
        leaked = [m for m in PROBE_MARKERS if m in text]
        assert not leaked, f"shipped {name} carries test-only probe markers: {leaked}"
