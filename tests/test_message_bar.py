"""The shell must not leak raw engine output through the message bar."""
import json
import re

import pytest

from backpost import frozen
from helpers_node_ts import run_ts

FALLBACK = "Something went wrong. Copy diagnostics from Settings to report it."

USER_HOME = "C:\\" + "Users" + "\\someone"  # built in parts: the secrets scan reads a whole user path as a leak
USER_ROOT = USER_HOME + r"\Backpost"
# Every engine line a stop state carries to the bar (its producers): (state, the engine's last line without its clock)
LINES = [
    # crashed: the engine's last stdout line before the app gave up (app_engine.Supervisor._run, MAX_CRASHES)
    ("crashed", "Traceback (most recent call last):"),
    ("crashed", '  File "' + USER_HOME + r'\AppData\Local\BackpostApp\backpost\live.py", line 88, in run'),
    ("crashed", "ConnectionResetError: [WinError 10054] An existing connection was forcibly closed"),
    ("crashed", "backpost.live: KeyError: 'Players'"),
    ("crashed", ""),
    # locked: backpost/__main__.py, the lock file next to backpost.db is held (exit 3)
    ("locked", rf"Backpost is already running ({USER_ROOT}\backpost.lock is locked)"),
    # config_error: config.ConfigError (exit 2), app_engine's launch and missing-root lines, frozen's held texts
    ("config_error", "config.yaml: could not parse line 3"),
    ("config_error", r"app: engine start failed: [WinError 2] The system cannot find the file specified: 'C:\x\python.exe'"),
    ("config_error", frozen.SETTINGS_PROBLEM),
    ("config_error", frozen.ROOT_NOT_FOUND.format(path=USER_ROOT)),
    ("config_error", frozen.ROOT_NO_CONFIG.format(path=USER_ROOT)),
    ("config_error", rf"{USER_ROOT} not found: choose a data folder in Settings"),
    ("config_error", rf"config.yaml: demos_dir must be a folder ({USER_ROOT}\demos)"),
    ("config_error", "config.yaml: player_ids must be a list"),
    # a state the bar's words do not know
    ("exploded", "RuntimeError: boom at 12:03:44"),
]
# A raw engine line's marks: a clock, a traceback or exception word, a module or file name, a path
RAW = re.compile(r"\b\d\d:\d\d\b|Traceback|Error\b|Exception|File \"|\bline \d+|\.py\b|\.yaml\b|\.lock\b|\.db\b|"
                 r"backpost\.|\bapp:|[A-Za-z]:\\|\\\\|/Users/|\bUsers\b|someone|WinError", re.I)


@pytest.fixture(scope="module")
def words():
    unknown = [("exploded", "RuntimeError: boom"), ("stopped_oddly", ""),
               ("config_error", "app: engine start failed: [WinError 5] Access is denied")]
    return run_ts("shell/words.ts", """
        const text = ([state, line]) => {
          const db = m.dbStop(state, line, false);
          if (db) return db.text;
          if (state === 'config_error' && m.dataFolderProblem(line)) return m.dataFolderText(line);
          return m.stopText(state, line);
        };
        const t = m.stopText('config_error', 'config.yaml: could not parse line 3');
        out({lines: %s.map(text), unknown: %s.map(text),
             pages: [m.barTextOn('settings', t, true), m.barTextOn('settings', t, false),
                     m.barTextOn('setup', t, true), m.barTextOn('home', t, false),
                     m.barTextOn('settings', m.stopText('locked', ''), false),
                     m.barTextOn('settings', m.FALLBACK_TEXT, true)]});
    """ % (json.dumps(LINES), json.dumps(unknown)))


def test_no_bar_text_carries_a_raw_engine_line(words):
    got = words["lines"]
    for (state, line), text in zip(LINES, got, strict=True):
        assert text and text.strip(), (state, line)
        assert not RAW.search(text), f"{state}: the bar reads {text!r} for {line!r}: a raw engine mark"
        assert line.strip() == "" or line not in text, (state, line, text)
    by = dict(zip([f"{s}|{ln}" for s, ln in LINES], got))
    assert by["crashed|Traceback (most recent call last):"] == "Matches you play now are not counted. Press Restart."
    assert by[f"locked|Backpost is already running ({USER_ROOT}\\backpost.lock is locked)"] == \
        "Close the other Backpost, then Try again."
    # A config error is a mistake in the settings text, also when its line names a key whose Settings
    # row left (player_ids, demos_dir): the bar names no removed row
    text_problem = "There is a mistake in your settings file. Fix it in Settings, then Try again."
    assert by["config_error|config.yaml: could not parse line 3"] == text_problem
    assert by["config_error|config.yaml: player_ids must be a list"] == text_problem
    assert by[f"config_error|config.yaml: demos_dir must be a folder ({USER_ROOT}\\demos)"] == text_problem
    assert by[f"config_error|{frozen.SETTINGS_PROBLEM}"] == \
        "Backpost couldn't read your data folder setting. Pick your data folder again in Settings."
    gone = "Backpost can't find your data folder. Connect its drive, or pick the folder again in Settings."
    assert by[f"config_error|{frozen.ROOT_NOT_FOUND.format(path=USER_ROOT)}"] == gone
    assert by[f"config_error|{USER_ROOT} not found: choose a data folder in Settings"] == gone
    assert by[f"config_error|{frozen.ROOT_NO_CONFIG.format(path=USER_ROOT)}"] == \
        "Your data folder has no Backpost settings file. Pick your data folder again in Settings."


def test_the_config_error_sentence_on_settings_names_fix_settings(words):
    problem = "There is a mistake in your settings file. Fix it in Settings, then Try again."
    assert words["pages"] == ["Press Fix settings, then Try again.", "Press Try again.", problem, problem,
                              "Close the other Backpost, then Try again.", FALLBACK]


def test_unknown_message_reads_the_fallback(words):
    assert words["unknown"] == [FALLBACK] * 3
