"""Tests of the settings store: durable config, rebind, watcher settings."""
from __future__ import annotations
import contextlib
import json
import os
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
import pytest
from backpost import app_settings, brand, config, frozen
from backpost import app as rapp, app_engine, frozen


# --- durable settings (was test_durable_settings.py) ---
# durable config.yaml and settings.json, the restore from
# .bak after a power cut, the unreadable settings.json error state, and an old config.yaml with the keys of the
# removed recording and clips still loads.
#
# Everything lives in tmp_path with LOCALAPPDATA patched; no real data root, no sleep. Seams named here, binding:
#   app_settings.save_text(path, text)      temp flushed + os.fsync before config.load(temp); .bak through a flushed
#                                           temp + os.replace; the last os.replace lands on config.yaml (Design 1)
#   app_settings.save_data_root(folder)     flushed temp + os.replace; a usable old file goes to settings.json.bak (2)
#   app_settings.cut_damaged(path) -> bool  (3)
#   app_settings.restore_config(path) -> str | None   RESTORE_LINE or None (4)
#   backpost.__main__._run                   prints RESTORE_LINE before its config.load (5)
#   frozen.settings_state() -> (state, root); frozen.configured_root(); frozen.settings_problem() -> str | None (6, 7)
#   app.run()                               settings_problem() non-None: Supervisor.start is never called and
#                                           supervisor.status() is config_error with the text as last_line, read when
#                                           webview.start is entered (7)
#   Api.choose_data_folder()                after a successful save_data_root in that state: supervisor.start() once,
#                                           with supervisor.cwd the chosen root (7)
RESTORE_LINE = "config: restored config.yaml from config.yaml.bak (the file was damaged)"
SETTINGS_LINE = "settings: restored settings.json from settings.json.bak"
PROBLEM = "Your data folder setting couldn't be read. Pick your data folder again in Settings."

# `overlay` marks the files apart (the live key has no effect any more)
GOOD = b'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\noverlay: false\n'
GOOD_NEW = b'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\noverlay: true\ntoast: false\n'
TYPO = b'player_ids: ["Epic:0123456789abcdef0123456789abcdef"\noverlay: [\n'
NULS = b"\x00" * 64
BAD_UTF8 = b'player_ids: ["Epic:\xff\xfe"]\n'
BAD_DATE = GOOD + b"note: 2026-02-30\n"  # YAML reads a date there, and no such day exists


def _need(module, name):
    assert hasattr(module, name), f"{module.__name__}.{name} is missing"
    return getattr(module, name)


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def _cfg_dir(tmp_path, data: bytes | None = GOOD, bak: bytes | None = None) -> Path:
    folder = tmp_path / "root"
    folder.mkdir()
    if data is not None:
        (folder / "config.yaml").write_bytes(data)
    if bak is not None:
        (folder / "config.yaml.bak").write_bytes(bak)
    return folder / "config.yaml"


def _record_io(mp, events):
    """Record os.fsync (with the size of the file behind the fd, so an unflushed temp shows as 0), os.replace
    (target name, source size) and config.load (file name); all three still run."""
    real_fsync, real_replace, real_load = os.fsync, os.replace, config.load

    def fsync(fd):
        events.append(("fsync", os.fstat(fd).st_size))
        return real_fsync(fd)

    def replace(src, dst, **kw):
        events.append(("replace", Path(dst).name, Path(src).stat().st_size))
        return real_replace(src, dst, **kw)

    def load(path="config.yaml"):
        events.append(("load", Path(path).name))
        return real_load(path)

    mp.setattr(os, "fsync", fsync)
    mp.setattr(os, "replace", replace)
    mp.setattr(config, "load", load)


def _replace_index(events, name: str) -> int:
    hits = [i for i, e in enumerate(events) if e[0] == "replace" and e[1] == name]
    assert hits, (f"no os.replace onto {name}", events)
    return hits[-1]


def _assert_fsynced_before_replace(events, name: str, size: int) -> int:
    at = _replace_index(events, name)
    assert events[at][2] == size, (f"the file renamed onto {name} has the wrong size", events)
    assert ("fsync", size) in events[:at], (f"no flushed os.fsync of the temp before os.replace onto {name}",
                                            events)
    return at


@pytest.fixture(autouse=True)
def _scratch_documents(tmp_path, monkeypatch):
    """The account list reads the newest replay of the automatic folder: never one of this PC's own replays."""
    from backpost import paths
    monkeypatch.setattr(paths, "documents_dir", lambda: tmp_path / "no-documents")


@pytest.fixture
def local(tmp_path, monkeypatch):
    """%LOCALAPPDATA% under tmp_path; returns the Backpost state folder (settings.json lives here)."""
    base = tmp_path / "local"
    (base / brand.STATE_FOLDER).mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(base))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.delenv("BACKPOST_DATA_ROOT", raising=False)
    assert frozen.settings_path() == base / brand.STATE_FOLDER / "settings.json"
    return base / brand.STATE_FOLDER


