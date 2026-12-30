"""The engine's date and time forms (the user's Windows form, backpost/win_format.py):
the same text as ui/src/format.ts for the same date (one table, both sides, both forms). 24-hour and day first (today's
forms): 'Wed 25 Nov', 'Wed 25 Nov 10:52'; 12-hour and month first: 'Wed, Nov 25',
'Wed, Nov 25, 10:52 AM'; the year only when it is not this year. The session label keeps the part of the day for two
sessions on one day."""
import json
from datetime import datetime, timezone

import pytest

from backpost import app, debrief, matches, report_fmt, timeutil, win_format
from helpers_node_ts import run_ts

# (the date, "now"): local times with no zone, as the engine's local datetimes and format.ts's local Date read them
DATES = [("2026-11-25T10:52:00", "2026-11-26T12:00:00"), ("2025-11-25T07:05:00", "2026-11-26T12:00:00"),
         ("2026-01-05T18:30:00", "2026-12-31T23:00:00"), ("2027-01-01T00:05:00", "2026-12-31T23:59:00"),
         ("2026-02-28T12:00:00", "2026-11-26T12:00:00"), ("2024-02-29T23:59:00", "2026-11-26T12:00:00")]
HOUR12_MDY = win_format.Form(hour12=True, month_first=True)  # 12-hour, month first: 'h:mm tt', 'M/d/yyyy'
TODAY = win_format.DEFAULT  # 24-hour, day first
# Each form's text of DATES: [day, day and time, clock] per row
FORMS = {
    TODAY: [["Wed 25 Nov", "Wed 25 Nov 10:52", "10:52"], ["Tue 25 Nov 2025", "Tue 25 Nov 2025 07:05", "07:05"],
            ["Mon 5 Jan", "Mon 5 Jan 18:30", "18:30"], ["Fri 1 Jan 2027", "Fri 1 Jan 2027 00:05", "00:05"],
            ["Sat 28 Feb", "Sat 28 Feb 12:00", "12:00"], ["Thu 29 Feb 2024", "Thu 29 Feb 2024 23:59", "23:59"]],
    HOUR12_MDY: [["Wed, Nov 25", "Wed, Nov 25, 10:52 AM", "10:52 AM"],
            ["Tue, Nov 25, 2025", "Tue, Nov 25, 2025, 7:05 AM", "7:05 AM"],
            ["Mon, Jan 5", "Mon, Jan 5, 6:30 PM", "6:30 PM"], ["Fri, Jan 1, 2027", "Fri, Jan 1, 2027, 12:05 AM", "12:05 AM"],
            ["Sat, Feb 28", "Sat, Feb 28, 12:00 PM", "12:00 PM"],
            ["Thu, Feb 29, 2024", "Thu, Feb 29, 2024, 11:59 PM", "11:59 PM"]],
}



# --- stored times: page reads stay fast, and each written form keeps the full parser's answer ---
# (a replay header Date in UTC, the local time shown in the pinned UTC-5/UTC-4 zone), around both 2026 clock changes
CLOCK_CHANGES = [("2026-03-08 06-59-59", "2026-03-08T01:59:59-05:00"), ("2026-03-08 07-00-00", "2026-03-08T03:00:00-04:00"),
                 ("2026-11-01 05-30-00", "2026-11-01T01:30:00-04:00"), ("2026-11-01 06-30-00", "2026-11-01T01:30:00-05:00")]
READ = "2026-10-05T02:02:04+00:00"
# (the stored text, parse_stored as UTC, try_local as UTC, the strptime calls of both); None: no time is read
ODD_STAMPS = [
    ("2026-02-30 02-02-04", None, None, 0), ("2025-02-29 02-02-04", None, None, 0), ("2026-13-05 02-02-04", None, None, 0),
    ("2026-10-05 24-00-00", None, None, 2), ("2026-10-05 23-60-00", None, None, 2), ("2026-10-05 23-59-60", None, None, 2),
    ("2026-10-05 02-02-04 x", None, None, 1), ("not: a time", None, None, 0),
    (" 2026-10-05 02-02-04 ", READ, READ, 1), ("２０２６-10-05 02-02-04", READ, READ, 2),  # spaces around, wide digits
    ("2026-10-5 2-2-4", None, READ, 1), ("2026-10-05  02-02-04", None, READ, 1),  # only try_local reads a loose header
    (" 2026-10-04T22:02:04-04:00 ", READ, READ, 0)]


