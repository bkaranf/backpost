"""Tests of the Home page."""
import json
import re
from pathlib import Path
from rulings import CHEVRON_CHARS, UNWRITTEN_PERCENT


# --- home ---
# Home: the Setup icon, no replay word, no scroll; the results strip left. The pins on the sources left;
# Home as drawn is checked in test_home_page_slow.py (tests/ui_render.py) and tools/ui_smoke_home.mjs.
# The checks here read the smoke fixtures only (ui/smoke/*.fixtures.json, data the drawn checks use).
ROOT = Path(__file__).resolve().parents[1]


def _read(path):
    return Path(path).read_text(encoding="utf-8")


def test_card_reads_no_note():
    # That the card never shows the replay note is drawn (test_home_page_slow.py test_card_reads_no_note)
    fx = json.loads(_read(ROOT / "ui" / "smoke" / "match-card.fixtures.json"))
    live = {k: v for k, v in fx["states"].items() if v.get("latest") == "live"}
    assert {"live-open", "live-closed", "live-not-available", "live-analysing"} <= set(live)
    for name, st in live.items():
        texts = " ".join(str(v) for v in st["expect"].values() if v)
        assert not re.search(r"\breplay\b", texts, re.I), f"{name} expects a replay word on the card: {texts}"
        assert st["expect"].get("latest-title", None) is None, name


def test_empty_home_and_the_match_card_use_the_same_sentence():
    states = _home_states()
    card = json.loads(_read(ROOT / "ui" / "smoke" / "match-card.fixtures.json"))["states"]["no-match"]
    for name in ("session-empty-home", "session-empty-home-loading"):
        assert states[name]["expect"]["#latest-empty"] == card["expect"]["latest-empty"]


def test_home_fixture_words_have_no_chevron_and_follow_the_decimal_rule():
    states = _home_states()
    texts = " ".join(str(v) for st in states.values() for blk in (st, st.get("then") or {})
                     for v in (blk.get("expect") or {}).values() if v)
    assert not re.search(rf"[>{CHEVRON_CHARS}]|{UNWRITTEN_PERCENT}", texts), (
        "a fixture expects a chevron or a percent the decimal rule does not write")


def _home_states():
    return json.loads(_read(ROOT / "ui" / "smoke" / "home.fixtures.json"))["states"]


# Every database stop state, its one action and the bridge call that action makes (the drawn check of these
# rows: tools/ui_smoke_home.mjs, the gate's ui smoke)
DB_STOPS = ("setup-db-damaged", "setup-db-damaged-no-backup", "setup-schema-newer", "setup-schema-newer-update",
            "setup-schema-backup-failed", "setup-db-locked", "setup-db-full", "setup-db-not-opened")
DB_ACTION = {"setup-db-damaged": ("Restore a backup", "restore_list", [[]]),
             "setup-db-damaged-no-backup": ("Open the data folder", "open_folder", [["data"]]),
             "setup-schema-newer": ("Open the data folder", "open_folder", [["data"]]),
             "setup-schema-newer-update": ("Update now", "restart_to_update", [[]]),
             "setup-schema-backup-failed": ("Try again", "restart", [[]]),
             "setup-db-locked": ("Try again", "restart", [[]]), "setup-db-full": ("Try again", "restart", [[]]),
             "setup-db-not-opened": ("Try again", "restart", [[]])}


def test_every_database_stop_state_has_plain_words_and_one_action():
    states = _home_states()
    assert set(DB_ACTION) == set(DB_STOPS)
    engine_states = {states[n]["merge"]["status"]["state"] for n in DB_STOPS}
    assert engine_states == {"database_error", "schema_newer", "schema_backup_failed", "database_unavailable"}
    for name, (button, call, args) in DB_ACTION.items():
        st = states[name]
        text = st["expect"]["#status-rows"]
        assert st["expect"]["#engine-action"] == button, name
        assert text.count(button) == 1, (name, text)  # one action, named once
        # plain words: no engine line, no path, no exception text, no "watching"
        assert not re.search(r"database:|[A-Z]:\\|Error|v\d|watching", text, re.I), (name, text)
        assert st["steps"] == [{"click": "#engine-action"}], name
        assert st["then"]["calls"][call] == args, name
        # no action deletes, resets or overwrites: only read-only folder/restore list, restart and restart_to_update
        assert set(st["then"]["calls"]) <= {"open_folder", "restart", "restart_to_update", "restore_list"}, name
    # Default: a fix that needs the owner says the app made no change
    for name in DB_STOPS:
        assert "made no change" in states[name]["expect"]["#status-rows"], name


def test_steam_only_home_shows_the_epic_only_sentence():
    """On a PC with Steam only, Home showed only 'Rocket League Problem'. Now the card is Setup's
    Epic-only sentence (the engine's check text, backpost/steam.py) and the Epic sign-in row is gone."""
    from backpost import steam
    states = _home_states()
    for name in ("setup-steam-only", "setup-steam-only-status"):
        st = states[name]
        assert st["expect"]["#home-steam-only"] == f"Epic Games version only {steam.EPIC_ONLY_TEXT}", name
        assert st["expect"]["#su-epic"] is None and st["tone"]["#home-steam-only"] == "problem", name
        # The engine's state stays "watching" on a Steam-only PC; the chip says the card's heading
        assert st["set"]["status"] == "@watching" and st["merge"]["status"] == {"steam_only": True}, name
        assert st["expect"]["#tab-status"] == "Epic Games version only", name
    only = states["setup-steam-only"]["expect"]
    assert only["#status-card .hm-h"] == "Epic Games version only"
    assert only["#home-steam-only .hs-detail"] == steam.EPIC_ONLY_TEXT
    assert only["#su-check-rl_install"] is None
    assert states["setup-steam-only"]["set"]["checks"]["items"][0]["text"] == steam.EPIC_ONLY_TEXT
