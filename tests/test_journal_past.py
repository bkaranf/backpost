"""The past entries of the Journal page (journal.past, Api.journal_past): the saved entries of closed play sessions, three
on a page, newest first.

The owner's rules for the list are the source of each test: incomplete entries show; the open session, a future one and
another account's never do; "None", "Not set" and an unknown result stay apart; each session of one date has its own row
and a session past midnight keeps the date it started on; a page does not move when a session closes; the read changes
nothing and says nothing of an entry in the log; a Journal that is off reads nothing."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_journal_stats import NOW, OWNER, _game, _session, con  # noqa: F401 (con: a fixture)

from backpost import app_engine, db, journal


def _ids(page: dict) -> list[int]:
    return [r["session"] for r in page["rows"]]


def _all(con) -> list[int]:  # noqa: F811
    """Every listed session, by the Older presses a player makes."""
    page = journal.past(con, now=NOW)
    ids = _ids(page)
    while page["older"]:
        page = journal.past(con, ids[-1], "older", NOW)
        ids += _ids(page)
    return ids


def _run(con, start: datetime, end: datetime | None) -> int:  # noqa: F811
    return con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                       (start.isoformat(timespec="seconds"), end and end.isoformat(timespec="seconds"))).lastrowid


def _day_entry(con, day: str) -> None:  # noqa: F811
    """An entry of the time before play sessions had their own: mood 4, 7.5 h, no substances."""
    con.execute("INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) VALUES (?, 4, 15, 0, ?)",
                (day, f"{day}T09:00:00+00:00"))


def test_a_page_holds_three_entries_with_their_ranked_results(con):  # noqa: F811
    # Nov 26: complete, no games. Nov 25: no entry, so not listed. Nov 24: a mood only.
    first = journal.past(con, now=NOW)
    assert (first["newer"], first["older"]) == (False, True)
    keys = ("session", "mood", "sleep", "substances", "complete", "games", "wins", "losses", "mmr_games", "mmr_text")
    assert [tuple(r[k] for k in keys) for r in first["rows"]] == [
        (7, 3, 7, [], True, 0, 0, 0, 0, None),
        (5, 3, None, None, False, 3, 3, 0, 3, "+30"),
        (4, 1, 5.5, [], True, 5, 0, 5, 5, "−50"),
    ]
    starts = [datetime.fromisoformat(r["started_at"]) for r in first["rows"]]
    assert starts == [datetime.fromisoformat(f"2026-11-{d}T12:00:00+00:00") for d in (26, 24, 23)]
    assert starts[0].utcoffset() == starts[0].replace(tzinfo=None).astimezone().utcoffset()  # the local time
    second = journal.past(con, 4, "older", NOW)
    assert (second["newer"], second["older"]) == (True, False)
    assert [tuple(r[k] for k in keys) for r in second["rows"]] == [
        (3, 5, 8, ["Caffeine", "Medication"], True, 5, 3, 2, 5, "+14"),
        (2, 5, 6.5, ["Caffeine"], True, 5, 4, 1, 5, "+36"),
        (1, 5, 8, [], True, 5, 5, 0, 5, "+50"),
    ]


def test_a_rating_change_the_history_lacks_is_unknown_and_not_zero(con):  # noqa: F811
    con.execute("DELETE FROM psynet_matches WHERE started_at LIKE '2026-11-23%'")
    con.execute("DELETE FROM psynet_matches WHERE guid IN (SELECT match_guid FROM games WHERE played_at LIKE "
                "'2026-11-24%' ORDER BY played_at DESC LIMIT 1)")
    rows = {r["session"]: r for r in journal.past(con, now=NOW)["rows"]}
    assert (rows[4]["games"], rows[4]["losses"], rows[4]["mmr_games"], rows[4]["mmr_text"]) == (5, 5, 0, None)
    assert (rows[5]["games"], rows[5]["mmr_games"], rows[5]["mmr_text"]) == (3, 2, "+20")


def test_open_future_cleared_and_foreign_sessions_are_not_listed(con):  # noqa: F811
    assert _all(con) == [7, 5, 4, 3, 2, 1]
    running = _run(con, NOW - timedelta(hours=1), None)
    ahead = _run(con, NOW + timedelta(days=1), NOW + timedelta(days=1, hours=1))
    for sid in (running, ahead):
        journal.save(con, journal.session_key(sid), "mood", 4)
    # Nov 24: its one field is cleared, and the old entry of that date must not come up in its place
    _day_entry(con, "2026-11-24")
    journal.save(con, "s:5", "mood", None)
    # Nov 23: every game is another account's
    con.execute("UPDATE games SET player_id = 'Epic:other' WHERE played_at LIKE '2026-11-23%'")
    con.execute("UPDATE psynet_matches SET account_id = 'Epic:other' WHERE started_at LIKE '2026-11-23%'")
    assert _all(con) == [7, 3, 2, 1]
    con.execute("UPDATE rl_sessions SET ended_at = ? WHERE id = ?", (NOW.isoformat(timespec="seconds"), running))
    assert _all(con) == [running, 7, 3, 2, 1]


def _listed_match(con, account: str, start: str, seconds: int) -> None:  # noqa: F811
    con.execute("INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, won, mmr, prev_mmr, "
                "entry, first_seen, last_seen) VALUES (?, ?, ?, 11, ?, ?, 1, 1010, 1000, '{}', ?, ?)",
                (start, start, account, start, seconds, start, start))


def test_a_foreign_match_belongs_to_the_session_it_ends_in(con):  # noqa: F811
    """The rule of the counted games. Nov 26 runs from 12:00 to 14:00 UTC and has no other match."""
    _listed_match(con, "Epic:other", "2026-11-26T13:59:00+00:00", 300)  # ends at 14:04: in no session
    assert _all(con)[0] == 7
    _listed_match(con, "Epic:other", "2026-11-26T11:57:00+00:00", 300)  # ends at 12:02
    assert _all(con) == [5, 4, 3, 2, 1]


def test_an_old_day_entry_shows_on_each_session_that_started_that_day(con):  # noqa: F811
    """Two sessions of one date, the second past midnight; the entry of a date with no session has none to open."""
    late = datetime(2026, 11, 18, 23, 30).astimezone()
    noon = _run(con, late - timedelta(hours=11), late - timedelta(hours=10))
    night = _run(con, late, late + timedelta(hours=2))
    for day in ("2026-11-17", "2026-11-18"):
        _day_entry(con, day)
    _game(con, 19, 0, True)
    after = (late + timedelta(hours=1)).astimezone(timezone.utc)
    con.execute("UPDATE games SET played_at = ? WHERE id = (SELECT MAX(id) FROM games)",
                (after.strftime("%Y-%m-%d %H-%M-%S"),))
    page = journal.past(con, 1, "older", NOW)
    assert [(r["session"], r["started_at"][:16], r["mood"], r["sleep"], r["games"]) for r in page["rows"]] == [
        (night, "2026-11-18T23:30", 4, 7.5, 1), (noon, "2026-11-18T12:30", 4, 7.5, 0)]
    assert _all(con)[-3:] == [1, night, noon]


def test_a_page_stays_on_its_sessions_when_another_one_closes(con):  # noqa: F811
    assert _ids(journal.past(con, 4, "older", NOW)) == [3, 2, 1]
    new = int(_session(con, 27, 9).split(":")[1])
    journal.save(con, journal.session_key(new), "sleep", 6)
    assert _ids(journal.past(con, 3, "at", NOW)) == [3, 2, 1]
    assert _ids(journal.past(con, 3, "newer", NOW)) == [7, 5, 4]
    # one newer session is a page of its own, so Older comes back to the page the player left and no row shows twice
    newest = journal.past(con, 7, "newer", NOW)
    assert (_ids(newest), newest["newer"], newest["older"]) == ([new], False, True)
    assert _ids(journal.past(con, new, "older", NOW)) == [7, 5, 4]
    # the last session has no older page, and a session that is gone falls back to the newest page
    assert _ids(journal.past(con, 1, "older", NOW)) == [1]
    assert _ids(journal.past(con, 999, "older", NOW)) == [new, 7, 5]


# ---------------------------------------------------------------- the app's call

class Api(app_engine.JournalApi):
    def __init__(self, path, enabled=True, account=OWNER):
        self.path = path
        self._journal_now = lambda: NOW
        self._cfg = SimpleNamespace(
            journal_enabled=enabled, journal_reminders=True,
            player_id=account, player_ids=[account] if account else [],
        )

    def _db_path(self):
        return str(self.path)

    def _cfg_or_none(self):
        return self._cfg


@pytest.fixture
def path(con, tmp_path):  # noqa: F811
    return tmp_path / "backpost.db"


def _tables(con) -> dict:  # noqa: F811
    names = [n for (n,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {n: [tuple(r) for r in con.execute(f'SELECT * FROM "{n}"')] for n in names}


def test_the_call_answers_a_page_and_changes_nothing(path, con):  # noqa: F811
    before = _tables(con)
    api = Api(path)
    out = api.journal_past(4, "older")
    assert (out["ok"], out["enabled"], _ids(out)) == (True, True, [3, 2, 1])
    assert out["games_mark"] == api.journal_today()["games_mark"]  # the open page compares the two at each poll
    assert _tables(con) == before


def test_before_the_first_replay_the_account_picked_in_setup_is_the_owner(path, con):  # noqa: F811
    """Listed matches alone: Nov 23 is another account's, and so is one of the three of Nov 24."""
    con.execute("DELETE FROM games")
    con.execute("UPDATE psynet_matches SET account_id = 'Epic:other' WHERE started_at LIKE '2026-11-23%'")
    con.execute("UPDATE psynet_matches SET account_id = 'Epic:other' WHERE guid = (SELECT guid FROM psynet_matches "
                "WHERE started_at LIKE '2026-11-24%' LIMIT 1)")
    con.commit()
    out = Api(path).journal_past()
    assert [(r["session"], r["games"], r["mmr_text"]) for r in out["rows"]] == [(7, 0, None), (5, 2, "+20"), (3, 5, "+14")]
    # no account picked either: nobody's matches are known as the player's, so their sessions stay out
    assert _ids(Api(path, account="").journal_past()) == [7]


