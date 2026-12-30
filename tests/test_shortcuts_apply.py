"""Shortcuts: a key or a controller button cleared to "Not set", a per-row default, one save
call (Api.apply_bindings) and the five slot states. Engine only: the page has its own tests."""
from __future__ import annotations

import queue
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, config, hotkeys, lobby, overlay

REPO = Path(__file__).resolve().parents[1]
KEYS = ("toggle", "report", "lobby")
PADS = ("lobby_pad", "sheet_pad", "report_pad")
STATES = {"refused", "not_set", "working", "saved", "taken"}


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    """The state folder under tmp."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))


def _api(tmp_path, text=None):
    cfg = tmp_path / "config.yaml"
    if text is None:
        cfg.write_bytes((REPO / "config.example.yaml").read_bytes())
    else:
        cfg.write_text(text, encoding="utf-8")
    api = app.Api(SimpleNamespace(), tmp_path / "reports", cfg)
    api.run_checks = lambda *a, **k: None
    return api, cfg


class User32:
    def __init__(self):
        self.calls = []

    def RegisterHotKey(self, hwnd, ident, mods, vk):
        self.calls.append(("register", ident, mods, vk))
        return 1

    def UnregisterHotKey(self, hwnd, ident):
        self.calls.append(("unregister", ident))
        return 1

    def PostThreadMessageW(self, tid, msg, wparam, lparam):
        self.calls.append(("post", msg))
        return 1


def _overlay(monkeypatch, user32, cfg_path):
    monkeypatch.setattr(overlay, "_u32", user32, raising=False)
    ov = overlay.Overlay(reports_dir=str(cfg_path.parent / "reports"))
    ov.config_path = cfg_path
    ov._check_bindings()
    while not ov.q.empty():
        ov.q.get_nowait()
    return ov


def _chords(ov):
    out = []
    while True:
        try:
            msg = ov.q.get_nowait()
        except queue.Empty:
            return out
        if msg[0] == "chords":
            out.append(msg[1])


def _shape(reply):
    assert set(reply) == {"ok", "slots"}
    assert set(reply["slots"]) == set(KEYS + PADS)
    for slot, row in reply["slots"].items():
        assert set(row) == {"state", "reason", "value", "label"}, slot
        assert row["state"] in STATES, (slot, row)


# ---------------------------------------------------------------- not set
def test_a_key_saved_as_not_set_is_stored_off_reads_not_set_and_survives_a_load(tmp_path):
    api, cfg = _api(tmp_path)
    for blank in (None, "", "off", "Not set"):
        reply = api.apply_bindings({"report": blank})
        _shape(reply)
        assert reply["ok"] is True
        assert reply["slots"]["report"] == {"state": "not_set", "reason": None, "value": None, "label": "Not set"}
        assert "overlay_hotkey_report: 'off'" in cfg.read_text(encoding="utf-8")
        assert config.load(cfg).overlay_hotkey_report == "off"
        assert config.hotkeys_at(cfg)["report"] == "off"
        api.apply_bindings({"report": "ctrl+shift+r"})
    api.apply_bindings({"report": None})
    st = api.settings()
    assert st["slots"]["report"]["state"] == "not_set" and st["slots"]["report"]["label"] == "Not set"
    assert st["slots"]["report"]["value"] != st["defaults"]["report"], "a not-set key is not at its default"
    # a save of another form key keeps it, and the load still reads it
    assert api.save_settings({"lobby_hide_at_kickoff": False})["ok"] is True
    assert config.load(cfg).overlay_hotkey_report == "off"
    # Reset to defaults sets it back
    reset = api.apply_bindings(api.settings()["defaults"])
    assert reset["ok"] is True and reset["slots"]["report"]["label"] == "Ctrl+Shift+R"
    assert config.load(cfg).overlay_hotkey_report == "ctrl+shift+r"


def test_missing_null_and_a_hand_written_off_key_load(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: [x]\noverlay_hotkey_toggle: null\n", encoding="utf-8")
    cfg = config.load(path)
    assert (cfg.overlay_hotkey_toggle, cfg.overlay_hotkey_report, cfg.overlay_hotkey_lobby) == (
        "ctrl+shift+f8", "ctrl+shift+r", "ctrl+shift+l")
    path.write_text("player_ids: [x]\noverlay_hotkey_toggle: off\noverlay_hotkey_report: Not set\n"
                    "overlay_hotkey_lobby: OFF\n", encoding="utf-8")  # bare off: YAML reads False
    cfg = config.load(path)
    assert (cfg.overlay_hotkey_toggle, cfg.overlay_hotkey_report, cfg.overlay_hotkey_lobby) == ("off", "off", "off")
    assert hotkeys.is_not_set(False) and not hotkeys.is_not_set("") and not hotkeys.is_not_set(None)


def test_an_older_config_with_keys_a_mouse_button_and_pads_loads_unchanged(tmp_path):
    """A config.yaml as an older release wrote it (Settings saves of keys, a mouse button and pads) loads as before."""
    text = ("player_ids: ['Epic:me']\n"
            "overlay_hotkey_toggle: mouse4\n"
            "overlay_hotkey_report: ctrl+alt+k\n"
            "lobby_pad: 'off'\n"
            "sheet_pad: l3\n"
            "report_pad: l3\n"
            "journal_reminders: true\n")
    api, cfg = _api(tmp_path, text)
    loaded = config.load(cfg)
    assert (loaded.overlay_hotkey_toggle, loaded.overlay_hotkey_report, loaded.overlay_hotkey_lobby) == (
        "mouse4", "ctrl+alt+k", "ctrl+shift+l")
    assert (loaded.lobby_pad, loaded.sheet_pad, loaded.report_pad) == ("off", "l3", "l3")
    st = api.settings()
    assert st["slots"]["toggle"] == {"state": "working", "reason": None, "value": "mouse4", "label": "Mouse4"}
    assert st["slots"]["report"]["state"] == "saved" and st["slots"]["report"]["label"] == "Ctrl+Alt+K"
    assert st["slots"]["sheet_pad"] == st["slots"]["report_pad"] == {
        "state": "working", "reason": None, "value": "l3", "label": "Left stick press"}
    assert st["slots"]["lobby_pad"]["state"] == "not_set"
    assert cfg.read_text(encoding="utf-8") == text, "reading changed the file"


def test_the_engine_never_registers_a_not_set_key_and_no_hint_names_it(tmp_path, monkeypatch, capsys):
    api, cfg = _api(tmp_path, "player_ids: [x]\noverlay_hotkey_report: 'off'\n")
    user32 = User32()
    ov = _overlay(monkeypatch, user32, cfg)
    main = set()
    ov._main_keys(main, True)
    assert main == {1, 6} and not any(c[0] == "register" and c[1] == 2 for c in user32.calls)
    assert ov.hotkey_ok["report"] is False
    assert _chords(ov) == [{"report": None, "hide": "ctrl+shift+f8"}]
    assert overlay.hotkey_states({"report": "off"}) == {"report": "not_set"}
    assert "unavailable" not in capsys.readouterr().out
    # the toggle and the lobby set to not set while Rocket League runs: unregistered, not registered again
    ov.lobby = SimpleNamespace(keys=["Ctrl", "Shift", "L"])
    ov._hotkey_tid = 7
    assert api.apply_bindings({"toggle": None, "lobby": ""})["ok"] is True
    ov._check_bindings()
    user32.calls.clear()
    ov._rebind_keys(main, True)
    assert ("unregister", 1) in user32.calls and ("unregister", 6) in user32.calls
    assert not any(c[0] == "register" for c in user32.calls) and main == set()
    assert _chords(ov) == [{"report": None, "hide": None}] and ov.lobby.keys == []
    assert api.settings()["slots"]["toggle"]["state"] == "not_set"
    # back from not set: registered again
    assert api.apply_bindings({"report": "ctrl+shift+r"})["ok"] is True
    ov._check_bindings()
    user32.calls.clear()
    ov._rebind_keys(main, True)
    assert [c[:2] for c in user32.calls] == [("register", 2)] and main == {2}
    assert api.settings()["slots"]["report"]["state"] == "working"


# ---------------------------------------------------------------- one save call
def test_two_keys_swap_in_one_apply(tmp_path, monkeypatch):
    api, cfg = _api(tmp_path, "player_ids: [x]\n")
    user32 = User32()
    ov = _overlay(monkeypatch, user32, cfg)
    main = set()
    ov._main_keys(main, True)
    user32.calls.clear()
    reply = api.apply_bindings({"toggle": "ctrl+shift+r", "report": "Ctrl+Shift+F8"})
    _shape(reply)
    assert reply["ok"] is True and user32.calls == [], "the save drives no register pass: the engine's pass does"
    assert reply["slots"]["toggle"]["value"] == "ctrl+shift+r" and reply["slots"]["report"]["value"] == "ctrl+shift+f8"
    assert reply["slots"]["toggle"]["state"] == reply["slots"]["report"]["state"] == "saved"
    assert reply["slots"]["toggle"]["reason"] == hotkeys.SAVED_WAITING
    assert reply["slots"]["lobby"]["state"] == "working"
    loaded = config.load(cfg)
    assert (loaded.overlay_hotkey_toggle, loaded.overlay_hotkey_report) == ("ctrl+shift+r", "ctrl+shift+f8")
    ov._hotkey_tid = 7
    ov._check_bindings()
    ov._rebind_keys(main, True)
    after = api.settings()["slots"]
    assert after["toggle"]["state"] == after["report"]["state"] == "working"


def test_a_real_duplicate_is_refused_and_changes_nothing(tmp_path, monkeypatch):
    api, cfg = _api(tmp_path, "player_ids: [x]\nsheet_pad: a\n")
    user32 = User32()
    ov = _overlay(monkeypatch, user32, cfg)
    main = set()
    ov._main_keys(main, True)
    ov._hotkey_tid = 7
    before, stamp = cfg.read_bytes(), cfg.stat().st_mtime_ns
    user32.calls.clear()
    reply = api.apply_bindings({"toggle": "ctrl+alt+k", "report": "ctrl+alt+k", "sheet_pad": "b"})
    _shape(reply)
    assert reply["ok"] is False
    for slot in ("toggle", "report"):
        assert reply["slots"][slot]["state"] == "refused"
        assert "Ctrl+Alt+K already" in reply["slots"][slot]["reason"]
    assert reply["slots"]["toggle"]["value"] == "ctrl+shift+f8", "a refused slot answers the stored value"
    assert reply["slots"]["sheet_pad"] == {"state": "working", "reason": None, "value": "a", "label": "A"}
    # a pending chord another stored slot holds is refused too
    taken = api.apply_bindings({"lobby": "ctrl+shift+r"})
    assert taken["ok"] is False and taken["slots"]["lobby"]["state"] == "refused"
    assert taken["slots"]["lobby"]["reason"] == hotkeys.CONFLICT.format(chord="Ctrl+Shift+R", what=hotkeys.WHAT["report"])
    # a rule broken by one slot refuses the whole set
    bad = api.apply_bindings({"toggle": "ctrl+alt+j", "report": "win+k", "lobby_pad": "trigger"})
    assert bad["ok"] is False
    assert bad["slots"]["report"] == {**bad["slots"]["report"], "state": "refused", "reason": hotkeys.NO_WIN}
    assert bad["slots"]["lobby_pad"]["state"] == "refused" and bad["slots"]["lobby_pad"]["reason"] == lobby.BAD_PAD
    assert bad["slots"]["toggle"]["state"] == "working"
    # a slot refused by the rules keeps its stored chord, which clashes with nothing: only the broken slot is refused
    one_bad = api.apply_bindings({"toggle": "ctrl+shift+r", "report": "win+k"})
    assert one_bad["ok"] is False and one_bad["slots"]["report"]["reason"] == hotkeys.NO_WIN
    assert one_bad["slots"]["toggle"]["state"] == "working", one_bad["slots"]["toggle"]
    unknown = api.apply_bindings({"jump": "ctrl+alt+j", "toggle": "ctrl+alt+j"})
    assert unknown["ok"] is False and all(r["state"] != "refused" for r in unknown["slots"].values())
    assert api.apply_bindings(["toggle"])["ok"] is False
    # config and registrations as before
    assert cfg.read_bytes() == before and cfg.stat().st_mtime_ns == stamp
    ov._check_bindings()
    ov._rebind_keys(main, True)
    assert not any(c[0] in ("register", "unregister") for c in user32.calls), user32.calls
    assert main == {1, 2, 6}


def test_two_controller_slots_may_share_a_button(tmp_path):
    api, cfg = _api(tmp_path, "player_ids: [x]\n")
    reply = api.apply_bindings({"sheet_pad": "l3", "report_pad": "L3", "lobby_pad": "view"})
    assert reply["ok"] is True
    assert reply["slots"]["sheet_pad"] == reply["slots"]["report_pad"] == {
        "state": "working", "reason": None, "value": "l3", "label": "Left stick press"}
    assert reply["slots"]["lobby_pad"]["value"] == "back"
    loaded = config.load(cfg)
    assert (loaded.sheet_pad, loaded.report_pad, loaded.lobby_pad) == ("l3", "l3", "back")
    cleared = api.apply_bindings({"lobby_pad": None, "sheet_pad": ""})
    assert cleared["ok"] is True and cleared["slots"]["lobby_pad"]["state"] == "not_set"
    assert (config.load(cfg).lobby_pad, config.load(cfg).sheet_pad) == ("off", "off")
    # today's save_settings still clears a controller button too
    assert api.save_settings({"report_pad": "Not set"})["ok"] is True and config.load(cfg).report_pad == "off"


def test_a_broken_config_refuses_every_slot_and_stays(tmp_path):
    api, cfg = _api(tmp_path, "player_ids: [\n")
    reply = api.apply_bindings({"toggle": "ctrl+alt+k"})
    assert reply.pop("data_change") == 0, "a refusal names the data folder it is about"
    _shape(reply)
    assert reply["ok"] is False
    assert all(r == {"state": "refused", "reason": app.SETTINGS_TEXT_MISTAKE, "value": None, "label": "Not set"}
               for r in reply["slots"].values())
    assert cfg.read_text(encoding="utf-8") == "player_ids: [\n"


def test_no_change_writes_nothing(tmp_path):
    api, cfg = _api(tmp_path, "player_ids: [x]\nsheet_pad: a\n")
    before, stamp = cfg.read_bytes(), cfg.stat().st_mtime_ns
    reply = api.apply_bindings({"toggle": "Ctrl+Shift+F8", "sheet_pad": "A"})
    assert reply["ok"] is True and cfg.read_bytes() == before and cfg.stat().st_mtime_ns == stamp
    assert api.apply_bindings({})["ok"] is True


# ---------------------------------------------------------------- states and defaults
def test_the_five_states_come_from_the_engines_last_pass(tmp_path):
    api, cfg = _api(tmp_path, "player_ids: [x]\noverlay_hotkey_lobby: 'off'\nsheet_pad: x\n")
    overlay.write_hotkey_state({1: ("ctrl+shift+f8", "toggle"), 2: ("ctrl+shift+r", "report")},
                               {"toggle": True, "report": False})
    st = api.settings()
    slots = st["slots"]
    assert slots["toggle"] == {"state": "working", "reason": None, "value": "ctrl+shift+f8", "label": "Ctrl+Shift+F8"}
    assert slots["report"] == {"state": "taken", "reason": hotkeys.TAKEN.format(chord="Ctrl+Shift+R"),
                               "value": "ctrl+shift+r", "label": "Ctrl+Shift+R"}
    assert slots["lobby"]["state"] == "not_set"
    assert slots["sheet_pad"]["state"] == "working" and slots["report_pad"]["state"] == "not_set"
    reply = api.apply_bindings({"toggle": "mouse5", "report": "ctrl+alt+k"})
    assert reply["slots"]["toggle"] == {"state": "working", "reason": None, "value": "mouse5", "label": "Mouse5"}
    assert reply["slots"]["report"] == {"state": "saved", "reason": "Works when Rocket League runs.",
                                        "value": "ctrl+alt+k", "label": "Ctrl+Alt+K"}
    from tests.test_removed_feature_words import REMOVED  # the suite's removed-feature words (coach, advice, ...)
    for text in (hotkeys.SAVED_WAITING, hotkeys.TAKEN, lobby.BAD_PAD):
        assert not REMOVED.search(text), text


def test_a_mouse_button_on_two_key_slots_is_refused_and_changes_nothing(tmp_path):
    api, cfg = _api(tmp_path, "player_ids: [x]\n")
    before = cfg.read_bytes()
    reply = api.apply_bindings({"toggle": "mouse4", "report": "Mouse4"})
    _shape(reply)
    assert reply["ok"] is False
    assert reply["slots"]["toggle"]["state"] == reply["slots"]["report"]["state"] == "refused"
    assert "Mouse4 already" in reply["slots"]["toggle"]["reason"]
    assert cfg.read_bytes() == before


def test_a_failed_write_refuses_the_pending_slots_and_changes_nothing(tmp_path, monkeypatch):
    from backpost import app_settings
    api, cfg = _api(tmp_path, "player_ids: [x]\nsheet_pad: a\n")
    before = cfg.read_bytes()
    monkeypatch.setattr(app_settings, "save_text", lambda path, text: "Your settings could not be saved.")
    reply = api.apply_bindings({"toggle": "ctrl+alt+k", "lobby_pad": "b"})
    _shape(reply)
    assert reply["ok"] is False
    for slot in ("toggle", "lobby_pad"):
        assert reply["slots"][slot]["state"] == "refused"
        assert reply["slots"][slot]["reason"] == "Your settings could not be saved."
    assert reply["slots"]["toggle"]["value"] == "ctrl+shift+f8" and reply["slots"]["lobby_pad"]["value"] is None
    assert reply["slots"]["sheet_pad"] == {"state": "working", "reason": None, "value": "a", "label": "A"}
    assert reply["slots"]["report"]["state"] == "saved"
    assert cfg.read_bytes() == before


def test_the_settings_answer_holds_each_default_and_applying_them_is_reset(tmp_path):
    api, cfg = _api(tmp_path, "player_ids: [x]\noverlay_hotkey_toggle: ctrl+alt+k\noverlay_hotkey_report: 'off'\n"
                              "sheet_pad: a\nlobby_pad: l3\n")
    st = api.settings()
    assert st["defaults"] == {"toggle": "ctrl+shift+f8", "report": "ctrl+shift+r", "lobby": "ctrl+shift+l",
                              "lobby_pad": None, "sheet_pad": None, "report_pad": None}
    assert "pad_used_by_game" not in st and "pad_game_note" not in st
    # each value the answer gives may go back in (no change)
    assert api.apply_bindings({s: r["value"] for s, r in st["slots"].items()})["ok"] is True
    # a per-row default
    one = api.apply_bindings({"sheet_pad": st["defaults"]["sheet_pad"]})
    assert one["ok"] is True and one["slots"]["sheet_pad"]["state"] == "not_set"
    assert config.load(cfg).lobby_pad == "l3", "the other rows stay"
    assert api.apply_bindings(st["defaults"])["ok"] is True
    after = api.settings()
    assert {s: after["slots"][s]["value"] for s in after["defaults"]} == after["defaults"], "every slot at its default"


def test_the_game_note_left_the_engine():
    for path in (REPO / "backpost").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for word in ("pad_game_note", "pad_used_by_game", "PAD_GAME_NOTE", "Rocket League also receives this button"):
            assert word not in text, (path, word)
