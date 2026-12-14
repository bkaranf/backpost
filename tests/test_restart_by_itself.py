"""A saved setting applies by itself: a save the engine reads only at its start restarts
watching with no request to the player; while a match is live the save lands at once and the restart waits for the
match's end (the tray loop asks Api.restart_if_due). The live match is an injected state here; no real sleep."""
import threading
from pathlib import Path
from types import SimpleNamespace

from backpost import app, brand, config, db

REPO = Path(__file__).resolve().parents[1]
ME = "Epic:me"


class _Sup:
    """The supervisor stand-in: records stop and start; `connected` is the engine's Stats API link."""

    def __init__(self, connected=False):
        self.calls, self.lines, self.connected = [], [], connected
        self.started = threading.Event()

    def stop(self, timeout=30.0, source=None, hold=False):
        self.calls.append(("stop", source))

    def start(self, source=None):
        self.calls.append(("start", source))
        self.started.set()

    def status(self):
        return SimpleNamespace(rl_connected=self.connected, state="watching")

    def _log(self, line):
        self.lines.append(line)


def _api(tmp_path, monkeypatch, live):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))  # the token store and the state folder under tmp
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f'player_ids: ["{ME}"]\noverlay: true\n', encoding="utf-8")
    sup = _Sup()
    api = app.Api(sup, tmp_path / "reports", cfg, match_live=lambda: live[0])
    api.run_checks = lambda *a, **k: None  # no setup checks from a save here
    return api, sup, cfg


def _restarted(sup) -> bool:
    assert sup.started.wait(30), "watching did not restart"
    return sup.calls == [("stop", "settings restart"), ("start", "settings restart")]


def test_a_save_that_needs_it_restarts_watching_with_no_reply_flag(tmp_path, monkeypatch):
    api, sup, cfg = _api(tmp_path, monkeypatch, [False])
    reply = api.save_settings({"overlay": False})
    assert reply == {"ok": True, "message": app.SAVED_NOTICE} and app.SAVED_NOTICE == "Saved.", reply
    assert config.load(cfg).overlay is False
    assert _restarted(sup), sup.calls
    assert "app: settings saved; watching restarts" in sup.lines
    assert api.restart_if_due() is False, "the restart ran once"


def test_a_save_during_a_live_match_restarts_after_the_match(tmp_path, monkeypatch):
    live = [True]
    api, sup, cfg = _api(tmp_path, monkeypatch, live)
    reply = api.save_settings({"overlay": False})
    assert reply == {"ok": True, "message": "Saved. It applies when this match ends.", "after_match": True}, reply
    assert config.load(cfg).overlay is False, "the setting is saved at once"
    assert api.restart_if_due() is False and api.restart_if_due() is False  # the tray loop's passes in the match
    assert sup.calls == [] and not sup.started.is_set()
    assert sup.lines == ["app: settings saved; watching restarts when the match ends"], "one line per wait"
    live[0] = False  # the match ended
    assert api.restart_if_due() is True
    assert _restarted(sup), sup.calls
    assert api.restart_if_due() is False, "the restart ran once"


def test_a_second_save_in_the_match_joins_the_waiting_restart(tmp_path, monkeypatch):
    live = [True]
    api, sup, cfg = _api(tmp_path, monkeypatch, live)
    # The second save is a form save too (the Advanced text save left)
    assert api.save_settings({"overlay": False})["ok"]
    assert api.save_settings({"overlay": True})["message"] == app.SAVED_AFTER_MATCH
    assert config.load(cfg).overlay is True, "the second save is on disk at once"
    live[0] = False
    assert api.restart_if_due() is True and _restarted(sup), sup.calls
    assert api.restart_if_due() is False


def test_a_setting_the_overlay_reads_fresh_restarts_nothing(tmp_path, monkeypatch):
    api, sup, _cfg = _api(tmp_path, monkeypatch, [False])
    assert api.save_settings({"lobby_overlay": False}) == {"ok": True, "message": "Saved."}
    assert api.save_settings({"lobby_overlay": False}) == {"ok": True, "message": "No changes."}
    assert api.restart_if_due() is False and sup.calls == []


def test_a_failed_live_check_reads_as_live(tmp_path, monkeypatch):
    api, sup, _cfg = _api(tmp_path, monkeypatch, [False])

    def broken():
        raise OSError("no answer")
    api._match_live = broken
    assert api.save_settings({"overlay": False})["message"] == app.SAVED_AFTER_MATCH
    assert sup.calls == [], "no restart on a doubt"


# ---------------------------------------------------------------- the live match from the engine's data
def _db(tmp_path):
    con = db.connect(tmp_path / brand.DB_NAME)
    return con


def test_a_match_is_open_while_its_events_come_and_no_end_is_stored(tmp_path):
    con = _db(tmp_path)
    now = 1_795_000_000.0  # match_open takes its "now"; a fixed wall time
    assert app.match_open(con, now) is False, "no event: no match"
    db.insert_live_event(con, "aa-bb", now - 5, "BackpostSnap", "{}", "backpost")
    con.commit()
    assert app.match_open(con, now) is True
    assert app.match_open(con, now + app.LIVE_QUIET_S + 1) is False, "no event for two minutes: not played any more"
    db.insert_live_event(con, "aa-bb", now - 1, "MatchEnded", "{}", "stats_api")
    con.commit()
    assert app.match_open(con, now) is False, "an end event: ended"
    db.insert_live_event(con, "cc-dd", now, "BackpostSnap", "{}", "backpost")
    con.commit()
    assert app.match_open(con, now) is True, "the next match"
    db.insert_match(con, "CC-DD", "2026-11-26T10:00:00", "2v2", 11, 1, 2, 0, "abandoned", "t", ME)
    con.commit()
    assert app.match_open(con, now) is False, "a ledger row (a lost match): ended"
    con.close()


def test_the_live_match_needs_the_engines_live_link(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    (tmp_path / "reports").mkdir()
    at = 1_795_000_000.0  # a fixed wall time (2026-11-18): the live-match rule reads the Api's injected clock
    con = _db(tmp_path)
    db.insert_live_event(con, "aa-bb", at, "BackpostSnap", "{}", "backpost")
    con.commit()
    con.close()
    sup = _Sup(connected=False)
    now = [at + 5]
    api = app.Api(sup, tmp_path / "reports", tmp_path / "config.yaml", clock=lambda: now[0])
    assert api._live_match() is False, "the link is down: no match is watched"
    sup.connected = True
    assert api._live_match() is True
    now[0] = at + app.LIVE_QUIET_S + 1
    assert api._live_match() is False, "no event for two minutes by the Api's clock: not played any more"


def test_a_save_while_an_update_installs_restarts_after_it(tmp_path, monkeypatch):
    """The update's held stop runs; a restart of watching now would start an engine during the
    install. The save lands, the restart waits until the update is done (or given up), and the reply says only
    "Saved." (no match holds it)."""
    api, sup, cfg = _api(tmp_path, monkeypatch, [False])
    api._updater = SimpleNamespace(applying=True)
    assert api.save_settings({"overlay": False}) == {"ok": True, "message": "Saved."}
    assert config.load(cfg).overlay is False and api.restart_if_due() is False and sup.calls == []
    api._updater.applying = False  # the install did not go on (the game started): this version runs on
    assert api.restart_if_due() is True and _restarted(sup), sup.calls
