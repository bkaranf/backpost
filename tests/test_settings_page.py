"""Tests of the Settings page."""
import re
from pathlib import Path
import json
from types import SimpleNamespace
from rulings import CHEVRONS
from backpost import brand


# --- settings rows ---
# Owner (2026-11-13): the Settings page's number rows and column bottoms (the Clips card left).
# The rows, the columns and their bottoms are checked on the page as drawn (test_settings_page_slow.py
# test_row_css_without_a_number_box; test_columns_end_level_and_no_card_has_an_empty_band, the two columns end
# level).
REPO = Path(__file__).resolve().parents[1]


# --- settings ---
# The Settings page is a React surface; the toast switch is gone (the Clips card and
# its settings left with the clips), and the two in-game shortcuts are shown with what the engine last said about each.
#
# the pins on the page, the controller and the surface sources left; the page as drawn is checked in
# test_settings_page_slow.py (tests/ui_render.py over ui/smoke/settings.fixtures.json). The checks here read the smoke
# fixtures (data) and the engine's form.
HOSTILE = "<b>x</b><img src=x onerror=alert(1)>"
# the states, as rows of ui/smoke/settings.fixtures.json
# (the advanced, replays-signed-in and accounts-epic states left with the text view, the Replays card and
# Your accounts)
STATES = ("loading", "call-fails", "defaults", "all-off", "all-on-installed",
          "pads-set",  # set controller slots show their button name (no game-receives warning)
          "mouse-binding", "pad-capture-wait", "pad-capture-failed", "reminders-off",  # mouse, capture, reminders
          "journal-off",  # the Journal switch off greys the reminders row
          "pause-off", "pause-on", "pause-overlay-off",  # the Esc pause switch, on by default
          "lobby-records-session", "lobby-records-hidden", "lobby-records-lobby-off",  # With and Vs records
          "save-in-flight", "save-ok", "save-fails",
          "data-folder-unreadable", "settings-typo", "chord-taken", "chord-unbound",
          "key-unset-pad-set",  # an unset key with a set controller button
          "chord-change", "chord-refused",  # the shared Change control, a refusal; pending, then Apply
          "chord-conflict",  # the clash with the other shortcut (was Setup's setup-hotkeys-conflict)
          "chord-reset",  # Reset all to defaults
          "slot-clear-and-reset", "pending-dropped-on-leave", "apply-no-answer",  # Clear, Reset, Apply
          "low-disk",
          "diagnostics-idle", "diagnostics-busy", "diagnostics-done", "diagnostics-failed",  # Copy diagnostics
          "help-actions",  # Report a bug, Open logs folder, Check for updates
          "restore-row", "restore-refused",  # Help's Restore row
          "app-controls",
          "backup-off", "backup-on", "backup-saving",  # the backup switch (new user off, existing backup on, a save)
          "backup-dir-missing",  # a backup folder whose parent is missing is refused at save
          "backup-no-onedrive",  # non-OneDrive PC backup error keeps folder field editable
          "replays-loading", "replays-failed", "root-change-fails", "help-open-fails",
          "replays-on", "replays-account-warning",
          "replays-downloading", "replays-expired", "replays-browser-flow", "replays-browser-error",
          "replays-browser-done", "replays-browser-done-expired", "replays-browser-cancel", "replays-browser-fail",
          "replays-device-refused", "replays-device-expired", "replays-device-done", "replays-sign-out-failed",
          "replays-fetch-click", "replays-fetch-failed", "replays-fetch-rl-open", "replays-unknown-state",
          "preview-open",
          "hostile")


def read_settings(path):
    data = path.read_bytes()
    assert b"\r" not in data, f"{path.relative_to(REPO)} has CR line endings"
    return data.decode("utf-8")


def spec():
    return json.loads(read_settings(REPO / "ui" / "smoke" / "settings.fixtures.json"))


def answer(data, st, name):
    """The api answer `name` of a state: its `set` value (an "@key" names a top-level key), then `merge` laid over."""
    value = (st.get("set") or {}).get(name)
    if isinstance(value, str) and value.startswith("@"):
        value = data[value[1:]]
    out = json.loads(json.dumps(value)) if value is not None else {}
    out.update(json.loads(json.dumps((st.get("merge") or {}).get(name, {}))))
    return out


