"""A fetched replay that does not parse is set aside as
<name>.replay.bad, its rows are cleared and the fetch downloads it once more; replays skipped on a storage error
whose file still exists are queued again at watch start, at most 3 times per path.

Seams:
  watcher._set_aside_for_refetch(con, path) -> bool
  watcher._refetch_parse_errors(con)            (watch start; the return value is not asserted)
  watcher._requeue_storage_errors(con) -> int   (the number queued again)
  meta key 'refetched:{guid}' (guid = the fetched_replays guid = the file stem here; any value)
  meta key 'storage_requeued:{path}' (path = the replays.path text; value = the count as text of an int)
Offline: tmp_path, db.connect, zero-filled fake files, the fetch fakes of helpers_watcher_replay_fetch."""
import sqlite3
import types
from pathlib import Path

import pytest

from helpers_watcher_replay_fetch import _offline_fetcher
from backpost import brand, db, pipeline, psynet, replay_fetch, watcher

G1 = "8C8ED98BFA4E0000216AF8C682C90821"
PARSE_REASON = "parse_error: parser could not read it (game patch?): ValueError: x"
SET_ASIDE_LINE = f"replays: {G1}.replay does not parse; set aside as {G1}.replay.bad, one more download"
ZEROS = b"\0" * 64


def _meta(con, key):
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _replays(con):
    return sorted((Path(p).name, s, r) for p, s, r in con.execute("SELECT path, status, reason FROM replays"))


def _fetched(con):
    return sorted(g for g, in con.execute("SELECT guid FROM fetched_replays"))


def _add_fetched(con, guid, path):
    con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                (guid, "2026-11-01T10:00:00+00:00", str(path)))
    con.commit()


def _skip(con, path, reason):
    db.mark_replay(con, path, "skipped", reason, None)
    con.commit()


def _world(tmp_path, fetched=True, reason=PARSE_REASON, fetched_path=None):
    """A demos folder with a zero-filled G1.replay, its skipped row and (fetched) its fetched_replays row."""
    folder = tmp_path / "demos"
    folder.mkdir()
    path = folder / f"{G1}.replay"
    path.write_bytes(ZEROS)
    con = db.connect(tmp_path / brand.DB_NAME)
    _skip(con, path, reason)
    if fetched:
        _add_fetched(con, G1, path if fetched_path is None else fetched_path)
    return con, path, folder / f"{G1}.replay.bad"


def _is_set_aside(con, path, bad):
    assert bad.is_file() and bad.read_bytes() == ZEROS, "the damaged file is kept as <name>.replay.bad"
    assert not path.exists(), "the .replay name is free for the second download"
    assert _replays(con) == [] and _fetched(con) == [], (_replays(con), _fetched(con))
    assert _meta(con, f"refetched:{G1}") is not None, "the meta key refetched:{guid} is set"


# The plain case. The second parameter set is the "guid equals the file stem" match:
# the stored path is another spelling, the guid still names the file.
@pytest.mark.parametrize("stored_path", [None, "C:/elsewhere/DemosEpic/other-name.replay"])
def test_set_aside_plain_case(tmp_path, capsys, stored_path):
    con, path, bad = _world(tmp_path, fetched_path=stored_path)
    try:
        capsys.readouterr()
        assert watcher._set_aside_for_refetch(con, path) is True
        _is_set_aside(con, path, bad)
        assert capsys.readouterr().out.splitlines() == [SET_ASIDE_LINE]
        # one commit: another connection sees the rows gone and the key set
        other = sqlite3.connect(tmp_path / brand.DB_NAME)
        try:
            assert other.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == 0
            assert other.execute("SELECT COUNT(*) FROM fetched_replays").fetchone()[0] == 0
            assert other.execute("SELECT COUNT(*) FROM meta WHERE key = ?", (f"refetched:{G1}",)).fetchone()[0] == 1
        finally:
            other.close()
    finally:
        con.close()


# The same call again returns False and changes nothing.
def test_set_aside_same_call_again_is_a_no_op(tmp_path, capsys):
    con, path, bad = _world(tmp_path)
    try:
        assert watcher._set_aside_for_refetch(con, path) is True
        key = _meta(con, f"refetched:{G1}")
        capsys.readouterr()
        assert watcher._set_aside_for_refetch(con, path) is False
        _is_set_aside(con, path, bad)
        assert _meta(con, f"refetched:{G1}") == key
        assert SET_ASIDE_LINE not in capsys.readouterr().out
    finally:
        con.close()


# No fetched_replays row (a replay the game saved itself): False, the file and the row stay.
def test_set_aside_needs_a_fetched_row(tmp_path):
    con, path, bad = _world(tmp_path, fetched=False)
    try:
        assert watcher._set_aside_for_refetch(con, path) is False
        assert path.read_bytes() == ZEROS and not bad.exists()
        assert _replays(con) == [(path.name, "skipped", PARSE_REASON)]
        assert _meta(con, f"refetched:{G1}") is None
    finally:
        con.close()


# A reason that is not a parse error: False. A row that is not 'skipped' does not count either.
@pytest.mark.parametrize("status, reason", [("skipped", "too short: 100s < 180s"),
                                            ("skipped", "error:OSError"),
                                            ("game", None)])
