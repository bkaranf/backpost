"""The player's backup folder. The owner's ask: "we need to make it any folder they choose", so Backpost picks no folder
by itself and names no OneDrive default. An install that already had its copies in OneDrive keeps them there (the owner's
answer "keep"); the Backup folder row of Setup reminds a player with no folder, "with Not now: one click ends it"."""
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, app_settings, backup, brand, config, db, restore

OTHER_PC = "0123456789ab"
LATER, LATEST = "20261202-030000", "20261203-030000"


class Dialog:
    """The Windows folder window: it answers `picks` in turn (None: Cancel) and keeps the folder it opened at."""

    def __init__(self):
        self.picks, self.opened_at = [], []

    def create_file_dialog(self, kind, directory=""):
        self.opened_at.append(Path(directory))
        pick = self.picks.pop(0)
        return [str(pick)] if pick else []


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A made-up Windows account: a home with Downloads, no OneDrive yet, and a data folder with its settings file."""
    home, root = tmp_path / "home", tmp_path / "data"
    (home / "Downloads").mkdir(parents=True)
    (root / "reports").mkdir(parents=True)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(home))
    for key in backup.ONEDRIVE_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("BACKPOST_DATA_ROOT", str(root))
    db.connect(root / brand.DB_NAME).close()
    dialog = Dialog()
    api = app.Api(SimpleNamespace(log_dir=None, _log=lambda line: None), root / "reports", root / "config.yaml",
                  check_env=lambda: {"documents": home / "Documents"})
    api._app = SimpleNamespace(window=dialog)
    monkeypatch.setattr(api, "run_checks", lambda *a, **k: None)  # A save starts them on a thread; the row has own tests
    me = SimpleNamespace(home=home, root=root, api=api, dialog=dialog, owner=backup.source_id(root, create=True),
                         onedrive=home / "OneDrive" / "BackpostBackup")

    def write(extra=""):
        (root / "config.yaml").write_text("player_ids: []\n" + extra, encoding="utf-8")
        return config.load(root / "config.yaml")

    def load():
        return config.load(root / "config.yaml")

    def copy(folder, name, owner=me.owner):
        stamp = Path(folder) / name
        stamp.mkdir(parents=True)
        db.connect(stamp / brand.DB_NAME).close()
        backup.source_marker(stamp, owner).touch()
        return stamp

    me.write, me.load, me.copy = write, load, copy
    return me


def _rule(pc, cfg):
    return backup.target_dir(cfg, pc.root), backup.enabled(cfg, pc.root)


# --- which folder --------------------------------------------------------------------------------------------------
def test_a_new_install_has_no_folder_and_backup_off_beside_copies_in_onedrive(pc):
    """Also beside this PC's own copies: a data folder that starts again asks, it does not take a folder."""
    pc.copy(pc.onedrive, LATER, OTHER_PC)
    pc.copy(pc.onedrive, LATEST)
    (pc.root / "config.yaml").unlink(missing_ok=True)
    config.write_default(pc.root / "config.yaml")
    assert _rule(pc, pc.load()) == (None, False)
    assert app.save_found_backup_folder(pc.root, pytest.fail) is False


def test_an_earlier_install_keeps_the_onedrive_place_with_its_newest_copy(pc, monkeypatch):
    """The owner's answer "keep": nobody with copies in OneDrive is asked. Another PC's newer copies do not count."""
    work = pc.home / "OneDrive - Rink Ltd"
    monkeypatch.setenv("OneDrive", str(work))
    pc.copy(pc.onedrive, LATER)
    pc.copy(work / "BackpostBackup", "20261101-030000")
    pc.copy(work / "BackpostBackup", LATEST, OTHER_PC)
    assert _rule(pc, pc.write()) == (pc.onedrive, True)
    pc.copy(work / "BackpostBackup", "20261204-030000")  # Its own copies, so also a folder of a company stays in use
    assert _rule(pc, pc.write()) == (work / "BackpostBackup", True)
    assert _rule(pc, pc.write("backup: false\n")) == (None, False)


