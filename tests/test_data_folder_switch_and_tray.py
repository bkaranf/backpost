"""A data folder picked in Settings applies by itself, with no restart of the app: the engine moves to it now
while Rocket League is closed, else once the game has closed; never while Rocket League runs or its state is
unknown, never in a live match. An edit made on a page of the old folder never lands in the new one. The tray says
"Open latest match". The Rocket League check and the live match are injected; no real process check, no window, no
sleep."""
import json
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app as rapp
from backpost import app_settings, brand, db, frozen, journal, rl_launch

CFG = b"player_ids: []\n"
WITH_ACCOUNT = b'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\n'


class _Sup:
    """The supervisor stand-in: records stop, start and hold with the folder (cwd) the engine would run in."""

    def __init__(self, root: Path):
        self.cwd, self.log_dir, self.calls, self.lines = root, root / "logs", [], []
        self.still = None
        self.started = threading.Event()

    def status(self):
        return SimpleNamespace(state="watching", rl_connected=False, off=False, label="Watching", last_line="",
                               restart_in=None)

    def stop(self, timeout=30.0, source=None, hold=False):
        self.calls.append(("stop", source, Path(self.cwd)))

    def start(self, source=None):
        self.calls.append(("start", source, Path(self.cwd)))
        self.started.set()

    def hold_config_error(self, text, still=None):
        self.calls.append(("hold", text, Path(self.cwd)))
        self.still = still

    def is_off(self):
        return False

    def _log(self, line, *a, **k):
        self.lines.append(line)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))  # settings.json under tmp
    default, chosen = tmp_path / "default-root", tmp_path / "chosen"
    for folder in (default, chosen):
        folder.mkdir()
        (folder / "config.yaml").write_bytes(CFG)
    wv = types.ModuleType("webview")
    wv.FileDialog = SimpleNamespace(FOLDER=object())
    monkeypatch.setitem(sys.modules, "webview", wv)
    sup = _Sup(default)
    live = [False]
    api = rapp.Api(sup, default / "reports", default / "config.yaml", check_env=lambda: {"documents": tmp_path / "Documents"},
                   match_live=lambda: live[0])
    api._app = SimpleNamespace(window=SimpleNamespace(create_file_dialog=lambda *a, **k: [str(chosen)]))
    api._updater = SimpleNamespace(feed=str(default / "releases"), applying=False)
    checks = []
    api.run_checks = lambda *a, **k: checks.append(api._config)
    monkeypatch.setattr(rl_launch, "rl_running", lambda *a, **k: False)
    rl = [False]
    api.rl_check = lambda: rl[0]
    return SimpleNamespace(api=api, sup=sup, default=default, chosen=chosen.resolve(), rl=rl, live=live, checks=checks)


def _switched(r) -> bool:
    assert r.sup.started.wait(30), "the engine did not start on the new folder"
    return r.sup.calls == [("stop", "data folder", r.chosen), ("start", "data folder", r.chosen)]


def test_a_picked_folder_applies_now_while_rocket_league_is_closed(rig):
    answer = rig.api.choose_data_folder()
    assert answer == {"ok": True, "message": rapp.ROOT_APPLIED, "changed": True, "path": str(rig.chosen),
                      "data_change": 1}, answer
    assert rig.api.status()["data_change"] == rig.api.settings()["data_change"] == 1, "the number of every new answer"
    assert _switched(rig), rig.sup.calls
    assert rig.api._config == rig.chosen / "config.yaml" and rig.api._reports == rig.chosen / "reports"
    assert rig.api.data_folder()["path"] == str(rig.chosen)
    saved = json.loads(frozen.settings_path().read_text(encoding="utf-8"))
    assert saved["data_root"] == str(rig.chosen)
    assert rig.api.restart_if_due() is False, "the switch ran once"