def test_every_old_setting_is_on_the_page_and_the_toast_switch_is_gone():
    # each setting's control and label as drawn: test_settings_page_slow.py (same name). Here the engine's form:
    # no coach_voice; the toast switch and the clip rows left the engine's form
    from backpost import app, app_settings
    assert "coach_voice" not in app_settings.FORM_KEYS + app.APPEARANCE_KEYS
    assert "toast" not in app_settings.FORM_KEYS
    assert not [k for k in app_settings.FORM_KEYS if k.startswith("clip")], app_settings.FORM_KEYS


def test_both_chords_with_what_each_does_and_their_true_state():
    # the four truths a chord can be in are drawn per state (test_settings_page_slow.py
    # test_surface_renders_data_as_react_text over chord-taken, chord-unbound, all-off, defaults); the shortcut rows'
    # height: test_row_css_without_a_number_box. Here the fixture rows those states are.
    states = spec()["states"]
    # a taken chord is Not working; a registered one Working; one Rocket League has not run with yet Saved
    assert states["chord-taken"]["expect"]["#hk-report-state"] == "Not working"
    assert states["chord-taken"]["expect"]["#hk-toggle-state"] == "Working"
    assert states["chord-unbound"]["expect"]["#hk-report"] == "Not set"
    # An off chord shows no state word; its line is the one off sentence of
    # the page (was the word "Off" and a second sentence)
    for k in ("toggle", "report", "lobby"):
        assert states["all-off"]["expect"][f"#hk-{k}-state"] is None, k
        assert states["all-off"]["expect"][f"#hk-{k}-note"] == "Off while the in-game overlay is off.", k
    # A chord saved but not yet registered says Saved
    assert states["defaults"]["expect"]["#hk-toggle-state"] == "Saved"
    assert states["defaults"]["expect"]["#hk-report-state"] == "Saved"