def _root(tmp_path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    (folder / "config.yaml").write_bytes(GOOD)
    return folder


def _settings_bytes(root: Path) -> bytes:
    return json.dumps({"data_root": str(root)}).encode("utf-8")


# ---------------------------------------------------------------- Design 1: save_text
def test_save_text_fsyncs_the_temp_before_the_load_and_the_replace(tmp_path, monkeypatch):
    path = _cfg_dir(tmp_path)
    assert len(GOOD) != len(GOOD_NEW)
    events = []
    with monkeypatch.context() as mp:
        _record_io(mp, events)
        assert app_settings.save_text(path, GOOD_NEW.decode("utf-8")) is None
    final = _assert_fsynced_before_replace(events, "config.yaml", len(GOOD_NEW))
    assert final == max(i for i, e in enumerate(events) if e[0] == "replace"), ("config.yaml is renamed last", events)
    temp_loads = [i for i, e in enumerate(events) if e[0] == "load" and e[1] not in ("config.yaml", "config.yaml.bak")]
    assert temp_loads and temp_loads[0] < final, ("the temp is validated before the rename", events)
    assert ("fsync", len(GOOD_NEW)) in events[:temp_loads[0]], ("Design 1: fsync the temp before config.load", events)
    bak = _assert_fsynced_before_replace(events, "config.yaml.bak", len(GOOD))
    assert temp_loads[0] < bak < final, ("order: config.load(temp), .bak, replace", events)
    assert path.read_bytes() == GOOD_NEW
    assert (path.parent / "config.yaml.bak").read_bytes() == GOOD, "the .bak holds the old bytes"
    assert _names(path.parent) == ["config.yaml", "config.yaml.bak"], "no temp file left"


@pytest.mark.parametrize("data", [b"", NULS, BAD_UTF8, None], ids=["empty", "nul-filled", "bad-utf8", "missing"])
def test_save_text_is_refused_while_the_backup_holds_the_only_settings(tmp_path, data):
    """The .bak is the only good copy then: this save would hide the damage and the next one would replace the .bak."""
    path = _cfg_dir(tmp_path, data, bak=GOOD)
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    said = app_settings.save_text(path, GOOD_NEW.decode("utf-8"))
    assert said == "Couldn't save your settings: their backup couldn't be restored. Try again."
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == before


def test_save_text_keeps_damaged_bytes_apart_from_the_backup(tmp_path):
    """With no backup that loads there is nothing to restore: the save works, and neither old file is lost."""
    path = _cfg_dir(tmp_path, BAD_UTF8, bak=TYPO)
    assert app_settings.save_text(path, GOOD_NEW.decode("utf-8")) is None
    assert path.read_bytes() == GOOD_NEW
    assert (path.parent / "config.yaml.bak").read_bytes() == TYPO
    assert (path.parent / "config.yaml.damaged").read_bytes() == BAD_UTF8


def test_save_text_keeps_the_backup_when_the_old_file_cannot_be_read(tmp_path, monkeypatch):
    """Another program holds the file for a moment: bytes nobody could check never become the .bak."""
    path = _cfg_dir(tmp_path, b"", bak=GOOD)
    real = Path.read_bytes

    def read_bytes(self):
        if self.name == "config.yaml":
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_bytes", read_bytes)
        error = app_settings.save_text(path, GOOD_NEW.decode("utf-8"))
    assert error == "Couldn't save your settings: Windows refused access."
    assert path.read_bytes() == b"" and (path.parent / "config.yaml.bak").read_bytes() == GOOD


EDITS = {  # name: (the call, a text the saved file holds after it)
    "account-taken": (lambda api: api._take_signed_in(restart=False), "0123456789abcdef"),  # the stored account wins
    "account-picked": (lambda api: api.pick_account("Epic:other"), "Epic:other"),
    "form": (lambda api: api.save_settings({"journal_reminders": False}), "journal_reminders: false"),
    "display-scale": (lambda api: api._save_display_scale(150), "display_scale: 150"),
    "shortcuts": (lambda api: api.apply_bindings({"toggle": "ctrl+shift+k"}), "ctrl+shift+k"),
}


@pytest.mark.parametrize("edit, saved", EDITS.values(), ids=EDITS)
def test_edits_of_a_damaged_file_never_lose_the_settings(tmp_path, local, monkeypatch, edit, saved):
    """config.yaml is emptied while the app runs. While the restore fails, two edits in a row change nothing; once it
    works, the edit lands on the restored settings."""
    from backpost import epic, fsutil
    monkeypatch.setattr(epic, "account", lambda: {"account_id": "other", "display_name": "Player One"})
    path = _cfg_dir(tmp_path, b"", bak=GOOD)
    lines = []
    sup = SimpleNamespace(_log=lines.append, is_off=lambda: False, stop=lambda *a, **k: None,
                          start=lambda *a, **k: None, status=lambda: app_engine.Status(state="watching"))
    api = rapp.Api(sup, path.parent / "reports", path, match_live=lambda: False)
    api.run_checks = api.restart_watching = lambda *a, **k: None
    api._roster_candidates = lambda cfg: [{"id": "Epic:other"}]

    def refuse(src, dest):
        raise PermissionError(13, "Permission denied", str(dest))

    with monkeypatch.context() as mp:
        mp.setattr(fsutil, "publish_copy", refuse)
        edit(api)
        edit(api)
    assert path.read_bytes() == b"" and (path.parent / "config.yaml.bak").read_bytes() == GOOD
    edit(api)
    assert saved in path.read_text(encoding="utf-8")
    assert config.load(path).overlay is False, "the setting the edit did not touch is back"
    assert (path.parent / "config.yaml.bak").read_bytes() == GOOD
    assert lines.count(RESTORE_LINE) == 1, lines


def _emptied_with_other_sign_in(tmp_path, monkeypatch, bak: bytes):
    """config.yaml is emptied while the app runs, and the Epic sign-in is another account than the one in the .bak."""
    from backpost import epic
    monkeypatch.setattr(epic, "account", lambda: {"account_id": "other", "display_name": "Player One"})
    path = _cfg_dir(tmp_path, b"", bak=bak)
    sup = SimpleNamespace(_log=lambda line: None, is_off=lambda: False)
    api = rapp.Api(sup, path.parent / "reports", path, match_live=lambda: False)
    api.run_checks = api.restart_watching = lambda *a, **k: None
    return api, path


def test_setup_offers_no_other_account_when_the_backup_holds_one(tmp_path, local, monkeypatch):
    """The empty file reads as "no account". Setup's first answer already goes by the restored one; while the restore
    fails it offers nobody."""
    from backpost import fsutil
    api, _path = _emptied_with_other_sign_in(tmp_path, monkeypatch, GOOD)

    def refuse(src, dest):
        raise PermissionError(13, "Permission denied", str(dest))

    with monkeypatch.context() as mp:
        mp.setattr(fsutil, "publish_copy", refuse)
        waiting = api.roster()
    first = api.roster()
    assert (first["ok"], first["needs_account"]) == (True, False), first
    assert [p["id"] for p in first["saved"]] == ["Epic:0123456789abcdef0123456789abcdef"], first
    assert (waiting["ok"], waiting["players"], waiting["needs_account"]) == (False, [], False), waiting


def test_a_pick_goes_by_the_replay_folder_of_the_restored_settings(tmp_path, local, monkeypatch):
    """A player whose only replay is in the default folder is no player of the folder the settings name."""
    from backpost import roster
    chosen = tmp_path / "replays"
    api, path = _emptied_with_other_sign_in(tmp_path, monkeypatch, GOOD + f"demos_dir: '{chosen}'\n".encode("utf-8"))
    monkeypatch.setattr(roster, "replay_players", lambda folder, load_info=None: [] if Path(folder) == chosen else [
        {"id": "Epic:default", "name": "Player Two", "platform": "Epic", "source": "replay"}])
    assert api.pick_account("Epic:default")["ok"] is False
    assert config.load(path).player_ids == ["Epic:0123456789abcdef0123456789abcdef"]


@pytest.mark.parametrize("edit, said", [
    (lambda api: api.save_settings({"journal_reminders": True}), lambda r: r["message"]),
    (lambda api: api.apply_bindings({"toggle": "ctrl+shift+f8"}), lambda r: r["slots"]["toggle"]["reason"]),
], ids=["form", "shortcuts"])
def test_an_edit_equal_to_a_default_is_no_success_while_the_restore_fails(tmp_path, local, monkeypatch, edit, said):
    """The damaged file reads as the defaults. An edit that equals one has nothing to write, but the player's stored
    value is another one, still in the .bak."""
    from backpost import fsutil
    path = _cfg_dir(tmp_path, b"", bak=GOOD + b"journal_reminders: false\noverlay_hotkey_toggle: ctrl+shift+k\n")

    def refuse(src, dest):
        raise PermissionError(13, "Permission denied", str(dest))

    monkeypatch.setattr(fsutil, "publish_copy", refuse)
    api = rapp.Api(SimpleNamespace(_log=lambda line: None), path.parent / "reports", path)
    reply = edit(api)
    assert reply["ok"] is False and said(reply) == app_settings.RESTORE_WAITS, reply


def test_save_text_refused_text_leaves_config_and_bak_as_they_were(tmp_path):
    older = b'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\n'
    path = _cfg_dir(tmp_path, GOOD, bak=older)
    message = app_settings.save_text(path, TYPO.decode("utf-8"))
    assert isinstance(message, str) and message
    assert path.read_bytes() == GOOD
    assert (path.parent / "config.yaml.bak").read_bytes() == older
    assert _names(path.parent) == ["config.yaml", "config.yaml.bak"]


# ---------------------------------------------------------------- Design 3: cut_damaged
@pytest.mark.parametrize("data, expected", [
    (b"", True), (NULS, True), (GOOD + b"\x00", True), (BAD_UTF8, True),
    (GOOD, False), (TYPO, False), (None, False),
], ids=["empty", "nul-filled", "one-nul", "bad-utf8", "valid", "yaml-typo", "missing"])
def test_cut_damaged(tmp_path, data, expected):
    cut_damaged = _need(app_settings, "cut_damaged")
    path = _cfg_dir(tmp_path, data)
    assert cut_damaged(path) is expected
    assert cut_damaged(str(path)) is expected
    assert _names(path.parent) == ([] if data is None else ["config.yaml"]), "cut_damaged changes nothing"


# ---------------------------------------------------------------- Design 4: restore_config
@pytest.mark.parametrize("damaged", [NULS, b"", BAD_UTF8], ids=["nul-filled", "empty", "bad-utf8"])
def test_restore_config_restores_a_cut_damaged_file(tmp_path, damaged):
    restore_config = _need(app_settings, "restore_config")
    path = _cfg_dir(tmp_path, damaged, bak=GOOD)
    (path.parent / "config.yaml.damaged").write_bytes(b"an older damaged copy")
    assert restore_config(path) == RESTORE_LINE
    assert path.read_bytes() == GOOD
    assert config.load(path).overlay is False
    assert (path.parent / "config.yaml.damaged").read_bytes() == damaged, "the damaged bytes are kept, newest wins"
    assert (path.parent / "config.yaml.bak").read_bytes() == GOOD
    assert _names(path.parent) == ["config.yaml", "config.yaml.bak", "config.yaml.damaged"]
    assert restore_config(path) is None, "a healthy file is never restored"


def test_restore_config_restores_a_missing_file(tmp_path):
    restore_config = _need(app_settings, "restore_config")
    path = _cfg_dir(tmp_path, None, bak=GOOD)
    assert restore_config(path) == RESTORE_LINE
    assert path.read_bytes() == GOOD
    assert _names(path.parent) == ["config.yaml", "config.yaml.bak"]


@pytest.mark.parametrize("data, bak", [
    # a file with no player_ids loads now (no account yet), so the refused .bak and the bad value are a bad
    # overlay switch (was live, which has no effect now)
    (NULS, TYPO), (NULS, NULS), (NULS, b"overlay: maybe\n"), (NULS, BAD_DATE), (NULS, None), (None, None), (None, TYPO),
    (TYPO, GOOD), (b"overlay: maybe\n", GOOD), (GOOD_NEW, GOOD),
], ids=["nul+typo-bak", "nul+nul-bak", "nul+refused-bak", "nul+bad-date-bak", "nul+no-bak", "missing+no-bak",
        "missing+typo-bak", "typo+good-bak", "bad-value+good-bak", "valid+good-bak"])
def test_restore_config_changes_nothing_otherwise(tmp_path, data, bak):
    restore_config = _need(app_settings, "restore_config")
    path = _cfg_dir(tmp_path, data, bak=bak)
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    assert restore_config(path) is None
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == before


def test_restore_config_keeps_the_damaged_file_when_the_publish_fails(tmp_path, monkeypatch):
    """Fix round: the damaged file is copied to .damaged (first fsutil.publish_copy), then the .bak is published
    over config.yaml (second call). When that second call fails, config.yaml still holds the damaged bytes."""
    from backpost import fsutil
    restore_config = _need(app_settings, "restore_config")
    path = _cfg_dir(tmp_path, NULS, bak=GOOD)
    real, calls = fsutil.publish_copy, []

    def publish_copy(src, dest):
        calls.append((Path(src).name, Path(dest).name))
        if len(calls) >= 2:
            raise PermissionError(13, "Access is denied", str(dest))
        return real(src, dest)

    monkeypatch.setattr(fsutil, "publish_copy", publish_copy)
    assert restore_config(path) is None  # and it did not raise
    assert calls[-1] == ("config.yaml.bak", "config.yaml") and len(calls) == 2, calls
    assert path.read_bytes() == NULS, "a failed restore must leave config.yaml where it was"
    assert (path.parent / "config.yaml.bak").read_bytes() == GOOD
    assert set(_names(path.parent)) <= {"config.yaml", "config.yaml.bak", "config.yaml.damaged"}, _names(path.parent)
    monkeypatch.setattr(fsutil, "publish_copy", real)
    assert restore_config(path) == RESTORE_LINE and path.read_bytes() == GOOD, "the next start restores it"


# ---------------------------------------------------------------- Design 5: engine start
def _engine_folder(tmp_path, monkeypatch) -> bytes:
    """The engine's working folder; returns the config bytes."""
    (tmp_path / "demos").mkdir()
    text = ('player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\nplaylists: [11, 13]\n'
            f'demos_dir: "{(tmp_path / "demos").as_posix()}"\n'
            f'backup_dir: "{(tmp_path / "OneDrive" / "BackpostBackup").as_posix()}"\n')
    monkeypatch.chdir(tmp_path)
    return text.encode("utf-8")


def _spy_engine(monkeypatch) -> list:
    from backpost import backfill, db, watcher
    events = []
    monkeypatch.setattr(db, "quick_check", lambda *a, **k: events.append("check"))
    monkeypatch.setattr(watcher, "run", lambda *a, **k: events.append("watch"))
    monkeypatch.setattr(backfill, "run", lambda *a, **k: events.append("backfill"))
    return events


def test_run_restores_a_damaged_config_and_goes_on(tmp_path, monkeypatch, capsys):
    import backpost.__main__ as cli
    good = _engine_folder(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_bytes(NULS)
    (tmp_path / "config.yaml.bak").write_bytes(good)
    events = _spy_engine(monkeypatch)
    capsys.readouterr()
    code = cli._run(SimpleNamespace(backfill=False, supervised=True))
    lines = capsys.readouterr().out.splitlines()
    assert lines.count(RESTORE_LINE) == 1, lines
    assert code == 0 and events == ["check", "watch"], (code, events, lines)
    assert (tmp_path / "config.yaml").read_bytes() == good
    assert (tmp_path / "config.yaml.damaged").read_bytes() == NULS


@pytest.mark.parametrize("data", [b"", None], ids=["empty", "missing"])
def test_run_copies_nothing_while_the_restore_fails(tmp_path, monkeypatch, data):
    """The engine then runs on the defaults, and they may turn on the backup that the player turned off."""
    import backpost.__main__ as cli
    from backpost import fsutil, watcher
    good = _engine_folder(tmp_path, monkeypatch)
    if data is not None:
        (tmp_path / "config.yaml").write_bytes(data)
    (tmp_path / "config.yaml.bak").write_bytes(good + b"backup: false\n")

    def refuse(src, dest):
        raise PermissionError(13, "Permission denied", str(dest))

    _spy_engine(monkeypatch)
    backups = []
    monkeypatch.setattr(watcher, "run", lambda cfg, *a, **k: backups.append(cfg.backup))
    monkeypatch.setattr(cli, "demos_dir", lambda cfg: tmp_path / "demos", raising=False)
    monkeypatch.setattr(fsutil, "publish_copy", refuse)
    assert cli._run(SimpleNamespace(backfill=False, supervised=True)) == 0
    assert backups == [False]


def test_run_never_restores_a_hand_edit(tmp_path, monkeypatch, capsys):
    import backpost.__main__ as cli
    good = _engine_folder(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_bytes(TYPO)
    (tmp_path / "config.yaml.bak").write_bytes(good)
    events = _spy_engine(monkeypatch)
    assert cli._run(SimpleNamespace(backfill=False, supervised=True)) == 2
    assert RESTORE_LINE not in capsys.readouterr().out
    assert events == [] and (tmp_path / "config.yaml").read_bytes() == TYPO
    assert not (tmp_path / "config.yaml.damaged").exists()


# ---------------------------------------------------------------- Design 6: settings.json state
def test_settings_state(tmp_path, local):
    settings_state = _need(frozen, "settings_state")
    settings = local / "settings.json"
    assert settings_state() == ("missing", None)
    chosen = _root(tmp_path, "chosen")
    settings.write_bytes(_settings_bytes(chosen))
    state, root = settings_state()
    assert state == "ok" and isinstance(root, Path) and root.resolve() == chosen.resolve()
    for no_root in (b"{}", json.dumps({"data_root": str(tmp_path / "gone")}).encode("utf-8"),
                    b'{"data_root": "  "}', b'{"data_root": 7}'):
        settings.write_bytes(no_root)
        assert settings_state() == ("ok", None), no_root
    for unreadable in (NULS, b"", b"[1, 2]", b"{not json", b'"text"', b"\xff\xfe{}"):
        settings.write_bytes(unreadable)
        assert settings_state() == ("unreadable", None), unreadable
        assert settings.read_bytes() == unreadable, "settings_state changes nothing"
    assert _names(local) == ["settings.json"]


def test_configured_root_restores_settings_from_a_good_bak(tmp_path, local, capsys):
    _need(frozen, "settings_state")
    chosen = _root(tmp_path, "chosen")
    settings, bak = local / "settings.json", local / "settings.json.bak"
    settings.write_bytes(NULS)
    bak.write_bytes(_settings_bytes(chosen))
    capsys.readouterr()
    root = frozen.configured_root()
    assert root is not None and Path(root).resolve() == chosen.resolve()
    assert Path(json.loads(settings.read_text(encoding="utf-8"))["data_root"]).resolve() == chosen.resolve()
    assert bak.read_bytes() == _settings_bytes(chosen)
    assert frozen.settings_state()[0] == "ok"
    assert Path(frozen.configured_root()).resolve() == chosen.resolve()
    assert Path(frozen.real_data_root(tmp_path / "repo")).resolve() == chosen.resolve()
    assert capsys.readouterr().out.splitlines().count(SETTINGS_LINE) == 1, "the restore line is printed once"
    assert _need(frozen, "settings_problem")() is None
    assert _names(local) == ["settings.json", "settings.json.bak"], "no temp file left"


def test_readonly_root_names_a_good_bak_and_writes_nothing(tmp_path, local, capsys):
    """The replica checks read the data root this way (tools/replica.py): the root a restore would give, no restore."""
    chosen = _root(tmp_path, "chosen")
    (local / "settings.json").write_bytes(_settings_bytes(chosen)[:-1])  # cut short by a power cut
    (local / "settings.json.bak").write_bytes(_settings_bytes(chosen))
    before = {p.name: p.read_bytes() for p in local.iterdir()}
    capsys.readouterr()
    assert Path(frozen.configured_root_readonly()).resolve() == chosen.resolve()
    assert Path(frozen.real_data_root_readonly(tmp_path / "repo")).resolve() == chosen.resolve()
    assert {p.name: p.read_bytes() for p in local.iterdir()} == before, "settings.json stays unreadable"
    assert capsys.readouterr().out == "", "no restore line"


def test_settings_problem_restores_first(tmp_path, local):
    """Design 7: "unreadable after the restore attempt of Design 6": the question itself tries the .bak."""
    settings_problem = _need(frozen, "settings_problem")
    chosen = _root(tmp_path, "chosen")
    (local / "settings.json").write_bytes(b"[1, 2]")
    (local / "settings.json.bak").write_bytes(_settings_bytes(chosen))
    assert settings_problem() is None
    assert frozen.settings_state()[0] == "ok"
    assert Path(frozen.configured_root()).resolve() == chosen.resolve()


@pytest.mark.parametrize("bak", [None, NULS, b"[1, 2]", b"{}", "gone-root"],
                         ids=["no-bak", "nul-bak", "list-bak", "no-root-bak", "invalid-root-bak"])
def test_unreadable_settings_without_a_usable_bak_is_a_problem(tmp_path, local, capsys, bak):
    settings_problem = _need(frozen, "settings_problem")
    settings = local / "settings.json"
    settings.write_bytes(NULS)
    if bak == "gone-root":
        bak = json.dumps({"data_root": str(tmp_path / "gone")}).encode("utf-8")
    if bak is not None:
        (local / "settings.json.bak").write_bytes(bak)
    before = {p.name: p.read_bytes() for p in local.iterdir()}
    capsys.readouterr()
    assert frozen.configured_root_readonly() is None
    assert frozen.real_data_root_readonly(tmp_path / "repo") == frozen.default_root(tmp_path / "repo")
    assert frozen.configured_root() is None
    assert settings_problem() == PROBLEM
    assert SETTINGS_LINE not in capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in local.iterdir()} == before, "nothing is written without a usable .bak"


# ---------------------------------------------------------------- Design 2: save_data_root
def test_save_data_root_is_flushed_and_keeps_the_previous_good_file(tmp_path, local, monkeypatch):
    first, second = _root(tmp_path, "first"), _root(tmp_path, "second-root-with-a-longer-name")
    settings, bak = local / "settings.json", local / "settings.json.bak"
    events = []
    with monkeypatch.context() as mp:
        _record_io(mp, events)
        assert app_settings.save_data_root(first) is None
    previous = settings.read_bytes()
    _assert_fsynced_before_replace(events, "settings.json", len(previous))
    assert _names(local) == ["settings.json"], "a first save has no previous file to keep"

    events.clear()
    with monkeypatch.context() as mp:
        _record_io(mp, events)
        assert app_settings.save_data_root(second) is None
    assert bak.read_bytes() == previous, "Design 2: the .bak holds the previous good settings.json"
    saved = settings.read_bytes()
    assert Path(json.loads(saved.decode("utf-8"))["data_root"]).resolve() == second.resolve()
    assert len(saved) != len(previous)
    final = _assert_fsynced_before_replace(events, "settings.json", len(saved))
    assert _assert_fsynced_before_replace(events, "settings.json.bak", len(previous)) < final, events
    assert _names(local) == ["settings.json", "settings.json.bak"], "no temp file left"
    assert Path(frozen.configured_root()).resolve() == second.resolve()


@pytest.mark.parametrize("unusable", [NULS, b"", b"[1, 2]", b"{not json"], ids=["nul", "empty", "list", "not-json"])
def test_save_data_root_never_copies_an_unusable_file_over_the_bak(tmp_path, local, unusable):
    first, second = _root(tmp_path, "first"), _root(tmp_path, "second")
    settings, bak = local / "settings.json", local / "settings.json.bak"
    settings.write_bytes(unusable)
    bak.write_bytes(_settings_bytes(first))
    assert app_settings.save_data_root(second) is None
    assert bak.read_bytes() == _settings_bytes(first), "Design 2: only a usable settings.json becomes the .bak"
    assert Path(json.loads(settings.read_text(encoding="utf-8"))["data_root"]).resolve() == second.resolve()
    assert _names(local) == ["settings.json", "settings.json.bak"]


# ---------------------------------------------------------------- Design 7: app start
def _app_start(tmp_path, monkeypatch, frozen_build: bool, during=None, real_default: bool = False, rebinds=False,
               api=None):
    """backpost.app.run() with fake window, tray, Api and Updater objects and
    the real Supervisor, whose runner (the thread that launches the engine) only records the folder it would run
    in. settings.json decides the folder, as in the app; the default folder is tmp_path/default-root, or with
    `real_default` the one of the build: the state folder's data (frozen) or the checkout (dev, tmp_path/checkout).
    `during(supervisor, starts)` runs while the window is up (inside webview.start). `api` takes the place of the
    fake Api. Returns (engine runs, the Status read when webview.start is entered)."""
    from backpost import app as rapp, app_engine, app_log, live, playback
    starts, made, seen = [], [], {}
    root = tmp_path / "default-root"

    class Sup(app_engine.Supervisor):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

        def _run(self, gen):  # the engine runner: recorded, never launched
            starts.append(Path(self.cwd))

    class Event:
        def __iadd__(self, fn):
            return self

    wv = types.ModuleType("webview")
    wv.settings = {}
    wv.create_window = lambda *a, **k: SimpleNamespace(events=SimpleNamespace(closing=Event(), shown=Event()))

    before = threading.enumerate()

    def start(*a, **k):
        _join_new_threads(before)
        seen["status"] = made[-1].status()
        if during is not None:
            during(made[-1], starts)

    wv.start = start

    class FakeApp:
        def __init__(self, *a, **k):
            self.quitting = threading.Event()
            self.icon = SimpleNamespace(stop=lambda: None)

        def on_closing(self, *a):
            pass

        on_shown = show = watch_tooltip = on_closing

        def build_icon(self):
            return SimpleNamespace(run_detached=lambda: None)

    class FakeApi:
        _config_lock, _root_problem, _still_held = threading.Lock(), None, rapp.Api._still_held

        def __init__(self, supervisor, reports, config_path):
            self._sup, self._config = supervisor, config_path

        def run_checks(self):
            pass

        def _rebind_root(self, root):  # the released hold rebinds Api to the engine's root
            self._config, self._root_problem = Path(root) / "config.yaml", None
            seen.setdefault("rebinds", []).append(Path(root))

    class FakeUpdater:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "webview", wv)
        mp.setitem(sys.modules, "pystray", types.ModuleType("pystray"))
        mp.setattr(rapp, "_inst_dir", lambda: tmp_path / "inst")
        mp.setattr(rapp, "acquire_or_signal", lambda *a, **k: "acquired")
        mp.setattr(rapp, "_set_app_id", lambda: None)
        mp.setattr(rapp, "Api", api or FakeApi)
        mp.setattr(rapp, "_App", FakeApp)
        mp.setattr(rapp, "Updater", FakeUpdater)
        mp.setattr(rapp.frozen, "is_frozen", lambda: frozen_build)
        mp.setattr(rapp, "REPO", tmp_path / "checkout")
        mp.setattr(app_log, "REPO", tmp_path / "checkout")
        if not real_default:
            mp.setattr(rapp.frozen, "default_root", lambda *a, **k: root)
        for path in (frozen.settings_path(), frozen.default_root(rapp.REPO)):
            assert path.resolve().is_relative_to(tmp_path.resolve()), ("a start on the real folders", path)
        mp.setattr(rapp.frozen, "engine_command", lambda *a, **k: ["engine"])
        mp.setattr(app_engine, "Supervisor", Sup)
        mp.setattr(playback, "active", lambda *a, **k: True)  # logs under the tmp root
        mp.setattr(live, "coach_version", lambda *a, **k: "0.0.0")
        mp.delenv("BACKPOST_REPLICA", raising=False)
        mp.delenv("BACKPOST_UPDATE_FEED", raising=False)
        assert rapp.run() == 0
        _join_new_threads(before)
    assert len(made) == 1 and "status" in seen, (made, seen)
    if rebinds:  # the roots the released hold rebound Api to
        return seen.get("rebinds", [])
    return starts, seen["status"]


@pytest.mark.parametrize("frozen_build", [True, False], ids=["frozen", "dev"])
def test_app_start_refuses_the_engine_on_an_unreadable_settings_file(tmp_path, local, monkeypatch, frozen_build):
    (local / "settings.json").write_bytes(NULS)
    starts, status = _app_start(tmp_path, monkeypatch, frozen_build)
    assert starts == [], "Design 7: the engine started on the default root with an unreadable settings.json"
    assert (status.state, status.last_line) == ("config_error", PROBLEM), status
    assert (local / "settings.json").read_bytes() == NULS


@pytest.mark.parametrize("frozen_build", [True, False], ids=["frozen", "dev"])
def test_app_start_runs_the_engine_without_a_settings_problem(tmp_path, local, monkeypatch, frozen_build):
    starts, status = _app_start(tmp_path, monkeypatch, frozen_build)  # no settings.json: a new install
    assert len(starts) == 1 and status.state != "config_error", (starts, status)


def test_app_start_hold_outlives_later_starts_and_releases_on_the_repaired_root(tmp_path, local, monkeypatch):
    """Fix round: run() hands hold_config_error a `still` callable. While settings.json stays unreadable a later
    Supervisor.start() (Retry, Restart watching, the tray) runs no engine; once settings.json names a valid root
    the next start() runs it in that root, never in the default one."""
    (local / "settings.json").write_bytes(NULS)
    chosen = _root(tmp_path, "chosen")
    seen = {}

    def during(sup, starts):
        before = threading.enumerate()
        sup.start()
        _join_new_threads(before)
        seen["held"] = (list(starts), sup.status())
        (local / "settings.json").write_bytes(_settings_bytes(chosen))
        sup.start()
        _join_new_threads(before)
        seen["released"] = list(starts)

    rebinds = _app_start(tmp_path, monkeypatch, True, during=during, rebinds=True)
    assert [p.resolve() for p in rebinds] == [chosen.resolve()], ("Api follows the released engine", rebinds)
    held_starts, held_status = seen["held"]
    assert held_starts == [], "a start() after the held app start ran the engine with an unreadable settings.json"
    assert (held_status.state, held_status.last_line) == ("config_error", PROBLEM), held_status
    assert [p.resolve() for p in seen["released"]] == [chosen.resolve()], seen["released"]


# ---------------------------------------------------------------- a data folder that is not there is a problem
def test_settings_naming_a_missing_folder_is_a_settings_problem(tmp_path, local):
    gone = tmp_path / "drive-e" / "Backpost"
    (local / "settings.json").write_bytes(_settings_bytes(gone))
    text = frozen.settings_problem()
    assert text == frozen.ROOT_NOT_FOUND.format(path=gone), text
    assert str(gone) in text and "data folder" in text  # the page's data-folder bar matches /data folder/
    assert frozen.missing_root() == gone and frozen.configured_root() is None
    gone.mkdir(parents=True)  # there, but without config.yaml
    assert frozen.settings_problem() == frozen.ROOT_NO_CONFIG.format(path=gone)
    (gone / "config.yaml").write_bytes(GOOD)  # the drive is back
    assert frozen.settings_problem() is None and frozen.missing_root() is None
    (local / "settings.json").unlink()  # a clean PC: no problem, no missing root
    assert frozen.settings_problem() is None and frozen.missing_root() is None
    (local / "settings.json").write_bytes(b"{}")  # names no folder
    assert frozen.settings_problem() is None and frozen.missing_root() is None


def test_a_named_folder_with_only_a_good_backup_is_no_settings_problem(tmp_path, local):
    """config.yaml is gone (a power cut, a sync tool) and config.yaml.bak loads: the folder is the data root. The
    questions change no file: the start restores it."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "config.yaml.bak").write_bytes(GOOD)
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    assert frozen.settings_problem() is None and frozen.missing_root() is None
    assert frozen.configured_root() == chosen == frozen.configured_root_readonly() == frozen.data_root()
    assert _names(chosen) == ["config.yaml.bak"]


@pytest.mark.parametrize("bak", [b"", NULS, b"player_ids: [\n", b"overlay: maybe\n"], ids=["empty", "nuls", "typo", "bad value"])
def test_a_named_folder_whose_backup_does_not_load_stays_a_settings_problem(tmp_path, local, capsys, bak):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "config.yaml.bak").write_bytes(bak)
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    assert frozen.settings_problem() == frozen.ROOT_NO_CONFIG.format(path=chosen)
    assert frozen.missing_root() == chosen and frozen.configured_root() is None
    assert app_settings.save_data_root(chosen) == app_settings.NO_CONFIG
    assert _names(chosen) == ["config.yaml.bak"] and (chosen / "config.yaml.bak").read_bytes() == bak
    assert _names(local) == ["settings.json"] and (local / "settings.json").read_bytes() == _settings_bytes(chosen)
    assert capsys.readouterr().out == "", "asked at each start and each page read: no line"


def test_a_named_folder_whose_backup_cannot_be_read_stays_a_settings_problem(tmp_path, local, monkeypatch, capsys):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "config.yaml.bak").write_bytes(GOOD)
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    real = Path.read_bytes

    def denied(path):
        if path.name == "config.yaml.bak":
            raise PermissionError(13, "denied")
        return real(path)

    monkeypatch.setattr(Path, "read_bytes", denied)
    monkeypatch.setattr(config, "_read_bytes", lambda path: denied(Path(path)))
    assert frozen.settings_problem() == frozen.ROOT_NO_CONFIG.format(path=chosen)
    assert capsys.readouterr().out == "", "no line for a file that another program holds"


def test_the_question_about_a_backup_leaves_the_retired_keys_for_the_load(tmp_path, local, monkeypatch, capsys):
    """Each retired or unknown key is named once per process. A look at config.yaml.bak names none and uses none up."""
    monkeypatch.setattr(config, "_park_said", False)
    monkeypatch.setattr(config, "_retired_said", set())
    monkeypatch.setattr(config, "_unknown_said", set())
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "config.yaml.bak").write_bytes(GOOD + b"overlay_park_open: true\nlive: true\nsheet_pat: y\n")
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    assert frozen.configured_root_readonly() == chosen
    assert capsys.readouterr().out == ""
    config.load(chosen / "config.yaml.bak")
    said = capsys.readouterr().out
    assert "overlay_park_open" in said and "live" in said and "sheet_pat" in said, said


@pytest.mark.parametrize("frozen_build", [True, False], ids=["frozen", "dev"])
def test_app_start_restores_the_config_of_the_named_folder_and_runs_there(tmp_path, local, monkeypatch, frozen_build):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "config.yaml.bak").write_bytes(GOOD_NEW)
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    starts, status = _app_start(tmp_path, monkeypatch, frozen_build, real_default=True)
    assert [p.resolve() for p in starts] == [chosen.resolve()] and status.state != "config_error", (starts, status)
    assert (chosen / "config.yaml").read_bytes() == GOOD_NEW == (chosen / "config.yaml.bak").read_bytes()
    _assert_default_unused(tmp_path, local, frozen_build)


def _assert_default_unused(tmp_path, local, frozen_build):
    """The default folder of the build got no settings and no database (a held start keeps its log there)."""
    default = local / "data" if frozen_build else tmp_path / "checkout"
    assert not (default / "config.yaml").exists(), "a default config.yaml was written on the default folder"
    assert not (default / brand.DB_NAME).exists()


def test_app_start_asks_once_whether_the_backup_loads(tmp_path, local, monkeypatch):
    """The .bak loads when the start judges the folder and a second look at it fails (another program holds it). The
    start never moves to the default folder for that."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "config.yaml.bak").write_bytes(GOOD)
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    answers = iter([True])
    monkeypatch.setattr(app_settings, "restorable", lambda path: next(answers, False))
    starts, status = _app_start(tmp_path, monkeypatch, True, real_default=True)
    assert [p.resolve() for p in starts] == [chosen.resolve()], (starts, status)
    _assert_default_unused(tmp_path, local, True)


@pytest.mark.parametrize("named", ["chosen", "default-root"], ids=["chosen", "the default by name"])
def test_app_start_holds_the_engine_while_the_named_folder_cannot_get_its_config_back(tmp_path, local, monkeypatch,
                                                                                      named):
    """The .bak loads and its copy to config.yaml fails: no start on default settings. Retry starts the engine in the
    named folder once the copy works."""
    from backpost import fsutil
    chosen = tmp_path / named
    chosen.mkdir()
    (chosen / "config.yaml.bak").write_bytes(GOOD)
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    real, refuse, seen = fsutil.publish_copy, [True], {}

    def publish_copy(src, dest):
        if refuse[0]:
            raise PermissionError(13, "Permission denied", str(dest))
        return real(src, dest)

    monkeypatch.setattr(fsutil, "publish_copy", publish_copy)

    def during(sup, starts):
        seen["held"] = (list(starts), _names(chosen), sup.status())
        refuse[0] = False
        before = threading.enumerate()
        sup.start()  # Retry
        _join_new_threads(before)

    starts, _status = _app_start(tmp_path, monkeypatch, True, during=during)
    held_starts, names, status = seen["held"]
    assert held_starts == [] and "config.yaml" not in names, seen
    assert (status.state, status.last_line) == ("config_error", frozen.ROOT_NO_CONFIG.format(path=chosen)), status
    assert [p.resolve() for p in starts] == [chosen.resolve()] and (chosen / "config.yaml").read_bytes() == GOOD


@pytest.mark.parametrize("frozen_build", [True, False], ids=["frozen", "dev"])
def test_app_start_holds_the_engine_when_the_data_folder_is_missing(tmp_path, local, monkeypatch, frozen_build):
    """settings.json names a folder on a drive that is missing at logon. The app opens with the problem; the
    engine does not start; no default config.yaml is written on the default folder."""
    gone = tmp_path / "drive-e" / "Backpost"
    (local / "settings.json").write_bytes(_settings_bytes(gone))
    starts, status = _app_start(tmp_path, monkeypatch, frozen_build, real_default=True)
    assert starts == [], ("the engine started on the default folder while the chosen one is away", starts)
    assert (status.state, status.last_line) == ("config_error", frozen.ROOT_NOT_FOUND.format(path=gone)), status
    _assert_default_unused(tmp_path, local, frozen_build)
    assert not gone.exists()


def test_app_start_on_a_clean_pc_still_writes_the_first_start_config(tmp_path, local, monkeypatch):
    starts, status = _app_start(tmp_path, monkeypatch, True)  # no settings.json
    assert len(starts) == 1 and status.state != "config_error", (starts, status)
    assert (tmp_path / "default-root" / "config.yaml").is_file()


class _StartApi(rapp.Api):
    """The real Api without its background reads."""

    def run_checks(self):
        pass

    def warm_after_start(self, *a, **k):
        pass


@pytest.mark.parametrize("held", [True, False], ids=["held start", "engine error"])
def test_a_pick_binds_the_folder_once(tmp_path, local, monkeypatch, held):
    """The start after the pick asks the held supervisor's question, which may bind a folder too. An error of the
    engine itself holds nothing: there only the pick binds."""
    from backpost import epic
    monkeypatch.setattr(epic, "account", lambda: None)
    if held:
        (local / "settings.json").write_bytes(NULS)
    chosen, made, checks, seen = _root(tmp_path, "chosen"), [], [], {}

    class PickApi(_StartApi):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

        def run_checks(self):
            checks.append(self._data_change)

    def during(sup, starts):
        api = made[0]
        sys.modules["webview"].FileDialog = SimpleNamespace(FOLDER=object())
        api._app.window.create_file_dialog = lambda *a, **k: [str(chosen)]
        if not held:  # The engine ended on its config.yaml
            sup._active, sup._status = False, app_engine.Status(state="config_error")
        del starts[:]
        threads = threading.enumerate()
        seen["answer"] = api.choose_data_folder()
        sup.start()  # Retry
        _join_new_threads(threads)
        seen["starts"] = list(starts)

    _app_start(tmp_path, monkeypatch, True, during=during, api=PickApi)
    assert (seen["answer"]["ok"], seen["answer"]["data_change"]) == (True, 1), seen
    assert [p.resolve() for p in seen["starts"]] == [chosen.resolve()], seen
    assert checks == [0, 1], "one run at the app's start and one for the folder"


@pytest.mark.parametrize("data", [b"", None], ids=["empty", "missing"])
def test_app_start_restores_the_settings_before_it_writes_them(tmp_path, local, monkeypatch, data):
    """A power cut emptied config.yaml, or it is gone, and its .bak is good. The start itself writes config.yaml (the
    Epic sign-in's account, the first start's default text) before the engine runs, so the restore comes first."""
    from backpost import epic
    monkeypatch.setattr(epic, "account", lambda: {"account_id": "other", "display_name": "Player One"})
    root = tmp_path / "default-root"
    root.mkdir()
    (root / "config.yaml.bak").write_bytes(GOOD)
    if data is not None:
        (root / "config.yaml").write_bytes(data)
    starts, _status = _app_start(tmp_path, monkeypatch, True, api=_StartApi)
    assert len(starts) == 1
    assert (root / "config.yaml").read_bytes() == GOOD, "every setting is back"
    assert (root / "config.yaml.bak").read_bytes() == GOOD
    log = "".join(p.read_text(encoding="utf-8") for p in root.rglob("engine-*.txt"))
    assert log.count(RESTORE_LINE) == 1, log


def test_app_start_writes_no_default_while_the_restore_fails(tmp_path, local, monkeypatch):
    """config.yaml is gone and the copy of its .bak fails. The start writes neither the default text nor the Epic
    sign-in's account, so the next start still finds the .bak and restores it."""
    from backpost import epic, fsutil
    monkeypatch.setattr(epic, "account", lambda: {"account_id": "other", "display_name": "Player One"})
    root = tmp_path / "default-root"
    root.mkdir()
    (root / "config.yaml.bak").write_bytes(GOOD)

    def refuse(src, dest):
        raise PermissionError(13, "Permission denied", str(dest))

    with monkeypatch.context() as mp:
        mp.setattr(fsutil, "publish_copy", refuse)
        _app_start(tmp_path, monkeypatch, True, api=_StartApi)
    assert not (root / "config.yaml").exists() and (root / "config.yaml.bak").read_bytes() == GOOD
    _app_start(tmp_path, monkeypatch, True, api=_StartApi)
    assert (root / "config.yaml").read_bytes() == GOOD == (root / "config.yaml.bak").read_bytes()


@pytest.mark.parametrize("name", ["config.yaml", "config.yaml.bak"])
def test_app_start_opens_when_the_settings_hold_a_day_that_does_not_exist(tmp_path, local, monkeypatch, name):
    root = tmp_path / "default-root"
    root.mkdir()
    (root / name).write_bytes(BAD_DATE)
    starts, _status = _app_start(tmp_path, monkeypatch, True)
    assert len(starts) == 1, "the window came up and the engine started"
    assert (root / name).read_bytes() == BAD_DATE


def test_app_start_releases_on_the_chosen_folder_when_the_drive_is_back(tmp_path, local, monkeypatch):
    gone = tmp_path / "drive-e" / "Backpost"
    (local / "settings.json").write_bytes(_settings_bytes(gone))
    seen = {}

    def during(sup, starts):
        before = threading.enumerate()
        sup.start()  # Retry while the drive is still away
        _join_new_threads(before)
        seen["held"] = list(starts)
        gone.mkdir(parents=True)
        (gone / "config.yaml").write_bytes(GOOD)
        sup.start()  # Retry after the drive is back
        _join_new_threads(before)
        seen["released"] = list(starts)

    rebinds = _app_start(tmp_path, monkeypatch, True, during=during, rebinds=True)
    assert seen["held"] == [], seen
    assert [p.resolve() for p in seen["released"]] == [gone.resolve()], seen
    assert [p.resolve() for p in rebinds] == [gone.resolve()], rebinds
    assert not (tmp_path / "default-root" / "config.yaml").exists()


# ---------------------------------------------------------------- Rev 4: no token migrate while the settings are held
TOKEN = "test-token-0123456789"
WITH_TOKEN = GOOD + f'ballchasing_token: "{TOKEN}"\n'.encode("utf-8")
BAK_WITH_TOKEN = GOOD_NEW + f'ballchasing_token: "{TOKEN}"\n'.encode("utf-8")


def _token_file(tmp_path, local) -> Path:
    """The token store file, through the seam backpost/secrets.py offers: token_path() is frozen.state_dir() /
    TOKEN_FILE and state_dir reads %LOCALAPPDATA% at call time, which the `local` fixture points at tmp_path.
    Proven here before anything runs: the real %LOCALAPPDATA%\\Backpost folder is never touched."""
    from backpost import secrets as token_store
    path = token_store.token_path()
    assert path == local / token_store.TOKEN_FILE, path
    assert path.resolve().is_relative_to(tmp_path.resolve()), ("the token store must lie under tmp_path", path)
    return path


def _files(folder: Path) -> dict:
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}


