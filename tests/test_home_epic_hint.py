"""Home, Setup and Session no longer show Epic sign-in or Download now controls."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_home_and_setup_have_no_epic_sign_in_or_download_controls():
    home = _text(ROOT / "ui" / "src" / "surfaces" / "Home.tsx")
    setup = _text(ROOT / "ui" / "src" / "surfaces" / "Setup.tsx")
    session = _text(ROOT / "ui" / "src" / "surfaces" / "Session.tsx")
    assert "EPIC_HINT" not in home
    assert "su-epic" not in home
    assert "Sign in to Epic" not in home
    for token in ("epic-card", "epic-sign-in", "epic-sign-out", "setup-fetch", "Download now", "manual-on"):
        assert token not in setup, token
    assert "s-sign-in" not in session
    assert "Sign in to Epic" not in session
