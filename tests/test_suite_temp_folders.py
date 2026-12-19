"""The temp folders that tests/conftest.py makes for a run (the user folder sandbox, the schema backup folder and the
public tree's data folder) go when the process that made them exits."""
import _winapi
import tempfile
from pathlib import Path

import conftest


def test_this_process_made_its_folders_in_the_temp_folder():
    """tests/test_suite_temp_folders_slow.py runs this file in a child run with a temp folder of its own, which holds
    nothing once the child exits."""
    temp = Path(tempfile.gettempdir())
    assert str(conftest.USER_SANDBOX) in conftest.MADE_TEMP
    assert all(Path(folder).parent == temp and Path(folder).is_dir() for folder in conftest.MADE_TEMP), (
        temp, conftest.MADE_TEMP)


def test_a_set_folder_variable_is_kept_and_gets_no_folder(tmp_path):
    asked = []

    def make(prefix):
        asked.append(prefix)
        return str(tmp_path / prefix)

    environ = {"BACKPOST_SCHEMA_BACKUP_DIR": str(tmp_path / "own-backups")}
    assert conftest.temp_env("BACKPOST_SCHEMA_BACKUP_DIR", "backpost-schema-backup-", environ, make) == str(
        tmp_path / "own-backups")
    assert asked == []
    environ = {}
    value = conftest.temp_env("BACKPOST_SCHEMA_BACKUP_DIR", "backpost-schema-backup-", environ, make)
    assert asked == ["backpost-schema-backup-"] and environ == {"BACKPOST_SCHEMA_BACKUP_DIR": value}


def test_the_made_folders_go_with_all_they_hold(tmp_path, capsys):
    sandbox, backups = tmp_path / "sandbox", tmp_path / "backups"
    (sandbox / "Local" / "Backpost").mkdir(parents=True)
    (sandbox / "Local" / "Backpost" / "settings.json").write_text("{}", encoding="utf-8")
    (backups / "pre-schema-v0-v15").mkdir(parents=True)
    (backups / "pre-schema-v0-v15" / "backpost.db").write_bytes(b"SQLite format 3\x00")
    made = [str(sandbox), str(tmp_path / "removed-by-a-test"), str(backups)]
    conftest.remove_made_temp(made)
    assert made == [] and list(tmp_path.iterdir()) == []
    assert capsys.readouterr().err == ""


def test_a_link_in_a_made_folder_goes_and_what_it_names_stays(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("x", encoding="utf-8")
    made_folder = tmp_path / "made"
    made_folder.mkdir()
    _winapi.CreateJunction(str(outside), str(made_folder / "link"))
    conftest.remove_made_temp([str(made_folder)])
    assert not made_folder.exists() and (outside / "keep.txt").is_file()


def test_a_folder_that_cannot_go_stays_and_is_named(tmp_path, capsys):
    free, held = tmp_path / "free", tmp_path / "held"
    free.mkdir()
    (free / "free.txt").write_text("x", encoding="utf-8")
    held.mkdir()
    made = [str(free), str(held)]  # removed last in, first out: the held folder goes first
    with open(held / "open.txt", "w", encoding="utf-8"):  # Windows deletes no file that is open
        conftest.remove_made_temp(made)
    err = capsys.readouterr().err
    assert made == [] and not free.exists() and (held / "open.txt").is_file()
    assert err.count("\n") == 1 and f"conftest: {held} not removed whole" in err, err