@pytest.mark.parametrize("stored", [None, "an-older-stored-token"], ids=["no-store", "older-store"])
def test_app_start_never_migrates_the_token_on_the_default_root_while_held(tmp_path, local, monkeypatch, stored):
    """With settings.json unreadable, no usable .bak, the default root's config.yaml holding a plaintext
    ballchasing_token. app.run() decides the folder before token_store.migrate and skips the migrate: the
    token store, config.yaml and config.yaml.bak are as they were."""
    from backpost import secrets as token_store
    token_file = _token_file(tmp_path, local)
    (local / "settings.json").write_bytes(NULS)
    default = tmp_path / "default-root"  # _app_start's default folder
    default.mkdir()
    (default / "config.yaml").write_bytes(WITH_TOKEN)
    (default / "config.yaml.bak").write_bytes(BAK_WITH_TOKEN)
    assert token_store._yaml_token(WITH_TOKEN.decode("utf-8")) == TOKEN, "the setup must hold a token to migrate"
    if stored is not None:
        token_store.save_token(stored)
        assert token_store.load_token() == stored
    store_before = token_file.read_bytes() if token_file.exists() else None
    files_before = _files(default)
    assert sorted(files_before) == ["config.yaml", "config.yaml.bak"]
    assert frozen.settings_problem() == PROBLEM

    starts, status = _app_start(tmp_path, monkeypatch, True)

    store_after = token_file.read_bytes() if token_file.exists() else None
    files_after = _files(default)
    wrong = []
    if store_after != store_before:
        wrong.append(f"the token store {token_file.name} was " + ("created" if store_before is None else "overwritten"))
    for name in sorted(set(files_before) | set(files_after)):
        if files_before.get(name) != files_after.get(name):
            wrong.append(f"the default root's {name} was " + ("created" if name not in files_before else "rewritten"))
    assert not wrong, ("token_store.migrate ran on the default root's config.yaml with an unreadable "
                       "settings.json, before the settings check: " + "; ".join(wrong))
    assert starts == [] and (status.state, status.last_line) == ("config_error", PROBLEM), (starts, status)
    assert (local / "settings.json").read_bytes() == NULS


def test_a_held_start_refuses_every_edit_until_the_chosen_folder_is_bound(tmp_path, local, monkeypatch):
    """settings.json cannot be read, so the page has the default folder. No edit restores or changes the settings
    there, and the token in its old .bak never replaces the stored one. After the repair the edit lands in the
    chosen folder."""
    from backpost import epic, secrets as token_store
    _token_file(tmp_path, local)
    token_store.save_token("an-older-stored-token")
    monkeypatch.setattr(epic, "account", lambda: {"account_id": "other", "display_name": "Player One"})
    (local / "settings.json").write_bytes(NULS)
    default, chosen = tmp_path / "default-root", _root(tmp_path, "chosen")
    default.mkdir()
    (default / "config.yaml").write_bytes(b"")
    (default / "config.yaml.bak").write_bytes(BAK_WITH_TOKEN)
    before, made, seen = _files(default), [], {}

    class HeldApi(_StartApi):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self._roster_candidates = lambda cfg: [{"id": "Epic:other"}]
            made.append(self)

    def during(sup, starts):
        api = made[0]
        api.roster()  # Setup opens: it would save the Epic sign-in's account
        seen["held"] = [api.pick_account("Epic:other")["message"],
                        api.save_settings({"journal_reminders": False})["message"],
                        api._save_display_scale(150),
                        api.apply_bindings({"toggle": "ctrl+shift+k"})["slots"]["toggle"]["reason"]]
        seen["files"], seen["token"] = _files(default), token_store.load_token()
        (local / "settings.json").write_bytes(_settings_bytes(chosen))
        threads = threading.enumerate()
        sup.start()  # Retry
        _join_new_threads(threads)
        seen["bound"] = api._save_display_scale(150)

    _app_start(tmp_path, monkeypatch, True, during=during, api=HeldApi)
    assert seen["held"] == [PROBLEM] * 4, seen["held"]
    assert seen["files"] == before and seen["token"] == "an-older-stored-token"
    assert seen["bound"] is None and "display_scale: 150" in (chosen / "config.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("text", [f'"ballchasing_token": {TOKEN}\n', f"\ufeffballchasing_token: {TOKEN}\n"],
                         ids=["quoted-key", "byte-order-mark"])