@pytest.fixture
def slow_parses(monkeypatch):
    """The texts given to strptime, the slow parser that a normal stamp must not reach."""
    seen = []

    class Counting(datetime):
        @classmethod
        def strptime(cls, text, form):
            seen.append(text)
            return datetime.strptime(text, form)

    monkeypatch.setattr(timeutil, "datetime", Counting)
    return seen


def test_a_header_date_keeps_its_instant_across_both_clock_changes(dst_zone, slow_parses):
    assert [timeutil.try_local(text).isoformat() for text, _ in CLOCK_CHANGES] == [shown for _, shown in CLOCK_CHANGES]
    assert [timeutil.parse_stored(text).isoformat() for text, _ in CLOCK_CHANGES] == [
        "2026-03-08T06:59:59+00:00", "2026-03-08T07:00:00+00:00", "2026-11-01T05:30:00+00:00", "2026-11-01T06:30:00+00:00"]
    assert slow_parses == []


def test_an_odd_stamp_reads_as_the_full_parser_reads_it(slow_parses):
    got = []
    for text, *_ in ODD_STAMPS:
        slow_parses.clear()
        times = [when and when.astimezone(timezone.utc).isoformat()
                 for when in (timeutil.parse_stored(text), timeutil.try_local(text))]
        got.append((text, *times, len(slow_parses)))
    assert got == ODD_STAMPS


@pytest.fixture
def form(monkeypatch):
    """Sets the kept form through the seam (BACKPOST_TIME_FORM); the test's end gives the suite's form back."""
    def use(f: win_format.Form):
        monkeypatch.setenv(win_format.SEAM, f"{12 if f.hour12 else 24} {'mdy' if f.month_first else 'dmy'}")
        assert win_format.refresh() == f
    yield use
    monkeypatch.undo()
    win_format.refresh()


def _engine(d, n):
    when, now = datetime.fromisoformat(d), datetime.fromisoformat(n)
    return [debrief.day_text(when, now), debrief.when_text(when, now), timeutil.clock_text(when)]


@pytest.mark.parametrize("f", [TODAY, HOUR12_MDY], ids=["24-dmy", "12-mdy"])
def test_the_day_the_day_with_time_and_the_clock(form, f):
    form(f)
    assert [_engine(d, n) for d, n in DATES] == FORMS[f]


@pytest.mark.parametrize("f", [TODAY, HOUR12_MDY], ids=["24-dmy", "12-mdy"])
def test_the_engine_and_format_ts_give_one_text(f):
    ui = run_ts("format.ts", "const rows = " + json.dumps(DATES) + "; const f = " + json.dumps(f.payload()) + ";"
                "out(rows.map(([d, n]) => [m.dateShort(d, new Date(n), f), m.dateTime(d, new Date(n), f), m.clock(d, f)]));")
    assert ui == FORMS[f]


def test_format_ts_keeps_the_engine_form():
    """setTimeForm keeps the answer's form (true when it changed); the default form is today's."""
    got = run_ts("format.ts", "const d = '2026-11-28T15:10:00';"
                 "const a = [m.clock(d), m.dateShort(d, new Date(d))];"
                 "const changed = [m.setTimeForm({hour12: true, month_first: true}), m.setTimeForm({hour12: true, month_first: true})];"
                 "out([a, changed, m.clock(d), m.dateShort(d, new Date(d)), m.dateTime(d, new Date(d)), m.FORM_FIELD]);")
    assert got == [["15:10", "Sat 28 Nov"], [True, False], "3:10 PM", "Sat, Nov 28", "Sat, Nov 28, 3:10 PM", "time_form"]


