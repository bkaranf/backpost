"""The word beside a Settings control after a save (ui/src/shell/saveWord.ts, used by controller.ts saveDone): "Saved" or "No changes", and the engine's own sentence while a live match holds the restart
of watching (the reply's after_match), so the player reads when the change applies."""
import json

from backpost import app
from helpers_node_ts import run_ts


def test_a_save_in_a_live_match_says_when_it_applies():
    replies = [{"ok": True, "message": app.SAVED_AFTER_MATCH, "after_match": True},
               {"ok": True, "message": app.SAVED_NOTICE}, {"ok": True, "message": "No changes."},
               {"ok": True, "message": "Saved. Restart watching to apply.", "restart": True}, None]
    got = run_ts("shell/saveWord.ts", f"out({json.dumps(replies)}.map(r => m.savedWord(r)));")
    assert got == ["Saved. It applies when this match ends", "Saved", "No changes", "Saved", "Saved"], got