def test_only_another_pcs_copies_never_turn_backup_on(pc):
    pc.copy(pc.onedrive, LATER, OTHER_PC)
    assert _rule(pc, pc.write()) == (None, False)


@pytest.mark.parametrize("on", [True, None], ids=["switch-on", "no-switch"])
def test_a_onedrive_variable_with_a_relative_path_names_no_folder(pc, monkeypatch, on):
    """OneDrive sets a complete path. Backpost would read a relative one against another folder at each place."""
    monkeypatch.chdir(pc.home)
    for key in backup.ONEDRIVE_VARS:
        monkeypatch.setenv(key, "Cloud")
    if on:
        (pc.home / "Cloud").mkdir()  # No copy yet: the personal OneDrive of an earlier install
    else:
        pc.copy(pc.home / "Cloud" / "BackpostBackup", LATER)
    assert _rule(pc, pc.write("backup: true\n" if on else "")) == (None, False)


@pytest.mark.parametrize("named, taken", [
    ({}, "OneDrive"),
    ({"OneDriveConsumer": "Cloud"}, "Cloud"),
    ({"OneDriveConsumer": "OneDrive - Rink Ltd"}, None),
    ({"OneDrive": "OneDrive - Rink Ltd"}, None),
    ({"OneDrive": "Cloud"}, None),
], ids=["home", "personal", "company-as-personal", "company", "not-known-as-personal"])
def test_an_earlier_install_with_backup_on_and_no_copy_yet_gets_only_a_personal_onedrive(pc, monkeypatch, named, taken):
    """It turned backup on before folders were chosen. A company's OneDrive is never taken for it."""
    for key, folder in named.items():
        (pc.home / folder).mkdir()
        monkeypatch.setenv(key, str(pc.home / folder))
    if not named:
        (pc.home / "OneDrive").mkdir()
    want = pc.home / taken / "BackpostBackup" if taken else None
    assert _rule(pc, pc.write("backup: true\n")) == (want, want is not None)


def test_the_found_folder_is_saved_once_and_stays_when_another_place_gets_newer_copies(pc, monkeypatch):
    kept = pc.copy(pc.onedrive, LATER)
    pc.write("# my note\n")
    lines = []
    assert app.save_found_backup_folder(pc.root, lines.append) is True
    cfg, text = pc.load(), (pc.root / "config.yaml").read_text(encoding="utf-8")
    assert (cfg.backup_dir, cfg.backup) == (str(pc.onedrive), True) and "# my note" in text
    assert str(pc.home) not in "".join(lines), lines
    monkeypatch.setenv("OneDrive", str(pc.home / "Cloud"))
    pc.copy(pc.home / "Cloud" / "BackpostBackup", LATEST)
    assert _rule(pc, pc.load()) == (pc.onedrive, True)
    assert app.save_found_backup_folder(pc.root, pytest.fail) is False
    assert (kept / brand.DB_NAME).is_file()


# --- the choice ----------------------------------------------------------------------------------------------------
def test_a_pick_gets_a_folder_of_its_own_and_only_a_button_that_says_so_turns_backup_on(pc):
    pc.write("backup: false\n")
    downloads = pc.home / "Downloads"
    pc.dialog.picks = [downloads, downloads]
    settings = pc.api.choose_backup_folder()
    cfg = pc.load()
    assert settings["ok"] and settings["path"] == cfg.backup_dir == str(downloads / "BackpostBackup")
    assert cfg.backup is False
    setup = pc.api.choose_backup_folder(True)
    assert setup["ok"] and pc.load().backup is True
    assert [p.name for p in downloads.iterdir()] == ["BackpostBackup"] and not any((downloads / "BackpostBackup").iterdir())
    assert pc.dialog.opened_at == [pc.home, downloads / "BackpostBackup"]