def test_a_replay_stored_during_the_read_mixes_no_accounts(path, con, monkeypatch):  # noqa: F811
    """Thirty games of another account come between the filter and the totals and make it the one with the most games."""
    con.commit()
    before = Api(path, account="").journal_past()
    real, last = journal._games_and_days, con.execute("SELECT MAX(id) FROM games").fetchone()[0]

    def late(*args, **kwargs):
        monkeypatch.setattr(journal, "_games_and_days", real)
        for k in range(30):
            _game(con, 23, k % 10, True)
        con.execute("UPDATE games SET player_id = 'Epic:other' WHERE id > ?", (last,))
        con.commit()
        return real(*args, **kwargs)

    monkeypatch.setattr(journal, "_games_and_days", late)
    assert Api(path, account="").journal_past() == before
    assert [r["games"] for r in Api(path, account="").journal_past()["rows"]] != [r["games"] for r in before["rows"]]  # it was stored


def test_no_database_and_no_entry_are_an_empty_page(tmp_path):
    empty = {"rows": [], "newer": False, "older": False}
    missing = tmp_path / "none.db"
    out = Api(missing).journal_past()
    assert (out["ok"], {k: out[k] for k in empty}) == (True, empty)
    assert not missing.exists()
    db.connect(tmp_path / "new.db", backup_dir=tmp_path / "bk2").close()
    out = Api(tmp_path / "new.db").journal_past()
    assert (out["ok"], {k: out[k] for k in empty}) == (True, empty)


def test_a_journal_that_is_off_opens_no_database(path, monkeypatch):
    opened = []
    real = journal.open_read
    monkeypatch.setattr(journal, "open_read", lambda *a, **kw: opened.append(a) or real(*a, **kw))
    off = Api(path, enabled=False).journal_past()
    assert (off["ok"], off["enabled"], off["rows"], opened) == (True, False, [], [])
    assert Api(path).journal_past()["rows"] and len(opened) == 1


def test_a_failed_read_says_so_and_logs_no_entry(path, con, capfd, caplog):  # noqa: F811
    journal.add_name(con, "Matcha")
    matcha = next(x["id"] for x in journal.names(con) if x["name"] == "Matcha")
    journal.save(con, "s:7", "substances", [matcha])
    con.commit()
    assert Api(path).journal_past()["rows"][0]["substances"] == ["Matcha"]
    con.execute("ALTER TABLE journal_day_names RENAME TO away")
    con.commit()
    out = Api(path).journal_past()
    assert out == {"ok": False, "code": "read", "message": journal.READ_FAULT}
    logged = "".join(capfd.readouterr()) + caplog.text
    assert "journal read" in logged and "Matcha" not in logged