@pytest.mark.parametrize("state", [True, None], ids=["runs", "unknown"])
def test_the_folder_waits_while_rocket_league_runs_or_is_unknown(rig, state):
    rig.rl[0] = state
    answer = rig.api.choose_data_folder()
    assert answer["ok"] is True and answer["message"] == rapp.ROOT_NOTICE, answer
    assert rapp.ROOT_NOTICE == "Saved. It applies when you close Rocket League."
    assert rig.api.restart_if_due() is False and rig.api.restart_if_due() is False  # the tray loop's passes
    assert rig.sup.calls == [] and rig.api._config == rig.default / "config.yaml"
    assert [line for line in rig.sup.lines if "applies when Rocket League is closed" in line] == \
        [f"app: data folder {rig.chosen} applies when Rocket League is closed"], "one log line per wait"
    rig.rl[0] = False  # the game closed
    assert rig.api.restart_if_due() is True
    assert _switched(rig), rig.sup.calls
    assert rig.api._config == rig.chosen / "config.yaml"


def test_the_folder_waits_for_a_live_match_and_an_update(rig):
    rig.live[0] = True
    assert rig.api.choose_data_folder()["message"] == rapp.ROOT_NOTICE
    assert rig.api.restart_if_due() is False and rig.sup.calls == []
    rig.live[0] = False
    rig.api._updater.applying = True  # an update installs: the new version reads settings.json itself
    assert rig.api.restart_if_due() is False and rig.sup.calls == []
    rig.api._updater.applying = False
    assert rig.api.restart_if_due() is True and _switched(rig), rig.sup.calls


def test_the_folder_switch_takes_a_waiting_settings_restart_with_it(rig):
    rig.rl[0] = True
    rig.live[0] = True
    rig.api._restart_when_free("settings saved")  # held by the live match
    rig.api.choose_data_folder()
    rig.live[0] = False
    rig.rl[0] = False
    assert rig.api.restart_if_due() is True and _switched(rig), "one stop and one start, on the new folder"
    assert rig.api.restart_if_due() is False, "no second restart on the old folder"


def test_a_waiting_settings_restart_never_reads_as_the_folder_switch(rig):
    """A settings restart that runs now (no live match) while Rocket League runs: the folder still waits, and the
    reply says so."""
    rig.rl[0] = True
    rig.live[0] = True
    rig.api._restart_when_free("settings saved")  # held by the live match
    rig.live[0] = False  # the match ended; Rocket League still runs
    answer = rig.api.choose_data_folder()
    assert answer["message"] == rapp.ROOT_NOTICE, answer
    assert rig.api._config == rig.default / "config.yaml"
    assert rig.api.restart_if_due() is True, "the tray loop's pass runs the settings restart, on the old folder"
    assert rig.sup.started.wait(30) and all(cwd == rig.default for _, _, cwd in rig.sup.calls), rig.sup.calls


def test_the_answer_says_now_only_when_the_engine_has_moved(rig):
    """A stop can take seconds (a session close): the reply with "Now using this data folder" waits for it."""
    asked, go_on, real = threading.Event(), threading.Event(), rig.sup.stop

    def slow_stop(*a, **k):
        asked.set()
        assert go_on.wait(30)
        real(*a, **k)

    rig.sup.stop = slow_stop
    answers = []
    pick = threading.Thread(target=lambda: answers.append(rig.api.choose_data_folder()), daemon=True)
    pick.start()
    assert asked.wait(30)
    pick.join(0.2)
    assert answers == [] and rig.api.data_folder()["path"] == str(rig.default)
    go_on.set()
    pick.join(30)
    assert answers[0]["message"] == rapp.ROOT_APPLIED and rig.api.data_folder()["path"] == str(rig.chosen)
    assert rig.sup.started.is_set()


def test_a_waiting_folder_says_so_and_the_page_keeps_the_folder_in_use(rig):
    rig.rl[0] = True
    answer = rig.api.choose_data_folder()
    assert (answer["waiting"], answer["path"], answer["data_change"]) == (True, str(rig.chosen), 0), answer
    assert rig.api.data_folder()["path"] == str(rig.default), "the pages stay on the folder in use"
    rig.rl[0] = False
    assert rig.api.restart_if_due() is True and _switched(rig)
    assert rig.api.data_folder()["path"] == str(rig.chosen)


def test_the_page_hears_of_the_new_folder_before_the_engine_starts_there(rig):
    heard = []
    rig.api._app.root_changed = lambda: heard.append((rig.api.data_folder()["path"], rig.sup.started.is_set()))
    rig.api.choose_data_folder()
    assert heard == [(str(rig.chosen), False)]


