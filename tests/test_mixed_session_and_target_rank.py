"""Mixed-session per-mode comparison and player-chosen target rank across Session, Progress and the report sheet."""
import json

import pytest

from backpost import app_settings, config, db, debrief, stat_list, stat_views
from helpers_stat_views import at, game

HIGH_AIR = "movement.percent_high_air"
SUPERSONIC = "movement.percent_supersonic_speed"
POWERSLIDES = "movement.count_powerslide"


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    stat_views._CACHE.clear()
    yield c
    c.close()


def _write_baseline(tmp_path, monkeypatch, playlists: dict):
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps({"playlists": playlists}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    stat_list._BETTER_CACHE.clear()
    return path


def _set_rank(con, playlist_id: int, mmr: int, tier: int):
    db.insert_mmr(con, playlist_id, mmr, tier=tier, division=1)
    con.commit()


def test_owner_summary_mixed_session_splits_by_mode_with_own_baseline(con, tmp_path, monkeypatch):
    """Home and Session owner_summary split a mixed 2v2+3v3 session into one block per mode with its own rank."""
    _write_baseline(tmp_path, monkeypatch, {
        "11": {
            "champion": {"n_replays": 200, "stats": {
                SUPERSONIC: {"median": 13.0, "p25": 11.0, "p75": 15.0, "n": 200},
                HIGH_AIR: {"median": 4.1, "p25": 3.0, "p75": 5.0, "n": 200},
            }},
        },
        "13": {
            "diamond": {"n_replays": 200, "stats": {
                SUPERSONIC: {"median": 9.0, "p25": 7.0, "p75": 11.0, "n": 200},
                HIGH_AIR: {"median": 3.1, "p25": 2.0, "p75": 4.0, "n": 200},
            }},
        },
    })
    _set_rank(con, 11, 1500, 17)  # Champion in 2v2
    _set_rank(con, 13, 1000, 14)  # Diamond in 3v3

    ids_2v2 = [
        game(con, at(hours=5 - i * 0.2), {SUPERSONIC: 17.0, HIGH_AIR: 3.5}, playlist=11, n=10 + i)
        for i in range(3)
    ]
    ids_3v3 = [
        game(con, at(hours=2 - i * 0.2), {SUPERSONIC: 13.0, HIGH_AIR: 3.2}, playlist=13, n=20 + i)
        for i in range(2)
    ]

    single = stat_list.owner_summary(con, ids_2v2, averages=True)
    assert "by_mode" not in single
    assert single["games"] == 3

    mixed = stat_list.owner_summary(con, ids_2v2 + ids_3v3, averages=True)
    assert mixed["games"] == 5
    by_mode = mixed["by_mode"]
    assert [b["mode"] for b in by_mode] == ["2v2", "3v3"]
    assert [b["games"] for b in by_mode] == [3, 2]
    assert by_mode[0]["values"][SUPERSONIC] == pytest.approx(17.0)
    assert by_mode[1]["values"][SUPERSONIC] == pytest.approx(13.0)
    assert by_mode[0]["baseline"][SUPERSONIC] == pytest.approx(13.0)
    assert by_mode[1]["baseline"][SUPERSONIC] == pytest.approx(9.0)
    assert "2v2" in (by_mode[0]["baseline_label"] or "")
    assert "3v3" in (by_mode[1]["baseline_label"] or "")


def test_session_usual_and_games_mixed_session_return_one_block_per_mode(con, tmp_path, monkeypatch):
    """Session usual and per-game tables return one block per mode in a mixed session, counting every game."""
    _write_baseline(tmp_path, monkeypatch, {
        "11": {
            "champion": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 4.0, "p25": 3.0, "p75": 5.0, "n": 200}}},
            "ssl": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 6.0, "p25": 5.0, "p75": 7.0, "n": 200}}},
        },
        "13": {
            "diamond": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 3.0, "p25": 2.0, "p75": 4.0, "n": 200}}},
            "ssl": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 5.0, "p25": 4.0, "p75": 6.0, "n": 200}}},
        },
    })
    _set_rank(con, 11, 1500, 17)
    _set_rank(con, 13, 1000, 14)

    for i in range(12):
        game(con, at(days=2 + i), {HIGH_AIR: 3.0 + (i % 2) * 0.4}, playlist=11, n=100 + i)
        game(con, at(days=2 + i, hours=1), {HIGH_AIR: 2.0 + (i % 2) * 0.4}, playlist=13, n=200 + i)

    ids_2v2 = [game(con, at(hours=4 - i * 0.2), {HIGH_AIR: 4.5}, playlist=11, n=300 + i) for i in range(3)]
    ids_3v3 = [game(con, at(hours=2 - i * 0.2), {HIGH_AIR: 3.5}, playlist=13, n=400 + i) for i in range(2)]

    usual = stat_views.session_usual(con, ids_2v2 + ids_3v3)
    assert usual is not None
    modes = usual["modes"]
    assert [m["mode"] for m in modes] == ["2v2", "3v3"]
    assert [m["games"] for m in modes] == [3, 2]
    assert all(m["left_out"] == [] for m in modes)
    assert modes[0]["rows"][0]["ssl_text"] == "6%"
    assert modes[1]["rows"][0]["ssl_text"] == "5%"

    per_game = stat_views.session_games(con, ids_2v2 + ids_3v3)
    assert per_game is not None
    gmodes = per_game["modes"]
    assert [m["mode"] for m in gmodes] == ["2v2", "3v3"]
    assert [len(m["games"]) for m in gmodes] == [3, 2]