def test_a_picked_folder_that_holds_copies_is_used_as_it_is_and_starts_nothing(pc):
    """A folder with copies turned backup on without a click when it was chosen in Settings."""
    usb = pc.root.parent / "usb"
    pc.copy(usb, LATER)
    pc.write()
    pc.dialog.picks = [usb]
    assert pc.api.choose_backup_folder()["ok"]
    cfg = pc.load()
    assert (cfg.backup_dir, cfg.backup) == (str(usb), False)
    assert _rule(pc, cfg) == (usb, False)


def test_a_new_folder_leaves_the_earlier_copies_and_says_where_they_are(pc):
    pc.copy(pc.onedrive, LATER)
    pc.write()  # An earlier install, found by its copy: the switch must stay on although the new folder is empty
    pc.dialog.picks = [pc.home / "Downloads"]
    reply = pc.api.choose_backup_folder()
    assert reply["ok"] and reply["earlier"] == f"1 earlier copy stays in {pc.onedrive}."
    assert pc.load().backup is True and (pc.onedrive / LATER / brand.DB_NAME).is_file()
    pc.copy(pc.home / "Downloads" / "BackpostBackup", LATER)
    pc.copy(pc.home / "Downloads" / "BackpostBackup", LATEST)
    pc.dialog.picks = [pc.home / "Downloads", pc.home]
    assert "earlier" not in pc.api.choose_backup_folder()  # The same folder again
    assert pc.api.choose_backup_folder()["earlier"] == f"2 earlier copies stay in {pc.home / 'Downloads' / 'BackpostBackup'}."


def test_cancel_changes_nothing(pc):
    pc.write("backup: false\n")
    before = (pc.root / "config.yaml").read_bytes()
    pc.dialog.picks = [None]
    assert pc.api.choose_backup_folder(True) == {"ok": True, "changed": False, "message": ""}
    assert (pc.root / "config.yaml").read_bytes() == before


@pytest.mark.parametrize("pick", ["reports", "a folder in reports", "program", "no write"])
def test_a_refused_folder_keeps_the_earlier_one_and_leaves_nothing_behind(pc, monkeypatch, pick):
    program = pc.root.parent / "Backpost" / "current"
    program.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(program / "Backpost.exe"))
    (pc.root / "reports" / "sheets").mkdir()
    folder = {"reports": pc.root / "reports", "a folder in reports": pc.root / "reports" / "sheets",
              "program": program, "no write": pc.home / "Downloads"}[pick]
    if pick == "no write":  # What Windows answers in a folder that the account may not write in
        write = Path.write_bytes

        def refuse(self, data):
            if self.name.startswith(".backpost-write-test-"):
                raise PermissionError(13, "Access is denied", str(self))
            return write(self, data)
        monkeypatch.setattr(Path, "write_bytes", refuse)
    earlier = pc.home / "Earlier" / "BackpostBackup"
    earlier.mkdir(parents=True)
    pc.write(f"backup: true\nbackup_dir: '{earlier}'\n")
    pc.dialog.picks = [folder]
    reply = pc.api.choose_backup_folder(True)
    words = ("Windows doesn't let Backpost save there. Choose another folder." if pick == "no write"
             else "Backpost uses that folder itself. Choose another folder.")
    assert reply == {"ok": False, "field": "backup_dir", "message": words, "changed": False}
    assert pc.load().backup_dir == str(earlier)
    assert not (folder / "BackpostBackup").exists()


def test_backup_cannot_be_turned_on_with_no_folder_and_other_settings_still_save(pc):
    pc.write("backup: false\n")
    assert pc.api.save_settings({"backup": True}) == {
        "ok": False, "field": "backup_dir", "message": "Choose a folder. Backpost makes no copies until then."}
    assert pc.load().backup is False
    pc.write("backup: true\n")  # An earlier settings file on a PC with no OneDrive
    assert pc.api.save_settings({"overlay": False})["ok"] is True
    assert pc.api.save_settings({"backup": False})["ok"] is True


