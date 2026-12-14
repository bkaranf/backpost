"""The journal's pure rules (ui/src/surfaces/journalLogic.ts, run in node), the stats call by the Progress
page's playlist name (app_engine.JournalApi.journal_stats), the bridge timer of the stats call, and the overlay
notice's timing on the Tracker (journal.Tracker.notice)."""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime

from backpost import app_engine, db, journal
from helpers_node_ts import ROOT, run_ts

NBSP = chr(0xA0)


def test_mood_pick_toggles():
    got = run_ts("surfaces/journalLogic.ts", "out([m.moodPick(null, 3), m.moodPick(3, 3), m.moodPick(2, 4)]);")
    assert got == [3, None, 4]


def test_substances_none_is_exclusive_and_a_second_press_removes():
    body = ("out(["
            "m.substancesPick(null, [1,2,3], 'none'),"
            "m.substancesPick(['none'], [1,2,3], 'none'),"
            "m.substancesPick(['none'], [1,2,3], 2),"
            "m.substancesPick([1], [1,2,3], 3),"
            "m.substancesPick([3, 1], [1,2,3], 2),"
            "m.substancesPick([1], [1,2,3], 1),"
            "m.substancesPick([1, 9], [1,2,3], 2),"  # 9: a removed name on the entry; only shown ids are sent
            "m.substancesPick([1, 9], [1,2,3], 'none'),"
            "]);")
    got = run_ts("surfaces/journalLogic.ts", body)
    assert got == [["none"], None, [2], [1, 3], [1, 2, 3], None, [1, 2], ["none"]]


def test_substances_text_names_the_picks_in_list_order():
    """The Substances field's text. Not set for no pick; None; the names in the list's order; a
    picked id no longer in the list counted after the names."""
    names = "[{id: 1, name: 'ADHD medication'}, {id: 2, name: 'Anti-anxiety medication'}, {id: 3, name: 'Caffeine'}]"
    body = ("out(["
            f"m.substancesText(null, {names}), m.substancesText([], {names}), m.substancesText(['none'], {names}),"
            f"m.substancesText([3, 1], {names}), m.substancesText([3, 9], {names}), m.substancesText([8, 9], {names}),"
            f"m.substancesText([9], {names})]);")
    got = run_ts("surfaces/journalLogic.ts", body)
    assert got == ["Not set", "Not set", "None", "ADHD medication, Caffeine", "Caffeine, 1 removed name",
                   "2 removed names", "1 removed name"]


def test_sleep_steps_and_words():
    body = ("out(["
            "m.sleepStep(null, 1, null), m.sleepStep(null, -1, 6.5), m.sleepStep(7, 1), m.sleepStep(0, -1),"
            "m.sleepStep(16, 1), m.sleepStep(7.5, -1), m.sleepText(null), m.sleepText(7), m.sleepText(7.5),"
            "m.sleepSpoken(7.5), m.sleepSpoken(1), m.sleepSpoken(null)]);")
    got = run_ts("surfaces/journalLogic.ts", body)
    assert got == [7, 6.5, 7.5, 0, 16, 7, "Not set", f"7{NBSP}h", f"7.5{NBSP}h", "7.5 hours", "1 hour", "Not set"]


def test_day_label_state_tone_and_name_rules():
    body = ("out([m.dayLabel('2026-11-27'), m.dayLabel('2026-11-28'), m.dayLabel('bad'), m.stateTone('empty'),"
            "m.stateTone('partial'), m.stateTone('recorded'), m.nameProblem('  Tea  ', ['Caffeine']),"
            "m.nameProblem('caffeine', ['Caffeine']), m.nameProblem('none', []), m.nameProblem('   ', []),"
            "m.nameProblem('x'.repeat(41), []), m.cellSpoken('33%', 'below'), m.cellSpoken('58%', 'above'),"
            "m.cellSpoken('1.5', 'plain'), m.count(1, 'game', 'games'), m.count(4, 'day', 'days')]);")
    got = run_ts("surfaces/journalLogic.ts", body)
    taken = "That name is in the list."
    length = "Use 1 to 40 characters."
    assert got == ["Fri 27 Nov", "Sat 28 Nov", "", "warn", "ok", "ok", None, taken, taken, length, length,
                   "33%, below your average", "58%, above your average", "1.5", "1 game", "4 days"]


def test_the_stats_call_has_the_progress_timer():
    node = shutil.which("node")
    assert node, "node is not on PATH"
    url = (ROOT / "ui" / "src" / "bridge.ts").as_uri()
    script = (f"globalThis.window = {{}}; const b = await import({json.dumps(url)}); "
              "console.log(JSON.stringify([b.timeoutOf('journal_stats'), b.timeoutOf('journal_save')]));")
    run = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr[-800:]
    assert json.loads(run.stdout.strip().splitlines()[-1]) == [30000, 8000]


class _Api(app_engine.JournalApi):
    def __init__(self, path):
        self.path = path
        self._journal_now = lambda: datetime(2026, 11, 27, 18, 0).astimezone()

    def _db_path(self):
        return str(self.path)


def test_the_stats_call_takes_the_progress_playlist_name(tmp_path):
    path = tmp_path / "backpost.db"
    db.connect(path, backup_dir=tmp_path / "bk").close()
    api = _Api(path)
    by_name = api.journal_stats("2v2", "90d")
    assert by_name["ok"] is True and by_name["playlist"] == 11 and by_name["games"] == 0
    assert api.journal_stats("13", "30d")["playlist"] == 13
    assert api.journal_stats("3v3", "all")["playlist"] == 13
    assert api.journal_stats("bad", "90d")["ok"] is False
    assert api.journal_stats(["2v2"], "90d")["ok"] is False
    assert journal.MOODS == ("Very low", "Low", "OK", "Good", "Very good")