def test_a_token_line_the_move_cannot_find_is_a_warning(tmp_path, local, capsys, text):
    """YAML reads the token in these forms, but the line editor does not see the line: the token stays as plain text,
    so the log may not say that the line is gone. The plain text also never replaces a .bak that has no token."""
    from backpost import secrets as token_store
    _token_file(tmp_path, local)
    path = _cfg_dir(tmp_path, text.encode("utf-8"), bak=GOOD)
    assert token_store.migrate(path) is False
    assert token_store.load_token() == TOKEN
    assert TOKEN.encode("utf-8") in path.read_bytes(), "the setup must be a form that stays"
    assert (path.parent / "config.yaml.bak").read_bytes() == GOOD
    said = capsys.readouterr().out.splitlines()
    assert len(said) == 1 and said[0].startswith("warning: ") and "still in config.yaml" in said[0], said
    assert TOKEN not in said[0]


def test_app_start_migrates_the_token_on_the_configured_root(tmp_path, local, monkeypatch, capsys):
    """With a readable settings.json the migrate still runs, on the root it names."""
    from backpost import secrets as token_store
    token_file = _token_file(tmp_path, local)
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "config.yaml").write_bytes(WITH_TOKEN)
    (local / "settings.json").write_bytes(_settings_bytes(chosen))
    assert frozen.settings_problem() is None and frozen.configured_root().resolve() == chosen.resolve()
    assert not token_file.exists()

    starts, status = _app_start(tmp_path, monkeypatch, True, real_default=True)

    assert token_file.is_file() and token_store.load_token() == TOKEN, "the token must move to the store"
    saved = (chosen / "config.yaml").read_bytes()
    assert b"ballchasing_token" not in saved and TOKEN.encode("utf-8") not in saved, saved
    assert config.load(chosen / "config.yaml").overlay is False, "every other line is kept"
    bak = chosen / "config.yaml.bak"
    assert not bak.exists() or TOKEN.encode("utf-8") not in bak.read_bytes(), "the .bak keeps no plaintext token"
    assert TOKEN not in capsys.readouterr().out, "the token is never printed"
    assert [p.resolve() for p in starts] == [chosen.resolve()] and status.state != "config_error", (starts, status)
    assert not (local / "data").exists(), "the default root is not used"


@pytest.mark.parametrize("target", ["store", "bak"])
def test_two_programs_that_save_the_token_at_once_do_not_share_a_temp_file(tmp_path, local, monkeypatch, target):
    """The app and the engine both migrate at their start. The other one saves between this save's write and its
    replace (a second thread stands in for it)."""
    from concurrent.futures import ThreadPoolExecutor
    from backpost import secrets as token_store
    path = _token_file(tmp_path, local) if target == "store" else tmp_path / "config.yaml.bak"
    real_replace, temps = os.replace, []

    def save(value):
        token_store.save_token(value) if target == "store" else token_store._publish(path, value.encode())

    def replace(src, dst):
        temps.append(Path(src).name)
        if len(temps) == 1:
            with ThreadPoolExecutor(1) as other:
                other.submit(save, "token-of-the-other").result()
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    save("token-of-mine")
    assert len(temps) == 2 and temps[0] != temps[1], temps
    assert (token_store.load_token() if target == "store" else path.read_text()) == "token-of-mine"
    assert [p.name for p in path.parent.glob("*.tmp")] == []


@pytest.mark.parametrize("free_after", [3, None], ids=["for-a-moment", "for-good"])
def test_a_store_that_another_program_replaces_is_not_reported_as_gone(tmp_path, local, monkeypatch, capsys,
                                                                       free_after):
    from backpost import logutil, secrets as token_store
    path = _token_file(tmp_path, local)
    token_store.save_token(TOKEN)
    logutil.reset()
    capsys.readouterr()
    real_read, tries, clock = Path.read_bytes, [], [0.0]

    def read(self):
        if self == path:
            tries.append(1)
            if free_after is None or len(tries) <= free_after:
                raise PermissionError(13, "in use")
        return real_read(self)

    def sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(token_store, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    got, out = token_store.load_token(), capsys.readouterr().out
    if free_after:
        assert got == TOKEN and out == ""
    else:
        assert got == "" and "token store read" in out and "PermissionError" in out and TOKEN not in out
        assert clock[0] < 1.1


def test_a_failed_token_save_keeps_the_old_token_and_leaves_no_temp(tmp_path, local, monkeypatch):
    from backpost import secrets as token_store
    path = _token_file(tmp_path, local)
    token_store.save_token(TOKEN)

    def refuse(src, dst):
        raise OSError(112, "disk full")
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        token_store.save_token("another-token")
    assert token_store.load_token() == TOKEN and [p.name for p in path.parent.glob("*.tmp")] == []


def _api_in_problem_state(tmp_path, monkeypatch, picked: Path):
    from backpost import app as rapp, app_engine
    default = tmp_path / "default-root"
    default.mkdir()
    starts = []

    class Sup:
        cwd, log_dir, state = default, default / "logs", "config_error"

        def status(self):
            return app_engine.Status(state=self.state, last_line=PROBLEM)

        def start(self, source=None):
            starts.append(Path(self.cwd))
            self.state = "starting"

        def stop(self, *a, **k):
            pass

        def _log(self, *a, **k):
            pass

    wv = types.ModuleType("webview")
    wv.FileDialog = SimpleNamespace(FOLDER=object())
    monkeypatch.setitem(sys.modules, "webview", wv)
    api = rapp.Api(Sup(), default / "reports", default / "config.yaml")
    api._app = SimpleNamespace(window=SimpleNamespace(create_file_dialog=lambda *a, **k: [str(picked)]))
    return api, starts


def _join_new_threads(before):
    for thread in threading.enumerate():
        if thread not in before:
            thread.join(10)


def test_choose_data_folder_starts_the_engine_after_a_settings_problem(tmp_path, local, monkeypatch):
    _need(frozen, "settings_problem")
    (local / "settings.json").write_bytes(NULS)
    chosen = _root(tmp_path, "chosen")
    api, starts = _api_in_problem_state(tmp_path, monkeypatch, chosen)
    before = threading.enumerate()
    answer = api.choose_data_folder()
    _join_new_threads(before)
    assert answer["ok"] is True and answer["changed"] is True, answer
    assert Path(json.loads((local / "settings.json").read_text(encoding="utf-8"))["data_root"]).resolve() \
        == chosen.resolve()
    assert frozen.settings_problem() is None
    assert len(starts) == 1, ("Design 7: the engine starts on the next successful save_data_root", starts)
    assert starts[0].resolve() == chosen.resolve(), ("the engine starts on the chosen root, never the default", starts)


# ---------------------------------------------------------------- Design 7: Supervisor.hold_config_error (fix round)
ENGINE_LINE = "config error: the synthetic engine ran"


def _held_supervisor(tmp_path, monkeypatch):
    """A real Supervisor over a synthetic child Python engine: each
    start appends one 'x' to engine.starts, prints ENGINE_LINE and exits 2, which is terminal (no restart).
    Returns (supervisor, launches, count); `launches` records every Supervisor._launch call."""
    from backpost import app_engine
    _need(app_engine.Supervisor, "hold_config_error")
    cwd = tmp_path / "engine-root"
    cwd.mkdir()
    starts = tmp_path / "engine.starts"
    body = (f"import sys\nopen({str(starts)!r}, 'a').write('x')\nprint({ENGINE_LINE!r}, flush=True)\nsys.exit(2)\n")
    launches, real_launch = [], app_engine.Supervisor._launch

    def launch(self, *a, **k):
        launches.append(Path(self.cwd))
        return real_launch(self, *a, **k)

    monkeypatch.setattr(app_engine.Supervisor, "_launch", launch)
    sup = app_engine.Supervisor([sys.executable, "-c", body], cwd, tmp_path / "engine-logs")
    return sup, launches, lambda: len(starts.read_text()) if starts.exists() else 0


def _settled(before):
    for thread in threading.enumerate():
        if thread not in before:
            thread.join(60)
    left = sorted(t.name for t in threading.enumerate() if t not in before and t.is_alive())
    assert not left, left


def test_hold_config_error_shows_the_text_and_starts_nothing(tmp_path, monkeypatch):
    sup, launches, count = _held_supervisor(tmp_path, monkeypatch)
    before = threading.enumerate()
    sup.hold_config_error(PROBLEM)
    _settled(before)
    status = sup.status()
    assert (status.state, status.last_line) == ("config_error", PROBLEM), status
    assert launches == [] and count() == 0, "hold_config_error started an engine"
    # without a `still` callable nothing holds a later start (the caller decided the problem is gone)
    sup.start()
    _settled(before)
    assert len(launches) == 1 and count() == 1, (launches, count())
    sup.quit()


def test_engine_that_exits_before_job_assignment_keeps_its_exit_code_and_starts_once(tmp_path, monkeypatch):
    """When the engine exits before _new_job assigns it, Windows returns Access is denied; Supervisor keeps the
    child's real exit code and does not launch a second engine."""
    from backpost import app_engine
    sup, launches, count = _held_supervisor(tmp_path, monkeypatch)
    real_new_job = app_engine._new_job

    def late_job(proc, errors=None):
        proc.wait(timeout=60)
        return real_new_job(proc, errors)

    monkeypatch.setattr(app_engine, "_new_job", late_job)
    before = threading.enumerate()
    sup.start()
    _settled(before)
    try:
        assert len(launches) == 1 and count() == 1, (launches, count())
        assert sup.status().state == "config_error", sup.status()
        assert not any("no job object" in line for line in sup.lines()), sup.lines()
    finally:
        sup.quit()


def test_hold_config_error_holds_every_start_while_the_problem_stands(tmp_path, monkeypatch):
    sup, launches, count = _held_supervisor(tmp_path, monkeypatch)
    answer, asked = [PROBLEM], []

    def still():
        asked.append(answer[0])
        return answer[0]

    before = threading.enumerate()
    sup.hold_config_error(PROBLEM, still)
    for _ in range(3):
        sup.start()
        _settled(before)
        status = sup.status()
        assert (status.state, status.last_line) == ("config_error", PROBLEM), status
    assert launches == [] and count() == 0, ("a held start() launched the engine", launches)
    assert asked == [PROBLEM] * 3, ("every start() asks the callable", asked)
    sup.stop()  # Restart watching stops first: the state is paused, the hold stays
    sup.start()
    _settled(before)
    status = sup.status()
    assert (status.state, status.last_line) == ("config_error", PROBLEM) and launches == [], (status, launches)

    answer[0] = None  # the problem is gone: the next start runs the engine
    sup.start()
    _settled(before)
    assert len(launches) == 1 and count() == 1, (launches, count())
    status = sup.status()
    assert (status.state, status.last_line) == ("config_error", ENGINE_LINE), ("the engine's own exit 2", status)
    asked_before = len(asked)
    sup.start()  # released for good: the callable is not asked again
    _settled(before)
    assert len(asked) == asked_before and count() == 2, (asked, count())
    sup.quit()


def test_retry_restart_and_stray_resume_no_engine_on_an_unreadable_settings_file(tmp_path, local, monkeypatch):
    """The callers that reach Supervisor.start(): Api.restart (Retry / Restart), Api.restart_watching and the
    Supervisor.auto_resume (the tray loop; the tray's Pause / Resume item is gone). With an unreadable settings.json
    none of them starts an engine; after a good settings.json is back, Retry starts it."""
    from backpost import app as rapp
    _need(frozen, "settings_problem")
    (local / "settings.json").write_bytes(NULS)
    sup, launches, count = _held_supervisor(tmp_path, monkeypatch)
    api = rapp.Api(sup, sup.cwd / "reports", sup.cwd / "config.yaml")
    before = threading.enumerate()
    sup.hold_config_error(frozen.settings_problem(), frozen.settings_problem)

    def held(step):
        _settled(before)
        status = sup.status()
        assert (status.state, status.last_line) == ("config_error", PROBLEM), (step, status)
        assert launches == [] and count() == 0, (step, "an engine started with an unreadable settings.json", launches)

    held("hold")
    api.restart()
    held("Retry")
    api.restart_watching()
    held("Restart watching")
    assert sup.auto_resume() is False
    held("tray loop")
    assert (local / "settings.json").read_bytes() == NULS

    (local / "settings.json").write_bytes(_settings_bytes(_root(tmp_path, "chosen")))
    api.restart()
    _settled(before)
    assert len(launches) == 1 and count() == 1, (launches, count())
    sup.quit()


# ---------------------------------------------------------------- the keys of the removed recording and clips
OLD_MEDIA_KEYS = (b"clips: true\nclip_audio: true\nclip_keep_days: 14\nclip_keep_gb: 20\nclip_seconds: 12\n"
                  b'recorder_codec: hevc_nvenc\nrecorder_ffmpeg: "D:\\\\ff\\\\ffmpeg.exe"\nrecorder_output: D:\\clips\n'
                  b"recorder_hdr_chain: auto\nobs_clips: D:\\obs\n")


def test_old_config_with_clip_and_recorder_keys_loads(tmp_path):
    """An owner config.yaml of before 2026-11-17 still holds the clip and recorder keys: it loads without error,
    the other keys keep their values and save_text takes it."""
    path = _cfg_dir(tmp_path, GOOD + OLD_MEDIA_KEYS)
    cfg = config.load(path)
    assert cfg.player_ids == ["Epic:0123456789abcdef0123456789abcdef"] and cfg.overlay is False, cfg
    for key in ("clips", "clip_audio", "clip_keep_days", "clip_keep_gb", "clip_seconds", "recorder_codec",
                "recorder_ffmpeg", "recorder_output", "recorder_hdr_chain", "obs_clips"):
        assert not hasattr(cfg, key), key
    text = GOOD_NEW.decode("utf-8") + OLD_MEDIA_KEYS.decode("utf-8")
    assert app_settings.save_text(path, text) is None
    assert path.read_bytes() == text.encode("utf-8")
    cfg = config.load(path)
    assert cfg.overlay is True, cfg


# --- settings rebind (was test_settings_rebind.py) ---
# after a held start (an unreadable settings.json, or a config error) and a successful folder pick, the engine
# runs on the chosen root and Api, the engine log and the update feed follow it at once: a settings save lands in the
# chosen root's config.yaml, never the default root's. Engine half: Api.status() carries a "disk" field.
#
# Everything lives in tmp_path with LOCALAPPDATA patched; no real data root, no window, no engine.
DEFAULT_CFG = b'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\noverlay: false\n'  # was live
CHOSEN_CFG = b'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\noverlay: false\ntoast: true\n'
PROBLEM_settings_rebind = frozen.SETTINGS_PROBLEM


@pytest.fixture
def local_settings_rebind(tmp_path, monkeypatch):
    """%LOCALAPPDATA% under tmp_path; returns the Backpost state folder (settings.json lives here)."""
    base = tmp_path / "local"
    (base / brand.STATE_FOLDER).mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(base))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.delenv("BACKPOST_DATA_ROOT", raising=False)
    monkeypatch.delenv("BACKPOST_UPDATE_FEED", raising=False)
    assert frozen.settings_path() == base / brand.STATE_FOLDER / "settings.json"
    return base / brand.STATE_FOLDER


class FakeSup:
    """The Supervisor's surface Api uses; start() records the folder the engine would run in."""

    def __init__(self, root: Path, state: str):
        self.cwd, self.log_dir, self.state, self.starts, self.lines = root, root / "logs", state, [], []

    def status(self):
        return app_engine.Status(state=self.state, last_line=PROBLEM_settings_rebind)

    def start(self, source=None):
        self.starts.append(Path(self.cwd))
        self.state = "starting"

    def stop(self, *a, **k):
        pass

    def _log(self, line, *a, **k):
        self.lines.append(line)


def _held_api(tmp_path, monkeypatch, state="config_error"):
    """An Api bound to the default root as run() builds it while the start is held; the picker answers `chosen`."""
    default, chosen = tmp_path / "default-root", tmp_path / "chosen"
    for folder, data in ((default, DEFAULT_CFG), (chosen, CHOSEN_CFG)):
        folder.mkdir()
        (folder / "config.yaml").write_bytes(data)
    wv = types.ModuleType("webview")
    wv.FileDialog = SimpleNamespace(FOLDER=object())
    monkeypatch.setitem(sys.modules, "webview", wv)
    sup = FakeSup(default, state)
    api = rapp.Api(sup, default / "reports", default / "config.yaml", check_env=lambda: {"documents": tmp_path / "Documents"})
    api._app = SimpleNamespace(window=SimpleNamespace(create_file_dialog=lambda *a, **k: [str(chosen)]))
    api._updater = SimpleNamespace(feed=str(default / "releases"))
    api.run_checks = lambda: True  # no background checks
    return api, sup, default, chosen


def test_held_start_then_pick_then_save_lands_in_the_chosen_config(tmp_path, local_settings_rebind, monkeypatch):
    """The reproduction: unreadable settings.json, a held start, a successful pick, a settings save."""
    (local_settings_rebind / "settings.json").write_bytes(NULS)
    assert frozen.settings_problem() == PROBLEM_settings_rebind
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)

    answer = api.choose_data_folder()
    assert answer["ok"] is True and answer["changed"] is True, answer
    assert [p.resolve() for p in sup.starts] == [chosen.resolve()], sup.starts

    saved = api.save_settings({"overlay": True}, answer["data_change"])
    assert saved["ok"] is True, saved
    assert b"overlay: true" in (chosen / "config.yaml").read_bytes(), "the save must land in the chosen root"
    assert (default / "config.yaml").read_bytes() == DEFAULT_CFG, "the default root's config.yaml is untouched"
    assert not (default / "config.yaml.bak").exists()


def test_pick_rebinds_api_logs_and_feed_to_the_chosen_root(tmp_path, local_settings_rebind, monkeypatch):
    (local_settings_rebind / "settings.json").write_bytes(NULS)
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)
    (default / "logs").mkdir()
    (default / "logs" / "engine-20261111.txt").write_text("held start line\n", encoding="utf-8")

    answer = api.choose_data_folder()

    c = chosen.resolve()
    assert answer["message"] == rapp.ROOT_APPLIED, "the pick applied now: no restart notice"
    assert api.data_folder()["path"] == str(c)
    assert api._config == c / "config.yaml" and api._reports == c / "reports"
    assert api.settings()["path"] == str(c / "config.yaml")
    assert sup.log_dir == rapp._logs_dir(c) == rapp._data_dir(c) / "logs"
    assert api._updater.feed == str(rapp._data_dir(c) / "releases")
    assert (default / "logs" / "engine-20261111.txt").read_text(encoding="utf-8") == "held start line\n", \
        "the held start's log stays where it was written"
    assert any(str(c) in line for line in sup.lines), ("one log line names the new root", sup.lines)


