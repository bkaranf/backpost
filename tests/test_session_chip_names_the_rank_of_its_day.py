"""The rank chip of an older session names the rank of that day (approved repair of a reported fault), also after a
promotion. Its reading is stored with Rocket League's own tier; a reading typed in by hand has none."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import app, brand, db

ME = "Epic:" + "a" * 32  # a made-up id
OCTOBER = datetime(2026, 10, 5, 18, 0, tzinfo=timezone.utc)
DIAMOND_1, CHAMPION_1 = 13, 16  # PsyNet tiers


@pytest.fixture
def con(tmp_path):
    made = db.connect(tmp_path / brand.DB_NAME)
    yield made
    made.close()


def session(con, start, before, after, tier, guid):
    """A closed two-hour run with one 3v3 win, and the readings of 3v3 before and after it."""
    run = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                      (start.isoformat(), (start + timedelta(hours=2)).isoformat())).lastrowid
    for minutes, value in ((-1, before), (121, after)):
        con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
                    "VALUES (13, ?, ?, ?, ?, ?, ?)",
                    (value, (start + timedelta(minutes=minutes)).isoformat(), "psynet" if tier else "manual", ME, tier,
                     0 if tier else None))
    db.insert_match(con, guid, (start + timedelta(minutes=30)).isoformat(), "3v3", 13, 3, 1, 1, "win", "rules", ME)
    con.commit()
    return run


def chip(con, run, tmp_path):
    cfg = SimpleNamespace(player_id=ME, player_ids=[ME], data_dir=str(tmp_path), db_path=tmp_path / brand.DB_NAME)
    (card,) = app.session_detail(con, run, tmp_path, cfg)["mmr"]
    return card["rank_label"], card["band_label"], card["tier"], card["after"]


def test_the_chip_of_an_older_session_keeps_its_rank_after_a_promotion(con, tmp_path):
    older = session(con, OCTOBER, 900, 909, DIAMOND_1, "A" * 32)
    newer = session(con, OCTOBER + timedelta(days=70), 1190, 1200, CHAMPION_1, "B" * 32)
    assert chip(con, older, tmp_path) == ("Diamond I", "Diamond", DIAMOND_1, 909)
    assert chip(con, newer, tmp_path) == ("Champion I", "Champion", CHAMPION_1, 1200)


def test_a_reading_without_a_tier_gives_the_rank_of_its_own_mmr(con, tmp_path):
    older = session(con, OCTOBER, 900, 909, None, "A" * 32)
    session(con, OCTOBER + timedelta(days=70), 1190, 1200, CHAMPION_1, "B" * 32)
    assert chip(con, older, tmp_path) == ("Diamond", "Diamond", None, 909)