def test_the_backup_folder_cannot_be_cleared_while_backup_is_on(pc):
    chosen = pc.home / "Downloads" / "BackpostBackup"
    pc.write(f"backup: true\nbackup_dir: '{chosen}'\n")
    before = (pc.root / "config.yaml").read_bytes()
    assert pc.api.save_settings({"backup_dir": ""}) == {
        "ok": False, "field": "backup_dir", "message": backup.FOLDER_NEEDED}
    assert (pc.root / "config.yaml").read_bytes() == before
    assert pc.api.save_settings({"backup": False, "backup_dir": ""})["ok"] is True
    assert _rule(pc, pc.load()) == (None, False)


# --- the Backup folder row of Setup --------------------------------------------------------------------------------
NONE = "Not chosen. Your matches are saved on this PC only, with no copy."
STATES = {  # state: (level, the line, the buttons), the table the owner approved
    "none": ("warning", NONE, "choose_or_later"),
    "not-now": ("off", NONE, "choose"),
    "chosen": ("ok", "Backpost writes nightly copies here.", ""),
    "on-with-no-folder": ("warning", "Choose a folder. Backpost makes no copies until then.", "choose"),
    "cloud": ("ok", "A cloud service can copy this folder online.", ""),
    "same-drive": ("ok", "On the same drive as your matches.", ""),
    "gone": ("warning", "This folder is not there now. Backpost makes no copies until it is back.", "choose_again"),
    "turned-off": ("off", "Nightly backup is off in Settings.", "open_settings"),
}


@pytest.mark.parametrize("state", STATES)
def test_the_row_says_what_the_backup_would_do(pc, monkeypatch, state):
    level, line, fix = STATES[state]
    folder = pc.home / "Downloads" / "BackpostBackup"
    if state == "gone":
        folder = pc.home / "usb" / "BackpostBackup"  # Its drive is away, so the parent folder is missing
    if state == "cloud":
        monkeypatch.setenv("OneDrive", str(pc.home / "Downloads"))
    if state == "chosen":  # A test PC has one drive: the data folder's drive is the one that differs
        monkeypatch.setattr(backup, "_drive", lambda path: "c:" if backup._same_path(path, pc.root) else "e:")
    if state == "not-now":
        assert pc.api.dismiss_setup_offer("backup")["ok"]
    named = state not in ("none", "not-now", "on-with-no-folder")
    on = state in ("on-with-no-folder", "chosen", "cloud", "same-drive", "gone")
    pc.write(f"backup: {str(on).lower()}\n" + (f"backup_dir: '{folder}'\n" if named else ""))
    checks = app_settings.run_checks(pc.root / "config.yaml", pc.home / "Documents", pc.home / "none")
    assert [c.name for c in checks[:4]] == ["config", "stats_api", "backup_folder", "replays"]
    row = checks[2]
    assert (app_settings.CHECK_LABELS[row.name], row.level, row.fix) == ("Backup folder", level, fix)
    assert row.text == (f"{folder}\n{line}" if named else line)
    assert not folder.exists()  # A look makes nothing


def test_not_now_does_not_hide_a_folder_that_is_gone(pc):
    pc.api.dismiss_setup_offer("backup")
    cfg = pc.write(f"backup: true\nbackup_dir: '{pc.home / 'usb' / 'BackpostBackup'}'\n")
    assert app_settings.check_backup_folder(cfg, pc.root, dismissed=True).fix == "choose_again"


def test_a_share_that_does_not_answer_delays_no_other_row(pc, monkeypatch):
    """Windows can take a minute to say that a network folder is away."""
    away, shown, answer = pc.home / "share" / "BackpostBackup", [], threading.Event()
    pc.write(f"backup: true\nbackup_dir: '{away}'\n")
    monkeypatch.setattr(app_settings, "BACKUP_ANSWER_S", 0.2)
    # The share is there after all, so a row that waited for it would read OK
    monkeypatch.setattr(backup, "folder_there", lambda target: answer.wait(20) or True)
    before = set(threading.enumerate())
    try:
        checks = app_settings.run_checks(pc.root / "config.yaml", pc.home / "Documents", pc.home / "none",
                                         on_result=lambda check: shown.append(check.name))
    finally:
        answer.set()
        for thread in set(threading.enumerate()) - before:
            thread.join(20)
    row = next(c for c in checks if c.name == "backup_folder")
    assert shown[-1] == "backup_folder" and "replay_source" in shown
    assert (row.level, row.fix) == ("warning", "choose_again") and row.text.startswith(f"{away}\n")


