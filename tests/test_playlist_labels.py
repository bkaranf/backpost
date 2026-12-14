"""A ranked game is named by its mode everywhere ("Ranked 2v2", "Ranked 3v3"), never "Doubles", "Standard" or a
bare "Ranked". One label function on each side: backpost/report_fmt.py playlist_label (the engine) and
ui/src/gameLabel.ts gameLabel (the UI); both give the same label for every case. The surface payloads (Home's latest
card and rank chips, the Matches list, the match page, the Session page, live-only and lost rows, the skip note, the
sheet and pill meta) carry the label, and the Progress stat list follows the playlist on screen."""
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, brand, db, debrief_ui, matches, report_fmt, stat_list, stats_store
from backpost.metrics import METRICS

REPO = Path(__file__).resolve().parents[1]
OWNER = "Epic:lbl" + "0" * 29  # made-up id
# A label word that names a standard playlist instead of its mode
BAD_WORD = re.compile(r"\b(Doubles|Standard|Duels?)\b")

# (playlist id, mode the caller knows, label): the label per case
CASES = [
    (11, None, "Ranked 2v2"), (11, "3v3", "Ranked 2v2"), (13, None, "Ranked 3v3"), (13, "0v0", "Ranked 3v3"),
    (10, None, "Ranked 1v1"),
    (2, None, "Casual 2v2"), (3, "3v3", "Casual 3v3"), (1, None, "Casual 1v1"), (4, None, "Casual Chaos 4v4"),
    (22, "3v3", "Tournament 3v3"), (34, "2v2", "Auto Tournament 2v2"), (22, None, "Tournament"),
    (6, "2v2", "Private Match 2v2"), (6, "other", "Private Match"),
    (27, None, "Ranked Hoops 2v2"), (28, None, "Ranked Rumble 3v3"),
    (99, "3v3", "Playlist 99 3v3"), (99, None, "Playlist 99"), (None, "2v2", "2v2"), (None, None, ""),
]


def _clean(text):
    """The rule for one label: no playlist-name word, never a bare "Ranked"."""
    return isinstance(text, str) and not BAD_WORD.search(text) and text.strip() != "Ranked"


@pytest.mark.parametrize("pid, mode, want", CASES)
def test_playlist_label_per_case(pid, mode, want):
    assert report_fmt.playlist_label(pid, mode) == want
    assert matches.playlist_label is report_fmt.playlist_label  # one function


def test_playlist_label_never_names_a_standard_playlist():
    for pid in list(report_fmt.PLAYLIST_NAMES) + [None, 0, 99, "11", "x", True]:
        for mode in (None, "1v1", "2v2", "3v3", "4v4", "0v0", "other"):
            assert _clean(report_fmt.playlist_label(pid, mode)), (pid, mode)
    assert report_fmt.playlist_label("13") == "Ranked 3v3" and report_fmt.playlist_label(True) == ""


def test_playlist_id_of_reads_labels_and_old_names():
    for pid in report_fmt.PLAYLIST_NAMES:
        assert report_fmt.playlist_id_of(report_fmt.PLAYLIST_NAMES[pid]) == pid  # a stored file from before the mode labels
        assert report_fmt.playlist_id_of(report_fmt.playlist_label(pid)) == pid
    assert report_fmt.playlist_id_of("Private Match 3v3") == 6
    assert report_fmt.playlist_id_of("Tournament 2v2") == 22
    assert report_fmt.playlist_id_of("Playlist 99") is None and report_fmt.playlist_id_of(None) is None


def test_engine_and_ui_label_agree():
    """gameLabel.ts under Node's type stripping gives the engine's label for each case, from the id and from the
    engine's label text; a ranked 2v2/3v3 row never reads "Doubles", "Standard" or a bare "Ranked"."""
    src = (REPO / "ui" / "src" / "gameLabel.ts").as_uri()
    rows = []
    for pid, mode, want in CASES:
        rows.append([{"playlist_id": pid, "playlist": report_fmt.PLAYLIST_NAMES.get(pid), "mode": mode}, want])
        rows.append([{"playlist_id": pid, "playlist": want, "mode": mode}, want])  # the engine's label as input
    for name in ("Ranked Doubles", "Ranked Standard", "Ranked Standard 3v3", "Ranked 2v2", "Ranked 3v3"):
        rows.append([{"playlist": name}, "Ranked 3v3" if ("3v3" in name or "Standard" in name) else "Ranked 2v2"])
    script = f"""
import {{ gameLabel, modeOf, RANKED_PLAYLIST_ID }} from {json.dumps(src)};
const rows = {json.dumps(rows)};
const bad = rows.filter(([row, want]) => gameLabel(row) !== want).map(([row, want]) => [row, want, gameLabel(row)]);
const progress = ['2v2', '3v3'].map(p => gameLabel({{playlist_id: RANKED_PLAYLIST_ID[p], mode: p}}));
console.log(JSON.stringify({{bad, progress, mode: modeOf({{playlist: 'Ranked 2v2'}})}}));
"""
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got["bad"] == [], got["bad"]
    assert got["progress"] == ["Ranked 2v2", "Ranked 3v3"] and got["mode"] == "2v2"