@pytest.mark.parametrize("waits", [False, True], ids=["nothing waits", "another folder waits"])
def test_a_pick_of_the_folder_in_use_stops_nothing(rig, waits):
    rig.rl[0] = waits
    if waits:
        assert rig.api.choose_data_folder()["waiting"] is True
    rig.api._app.window.create_file_dialog = lambda *a, **k: [str(rig.default)]
    answer = rig.api.choose_data_folder()
    assert answer == {"ok": True, "message": rapp.ROOT_APPLIED, "changed": True, "path": str(rig.default.resolve()),
                      "data_change": 0}
    rig.rl[0] = False
    assert rig.api.restart_if_due() is False, "the folder that waited is dropped"
    assert rig.sup.calls == [] and rig.checks == []
    assert json.loads(frozen.settings_path().read_text(encoding="utf-8"))["data_root"] == str(rig.default.resolve())


def test_a_pick_of_the_folder_in_use_still_restores_its_lost_settings(rig):
    (rig.default / "config.yaml").replace(rig.default / "config.yaml.bak")
    rig.api._app.window.create_file_dialog = lambda *a, **k: [str(rig.default)]
    assert rig.api.choose_data_folder()["message"] == rapp.ROOT_APPLIED
    assert (rig.default / "config.yaml").read_bytes() == CFG
    assert [call[0] for call in rig.sup.calls] == ["stop", "start"]
    assert rig.api.status()["data_change"] == 1, "the same path, and the page reads it again"


@pytest.mark.parametrize("backup_too", [False, True], ids=["the backup stays", "the backup goes too"])
def test_a_repair_whose_settings_go_again_during_the_stop(rig, backup_too):
    """The folder of the change is the folder in use: with no settings left in it, the engine starts nowhere."""
    settings, bak = rig.default / "config.yaml", rig.default / "config.yaml.bak"
    settings.replace(bak)
    rig.api._app.window.create_file_dialog = lambda *a, **k: [str(rig.default)]
    real = rig.sup.stop

    def stop(*a, **k):
        real(*a, **k)
        settings.unlink()
        if backup_too:
            bak.unlink()

    rig.sup.stop = stop
    answer = rig.api.choose_data_folder()
    if not backup_too:
        assert (answer["ok"], answer["message"], answer["data_change"]) == (True, rapp.ROOT_APPLIED, 1), answer
        assert settings.read_bytes() == CFG and [call[0] for call in rig.sup.calls] == ["stop", "start"]
        return
    assert (answer["ok"], answer["message"], answer["changed"], answer["data_change"]) == (False, "", False, 0), answer
    text = frozen.missing_root_text(rig.default)
    assert rig.sup.calls[1:] == [("hold", text, rig.default)], rig.sup.calls
    assert rig.api.save_settings({"journal_reminders": False})["message"] == text and not settings.exists()
    assert rig.sup.still() == frozen.missing_root_text(rig.default.resolve()), "Retry while the settings are gone"
    settings.write_bytes(CFG)
    assert rig.sup.still() is None and rig.api.status()["data_change"] == 1, "Retry after they are back"


def test_a_repair_that_failed_says_so_and_the_next_pick_does_it(rig):
    (rig.default / "config.yaml").replace(rig.default / "config.yaml.bak")
    rig.api._app.window.create_file_dialog = lambda *a, **k: [str(rig.default)]
    real = rig.sup.stop

    def fail(*a, **k):
        raise OSError("no")

    rig.sup.stop = fail
    answer = rig.api.choose_data_folder()
    assert (answer["ok"], answer["message"], answer["data_change"]) == (False, "", 0), answer
    rig.sup.stop = real
    answer = rig.api.choose_data_folder()
    assert (answer["ok"], answer["message"], answer["data_change"]) == (True, rapp.ROOT_APPLIED, 1), answer