def test_set_aside_needs_a_parse_error(tmp_path, status, reason):
    con, path, bad = _world(tmp_path)
    try:
        db.mark_replay(con, path, status, reason, None)
        con.commit()
        assert watcher._set_aside_for_refetch(con, path) is False
        assert path.read_bytes() == ZEROS and not bad.exists()
        assert _replays(con) == [(path.name, status, reason)] and _fetched(con) == [G1]
        assert _meta(con, f"refetched:{G1}") is None
    finally:
        con.close()


# A .bad already beside the file is never overwritten: False, both
# files stay, one log line. The return comes before the commit, so the rows and the key are untouched too.
def test_set_aside_never_overwrites_a_bad_file(tmp_path, capsys):
    con, path, bad = _world(tmp_path)
    try:
        bad.write_bytes(b"older evidence")
        capsys.readouterr()
        assert watcher._set_aside_for_refetch(con, path) is False
        assert path.read_bytes() == ZEROS and bad.read_bytes() == b"older evidence"
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1 and lines[0] != SET_ASIDE_LINE, lines
        assert _replays(con) == [(path.name, "skipped", PARSE_REASON)] and _fetched(con) == [G1]
        assert _meta(con, f"refetched:{G1}") is None
    finally:
        con.close()


# A cut between the rename and the commit left only the .bad, both rows and no
# key; the watch-start pass deletes both rows and sets the key.
def test_watch_start_pass_finishes_the_cut_state(tmp_path):
    con, path, bad = _world(tmp_path)
    try:
        path.replace(bad)  # the state the cut leaves
        watcher._refetch_parse_errors(con)
        _is_set_aside(con, path, bad)
        watcher._refetch_parse_errors(con)  # a later start: nothing left to do
        _is_set_aside(con, path, bad)
    finally:
        con.close()


# Watch start, through watcher.run: both passes run before the startup queue is built.
# The set-aside replay is not processed (its file is gone); the storage-error replay is queued again and takes
# the historical path (coach False), like the other re-queues.
def test_watch_start_runs_both_passes_before_the_startup_queue(tmp_path, monkeypatch, capsys, support):
    folder = tmp_path / "demos"
    folder.mkdir()
    support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)  # first start: schema, parser version
    path, bad, full = folder / f"{G1}.replay", folder / f"{G1}.replay.bad", folder / "disk-full.replay"
    path.write_bytes(ZEROS)
    full.write_bytes(b"x" * 10)
    con = db.connect(tmp_path / brand.DB_NAME)
    _skip(con, path, PARSE_REASON)
    _add_fetched(con, G1, path)
    _skip(con, full, "error:OSError")
    con.close()
    capsys.readouterr()
    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)
    out = capsys.readouterr().out
    assert [e[1:3] for e in events if e[0] == "process"] == [("disk-full.replay", False)], events
    assert SET_ASIDE_LINE in out.splitlines(), out
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        assert bad.is_file() and not path.exists()
        assert _fetched(con) == [] and _meta(con, f"refetched:{G1}") is not None
        assert path.name not in [name for name, _s, _r in _replays(con)]
        assert _meta(con, f"storage_requeued:{full}") == "1"
    finally:
        con.close()


# After the set-aside a fetch run with a fake history that lists G1 downloads it
# once and records the row; a second set-aside call for G1 does nothing (the key stays for good).
def test_one_more_download_then_never_again(tmp_path, monkeypatch):
    f, calls, lines, con = _offline_fetcher(tmp_path, monkeypatch)
    try:
        f.rl_running = lambda: False
        path, bad = f.demos_dir / f"{G1}.replay", f.demos_dir / f"{G1}.replay.bad"
        path.write_bytes(ZEROS)
        _skip(con, path, PARSE_REASON)
        _add_fetched(con, G1, path)
        downloads = []

        def fake_get(url):
            downloads.append(url)
            return b"good replay bytes"
        monkeypatch.setattr(replay_fetch, "_get", fake_get)
        monkeypatch.setattr(psynet, "match_history",
                            lambda *a, **k: [{"guid": G1, "replay_url": "https://replays.invalid/replay-g1"}])
        assert f.fetch_now() == 0 and downloads == [], "control: a recorded guid is not downloaded"

        assert watcher._set_aside_for_refetch(con, path) is True
        assert f.fetch_now() == 1, lines
        assert downloads == ["https://replays.invalid/replay-g1"]
        assert path.read_bytes() == b"good replay bytes" and bad.read_bytes() == ZEROS
        assert con.execute("SELECT guid, path FROM fetched_replays").fetchall() == [(G1, str(path))]
        assert f.fetch_now() == 0 and len(downloads) == 1

        _skip(con, path, PARSE_REASON)  # the second file does not parse either: skipped for good, as today
        assert watcher._set_aside_for_refetch(con, path) is False
        assert path.read_bytes() == b"good replay bytes" and bad.read_bytes() == ZEROS
        assert _replays(con) == [(path.name, "skipped", PARSE_REASON)] and _fetched(con) == [G1]
        watcher._refetch_parse_errors(con)  # the watch-start pass honours the key too
        assert path.is_file() and _replays(con) == [(path.name, "skipped", PARSE_REASON)] and _fetched(con) == [G1]
        assert f.fetch_now() == 0 and len(downloads) == 1, "no second download for a guid whose key is set"
    finally:
        con.close()