# ---------------------------------------------------------------- the smoke states
def test_fixtures_cover_every_state():
    data = spec()
    states = data["states"]
    assert tuple(states) == STATES, f"settings.fixtures.json states are {list(states)}"
    assert data["open"] == "settings"
    # loading (the shapes, no words), and the call failing with a way out
    assert states["loading"]["pending"] == ["settings"]
    assert states["loading"]["attr"]["#settings-wait"] == {"data-state": "loading", "aria-busy": "true",
                                                           "aria-label": "Loading your settings"}
    failed = states["call-fails"]
    assert failed["fail"] == ["settings"]
    assert failed["steps"][0]["click"] == "#settings-retry" and failed["steps"][0]["then"]["calls"] == {"settings": [[]]}
    # defaults and all-off: the overlay in its two positions (each named switch per state: test_settings_page_slow.py)
    on, off = answer(data, states["defaults"], "settings")["form"], answer(data, states["all-off"], "settings")["form"]
    assert on["overlay"] is True and off["overlay"] is False, (on, off)
    assert states["defaults"]["attr"]["#startup"] == {"role": "switch", "disabled": "true"}
    # the Coach voice row left; no state's form carries the key
    assert all("coach_voice" not in answer(data, states[name], "settings")["form"] for name in ("defaults", "all-on-installed", "all-off"))
    assert "toast" not in on and "#f-toast" not in states["defaults"]["expect"]  # the old toast leftover left the fixtures
    assert not [k for k in on if k.startswith("clip")] and "clip" not in json.dumps(states["defaults"]["expect"])
    # a save in flight: the one key is sent, the switch shows it at once and the row says so
    flight = states["save-in-flight"]
    assert flight["pending"] == ["save_settings"]
    assert flight["steps"][0]["then"]["expect"]["#saved-overlay"] == "Saving…"
    assert flight["steps"][0]["then"]["count"] == {"#f-overlay:checked": 0}
    assert flight["steps"][0]["then"]["calls"] == {"save_settings": [[{"overlay": False}]]}
    assert flight["steps"][2]["then"]["calls"] == {"save_settings": [[{"backup_dir": "D:\\Backups"}]]}
    # a save that worked: the row says Saved, or (a live match holds the restart) when it applies; no restart bar
    ok = states["save-ok"]["steps"]
    assert ok[0]["then"]["calls"] == {"save_settings": [[{"lobby_overlay": False}]]} and ok[0]["then"]["expect"]["#saved-lobby_overlay"] == "Saved"
    assert ok[1]["then"]["expect"]["#saved-pause_rl_on_sheet"] == "Saved. It applies when this match ends"
    assert all(step["then"]["expect"]["#restart-bar"] is None for step in ok)
    assert "restart" not in json.dumps([answer(data, st, "save_settings") for st in states.values()])
    # a save that fails: the engine's sentence under the row, the switch back where it was
    bad = states["save-fails"]["steps"]
    refused = "Not saved. Couldn't save your settings: Permission denied."
    assert bad[0]["then"]["expect"]["#err-overlay"] == refused
    assert bad[0]["then"]["count"] == {"#f-overlay:checked": 1}
    assert bad[1]["then"]["count"] == {"#f-journal_reminders:checked": 1}
    assert bad[1]["then"]["expect"]["#err-journal_reminders"] == refused
    # a data folder that cannot be read: the engine's words, the folder with Change, and Fix settings opens the text
    gone = states["data-folder-unreadable"]
    assert answer(data, gone, "settings")["form"] is None
    assert gone["expect"]["#overlay-card"] is None
    assert gone["steps"][0]["then"]["expect"]["#root-msg"] == "That folder has no Backpost data."
    assert gone["steps"][1]["then"]["calls"] == {"open_settings_file": [[]]}
    typo = states["settings-typo"]["steps"]
    assert typo[0]["click"] == "#settings-error-fix" and typo[0]["then"]["calls"] == {"open_settings_file": [[]]}
    # low disk, the App card's own controls
    low = states["low-disk"]
    assert low["merge"]["status"]["disk"]["low"] is True
    assert states["defaults"]["expect"]["#st-disk"] is None
    shown = json.dumps([st.get("expect") for st in states.values()])
    assert not any(w in shown for w in ("Build table", "Fetch now", "Last fetch", "Hide at kickoff")), shown
    # the hide row stays; controller slots live in Shortcuts, unset shows Not set; no warning
    for sel in ("#warn-lobby_pad", "#warn-sheet_pad", "#warn-report_pad"):
        assert states["pads-set"]["expect"][sel] is None, sel
    assert states["mouse-binding"]["expect"]["#hk-toggle"] == "Mouse 4"
    assert states["mouse-binding"]["expect"]["#warn-toggle-mouse"] is None
    assert states["pad-capture-wait"]["steps"][0]["then"]["expect"]["#hk-toggle-pad-rec"] == "Press a button"
    assert states["pad-capture-failed"]["steps"][0]["then"]["expect"]["#hk-toggle-err"] == "No controller found."
    assert states["reminders-off"]["count"]["#f-journal_reminders:checked"] == 0
    ctl = states["app-controls"]["steps"]
    # no token row; the App card's controls are start with Windows and the data folder; Help's
    # Open and Third-party notices ask the engine to open the files
    assert "set_token" not in json.dumps(states["app-controls"]) and "#token" not in json.dumps(ctl)
    assert all(states["defaults"]["expect"][sel] is None for sel in ('[data-key="token"]', "#token-input"))
    assert ctl[0]["then"]["calls"] == {"set_startup": [[True]]} and ctl[1]["then"]["expect"]["#data-root"] == "D:\\BackpostData"
    assert ctl[2]["then"]["expect"]["#err-startup"].startswith("Not saved. Couldn't turn off Start with Windows")
    assert ctl[3] == {"click": "#open-settings-file", "then": {"calls": {"open_settings_file": [[]]}}}
    assert ctl[4] == {"click": "#third-party-notices", "then": {"calls": {"open_notices": [[]]}}}
    # long paths and hostile strings show as text
    hostile = states["hostile"]
    blob = json.dumps(hostile["set"])
    # The toggle chord is a legal one (the engine sends key names only), so the chord holds no "<b>x</b>"
    assert blob.count("<b>x</b>") >= 7 and "AVeryLongFolderNameWithNoSpaces" in blob and "<script>" in blob
    for sel in ("#data-root", "#startup-note", "#version-line", "#hint-backup_dir"):
        assert "<b>x</b>" in hostile["expect"][sel], f"the hostile state does not read {sel} as text"
    assert hostile["count"] == {'[data-ui-surface="settings"] img': 0, '[data-ui-surface="settings"] b': 0,
                                '[data-ui-surface="settings"] script': 0}
    assert HOSTILE in hostile["steps"][0]["then"]["expect"]["#err-overlay"]
    # plain words in everything a state expects on screen: no chevron, no "undefined", no percent with a decimal
    shown = " ".join(str(v) for st in states.values() for block in [st] + [s.get("then", {}) for s in st.get("steps", [])]
                     for v in (block.get("expect") or {}).values() if v)
    assert not re.search(rf"{CHEVRONS}|\d\.\d+%|\bundefined\b|\bNaN\b", shown)


