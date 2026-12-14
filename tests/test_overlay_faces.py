"""The faces the overlay pill and sheet wait for before they report a render (ui/src/surfaces/faces.ts), read
under Node's type stripping. The px of each role are the --fs-* tokens of ui/src/tokens.css; each surface's list holds
every weight and size its css draws (the pill: pill.css and keyhint.css, the keycaps of line 3; the sheet: sheet.css,
which also sets the size of the highlight tiles it draws), and no face that no rule draws. So a css size change that the
list misses fails here, before a first frame draws in a stand-in face.

highlight.css stays out of the pair sets (its line takes the host's size and the sheet sets its own sizes on the tiles),
and is scanned for weights alone against the surface that draws each selector (line rules for pill, tile/empty rules for
sheet, shared or unknown rules for both) so a new weight there without a list entry fails. The checks read the css text
on purpose: a drawn check could only see the faces of one payload. Those checks of the real css are rows of
tests/test_ui_source_rules.py; this file holds the css readers, their tests on made-up css and the faces' runtime."""
from __future__ import annotations

from collections.abc import Callable
from functools import cache
import re

import pytest

from helpers_node_ts import ROOT, run_ts

SURFACES = ROOT / "ui" / "src" / "surfaces"
CSS = {
    "pill": ["pill.css", "keyhint.css"],
    "sheet": ["sheet.css"],
}
WEIGHT_ONLY_CSS = "highlight.css"

SCRIPT = r"""
const checked = [], loaded = [];
globalThis.document = {fonts: {
  check: face => { checked.push(face); return face !== '600 16px Figtree'; },
  load: face => { loaded.push(face); return face === '500 16px Figtree' ? Promise.reject(new Error('no file')) : Promise.resolve([]); },
}};
const pillReady = m.facesLoaded(m.PILL_FACES);
const pillChecked = checked.splice(0);
const sheetReady = m.facesLoaded(m.SHEET_FACES);
let ended = false;
await m.loadFaces(m.SHEET_FACES).then(() => { ended = true; });
out({
  sizes: m.SIZE_PX,
  pill: m.PILL_FACES,
  sheet: m.SHEET_FACES,
  pillText: m.PILL_FACES.map(m.faceText),
  sheetText: m.SHEET_FACES.map(m.faceText),
  pillReady, pillChecked, sheetReady, loaded, ended,
});
"""


@cache
def faces_ts() -> dict:
    """faces.ts as it runs, once: the rows of tests/test_ui_source_rules.py read its lists too."""
    return run_ts("surfaces/faces.ts", SCRIPT)


@pytest.fixture(scope="module")
def got():
    return faces_ts()


_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_BLOCK = re.compile(r"([^{}]*)\{([^{}]*)\}")
_FONT_DECL = re.compile(r"(?<![-\w])font(?:-(weight|size))?\s*:\s*([^;]+)")
_SHORT_FACE = re.compile(r"(\d{3})\s+var\(--fs-([a-z]+)\)")


# Highlight.tsx: Pill draws HighlightLine (.hl-line, .hl-label, .hl-value, .hl-cmp, .hl-ref); Sheet draws
# HighlightTiles and HighlightEmpty (.hl-tile*, .hl-n<k>, .hl-meter, .hl-tick-*, .hl-row*, .hl-key, .hl-empty).
# Shared selectors (.hl-diff) and any other class count for both surfaces so nothing is silently skipped.
_HL_SURFACE_ONLY = {
    "pill": re.compile(r"\.hl-(?:line|label|value|cmp|ref)(?![-\w])"),
    "sheet": re.compile(r"\.hl-(?:tiles?|tile-[-\w]+|n\d+|meter|tick-[-\w]+|row(?:-[-\w]+)?|key|empty)(?![-\w])"),
}


def _highlight_surfaces(selector: str) -> set[str]:
    """Which overlay surfaces a highlight.css selector can match."""
    surfaces: set[str] = set()
    for part in selector.split(","):
        hits = {name for name, pat in _HL_SURFACE_ONLY.items() if pat.search(part)}
        surfaces.update(hits or _HL_SURFACE_ONLY.keys())
    return surfaces