def test_two_folder_changes_run_one_after_the_other_and_end_on_the_newest(rig, tmp_path):
    third = tmp_path / "third"
    third.mkdir()
    (third / "config.yaml").write_bytes(CFG)
    first_stop, go_on, real = threading.Event(), threading.Event(), rig.sup.stop

    def slow_stop(*a, **k):
        if not first_stop.is_set():
            first_stop.set()
            assert go_on.wait(30)
        real(*a, **k)

    rig.sup.stop = slow_stop
    picks = [threading.Thread(target=rig.api.choose_data_folder, daemon=True) for _ in range(2)]
    picks[0].start()
    assert first_stop.wait(30)
    rig.api._app.window.create_file_dialog = lambda *a, **k: [str(third)]
    picks[1].start()
    picks[1].join(0.2)  # its switch is in line behind the first
    assert rig.sup.calls == []
    go_on.set()
    for pick in picks:
        pick.join(30)
        assert not pick.is_alive()
    names = [(verb, cwd.name) for verb, _, cwd in rig.sup.calls]
    assert names == [("stop", "chosen"), ("start", "chosen"), ("stop", "third"), ("start", "third")]
    assert rig.api.data_folder()["path"] == str(third.resolve())


def _second_pick_during_the_first_stop(rig, tmp_path, meanwhile):
    """Pick `chosen`; while its engine stop still runs, call `meanwhile` and pick a third folder. The two answers."""
    third = tmp_path / "third"
    third.mkdir()
    (third / "config.yaml").write_bytes(CFG)
    answers, in_line, moves = {}, threading.Event(), []
    real_stop, real_move = rig.sup.stop, rig.api._move_root

    def move(*a):
        moves.append(a)
        if len(moves) == 2:
            in_line.set()
        real_move(*a)

    second = threading.Thread(target=lambda: answers.update(second=rig.api.choose_data_folder()), daemon=True)

    def stop(*a, **k):
        rig.sup.stop = real_stop
        meanwhile()
        rig.api._app.window.create_file_dialog = lambda *a, **k: [str(third)]
        second.start()
        assert in_line.wait(30)
        real_stop(*a, **k)

    rig.sup.stop, rig.api._move_root = stop, move
    answers["first"] = rig.api.choose_data_folder()
    second.join(30)
    assert not second.is_alive()
    return third.resolve(), answers


def test_a_pick_that_a_newer_pick_replaced_says_nothing(rig, tmp_path):
    third, answers = _second_pick_during_the_first_stop(rig, tmp_path, lambda: None)
    assert answers["first"]["superseded"] is True and not answers["first"]["message"], answers
    assert answers["second"]["message"] == rapp.ROOT_APPLIED and answers["second"]["path"] == str(third)
    assert rig.api.data_folder()["path"] == str(third)


def test_a_change_in_line_asks_again_whether_rocket_league_runs(rig, tmp_path):
    """Rocket League starts during the slow stop of the first change: the second one does not stop the engine."""
    third, answers = _second_pick_during_the_first_stop(rig, tmp_path, lambda: rig.rl.__setitem__(0, True))
    assert answers["second"]["message"] == rapp.ROOT_NOTICE and answers["second"]["waiting"] is True, answers
    assert _switched(rig), rig.sup.calls
    assert rig.api.data_folder()["path"] == str(rig.chosen)
    rig.rl[0], rig.sup.started = False, threading.Event()
    assert rig.api.restart_if_due() is True and rig.sup.started.wait(30)
    assert rig.api.data_folder()["path"] == str(third)


@pytest.mark.parametrize("broken", ["stop", "bind", "gone"])
def test_a_change_that_fails_never_says_now(rig, monkeypatch, broken):
    """The engine starts again in the folder that is still in use, and the page gets a failure."""
    def fail(*a, **k):
        raise OSError("no")

    if broken == "stop":
        rig.sup.stop = fail
    elif broken == "bind":
        monkeypatch.setattr(rig.api, "_rebind_root", fail)
    else:
        rig.sup.stop = lambda *a, **k: (rig.chosen / "config.yaml").unlink()
    answer = rig.api.choose_data_folder()
    assert (answer["ok"], answer["message"], answer["changed"], answer["data_change"]) == (False, "", False, 0), answer
    assert rig.sup.calls[-1] == ("start", "data folder", rig.default)
    assert rig.api.data_folder()["path"] == str(rig.default)