def test_pick_after_an_engine_config_error_rebinds_too(tmp_path, local_settings_rebind, monkeypatch):
    """A config_error from the engine (settings.json fine): the pick starts the engine on the chosen root, so Api
    follows it as well."""
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)
    api.choose_data_folder()
    assert [p.resolve() for p in sup.starts] == [chosen.resolve()]
    assert api._config == chosen.resolve() / "config.yaml"


def test_pick_while_watching_keeps_the_restart_notice_and_the_old_binding(tmp_path, local_settings_rebind, monkeypatch):
    """while Rocket League runs the engine keeps its root until the game closes, so Api keeps the root the
    engine runs on (the switch itself: tests/test_data_folder_switch_and_tray.py)."""
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch, state="watching")
    api.rl_check = lambda: True  # Rocket League runs: the folder waits
    answer = api.choose_data_folder()
    assert answer["ok"] is True and answer["message"] == rapp.ROOT_NOTICE, answer
    assert sup.starts == [] and api._config == default / "config.yaml" and sup.log_dir == default / "logs"
    assert json.loads((local_settings_rebind / "settings.json").read_text(encoding="utf-8"))["data_root"] == str(chosen.resolve())


def test_refused_pick_rebinds_nothing(tmp_path, local_settings_rebind, monkeypatch):
    (local_settings_rebind / "settings.json").write_bytes(NULS)
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)
    (chosen / "config.yaml").unlink()  # no Backpost data there: save_data_root refuses
    answer = api.choose_data_folder()
    assert answer == {"ok": False, "message": app_settings.NO_CONFIG}
    assert sup.starts == [] and api._config == default / "config.yaml"
    assert (local_settings_rebind / "settings.json").read_bytes() == NULS


def test_pick_restores_a_damaged_config_before_the_page_can_save_over_it(tmp_path, local_settings_rebind, monkeypatch):
    """The page's roster read saves the Epic sign-in's account when config.yaml holds none, as an emptied file does."""
    from backpost import epic
    monkeypatch.setattr(epic, "account", lambda: {"account_id": "other", "display_name": "Player One"})
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)
    (chosen / "config.yaml").write_bytes(b"")
    (chosen / "config.yaml.bak").write_bytes(GOOD)
    assert api.choose_data_folder()["ok"] is True
    assert (chosen / "config.yaml").read_bytes() == GOOD, "restored by the folder change, before any page call"
    api.roster()
    assert (chosen / "config.yaml").read_bytes() == GOOD
    assert (chosen / "config.yaml.bak").read_bytes() == GOOD
    assert sup.lines.count(RESTORE_LINE) == 1, sup.lines


def test_a_held_pick_of_a_folder_with_only_a_backup_restores_it(tmp_path, local_settings_rebind, monkeypatch):
    (local_settings_rebind / "settings.json").write_bytes(NULS)
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)
    (chosen / "config.yaml").unlink()
    (chosen / "config.yaml.bak").write_bytes(GOOD)
    answer = api.choose_data_folder()
    assert answer["ok"] is True and answer["message"] == rapp.ROOT_APPLIED, answer
    assert (chosen / "config.yaml").read_bytes() == GOOD
    assert [p.resolve() for p in sup.starts] == [chosen.resolve()]


def test_a_save_that_runs_during_a_folder_change_stays_in_its_own_folder(tmp_path, local_settings_rebind, monkeypatch):
    """The folder changes between a save's read and its write: the old folder's text never lands in the new one."""
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch, state="watching")
    real, switch = app_settings.read_text, threading.Thread(target=api._rebind_root, args=(chosen,), daemon=True)

    def read_text(path):
        text = real(path)
        switch.start()
        switch.join(0.3)  # a change that does not wait for the save is over by then
        return text

    monkeypatch.setattr(app_settings, "read_text", read_text)
    assert api._save_display_scale(150) is None
    switch.join(30)
    assert not switch.is_alive() and api._config == chosen.resolve() / "config.yaml"
    assert (chosen / "config.yaml").read_bytes() == CHOSEN_CFG
    assert config.load(default / "config.yaml").display_scale == 150


def test_a_pick_during_a_folder_change_never_replaces_the_new_folders_account(tmp_path, local_settings_rebind,
                                                                             monkeypatch):
    """The folder changes while the pick looks up the players of the old folder."""
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch, state="watching")
    api.run_checks = api._restart_when_free = lambda *a, **k: None
    sup.is_off = lambda: False
    (chosen / "config.yaml").write_bytes(b"")
    (chosen / "config.yaml.bak").write_bytes(GOOD)
    switch = threading.Thread(target=api._rebind_root, args=(chosen,), daemon=True)

    def candidates(cfg):
        switch.start()
        switch.join(0.3)  # a change that does not wait for the pick is over by then
        return [{"id": "Epic:old"}]

    api._roster_candidates = candidates
    assert api.pick_account("Epic:old")["ok"] is True
    switch.join(30)
    assert not switch.is_alive() and api._config == chosen.resolve() / "config.yaml"
    assert (chosen / "config.yaml").read_bytes() == GOOD
    assert config.load(default / "config.yaml").player_ids == ["Epic:old"]


def test_rebind_keeps_the_env_update_feed(tmp_path, local_settings_rebind, monkeypatch):
    monkeypatch.setenv("BACKPOST_UPDATE_FEED", str(tmp_path / "feed"))
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)
    api._updater.feed = str(tmp_path / "feed")
    api._rebind_root(chosen)
    assert api._updater.feed == str(tmp_path / "feed")


def test_rebind_to_the_same_root_logs_nothing(tmp_path, local_settings_rebind, monkeypatch):
    api, sup, default, chosen = _held_api(tmp_path, monkeypatch)
    api._rebind_root(default)
    assert sup.lines == [] and api._config == default.resolve() / "config.yaml"


# ---------------------------------------------------------------- engine half: the low-disk field
GB = 1024 ** 3


def _disk_api(tmp_path, monkeypatch, free: dict):
    """An Api on a root on drive D:, with the nightly backup on; disk_usage answers from `free`
    (drive -> GB, or an exception)."""
    import shutil
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.yaml").write_bytes(DEFAULT_CFG + b"backup: true\nbackup_dir: backups\n")
    sup = FakeSup(root, "watching")
    api = rapp.Api(sup, root / "reports", root / "config.yaml", check_env=lambda: {"documents": tmp_path / "Documents"})
    calls = []

    def usage(path):
        calls.append(path)
        value = free[Path(path).drive]
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(total=1000 * GB, used=0, free=int(value * GB))

    monkeypatch.setattr(shutil, "disk_usage", usage)
    monkeypatch.setattr(rapp, "_drive_of", lambda p: "D:")
    clock = [1000.0]
    monkeypatch.setattr(rapp.time, "monotonic", lambda: clock[0])
    return api, sup, calls, clock


def test_disk_field_shape_when_space_is_fine(tmp_path, monkeypatch):
    api, sup, calls, clock = _disk_api(tmp_path, monkeypatch, {"D:": 120.5})
    assert api.disk_state() == {
        "low": False, "free_gb": 120.5, "drive": "D:",
        "role": "data, replays, backup", "threshold_gb": rapp.LOW_DISK_GB,
    }
    assert sup.lines == []


def test_disk_low_logs_once_and_is_cached(tmp_path, monkeypatch):
    free = {"D:": 4.2}
    api, sup, calls, clock = _disk_api(tmp_path, monkeypatch, free)
    assert api.disk_state() == {
        "low": True, "free_gb": 4.2, "drive": "D:",
        "role": "data, replays, backup", "threshold_gb": rapp.LOW_DISK_GB,
    }
    n = len(calls)
    for _ in range(5):
        api.disk_state()
    assert len(calls) == n, "a poll inside DISK_CHECK_S reads no disk"
    clock[0] += rapp.DISK_CHECK_S
    api.disk_state()
    assert len(calls) > n
    low_lines = [line for line in sup.lines if "low disk" in line]
    assert low_lines == ["app: low disk: 4.2 GB free on D: (below 10 GB)"], sup.lines


def test_disk_flip_back_needs_headroom_and_logs_once(tmp_path, monkeypatch):
    free = {"D:": 9.0}
    api, sup, calls, clock = _disk_api(tmp_path, monkeypatch, free)
    assert api.disk_state()["low"] is True
    free["D:"] = rapp.LOW_DISK_GB + 0.5  # above the threshold, inside the 1 GB margin: still low
    clock[0] += rapp.DISK_CHECK_S
    assert api.disk_state()["low"] is True
    free["D:"] = rapp.LOW_DISK_GB + 2
    clock[0] += rapp.DISK_CHECK_S
    assert api.disk_state()["low"] is False
    clock[0] += rapp.DISK_CHECK_S
    api.disk_state()
    assert [line for line in sup.lines if "disk" in line] == [
        "app: low disk: 9.0 GB free on D: (below 10 GB)", "app: disk space ok again: 12.0 GB free on D:"], sup.lines


def test_disk_low_warning_does_not_carry_to_another_drive(tmp_path, monkeypatch):
    """Switching to a different drive starts at LOW_DISK_GB rather than inheriting the previous drive's low state."""
    free = {"D:": 9.0, "E:": rapp.LOW_DISK_GB + 0.5, "F:": 8.5}
    api, sup, calls, clock = _disk_api(tmp_path, monkeypatch, free)
    drive = ["D:"]
    monkeypatch.setattr(rapp, "_drive_of", lambda p: drive[0])
    assert api.disk_state()["low"] is True
    free["D:"] = rapp.LOW_DISK_GB + 0.5
    clock[0] += rapp.DISK_CHECK_S
    assert api.disk_state()["low"] is True, "same drive keeps hysteresis inside the margin"
    other = tmp_path / "other"
    other.mkdir()
    (other / "config.yaml").write_bytes(DEFAULT_CFG)
    drive[0] = "E:"
    api._rebind_root(other)
    state_e = api.disk_state()
    assert state_e["drive"] == "E:" and state_e["low"] is False, state_e
    assert "app: disk space ok again: 10.5 GB free on E:" in sup.lines, sup.lines
    drive[0] = "F:"
    clock[0] += rapp.DISK_CHECK_S
    state_f = api.disk_state()
    assert state_f["drive"] == "F:" and state_f["low"] is True, state_f
    assert "app: low disk: 8.5 GB free on F: (below 10 GB)" in sup.lines, sup.lines


def test_disk_read_failure_is_null_and_logged_once(tmp_path, monkeypatch):
    api, sup, calls, clock = _disk_api(tmp_path, monkeypatch, {"D:": OSError("no drive")})
    assert api.disk_state() is None
    clock[0] += rapp.DISK_CHECK_S
    assert api.disk_state() is None
    assert sup.lines == ["app: free space check failed: D: OSError: no drive"], sup.lines


def test_status_carries_the_disk_field(tmp_path, monkeypatch):
    api, sup, calls, clock = _disk_api(tmp_path, monkeypatch, {"D:": 50})
    monkeypatch.setattr(api, "_first_run", lambda: False)
    assert api.status()["disk"] == {
        "low": False, "free_gb": 50.0, "drive": "D:",
        "role": "data, replays, backup", "threshold_gb": rapp.LOW_DISK_GB,
    }


