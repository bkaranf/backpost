"""Only rules that require the text of a UI source file belong here.

One parametrized test. Each row: the rule's name, the main source file under ui/src (a check may read more files of
ui/src), and a check: a function of that file's text that returns a list of problems (empty when the rule holds). A
rule the user can see drawn is tested drawn, not here.

The Progress rows (owner ruling, never blank): a Progress playlist, range or rank switch
keeps the old page drawn, whole and at full opacity, until the new numbers are in. The css part of that contract,
read from ui/src/surfaces/progress.css (the motion itself: tests/test_progress_switch_slow.py):
- no page dim on a load or a switch (the .pg[aria-busy] dim and the rank click's pg-band-busy dim are gone);
- the caption is never hidden (no .pg-cap-out: the empty frame and the loading boxes are gone);
- the switch frame adds no transition or animation of its own (the arrival is Web Animations);
- under reduced motion the Stat trend layers draw no animation."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import re

import pytest

from rulings import COMPARISON_WORDS, judgement_words_in
from test_overlay_faces import CSS as FACE_CSS, WEIGHT_ONLY_CSS, faces_missing, faces_ts, faces_unused
from test_overlay_faces import weights_drawn, weights_missing
from test_removed_feature_words import EPIC_ONLY, REMOVED, STEAM

UI_SRC = Path(__file__).resolve().parents[1] / "ui" / "src"

PROGRESS_CSS = "surfaces/progress.css"
PROGRESS = '[data-ui-surface="progress"]'


def _css_rules(css: str) -> list[tuple[str, str]]:
    """(selector, declarations) of every flat rule in `css`."""
    return re.findall(r"([^{}]+)\{([^}]*)\}", css)


def no_page_dim_on_a_load_or_a_switch(css: str) -> list[str]:
    # a rule on the page root, its body or the rank parts that lowers opacity; only the trend's own busy dim stays
    trend_busy = f'{PROGRESS} .pg-trend-body[aria-busy="true"]'
    dims = [sel.strip() for sel, body in _css_rules(css)
            if re.search(r"\.pg(\[|:not)|\.pg-band-busy|\.pg-body|\.pg-fade", sel) and sel.strip() != trend_busy
            and re.search(r"opacity:\s*(0|\.\d)", body)]
    problems = [f"page dim: {sel}" for sel in dims]
    if "pg-band-busy" in css:
        problems.append("pg-band-busy is still in the css")
    return problems


def caption_is_never_hidden(css: str) -> list[str]:
    problems = []
    if ".pg-cap-out" in css:
        problems.append(".pg-cap-out is still in the css")
    for sel, body in _css_rules(css):
        if re.search(r"\.pg-cap(?![\w-])", sel):
            if re.search(r"opacity:\s*0(?![.\d])|visibility:\s*hidden|display:\s*none", body):
                problems.append(f"caption hidden: {sel.strip()} {{{body}}}")
    return problems


def switch_frame_holds_no_motion_of_its_own(css: str) -> list[str]:
    # the arrival is Web Animations (one mechanism); the frame css adds no transition or animation
    problems = []
    for sel in (".pg-fade", ".pg-fade-live"):
        selector = f"{PROGRESS} {sel}"
        found = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", css)
        if len(found) != 1:
            problems.append(f"{selector}: {len(found)} rules, not one: {found}")
            continue
        body = found[0]
        if "transition" in body or "animation" in body:
            problems.append(f"{sel} moves: {body}")
    return problems


def reduced_motion_trend_layers_do_not_animate(css: str) -> list[str]:
    blocks = re.findall(r"@media \(prefers-reduced-motion:reduce\)\{(.*?)\n\}", css, re.S)
    joined = "\n".join(blocks)
    problems = []
    if not re.search(r":is\(\.pg-trend-in,\.pg-trend-out\)\{animation:none\}", joined):
        problems.append(f"reduced motion: the trend layers still animate: {joined}")
    if not re.search(r"\.pg-trend-out\{display:none\}", joined):
        problems.append(f"reduced motion: the old trend layer is still drawn: {joined}")
    return problems


CONTROLLER = "shell/controller.ts"
# The controller's parts in files of their own: a rule of the controller reads them with it, wherever a line stands
CONTROLLER_PARTS = ("shell/core.ts", "shell/shortcuts.ts", "shell/restore.ts", "shell/journal.ts",
                    "shell/progress.ts")
SETUP = "surfaces/Setup.tsx"


def setup_mounts_the_journal_row(src: str) -> list[str]:
    want = "<JournalRowCard journal={props.journal} onOpenJournal={props.onOpenJournal} />"
    return [] if want in src else [f"Setup.tsx does not mount the row: {want}"]


def controller_journal_wiring(src: str) -> list[str]:
    """The Setup tab's verdict is its own; the reminders
    setting starts unknown and no surface draws a reminder until a settings or journal answer says it; journalProps
    and drawJournal pass a boolean; the journal card takes no stats callback; no extra settings read for the journal
    (the engine's entry tells the setting); the Journal page draws the journal stats."""
    problems = []
    for want in ("setup: setupVerdict(HS.checks, HS.replays),", "dot: false, reminders: null,",
                 "JR.reminders = e.incomplete;", "stats: journalStatsProps()"):
        if want not in src:
            problems.append(f"missing: {want}")
    if src.count("reminders: JR.reminders === true") != 2:
        problems.append("journalProps and drawJournal do not both pass a boolean")
    if "onStats" in src.split("function journalProps")[1].split("\n}\n")[0]:
        problems.append("journalProps hands a stats callback")
    if "loadSettings" in src.split("function loadJournal")[1].split("\n}\n")[0]:
        problems.append("loadJournal reads the settings")
    return problems


def fresh_key_reloads_the_list_and_the_home_session(src: str) -> list[str]:
    """A new game key asks the Matches list
    and the Last session again. The Progress half is drawn in tests/test_progress_live_slow.py."""
    latest = src.split("function renderLatest(")[1].split("\n}\n")[0]
    fresh = re.search(r"if \(fresh\) \{([^}]*)\}", latest)
    if not fresh:
        return ["renderLatest: no `if (fresh) { ... }` block"]
    return [f"renderLatest: a fresh key no longer calls {call}" for call in ("loadList()", "loadHomeSession()")
            if call not in fresh.group(1)]


def _read(rel: str) -> str:
    files = (rel, *CONTROLLER_PARTS) if rel == CONTROLLER else (rel,)
    return "".join((UI_SRC / file).read_text(encoding="utf-8") for file in files)


def _from_asserts(check: Callable[[str], None]) -> Callable[[str], list[str]]:
    """A check written with asserts reports its failed assert as the one problem."""
    def run(text: str) -> list[str]:
        try:
            check(text)
        except AssertionError as err:
            return [f"{check.__name__}: {err}"]
        return []
    run.__name__ = check.__name__
    run.__doc__ = check.__doc__
    return run


# The drawn checks are tests/test_matches_controls_slow.py
# and tests/test_report_slow.py.

@_from_asserts
def caption_row_children_take_the_caption_type(css: str) -> None:
    """The line key and the captions are their own elements; the theme's :where(p) rule beats inherited values, so
    they carry the caption size, weight 500 and the secondary colour themselves."""
    m = re.search(r'\[data-ui-surface="matches-list"\] \.ml-key\{([^}]*)\}', css)
    assert m, "no caption rule on .ml-key"
    body = m.group(1)
    for want in ("font-size:var(--fs-caption)", "line-height:var(--lh-caption)",
                 "font-weight:var(--font-weight-medium)", "color:var(--color-text-secondary)"):
        assert want in body, (want, body)
    for sel in (".ml-sess-cap{", ".ml-form-cap{"):
        rule = css[css.index(sel):css.index("}", css.index(sel))]
        assert "font-weight:var(--font-weight-medium)" in rule, (sel, rule)


@_from_asserts
def head_keeps_its_height_and_rail_note_wraps(css: str) -> None:
    """After the larger rail score a real note
    ("Skipped: The replay could not be read") no longer fits one line of the rail, so it wraps and is never cut."""
    head = css[css.index('.ml-head{'):css.index("}", css.index('.ml-head{'))]
    assert "min-height:calc(var(--lh-caption) + var(--spacing-1) + var(--lh-highlight))" in head, head
    note = re.search(r"\.mr-sub > \.mr-note\{([^}]*)\}", css)
    assert note and "nowrap" not in note.group(1) and "ellipsis" not in note.group(1), note


@_from_asserts
def line_key_is_the_shared_visual_key_with_the_words(src: str) -> None:
    """The line key is the shared VisualKey. No sample mark (no dot, no ring); each
    colour named by its word in that colour, the words kept ("toward the higher ranks", "away from them")."""
    assert "from '../parts/VisualKey'" in src
    assert '<VisualKey className="ml-key" label="Key" items={LINE_KEY} />' in src
    key = src[src.index("const LINE_KEY"):src.index("function LineKey")]
    items = re.findall(r"text: (?:'([^']*)'|<>(.*?)</>)", key)
    words = [re.sub(r"<[^>]+>", "", plain or jsx) for plain, jsx in items]
    assert words == ["Difference to the rank median:",
                     "green outside the rank’s middle half, toward the higher ranks",
                     "red outside it, away from them",
                     "grey inside the middle half",
                     "white no rank trend"], words
    for side, word in (("better", "green"), ("worse", "red"), ("neutral", "grey"), ("none", "white")):
        assert f'<b data-side="{side}">{word}</b>' in key, side
    assert "mark: 'dot'" not in src and "mark: 'ring'" not in src
    assert key.count("mark: null") == 5


@_from_asserts
def visual_key_has_the_new_marks(tsx: str) -> None:
    css = _read("parts/visual-key.css")
    for mark in ("ring", "meter", "rank", "dashed-line"):
        assert f"'{mark}'" in tsx, mark
        assert f'[data-mark="{mark}"] .vk-s{{' in css, mark
    assert "'dashed-tick'" not in tsx and "dashed-tick" not in css


@_from_asserts
def match_card_key_stands_above_the_marks(src: str) -> None:
    """Audit rows 10 and 11: the card's key is drawn before the highlight tiles and the stat tiles or rows, and has a
    bar sample in the tiles' legend; #latest-legend keeps its words (the smoke fixtures pin them) and the samples are
    inline, so innerText keeps "Bar is you. Tick" on one line (tests/test_report_slow.py)."""
    body = src[src.index('<div className="mc-stats"'):]
    assert body.index("<RowsKey") < body.index("<HighlightTiles") < body.index("<Rows ")
    assert body.index("<TilesKey") < body.index("<HighlightTiles") < body.index('<ul id="latest-stats"')
    assert src.count('className="mc-key-bar"') == 1
    assert "const lead = 'Bar is you. ';" in src
    css = _read("surfaces/match-card.css")
    assert "#latest-legend > i.mc-key-bar{" in css
    legacy = css[css.index('#latest-legend:not(.mc-legend2){'):]
    assert legacy[:legacy.index("}")].count("display:block") == 1
    tick = css[css.index('#latest-legend > i{'):]
    assert "display:inline-block" in tick[:tick.index("}")]


# One colour rule for a stat's difference on every surface.

def _rules(css: str) -> dict:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return {sel.strip(): body for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)}