def _watched(tmp_path, monkeypatch, fetched):
    """_process_watched with a pipeline that fails like the real one: the first (deferred) attempt records nothing,
    the second marks the row skipped with the parse_error reason (backpost/pipeline.py:307-312)."""
    con, path, bad = _world(tmp_path, fetched=fetched)
    con.execute("DELETE FROM replays")
    con.commit()
    attempts = []

    def process(cfg, con_, p, **kw):
        attempts.append(bool(kw.get("defer_parse_error")))
        if kw.get("defer_parse_error"):
            return pipeline.GameResult(None, False, "deferred:" + PARSE_REASON)
        db.mark_replay(con_, p, "skipped", PARSE_REASON, None)
        con_.commit()
        return pipeline.GameResult(None, False, PARSE_REASON)
    monkeypatch.setattr(pipeline, "process_game", process)
    cfg = types.SimpleNamespace(toast=False, data_dir=str(tmp_path / "data"))
    w = watcher.Watcher(path.parent, set())
    assert watcher._process_watched(cfg, con, path, w) is None  # first failure: RETRY, re-queued
    assert attempts == [True] and w.has_failed(path)
    assert path.read_bytes() == ZEROS and not bad.exists(), "the first failure sets nothing aside"
    assert _replays(con) == []
    watcher._process_watched(cfg, con, path, w)
    assert attempts == [True, False]
    return con, path, bad


# The second parse failure of a fetched file ends set aside.
def test_process_watched_sets_a_fetched_file_aside(tmp_path, monkeypatch, capsys):
    con, path, bad = _watched(tmp_path, monkeypatch, fetched=True)
    try:
        _is_set_aside(con, path, bad)
        assert SET_ASIDE_LINE in capsys.readouterr().out.splitlines()
    finally:
        con.close()


# Without a fetched row the file ends 'skipped' as today.
def test_process_watched_without_a_fetched_row_skips_as_today(tmp_path, monkeypatch):
    con, path, bad = _watched(tmp_path, monkeypatch, fetched=False)
    try:
        assert path.read_bytes() == ZEROS and not bad.exists()
        assert _replays(con) == [(path.name, "skipped", PARSE_REASON)]
        assert _meta(con, f"refetched:{G1}") is None
    finally:
        con.close()


# After a set-aside in _process_watched the path leaves Watcher.known, so the poll
# hands the re-downloaded file (same name) out again inside the same watch run. The contrast case has no fetched
# row: nothing is set aside, the path stays in `known` and a rewritten file is not handed out again.
@pytest.mark.parametrize("fetched", [True, False])
def test_poll_hands_the_second_download_out_in_the_same_run(tmp_path, monkeypatch, fetched):
    con, path, bad = _world(tmp_path, fetched=fetched)
    try:
        con.execute("DELETE FROM replays")
        con.commit()

        def process(cfg, con_, p, **kw):
            if kw.get("defer_parse_error"):
                return pipeline.GameResult(None, False, "deferred:" + PARSE_REASON)
            db.mark_replay(con_, p, "skipped", PARSE_REASON, None)
            con_.commit()
            return pipeline.GameResult(None, False, PARSE_REASON)
        monkeypatch.setattr(pipeline, "process_game", process)
        monkeypatch.setattr(watcher, "can_open_exclusive", lambda p: True)
        cfg = types.SimpleNamespace(toast=False, data_dir=str(tmp_path / "data"))
        w = watcher.Watcher(path.parent, set(), stable_seconds=0.0, poll_seconds=0.0, first_sight_age=0.0)
        w.fetcher = types.SimpleNamespace(wrote=lambda name: True)  # a fetched file: no settle wait
        clock = iter(range(1000))

        def polls(n):
            """n polls of the one watch run; every file handed out goes through _process_watched."""
            handed = []
            for _ in range(n):
                for p in w.poll_once(float(next(clock))):
                    handed.append(p.name)
                    watcher._process_watched(cfg, con, p, w)
            return handed
        assert polls(5) == [path.name, path.name], "handed out once, then once more after the one retry"
        assert w.has_failed(path)
        if fetched:
            _is_set_aside(con, path, bad)
            assert str(path) not in w.known, "the set-aside path leaves Watcher.known"
            assert polls(2) == [], "nothing to hand out while the .replay name is free"
        else:
            assert _replays(con) == [(path.name, "skipped", PARSE_REASON)] and not bad.exists()
            assert str(path) in w.known
        path.write_bytes(b"second download")  # the fetch renames a new file into the folder under the same name
        assert polls(3) == ([path.name] if fetched else []), sorted(w.known)
    finally:
        con.close()


# error:OperationalError and error:OSError rows whose file exists are deleted and
# counted; a row whose file is gone stays; error:PermissionError stays; the fourth start leaves the row (count 3).
def test_storage_requeue_two_reasons_capped_at_three(tmp_path, capsys):
    folder = tmp_path / "demos"
    folder.mkdir()
    locked, full, gone, denied = (folder / n for n in ("locked.replay", "full.replay", "gone.replay",
                                                        "denied.replay"))
    for p in (locked, full, denied):
        p.write_bytes(b"x" * 10)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        _skip(con, locked, "error:OperationalError")
        _skip(con, full, "error:OSError")
        _skip(con, gone, "error:OSError")
        _skip(con, denied, "error:PermissionError")
        stay = [("denied.replay", "skipped", "error:PermissionError"), ("gone.replay", "skipped", "error:OSError")]
        capsys.readouterr()
        assert watcher._requeue_storage_errors(con) == 2
        assert _replays(con) == stay
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1 and "2" in lines[0].split(), lines  # one log line with the count
        assert _meta(con, f"storage_requeued:{locked}") == "1" and _meta(con, f"storage_requeued:{full}") == "1"
        assert _meta(con, f"storage_requeued:{gone}") is None and _meta(con, f"storage_requeued:{denied}") is None
        for start, count in ((2, "2"), (3, "3")):  # the error is still there at the next starts
            _skip(con, full, "error:OSError")
            assert watcher._requeue_storage_errors(con) == 1, start
            assert _replays(con) == stay, start
            assert _meta(con, f"storage_requeued:{full}") == count
        _skip(con, full, "error:OSError")
        assert watcher._requeue_storage_errors(con) == 0  # the fourth start
        assert _replays(con) == sorted(stay + [("full.replay", "skipped", "error:OSError")])
        assert _meta(con, f"storage_requeued:{full}") == "3"
        assert _meta(con, f"storage_requeued:{locked}") == "1"
        assert full.read_bytes() == b"x" * 10 and locked.is_file() and denied.is_file()  # no file is touched
    finally:
        con.close()