def test_page_checks_run_the_states():
    # the pins on the gate's ui tools left (the page checks are the drawn ones of test_settings_page_slow.py);
    # the shared smoke answers (data the drawn checks use) hold the form the engine sends now
    form = json.loads(read_settings(REPO / "tools" / "ui_smoke_fixtures.json"))["settings"]["form"]
    assert "toast" not in form and form["overlay"] is True and not [k for k in form if k.startswith("clip")], form


def test_setup_sentence_is_true_at_every_width():
    # the rewritten sentence and the card's title as drawn at 1280 and 1000 px: test_settings_page_slow.py (same
    # name); "below" never shows on Setup: test_progress_page_slow.py test_setup_words_match_home_and_the_old_page.
    # The engine's sentence the surface rewrites is still the one it sends
    from backpost import app_settings
    off = app_settings.check_replay_source(lambda: False)
    assert (off.name, off.level) == ("replay_source", "off"), off
    assert off.text == "Replay download is off. Turn it on in Settings.", off.text
    progress_setup = json.loads(read_settings(REPO / "ui" / "smoke" / "progress-setup.fixtures.json"))
    assert progress_setup["states"]["setup-signed-out"]["expect"]["#check-list > :nth-child(4)"] == (
        "Replay source Off Replay download is off. Turn it on in Settings. Open Settings")


# ---------------------------------------------------------------- the engine
def _api(tmp_path, extra=""):
    from backpost import app
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes((REPO / "config.example.yaml").read_bytes() + extra.encode("utf-8"))
    api = app.Api(SimpleNamespace(), tmp_path / "reports", cfg)
    api.run_checks = lambda *a, **k: None  # no setup checks from a save here
    return api, cfg


def test_two_saves_at_once_keep_both_changes(tmp_path, monkeypatch):
    """pywebview runs two bridge calls on two threads. Both read config.yaml before either saves (a barrier
    holds each reader until the other has read, or 0.15 s pass): without one lock around read, change and save, the
    second save writes the old text back over the first change."""
    import threading
    from backpost import app_settings, config
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    api, cfg = _api(tmp_path)
    # lobby_overlay stands in for live, which has no effect any more
    assert config.load(cfg).overlay is True and config.load(cfg).lobby_overlay is True
    barrier = threading.Barrier(2, timeout=0.15)
    real_read = app_settings.read_text

    def read_then_wait(path):
        text = real_read(path)
        try:
            barrier.wait()  # with the lock the other thread cannot read now: the wait ends at the timeout
        except threading.BrokenBarrierError:
            pass
        return text
    monkeypatch.setattr(app_settings, "read_text", read_then_wait)
    replies = {}
    threads = [threading.Thread(target=lambda k=k: replies.__setitem__(k, api.save_settings({k: False})))
               for k in ("overlay", "lobby_overlay")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert replies["overlay"]["ok"] and replies["lobby_overlay"]["ok"], replies
    saved = config.load(cfg)
    assert saved.overlay is False and saved.lobby_overlay is False, ("one save lost the other's change",
                                                                     saved.overlay, saved.lobby_overlay)


def test_one_key_save_and_no_clip_form_keys(tmp_path, monkeypatch):
    from backpost import app, app_settings, config
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))  # the token store and the state folder under tmp
    api, cfg = _api(tmp_path)
    # the clip keys left the form; the engine's form holds none
    form = api.settings()["form"]
    assert not [k for k in app_settings.FORM_KEYS if k.startswith("clip")] and not [k for k in form if k.startswith("clip")], form
    assert form["overlay"] is True and "toast" not in form, form
    before = cfg.read_bytes()
    # the page sends the one key that changed: the file gains (or changes) that line and nothing else moves
    result = api.save_settings({"overlay": False})
    assert result["ok"] is True, result
    assert config.load(cfg).overlay is False and api.settings()["form"]["overlay"] is False
    after = cfg.read_bytes().decode("utf-8")
    assert len(re.findall(r"(?m)^overlay: false\b", after)) == 1, after[-300:]
    kept = [ln for ln in after.splitlines() if not ln.startswith("overlay:")]
    assert kept == [ln for ln in before.decode("utf-8").splitlines() if not ln.startswith("overlay:")], "another line changed"
    assert api.save_settings({"overlay": False}) == {"ok": True, "message": "No changes."}
    assert api.save_settings({"overlay": True})["ok"] is True and config.load(cfg).overlay is True
    # a page that still sent an old clip key changes nothing
    held = cfg.read_bytes()
    assert api.save_settings({"clip_audio": False}) == {"ok": True, "message": "No changes."}
    assert cfg.read_bytes() == held


