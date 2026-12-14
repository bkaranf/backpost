"""The "still watching, quit from the tray" balloon shows once per install: a marker in the
state folder beside settings.json holds that it showed. Two _App objects over one state folder are two starts."""
from types import SimpleNamespace

from backpost import app, app_settings, brand, frozen


class _Icon:
    def __init__(self, fail=False):
        self.notes, self.fail = [], fail

    def notify(self, text, title):
        if self.fail:
            raise OSError("the shell refused the balloon")
        self.notes.append((text, title))


def _start(fail=False):
    """One app start: the window closes to the tray twice."""
    a = app._App(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    a.icon, a.window = _Icon(fail), SimpleNamespace(hide=lambda: None)
    assert a.on_closing() is False and a.on_closing() is False, "closing hides to the tray"
    return a


def test_the_tray_notice_shows_at_the_first_start_and_not_at_the_second(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    assert _start().icon.notes == [(app.HIDE_NOTICE, brand.NAME)], "the first start shows it once"
    assert (frozen.state_dir() / app_settings.TRAY_NOTICE_MARKER).is_file()
    assert frozen.state_dir().parent == tmp_path / "lad"
    assert _start().icon.notes == [], "a second start shows no balloon"


def test_a_balloon_that_did_not_show_comes_at_the_next_start(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    _start(fail=True)
    assert app_settings.tray_notice_due() is True, "a refused balloon writes no marker"
    assert _start().icon.notes == [(app.HIDE_NOTICE, brand.NAME)]
    assert app_settings.tray_notice_due() is False