# No function raises on a closed database. No existing test shows this for _requeue_zero_length
# (tests/ calls it only through watcher.run), so the pattern is new here.
def test_no_function_raises_on_a_closed_database(tmp_path, capsys):
    con, path, bad = _world(tmp_path)
    _skip(con, path.with_name("full.replay"), "error:OSError")
    path.with_name("full.replay").write_bytes(b"x" * 10)
    con.close()
    capsys.readouterr()
    assert watcher._set_aside_for_refetch(con, path) is False
    out = capsys.readouterr().out
    assert "replays: set-aside failed: ProgrammingError: " in out, out
    watcher._refetch_parse_errors(con)
    assert watcher._requeue_storage_errors(con) == 0
    assert capsys.readouterr().out.strip(), "a failure logs a line"
    assert not (path.exists() and bad.exists()) and (path.exists() or bad.exists()), "the replay data is kept"


# No function raises on a locked database (another connection holds the write lock). The failed
# set-aside loses no data and leaves at worst the cut state; the next watch-start pass finishes it.
def test_no_function_raises_on_a_locked_database(tmp_path, capsys):
    con, path, bad = _world(tmp_path)
    con.close()
    full = path.with_name("full.replay")
    full.write_bytes(b"x" * 10)
    con = db.connect(tmp_path / brand.DB_NAME, timeout=0.05)
    _skip(con, full, "error:OSError")
    holder = sqlite3.connect(tmp_path / brand.DB_NAME, timeout=0.05)
    try:
        holder.execute("BEGIN IMMEDIATE")
        capsys.readouterr()
        assert watcher._set_aside_for_refetch(con, path) is False
        out = capsys.readouterr().out
        assert "replays: set-aside failed: OperationalError: " in out, out
        assert SET_ASIDE_LINE not in out.splitlines(), out
        # The deletes and the key run before the rename, so a locked database fails before the file moves
        assert path.read_bytes() == ZEROS and not bad.exists(), "locked database, the file must not move"
        assert watcher._requeue_storage_errors(con) == 0
        watcher._refetch_parse_errors(con)
        assert capsys.readouterr().out.strip(), "a failure logs a line"
        holder.rollback()
        assert _replays(con) == [(path.name, "skipped", PARSE_REASON), ("full.replay", "skipped", "error:OSError")]
        assert _fetched(con) == [G1] and _meta(con, f"refetched:{G1}") is None
        assert _meta(con, f"storage_requeued:{full}") is None
        assert (path.exists() or bad.exists()) and not (path.exists() and bad.exists()), "the replay data is kept"
        # the lock is gone: the connection still works and the passes finish the job
        watcher._refetch_parse_errors(con)
        assert bad.read_bytes() == ZEROS and not path.exists()
        assert _fetched(con) == [] and _meta(con, f"refetched:{G1}") is not None
        assert watcher._requeue_storage_errors(con) == 1
        assert _replays(con) == []
    finally:
        holder.close()
        con.close()


# --- follow-up tests: rollback and interrupts ---

def _unchanged(tmp_path, con, path):
    """Nothing of the set-aside is visible: both rows and no key, on this connection and on a new one."""
    assert path.read_bytes() == ZEROS, "the file is still in place"
    assert _replays(con) == [(path.name, "skipped", PARSE_REASON)] and _fetched(con) == [G1]
    assert _meta(con, f"refetched:{G1}") is None
    other = sqlite3.connect(tmp_path / brand.DB_NAME)
    try:
        assert other.execute("SELECT status, reason FROM replays").fetchall() == [("skipped", PARSE_REASON)]
        assert other.execute("SELECT guid FROM fetched_replays").fetchall() == [(G1,)]
        assert other.execute("SELECT COUNT(*) FROM meta WHERE key = ?", (f"refetched:{G1}",)).fetchone()[0] == 0
    finally:
        other.close()


# A failed rename rolls back: no row deleted, no meta key, the file still in place.
def test_set_aside_rolls_back_when_the_rename_fails(tmp_path, monkeypatch, capsys):
    con, path, bad = _world(tmp_path)
    try:
        renames = []

        def failing_rename(src, dst):
            renames.append((Path(src), Path(dst)))
            raise PermissionError(13, "the file is in use")
        monkeypatch.setattr(watcher.os, "rename", failing_rename)
        capsys.readouterr()
        assert watcher._set_aside_for_refetch(con, path) is False
        assert renames == [(path, bad)], "control: the rename was reached"
        assert not con.in_transaction, "the deletes and the key are rolled back, not left pending"
        assert not bad.exists()
        _unchanged(tmp_path, con, path)
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1 and lines[0].startswith("replays: set-aside failed: PermissionError: "), lines
    finally:
        con.close()


