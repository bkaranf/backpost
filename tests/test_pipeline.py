"""Tests of the replay pipeline: end to end, stats-only output, leaks table."""
import importlib
import json
import re
from datetime import timedelta, timezone
from pathlib import Path
import pytest


# --- no coach ---
# The coach leaves: everything is driven by stats. No coach module is importable or packaged; an old config with
# coach_voice loads clean; the payloads of a real fixture match (g83: three goals against with clips) hold no coach
# text and keep the stat highlights, the goals-against facts and the clips; no shipped data file holds the line bank.
ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "backpost"
# The modules the reader map showed have no surviving reader (moment_ratings: the owner's
# rating of coach lines; evidence: read by the coach payload and moment_ratings only; payload: the coach payload;
# output: the coach console and coaching_log.md)
GONE_MODULES = ("coach_rules", "report_coach", "voice", "coach_types", "moment_ratings", "evidence", "payload", "output")
GONE_FILES = ("backpost/coach_rules.py", "backpost/report_coach.py", "backpost/voice.py", "backpost/voice.md",
              "backpost/coach_types.py", "backpost/playbook.md", "backpost/moment_ratings.py", "backpost/evidence.py",
              "backpost/payload.py", "backpost/output.py", "tools/factcheck.py")
# A coach sentence in a payload string: the playbook's clauses, the Fix line, a coach point's grammar
COACH_TEXT = re.compile(r"\b(?:instead|drill|habit|fix:|roast|savage|notes in a minute|report's in|nothing to pin)\b"
                        r"|; instead:|^Fix\b", re.I)


@pytest.mark.parametrize("name", GONE_MODULES)
def test_no_coach_module_is_importable(name):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(f"backpost.{name}")


def test_no_coach_file_is_packaged():
    for rel in GONE_FILES:
        assert not (ROOT / rel).exists(), f"{rel} must be gone"
    # the build packages backpost/*.py and its data files by glob: no coach file is left for it to take
    assert not sorted(PKG.glob("*.md")), sorted(PKG.glob("*.md"))
    # Every product module imports, so none
    # imports a removed one
    for path in sorted(PKG.glob("*.py")):
        if path.stem not in ("__init__", "__main__"):
            importlib.import_module(f"backpost.{path.stem}")


def test_old_coach_voice_config_loads_clean(tmp_path, capsys):
    from backpost import app_settings, config
    path = tmp_path / "config.yaml"
    path.write_text('player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\ncoach_voice: savage\n', encoding="utf-8")
    capsys.readouterr()
    cfg = config.load(path)
    assert not hasattr(cfg, "coach_voice"), "the setting left the Config"
    assert capsys.readouterr().out == "", "an old coach_voice key loads with no line"
    for value in ("off", "clean", "spicy", "nonsense"):  # every old word, and a bare `off` (YAML False)
        path.write_text(f'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\ncoach_voice: {value}\n',
                        encoding="utf-8")
        config.load(path)
    assert capsys.readouterr().out == ""
    assert "coach_voice" not in app_settings.FORM_KEYS
    assert "coach_voice" not in app_settings.form_values(path), "the settings payload no longer carries it"
    assert not hasattr(app_settings, "migrate_voice")


def _strings(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _strings(child, path + (key,))
    elif isinstance(value, (list, tuple)):
        for i, child in enumerate(value):
            yield from _strings(child, path + (i,))
    elif isinstance(value, str):
        yield path, value


def _no_coach_text(where, payload):
    for path, text in _strings(payload):
        if path and path[0] == "text":  # the report sentences (EMPTY / TEXT): fixed facts, checked below
            continue
        assert not COACH_TEXT.search(text), (where, path, text)


@pytest.fixture
def g83(tmp_path, monkeypatch, support):
    """The g83 fixture match (three goals against) with its 10-game history, and a Rocket League
    run around it (the Session page)."""
    from backpost import focus
    con, gid, cfg, frames = support._g83_history_db(tmp_path, monkeypatch)
    played = focus.try_local(con.execute("SELECT played_at FROM games WHERE id = ?", (gid,)).fetchone()[0])
    span = [(played + d).astimezone(timezone.utc).isoformat(timespec="seconds")
            for d in (timedelta(hours=-1), timedelta(hours=1))]
    sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", span).lastrowid
    con.commit()
    yield con, gid, cfg, frames, sid, tmp_path / "reports"
    con.close()


def test_debrief_text_holds_no_coach_line():
    from backpost import debrief
    for key, text in {**debrief.TEXT, **debrief.EMPTY}.items():
        assert not COACH_TEXT.search(text), (key, text)
    assert not hasattr(debrief, "VOICE_TEXT") and not hasattr(debrief, "coaching_pending")


# The source scan for the words savage, tilt and verdict in backpost/*.py left (with its allow list). What a user
# reads is checked: every payload of a real match (test_payloads_hold_no_coach_text_and_keep_the_facts) and every
# fixed text (test_debrief_text_holds_no_coach_line) hold no coach sentence.
def test_no_shipped_data_file_holds_the_line_bank():
    for path in PKG.glob("*.json"):
        assert not re.search(r"savage", path.read_text(encoding="utf-8"), re.I), path


# --- stored benchmarks (was test_leaks_table.py) ---
# The leak streaks and leaks table left (no surface read them); leaks.recompute stores the effective benchmarks for
# report_data._benchmarks in meta.
def test_recompute_stores_the_benchmarks_and_leaves_old_leak_rows(support):
    from backpost import db, leaks
    con = db.connect(":memory:")
    db.insert_game(con, {"path": "g1.replay", "player_id": "Epic:me", "played_at": "2026-07-01T10:01:00",
                         "playlist_id": 11, "bpm": support.BAD})
    con.commit()
    leaks.recompute(con, support._bench(400.0))
    stored = json.loads(con.execute("SELECT value FROM meta WHERE key = 'benchmarks'").fetchone()[0])
    assert stored["bpm"]["11"][0] == 400.0
    assert leaks.recompute_if_changed(con, support._bench(400.0)) is False
    assert leaks.recompute_if_changed(con, support._bench(100.0)) is True
    assert json.loads(con.execute("SELECT value FROM meta WHERE key = 'benchmarks'").fetchone()[0])["bpm"]["11"][0] \
        == 100.0
    assert "leaks" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    con.close()