# Settings save path and read-only setup checks.
# Contract the implementer must meet (names and signatures used below):
#   backpost/app_settings.py
#     FORM_KEYS  the form keys (player_ids, demos_dir, live, overlay) + backup_dir (five;
#                overlay_style, overlay_position and overlay_park_open are dropped; toast is dropped
#                with its switch, config.yaml keeps the key; the clip keys are dropped; never ballchasing_token).
#     form_values(config_path) -> dict   exactly FORM_KEYS, values from config.load (never a secret).
#     apply_form(text, form) -> str      form: {key: new value} for changed keys only; rewrites only
#       the value on each key's top-level line (trailing "# comment" kept), appends absent keys,
#       YAML-safe quoting, player_ids as a flow list, None -> null, the text's line endings kept.
#     save_text(config_path, text) -> str | None   None when saved (temp file in the same folder,
#       config.load(temp), old bytes kept as <name>.bak or <name>.damaged, os.replace); else the error
#       message and config.yaml as it was, no temp file left. A refused text changes nothing on disk; a
#       failed os.replace leaves the old bytes already kept.
#     Check: .name (str), .level ("ok" | "warning" | "problem" | "off"), .text (one line).
#     check_config(config_path) -> Check                                         name "config"
#     find_install(manifests_dir, default_roots=()) -> Path | None   Epic "Sugar" InstallLocation,
#       invalid .item files ignored, else the first existing default root.
#     check_stats_api(cfg, documents, manifests_dir, default_roots=()) -> Check  name "stats_api"
#     check_replays(folder, now=None) -> Check   OK text: the folder and "<age> ago" of the newest
#       .replay; missing folder or no .replay -> problem.                        name "replays"
#     run_checks(config_path, documents, manifests_dir, default_roots=(), ...) -> list[Check]
#       config, stats_api, replays, replay_source in that order; no claude check;
#       the capture check left with the clips.
def test_settings_save_and_checks(tmp_path, monkeypatch, capsys, support):
    import os
    import re
    from pathlib import Path
    from backpost import backfill, config, db, lock, pipeline, replay, watcher
    import json
    import pytest
    import sys
    import time
    from backpost import app_settings

    repo = Path(__file__).resolve().parents[1]
    fixtures = Path(__file__).parent / "fixtures" / "app"
    example = (repo / "config.example.yaml").read_bytes()

    # Form edit: overlay -> false and lobby_overlay -> false change exactly those two lines (was
    # overlay_park_open; was toast, which left the example; was live, which left the example).
    cfg_path = tmp_path / "cfg" / "config.yaml"
    cfg_path.parent.mkdir()
    cfg_path.write_bytes(example)
    before = cfg_path.read_bytes()
    form = app_settings.form_values(cfg_path)
    # + backup_dir; - overlay_park_open; - coach_voice; - the four clip keys
    # - live (its row left; the engine keeps live stats on)
    assert set(form) == set(app_settings.FORM_KEYS) and len(form) == 7, sorted(form)
    assert set(form) == {"player_ids", "demos_dir", "overlay", "backup_dir", "backup",
                         "replay_download_folder", "replay_download_dir"}, sorted(form)
    assert "coach_voice" not in form and "coach_voice" not in app_settings.FORM_KEYS, sorted(form)
    assert "overlay_park_open" not in app_settings.FORM_KEYS, app_settings.FORM_KEYS
    assert "backup_dir" in app_settings.FORM_KEYS, app_settings.FORM_KEYS
    assert "overlay_style" not in form and "overlay_position" not in form, form  # no Style/Position row
    assert not any(k.startswith("my_rank") for k in form), form  # no manual rank selects
    assert "overlay_park_open" not in form, sorted(form)
    # the toast switch left Settings, so `toast` is no form key (config.yaml and the engine keep it)
    assert "toast" not in form and "toast" not in app_settings.FORM_KEYS, sorted(form)
    assert not re.search(r"(?m)^\s*overlay_park_open\s*:", example.decode("utf-8")), "key in the example"
    assert form["player_ids"] == [support.PLACEHOLDER_ID] * 2  # the example ships the placeholder pair
    # the token is no form key and config.example.yaml has no token key at all.
    assert "ballchasing_token" not in form and "ballchasing_token" not in app_settings.FORM_KEYS
    assert not re.search(r"(?m)^\s*ballchasing_token\s*:", example.decode("utf-8")), "token key in the example"
    # the config example documents no OBS key and no OBS text.
    assert not re.search(r"\bobs", example.decode("utf-8"), re.I), "OBS text left in config.example.yaml"
    text = before.decode("utf-8")
    # An old config with coach_voice loads clean, with no attribute and no line
    old_voice = tmp_path / "voice" / "config.yaml"
    old_voice.parent.mkdir()
    old_voice.write_text(text + "coach_voice: off\n", encoding="utf-8")
    capsys.readouterr()
    assert not hasattr(config.load(old_voice), "coach_voice")
    assert "coach_voice" not in capsys.readouterr().out
    new = app_settings.apply_form(text, {"overlay": False, "lobby_overlay": False})  # see above
    old_lines, new_lines = text.split("\n"), new.split("\n")
    assert len(old_lines) == len(new_lines)
    changed = [i for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b]
    assert len(changed) == 2
    for i in changed:
        assert old_lines[i].split(":")[0] in ("overlay", "lobby_overlay")
        assert new_lines[i].split("#", 1)[1] == old_lines[i].split("#", 1)[1]  # comment kept
    assert app_settings.save_text(cfg_path, new) is None
    assert cfg_path.read_bytes() == new.encode("utf-8")
    assert (cfg_path.parent / "config.yaml.bak").read_bytes() == before
    cfg = config.load(cfg_path)
    assert cfg.overlay is False and cfg.lobby_overlay is False
    assert sorted(p.name for p in cfg_path.parent.iterdir()) == ["config.yaml", "config.yaml.bak"]
    # config.example.yaml ships no clip key and the loaded config has no clip attribute
    assert not re.search(r"(?m)^\s*clip", text), "a clip key in config.example.yaml"
    assert not [k for k in vars(cfg) if k.startswith("clip")], sorted(vars(cfg))

    # An old config with my_rank_* keys (even an unknown band) still loads, silently; the keys
    # set no band (current_band(con, playlist) takes no cfg) and the Settings form has no my_rank_* field.
    import re
    rank_path = tmp_path / "rank" / "config.yaml"
    rank_path.parent.mkdir()
    old_text = re.sub(rb"(?m)^my_rank_\w+:.*\n?", b"", example)
    rank_path.write_bytes(old_text + b"\nmy_rank_3v3: grand-champion\nmy_rank_2v2: not-a-band\n")
    old_cfg = config.load(rank_path)
    assert not getattr(old_cfg, "my_rank", None)
    assert not any(k.startswith("my_rank") for k in app_settings.form_values(rank_path))
    assert not any(k.startswith("my_rank") for k in app_settings.FORM_KEYS)

    # Awkward strings and a two-item player_ids list round-trip exactly; an absent key is appended.
    demos = r"C:\Replays #1\Rocket: 'League' \Demos"
    ids = ["Epic:aaaa1111", "Steam:76561198000000000"]
    no_pos = "".join(ln for ln in text.splitlines(True) if not ln.startswith("overlay:"))
    new = app_settings.apply_form(no_pos, {"demos_dir": demos, "player_ids": ids,
                                           "overlay": False})
    assert new.startswith(no_pos.split("\n", 1)[0]) and "\nplaylists: [10, 11, 13]" in new
    assert app_settings.save_text(cfg_path, new) is None
    cfg = config.load(cfg_path)
    assert cfg.demos_dir == demos and cfg.player_ids == ids and cfg.overlay is False
    assert app_settings.form_values(cfg_path)["demos_dir"] == demos

    # CRLF file: a form edit keeps CRLF on every line.
    crlf = text.replace("\n", "\r\n")
    new = app_settings.apply_form(crlf, {"overlay": False})  # toast left the example; so did live
    assert new.count("\r\n") == crlf.count("\r\n") and "\n" not in new.replace("\r\n", "")

    # Advanced path, invalid value: the ConfigError text comes back and nothing on disk changes.
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad_path = bad_dir / "config.yaml"
    bad_path.write_bytes(example)
    bad = (re.sub(r"(?m)^overlay:.*$", "overlay: x", text, count=1) if
           re.search(r"(?m)^overlay:", text) else text + "overlay: x\n")
    assert bad != text
    msg = app_settings.save_text(bad_path, bad)
    assert msg and "overlay must be true or false" in msg
    # an OS error on save is in player words, no file name or path on screen
    io_msg = app_settings.save_text(tmp_path / "no-such-folder" / "config.yaml", text)
    assert io_msg and io_msg.startswith("Couldn't save your settings") and io_msg.endswith(".")
    assert "config.yaml" not in io_msg and str(tmp_path) not in io_msg
    # Start with Windows errors in player words, no shortcut or target path (no PowerShell is run)
    monkeypatch.setattr(app_settings, "startup_target", lambda: tmp_path / "missing" / "Backpost.exe")
    monkeypatch.setattr(app_settings, "startup_shortcut", lambda: tmp_path / "x.lnk")
    on_msg = app_settings.set_startup(True)
    assert on_msg == "Start with Windows works only in the installed Backpost.", on_msg
    (tmp_path / "d.lnk").mkdir()  # unlink of a folder raises PermissionError on Windows
    monkeypatch.setattr(app_settings, "startup_shortcut", lambda: tmp_path / "d.lnk")
    off_msg = app_settings.set_startup(False)
    assert off_msg and off_msg.startswith("Couldn't turn off Start with Windows"), off_msg
    assert str(tmp_path) not in off_msg and ".lnk" not in off_msg, off_msg
    # the first-run card's "Start Backpost with Windows
    # (in the tray)" switch binds to the existing set_startup: a dev build gets the note of a copy not installed, and
    # app.js calls api().set_startup( from the Settings #startup switch and from the first-run card (2 call sites)
    from types import SimpleNamespace
    from backpost import app as rapp, frozen as rfrozen
    monkeypatch.setattr(rfrozen, "is_frozen", lambda: False)
    api = rapp.Api(SimpleNamespace(), tmp_path / "reports", cfg_path)
    note = app_settings.STARTUP_PORTABLE_NOTE
    assert api.set_startup(True) == {"ok": False, "message": note, "available": False, "enabled": False, "note": note}
    # the two switches that call set_startup are checked drawn: the first-run card (ui/smoke/home.fixtures.json
    # first-run states, tools/ui_smoke_home.mjs) and Settings' #startup (settings.fixtures.json
    # all-on-installed, tools/ui_smoke_pages.mjs); the label is in the first-run expect.
    assert bad_path.read_bytes() == example
    assert sorted(p.name for p in bad_dir.iterdir()) == ["config.yaml"]  # no .bak, no temp
    bad_path2 = tmp_path / "bad2" / "config.yaml"
    bad_path2.parent.mkdir()
    bad_path2.write_text(bad, encoding="utf-8")
    c = app_settings.check_config(bad_path2)
    assert (c.name, c.level) == ("config", "problem")
    # player words on a config error, no file name or path in the text; the path is the title
    assert "config.yaml" not in c.text and str(bad_path2.parent) not in c.text
    assert c.title == str(bad_path2)
    yaml_err = ('C:\\Backpost\\config.yaml is not valid YAML: mapping values are not allowed here   '
                'in "C:\\Backpost\\config.yaml", line 3, column 12')  # real format of config.load
    assert app_settings.config_problem(yaml_err).startswith("Line 3 of your settings text")
    assert "config.yaml" not in app_settings.config_problem(yaml_err)
    # no Settings row names a key any more: a line names the key as the settings text holds it, never a
    # removed row (Your accounts, Replay folder); an unreadable file points at Fix settings, not the Advanced tab
    assert app_settings.config_problem("C:\\x\\config.yaml: demos_dir must be a folder") == "demos_dir must be a folder."
    assert app_settings.config_problem("C:\\x\\config.yaml: stats_port must be a port number (TAStatsAPI.ini WebPort)") \
        == "stats_port must be a port number."
    unreadable = app_settings.config_problem("C:\\x\\config.yaml could not be read: bad byte (save it as UTF-8)")
    assert unreadable == "Your settings couldn't be read. Open them with Fix settings in Settings, then save them again."
    assert not hasattr(app_settings, "CONFIG_LABEL")
    # player words on the Config check, no file path in the text (the path is the title)
    assert app_settings.check_config(repo / "config.example.yaml").level == "ok"
    assert app_settings.check_config(repo / "config.example.yaml").text == "Your settings are fine."

    # Secrets never reach the form values.
    sec_path = tmp_path / "sec" / "config.yaml"
    sec_path.parent.mkdir()
    # the example has no token line; a yaml token (before its migration) still loads
    sec_path.write_text(re.sub(r"(?m)^ballchasing_token:.*\n", "", text) + 'ballchasing_token: "tok-s3cret-42"\n',
                        encoding="utf-8")
    assert config.load(sec_path).ballchasing_token == "tok-s3cret-42"
    assert "s3cret" not in repr(app_settings.form_values(sec_path))

    # the ballchasing token lives in a DPAPI store under
    # %LOCALAPPDATA%\Backpost, never in config.yaml, never in the page payload or the Advanced text.
    # Contract:
    #   backpost/secrets.py  token_path() -> state_dir()/"ballchasing.token"; save_token(value); load_token() -> str
    #     ("" when missing or undecryptable, never raises);
    #     migrate(config_path) -> bool  (name pinned here): a non-empty yaml token goes to the
    #     store, and only after load_token() returns it the one token line is removed, the rest byte-identical.
    #   backpost/dpapi.py  protect(b) / unprotect(b); epic._dpapi(data, protect) stays a thin alias.
    #   config.load: an absent or empty yaml token is filled from load_token().
    #   app.Api (the Settings token row left; the store serves the owner's tools only): settings() carries no
    #     token key at all and Api has no set_token / clear_token (nor config_text / save_config_text: the
    #     Advanced text left; the settings file opens in the player's editor).
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))  # the store under tmp (also used below)
    from types import SimpleNamespace
    from backpost import app, dpapi, epic
    from backpost import secrets as token_store
    # DPAPI round trip; the file never holds the plain token.
    store = tmp_path / "lad" / brand.STATE_FOLDER / "ballchasing.token"
    assert token_store.token_path() == store, token_store.token_path()
    assert token_store.load_token() == ""
    token_store.save_token("stored-token")
    raw = store.read_bytes()
    assert b"stored-token" not in raw and "stored-token".encode("utf-16-le") not in raw, "plain token on disk"
    assert not store.with_name(store.name + ".tmp").exists(), "temp file left behind"
    assert token_store.load_token() == "stored-token"
    assert dpapi.unprotect(dpapi.protect(b"payload")) == b"payload" and dpapi.protect(b"payload") != b"payload"
    assert epic._dpapi(dpapi.protect(b"payload"), protect=False) == b"payload", "epic._dpapi alias broken"
    store.write_bytes(b"not a dpapi blob")
    assert token_store.load_token() == "", "an undecryptable store must read as no token"
    store.unlink()

    # Loader fallback, then the one-time migration (verify-then-strip).
    no_token = re.sub(r"(?m)^ballchasing_token:.*\n", "", text)
    fb_path = tmp_path / "token-fallback" / "config.yaml"
    fb_path.parent.mkdir()
    fb_path.write_text(no_token, encoding="utf-8")
    token_store.save_token("stored-token")
    assert config.load(fb_path).ballchasing_token == "stored-token", "no yaml key, store not read"
    fb_path.write_text(no_token + 'ballchasing_token: ""\n', encoding="utf-8")
    assert config.load(fb_path).ballchasing_token == "stored-token", "empty yaml key, store not read"
    head = ("# Backpost settings (token migration case)\nplayer_ids: ['Epic:aaaa1111']  # me\n"
            "playlists: [11, 13]\n")
    tail = "# corpus storage\ndata_dir: 'C:\\Backpost data'  # kept\ntoast: false\n"
    mig_path = tmp_path / "token-migrate" / "config.yaml"
    mig_path.parent.mkdir()
    mig_path.write_bytes((head + "ballchasing_token: tok-old   # moving to Settings\n" + tail).encode("utf-8"))
    assert token_store.migrate(mig_path) is True
    assert token_store.load_token() == "tok-old", "migration did not store the yaml token"
    assert mig_path.read_bytes() == (head + tail).encode("utf-8"), "migration changed other lines"
    assert config.load(mig_path).ballchasing_token == "tok-old"
    assert token_store.migrate(mig_path) is False and mig_path.read_bytes() == (head + tail).encode("utf-8")
    unverified = tmp_path / "token-unverified" / "config.yaml"
    unverified.parent.mkdir()
    unverified.write_bytes((head + "ballchasing_token: tok-new\n" + tail).encode("utf-8"))
    with monkeypatch.context() as m:
        m.setattr(token_store, "load_token", lambda: "")  # the store does not read back
        token_store.migrate(unverified)
    assert unverified.read_bytes() == (head + "ballchasing_token: tok-new\n" + tail).encode("utf-8"), \
        "the yaml line was stripped before the store was verified"

    # A stored token is harmless: the page payload has no token key and no token value. The
    # Advanced text and its two calls left (the page opens config.yaml in the player's editor).
    app_root = tmp_path / "token-app"
    (app_root / "reports").mkdir(parents=True)
    app_cfg = app_root / "config.yaml"
    app_cfg.write_text(no_token, encoding="utf-8")
    api = app.Api(SimpleNamespace(), app_root / "reports", app_cfg)
    api.run_checks = lambda *a, **k: None  # no setup checks from a save here
    token_store.save_token("tok-s3cret-202")
    payload = api.settings()
    assert payload["error"] is None and payload["form"] is not None, payload
    assert "tok-s3cret-202" not in repr(payload), "the token value reached the settings payload"
    assert "token" not in repr(sorted(payload)) and "ballchasing_token" not in payload["form"], payload
    assert not hasattr(api, "set_token") and not hasattr(api, "clear_token"), "the Api still sets the token"
    assert not hasattr(api, "config_text") and not hasattr(api, "save_config_text"), "the Advanced calls stayed"
    token_store.token_path().unlink(missing_ok=True)

    # backup_dir is the eleventh form key and the Settings save writes it to config.yaml.
    app_cfg.write_text(no_token, encoding="utf-8")
    backup = str(tmp_path / "One Drive #1" / "BackpostBackup")
    (tmp_path / "One Drive #1").mkdir()  # a backup folder whose parent folder is not there is refused at save
    result = api.save_settings({"backup_dir": backup})
    assert result["ok"] is True, result
    assert re.search(r"(?m)^backup_dir:", app_cfg.read_text(encoding="utf-8")), "no backup_dir line"
    assert config.load(app_cfg).backup_dir == backup
    assert app_settings.form_values(app_cfg)["backup_dir"] == backup
    assert "ballchasing_token" not in app_cfg.read_text(encoding="utf-8")

    # Stats API: a per-user file at rate 1 with WebPort 49124 (made-up, mixed line ends) is OK, also with a BOM.
    cfg = config.load(repo / "config.example.yaml")
    docs = tmp_path / "Documents"
    ini_dir = docs / "My Games" / "Rocket League" / "TAGame" / "Config"
    ini_dir.mkdir(parents=True)
    sample_ini = (fixtures / "TAStatsAPI-sample.ini").read_bytes()
    (ini_dir / "TAStatsAPI.ini").write_bytes(sample_ini)
    no_manifests = tmp_path / "no-manifests"
    no_root = tmp_path / "no-root"
    c = app_settings.check_stats_api(cfg, docs, no_manifests, [no_root])
    assert (c.name, c.level) == ("stats_api", "ok")
    # The OK text is player copy, no ini file name or port on the row.
    # any rate >= 1 stays OK. The OK row states the rate and gives no advice.
    hint = "PacketSendRate"
    assert c.text == "On. Rocket League sends live stats once a second.", c.text
    assert b"PacketSendRate=1\n" in sample_ini
    for rate in (9, 10, 30):
        (ini_dir / "TAStatsAPI.ini").write_bytes(sample_ini.replace(b"PacketSendRate=1\n",
                                                                   f"PacketSendRate={rate}\n".encode()))
        c = app_settings.check_stats_api(cfg, docs, no_manifests, [no_root])
        assert (c.level, c.text) == ("ok", f"On. Rocket League sends live stats {rate} times a second."), (rate, c.text)
    (ini_dir / "TAStatsAPI.ini").write_bytes(b"\xef\xbb\xbf" + sample_ini)
    assert app_settings.check_stats_api(cfg, docs, no_manifests, [no_root]).level == "ok"
    # No port number in WebPort -> Problem; the row is player words, the tooltip names WebPort.
    (ini_dir / "TAStatsAPI.ini").write_bytes(sample_ini.replace(b"WebPort=49124", b"WebPort=0"))
    c = app_settings.check_stats_api(cfg, docs, no_manifests, [no_root])
    assert c.level == "problem" and "WebPort" in c.title and c.text == app_settings.STATS_OFF_TEXT, (c.text, c.title)
    assert c.text == "Live match stats are off in Rocket League. Close Rocket League, then press Turn on."
    (ini_dir / "TAStatsAPI.ini").write_bytes(sample_ini)
    # an unreadable ini is player words; no exception text or ini path in the message.
    user_ini = ini_dir / "TAStatsAPI.ini"
    real_read_bytes = Path.read_bytes

    def locked_read_bytes(self):
        if Path(self) == user_ini:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_bytes(self)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", locked_read_bytes)
        c = app_settings.check_stats_api(cfg, docs, no_manifests, [no_root])
    assert c.level == "problem", c.text
    assert "Couldn't read your Rocket League settings file" in c.text, c.text
    for raw in ("Errno", "Permission", "denied", str(user_ini), "TAStatsAPI.ini"):
        assert raw not in c.text, (raw, c.text)

    # Manifests: an invalid .item is ignored, the Sugar manifest gives the install path.
    install = tmp_path / "Epic Games" / "rocketleague"
    (install / "TAGame" / "Config").mkdir(parents=True)
    (install / "TAGame" / "Config" / "DefaultStatsAPI.ini").write_bytes(
        (fixtures / "DefaultStatsAPI-install.ini").read_bytes())
    manifests = tmp_path / "Manifests"
    manifests.mkdir()
    (manifests / "AAA-broken.item").write_text('{"AppName": "Sugar", "InstallLocation": ', encoding="utf-8")
    (manifests / "BBB-other.item").write_text(json.dumps(
        {"AppName": "Fortnite", "InstallLocation": str(tmp_path / "fortnite")}), encoding="utf-8")
    (manifests / "CCC-rl.item").write_text(json.dumps(
        {"AppName": "Sugar", "InstallLocation": str(install)}, indent=4), encoding="utf-8")
    assert Path(app_settings.find_install(manifests, [no_root])) == install
    assert app_settings.find_install(no_manifests, [no_root]) is None
    assert Path(app_settings.find_install(no_manifests, [no_root, install])) == install

    # Per-user file absent: falls back to the install default (rate 0) -> Problem with the fix line.
    (ini_dir / "TAStatsAPI.ini").unlink()
    c = app_settings.check_stats_api(cfg, docs, manifests, [no_root])
    assert c.level == "problem"
    # the file and the keys moved from the row text to its tooltip
    assert "DefaultStatsAPI.ini" in c.title and "PacketSendRate" in c.title and "PacketSendRate" not in c.text
    # The fix asks for the recommended rate in one edit (PacketSendRate=10, the
    # real install file has PacketSendRate=0 / WebPort=49124), so the OK row never asks for a second edit.
    assert f"PacketSendRate={app_settings.STATS_FAST_RATE}" in c.title and app_settings.STATS_FAST_RATE == 10, c.title
    assert not re.search(r"PacketSendRate=1\b", c.title), c.title
    default_ini = install / "TAGame" / "Config" / "DefaultStatsAPI.ini"
    install_bytes = default_ini.read_bytes()
    assert b"PacketSendRate=0" in install_bytes and b"WebPort=49124" in install_bytes
    default_ini.write_bytes(install_bytes.replace(b"PacketSendRate=0", b"PacketSendRate=10"))
    c = app_settings.check_stats_api(cfg, docs, manifests, [no_root])
    assert c.level == "ok" and hint not in c.text, c.text
    default_ini.write_bytes(install_bytes)
    # The game is there with neither file: the button makes the per-user one
    default_ini.unlink()
    c = app_settings.check_stats_api(cfg, docs, manifests, [no_root])
    assert c.level == "problem" and c.fix == "stats_api" and c.text == app_settings.STATS_OFF_TEXT, c.text
    assert "PacketSendRate=10" in c.title and not re.search(r"PacketSendRate=1\b", c.title), c.title
    default_ini.write_bytes(install_bytes)
    # No game and no file: the row says so, blames no setting and shows no button
    c = app_settings.check_stats_api(cfg, docs, no_manifests, [no_root])
    assert (c.level, c.fix, c.text) == (
        "problem", "", "Rocket League was not found. Start it once, then check again."), c

    # Replay folder: OK with the age of the newest .replay. Empty or missing is no fault:
    # level "empty", one quiet line with no advice, the folder in the tooltip.
    rdir = tmp_path / "DemosEpic"
    rdir.mkdir()
    c = app_settings.check_replays(rdir)
    assert (c.level, c.text, c.title) == (
        "empty", "No replays yet. Save one in Rocket League, or turn on replay download in Settings.", str(rdir)), c
    # An existing folder that cannot be read stays a warning (not quiet "empty")
    real_scandir = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    unreadable = app_settings.check_replays(rdir)
    monkeypatch.setattr(os, "scandir", real_scandir)
    assert unreadable.level == "warning", unreadable
    rp = rdir / "newest.replay"
    rp.write_bytes(b"x" * 10)
    now = time.time()
    os.utime(rp, (now - 7200, now - 7200))
    c = app_settings.check_replays(rdir, now=now)
    assert (c.name, c.level) == ("replays", "ok")
    assert str(rdir) in c.text and "ago" in c.text
    missing = app_settings.check_replays(tmp_path / "missing")
    assert (missing.level, missing.text) == ("empty", app_settings.REPLAYS_EMPTY_TEXT), missing
    assert str(tmp_path / "missing") in missing.title
    # the settings check is "Your settings" on the page, never "Config"
    assert app_settings.CHECK_LABELS["config"] == "Your settings"

    # the capture check left with the clips; the OBS check is gone too
    assert app_settings.CHECK_NAMES == ("config", "stats_api", "backup_folder", "replays", "replay_source")
    assert not hasattr(app_settings, "check_obs") and "obs" not in app_settings.CHECK_NAMES

    # The Claude Code check is gone.
    assert not hasattr(app_settings, "check_claude") and not hasattr(app_settings, "_kill_tree")
    assert "claude" not in app_settings.CHECK_LABELS and "claude" not in app_settings.CHECK_NAMES
    empty = tmp_path / "bin-empty"
    empty.mkdir()

    # Run all: the checks in order, all from parameters (no real config, Documents, Epic tokens).
    # replay_source joins run_checks; claude is gone or "off", never a problem.
    # A valid sign-in written with epic's own helpers under the tmp LOCALAPPDATA (set above) is the source.
    import importlib.util
    import inspect
    from backpost import epic
    # Rockpload is retired; no module, no Rockpload parameter on the source check.
    assert importlib.util.find_spec("backpost.rockpload") is None, "backpost/rockpload.py still exists"
    assert list(inspect.signature(app_settings.check_replay_source).parameters) == ["signed_in"], \
        inspect.signature(app_settings.check_replay_source)
    assert epic.tokens_path().is_relative_to(tmp_path), epic.tokens_path()
    epic._save({"account_id": "acc-test", "display_name": "TestPlayer", "access_token": "a-test",
                "expires_at": time.time() + 3600, "refresh_token": "r-test",
                "refresh_expires_at": time.time() + 8 * 3600})
    (ini_dir / "TAStatsAPI.ini").write_bytes(sample_ini)
    all_path = tmp_path / "all" / "config.yaml"
    all_path.parent.mkdir()
    all_path.write_text(app_settings.apply_form(text, {"demos_dir": str(rdir)}), encoding="utf-8")
    monkeypatch.setenv("PATH", str(empty))  # no claude on PATH: still no problem
    checks = app_settings.run_checks(all_path, docs, no_manifests, [no_root])
    names = [ch.name for ch in checks]
    assert names == list(app_settings.CHECK_NAMES), names
    assert [ch.level for ch in checks if ch.name in ("config", "stats_api", "replays")] == ["ok", "ok", "ok"], checks
    assert {ch.name: ch.level for ch in checks}.get("replay_source") == "ok", checks
    assert "claude" not in names, names
    # Api.replays_status() gains `count` = the number of *.replay files in the demos folder check_replays scans
    # (None when that folder is missing); Api.update_status() gains `running` = live.coach_version(). Data: the tmp
    # DemosEpic folder above (newest.replay) plus two .replay files and one other file; a config whose demos_dir
    # does not exist.
    from backpost import live
    for name in ("extra-a.replay", "extra-b.replay", "extra-notes.txt"):
        (rdir / name).write_bytes(b"x")
    missing_cfg = tmp_path / "missing-demos" / "config.yaml"
    missing_cfg.parent.mkdir()
    missing_cfg.write_text(app_settings.apply_form(text, {"demos_dir": str(tmp_path / "no-demos")}),
                            encoding="utf-8")
    for cfg_path, want in ((all_path, 3), (missing_cfg, None)):
        try:
            got = app.Api(SimpleNamespace(), tmp_path / "count-reports", cfg_path).replays_status().get("count",
                                                                                                       "<missing>")
        except Exception as e:
            got = f"raised {e!r}"
        assert got == want, f"replays_status count {got!r} for {cfg_path.parent.name}, want {want!r}"
    with monkeypatch.context() as m:  # PATH has no git here, so the real call reads 'unknown': use a marker
        m.setattr(live, "coach_version", lambda *a, **k: "0.1.3645+marker")
        try:
            running = app.Api(SimpleNamespace(), tmp_path / "count-reports", all_path).update_status().get(
                "running", "<missing>")
        except Exception as e:
            running = f"raised {e!r}"
    assert running == "0.1.3645+marker", (
        f"update_status running {running!r}, want live.coach_version() '0.1.3645+marker'")
    epic.sign_out()  # no source: replay_source is not ok, and claude still no problem
    bad_checks = app_settings.run_checks(bad_path2, docs, no_manifests, [no_root])
    assert bad_checks[0].level == "problem"
    assert "claude" not in [ch.name for ch in bad_checks], bad_checks
    bad_source = {ch.name: ch.level for ch in bad_checks}.get("replay_source")
    assert bad_source in ("warning", "problem", "off"), bad_checks
    assert "overlay must be true or false" in bad_checks[0].text  # the bad value is overlay's (was live's)
    # Replay download off is a normal state (level "off") pointing to Settings; the exact sentence is pinned in
    # tests/test_settings_page.py. Pinned: app_settings.check_replay_source(signed_in) -> Check.
    none_source = app_settings.check_replay_source(signed_in=lambda: False)
    assert (none_source.name, none_source.level) == ("replay_source", "off"), none_source
    assert none_source.text == app_settings.REPLAY_SOURCE_OFF_TEXT and "Settings" in none_source.text, none_source.text
    # an expired sign-in is a problem with the exact text, never a Rockpload clause.
    with monkeypatch.context() as m:
        m.setattr(epic, "account", lambda: {"needs_sign_in": True})
        expired_source = app_settings.check_replay_source()
    assert (expired_source.name, expired_source.level) == ("replay_source", "problem"), expired_source
    assert expired_source.text == "Epic sign-in expired. Sign in again to get your replays.", expired_source.text
    # an old config.yaml with the Rockpload keys loads with no error; the keys are ignored.
    old_path = tmp_path / "old-rockpload" / "config.yaml"
    old_path.parent.mkdir()
    old_path.write_text(app_settings.apply_form(text, {"demos_dir": str(rdir)})
                        + '\nrockpload_exe: "C:/x/rockpload.exe"\nrockpload_pause: true\n', encoding="utf-8")
    old_cfg = config.load(old_path)
    assert not hasattr(old_cfg, "rockpload_exe") and not hasattr(old_cfg, "rockpload_pause"), old_cfg
    # what the old source scans held is checked drawn (test_settings_and_setup_pages_as_drawn below): Settings
    # holds no Epic sign-in control, no voice row and no park field; Setup holds no voice control. The Setup page's
    # Epic card is in ui/smoke/progress-setup.fixtures.json (tools/ui_smoke_progress_setup.mjs); a setting's save sends {key: value}
    # (settings.fixtures.json save-in-flight: save_settings [{overlay: false}]). The Rockpload source scan left: the
    # words a user reads are the checks above (no Rockpload clause).
    assert "rockpload" not in (repo / "tools" / "ui_smoke_fixtures.json").read_text(encoding="utf-8").lower()
    assert not hasattr(config, "COACH_VOICES")  # the engine ignores the setting