# The same when a .bad appears between the check and the rename: the real rename refuses the existing target
# (Windows), the .bad that appeared is not overwritten and the set-aside rolls back.
def test_set_aside_rolls_back_when_a_bad_appears_after_the_check(tmp_path, monkeypatch, capsys):
    con, path, bad = _world(tmp_path)
    try:
        real_rename = watcher.os.rename
        renames = []

        def racing_rename(src, dst):
            renames.append((Path(src), Path(dst)))
            Path(dst).write_bytes(b"appeared after the check")
            return real_rename(src, dst)
        monkeypatch.setattr(watcher.os, "rename", racing_rename)
        capsys.readouterr()
        assert watcher._set_aside_for_refetch(con, path) is False
        assert renames == [(path, bad)], "control: the check saw no .bad and the rename was reached"
        assert not con.in_transaction
        assert bad.read_bytes() == b"appeared after the check", "a .bad is never overwritten"
        _unchanged(tmp_path, con, path)
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1 and lines[0].startswith("replays: set-aside failed: FileExistsError: "), lines
    finally:
        con.close()


# The "both exist" notice, logged at every watch start,
# and the two count lines.
def test_both_exist_notice_and_count_lines_in_the_log(tmp_path, capsys):
    con, path, bad = _world(tmp_path)
    try:
        full = path.with_name("full.replay")
        full.write_bytes(b"x" * 10)
        _skip(con, full, "error:OSError")
        bad.write_bytes(b"older evidence")
        both_exist = f"replays: {G1}.replay not set aside: {G1}.replay.bad already exists"
        capsys.readouterr()
        assert watcher._set_aside_for_refetch(con, path) is False
        assert capsys.readouterr().out.splitlines() == [both_exist]
        for _start in range(2):  # the notice comes at every watch start, with no count line
            watcher._refetch_parse_errors(con)
            assert capsys.readouterr().out.splitlines() == [both_exist]
        bad.unlink()
        watcher._refetch_parse_errors(con)
        assert capsys.readouterr().out.splitlines() == [
            SET_ASIDE_LINE, "replays: set aside 1 unparsable fetched replays for one more download"]
        assert watcher._requeue_storage_errors(con) == 1
        assert capsys.readouterr().out.splitlines() == ["replays: queued 1 storage-error replays again"]
    finally:
        con.close()


# A KeyboardInterrupt raised by the rename needs no rollback code. The deletes
# and the key are executed before the rename and committed after it, so nothing was committed: a new connection
# sees the rows unchanged, while the interrupted one is open and after it closes.
def test_keyboard_interrupt_in_the_rename_commits_nothing(tmp_path, monkeypatch, capsys):
    con, path, bad = _world(tmp_path)
    try:
        def interrupted_rename(src, dst):
            raise KeyboardInterrupt
        monkeypatch.setattr(watcher.os, "rename", interrupted_rename)
        capsys.readouterr()
        with pytest.raises(KeyboardInterrupt):
            watcher._set_aside_for_refetch(con, path)
        assert SET_ASIDE_LINE not in capsys.readouterr().out.splitlines()
        assert con.in_transaction, "control: the deletes and the key were executed and are not committed"
        assert path.read_bytes() == ZEROS and not bad.exists()
        other = sqlite3.connect(tmp_path / brand.DB_NAME)
        try:
            assert other.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == 1
            assert other.execute("SELECT COUNT(*) FROM fetched_replays").fetchone()[0] == 1
            assert other.execute("SELECT COUNT(*) FROM meta WHERE key = ?", (f"refetched:{G1}",)).fetchone()[0] == 0
        finally:
            other.close()
    finally:
        con.close()
    fresh = db.connect(tmp_path / brand.DB_NAME)  # the next watch start
    try:
        _unchanged(tmp_path, fresh, path)
    finally:
        fresh.close()