@_from_asserts
def the_side_colours_are_the_five_tokens_with_no_mark(css: str) -> None:
    rules = _rules(css)
    assert "var(--pr)" in rules['[data-ui-surface] .st-diff[data-side="better"]']
    assert "var(--dg)" in rules['[data-ui-surface] .st-diff[data-side="worse"]']
    assert "var(--color-text-secondary)" in rules['[data-ui-surface] .st-diff[data-side="neutral"]']
    assert "var(--color-text-primary)" in rules[
        '[data-ui-surface] .st-diff[data-side="none"],\n[data-ui-surface] .st-diff[data-side="usual"]']
    assert not any("::before" in sel or "::after" in sel for sel in rules)  # no dot, no ring
    base = rules["[data-ui-surface] .st-diff"]
    for part in ("font-variant-numeric:tabular-nums", "white-space:nowrap", "font-weight:var(--font-weight-semibold)"):
        assert part in base, part


@_from_asserts
def every_surface_draws_its_difference_with_the_part(hl: str) -> None:
    for name in ("Highlight.tsx", "StatSummary.tsx", "MatchView.tsx", "MatchViewAll.tsx", "Matches.tsx", "Sheet.tsx",
                 "MatchCard.tsx"):
        text = _read(f"surfaces/{name}")
        assert re.search(r"<Diff\s", text), name
        assert "st-diff" not in re.sub(r"//.*|/\*.*?\*/", "", text, flags=re.S), name  # only the part sets the class
    assert 'text={h.own_diff_text} side="usual" against="your usual"' in hl  # the usual's row: white, no side
    assert "side={highlightSide(h)}" in hl
    part = _read("parts/Diff.tsx")
    assert "[className, 'st-diff'].filter(Boolean).join(' ')" in part and "data-side={side}" in part


