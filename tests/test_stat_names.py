"""One name for each stat on every surface. stat_list.SITE_STATS is the one source: `label`
(the full name, lists) and `short` (the tile name). The owned label maps (report_fmt.LABELS, debrief.SHORT_LABELS),
the Progress cards (site keys, stat_list.short_name) and the highlights payload read it; none keeps a name of its
own for a stat of the site set."""
from __future__ import annotations

import re

from backpost import db, debrief, highlights, progress, report_fmt, stat_list


def _names_by_site_key(cards: list[dict]) -> dict[str, set[str]]:
    """{site key: every name an owned module gives it}: tile names and full names apart, so a key maps to two. `cards`:
    the stat cards of a Progress answer, named by the title the page draws (the answer's `label`)."""
    got: dict[str, set[str]] = {}

    def add(metric, name):
        key = stat_list.REPLAY_KEYS.get(metric)
        if key in stat_list.SITE_STATS:
            got.setdefault(key, set()).add(name)

    for metric, name in report_fmt.LABELS.items():
        add(metric, name)
    for key, name in debrief.SHORT_LABELS.items():
        add(debrief._METRIC_KEYS.get(key, key), name)
    for card in cards:
        got.setdefault(card["key"], set()).add(card["label"])
    return got


def test_owned_modules_give_one_tile_name_per_stat_key():
    """Fails when two owned modules give different names for one site key (the old "Time at supersonic" on Home,
    "Supersonic" on Progress, "Percent at supersonic speed" in the lists)."""
    got = _names_by_site_key(())
    assert {"movement.percent_supersonic_speed", "positioning.percent_behind_ball", "boost.bcpm",
            "movement.avg_speed", "core.shots"} <= set(got)
    for key, names in got.items():
        assert names == {stat_list.SITE_STATS[key]["short"]}, (key, names)


def test_highlights_read_the_one_source():
    """The highlight payload's label and short are the registry's full and tile names (no name of its own)."""
    c = highlights.Candidate(key="movement.percent_supersonic_speed", value=14.0, own_n=6, own_mean=12.0, own_sd=1.0,
                             own_diff=2.0, own_z=2.0, band=None, band_median=None, band_spread=None, band_diff=None,
                             band_z=None)
    h = highlights.highlight(c, None)
    w = stat_list.SITE_STATS["movement.percent_supersonic_speed"]
    assert (h["label"], h["short"]) == (w["label"], w["short"]) == ("Percent at supersonic speed", "Supersonic")


def test_review_names():
    """The glossary names: tiles lead with the thing, the value carries the %."""
    short = {k: w["short"] for k, w in stat_list.SITE_STATS.items()}
    assert short["movement.percent_supersonic_speed"] == "Supersonic"
    assert short["boost.percent_zero_boost"] == "Zero boost"
    assert short["boost.time_zero_boost"] == "Zero boost time"
    assert short["positioning.percent_behind_ball"] == "Behind the ball"
    assert short["positioning.percent_most_back"] == "Furthest back"
    assert short["boost.bcpm"] == "Boost per min"
    assert report_fmt.LABELS["percent_zero_boost"] == "Zero boost", "was 'Time on empty boost' over a percent"
    assert report_fmt.LABELS["percent_defensive_half"] == "Defensive half", "was 'Time in your half' over a percent"
    assert stat_list.short_name("movement.avg_speed") == "Average speed", "was 'Speed' on Progress, 'Average speed' elsewhere"
    assert stat_list.KEPT[0] == "movement.percent_high_air"  # first of KEPT in SSL order
    assert stat_list.KEPT[1] == "movement.percent_supersonic_speed"


def test_one_word_per_thing_in_the_names():
    """No name leads a tile with "Percent" or "Time"; one spelling of furthest; the site's "neutral" third; the
    glossary's "Goals against" (never "conceded"); every name unique so a label maps back to one stat."""
    entries = stat_list.SITE_STATS.values()
    for w in entries:
        assert not re.match(r"(Percent|Time)\b", w["short"]), w
        for name in (w["label"], w["short"]):
            assert "farthest" not in name.lower() and "middle third" not in name and "conceded" not in name, name
    shorts = [w["short"] for w in entries]
    labels = [w["label"] for w in entries]
    assert len(set(shorts)) == len(shorts) and len(set(labels)) == len(labels)
    assert len(set(report_fmt.LABELS.values())) == len(report_fmt.LABELS), "matches.match_detail maps a label back"


def test_stored_names_do_not_change():
    """Only the words change: the site keys and the games-column metric keys stay as stored."""
    assert set(report_fmt.LABELS) == {"goals", "shots", "saves", "assists", "score", "shooting_percentage", "bpm",
                                      "bcpm", "avg_amount", "percent_zero_boost", "amount_stolen", "avg_speed",
                                      "percent_supersonic_speed", "percent_behind_ball", "percent_defensive_half"}
    assert set(debrief.SHORT_LABELS) == {"shots", "score", "saves", "percent_behind_ball", "percent_supersonic"}
    assert set(stat_list.SITE_STATS) == stat_list.SHOWN


def test_off_site_stats_keep_their_words():
    """boost.bpm ("Boost used per minute") and boost.avg_amount are not in the shown site set (stat_list.HIDDEN):
    not added to the source, their old words unchanged."""
    assert "boost.bpm" not in stat_list.SITE_STATS and "boost.avg_amount" not in stat_list.SITE_STATS
    assert report_fmt.LABELS["bpm"] == "Boost used per minute" and report_fmt.LABELS["avg_amount"] == "Average boost"
    assert stat_list.metric_short_name("bpm") is None