# Owner ruling 2026-12-11: the floor is 90 s of play. Once at watch start, a replay an older build skipped as too
# short with 90 s or more of play, whose file is in the watched folder (including fresh fetched files whose run is
# ready or with no run), loses its skip row and is returned so run() puts it in `historical`; a file outside the
# watched folder, a fresh fetched file in a run not yet ready, a file that is gone, a row under 90 s and any other
# reason stay untouched (no delete, no meta key); the second start queues nothing.
def test_watch_start_queues_short_skips_from_90_seconds_once(tmp_path, capsys):
    from datetime import datetime, timedelta
    folder = tmp_path / "demos"
    other = tmp_path / "other-demos"
    folder.mkdir()
    other.mkdir()
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        now = datetime.now().astimezone()
        files = {}
        for name, reason in (("forfeit.replay", "too short: 105s < 180s"),
                             ("headerless.replay", "too short: 177s < 180s (play seconds, no header)"),
                             ("floor.replay", "too short: 90s < 180s"),
                             ("tiny.replay", "too short: 80s < 180s"),
                             ("zero.replay", "too short: 0s < 180s"),
                             ("parse.replay", PARSE_REASON)):
            files[name] = folder / name
            files[name].write_bytes(ZEROS)
            _skip(con, files[name], reason)
        gone = folder / "gone.replay"  # its file is not there: stays skipped
        _skip(con, gone, "too short: 120s < 180s")
        outside = other / "outside.replay"  # outside the watched folder: stays untouched
        outside.write_bytes(ZEROS)
        _skip(con, outside, "too short: 120s < 180s")
        fresh = folder / "fresh.replay"  # fresh fetched file with no run: freed too
        fresh.write_bytes(ZEROS)
        _skip(con, fresh, "too short: 130s < 180s")
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("FRESH001", (now - timedelta(hours=2)).isoformat(), str(fresh)))
        unready = folder / "unready.replay"  # fresh fetched file in an unready run: stays untouched
        unready.write_bytes(ZEROS)
        _skip(con, unready, "too short: 130s < 180s")
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ((now - timedelta(minutes=10)).isoformat(), (now - timedelta(minutes=5)).isoformat(),
                     "fetching"))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("UNREADY1", (now - timedelta(minutes=4)).isoformat(), str(unready)))
        con.commit()
        before = _replays(con)
        for nothing in (None, "", Path(""), tmp_path / "not-yet"):
            assert watcher._requeue_short(con, nothing) == set()
            assert _replays(con) == before
            assert _meta(con, f"short_requeued:{files['forfeit.replay']}") is None
        capsys.readouterr()
        want = {str(files["forfeit.replay"]), str(files["headerless.replay"]),
                str(files["floor.replay"]), str(fresh)}
        assert watcher._requeue_short(con, folder) == want
        assert "replays: 4 replays skipped as too short queued again" in capsys.readouterr().out
        assert _replays(con) == sorted([("gone.replay", "skipped", "too short: 120s < 180s"),
                                        ("outside.replay", "skipped", "too short: 120s < 180s"),
                                        ("parse.replay", "skipped", PARSE_REASON),
                                        ("tiny.replay", "skipped", "too short: 80s < 180s"),
                                        ("unready.replay", "skipped", "too short: 130s < 180s"),
                                        ("zero.replay", "skipped", "too short: 0s < 180s")])
        assert _meta(con, f"short_requeued:{outside}") is None, "outside file gets no meta key"
        assert _meta(con, f"short_requeued:{unready}") is None, "unready-run file gets no meta key"
        assert _meta(con, f"short_requeued:{fresh}") == "1"
        assert _meta(con, f"short_requeued:{gone}") is None
        assert all(files[n].read_bytes() == ZEROS for n in files), "no file is touched"
        assert outside.read_bytes() == ZEROS and fresh.read_bytes() == ZEROS and unready.read_bytes() == ZEROS
        _skip(con, files["forfeit.replay"], "too short: 105s < 180s")  # an old build skips it again
        assert watcher._requeue_short(con, folder) == set(), "each path at most once"
        assert capsys.readouterr().out == ""
    finally:
        con.close()
    assert watcher._requeue_short(con, folder) == set(), "a closed database: no raise"
    assert "replays: short requeue failed: ProgrammingError: " in capsys.readouterr().out


# Watch start through watcher.run passes the watched folder to _requeue_short: a skipped short replay inside the
# watched folder is freed and enters the startup queue, while one outside the folder keeps its skip row and no key.
def test_watch_start_short_requeue_keeps_outside_row_untouched(tmp_path, monkeypatch, support):
    folder = tmp_path / "demos"
    old = tmp_path / "old-demos"
    folder.mkdir()
    old.mkdir()
    support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)  # first start: schema, parser version
    inside = folder / "short_in.replay"
    outside = old / "short_out.replay"
    for p in (inside, outside):
        p.write_bytes(ZEROS)
    con = db.connect(tmp_path / brand.DB_NAME)
    _skip(con, inside, "too short: 105s < 180s")
    _skip(con, outside, "too short: 105s < 180s")
    con.close()
    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)
    assert [e[1:3] for e in events if e[0] == "process"] == [("short_in.replay", False)], events
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        rows = dict(con.execute("SELECT path, reason FROM replays WHERE path = ?", (str(outside),)).fetchall())
        assert rows == {str(outside): "too short: 105s < 180s"}, "outside short skip row stays"
        assert _meta(con, f"short_requeued:{outside}") is None, "outside short skip gets no meta key"
        assert _meta(con, f"short_requeued:{inside}") == "1"
    finally:
        con.close()


