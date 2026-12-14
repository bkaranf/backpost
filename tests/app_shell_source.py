"""The app window's page as the tests draw it, after the old page scripts left.

app.js became the React shell (ui/src/shell), debrief.js became ui/src/overlay-host.ts. The readers of the
shell's and the surfaces' source text left (the checks read the drawn page: tests/ui_render.py); what stays draws the
page (rendered_app_html, harness)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


BUNDLE_TAG = '<script defer src="../ui/app.js"></script>'


def harness(page: str, before: str, after: str) -> str:
    """A test harness of app.html: inline `before` (a stub bridge) ahead of the bundle and `after` (a probe) behind it.
    The page's content security policy refuses inline scripts, so the harness copy goes without it."""
    import re
    assert page.count(BUNDLE_TAG) == 1, "app.html loads the bundle once"
    page = re.sub(r'<meta http-equiv="Content-Security-Policy"[^>]*>', "", page)
    return page.replace(BUNDLE_TAG, before + BUNDLE_TAG + after, 1)


def edge_path():
    import shutil
    return next((p for p in (shutil.which("msedge"), r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                             r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if p and Path(p).is_file()), None)


_DOM = {}


def rendered_app_html() -> str:
    """app.html as the window shows it with no bridge: the shell the bundle draws (headless Edge --dump-dom, once per
    run). Static pins on the shell's markup (tabs, pages, hosts) read this."""
    if "dom" not in _DOM:
        import os
        import subprocess
        import tempfile
        edge = edge_path()
        assert edge, "Microsoft Edge is needed to draw the app page"
        assert (ROOT / "backpost" / "static" / "ui" / "app.js").is_file(), "the UI bundle is not built (ui: npm run build)"
        page = ROOT / "backpost" / "static" / "app" / "app.html"
        with tempfile.TemporaryDirectory() as tmp:
            out = subprocess.run(
                [edge, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                 "--allow-file-access-from-files", f"--user-data-dir={tmp}", "--window-size=1280,800",
                 "--virtual-time-budget=5000", "--dump-dom", page.as_uri()],
                capture_output=True, text=True, encoding="utf-8", timeout=180,
                env={k: v for k, v in os.environ.items() if k.upper() != "__COMPAT_LAYER"}).stdout
        assert 'class="tbar tabbar"' in out, ("the app page drew no shell", out[-1500:])
        _DOM["dom"] = out
    return _DOM["dom"]