def test_toast_left_the_form_and_stays_in_the_file(tmp_path, monkeypatch):
    from backpost import config
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    api, cfg = _api(tmp_path, "\ntoast: false\n")
    before = cfg.read_bytes()
    # a page that still sent the key changes nothing
    assert api.save_settings({"toast": True}) == {"ok": True, "message": "No changes."}
    assert cfg.read_bytes() == before
    # another save keeps the line as the owner wrote it (overlay; live has no effect any more)
    assert api.save_settings({"overlay": False})["ok"] is True
    assert config.load(cfg).overlay is False
    assert "toast: false" in cfg.read_text(encoding="utf-8").splitlines()


def test_settings_reads_the_chords_and_the_last_register_pass(tmp_path, monkeypatch):
    from backpost import overlay
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    api, cfg = _api(tmp_path)
    def states(reply):  # each key slot's state: "saved" until the engine's register pass said ok or taken
        return {a: reply["slots"][a]["state"] for a in ("toggle", "report", "lobby")}
    reply = api.settings()
    assert {a: reply["slots"][a]["label"] for a in ("toggle", "report", "lobby")} == {
        "toggle": "Ctrl+Shift+F8", "report": "Ctrl+Shift+R", "lobby": "Ctrl+Shift+L"}
    assert states(reply) == {"toggle": "saved", "report": "saved", "lobby": "saved"}, "a chord the engine never tried claims a state"
    assert not overlay.hotkey_state_path().exists() and overlay.read_hotkey_state() == {}
    assert overlay.hotkey_state_path() == tmp_path / "lad" / brand.STATE_FOLDER / "hotkeys.json"
    # the engine's register pass: Windows gave the toggle chord and refused the report chord
    overlay.write_hotkey_state({1: ("ctrl+shift+f8", "toggle"), 2: ("ctrl+shift+r", "report")}, {"toggle": True, "report": False})
    assert json.loads(overlay.hotkey_state_path().read_text(encoding="utf-8")) == {
        "toggle": {"chord": "ctrl+shift+f8", "ok": True}, "report": {"chord": "ctrl+shift+r", "ok": False}}
    assert states(api.settings()) == {"toggle": "working", "report": "taken", "lobby": "saved"}
    # the chord in config.yaml changed since: the stored pass says nothing about the new one
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\noverlay_hotkey_report: ctrl+alt+m\n", encoding="utf-8")
    reply = api.settings()
    assert reply["slots"]["report"]["label"] == "Ctrl+Alt+M" and states(reply) == {"toggle": "working", "report": "saved", "lobby": "saved"}
    # a damaged file is no state, and a folder that cannot be written never raises
    overlay.hotkey_state_path().write_text("{not json", encoding="utf-8")
    assert overlay.read_hotkey_state() == {} and states(api.settings()) == {"toggle": "saved", "report": "saved", "lobby": "saved"}
    overlay.hotkey_state_path().write_text("[1, 2]", encoding="utf-8")
    assert overlay.read_hotkey_state() == {}
    blocked = tmp_path / "lad" / brand.STATE_FOLDER / "hotkeys.json" / "under-a-file"
    monkeypatch.setattr(overlay, "hotkey_state_path", lambda: blocked)
    overlay.write_hotkey_state({1: ("ctrl+shift+f8", "toggle")}, {"toggle": True})  # must not raise