# A fresh fetched replay skipped as too short (>= 90 s) in a ready run (or with no run) is freed at the same
# watch start and read once as a historical file (outputs=False, media=False, never taken as a new file by
# Watcher). One in a run not yet ready stays untouched with no meta key until a later start sees the run ready.
def test_watch_start_queues_fresh_fetched_short_skips_as_historical(tmp_path, monkeypatch, support):
    from datetime import datetime, timedelta
    folder = tmp_path / "demos"
    folder.mkdir()
    support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)  # first start: schema, parser version
    now = datetime.now().astimezone()
    no_run = folder / "NORUN001.replay"
    ready_file = folder / "READY001.replay"
    active_file = folder / "ACTIVE001.replay"
    for p in (no_run, ready_file, active_file):
        p.write_bytes(ZEROS)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for p in (no_run, ready_file, active_file):
            _skip(con, p, "too short: 120s < 180s")
        # Run 1 (ready): started 2 h ago; ready_file fetched 1 h ago inside it.
        # no_run fetched 3 h ago before any run; active_file fetched 5 min ago in Run 2 (fetching, not yet ready).
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ((now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=1, minutes=10)).isoformat(),
                     "ready"))
        run2_id = con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
            ((now - timedelta(minutes=10)).isoformat(), (now - timedelta(minutes=6)).isoformat(),
             "fetching")).lastrowid
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("NORUN001", (now - timedelta(hours=3)).isoformat(), str(no_run)))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("READY001", (now - timedelta(hours=1)).isoformat(), str(ready_file)))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("ACTIVE001", (now - timedelta(minutes=5)).isoformat(), str(active_file)))
        con.commit()
        fresh = watcher._fresh_fetched(con)
        assert {"norun001.replay", "ready001.replay", "active001.replay"} <= fresh, fresh
    finally:
        con.close()

    def spy_setup(mp, events):
        real_loop = watcher._loop
        real_watched = watcher._process_watched

        def wrap_loop(cfg, c, fld, w, poll_s, panel, retry_newest, historical=None, *a, **k):
            events.append(("sets", set(w.known), set(historical or ())))
            return real_loop(cfg, c, fld, w, poll_s, panel, retry_newest, historical, *a, **k)

        def wrap_watched(cfg, c, path, w, *a, **k):
            events.append(("watched", Path(path).name))
            return real_watched(cfg, c, path, w, *a, **k)

        mp.setattr(watcher, "_loop", wrap_loop)
        mp.setattr(watcher, "_process_watched", wrap_watched)

    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup=spy_setup)
    sets = [e for e in events if e[0] == "sets"]
    assert len(sets) == 1, sets
    known0, hist0 = sets[0][1], sets[0][2]
    assert str(ready_file) not in known0 and str(ready_file) in hist0
    assert str(no_run) not in known0 and str(no_run) in hist0
    assert str(active_file) in known0 and str(active_file) not in hist0
    assert [e for e in events if e[0] == "watched"] == [], events
    processed = sorted(e[1:] for e in events if e[0] == "process")
    assert processed == [("NORUN001.replay", False, len(ZEROS), False),
                         ("READY001.replay", False, len(ZEROS), False)], events
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        assert _replays(con) == [("ACTIVE001.replay", "skipped", "too short: 120s < 180s")]
        assert _meta(con, f"short_requeued:{ready_file}") == "1"
        assert _meta(con, f"short_requeued:{no_run}") == "1"
        assert _meta(con, f"short_requeued:{active_file}") is None
        # Later start once Run 2 is ready: active_file is freed and read once as historical.
        # ready_file skipped again stays untouched because its meta key is already set.
        con.execute("UPDATE rl_sessions SET state = 'ready' WHERE id = ?", (run2_id,))
        _skip(con, ready_file, "too short: 120s < 180s")
        _skip(con, no_run, "too short: 120s < 180s")
        con.commit()
    finally:
        con.close()

    events2 = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup=spy_setup)
    assert [e for e in events2 if e[0] == "watched"] == [], events2
    assert [e[1:] for e in events2 if e[0] == "process"] == [
        ("ACTIVE001.replay", False, len(ZEROS), False)], events2
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        assert _replays(con) == [("NORUN001.replay", "skipped", "too short: 120s < 180s"),
                                 ("READY001.replay", "skipped", "too short: 120s < 180s")]
        assert _meta(con, f"short_requeued:{active_file}") == "1"
    finally:
        con.close()