def faces_drawn(
    css: str,
    keep: Callable[[str], bool] | None = None,
    *,
    last_only: bool = False,
) -> tuple[set[tuple[int, str]], set[int], set[str], list[str]]:
    """The (weight, role) pairs the css sets in one rule, the weights and the roles it sets alone, and each font
    declaration it cannot read (a raw px size, a keyword weight). Counts every font/font-weight/font-size declaration
    in a rule by default (safe union for missing checks); with last_only=True only the last weight and last role per
    rule count (what the browser draws, for the unused check)."""
    pairs: set[tuple[int, str]] = set()
    weights: set[int] = set()
    roles: set[str] = set()
    odd: list[str] = []
    for selector, body in _BLOCK.findall(_COMMENT.sub("", css)):
        if keep is not None and not keep(selector):
            continue
        rule_weights: set[int] = set()
        rule_roles: set[str] = set()
        last_weight: int | None = None
        last_role: str | None = None
        for match in _FONT_DECL.finditer(body):
            kind, value = match[1], match[2].strip()
            if kind is None:
                face = _SHORT_FACE.match(value)
                if face:
                    w, r = int(face[1]), face[2]
                    rule_weights.add(w)
                    rule_roles.add(r)
                    last_weight, last_role = w, r
                else:
                    last_weight = last_role = None
                    odd.append(f"{selector.strip()}: font:{value}")
            elif kind == "weight":
                if re.fullmatch(r"\d{3}", value):
                    w = int(value)
                    rule_weights.add(w)
                    last_weight = w
                else:
                    last_weight = None
                    odd.append(f"{selector.strip()}: font-weight:{value}")
            else:
                size = re.fullmatch(r"var\(--fs-([a-z]+)\)", value)
                if size:
                    r = size[1]
                    rule_roles.add(r)
                    last_role = r
                else:
                    last_role = None
                    odd.append(f"{selector.strip()}: font-size:{value}")
        if last_only:
            if last_weight is not None and last_role is not None:
                pairs.add((last_weight, last_role))
            elif last_weight is not None:
                weights.add(last_weight)
            elif last_role is not None:
                roles.add(last_role)
        elif rule_weights and rule_roles:
            pairs.update((w, r) for w in rule_weights for r in rule_roles)
        else:
            weights.update(rule_weights)
            roles.update(rule_roles)
    return pairs, weights, roles, odd


def faces_missing(css: str, faces: list[list]) -> list[str]:
    """What the css draws that the list of faces does not hold: a pair, a weight alone, a role alone, an unread
    declaration."""
    have = {(int(w), r) for w, r in faces}
    pairs, weights, roles, odd = faces_drawn(css)
    out = [f"{w} {r}" for w, r in sorted(pairs - have)]
    out += [f"weight {w}" for w in sorted(weights - {w for w, _ in have})]
    out += [f"role {r}" for r in sorted(roles - {r for _, r in have})]
    return out + odd


def faces_unused(css: str, faces: list[list]) -> list[str]:
    """The list's faces that no rule of the css draws as its last weight and role pair."""
    pairs, _, _, _ = faces_drawn(css, last_only=True)
    return [f"{w} {r}" for w, r in faces if (int(w), r) not in pairs]


def _highlight_keep(surface: str | None) -> Callable[[str], bool] | None:
    return (lambda sel: surface in _highlight_surfaces(sel)) if surface is not None else None


def weights_drawn(css: str, surface: str | None = None) -> tuple[set[int], list[str]]:
    """Weights the css draws (from shorthand or font-weight) and any unread font/font-weight declaration. When surface
    is given, scans only highlight.css rules that surface draws."""
    pairs, weights, _, odd = faces_drawn(css, keep=_highlight_keep(surface))
    drawn = {w for w, _ in pairs} | weights
    bad = [item for item in odd if ": font-size:" not in item]
    return drawn, bad


def weights_missing(css: str, faces: list[list], surface: str | None = None) -> list[str]:
    """Weights the css draws (from shorthand or font-weight) that the list of faces does not hold, plus any unread
    font or font-weight declaration. When surface is given, scans only highlight.css rules that surface draws."""
    have = {int(w) for w, _ in faces}
    drawn, bad = weights_drawn(css, surface)
    return [f"weight {w}" for w in sorted(drawn - have)] + bad


def _css(surface: str) -> str:
    return "\n".join((SURFACES / name).read_text(encoding="utf-8") for name in CSS[surface])