def test_a_folder_that_lost_its_settings_while_it_waited_keeps_waiting(rig):
    rig.rl[0] = True
    rig.api.choose_data_folder()
    (rig.chosen / "config.yaml").unlink()
    rig.rl[0] = False
    said = len(rig.sup.lines)
    assert [rig.api.restart_if_due() for _ in range(3)] == [False] * 3
    assert rig.sup.calls == [] and len(rig.sup.lines) == said + 1, rig.sup.lines
    (rig.chosen / "config.yaml").write_bytes(CFG)
    assert rig.api.restart_if_due() is True and _switched(rig), rig.sup.calls


def test_a_pick_whose_settings_cannot_be_restored_changes_nothing(rig, monkeypatch):
    from backpost import fsutil

    def refuse(src, dest):
        raise PermissionError(13, "Permission denied", str(dest))

    (rig.chosen / "config.yaml").replace(rig.chosen / "config.yaml.bak")
    monkeypatch.setattr(fsutil, "publish_copy", refuse)
    assert rig.api.choose_data_folder() == {"ok": False, "message": app_settings.NO_CONFIG}
    assert not frozen.settings_path().exists() and rig.sup.calls == []
    assert rig.api.data_folder()["path"] == str(rig.default)


@pytest.fixture
def two_journals(rig, tmp_path):
    """Both folders with an account and a database at this build's schema."""
    for folder in (rig.default, rig.chosen):
        (folder / "config.yaml").write_bytes(WITH_ACCOUNT)
        db.connect(folder / brand.DB_NAME, backup_dir=tmp_path / "bk").close()

    def stored(folder):
        con = journal.open_read(folder / brand.DB_NAME)
        try:
            return (journal.entry(con, journal.session_of(con))["mood"], [n["name"] for n in journal.names(con)])
        finally:
            con.close()

    rig.stored = stored
    return rig


EDITS = {
    "settings": lambda api, *n: api.save_settings({"journal_reminders": False}, *n),
    "shortcuts": lambda api, *n: api.apply_bindings({"toggle": "ctrl+shift+k"}, *n),
    "account": lambda api, *n: api.pick_account("Epic:other", *n),
    "journal": lambda api, *n: api.journal_save("mood", 5, *n),
    "new name": lambda api, *n: api.journal_add_name("Tea", *n),
    "name": lambda api, *n: api.journal_rename_name(1, "Tea", *n),
    "removed name": lambda api, *n: api.journal_remove_name(1, *n),
}


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
def test_an_edit_made_on_the_old_folder_is_refused_after_the_change(two_journals, edit):
    """The page has not heard of the change yet: its edit has no number, as at the app's start. The answer carries the
    new one, so the page reads the new folder."""
    rig = two_journals
    rig.api._roster_candidates = lambda cfg: [{"id": "Epic:other"}]
    rig.api.journal_add_name("Coffee")
    rig.api.choose_data_folder()
    rig.api.journal_add_name("Water", 1)
    answer = edit(rig.api)
    assert answer["ok"] is False and answer["data_change"] == 1, answer
    for folder, added in ((rig.default, "Coffee"), (rig.chosen, "Water")):
        assert rig.stored(folder) == (None, [*db.JOURNAL_START_NAMES, added])
    for folder in (rig.default, rig.chosen):
        assert (folder / "config.yaml").read_bytes() == WITH_ACCOUNT


def test_an_edit_with_the_new_number_lands_in_the_new_folder(two_journals):
    rig = two_journals
    rig.api.choose_data_folder()
    assert EDITS["journal"](rig.api, 1)["ok"] is True and EDITS["settings"](rig.api, 1)["ok"] is True
    assert rig.stored(rig.chosen)[0] == 5 and rig.stored(rig.default)[0] is None
    assert b"journal_reminders: false" in (rig.chosen / "config.yaml").read_bytes()
    assert (rig.default / "config.yaml").read_bytes() == WITH_ACCOUNT


def test_a_journal_edit_that_runs_during_the_change_stays_in_its_folder(two_journals, monkeypatch):
    """The folder changes between the choice of the database and the write."""
    rig, real, changed = two_journals, journal.open_write, []

    def open_write(path, *a, **k):
        if not changed:
            changed.append(1)
            rig.api._rebind_root(rig.chosen)
        return real(path, *a, **k)

    monkeypatch.setattr(journal, "open_write", open_write)
    answer = EDITS["journal"](rig.api)
    assert answer["ok"] is True and answer["entry"]["mood"] == 5, answer
    assert rig.stored(rig.default)[0] == 5 and rig.stored(rig.chosen)[0] is None