@_from_asserts
def every_band_track_is_the_violet_band_and_the_usual_line_keeps_no_side_colour(ledger_css: str) -> None:
    ledger = _rules(ledger_css)
    assert "var(--band-colour)" in ledger[":where([data-ui-surface]) .lg-col-rank"]
    assert "var(--rank-ssl)" in ledger[":where([data-ui-surface]) .lg-col-ssl"]
    session = _rules(_read("surfaces/session.css"))
    assert not any(":not([data-side])" in sel for sel in session)  # the part colours every difference


# Columns and side-by-side cards end level, within 1 px: column_layouts() finds every column layout in ui/src CSS
# (the level-table check against excluded tools/ui_smoke_pages.mjs lives in tests/test_ui_source_rules_private.py).
# - a grid with two or more column tracks, each a share of the width (fr) or a column of 200 px or more (a rail); tracks
#   of fixed small widths or of content sizes are the cells of a table row, not columns;
# - a flex row of cards: a rule that lays a class out as a flex row, whose element in a .tsx holds a Card, or an
#   element of a class "...-card" or "...-col", as a direct child.


def _tracks(value: str) -> list[str]:
    """The column tracks of a grid-template-columns value, repeat() written out (auto-fill and auto-fit: two)."""
    def written(m: re.Match) -> str:
        count = 2 if m.group(1) in ("auto-fill", "auto-fit") else int(m.group(1))
        return " ".join([m.group(2)] * count)
    while "repeat(" in value:
        value = re.sub(r"repeat\(\s*([\w-]+)\s*,\s*((?:[^()]|\([^()]*\))*)\)", written, value, count=1)
    return re.findall(r"[\w-]+\((?:[^()]|\([^()]*\))*\)|[^\s()]+", value)