def test_a_new_css_size_without_a_list_entry_fails(got):
    """The check reports a rule that draws a face the list lacks (a size moved in the css only), a
    weight or a size set alone outside the list, and a raw px size."""
    css = _css("pill") + """
[data-ui-surface="pill"] .new{font:700 var(--fs-title)/var(--lh-title) var(--font-family-body)}
[data-ui-surface="pill"] .bold{font-weight:400}
[data-ui-surface="pill"] .big{font-size:var(--fs-hero)}
[data-ui-surface="pill"] .raw{font:600 15px/20px var(--font-family-body)}
"""
    assert faces_missing(css, got["pill"]) == [
        "700 title",
        "weight 400",
        "role hero",
        '[data-ui-surface="pill"] .raw: font:600 15px/20px var(--font-family-body)',
    ]
    moved = _css("sheet").replace("font:700 var(--fs-hero)", "font:700 var(--fs-page)")
    assert faces_missing(moved, got["sheet"]) == ["700 page"]
    assert faces_unused(moved, got["sheet"]) == ["700 hero"]
    keycap = "font:600 var(--fs-row)/var(--lh-row) var(--font-family-body);"
    pill_css = _css("pill")
    assert keycap in pill_css
    assert faces_unused(pill_css.replace(keycap, keycap + "font-weight:500;"), got["pill"]) == ["600 row"]
    assert faces_unused(pill_css.replace(keycap, "font-weight:500;" + keycap), got["pill"]) == []
    hero = "font:700 var(--fs-hero)/var(--lh-hero) var(--font-family-body);"
    assert faces_unused(_css("sheet").replace(hero, hero + "font-size:var(--fs-body);"), got["sheet"]) == ["700 hero"]
    for rule in (
        '[data-ui-surface="pill"] .mix{font-weight:500;font:800 var(--fs-row)/var(--lh-row) var(--font-family-body)}',
        '[data-ui-surface="pill"] .mix{font:800 var(--fs-row)/var(--lh-row) var(--font-family-body);font-weight:500}',
    ):
        assert faces_missing(pill_css + "\n" + rule + "\n", got["pill"]) == ["800 row"]
    sheet_short = "font:800 var(--fs-body)/var(--lh-body) var(--font-family-body)"
    for rule in (
        f'[data-ui-surface="sheet"] .mix{{font-weight:500;{sheet_short}}}',
        f'[data-ui-surface="sheet"] .mix{{{sheet_short};font-weight:500}}',
    ):
        assert faces_missing(_css("sheet") + "\n" + rule + "\n", got["sheet"]) == ["800 body"]


@pytest.mark.parametrize("surface", sorted(CSS))
def test_a_new_highlight_weight_without_a_list_entry_fails(got, surface):
    """Adding weight 800 to a scratch copy of highlight.css fails the weight-only scan, whether set alone, paired with
    a size, in a font shorthand, or mixed with font-weight in either order; a non-numeric weight also fails; a
    sheet-only 400 does not fail pill."""
    base = (SURFACES / WEIGHT_ONLY_CSS).read_text(encoding="utf-8")
    assert weights_missing(base + "\n[data-ui-surface] .hl-heavy{font-weight:800}\n", got[surface], surface) == [
        "weight 800"
    ]
    assert weights_missing(
        base + "\n[data-ui-surface] .hl-heavy{font-size:var(--fs-caption);font-weight:800}\n", got[surface], surface
    ) == ["weight 800"]
    assert weights_missing(
        base + "\n[data-ui-surface] .hl-heavy{font:800 var(--fs-caption)/var(--lh-caption) var(--font-family-body)}\n",
        got[surface],
        surface,
    ) == ["weight 800"]
    assert weights_missing(base + "\n[data-ui-surface] .hl-bad{font-weight:bold}\n", got[surface], surface) == [
        "[data-ui-surface] .hl-bad: font-weight:bold"
    ]
    if surface == "pill":
        sel = "[data-ui-surface] .hl-line .hl-ref"
        short = "font:800 var(--fs-row)/var(--lh-row) var(--font-family-body)"
    else:
        sel = "[data-ui-surface] .hl-row"
        short = "font:800 var(--fs-caption)/var(--lh-caption) var(--font-family-body)"
    assert weights_missing(base + f"\n{sel}{{font-weight:500;{short}}}\n", got[surface], surface) == ["weight 800"]
    assert weights_missing(base + f"\n{sel}{{{short};font-weight:500}}\n", got[surface], surface) == ["weight 800"]
    assert weights_missing(
        base + "\n[data-ui-surface] .hl-tile-value{font-weight:400}\n", got[surface], surface
    ) == []
    assert weights_missing(
        base + "\n[data-ui-surface] .hl-line .hl-ref{font-weight:400}\n", got[surface], surface
    ) == (["weight 400"] if surface == "pill" else [])
    assert weights_missing(base + "\n[data-ui-surface] .hl-diff{font-weight:400}\n", got[surface], surface) == (
        ["weight 400"] if surface == "pill" else []
    )


def test_faces_read_as_the_font_loading_api_reads_them(got):
    """Weight, the token's px and the family; the pill keeps the faces it waited for before the faces list."""
    assert got["pillText"] == ["700 24px Figtree", "500 14px Figtree", "600 14px Figtree"]
    assert got["sheetText"] == ["700 72px Figtree", "700 24px Figtree", "600 20px Figtree", "600 16px Figtree",
                                "500 16px Figtree", "400 16px Figtree", "700 16px Figtree", "600 14px Figtree",
                                "400 14px Figtree"]


def test_the_ready_check_needs_every_face_and_a_failed_load_still_ends(got):
    """facesLoaded asks for each face and is false while one is missing; loadFaces loads each face and ends also when
    one load fails, so the surface draws rather than waits for ever."""
    assert got["pillReady"] is True and got["pillChecked"] == got["pillText"]
    assert got["sheetReady"] is False
    assert got["loaded"] == got["sheetText"] and got["ended"] is True