# ---------------------------------------------------------------- the surface payloads
def _game(con, played_at, playlist, size, won=1, n=1):
    row = {m: 1.0 for m in METRICS}
    guid = f"{n:08X}FA4E000000000000000000C49"
    row.update(path=f"label-{n}.replay", player_id=OWNER, played_at=played_at, playlist_id=playlist, team_size=size,
               duration_s=300.0, won=won, own_score=3 if won else 1, opp_score=1 if won else 3, active_seconds=290.0,
               match_guid=guid, game_key=f"guid:{guid}|{OWNER}#{n}")
    return db.insert_game(con, row)


def _strings(value, path="$"):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}[{i}]")
    elif isinstance(value, str):
        yield path, value


def _bad(payload):
    """Every string of a payload under a playlist key, a note or a title that breaks the rule."""
    return [(p, s) for p, s in _strings(payload)
            if re.search(r"(playlist|note|label|title|mode)[^.\[]*$", p) and not _clean(s)]


def test_surface_payloads_name_ranked_games_by_mode(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    root = tmp_path / "root"
    (root / "reports").mkdir(parents=True)
    con = db.connect(root / brand.DB_NAME)
    now = datetime.now(timezone.utc).replace(tzinfo=None)  # played_at in UTC
    ids = [_game(con, (now - timedelta(minutes=40 - 8 * i)).strftime("%Y-%m-%d %H-%M-%S"), pl, size, won=i % 2, n=i + 1)
           for i, (pl, size) in enumerate([(11, 2), (13, 3), (11, 0), (13, 0), (22, 3)])]
    utc = datetime.now(timezone.utc)  # one Rocket League run around the games (the Session page)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
                ((utc - timedelta(hours=2)).isoformat(), (utc + timedelta(minutes=5)).isoformat(),
                 (utc - timedelta(hours=2)).isoformat()))
    con.commit()
    con.close()
    api = app.Api(SimpleNamespace(status=lambda: None), root / "reports", root / "config.yaml")

    listing = api.matches()
    assert listing.get("ok") is not False, listing
    labels = {r.get("game_id"): r.get("playlist") for s in listing["sessions"] for r in s["rows"]}
    assert _bad(listing) == []
    # the list rows: the label; a tournament keeps its name
    assert [labels.get(g) for g in ids] == ["Ranked 2v2", "Ranked 3v3", "Ranked 2v2", "Ranked 3v3", "Tournament 3v3"]
    for gid, want in zip(ids, ["Ranked 2v2", "Ranked 3v3", "Ranked 2v2", "Ranked 3v3", "Tournament 3v3"]):
        detail = api.match(gid)
        assert detail["hero"]["playlist"] == want, detail["hero"]
        assert _bad(detail) == []
    card = api._latest_card(ids[1])
    assert card["playlist"] == "Ranked 3v3" and _bad(card) == []
    runs = api.run_list()
    assert _bad(runs) == [] and runs["sessions"]
    for run in runs["sessions"][:3]:
        page = api.session(run["id"])
        assert _bad(page) == [] and page.get("cards"), page.get("error")
        for c in page.get("cards", []):
            assert c["playlist"] in ("Ranked 2v2", "Ranked 3v3", "Tournament 3v3"), c["playlist"]


def test_live_lost_and_skip_rows_name_ranked_games_by_mode(tmp_path):
    end = datetime(2026, 11, 16, 20, 5)
    m = {"match_guid": "0A1B2C3D4E5F67890A1B2C3D4E5F6789", "ended_at": end, "playlist_id": 11, "own_score": 2,
         "opp_score": 1, "won": 1, "mode": "2v2"}
    assert matches.live_fields(m, tmp_path / "reports")["playlist"] == "Ranked 2v2"
    assert matches.live_fields({**m, "playlist_id": 13}, tmp_path / "reports")["playlist"] == "Ranked 3v3"
    assert matches.live_fields({**m, "playlist_id": 6, "mode": "3v3"}, tmp_path / "reports")["playlist"] == "Private Match 3v3"
    lost = {**m, "playlist_id": 13, "lost": True, "reason": "crash", "text": "Lost: the game closed", "clock": 120,
            "line": {"goals": 1}}
    assert matches.lost_fields(lost)["playlist"] == "Ranked 3v3"
    assert matches.skip_words("playlist 11 not in [13]") == "Backpost reads Ranked 1v1, 2v2 and 3v3"
    assert matches.skip_words("playlist 34 not in [11, 13]") == "Backpost reads Ranked 1v1, 2v2 and 3v3"