def _column_track(track: str) -> bool:
    px = re.fullmatch(r"(\d+)px", track)
    return "fr" in track or bool(px and int(px.group(1)) >= 200)


def _subject(selector: str) -> str | None:
    """The class or id a rule lays out: the first one of its last compound (pseudo functions left out)."""
    last = re.sub(r":(?:has|not|is|where|nth-[\w-]+)\((?:[^()]|\([^()]*\))*\)", "", selector.strip()).split()
    names = re.findall(r"[.#][A-Za-z][\w-]*", last[-1]) if last else []
    return names[0] if names else None


def _flat_rules(css: str) -> list[tuple[str, str]]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"@(?:media|container|supports|layer)[^{]*\{", "", css)  # the rules inside a query are rules too
    return [(sel.strip(), body) for sel, body in _css_rules(css) if not sel.strip().startswith("@")]


def _jsx_children_of(tsx: str, cls: str) -> list[str]:
    """The opening tags of the direct children (by indent) of each element in `tsx` whose className holds `cls`."""
    lines, kids = tsx.splitlines(), []
    for i, line in enumerate(lines):
        if not re.search(rf"<\w+[^>]*className=[{{`\"'][^\"'`}}]*(?<![\w-]){re.escape(cls)}(?![\w-])", line):
            continue
        indent = len(line) - len(line.lstrip())
        for below in lines[i + 1:]:
            depth = len(below) - len(below.lstrip())
            if below.strip() and depth <= indent:
                break
            if depth == indent + 2 and below.lstrip().startswith("<"):
                kids.append(below.strip())
    return kids


def column_layouts() -> dict[str, str]:
    """Every column layout in the CSS of ui/src: its class or id -> the file that lays it out."""
    css = {f.relative_to(UI_SRC).as_posix(): f.read_text(encoding="utf-8") for f in sorted(UI_SRC.rglob("*.css"))}
    tsx = "\n".join(f.read_text(encoding="utf-8") for f in sorted(UI_SRC.rglob("*.tsx")))
    found: dict[str, str] = {}
    flex: dict[str, str] = {}
    column: set[str] = set()
    for name, text in css.items():
        for selectors, body in _flat_rules(text):
            for sel in selectors.split(","):
                subject = _subject(sel)
                if not subject:
                    continue
                grid = re.search(r"grid-template-columns:\s*([^;]+)", body)
                if grid and len(tracks := _tracks(grid.group(1))) >= 2 and all(map(_column_track, tracks)):
                    found.setdefault(subject, name)
                if re.search(r"display:\s*(?:inline-)?flex", body):
                    flex.setdefault(subject, name)
                if re.search(r"flex-direction:\s*column", body):
                    column.add(subject)
    card = re.compile(r"<Card\b|className=[{`\"'][^\"'`]*(?<![\w-])[\w-]+-(?:card|col)(?![\w-])")
    for subject, name in flex.items():
        if subject.startswith(".") and subject not in column and any(card.match(kid) or card.search(kid.split(">")[0])
                                                                     for kid in _jsx_children_of(tsx, subject[1:])):
            found.setdefault(subject, name)
    return found


BUSY_ARC_PATH = "M8 2a6 6 0 1 0 6 6"