def test_the_register_pass_stores_what_windows_said(tmp_path, monkeypatch, capsys):
    from backpost import overlay
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))

    class User32:  # RegisterHotKey refuses id 2 (the report chord), as when another program holds it
        def __init__(self):
            self.calls = []

        def RegisterHotKey(self, hwnd, ident, mods, vk):
            self.calls.append(("register", ident))
            return 0 if ident == 2 else 1

        def UnregisterHotKey(self, hwnd, ident):
            self.calls.append(("unregister", ident))
            return 1

    user32 = User32()
    monkeypatch.setattr(overlay, "_u32", user32, raising=False)
    ov = overlay.Overlay(reports_dir=str(tmp_path / "reports"), hotkey_toggle="ctrl+shift+f8", hotkey_report="ctrl+alt+m")
    held = set()
    ov._main_keys(held, True)
    assert held == {1, 6} and ov.hotkey_ok == {"toggle": True, "report": False, "lobby": True}  # id 6
    assert overlay.hotkey_states({"toggle": "ctrl+shift+f8", "report": "ctrl+alt+m"}) == {"toggle": "ok", "report": "taken"}
    assert overlay.hotkey_states({"toggle": "CTRL+Shift+F8", "report": "ctrl+shift+r"}) == {"toggle": "ok", "report": None}
    assert "ctrl+alt+m unavailable (in use)" in capsys.readouterr().out
    # Rocket League closed: the chords go back to other apps, and the stored pass stays the last one made
    ov._main_keys(held, False)
    assert held == set() and ("unregister", 1) in user32.calls
    assert overlay.read_hotkey_state()["report"] == {"chord": "ctrl+alt+m", "ok": False}
    # the next pass has the chord: the state follows
    user32.RegisterHotKey = lambda hwnd, ident, mods, vk: 1
    ov._main_keys(held, True)
    assert overlay.hotkey_states({"toggle": "ctrl+shift+f8", "report": "ctrl+alt+m"}) == {"toggle": "ok", "report": "ok"}


