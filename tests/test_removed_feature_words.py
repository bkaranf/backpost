"""The removed-feature words, the Steam word and the Epic-only notice's mark, and a check that the list catches them.

The scans of the three UI word files with these lists (ui/src/shell/words.ts, ui/src/surfaces/rowWords.ts,
ui/src/shell/saveWord.ts) are rows of tests/test_ui_source_rules.py: no removed-feature word, and a Steam word only on
a line that names the Epic-only notice.
"""
import re

REMOVED = re.compile(r"roast|coach|advice|advise|praise|whiff|playbook|savage|\bclips?\b|recorder|ffmpeg|\bvideo|"
                     r"goals? against|situation|heatmap|unmet|tracker\.gg|bot.match|track.bot", re.I)
STEAM = re.compile(r"steam", re.I)
EPIC_ONLY = re.compile(r"epic.only|EPIC_ONLY|steam_only", re.I)


def test_pattern_catches_the_removed_words():
    for word in ("the pill's roast", "Coach voice", "no advice", "a clip", "goals against", "Track bot matches"):
        assert REMOVED.search(word), word
    assert EPIC_ONLY.search("export const EPIC_ONLY_TEXT")