def busy_arc_is_drawn_in_one_place(spinner_tsx: str) -> list[str]:
    """The 16 px busy spinner arc is drawn in one shared part (ui/src/parts/Spinner.tsx) and animated by one shared
    rule and one @keyframes in ui/src/states.css, with reduced motion stopping it."""
    problems: list[str] = []
    hits = [f.relative_to(UI_SRC).as_posix() for f in sorted(UI_SRC.rglob("*"))
            if f.is_file() and BUSY_ARC_PATH in f.read_text(encoding="utf-8", errors="ignore")]
    if hits != ["parts/Spinner.tsx"]:
        problems.append(f"busy arc path expected only in parts/Spinner.tsx, found in: {hits}")
    if BUSY_ARC_PATH not in spinner_tsx or 'className="backpost-arc"' not in spinner_tsx:
        problems.append("parts/Spinner.tsx does not draw the shared .backpost-arc path")
    css_files = {f.relative_to(UI_SRC).as_posix(): f.read_text(encoding="utf-8") for f in sorted(UI_SRC.rglob("*.css"))}
    arc_rules = [name for name, text in css_files.items() if re.search(r"\.(?:backpost|st|su)-arc\b", text)]
    if arc_rules != ["states.css"]:
        problems.append(f"arc style rule expected only in states.css, found in: {arc_rules}")
    arc_kf = [name for name, text in css_files.items()
              if re.search(r"@keyframes\s+(?:backpost-arc|st|su)-spin\b", text)]
    if arc_kf != ["states.css"]:
        problems.append(f"arc @keyframes expected only in states.css, found in: {arc_kf}")
    return problems


def _every_file(suffixes: tuple[str, ...], main: str, main_text: str):
    """(path under ui/src, text) of every ui/src file with one of `suffixes`; the row's main file is the text it got."""
    for path in sorted(UI_SRC.rglob("*")):
        if path.suffix in suffixes and path.is_file():
            rel = path.relative_to(UI_SRC).as_posix()
            yield rel, (main_text if rel == main else path.read_text(encoding="utf-8"))


def motion_literals_only_in_tokens(states: str) -> list[str]:
    """The shared motion scale owns CSS times and Bézier curves, including inline styles and Web Animations."""
    literal = re.compile(r"(?<![\w.-])(?:[+-]?(?:\d*\.)?\d+(?:e[+-]?\d+)?m?s(?![\w-])|cubic-bezier\s*\()"
                         r"|\bduration\s*:\s*\d", re.I)
    problems = []
    for rel, text in _every_file((".css", ".ts", ".tsx"), "states.css", states):
        if rel == "tokens.css":
            continue
        code = re.sub(r"/\*.*?\*/", lambda m: "\n" * m[0].count("\n"), text, flags=re.S)
        for n, line in enumerate(code.splitlines(), 1):
            if not line.lstrip().startswith("//") and (hit := literal.search(line)):
                problems.append(f"{rel}:{n}: {hit[0]} outside tokens.css")
    return problems


# The replay and download words. The engine's set and words.ts as it runs: tests/test_replay_words.py.
WORDS = "shell/words.ts"
SESSION = "surfaces/Session.tsx"


def session_never_says_a_bare_working(src: str) -> list[str]:
    return ["the state panel says a bare 'Working'"] if "'Working'" in src else []


def usual_card_reads_the_no_replay_count(src: str) -> list[str]:
    """StatViews.tsx draws the usual card's no-replay line from the engine's count and words."""
    return [f"StatViews.tsx does not read {want}" for want in ("u.no_replay", "usual_no_replay_many")
            if want not in src]


def no_watching_or_fetch_word_on_a_stop(words: str) -> list[str]:
    """A stop state's Home row never says "Watching stopped" (its words: words.ts and controller.ts)."""
    return [f"{rel}: {word}" for rel, text in ((WORDS, words), (CONTROLLER, _read(CONTROLLER)))
            for word in ("Watching stopped", "Fetch failed", "Another fetch") if word in text]


REPLAY_WORD_PAGES = (SESSION, "surfaces/Matches.tsx", "surfaces/MatchViewLive.tsx")


def pages_hold_no_replay_word_of_their_own(session: str) -> list[str]:
    """The page's own copies come from words.ts only: Session.tsx, Matches.tsx and the live-only match pane (the live
    rows' line is there) hold no replay word of their own."""
    texts = {SESSION: session, **{rel: _read(rel) for rel in REPLAY_WORD_PAGES[1:]}}
    return [f"{rel}: {word}" for rel, src in texts.items()
            for word in ("'Replay coming'", "'No replay'", "'Downloading your replays'", "Skipped/", "'Reading replay")
            if word in src]


