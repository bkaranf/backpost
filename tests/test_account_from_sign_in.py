"""The account from the Epic sign-in with no account in config.yaml and one signed-in Epic
player, the app takes that account and asks nothing; with no sign-in Setup's pick list stays; an account the user
stored wins over the sign-in. Setup's answer names the account found. No network: epic.account is a stand-in."""
import threading
from types import SimpleNamespace

from backpost import app, config, epic


class _Sup:
    def __init__(self):
        self.calls, self.lines = [], []
        self.started = threading.Event()

    def stop(self, timeout=30.0, source=None, hold=False):
        self.calls.append("stop")

    def start(self, source=None):
        self.calls.append("start")
        self.started.set()

    def status(self):
        return SimpleNamespace(rl_connected=False, state="watching")

    def _log(self, line):
        self.lines.append(line)


SIGNED = {"account_id": "me", "display_name": "Player One"}


def _api(tmp_path, monkeypatch, ids="[]", account=SIGNED):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setattr(epic, "account", lambda: account)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"player_ids: {ids}\noverlay: true\n", encoding="utf-8")
    sup = _Sup()
    api = app.Api(sup, tmp_path / "reports", cfg, match_live=lambda: False)
    api.run_checks = lambda *a, **k: None
    api._roster_candidates = lambda cfg: [{"id": "Epic:mate", "name": "Mate One", "platform": "Epic",
                                           "source": "Last live match"}]
    return api, sup, cfg


def test_one_signed_in_player_is_taken_and_nothing_is_asked(tmp_path, monkeypatch):
    api, sup, cfg = _api(tmp_path, monkeypatch)
    reply = api.roster()
    assert reply["needs_account"] is False, reply
    assert reply["account"] == {"id": "Epic:me", "name": "Player One", "platform": "Epic",
                                "source": "Signed in to Epic"}, "Setup names the account it found"
    assert [p["id"] for p in reply["saved"]] == ["Epic:me"], reply
    assert config.load(cfg).player_ids == ["Epic:me"]
    assert "overlay: true" in cfg.read_text(encoding="utf-8"), "every other line is kept"
    assert sup.started.wait(30) and sup.calls == ["stop", "start"], "watching restarts with the account"
    assert sup.lines[0] == "app: account taken from the Epic sign-in (Epic)", "the platform only, never the id"
    assert api.roster()["account"]["name"] == "Player One" and config.load(cfg).player_ids == ["Epic:me"]


def test_a_stored_choice_wins_over_the_sign_in(tmp_path, monkeypatch):
    api, sup, cfg = _api(tmp_path, monkeypatch, ids='["Epic:mate"]')
    before = cfg.read_bytes()
    reply = api.roster()
    assert reply["needs_account"] is False and reply["account"]["id"] == "Epic:mate", reply
    assert [p["id"] for p in reply["saved"]] == ["Epic:mate"], reply
    assert cfg.read_bytes() == before and sup.calls == []
    assert api._take_signed_in() is None and cfg.read_bytes() == before


def test_no_sign_in_keeps_the_pick_list(tmp_path, monkeypatch):
    api, sup, cfg = _api(tmp_path, monkeypatch, account=None)
    before = cfg.read_bytes()
    reply = api.roster()
    assert reply["needs_account"] is True and reply["account"] is None
    assert [p["id"] for p in reply["players"]] == ["Epic:mate"], "today's flow: the user picks"
    assert cfg.read_bytes() == before and sup.calls == []


def test_a_failed_save_of_the_sign_in_is_one_warning_line(tmp_path, monkeypatch):
    """roster() is a read the page repeats; a save of the signed-in account that fails writes one
    warning line in the run, not one per call."""
    from backpost import app_settings
    api, sup, cfg = _api(tmp_path, monkeypatch)
    monkeypatch.setattr(app_settings, "save_text", lambda path, text: "config.yaml is read-only")
    before = cfg.read_bytes()
    for _ in range(3):
        reply = api.roster()
        assert reply["needs_account"] is True and reply["account"] is None, "the pick list stays"
    assert sup.lines == ["app: warning account from the Epic sign-in not saved: config.yaml is read-only"], sup.lines
    assert cfg.read_bytes() == before and sup.calls == []


def test_the_start_takes_the_account_before_the_engine_starts(tmp_path, monkeypatch):
    api, sup, cfg = _api(tmp_path, monkeypatch)
    assert api._take_signed_in(restart=False)["id"] == "Epic:me"
    assert config.load(cfg).player_ids == ["Epic:me"] and sup.calls == [], "no restart: the engine starts after it"
    # a fresh data folder with no config.yaml yet: the default text with the account
    cfg.unlink()
    assert api._take_signed_in(restart=False)["id"] == "Epic:me" and config.load(cfg).player_ids == ["Epic:me"]
