"""The Progress answer says while the newest match of the playlist waits for its stat rows (approved repair: the open page
asks again until the stats are there, for a limited time, with no added read). The pipeline stores a match with its
'replay' rows; the site rows and the parser's rows follow, each source in one write."""
from datetime import timedelta, timezone

import pytest

import helpers_progress_page as hist
from backpost import brand, db, progress, replay_stats, site_stats

SITE, PARSER = site_stats.SOURCE, replay_stats.SOURCE


@pytest.fixture
def store(tmp_path):
    """(con, stored) over the made-up history. stored(playlist id, minutes, *sources): the newest match of the playlist
    was stored `minutes` ago and has no rows of `sources` yet. It returns the write that puts the rows of one back."""
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)

    def stored(pid, minutes, *sources):
        newest = progress._stat_games(con, pid, hist.OWNER)[-1]
        at = hist.NOW.astimezone(timezone.utc) - timedelta(minutes=minutes)
        con.execute("UPDATE games SET parsed_at = ? WHERE id = ?", (at.isoformat(), newest["game_id"]))
        rows = {}
        for source in sources:
            where = (newest["key"], source)
            rows[source] = con.execute("SELECT * FROM stat_values WHERE match_key = ? AND source = ?", where).fetchall()
            assert rows[source]
            con.execute("DELETE FROM stat_values WHERE match_key = ? AND source = ?", where)
        db.bump_stat_values_rev(con)
        con.commit()

        def write(source):
            con.executemany(f"INSERT INTO stat_values VALUES ({', '.join('?' * len(rows[source][0]))})",
                            [tuple(r) for r in rows[source]])
            db.bump_stat_values_rev(con)
            con.commit()
        return write

    yield con, stored
    con.close()


def _wait(con, playlist="2v2", now=hist.NOW):
    return progress.progress(con, playlist, "90d", now=now)["stats_wait"]


@pytest.mark.parametrize("first, second", [(SITE, PARSER), (PARSER, SITE)])
def test_the_newest_match_waits_until_both_later_writes_are_in(store, first, second):
    con, stored = store
    write = stored(11, 1, SITE, PARSER)
    seen = [_wait(con)]
    write(first)
    seen.append(_wait(con))
    write(second)
    assert seen[0] < seen[1] < 13, seen
    assert _wait(con) is None


def test_a_match_with_no_stat_row_yet_waits_too(store):
    con, stored = store
    stored(11, 1, "replay", SITE, PARSER)
    assert _wait(con) == 0


def test_a_wait_of_one_playlist_is_no_wait_of_another(store):
    con, stored = store
    stored(11, 1, SITE, PARSER)
    assert _wait(con) is not None and _wait(con, "3v3") is None


def test_a_match_that_never_gets_its_rows_ends_the_wait_after_ten_minutes(store):
    con, stored = store
    stored(11, 0, SITE, PARSER)
    at = [_wait(con, now=hist.NOW + timedelta(minutes=m)) is not None for m in (0, 9.9, 10, 60 * 24)]
    assert at == [True, True, False, False]


def test_a_clock_set_back_does_not_make_the_wait_longer(store):
    con, stored = store
    stored(11, -60, SITE, PARSER)
    assert _wait(con) is None


def test_a_stat_without_a_value_is_no_wait(store):
    """A match with no powerslide has no average powerslide time, however long the page waits."""
    con, stored = store
    stored(11, 1)
    con.execute("DELETE FROM stat_values WHERE stat_key = 'powerslide.total_duration'")
    con.commit()
    assert _wait(con) is None


def test_the_wait_adds_no_read_for_a_match_that_has_its_rows(store):
    """The answer without the wait's own step runs the same reads."""
    con, stored = store
    stored(11, 1)

    def reads():
        progress.clear_cache()
        ran = []
        con.set_trace_callback(ran.append)
        _wait(con)
        con.set_trace_callback(None)
        return ran
    reads()  # fills the caches that clear_cache leaves alone
    with_step = reads()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(progress, "_stats_wait", lambda *a: None)
        assert with_step == reads() and with_step