# Closed runs in state 'empty' or 'error' never become 'ready': a short skip (>= 90 s) fetched in such a run is
# freed and enters `historical` once, while one fetched in 'fetching' or 'analysing' stays untouched. _fresh_fetched
# keeps a file whose run is not closed, or that was fetched within 24 h: a file of an ended 'empty' run fetched 48 h
# ago is history, so startup_unknown queues it; one of an 'error' run fetched 1 h ago is still fresh.
def test_watch_start_queues_short_skips_of_empty_and_error_runs_once(tmp_path, monkeypatch, support):
    from datetime import datetime, timedelta
    folder = tmp_path / "demos"
    folder.mkdir()
    support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)  # first start: schema, parser version
    now = datetime.now().astimezone()
    empty_file = folder / "EMPTY001.replay"
    error_file = folder / "ERROR001.replay"
    fetch_file = folder / "FETCH001.replay"
    analyse_file = folder / "ANALYSE1.replay"
    for p in (empty_file, error_file, fetch_file, analyse_file):
        p.write_bytes(ZEROS)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for p in (empty_file, error_file, fetch_file, analyse_file):
            _skip(con, p, "too short: 120s < 180s")
        # empty_file is >24 h old in a closed run, so it is not fresh; error_file is fresh by its 1 h age only.
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ((now - timedelta(hours=49)).isoformat(), (now - timedelta(hours=48, minutes=30)).isoformat(),
                     "empty"))
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ((now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=1, minutes=30)).isoformat(),
                     "error"))
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ((now - timedelta(minutes=20)).isoformat(), (now - timedelta(minutes=15)).isoformat(),
                     "fetching"))
        analyse_run_id = con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
            ((now - timedelta(minutes=10)).isoformat(), (now - timedelta(minutes=6)).isoformat(),
             "analysing")).lastrowid
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("EMPTY001", (now - timedelta(hours=48)).isoformat(), str(empty_file)))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("ERROR001", (now - timedelta(hours=1)).isoformat(), str(error_file)))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("FETCH001", (now - timedelta(minutes=14)).isoformat(), str(fetch_file)))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("ANALYSE1", (now - timedelta(minutes=5)).isoformat(), str(analyse_file)))
        con.commit()
        fresh = watcher._fresh_fetched(con)
        assert {"error001.replay", "fetch001.replay", "analyse1.replay"} <= fresh, fresh
        assert "empty001.replay" not in fresh, fresh
        assert {Path(p).name for p in watcher.startup_unknown(folder, set(), con)} == {"EMPTY001.replay"}
    finally:
        con.close()

    def spy_setup(mp, events):
        real_loop = watcher._loop
        real_watched = watcher._process_watched

        def wrap_loop(cfg, c, fld, w, poll_s, panel, retry_newest, historical=None, *a, **k):
            events.append(("sets", set(w.known), set(historical or ())))
            return real_loop(cfg, c, fld, w, poll_s, panel, retry_newest, historical, *a, **k)

        def wrap_watched(cfg, c, path, w, *a, **k):
            events.append(("watched", Path(path).name))
            return real_watched(cfg, c, path, w, *a, **k)

        mp.setattr(watcher, "_loop", wrap_loop)
        mp.setattr(watcher, "_process_watched", wrap_watched)

    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup=spy_setup)
    sets = [e for e in events if e[0] == "sets"]
    assert len(sets) == 1, sets
    known0, hist0 = sets[0][1], sets[0][2]
    for freed in (empty_file, error_file):
        assert str(freed) not in known0 and str(freed) in hist0, (freed.name, known0, hist0)
    for held in (fetch_file, analyse_file):
        assert str(held) in known0 and str(held) not in hist0, (held.name, known0, hist0)
    assert [e for e in events if e[0] == "watched"] == [], events
    processed = sorted(e[1:] for e in events if e[0] == "process")
    assert processed == [("EMPTY001.replay", False, len(ZEROS), False),
                         ("ERROR001.replay", False, len(ZEROS), False)], events
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        assert _replays(con) == [("ANALYSE1.replay", "skipped", "too short: 120s < 180s"),
                                 ("FETCH001.replay", "skipped", "too short: 120s < 180s")]
        assert _meta(con, f"short_requeued:{empty_file}") == "1"
        assert _meta(con, f"short_requeued:{error_file}") == "1"
        assert _meta(con, f"short_requeued:{fetch_file}") is None
        assert _meta(con, f"short_requeued:{analyse_file}") is None
        # During start 1's loop, advance_sessions closes the analysing run (no games/pending) to 'empty'.
        assert con.execute("SELECT state FROM rl_sessions WHERE id = ?", (analyse_run_id,)).fetchone()[0] == "empty"
        # Second start: empty_file and error_file skipped again stay untouched (freed at most once); fetch_file
        # (still 'fetching') stays untouched; analyse_file (whose run is now 'empty') is freed once.
        _skip(con, empty_file, "too short: 120s < 180s")
        _skip(con, error_file, "too short: 120s < 180s")
        con.commit()
    finally:
        con.close()

    events2 = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup=spy_setup)
    assert [e for e in events2 if e[0] == "watched"] == [], events2
    assert [e[1:] for e in events2 if e[0] == "process"] == [
        ("ANALYSE1.replay", False, len(ZEROS), False)], events2
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        assert _replays(con) == [("EMPTY001.replay", "skipped", "too short: 120s < 180s"),
                                 ("ERROR001.replay", "skipped", "too short: 120s < 180s"),
                                 ("FETCH001.replay", "skipped", "too short: 120s < 180s")]
        assert _meta(con, f"short_requeued:{analyse_file}") == "1"
        assert _meta(con, f"short_requeued:{fetch_file}") is None
    finally:
        con.close()


# _requeue_short rolls back cleanly on a locked database (no raise, no row deleted, no meta key) and
# tolerates malformed timestamps in rl_sessions / fetched_replays.
def test_short_requeue_locked_db_and_malformed_timestamps(tmp_path, capsys):
    from datetime import datetime, timedelta
    folder = tmp_path / "demos"
    folder.mkdir()
    now = datetime.now().astimezone()
    p_ready = folder / "LOCKED1.replay"
    p_bad_ts = folder / "BADTS1.replay"
    for p in (p_ready, p_bad_ts):
        p.write_bytes(ZEROS)
    con = db.connect(tmp_path / brand.DB_NAME, timeout=0.05)
    holder = sqlite3.connect(tmp_path / brand.DB_NAME, timeout=0.05)
    try:
        _skip(con, p_ready, "too short: 120s < 180s")
        _skip(con, p_bad_ts, "too short: 120s < 180s")
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ("not-a-timestamp", None, "analysing"))
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ((now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=1)).isoformat(), "ready"))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("LOCKED1", (now - timedelta(hours=1)).isoformat(), str(p_ready)))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    ("BADTS1", "not-a-timestamp", str(p_bad_ts)))
        con.commit()
        holder.execute("BEGIN IMMEDIATE")
        capsys.readouterr()
        assert watcher._requeue_short(con, folder) == set()
        assert "replays: short requeue failed: OperationalError: " in capsys.readouterr().out
        holder.rollback()
        assert _replays(con) == [("BADTS1.replay", "skipped", "too short: 120s < 180s"),
                                 ("LOCKED1.replay", "skipped", "too short: 120s < 180s")]
        assert _meta(con, f"short_requeued:{p_ready}") is None
        assert watcher._requeue_short(con, folder) == {str(p_ready), str(p_bad_ts)}
        assert _replays(con) == []
        assert _meta(con, f"short_requeued:{p_ready}") == "1"
        assert _meta(con, f"short_requeued:{p_bad_ts}") == "1"
    finally:
        holder.close()
        con.close()
