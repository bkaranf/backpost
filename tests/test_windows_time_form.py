"""the app reads the user's Windows time and date form (backpost/win_format.py) and shows every time in it.

The read reduces the Windows short time picture to 12 or 24 hours and the short date picture to month or day first;
a failed read is logged and gives today's form; the seam BACKPOST_TIME_FORM sets the form without Windows (the suite runs
on "24 dmy", tests/conftest.py). A change of the Windows setting shows once the window opens again (the window's show
reads the form again) and on the next status read; the answers the pages read carry it (`time_form`)."""
import types

import pytest

from backpost import app, app_engine, timeutil, win_format


@pytest.fixture
def restore(monkeypatch):
    yield monkeypatch
    monkeypatch.undo()
    win_format.refresh()  # the suite's form back


@pytest.mark.parametrize("pictures, hour12, month_first", [
    (("h:mm tt", "M/d/yyyy"), True, True),  # 12-hour, month-first
    (("HH:mm", "dd/MM/yyyy"), False, False),  # United Kingdom
    (("HH:mm", "dd.MM.yyyy"), False, False),  # Germany
    (("H:mm", "d/M/yyyy"), False, False),
    (("hh:mm tt", "dd/MM/yyyy"), True, False),  # India
    (("tt h:mm", "yyyy-MM-dd"), True, True),  # a year-first date: the month comes before the day
    (("HH:mm", "yyyy/M/d"), False, True),
    (("H 'h' mm", "d MMM yyyy"), False, False),  # a quoted 'h' is text, not the hour
])
def test_windows_pictures_give_the_form(pictures, hour12, month_first, restore):
    restore.delenv(win_format.SEAM, raising=False)
    assert win_format.read(lambda: pictures) == win_format.Form(hour12=hour12, month_first=month_first)


def test_a_failed_read_is_logged_and_gives_todays_form(restore):
    restore.delenv(win_format.SEAM, raising=False)
    seen = []
    restore.setattr(win_format, "warn", lambda where, exc, what="", **k: seen.append((where, type(exc).__name__, what)))

    def broken():
        raise OSError(87, "GetLocaleInfoEx failed")

    assert win_format.read(broken) == win_format.DEFAULT
    assert seen == [("win_format", "OSError", "Windows time format read")]
    restore.setenv(win_format.SEAM, "13 mdy")  # a seam value that is not a form: logged, today's form
    assert win_format.read() == win_format.DEFAULT and len(seen) == 2


def test_the_seam_sets_the_form(restore):
    restore.setenv(win_format.SEAM, "12 mdy")
    assert win_format.refresh() == win_format.Form(True, True) == win_format.current()
    restore.setenv(win_format.SEAM, "24 dmy")
    assert win_format.current() == win_format.Form(True, True), "kept until it is read again"
    assert win_format.refresh() == win_format.DEFAULT
    assert win_format.stamp({"ok": True}) == {"ok": True, "time_form": {"hour12": False, "month_first": False}}
    assert win_format.stamp(None) is None


def test_a_changed_setting_shows_once_the_window_opens_again(tmp_path, restore):
    """The app starts on a 24-hour setting; the user changes Windows to 12-hour, month first. The open window's status
    read and a window that opens again (show, show_behind, on_shown) read it: the answers and the engine's times follow."""
    from datetime import datetime
    restore.setenv(win_format.SEAM, "24 dmy")
    sup = types.SimpleNamespace(status=lambda: app_engine.Status(state="watching"))
    api = app.Api(sup, tmp_path / "reports", tmp_path / "config.yaml")
    when = datetime(2026, 11, 28, 15, 10)
    assert api.status()["time_form"] == {"hour12": False, "month_first": False}
    assert timeutil.clock_text(when) == "15:10"
    restore.setenv(win_format.SEAM, "12 mdy")  # the user changes the Windows setting
    assert timeutil.clock_text(when) == "15:10", "nothing reads it while the window stays closed"
    window = object.__new__(app._App)
    window.window = None  # the window opens (no real form here: show reads the form before anything else)
    window.show()
    hour12_mdy = win_format.Form(hour12=True, month_first=True)
    assert timeutil.clock_text(when) == timeutil.clock_text(when, hour12_mdy) != "15:10"
    assert api.matches()["time_form"] == {"hour12": True, "month_first": True}
    for opened in ("show_behind", "on_shown"):
        restore.setenv(win_format.SEAM, "24 dmy")
        win_format.refresh()
        restore.setenv(win_format.SEAM, "12 mdy")
        try:
            getattr(window, opened)()
        except AttributeError:  # silent: the bare window has no native form; the read came first
            pass
        assert timeutil.clock_text(when) == timeutil.clock_text(when, hour12_mdy), opened
    restore.setenv(win_format.SEAM, "24 dmy")
    assert api.status()["time_form"] == {"hour12": False, "month_first": False}, "each status read reads it again"
    assert timeutil.clock_text(when) == "15:10"


def test_windows_answers_both_pictures():
    """The real read (whatever the host's setting): a time picture with its minutes and a date picture with month and
    day (winnls.h LOCALE_SSHORTTIME 0x79, LOCALE_SSHORTDATE 0x1F); off Windows the read gives today's form."""
    import os
    if os.name != "nt":  # the public CI: no Windows to read
        assert win_format.from_pictures("", "") == win_format.DEFAULT
        return
    clock, day = win_format._windows_pictures()
    assert "mm" in clock and ("h" in clock or "H" in clock), clock
    assert "M" in day and "d" in day, day


def test_setup_last_download_time_follows_the_form(tmp_path, restore):
    """Settings' "Last download" time (Api._last_fetch, the stored UTC stamp shown in the Windows form,
    with the day when it is not today)."""
    import json
    from datetime import datetime, timezone
    from backpost import replay_fetch
    (tmp_path / "logs").mkdir()
    now_local = datetime.now().astimezone()
    stamp_today = now_local.astimezone(timezone.utc)
    (tmp_path / "logs" / replay_fetch.STATUS_NAME).write_text(
        json.dumps({"time": stamp_today.isoformat(), "count": 2}), encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"data_dir: {tmp_path.as_posix()}\n", encoding="utf-8")
    api = app.Api(types.SimpleNamespace(), tmp_path / "reports", cfg)
    restore.setenv(win_format.SEAM, "24 dmy")
    win_format.refresh()
    assert api._last_fetch()["time"] == f"{now_local:%H:%M}"
    restore.setenv(win_format.SEAM, "12 mdy")
    win_format.refresh()
    assert api._last_fetch()["time"] == f"{now_local.hour % 12 or 12}:{now_local:%M} {'AM' if now_local.hour < 12 else 'PM'}"
    # A stamp from another day shows its day beside the clock.
    old_year = now_local.year - 1
    stamp_old = datetime(old_year, 11, 28, 20, 25, tzinfo=timezone.utc)
    (tmp_path / "logs" / replay_fetch.STATUS_NAME).write_text(
        json.dumps({"time": stamp_old.isoformat(), "count": 2}), encoding="utf-8")
    local_old = stamp_old.astimezone()
    restore.setenv(win_format.SEAM, "24 dmy")
    win_format.refresh()
    assert api._last_fetch()["time"] == f"{local_old.day} Nov {local_old.year}, {local_old:%H:%M}"
    restore.setenv(win_format.SEAM, "12 mdy")
    win_format.refresh()
    clock_12h = f"{local_old.hour % 12 or 12}:{local_old:%M} {'AM' if local_old.hour < 12 else 'PM'}"
    assert api._last_fetch()["time"] == f"Nov {local_old.day}, {local_old.year}, {clock_12h}"