def test_account_warning_names_no_removed_field(tmp_path, monkeypatch):
    """The engine's account line (Setup's Epic card draws it: test_settings_page_slow.py
    test_setup_epic_card_shows_the_account_warning) says what the condition means in plain words: the Epic sign-in
    is not the account Backpost saves matches for. It names no removed Settings field and no config key. The account
    line over it already says "Signed in as <name>", so the warning does not say it again."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    api, _ = _api(tmp_path)
    line = api._account_warning({"account_id": "abc"})
    assert line == "This is not the account Backpost saves matches for.", line
    assert "player_ids" not in line and "Your accounts" not in line
    assert api._account_warning({"account_id": ""}) is None
    # no fixture names the config key
    assert "not in player_ids" not in json.dumps(spec())
    assert "not in player_ids" not in read_settings(REPO / "tools" / "ui_smoke_fixtures.json")


def test_no_account_warning_before_an_account_is_saved(tmp_path, monkeypatch):
    """A new user signs in to Epic in Settings before any account is saved (a settings file
    with `player_ids: []`, or no file yet: it loads with no ids). The Replay download card must not say "This is not
    the account Backpost saves matches for.": no account is saved, and roster() takes the signed-in one at its next
    read."""
    from backpost import app
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    api, cfg = _api(tmp_path)
    text = cfg.read_text(encoding="utf-8")
    empty = re.sub(r"(?m)^player_ids:.*$", "player_ids: []", text, count=1)
    assert empty != text and "player_ids: []" in empty
    cfg.write_text(empty, encoding="utf-8")
    assert api._account_warning({"account_id": "abc"}) is None
    # no settings file yet: the same
    missing = app.Api(SimpleNamespace(), tmp_path / "reports2", tmp_path / "none" / "config.yaml")
    assert missing._account_warning({"account_id": "abc"}) is None
    # one saved account that is not the sign-in still gets the line
    cfg.write_text(re.sub(r"(?m)^player_ids:.*$", 'player_ids: ["Epic:me"]', text, count=1), encoding="utf-8")
    assert api._account_warning({"account_id": "abc"}) == "This is not the account Backpost saves matches for."
    assert api._account_warning({"account_id": "me"}) is None


def _rule(css, selector):
    """The declarations of the one rule whose selector is `selector` in `css` (comments out), as {property: value}."""
    text = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    blocks = [m.group(2) for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", text) if m.group(1).strip() == selector]
    assert len(blocks) == 1, (selector, len(blocks))
    return {k.strip(): v.strip() for k, _, v in (d.partition(":") for d in blocks[0].split(";")) if k.strip()}


def test_settings_and_setup_css_keep_the_review_values():
    """Declarations of the review, which no drawn check reads.
    6: the open-failed note under Settings' bar lines up with the bar's text (the bar's gap). 7: Help's two lines sit
    8 px apart at the caption size and line height. 12: a hint line stays a readable length."""
    surfaces = REPO / "ui" / "src" / "surfaces"
    settings = read_settings(surfaces / "settings.css")
    s = '[data-ui-surface="settings"] '
    assert _rule(settings, s + ".st-bar > .st-note")["gap"] == "var(--spacing-3)"
    assert _rule(settings, s + ".st-about")["gap"] == "var(--spacing-2)"
    about_p = _rule(settings, s + ".st-about > p")
    assert (about_p["font-size"], about_p["line-height"]) == ("var(--fs-caption)", "var(--lh-caption)"), about_p
    assert _rule(settings, s + ".st-hint")["max-width"] == "72ch"


def _code_of(source):
    """A .tsx source without its comments (// lines, /* */ blocks, JSX {/* */}): the strings and the markup a page can
    draw stay. A `//` inside a quoted string (a URL) is not one of the pages' strings today."""
    text = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)(^|[^:'\"`])//.*$", r"\1", text)


def test_no_watching_word_in_the_setup_and_settings_sources():
    """Owner order 2026-11-26: no "watching" word on a page. The drawn states are read by
    test_settings_page_slow.py test_no_watch_word_on_settings_setup_or_hotkeys; this reads every string of the two
    surfaces' sources, so a branch no fixture draws cannot bring the word back."""
    for name in ("Settings.tsx", "Setup.tsx"):
        source = read_settings(REPO / "ui" / "src" / "surfaces" / name)
        code = _code_of(source)
        hits = [ln.strip() for ln in code.splitlines() if re.search(r"\bwatching\b", ln, flags=re.I)]
        assert not hits, (name, hits)
    assert _code_of("const a = 'x'; // watching\n/* watching */ {/* watching */}") == "const a = 'x'; \n {}"


def test_a_change_on_a_broken_settings_text_names_fix_settings(tmp_path, monkeypatch):
    """While config.yaml does not load, a Settings save, Setup's account pick, a shortcut change and
    Reset to defaults are refused with words that name the control that opens the text (Settings' Fix settings), not
    the Advanced tab that left. The refused change writes nothing."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    api, cfg = _api(tmp_path)
    broken = "overlay: [true\nplayer_ids: []\n"
    cfg.write_text(broken, encoding="utf-8")
    want = "Your settings text has a mistake. Fix it first with Fix settings in Settings."
    replies = {"save": api.save_settings({"overlay": False}), "pick": api.pick_account("Epic:me")}
    for name, reply in replies.items():
        assert reply["ok"] is False and reply["message"] == want, (name, reply)
    bindings = api.apply_bindings({"toggle": "ctrl+shift+f7"})
    assert bindings["ok"] is False
    assert all(slot["reason"] == want for slot in bindings["slots"].values()), bindings
    assert cfg.read_text(encoding="utf-8") == broken, "a refused change wrote config.yaml"