def test_no_journal_edit_goes_to_the_default_folder_while_the_start_is_held(two_journals):
    two_journals.api._root_problem = frozen.SETTINGS_PROBLEM  # as run() sets it
    assert EDITS["journal"](two_journals.api)["ok"] is False
    assert two_journals.stored(two_journals.default)[0] is None


def test_a_download_that_ends_after_the_change_leaves_no_message(rig, monkeypatch):
    """The download began in the old folder. It still blocks a second one, and the new folder's page shows nothing
    of it."""
    from backpost import epic, replay_fetch
    monkeypatch.setattr(epic, "account", lambda: None)
    monkeypatch.setattr(app_settings, "check_replay_source", lambda: SimpleNamespace(text="ok", level="ok"))
    replays, during = rig.default / "replays", []
    replays.mkdir()
    monkeypatch.setattr(app_settings, "_demos_folder", lambda cfg, documents: replays)
    rig.api._check_env = lambda: {"documents": rig.default}

    def fetch_now(self):
        if not during:
            rig.api._rebind_root(rig.chosen)
            during.append((rig.api.replays_status(), rig.api.replays_fetch_now(1)))
        return 3

    monkeypatch.setattr(replay_fetch.ReplayFetcher, "fetch_now", fetch_now)
    rig.api._fetch_state = {"running": True, "message": brand.DOWNLOAD_RUNNING}  # as replays_fetch_now sets it
    rig.api._fetch_now()
    status, second = during[0]
    assert status["fetching"] is True and status["fetch_message"] == "" and second is False
    after = rig.api.replays_status()
    assert after["fetching"] is False and after["fetch_message"] == ""
    rig.api._fetch_state = {"running": True, "message": brand.DOWNLOAD_RUNNING}
    rig.api._fetch_now()
    assert rig.api.replays_status()["fetch_message"], "a download of the new folder says how it ended"
    rig.api._rebind_root(rig.default)
    assert rig.api.replays_status()["fetch_message"] == "", "an ended one is about the folder that was left"


@pytest.fixture
def downloads(two_journals, monkeypatch):
    """Download now with a stand-in fetch: the (accounts, database) of each download that began, in `asked`."""
    from backpost import replay_fetch
    rig = two_journals
    (rig.chosen / "config.yaml").write_bytes(CFG)
    rig.asked = []

    class Fetcher(replay_fetch.ReplayFetcher):
        def __init__(self, cfg, folder, database, **k):
            rig.asked.append((list(cfg.player_ids), Path(database)))
            super().__init__(cfg, folder, database, **k)

        def fetch_now(self):
            return 0

    monkeypatch.setattr(replay_fetch, "ReplayFetcher", Fetcher)
    monkeypatch.setattr(app_settings, "_demos_folder", lambda cfg, documents: rig.default)
    rig.api._check_env = lambda: {"documents": rig.default}
    return rig


def _downloads_ended():
    for t in threading.enumerate():
        if t.name == "backpost-replay-fetch-now":
            t.join(30)
            assert not t.is_alive()


def test_a_download_stays_with_the_folder_it_was_asked_for(downloads):
    """The folder changes before the download's thread has read a path."""
    rig, go_on, real = downloads, threading.Event(), downloads.api._fetch_now

    def late(*a):
        assert go_on.wait(30)
        real(*a)

    rig.api._fetch_now = late
    assert rig.api.replays_fetch_now() is True
    rig.api._rebind_root(rig.chosen)
    go_on.set()
    _downloads_ended()
    assert rig.asked == [(["Epic:0123456789abcdef0123456789abcdef"], (rig.default / brand.DB_NAME).resolve())]


def test_a_download_asked_on_the_old_folders_page_is_refused_after_the_change(downloads):
    rig = downloads
    rig.api._rebind_root(rig.chosen)
    answer = rig.api.replays_fetch_now()
    _downloads_ended()
    assert rig.asked == [], "nothing is downloaded for a page that shows another folder"
    assert answer["ok"] is False and answer["data_change"] == 1, answer
    assert rig.api.replays_fetch_now(1) is True
    _downloads_ended()
    assert rig.asked == [([], (rig.chosen / brand.DB_NAME).resolve())]