def _shown_strings(text: str) -> list:
    """The quoted strings of a TypeScript source outside comment lines (//, /* */ and JSDoc lines)."""
    code = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    code = "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("//"))
    code = re.sub(r"\s//[^'`\"\n]*$", "", code, flags=re.M)  # a comment after code with no quote in it
    return re.findall(r"'([^'\n]*)'", code) + re.findall(r"`([^`\n]*)`", code) + re.findall(r'"([^"\n]*)"', code)


def no_analysed_or_fetch_word_in_a_shown_string(words: str) -> list[str]:
    """The pages say "read" and "download"; no shown string (one with a space: a sentence, not a state id) of a .ts or
    .tsx file holds "analysed", "analysing", "fetch" or "fetched"."""
    return [f"{rel}: {s}" for rel, text in _every_file((".ts", ".tsx"), WORDS, words) for s in _shown_strings(text)
            if " " in s and re.search(r"\b(?:[Aa]nalys\w*|[Ff]etch(?:ed|ing)?)\b", s)]


def no_control_character_in_the_ui_source(matches: str) -> list[str]:
    """The stopped session wrote a raw backspace (a failed "\\b" escape) into Matches.tsx; no ui source file holds a
    control character other than tab, newline and carriage return."""
    return [rel for rel, text in _every_file((".ts", ".tsx", ".css"), "surfaces/Matches.tsx", matches)
            if any(ord(c) < 32 and c not in "\t\n\r" for c in text)]


def session_css_draws_the_per_game_table(css: str) -> list[str]:
    """Stats per match on Session uses PerGameTable (.pgt), not the old .ss-tiles grid."""
    problems = []
    if ".ss-tiles" in css:
        problems.append("dead .ss-tiles rule still in session.css")
    if '[data-ui-surface="session"] .pgt-wrap{' not in css:
        problems.append("PerGameTable rules missing from session.css")
    return problems


def session_strings_never_say_tonight(src: str) -> list[str]:
    """No string of the Session surface says "tonight" (the card's words: tests/test_session_usual_card.py)."""
    strings = re.findall(r"'([^'\n]*)'|\"([^\"\n]*)\"|>([^<>{}\n]+)<", src)
    return [f"a Session string says tonight: {''.join(s)}" for s in strings
            if re.search(r"\btonight", "".join(s), re.I)]


JOURNAL_FILES = ("surfaces/JournalPage.tsx", "surfaces/Journal.tsx", "surfaces/JournalStats.tsx",
                 "surfaces/journalLogic.ts", "surfaces/JournalNotice.tsx")


def journal_words_never_judge(page: str) -> list[str]:
    """Stats only: the journal's words never judge (the shared judgement words, better, worse, avoid, healthy)."""
    problems = []
    for rel in JOURNAL_FILES:
        src = page if rel == JOURNAL_FILES[0] else _read(rel)
        strings = re.findall(r"'([^'\n]*)'|`([^`\n]*)`|>([^<>{}\n]+)<", src)
        words = " ".join("".join(s) for s in strings).lower()
        hits = judgement_words_in(words, (*COMPARISON_WORDS, "avoid", "healthy"))
        if hits:
            problems.append(f"{rel}: {hits}")
    return problems


# The stylesheets both windows share ship once, as base.css (the built sheets and the pages: tests/test_ui_css_once.py).
SHARED_STYLESHEETS = ["@astryxdesign/core/reset.css", "@astryxdesign/core/astryx.css",
                      "@astryxdesign/theme-neutral/theme.css", "./fonts-figtree.css", "./tokens.css"]


def _imports(text: str) -> list[str]:
    return re.findall(r"^import '([^']+)';$", text, re.M)


@_from_asserts
def base_entry_holds_the_shared_stylesheets_in_cascade_order(text: str) -> None:
    assert _imports(text) == SHARED_STYLESHEETS
    assert not re.search(r"^(export|const|let|function)\b", text, re.M), "base-entry.ts must import stylesheets only"


def the_bundles_no_longer_import_the_shared_stylesheets(app_entry: str) -> list[str]:
    texts = {"app-entry.tsx": app_entry, "overlay-entry.tsx": _read("overlay-entry.tsx")}
    problems = []
    for entry, text in texts.items():
        got = set(_imports(text)) & set(SHARED_STYLESHEETS)
        if got:
            problems.append(f"{entry} imports the shared stylesheets again: {sorted(got)}")
    return problems


# Removed-feature words stay out of the three UI word files; a Steam word only on a line that names the Epic-only
# notice. The word list and its own test: tests/test_removed_feature_words.py.
WORD_FILES = (WORDS, "surfaces/rowWords.ts", "shell/saveWord.ts")