# The coach_voice setting left (app_settings.migrate_voice is gone). An old coach_voice line
# in config.yaml loads clean (no error, no line), is never rewritten and never written back by a save; a form save
# that names coach_voice ignores it with no error ("No changes." when it is the only key).
def test_old_voice_key_ignored_on_save(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from backpost import app, app_settings, config
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))  # the token store and state dir under tmp
    head = "# Backpost settings (old key case)\nplayer_ids: ['Epic:aaaa1111']  # me\nplaylists: [11, 13]\n"
    tail = "# after the voice\ntoast: false\n"
    assert not hasattr(app_settings, "migrate_voice") and "coach_voice" not in app_settings.FORM_KEYS

    def world(name, line):
        root = tmp_path / name
        (root / "reports").mkdir(parents=True)
        path = root / "config.yaml"
        path.write_bytes((head + line + tail).encode("utf-8"))
        api = app.Api(SimpleNamespace(), root / "reports", path)
        api.run_checks = lambda *a, **k: None  # no setup checks from a save here
        return api, path

    capsys.readouterr()
    for name, line in (("savage", "coach_voice: savage\n"), ("old", "coach_voice: mild  # voice\n"),
                       ("off", "coach_voice: off\n"), ("none", "")):
        api, path = world(name, line)
        before = path.read_bytes()
        assert not hasattr(config.load(path), "coach_voice")
        form = app_settings.form_values(path)
        assert "coach_voice" not in form and "coach_voice" not in api.settings()["form"], form
        # an older page (or a hand edit) that sends the key: ignored, no error (the page sends none)
        for word in ("savage", "clean", "off"):
            assert api.save_settings({"coach_voice": word}) == {"ok": True, "message": "No changes."}, (name, word)
        assert api.save_settings(dict(form, coach_voice="clean")) == {"ok": True, "message": "No changes."}, name
        assert path.read_bytes() == before and not path.with_name("config.yaml.bak").exists(), name
    # a form save of another key keeps the old line exactly as it was (not rewritten, not dropped, not added)
    api, path = world("other", "coach_voice: mild  # voice\n")
    result = api.save_settings({"overlay": False, "coach_voice": "savage"})  # overlay (live has no effect)
    assert result["ok"] is True, result
    on_disk = path.read_text(encoding="utf-8")
    assert on_disk.count("coach_voice") == 1 and "coach_voice: mild  # voice\n" in on_disk, on_disk
    assert "overlay: false" in on_disk and "toast: false" in on_disk, on_disk
    api, path = world("other-none", "")
    assert api.save_settings({"overlay": False, "coach_voice": "off"})["ok"] is True
    assert "coach_voice" not in path.read_text(encoding="utf-8"), "a save wrote a coach_voice line"
    assert "coach_voice" not in capsys.readouterr().out, "an old coach_voice key printed a line"


def test_old_license_key_ignored(tmp_path, monkeypatch, capsys):
    """A license_key line in an existing config.yaml is ignored with no error, no warning, and no rewrite."""
    from types import SimpleNamespace
    from backpost import app, app_settings, config
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    head = "# Backpost settings\nplayer_ids: ['Epic:me']\nplaylists: [11, 13]\n"
    tail = "overlay: true\n"

    def world(name, line):
        root = tmp_path / name
        (root / "reports").mkdir(parents=True)
        path = root / "config.yaml"
        path.write_bytes((head + line + tail).encode("utf-8"))
        api = app.Api(SimpleNamespace(), root / "reports", path)
        api.run_checks = lambda *a, **k: None
        return api, path

    capsys.readouterr()
    for name, line in (("set", "license_key: BKP1-sample.sig\n"), ("empty", 'license_key: ""\n'), ("none", "")):
        api, path = world(name, line)
        before = path.read_bytes()
        cfg = config.load(path)
        assert not hasattr(cfg, "license_key")
        assert app_settings.check_config(path).level == "ok"
        form = app_settings.form_values(path)
        reply = api.settings()
        assert reply["error"] is None and "license" not in reply
        assert "license_key" not in form and "license_key" not in reply["form"]
        assert api.save_settings({"license_key": "BKP1-other.sig"}) == {"ok": True, "message": "No changes."}, name
        assert path.read_bytes() == before and not path.with_name("config.yaml.bak").exists(), name
    read_out = capsys.readouterr()
    assert read_out.out == "" and read_out.err == ""
    # Saving another key leaves an existing license_key line untouched and never writes one where absent
    api, path = world("other", "license_key: BKP1-sample.sig\n")
    assert api.save_settings({"overlay": False, "license_key": "BKP1-new.sig"})["ok"] is True
    on_disk = path.read_text(encoding="utf-8")
    assert on_disk.count("license_key") == 1 and "license_key: BKP1-sample.sig\n" in on_disk
    assert "overlay: false" in on_disk
    api, path = world("other-none", "")
    assert api.save_settings({"overlay": False, "license_key": "BKP1-new.sig"})["ok"] is True
    assert "license_key" not in path.read_text(encoding="utf-8")
    save_out = capsys.readouterr()
    assert "license_key" not in save_out.out and save_out.err == ""


# --- Start with Windows: Startup\Backpost.lnk -> <install>\current\Backpost.exe --tray ------------------------------
# A fake wincom.create_shortcut creates the shortcut files; no real COM call runs.
class _FakeShortcut:
    """wincom.create_shortcut for app_settings: writes lnk_path (or raises); records call arguments."""

    def __init__(self, targets, create_ok=True):
        self.targets, self.create_ok, self.events, self.calls = dict(targets), create_ok, [], []

    def __call__(self, lnk_path, target, *, arguments="", working_dir=None, description="",
                 icon_path=None, icon_index=0):
        lnk = Path(lnk_path)
        self.events.append(("create", lnk.name, str(target)))
        self.calls.append({
            "lnk": lnk, "target": Path(target), "arguments": arguments,
            "working_dir": Path(working_dir) if working_dir is not None else None,
            "description": description, "icon_path": Path(icon_path) if icon_path is not None else None,
            "icon_index": icon_index,
        })
        if self.create_ok:
            lnk.parent.mkdir(parents=True, exist_ok=True)
            lnk.write_bytes(b"fake lnk -> " + str(target).encode())
            self.targets[lnk.name] = str(target)
            return
        raise OSError("COM shortcut refused")


@pytest.fixture
def startup_world(tmp_path, monkeypatch):
    """(install, startup folder, make): LOCALAPPDATA and APPDATA in tmp_path, current\\Backpost.exe present (no root start program)."""
    from backpost import wincom
    local, roaming = tmp_path / "Local", tmp_path / "Roaming"
    install = local / brand.INSTALL_FOLDER
    current = install / "current"
    current.mkdir(parents=True)
    (current / "Backpost.exe").write_bytes(b"MZ app")
    folder = roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    folder.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))

    def make(targets, **kw):
        shell = _FakeShortcut(targets, **kw)
        monkeypatch.setattr(wincom, "create_shortcut", shell)
        return shell
    return install, folder, make


def test_startup_names_and_target(startup_world):
    install, folder, make = startup_world
    shell = make({})
    current = install / "current"
    assert not (install / "Backpost.exe").exists()  # works when the root start program is missing
    assert app_settings.startup_shortcut() == folder / "Backpost.lnk"
    assert app_settings.startup_target() == current / "Backpost.exe"
    assert app_settings._apply_startup(True) is None
    assert len(shell.calls) == 1
    call = shell.calls[0]
    assert call["target"] == current / "Backpost.exe", call
    assert call["description"] == brand.NAME and call["arguments"] == "--tray", call
    assert call["working_dir"] == current and call["icon_path"] == current / "Backpost.exe" and call["icon_index"] == 0


def test_startup_off_removes_the_shortcut_only(startup_world):
    install, folder, make = startup_world
    (folder / "Backpost.lnk").write_bytes(b"new")
    (folder / "Other.lnk").write_bytes(b"foreign")
    make({})
    assert app_settings.startup_enabled() is True
    assert app_settings.set_startup(False) is None
    assert not (folder / "Backpost.lnk").exists() and (folder / "Other.lnk").read_bytes() == b"foreign"
    assert app_settings.startup_enabled() is False