@pytest.mark.parametrize("f", [TODAY, HOUR12_MDY], ids=["24-dmy", "12-mdy"])
def test_session_labels_take_the_short_day_and_keep_the_part_of_the_day(monkeypatch, form, f):
    form(f)
    monkeypatch.setattr(debrief, "_now", lambda: datetime(2026, 11, 26, 12, 0))
    groups = [{"at": datetime(2026, 11, 22, 9, 0)}, {"at": datetime(2026, 11, 22, 20, 0)},
              {"at": datetime(2026, 11, 25, 19, 0)}, {"at": datetime(2025, 12, 30, 21, 0)},
              {"at": datetime(2026, 11, 28, 2, 58)}, {"at": datetime(2026, 11, 28, 4, 10)}]
    matches._label_sessions(groups)
    when, start, end = datetime(2026, 11, 25, 10, 52), datetime(2026, 11, 28, 15, 10), datetime(2026, 11, 28, 15, 23)
    shown = [[g["label"] for g in groups], app._session_date(when), app._session_day(when),
             timeutil.span_text(start, end), timeutil.span_text(start, start), report_fmt._when(datetime(2026, 11, 26, 14, 13))]
    if f == TODAY:
        assert shown == [["Sun 22 Nov, morning", "Sun 22 Nov, evening", "Wed 25 Nov", "Tue 30 Dec 2025",
                          "Sat 28 Nov, from 02:58", "Sat 28 Nov, from 04:10"],
                         "Wed 25 Nov, 10:52", "Wed 25 Nov", "15:10 to 15:23", "15:10", "Thu 26 Nov 2026, 14:13"]
    else:  # 12-hour, month first
        assert shown == [["Sun, Nov 22, morning", "Sun, Nov 22, evening", "Wed, Nov 25", "Tue, Dec 30, 2025",
                          "Sat, Nov 28, from 2:58 AM", "Sat, Nov 28, from 4:10 AM"],
                         "Wed, Nov 25, 10:52 AM", "Wed, Nov 25", "3:10 PM to 3:23 PM", "3:10 PM",
                         "Thu, Nov 26, 2026, 2:13 PM"]
    assert app._session_date(None) is None and app._session_day(None) is None


def test_playback_reads_this_year_from_the_recording(tmp_path, monkeypatch):
    """A recording's labels and dates never move with the calendar (no " 2026" from 1 January
    2027 on): the headless replay sets debrief._now to the recording's wall time, as it does live._ledger_now, and
    gives the clock back after the run."""
    import gzip
    wall = datetime(2026, 10, 15, 20, 42).timestamp()
    rec = tmp_path / "streams" / "2026-10-15 20-42 13 AABBCCDD.jsonl.gz"
    rec.parent.mkdir()
    lines = [{"kind": "header", "v": 1, "match_guid": "AABBCCDD", "playlist": 13, "owner_ids": ["Epic:me"],
              "started_wall": wall, "backpost_sha": "test", "stats_port": 49124},
             {"t": 0.0, "w": wall, "kind": "open"}, {"t": 1.0, "w": wall + 1, "kind": "close"},
             {"kind": "end", "reason": "ended", "messages": 0}]
    with gzip.open(rec, "wt", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(json.dumps(line) + "\n" for line in lines))
    from helpers_playback import replay_headless
    seen, real = [], debrief._now
    monkeypatch.setattr(app.Api, "matches", lambda self, *a, **k: seen.append(debrief._now()) or {"ok": True})
    replay_headless(rec, tmp_path / "run")
    assert seen == [datetime.fromtimestamp(wall)], "the year of the recording, not of today"
    assert debrief._now is real, "the clock is given back"


def test_home_recent_day_is_short_on_the_12_hour_form():
    """Home's Recent row of an earlier day, format.ts dayClockShort. On the 12-hour,
    month-first form no weekday: this year the day and time, another year the date only. The 24-hour, day-first form
    keeps today's text (dateTime)."""
    rows = [("2026-11-28T23:32:00", "2026-11-29T12:00:00"), ("2025-11-28T23:32:00", "2026-11-29T12:00:00")]
    got = run_ts(
        "format.ts",
        "const rows = " + json.dumps(rows) + "; out([" + ", ".join(
            "rows.map(([d, n]) => m.dayClockShort(d, new Date(n), " + json.dumps(f.payload()) + "))"
            for f in (HOUR12_MDY, TODAY)
        ) + "]);",
    )
    assert got == [["Nov 28, 11:32 PM", "Nov 28, 2025"], ["Sat 28 Nov 23:32", "Fri 28 Nov 2025 23:32"]]