def _word_file_lines(words: str):
    for rel in WORD_FILES:
        text = words if rel == WORDS else _read(rel)
        for n, line in enumerate(text.splitlines(), 1):
            yield rel, n, line


def word_files_hold_no_removed_feature_word(words: str) -> list[str]:
    return [f"{rel}:{n}: {line.strip()}" for rel, n, line in _word_file_lines(words) if REMOVED.search(line)]


def steam_only_in_the_epic_only_notice(words: str) -> list[str]:
    return [f"{rel}:{n}: {line.strip()}" for rel, n, line in _word_file_lines(words)
            if STEAM.search(line) and not EPIC_ONLY.search(line)]


# The faces the overlay pill and sheet wait for (ui/src/surfaces/faces.ts as it runs; the css readers and their tests
# on made-up css: tests/test_overlay_faces.py): each surface's list holds every face its css draws and no other, the
# px of each role is its --fs-* token, and every weight highlight.css draws for a surface is in its list.
def _overlay_css(surface: str, main_text: str) -> str:
    """The css a surface draws (test_overlay_faces.CSS), its first file the text the row got."""
    rest = FACE_CSS[surface][1:]
    return "\n".join([main_text, *((UI_SRC / "surfaces" / name).read_text(encoding="utf-8") for name in rest)])


def face_sizes_are_the_type_scale_tokens(tokens_css: str) -> list[str]:
    """Each role's px is its --fs-* token of tokens.css, and every token has a role."""
    tokens = {name: int(px) for name, px in re.findall(r"--fs-([a-z]+)\s*:\s*(\d+)px\s*;", tokens_css)}
    if not tokens:
        return ["tokens.css holds no --fs-* token"]
    sizes = faces_ts()["sizes"]
    return [] if sizes == tokens else [f"faces.ts SIZE_PX {sizes} is not tokens.css {tokens}"]


def every_face_the_css_draws_is_listed(surface: str) -> Callable[[str], list[str]]:
    """Every weight and size the surface's css draws is in its list; no font declaration uses a raw size."""
    def check(css: str) -> list[str]:
        return faces_missing(_overlay_css(surface, css), faces_ts()[surface])
    return check


def every_listed_face_is_drawn(surface: str) -> Callable[[str], list[str]]:
    """A css size change that leaves a list entry behind fails: each entry is a pair some rule sets."""
    def check(css: str) -> list[str]:
        return faces_unused(_overlay_css(surface, css), faces_ts()[surface])
    return check


def every_highlight_weight_is_listed(surface: str) -> Callable[[str], list[str]]:
    """Every weight highlight.css draws for a surface is in its list, ignoring sizes the host overrides."""
    def check(css: str) -> list[str]:
        drawn, _ = weights_drawn(css, surface)
        if not drawn:
            return [f"highlight.css: no weight read for {surface}"]
        return weights_missing(css, faces_ts()[surface], surface)
    return check


# (rule name, source file under ui/src, check)
@_from_asserts
def match_view_stats_checks_team_own_key(text: str) -> None:
    assert "active.key === 'team:own'" in text
    assert "active.key === 'own'" not in text


@_from_asserts
def rank_emblem_uses_rank_tokens_and_neutral_unknown(text: str) -> None:
    assert "data-chip-band={known}" in text and "'unknown'" in text
    assert not re.search(r"#[0-9a-fA-F]{6}", text)
    css = _read("surfaces/match-view.css")
    assert "var(--rank-" in css and 'data-chip-band="unknown"' in css


@_from_asserts
def progress_tab_does_not_fetch_journal_stats(text: str) -> None:
    draw_progress = text.split("function drawProgress(")[1].split("\n}\n")[0]
    assert "journalStatsProps" not in draw_progress and "journal:" not in draw_progress
    load_js = text.split("function loadJournalStats(")[1].split("\n}\n")[0]
    assert "drawProgress(" not in load_js
    js_props = text.split("function journalStatsProps(")[1].split("\n}\n")[0]
    assert "drawProgress(" not in js_props
    go_body = text.split("function go(")[1].split("\n}\n")[0]
    load_lines = [line.strip() for line in go_body.splitlines() if "loadJournalStats(" in line]
    assert load_lines and all("name === 'journal'" in line and "progress" not in line for line in load_lines)