def test_uninstall_hook_removes_the_startup_shortcut(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("entry_under_test", Path(rapp.__file__).parents[1] / "packaging" / "entry.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    folder = tmp_path / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    folder.mkdir(parents=True)
    for name in ("Backpost.lnk", "Other.lnk"):
        (folder / name).write_bytes(b"lnk")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    entry._remove_startup()
    assert sorted(p.name for p in folder.iterdir()) == ["Other.lnk"]
    entry._remove_startup()  # nothing left: no error
    for bad in ("", "  ", "relative\\Roaming"):  # an empty or relative APPDATA removes nothing
        monkeypatch.setenv("APPDATA", bad)
        entry._remove_startup()
    assert (folder / "Other.lnk").is_file()


def test_app_start_runs_the_startup_check_frozen_only(monkeypatch):
    from backpost import playback
    started = threading.Event()
    monkeypatch.setattr(app_settings, "ensure_startup", lambda log: started.set())
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert rapp._launch_startup_check(print) is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setattr(app_settings, "startup_isolated", lambda: False)  # APPDATA is the user's own
    assert rapp._launch_startup_check(print) is False
    monkeypatch.setattr(app_settings, "startup_isolated", lambda: True)  # the sandbox's APPDATA
    assert rapp._launch_startup_check(print) is True and started.wait(5)
    started.clear()
    monkeypatch.delenv("BACKPOST_REPLICA")
    monkeypatch.setattr(playback, "active", lambda: True)
    assert rapp._launch_startup_check(print) is False and not started.is_set()
    monkeypatch.setattr(playback, "active", lambda: False)
    assert rapp._launch_startup_check(print) is True and started.wait(5)


def test_startup_isolated_needs_a_sandbox_appdata(tmp_path, monkeypatch):
    """startup_isolated is True only for an absolute APPDATA that is not the user's real Roaming folder (from
    the registry, which no environment variable moves), not inside it and not around it."""
    real = tmp_path / "Users" / "me" / "AppData" / "Roaming"
    monkeypatch.setattr(app_settings, "_user_roaming", lambda: real)
    for appdata, want in ((str(real), False), (str(real).upper() + "\\", False), (str(real / "Sub"), False),
                          (str(tmp_path / "Users"), False), ("", False), ("  ", False), ("Roaming", False),
                          (str(tmp_path / "replica" / "run1" / "Roaming"), True)):
        monkeypatch.setenv("APPDATA", appdata)
        assert app_settings.startup_isolated() is want, appdata
    monkeypatch.setattr(app_settings, "_user_roaming", lambda: None)  # registry unreadable: never isolated
    assert app_settings.startup_isolated() is False


@pytest.mark.parametrize("env_key, kind", [("APPDATA", "roaming"), ("LOCALAPPDATA", "local")])
def test_user_roaming_ignores_the_environment(monkeypatch, tmp_path, env_key, kind):
    """The real Roaming and Local AppData folders come from the registry; a sandbox APPDATA, LOCALAPPDATA or
    USERPROFILE does not move them (the suite itself runs in a temp folder, conftest: the registry value is not that one)."""
    from backpost import epic
    reader = app_settings._user_roaming if kind == "roaming" else epic._user_local_appdata
    suite_dir = os.environ[env_key]
    before = reader()
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "User"))
    assert before is not None and before.is_absolute() and before.is_dir(), before
    assert reader() == before
    assert os.path.normcase(str(before)) != os.path.normcase(suite_dir), (before, suite_dir)


def test_replica_start_check_never_reaches_the_real_appdata(installed, monkeypatch):
    """under BACKPOST_REPLICA=1 the Start with Windows check runs on the sandbox's APPDATA and never looks at the
    user's real one. Every Startup path the check builds is recorded; the test fails if one lies in the user's real
    Roaming folder (the registry value; under xdist the suite's environment is already moved, in conftest)."""
    real_path = app_settings._user_roaming()
    assert real_path is not None
    real = os.path.normcase(os.path.normpath(str(real_path)))
    install, folder, make = installed
    seen = []
    plain = app_settings._appdata

    def recorded():
        path = plain()
        seen.append(os.path.normcase(os.path.normpath(str(path))))
        return path
    monkeypatch.setattr(app_settings, "_appdata", recorded)
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    # 1. the sandbox APPDATA (startup_world's tmp Roaming): with choice on, the check makes the shortcut there
    assert app_settings.save_startup_choice(True) is None
    make({})
    lines = []
    assert app_settings.ensure_startup(lines.append) == "made", lines
    assert seen and not [p for p in seen if p == real or p.startswith(real + os.sep)], seen
    # 2. APPDATA set to the real folder (a replica run that did not isolate it): nothing is read or made even with choice on
    seen.clear()
    monkeypatch.setenv("APPDATA", str(real_path))

    def no_shortcut(*a, **k):
        raise AssertionError(f"the replica check created a shortcut on the real APPDATA: {a}")
    from backpost import wincom
    monkeypatch.setattr(wincom, "create_shortcut", no_shortcut)
    lines = []
    assert app_settings.ensure_startup(lines.append) == "sandbox" and seen == [], (lines, seen)
    assert lines == ["startup: shortcut migration off: replica sandbox whose APPDATA is the user's own"], lines


# --- Start with Windows off until chosen, the choice stored apart from the shortcut ----------------------------
@pytest.fixture
def installed(startup_world, monkeypatch):
    """startup_world as a frozen installed app outside the replica sandbox."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(startup_world[0] / "current" / "Backpost.exe"))
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    return startup_world


class _StartupList:
    """winreg for app_settings.startup_blocked: `value` is what Windows' Startup apps list holds for a name (None: no
    entry; an exception is raised). `asked`: each (key path, value name) read."""
    HKEY_CURRENT_USER = object()

    def __init__(self, value):
        self.value, self.asked = value, []

    def OpenKey(self, root, path):
        assert root is self.HKEY_CURRENT_USER, root
        self.path = path
        return contextlib.nullcontext(self)

    def QueryValueEx(self, key, name):
        self.asked.append((self.path, name))
        if self.value is None:
            raise FileNotFoundError(2, "no such value")
        if isinstance(self.value, Exception):
            raise self.value
        return self.value, 3


@pytest.fixture
def startup_list(installed, monkeypatch):
    """set(value): the installed app on the user's own APPDATA, with `value` in Windows' Startup apps list."""
    monkeypatch.setattr(app_settings, "startup_isolated", lambda: False)

    def put(value):
        fake = _StartupList(value)
        monkeypatch.setitem(sys.modules, "winreg", fake)
        return fake
    return put


def test_first_start_with_no_choice_and_no_shortcut_writes_nothing(installed):
    """With no stored choice and no shortcut, ensure_startup writes neither a shortcut nor startup.json;
    only turning on the Settings switch writes both."""
    install, folder, make = installed
    shell = make({})
    lines = []
    assert app_settings.startup_choice() is None
    assert app_settings.ensure_startup(lines.append) == "unset", (lines, shell.events)
    assert not (folder / "Backpost.lnk").exists()
    assert not app_settings.startup_choice_path().exists()
    assert shell.events == [] and lines == []
    assert app_settings.startup_state() == {"available": True, "enabled": False, "note": ""}
    assert app_settings.ensure_startup(lines.append) == "unset" and lines == []
    assert app_settings.set_startup(True) is None
    assert app_settings.startup_choice() == "on" and (folder / "Backpost.lnk").is_file()
    assert [e for e in shell.events if e[0] == "create"] == [("create", "Backpost.lnk", str(install / "current" / "Backpost.exe"))]


def test_no_choice_with_existing_shortcut_keeps_it_and_writes_nothing(installed):
    """An update on an install that already has Backpost.lnk and no stored choice keeps the shortcut and
    writes no choice file; if that shortcut is later removed (e.g. uninstall/reinstall), it does not come back."""
    install, folder, make = installed
    shell = make({})
    lnk = folder / "Backpost.lnk"
    lnk.write_bytes(b"existing shortcut")
    lines = []
    assert app_settings.startup_choice() is None
    assert app_settings.ensure_startup(lines.append) == "present", (lines, shell.events)
    assert lnk.read_bytes() == b"existing shortcut"
    assert not app_settings.startup_choice_path().exists()
    assert shell.events == [] and lines == []
    assert app_settings.startup_state() == {"available": True, "enabled": True, "note": ""}
    lnk.unlink()
    assert app_settings.ensure_startup(lines.append) == "unset"
    assert not lnk.exists() and not app_settings.startup_choice_path().exists()
    assert shell.events == [] and lines == []


def test_choice_off_is_kept_across_starts_updates_and_reinstall(installed, tmp_path, monkeypatch):
    install, folder, make = installed
    shell = make({})
    assert app_settings.set_startup(True) is None and (folder / "Backpost.lnk").is_file()
    assert app_settings.startup_choice() == "on"
    assert app_settings.set_startup(False) is None and not (folder / "Backpost.lnk").exists()
    assert app_settings.startup_choice() == "off"
    assert json.loads(app_settings.startup_choice_path().read_text(encoding="utf-8")) == {"start_with_windows": "off"}
    assert app_settings.startup_choice_path().parent == Path(os.environ["LOCALAPPDATA"]) / brand.STATE_FOLDER
    creates = len([e for e in shell.events if e[0] == "create"])
    lines = []
    for _start in range(3):
        assert app_settings.ensure_startup(lines.append) == "off"
    # an uninstall (Velopack's hook removes the shortcuts, never the state folder) and a reinstall
    import importlib.util
    spec = importlib.util.spec_from_file_location("entry_under_test_state", Path(rapp.__file__).parents[1] / "packaging" / "entry.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    entry._remove_startup()
    assert app_settings.startup_choice() == "off"
    assert app_settings.ensure_startup(lines.append) == "off"
    assert lines == [] and not (folder / "Backpost.lnk").exists()
    assert len([e for e in shell.events if e[0] == "create"]) == creates


def test_choice_on_missing_shortcut_is_made_again(installed):
    install, folder, make = installed
    shell = make({})
    assert app_settings.set_startup(True) is None
    (folder / "Backpost.lnk").unlink()  # gone: a clean-up tool, the uninstall hook before a reinstall, ...
    lines = []
    assert app_settings.ensure_startup(lines.append) == "made"
    assert (folder / "Backpost.lnk").is_file()
    assert lines == [f"startup: made {folder / 'Backpost.lnk'} (the choice is on)"], lines
    assert [e for e in shell.events if e[0] == "create"] == [
        ("create", "Backpost.lnk", str(install / "current" / "Backpost.exe")),
        ("create", "Backpost.lnk", str(install / "current" / "Backpost.exe")),
    ]


def test_shortcut_not_made_logs_one_line_and_tries_next_start(installed, capsys):
    install, folder, make = installed
    assert app_settings.save_startup_choice(True) is None
    make({}, create_ok=False)
    lines = []
    assert app_settings.ensure_startup(lines.append) == "failed"
    assert len(lines) == 1 and lines[0].startswith("startup: ") and "not made (the choice is on)" in lines[0]
    assert "Couldn't turn on Start with Windows. Try again." in lines[0], lines[0]
    assert "COM shortcut refused" in capsys.readouterr().out
    make({})
    assert app_settings.ensure_startup(lines.append) == "made" and (folder / "Backpost.lnk").is_file()


@pytest.mark.parametrize("text", ["{not json", '{"start_with_windows": "maybe"}', "[1]"])
def test_unreadable_choice_leaves_the_shortcut_as_it_is(installed, text):
    install, folder, make = installed
    shell = make({})
    path = app_settings.startup_choice_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    lines = []
    assert app_settings.startup_choice() == "unreadable"
    assert app_settings.ensure_startup(lines.append) == "unreadable"
    assert shell.events == [] and not (folder / "Backpost.lnk").exists()
    assert len(lines) == 1 and "unreadable" in lines[0], lines
    assert app_settings.set_startup(True) is None and app_settings.startup_choice() == "on"  # the switch repairs it


def test_dev_run_makes_no_shortcut(startup_world, monkeypatch):
    install, folder, make = startup_world
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    shell = make({})
    lines = []
    assert app_settings.ensure_startup(lines.append) == "dev"
    assert shell.events == [] and lines == [] and not (folder / "Backpost.lnk").exists()
    assert rapp._launch_startup_check(lines.append) is False


def test_a_portable_copy_has_no_start_with_windows(installed, monkeypatch, tmp_path):
    """The Portable zip runs frozen, outside the install folder: also with the installed app on the same PC it makes no
    shortcut, says nothing at a start, and its row has a note in place of the switch."""
    install, folder, make = installed
    shell = make({})
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Unzipped" / "current" / "Backpost.exe"))
    lines = []
    assert app_settings.ensure_startup(lines.append) == "portable"
    api = rapp.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    row = {"available": False, "enabled": False, "note": "Only in the installed Backpost"}
    assert api.startup() == row
    for on in (True, False):
        assert api.set_startup(on) == {"ok": False, "message": row["note"], **row}
    assert lines == [] and shell.events == [] and not (folder / "Backpost.lnk").exists()
    assert app_settings.startup_choice() is None  # the installed app's choice is not this copy's to write
    (folder / "Backpost.lnk").write_bytes(b"the installed app's")
    assert api.startup() == row and api.set_startup(False)["ok"] is False and (folder / "Backpost.lnk").is_file()


@pytest.mark.parametrize("value, off", [(None, False), (b"\x02" + bytes(11), False), (b"\x06" + bytes(11), False),
                                        (b"\x03" + bytes(11), True), (b"\x07" + bytes(11), True), (b"", False),
                                        ("3", False), (PermissionError(13, "denied"), False)])
def test_the_switch_reads_off_while_windows_keeps_it_off(startup_list, installed, tmp_path, value, off):
    install, folder, make = installed
    (folder / "Backpost.lnk").write_bytes(b"lnk")
    registry = startup_list(value)
    api = rapp.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    want = {"available": True, "enabled": not off, "note": "Turned off in Windows Settings" if off else ""}
    assert api.startup() == want
    assert registry.asked == [(app_settings._STARTUP_APPROVED, "Backpost.lnk")]
    lines = []
    assert app_settings.ensure_startup(lines.append) == ("blocked" if off else "present")
    assert lines == ([f"startup: {folder / 'Backpost.lnk'} is turned off in Windows Settings"] if off else []), lines


def test_a_switch_turned_off_here_blames_nobody_else(startup_list, installed, tmp_path):
    """Windows keeps its entry after the shortcut is gone: a switch the user turned off in Backpost gets no Windows
    note. Turning it on stores the choice and makes the shortcut; Windows still keeps it off, and the row says so."""
    install, folder, make = installed
    make({})
    startup_list(b"\x03" + bytes(11))
    api = rapp.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    assert api.startup() == {"available": True, "enabled": False, "note": ""}
    assert api.set_startup(True) == {"ok": True, "message": "", "available": True, "enabled": False,
                                     "note": app_settings.STARTUP_BLOCKED_NOTE}
    assert (folder / "Backpost.lnk").is_file() and app_settings.startup_choice() == "on"
    assert api.set_startup(False) == {"ok": True, "message": "", "available": True, "enabled": False, "note": ""}


def test_a_sandbox_never_reads_the_users_startup_list(installed, monkeypatch, tmp_path):
    install, folder, make = installed
    (folder / "Backpost.lnk").write_bytes(b"lnk")
    registry = _StartupList(b"\x03" + bytes(11))
    monkeypatch.setattr(app_settings, "startup_isolated", lambda: True)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    assert app_settings.startup_state() == {"available": True, "enabled": True, "note": ""} and registry.asked == []


def test_replica_sandbox_guard(installed, monkeypatch):
    """Under BACKPOST_REPLICA=1 the check runs only on the sandbox's own APPDATA."""
    install, folder, make = installed
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setattr(app_settings, "startup_isolated", lambda: False)

    def no_shortcut(*a, **k):
        raise AssertionError(f"the start check created a shortcut outside the sandbox: {a}")
    from backpost import wincom
    monkeypatch.setattr(wincom, "create_shortcut", no_shortcut)
    lines = []
    assert app_settings.ensure_startup(lines.append) == "sandbox"
    assert lines == ["startup: shortcut migration off: replica sandbox whose APPDATA is the user's own"], lines
    assert not (folder / "Backpost.lnk").exists() and not app_settings.startup_choice_path().exists()
    assert app_settings.save_startup_choice(True) is None
    assert app_settings.ensure_startup(lines.append) == "sandbox"
    assert not (folder / "Backpost.lnk").exists()
    monkeypatch.setattr(app_settings, "startup_isolated", lambda: True)
    make({})
    assert app_settings.ensure_startup(lines.append) == "made" and (folder / "Backpost.lnk").is_file()


def test_api_startup_waits_for_the_start_check(installed, monkeypatch, tmp_path):
    """Api.startup waits for a running start check (recreating a missing shortcut when the stored choice is on)
    before reading startup_state."""
    from types import SimpleNamespace
    install, folder, make = installed
    assert app_settings.save_startup_choice(True) is None
    shell = make({})
    gate = threading.Event()
    plain = shell.__call__

    from backpost import wincom
    def slow(*a, **kw):
        assert gate.wait(5)
        return plain(*a, **kw)
    monkeypatch.setattr(wincom, "create_shortcut", slow)
    from backpost import playback
    monkeypatch.setattr(playback, "active", lambda: False)
    lines = []
    assert rapp._launch_startup_check(lines.append) is True
    assert app_settings.startup_check_wait(0.05) is False  # the check is running
    threading.Timer(0.3, gate.set).start()
    api = rapp.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    assert api.startup() == {"available": True, "enabled": True, "note": ""}
    assert app_settings.startup_check_wait(0) is True and (folder / "Backpost.lnk").is_file()
    assert lines == [f"startup: made {folder / 'Backpost.lnk'} (the choice is on)"], lines


def test_a_broken_check_row_names_opening_setup_again(tmp_path, monkeypatch, capsys):
    """Setup has no Run checks button: the checks run each time Setup opens, so a row for a check that raised
    names that step, never a button the page does not have."""
    def broke():
        raise RuntimeError("boom")

    row = app_settings._guard("replays", broke)
    assert (row.name, row.level) == ("replays", "problem"), row
    assert row.text == "The Replay folder check didn't run. Open Setup again to check again; the log has details.", row.text
    assert "boom" in capsys.readouterr().out  # the exception goes to the log only
    (tmp_path / "reports").mkdir()
    (tmp_path / "config.yaml").write_text("player_ids: ['Epic:me']\n", encoding="utf-8")
    api = rapp.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml", check_env=lambda: {"documents": tmp_path / "Documents"})

    def all_broke(*a, **k):
        raise RuntimeError("all checks")

    monkeypatch.setattr(app_settings, "run_checks", all_broke)
    api._run_checks()
    row = api._checks["config"]
    assert (row.level, row.text) == ("problem", "The checks broke. Open Setup again to check again; the log has details."), row
    assert api._checking is False


@pytest.mark.parametrize("code, expected", [
    (32, "another program is using the file"),
    (33, "another program is using the file"),
    (19, "the disk is read-only"),
    (5, "Windows refused access"),
])
def test_io_problem_maps_file_in_use_and_read_only_before_permission_error(code, expected):
    """Python raises PermissionError for Windows errors 32, 33 and 19; io_problem checks winerror first."""
    exc = PermissionError(13, "Permission denied", "C:\\x\\config.yaml")
    exc.winerror = code
    assert app_settings.io_problem("save your settings", exc) == f"Couldn't save your settings: {expected}."