# --- Restore -------------------------------------------------------------------------------------------------------
def test_restore_lists_the_old_onedrive_place_beside_the_chosen_folder_and_each_date_once(pc):
    chosen = pc.home / "Downloads" / "BackpostBackup"
    pc.copy(chosen, LATER)
    pc.copy(pc.onedrive, LATER)
    pc.copy(pc.onedrive, LATEST, OTHER_PC)
    pc.write(f"backup: true\nbackup_dir: '{chosen}'\n")
    rows = pc.api.restore_list()["copies"]
    assert [(r["id"], r["folder"], r["other"]) for r in rows] == [(LATEST, str(pc.onedrive), True), (LATER, "", False)]


def test_the_database_stop_screen_still_finds_a_copy_in_the_old_onedrive_place(pc):
    kept = pc.copy(pc.onedrive, LATER)
    cfg = pc.write(f"backup: true\nbackup_dir: '{pc.home / 'Downloads' / 'BackpostBackup'}'\n")
    assert backup.fullest_good(cfg, root=pc.root) == kept


def test_look_in_a_folder_lists_and_restores_its_copies_and_saves_nothing(pc):
    """Its restore is the restore of any backup copy: the page names its date, and an entry in the copy that waited for
    a session does not become the entry of the next one (the owner's answer of 2026-12-24)."""
    old_pc = pc.root.parent / "Old PC"
    with closing(sqlite3.connect(pc.copy(old_pc / "BackpostBackup", LATEST, OTHER_PC) / brand.DB_NAME)) as con:
        con.execute("INSERT INTO journal_days (day, mood, sleep_half, updated_at) "
                    "VALUES ('next', 4, 16, '2026-12-02T21:00:00+00:00')")
        con.commit()
    pc.write("backup: false\n")
    before = (pc.root / "config.yaml").read_bytes()
    pc.dialog.picks = [old_pc, None]
    found = pc.api.restore_look_in()
    assert found["looked_in"] == {"folder": str(old_pc / "BackpostBackup"), "copies": 1}
    assert [(r["id"], r["kind"], r["other"]) for r in found["copies"]] == [(LATEST, "folder", True)]
    assert pc.api.restore_look_in() == {"ok": True, "changed": False, "message": ""}
    look_in, cfg = old_pc / "BackpostBackup", pc.load()
    assert restore.validate_copy(cfg, pc.root, LATEST, kind="folder", look_in=look_in)[0] == look_in / LATEST
    assert restore.validate_copy(cfg, pc.root, LATEST)[0] is None  # Only the folder looked in holds it
    done = restore.execute_restore(cfg, pc.root, LATEST, kind="folder", look_in=look_in, now=datetime(2026, 12, 24, 9))
    assert (done["ok"], done["restored_time"]) == (True, "Thu 3 Dec, 03:00")
    with closing(sqlite3.connect((pc.root / brand.DB_NAME).as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("SELECT day FROM journal_days").fetchall() == []
    assert (pc.root / "config.yaml").read_bytes() == before
    assert pc.api.restore_list()["looked_in"] is None  # The page opened again


def test_looking_in_a_folder_with_no_copies_makes_no_folder_there(pc):
    pc.write("backup: false\n")
    pc.dialog.picks = [pc.home / "Downloads"]
    found = pc.api.restore_look_in()
    assert found["copies"] == [] and found["looked_in"]["copies"] == 0
    assert not (pc.home / "Downloads" / "BackpostBackup").exists()
