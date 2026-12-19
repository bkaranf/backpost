"""Tests of the live overlay pill and card."""
import re
import pytest


# --- live card (was test_live_card.py) ---
# Covers backpost config, db, debrief, debrief_ui, debriefwin, focus, live, metrics, opener, overlay, pipeline; moved from test_live.py:6-1655.
# A PrimaryId is the owner only when its splitscreen index (third field) is '0' or missing;
# a nonzero index is a distinct key 'Epic:<id>#<n>'. Data: synthetic PrimaryIds 'Epic|<owner>|0' (every stored
# PrimaryId of the owner ends '|0') and 'Epic|<owner>|1' (a splitscreen guest on the owner's console).
def test_splitscreen_primary_id(support):
    from backpost import config, db, live, overlay, pipeline
    owner_hex = support.OWNER_HEX
    owner, guest = f"Epic|{owner_hex}|0", f"Epic|{owner_hex}|1"
    assert live.primary_to_player_id(owner) == f"Epic:{owner_hex}"
    assert live.primary_to_player_id(f"Epic|{owner_hex}") == f"Epic:{owner_hex}"  # no index: the owner
    assert live.primary_to_player_id(guest) == f"Epic:{owner_hex}#1"
    assert live.primary_to_player_id(f"Epic|{owner_hex}|2") == f"Epic:{owner_hex}#2"
    s = live.LiveState(owner_ids=[f"Epic:{owner_hex}"])
    assert s.is_owner({"PrimaryId": owner, "Name": "QuietComet", "TeamNum": 0})
    assert not s.is_owner({"PrimaryId": guest, "Name": "QuietComet (1)", "TeamNum": 0})
    players = [{"Name": "QuietComet (1)", "PrimaryId": guest, "TeamNum": 0, "Touches": 9},
               {"Name": "QuietComet", "PrimaryId": owner, "TeamNum": 0, "Touches": 2}]
    assert s.owner_entry({"Players": players}) is players[1]  # the guest listed first is not the owner
    assert s.owner_entry({"Players": players[:1]}) is None


def test_live_headline_is_the_result_and_only_an_abandoned_match_has_a_verdict_line():
    import re
    from pathlib import Path
    # Data: debrief.verdict on an abandoned game and the live headline on synthetic rows. No mission card.
    # The playbook's Do: lines and the voice bank left with the coach (their checks went with them).
    from backpost import debrief, debrief_ui
    assert not hasattr(debrief, "mission_card"), "no mission card"
    # The live headline: one fact, no semicolon chain, no "more below" tail; it names the row's own reference.
    gc = debrief_ui.GC_REF_LABEL
    # The rows carry their shown value and reference; the delta is the gap of the two as shown
    rows = [{"metric": "percent_supersonic_speed", "label": "Supersonic", "value": "6.2%", "ref": "12.6%",
             "delta": "−6%", "status": "worse", "ref_label": gc},
            {"metric": "score", "label": "Score", "value": "210", "ref": "244", "delta": "−34", "status": "worse",
             "ref_label": gc},
            {"metric": "avg_speed", "label": "Average speed", "value": "49 km/h", "ref": "54 km/h",
             "delta": "−5 km/h", "status": "worse", "ref_label": "Champion median"},
            {"metric": "goals", "label": "Goals", "value": "0", "ref": "0.8", "delta": "0 vs 0.8",
             "status": "worse", "ref_label": gc},
            {"metric": "shots", "label": "Shots", "value": "1", "ref": "2.4", "delta": "1 vs 2.4",
             "status": "worse", "ref_label": gc}]
    line = {"score": 210, "goals": 0, "assists": 0, "saves": 1, "shots": 1}
    result = {"word": "Loss", "own": 1, "opp": 3}
    for sample in (rows, rows[2:], rows + [{"metric": "avg_boost_amount", "label": "Boost held", "value": "48",
                                             "ref": "40", "delta": "+8", "status": "better", "ref_label": gc}],
                   [dict(row, status="better", delta=row["delta"].replace("−", "+").replace("below", "above"))
                    for row in rows[:3]]):
        head = debrief_ui.live_headline(sample, result, line)["line"]
        assert ";" not in head and "more below" not in head, head
        # The live sheet shows counts only, so the headline names no stat: the slot reads the result of `result`
        # above (Loss, 1, 3)
        assert head == "Loss 1-3", ("the live headline slot is the result", head)
    # An abandoned match still has its line (TEXT["abandoned"]); any other game has no verdict line (None)
    abandoned = debrief.verdict({"player_id": "Epic:x", "saves": 1, "opp_score": 2}, [], abandoned=True)
    assert abandoned["line"] == debrief.TEXT["abandoned"], abandoned
    plain = debrief.verdict({"player_id": "Epic:x", "saves": 1, "opp_score": 2}, [])
    assert plain == {"line": None, "sub": "1 save"}, plain
    # The sub ends with "clean sheet" when no goal was conceded (was the pattern argument's clause)
    clean = debrief.verdict({"player_id": "Epic:x", "saves": 1, "opp_score": 0}, [])
    assert clean == {"line": None, "sub": "1 save · clean sheet"}, clean


def test_match_card_result_word_and_score_are_the_owner_team_first():
    from types import SimpleNamespace
    from backpost import overlay
    state = SimpleNamespace(owner_team=1, scores={0: 4, 1: 2}, ended_early=False, abandoned=False)
    assert [str(line) for line in overlay.match_card(state)] == ["Loss 2-4"]  # team 1 scored 2 of 6
    state.owner_team = 0
    assert [str(line) for line in overlay.match_card(state)] == ["Win 4-2"]


def test_live_sub_counts_use_singular_for_one_and_plural_otherwise():
    from backpost import debrief_ui
    result = {"word": "Win", "own": 3, "opp": 1}
    for goals, expected in ((1, "1 goal"), (2, "2 goals"), (0, "0 goals")):
        assert debrief_ui.live_headline([], result, {"goals": goals})["sub"] == expected
    assert debrief_ui.live_headline([], result, {"goals": 1, "assists": 1})["sub"] == "1 goal · 1 assist"