RULES: list[tuple[str, str, Callable[[str], list[str]]]] = [
    ("no-page-dim", PROGRESS_CSS, no_page_dim_on_a_load_or_a_switch),
    ("caption-never-hidden", PROGRESS_CSS, caption_is_never_hidden),
    ("switch-frame-no-motion", PROGRESS_CSS, switch_frame_holds_no_motion_of_its_own),
    ("reduced-motion-trend", PROGRESS_CSS, reduced_motion_trend_layers_do_not_animate),
    ("setup-mounts-the-journal-row", SETUP, setup_mounts_the_journal_row),
    ("controller-journal-wiring", CONTROLLER, controller_journal_wiring),
    ("fresh-key-reloads-list-and-home", CONTROLLER, fresh_key_reloads_the_list_and_the_home_session),
    ("caption-row-children", "surfaces/matches.css", caption_row_children_take_the_caption_type),
    ("head-height-rail-note", "surfaces/matches.css", head_keeps_its_height_and_rail_note_wraps),
    ("line-key-shared-visual-key", "surfaces/Matches.tsx",
     line_key_is_the_shared_visual_key_with_the_words),
    ("visual-key-marks", "parts/VisualKey.tsx", visual_key_has_the_new_marks),
    ("match-card-key-above-marks", "surfaces/MatchCard.tsx", match_card_key_stands_above_the_marks),
    ("side-colours-five-tokens", "surfaces/stat-side.css", the_side_colours_are_the_five_tokens_with_no_mark),
    ("surfaces-draw-diff-with-the-part", "surfaces/Highlight.tsx",
     every_surface_draws_its_difference_with_the_part),
    ("band-track-violet", "parts/ledger.css",
     every_band_track_is_the_violet_band_and_the_usual_line_keeps_no_side_colour),
    ("busy-arc-drawn-in-one-place", "parts/Spinner.tsx", busy_arc_is_drawn_in_one_place),
    ("motion-literals-only-in-tokens", "states.css", motion_literals_only_in_tokens),
    ("session-no-bare-working", SESSION, session_never_says_a_bare_working),
    ("usual-card-reads-no-replay-count", "surfaces/StatViews.tsx", usual_card_reads_the_no_replay_count),
    ("no-watching-or-fetch-word-on-a-stop", WORDS, no_watching_or_fetch_word_on_a_stop),
    ("pages-hold-no-replay-word", SESSION, pages_hold_no_replay_word_of_their_own),
    ("no-analysed-or-fetch-shown-string", WORDS, no_analysed_or_fetch_word_in_a_shown_string),
    ("no-control-character", "surfaces/Matches.tsx", no_control_character_in_the_ui_source),
    ("session-css-per-game-table", "surfaces/session.css", session_css_draws_the_per_game_table),
    ("session-strings-no-tonight", SESSION, session_strings_never_say_tonight),
    ("journal-words-never-judge", JOURNAL_FILES[0], journal_words_never_judge),
    ("base-entry-shared-stylesheets-only", "base-entry.ts", base_entry_holds_the_shared_stylesheets_in_cascade_order),
    ("bundles-skip-shared-stylesheets", "app-entry.tsx", the_bundles_no_longer_import_the_shared_stylesheets),
    ("word-files-no-removed-feature-word", WORDS, word_files_hold_no_removed_feature_word),
    ("steam-only-in-epic-only-notice", WORDS, steam_only_in_the_epic_only_notice),
    ("overlay-face-sizes-type-tokens", "tokens.css", face_sizes_are_the_type_scale_tokens),
    ("match-view-stats-team-own", "surfaces/MatchViewStats.tsx", match_view_stats_checks_team_own_key),
    ("rank-emblem-uses-tokens", "surfaces/MatchViewParts.tsx", rank_emblem_uses_rank_tokens_and_neutral_unknown),
    ("progress-never-fetches-journal-stats", CONTROLLER, progress_tab_does_not_fetch_journal_stats),
    *((f"{surface}-faces-drawn-are-listed", f"surfaces/{FACE_CSS[surface][0]}",
       every_face_the_css_draws_is_listed(surface)) for surface in sorted(FACE_CSS)),
    *((f"{surface}-listed-faces-are-drawn", f"surfaces/{FACE_CSS[surface][0]}",
       every_listed_face_is_drawn(surface)) for surface in sorted(FACE_CSS)),
    *((f"{surface}-highlight-weights-listed", f"surfaces/{WEIGHT_ONLY_CSS}",
       every_highlight_weight_is_listed(surface)) for surface in sorted(FACE_CSS)),
]


@pytest.mark.parametrize(("ruling", "source", "check"), RULES, ids=[row[0] for row in RULES])
def test_ui_source_rule(ruling: str, source: str, check: Callable[[str], list[str]]) -> None:
    assert check(_read(source)) == [], (ruling, source)