def test_target_rank_defaults_to_ssl_and_persists_whole_ranks_only(tmp_path):
    """Target rank defaults to SSL, persists whole ranks into config.yaml, rejects sub-tiers, and is not in Settings."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("player_ids: ['owner-1']\n", encoding="utf-8")

    assert config.load(cfg_path, quiet=True).target_rank == "ssl"
    assert "target_rank" not in app_settings.FORM_KEYS

    bad = app_settings.save_target_rank(cfg_path, "champion-2")
    assert bad["ok"] is False
    assert config.load(cfg_path, quiet=True).target_rank == "ssl"

    saved = app_settings.save_target_rank(cfg_path, "grand-champion")
    assert saved == {"ok": True, "target_rank": "grand-champion", "label": "Grand Champion"}
    assert config.load(cfg_path, quiet=True).target_rank == "grand-champion"


def test_session_progress_and_sheet_compare_against_chosen_target_rank(con, tmp_path, monkeypatch):
    """Session, Progress and the post-game report sheet grade moves and labels against the chosen target rank."""
    _write_baseline(tmp_path, monkeypatch, {
        "11": {
            "champion": {"n_replays": 200, "stats": {
                HIGH_AIR: {"median": 20.0, "p25": 18.0, "p75": 22.0, "n": 200},
            }},
            "grand-champion": {"n_replays": 200, "stats": {
                HIGH_AIR: {"median": 30.0, "p25": 28.0, "p75": 32.0, "n": 200},
            }},
            "ssl": {"n_replays": 200, "stats": {
                HIGH_AIR: {"median": 50.0, "p25": 48.0, "p75": 52.0, "n": 200},
            }},
        },
    })
    _set_rank(con, 11, 1500, 17)

    # Usual mean = 35% (sd = 1%). Session/game = 32% (moved DOWN: away from SSL 50%, toward Grand Champion 30%).
    for i in range(12):
        game(con, at(days=2 + i), {HIGH_AIR: 34.0 if i % 2 == 0 else 36.0}, playlist=11, n=10 + i)
    gid = game(con, at(hours=1), {HIGH_AIR: 32.0}, playlist=11, n=50)

    # Default target (SSL): 32% moved away from SSL (50%)
    u_ssl = stat_views.session_usual(con, [gid])
    assert u_ssl["target"] == {"key": "ssl", "label": "SSL"}
    assert u_ssl["rows"][0]["change_side"] == "away"
    assert u_ssl["rows"][0]["ssl_text"] == "50%"

    # Chosen target (Grand Champion): 32% moved toward Grand Champion (30%)
    u_gc = stat_views.session_usual(con, [gid], target_rank="grand-champion")
    assert u_gc["target"] == {"key": "grand-champion", "label": "Grand Champion"}
    assert u_gc["rows"][0]["change_side"] == "toward"
    assert u_gc["rows"][0]["ssl_text"] == "30%"
    assert u_gc["rows"][0]["ssl_word"] == "Higher"
    assert any(s["label"] == "Toward Grand Champion" for s in u_gc["sorts"])

    # Session per-game table
    g_gc = stat_views.session_games(con, [gid], target_rank="grand-champion")
    assert g_gc["target"] == {"key": "grand-champion", "label": "Grand Champion"}
    row_gc = next(r for r in g_gc["rows"] if r["key"] == HIGH_AIR)
    assert row_gc["cells"][0]["side"] == "toward"

    # Progress band_position
    bp_gc = stat_views.band_position(con, "2v2", "all", now=at(hours=0), target_rank="grand-champion")
    assert bp_gc["target"] == {"key": "grand-champion", "label": "Grand Champion"}
    s_gc = next(s for s in bp_gc["stats"] if s["key"] == HIGH_AIR)
    assert s_gc["ssl_text"] == "30%"

    # Post-game report sheet (debrief.sheet_moved)
    cur = con.execute("SELECT * FROM games WHERE id = ?", (gid,))
    g_row = dict(zip([c[0] for c in cur.description], cur.fetchone()))
    m_gc = debrief.sheet_moved(con, g_row, target_rank="grand-champion")
    assert m_gc["target_rank"] == "grand-champion"
    assert m_gc["target_label"] == "Grand Champion"
    assert m_gc["toward_label"] == "Moved the way Grand Champion sits"
    assert m_gc["away_label"] == "Moved away from Grand Champion"
    assert len(m_gc["toward"]) == 1 and m_gc["toward"][0]["key"] == HIGH_AIR
    assert m_gc["toward"][0]["ssl_text"] == "30%"


def test_report_uses_new_target_rank_without_restarting_engine(con, tmp_path, monkeypatch):
    """After saving a new target rank, debrief.build reads it fresh from config.yaml even with an older loaded cfg."""
    _write_baseline(tmp_path, monkeypatch, {
        "11": {
            "champion": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 20.0, "p25": 18.0, "p75": 22.0, "n": 200}}},
            "grand-champion": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 30.0, "p25": 28.0, "p75": 32.0, "n": 200}}},
            "ssl": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 50.0, "p25": 48.0, "p75": 52.0, "n": 200}}},
        },
    })
    _set_rank(con, 11, 1500, 17)
    for i in range(12):
        game(con, at(days=2 + i), {HIGH_AIR: 34.0 if i % 2 == 0 else 36.0}, playlist=11, n=10 + i)
    gid = game(con, at(hours=1), {HIGH_AIR: 32.0}, playlist=11, n=50)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("player_ids: ['Epic:me']\n", encoding="utf-8")
    loaded_cfg = config.load(cfg_path, quiet=True)
    assert loaded_cfg.target_rank == "ssl"

    # Change target rank on disk without reloading loaded_cfg (simulates running watcher)
    saved = app_settings.save_target_rank(cfg_path, "grand-champion")
    assert saved["ok"] is True

    built = debrief.build(con, gid, frames=False, cfg=loaded_cfg)
    assert built["moved"]["target_rank"] == "grand-champion"
    assert built["moved"]["target_label"] == "Grand Champion"
    assert built["moved"]["toward_label"] == "Moved the way Grand Champion sits"


def test_mixed_session_new_highest_stays_in_its_own_mode(con, tmp_path, monkeypatch):
    """In a mixed session, a new highest record from a 2v2 game appears only in the 2v2 block, not in 3v3."""
    _write_baseline(tmp_path, monkeypatch, {
        "11": {
            "champion": {"n_replays": 200, "stats": {SUPERSONIC: {"median": 13.0, "p25": 11.0, "p75": 15.0, "n": 200}}},
            "ssl": {"n_replays": 200, "stats": {SUPERSONIC: {"median": 18.0, "p25": 16.0, "p75": 20.0, "n": 200}}},
        },
        "13": {
            "diamond": {"n_replays": 200, "stats": {SUPERSONIC: {"median": 9.0, "p25": 7.0, "p75": 11.0, "n": 200}}},
            "ssl": {"n_replays": 200, "stats": {SUPERSONIC: {"median": 15.0, "p25": 13.0, "p75": 17.0, "n": 200}}},
        },
    })
    _set_rank(con, 11, 1500, 17)
    _set_rank(con, 13, 1000, 14)

    for i in range(12):
        game(con, at(days=2 + i), {SUPERSONIC: 10.0 + (i % 2)}, playlist=11, n=100 + i)
        game(con, at(days=2 + i, hours=1), {SUPERSONIC: 10.0 + (i % 2)}, playlist=13, n=200 + i)

    g2 = game(con, at(hours=2), {SUPERSONIC: 25.0}, playlist=11, n=301)  # New highest in 2v2
    g3 = game(con, at(hours=1), {SUPERSONIC: 10.5}, playlist=13, n=302)  # Ordinary 3v3 game

    usual = stat_views.session_usual(con, [g2, g3])
    by_mode = {m["mode"]: m for m in usual["modes"]}
    assert any(item["key"] == SUPERSONIC for item in by_mode["2v2"]["new"])
    assert by_mode["3v3"]["new"] == []


def test_api_set_target_rank_roundtrips_through_session_progress_and_report(tmp_path, monkeypatch):
    """Api.set_target_rank persists the pick and returns it on session, progress and debrief.build."""
    from types import SimpleNamespace
    from backpost import app, brand

    root = tmp_path / "root"
    (root / "reports").mkdir(parents=True)
    cfg_path = root / "config.yaml"
    cfg_path.write_text(f"player_ids: ['Epic:me']\ndata_dir: '{root.as_posix()}'\n", encoding="utf-8")

    _write_baseline(tmp_path, monkeypatch, {
        "11": {
            "champion": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 20.0, "p25": 18.0, "p75": 22.0, "n": 200}}},
            "grand-champion": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 30.0, "p25": 28.0, "p75": 32.0, "n": 200}}},
            "ssl": {"n_replays": 200, "stats": {HIGH_AIR: {"median": 50.0, "p25": 48.0, "p75": 52.0, "n": 200}}},
        },
    })

    con = db.connect(root / brand.DB_NAME)
    stat_views._CACHE.clear()
    try:
        _set_rank(con, 11, 1500, 17)
        for i in range(12):
            game(con, at(days=2 + i), {HIGH_AIR: 34.0 if i % 2 == 0 else 36.0}, playlist=11, n=10 + i)
        gid = game(con, at(hours=1), {HIGH_AIR: 32.0}, playlist=11, n=50)
        from datetime import timezone
        run_id = con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
            (at(hours=2).replace(tzinfo=timezone.utc).isoformat(),
             at(hours=0.5).replace(tzinfo=timezone.utc).isoformat()),
        ).lastrowid
        con.commit()

        loaded_cfg = config.load(cfg_path, quiet=True)
        api = app.Api(SimpleNamespace(), root / "reports", cfg_path)
        res = api.set_target_rank("grand-champion")
        assert res == {"ok": True, "target_rank": "grand-champion", "label": "Grand Champion"}

        ses = api.session(run_id)
        assert ses["ok"] is True
        assert ses["target"] == {"key": "grand-champion", "label": "Grand Champion"}
        assert ses["usual"]["target"] == {"key": "grand-champion", "label": "Grand Champion"}

        pg = api.progress("2v2", "all")
        assert pg["band_position"]["target"] == {"key": "grand-champion", "label": "Grand Champion"}

        built = debrief.build(con, gid, frames=False, cfg=loaded_cfg)
        assert built["moved"]["target_rank"] == "grand-champion"
    finally:
        con.close()


def test_set_target_rank_refuses_stale_data_folder_change(tmp_path):
    """A target rank pick carrying an older data_change number is refused and leaves config.yaml untouched."""
    from types import SimpleNamespace
    from backpost import app

    root = tmp_path / "root"
    (root / "reports").mkdir(parents=True)
    cfg_path = root / "config.yaml"
    cfg_path.write_text(f"player_ids: ['Epic:me']\ndata_dir: '{root.as_posix()}'\ntarget_rank: champion\n",
                        encoding="utf-8")

    api = app.Api(SimpleNamespace(), root / "reports", cfg_path)
    api._data_change = 2
    refused = api.set_target_rank("diamond", change=1)
    assert refused["ok"] is False
    assert refused["data_change"] == 2
    assert refused["error"]
    assert config.load(cfg_path, quiet=True).target_rank == "champion"

    accepted = api.set_target_rank("diamond", change=2)
    assert accepted == {"ok": True, "target_rank": "diamond", "label": "Diamond"}
    assert config.load(cfg_path, quiet=True).target_rank == "diamond"