def test_download_now_is_refused_during_a_held_start(downloads, monkeypatch):
    """While the chosen data folder is unavailable, Download now never touches the default folder and reports the
    held-start text."""
    from backpost import epic
    monkeypatch.setattr(epic, "account", lambda: None)
    monkeypatch.setattr(app_settings, "check_replay_source", lambda: SimpleNamespace(text="ok", level="ok"))
    rig = downloads
    held_text = frozen.missing_root_text(Path("X:/Backpost"))
    rig.api._root_problem = held_text
    answer = rig.api.replays_fetch_now()
    _downloads_ended()
    assert rig.asked == [], "Download now must not read or fetch into the default folder during a held start"
    assert answer == {"ok": False, "code": "folder", "message": held_text, "data_change": 0}, answer
    status = rig.api.replays_status()
    assert status["fetching"] is False and status["fetch_message"] == held_text, status
    rig.api._rebind_root(rig.chosen)
    assert rig.api.replays_fetch_now(1) is True
    _downloads_ended()
    assert rig.asked == [([], (rig.chosen / brand.DB_NAME).resolve())]


def test_the_new_number_comes_after_every_old_answer_is_gone(rig):
    """Looks at the answers at each step of the change, as a page call at that moment would."""
    api, seen = rig.api, []
    api._checks = {"replays": app_settings.Check("replays", "ok", "old")}
    api._fetch_state = {"running": True, "message": brand.DOWNLOAD_RUNNING}
    api._disk_at = 1.0
    api._replay_count_cache = api._latest_cache = ("old",)

    def look(frame, event, arg):
        if frame.f_code is not rapp.Api._rebind_root.__code__:
            return None
        old = [name for name, there in (
            ("folder", api._config.parent != rig.chosen), ("checks", api._checks), ("download", api._fetch_state["message"]),
            ("disk", api._disk_at), ("replay count", api._replay_count_cache), ("latest", api._latest_cache)) if there]
        seen.append((api._data_change, old))
        return look

    before = sys.gettrace()
    sys.settrace(look)
    try:
        api._rebind_root(rig.chosen)
    finally:
        sys.settrace(before)
    assert seen[0] == (0, ["folder", "checks", "download", "disk", "replay count", "latest"]) and seen[-1][0] == 1, seen
    assert [old for number, old in seen if number == 1 and old] == [], "an old answer under the new number"


def test_a_folder_change_runs_the_checks_again(rig):
    rig.api.choose_data_folder()
    assert rig.checks == [rig.chosen / "config.yaml"], "after the change, on the new folder"


def test_a_replay_count_read_during_the_change_does_not_count_for_the_new_folder(rig, monkeypatch):
    """The count is kept for a minute: a slow read of the old folder may end after the change, and keep its answer."""
    from backpost import app_settings
    counts = iter([7, 2])

    def scan_replays(folder, now=None, extra_folders=()):
        n = next(counts)
        if n == 7:
            rig.api._rebind_root(rig.chosen)
        return n, app_settings.Check("replays", "ok" if n else "empty", "")

    monkeypatch.setattr(app_settings, "scan_replays", scan_replays)
    monkeypatch.setattr(app_settings, "_demos_folder", lambda cfg, documents: rig.chosen)
    rig.api._check_env = lambda: {"documents": rig.chosen}
    assert rig.api._replay_folder_read()[0] == 7, "the answer to the old folder's page, which drops it"
    assert rig.api._replay_folder_read()[0] == 2


def test_the_switch_drops_the_old_folders_cached_answers(rig):
    rig.api._latest_cache = (("g1", 1), {"latest": None})
    rig.api._replay_count_cache = (0.0, 0, (3, None))
    rig.api.choose_data_folder()
    assert _switched(rig)
    assert rig.api._latest_cache is None and rig.api._replay_count_cache is None


def test_the_tray_says_open_latest_match():
    assert rapp.TRAY_OPEN_LATEST == "Open latest match"
    source = Path(rapp.__file__).read_text(encoding="utf-8")
    assert "Open latest report" not in source