def test_live_report_meta_carries_the_label_and_reads_back(tmp_path, monkeypatch):
    """The live sheet's stored meta (debrief_ui) carries the label and the id; matches.live_card reads the playlist
    back from the id, from the label, and from the name an older file stored."""
    for meta in ({"playlist": report_fmt.playlist_label(13, "3v3"), "playlist_id": 13, "mode": "3v3"},
                 {"playlist": "Ranked 3v3", "mode": "3v3"}, {"playlist": "Ranked Standard", "mode": "3v3"}):
        got = meta.get("playlist_id") if isinstance(meta.get("playlist_id"), int) else \
            report_fmt.playlist_id_of(meta["playlist"])
        assert got == 13, meta
    # The live report written at the whistle stores the engine's label and the id
    monkeypatch.chdir(tmp_path)
    for pid, mode, want in ((13, "3v3", "Ranked 3v3"), (11, "2v2", "Ranked 2v2"), (6, "3v3", "Private Match 3v3")):
        board = debrief_ui.DebriefController(clock=lambda: 100.0, sink=lambda op: None, playlists=[pid])
        board.rl_running = lambda: True
        board.on_message(("ended", {"match_guid": f"C49C49C49C49C49C49C49C49C49C49{pid:02d}", "playlist": pid, "own": 3,
                                    "opp": 1, "overtime": False, "line": {"score": 1, "goals": 0, "assists": 0, "saves": 0,
                                                                          "shots": 1},
                                    "owner_team": 0, "mode": mode, "ended_at": 1790000000.0, "goals": []}))
        meta = json.loads(Path(board.path).read_text(encoding="utf-8"))["meta"]
        assert (meta["playlist"], meta["playlist_id"]) == (want, pid) == (report_fmt.playlist_label(pid, mode), pid), meta
    assert debrief_ui.PLAYLIST_MODES is report_fmt.PLAYLIST_MODES  # one mode table


# The source scan for playlist name tables left. The labels a user sees are checked where they are made: every
# surface payload (test_surface_payloads_name_ranked_games_by_mode), gameLabel.ts run under Node
# (test_engine_and_ui_label_agree), the live report (above) and the drawn labels of the smoke fixtures.


# ---------------------------------------------------------------- the Progress stat list follows the playlist
def _stats(con, gid, keys):
    key = stats_store.match_key_for_game(con, gid)
    stats_store.write_stats(con, key, [{"player": OWNER, "key": k, "value": 1.0, "is_owner": True, "team": 0,
                                        "name": "Owner"} for k in keys], "subtr", "v1")


def test_progress_stat_list_follows_the_playlist(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    con = db.connect(tmp_path / brand.DB_NAME)
    a = _game(con, "2026-11-10 20-00-00", 11, 2, n=1)
    b = _game(con, "2026-11-10 20-10-00", 11, 2, n=2)
    c = _game(con, "2026-11-10 20-20-00", 13, 3, n=3)
    # Kept stats (stat_list.KEPT) of the parser's rows: powerslides, small pads stolen, boost stolen
    _stats(con, a, ["powerslide.press_count", "boost.small_pads_stolen"])
    _stats(con, b, ["powerslide.press_count"])
    _stats(con, c, ["powerslide.press_count", "boost.amount_stolen"])
    con.commit()
    every = stat_list.owner_stat_keys(con)
    assert every["playlist"] is None and every["stats"]["movement.count_powerslide"]["n"] == 3
    two = stat_list.owner_stat_keys(con, "2v2")
    assert two["playlist"] == "2v2" and set(two["stats"]) == {"movement.count_powerslide", "boost.count_stolen_small"}
    assert two["stats"]["movement.count_powerslide"]["n"] == 2
    three = stat_list.owner_stat_keys(con, "3v3")
    assert set(three["stats"]) == {"movement.count_powerslide", "boost.amount_stolen"}
    assert three["stats"]["movement.count_powerslide"]["n"] == 1
    assert stat_list.owner_stat_keys(con, "4v4")["playlist"] is None  # unknown: every playlist
    con.close()
    api = app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")  # the db beside reports/
    assert api.progress_stats("3v3")["stats"]["movement.count_powerslide"]["n"] == 1
    assert api.progress_stats()["stats"]["movement.count_powerslide"]["n"] == 3
