"""The stylesheets both windows share ship once, as backpost/static/ui/base.css (ui/src/base-entry.ts),
not inside both app.css and overlay.css. ui/scripts/build.mjs fails a build whose bundle stylesheet carries them
again; the drawn pages (tools/ui_smoke.mjs, tests/test_app_shell_slow.py) check the looks that base.css brings. What
base-entry.ts and the two bundle entries import: rows of tests/test_ui_source_rules.py."""
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "backpost" / "static" / "ui"


def test_the_build_makes_base_first():
    text = (ROOT / "ui" / "scripts" / "build.mjs").read_text(encoding="utf-8")
    names = re.findall(r"^\s*\[(BASE|'\w+'), path\.join\(root, 'src', '([\w.-]+)'\)\]", text, re.M)
    assert names == [("BASE", "base-entry.ts"), ("'app'", "app-entry.tsx"), ("'overlay'", "overlay-entry.tsx")], names
    assert "const BASE = 'base';" in text


def test_each_page_loads_base_css_right_before_its_bundle_stylesheet():
    # ui/smoke/mount.html is the page of tools/ui_mount.mjs, which tests/test_page_check_tools_slow_private.py runs:
    # without base.css its probe surface has no Figtree, no theme token and no scoped reset, and that test fails
    for page, ui, bundle in (("backpost/static/app/app.html", "../ui/", "app.css"),
                             ("backpost/static/debrief/debrief.html", "../ui/", "overlay.css"),
                             ("ui/smoke/mount.html", "../../backpost/static/ui/", "app.css")):
        text = (ROOT / page).read_text(encoding="utf-8")
        links = re.findall(r'<link rel="stylesheet" href="([^"]+)">', text)
        assert links.count(f"{ui}base.css") == 1, (page, links)
        at = links.index(f"{ui}{bundle}")
        assert at > 0 and links[at - 1] == f"{ui}base.css", (page, links)


def test_the_built_sheets_carry_the_shared_rules_once():
    """The shipped output (the gate's ui build runs before the suite): the scoped reset, the Astryx and theme layers and
    the four Figtree faces are in base.css; app.css and overlay.css carry none of them again (before this check
    both held the same 3092 Astryx classes)."""
    ui = ROOT / "backpost" / "static" / "ui"
    assert (ui / "base.css").is_file(), "base.css is not built (ui: npm run build)"
    shared = {"scoped reset": r"@scope\s*\(\[data-ui-surface\]\)", "Astryx layer": r"@layer astryx-base\b",
              "theme layer": r"@layer astryx-theme\b", "reset layer": r"@layer reset\b", "face": r"@font-face\b",
              "font file": r"\.woff2\b"}
    base = (ui / "base.css").read_text(encoding="utf-8")
    for what, pattern in shared.items():
        assert re.search(pattern, base), f"base.css has no {what}"
    assert len(re.findall(r"@font-face\b", base)) == 4, "base.css: want the four Figtree faces"
    for name in ("app.css", "overlay.css"):
        text = (ui / name).read_text(encoding="utf-8")
        again = [what for what, pattern in shared.items() if re.search(pattern, text)]
        assert not again, f"{name} carries the shared stylesheets again: {again}"


def _atomic_classes_with_rules(css: str) -> set[str]:
    """Every StyleX atomic class (.x[a-z0-9]+) that appears in a rule selector of `css` (outside declarations)."""
    text = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    text = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", text)
    classes: set[str] = set()
    buf: list[str] = []
    # Track whether each open '{' is a rule declaration block (True) or an at-rule container (False).
    in_decl: list[bool] = []
    for ch in text:
        if ch == "{":
            header = "".join(buf).strip()
            buf.clear()
            inside_decl = bool(in_decl and in_decl[-1])
            if inside_decl or header.startswith("@"):
                in_decl.append(False)
            else:
                classes.update(re.findall(r"\.(x[a-z0-9]+)(?![A-Za-z0-9_-])", header))
                in_decl.append(True)
        elif ch == "}":
            buf.clear()
            if in_decl:
                in_decl.pop()
        elif ch == ";":
            buf.clear()
        else:
            if not (in_decl and in_decl[-1]):
                buf.append(ch)
    return classes


def test_base_css_ships_only_the_library_rules_the_bundles_name():
    """base.css stays under 125 KB and keeps a rule for every Astryx atomic class named in app.js or overlay.js."""
    base_path = UI / "base.css"
    astryx_path = ROOT / "ui" / "node_modules" / "@astryxdesign" / "core" / "dist" / "astryx.css"
    assert base_path.is_file(), "base.css is not built (ui: npm run build)"
    assert astryx_path.is_file(), "astryx.css is missing from ui/node_modules"
    size = base_path.stat().st_size
    assert size < 125_000, f"base.css is {size} bytes, want < 125000"
    tokens: set[str] = set()
    for name in ("app.js", "overlay.js"):
        tokens.update(re.findall(r"[A-Za-z0-9_-]+", (UI / name).read_text(encoding="utf-8")))
    library = _atomic_classes_with_rules(astryx_path.read_text(encoding="utf-8"))
    named = library & tokens
    assert named, "no Astryx atomic classes found in app.js / overlay.js"
    present = _atomic_classes_with_rules(base_path.read_text(encoding="utf-8"))
    missing = sorted(named - present)
    assert not missing, f"base.css dropped {len(missing)} named Astryx classes: {missing[:10]}"


# --- every list that checks the built bundle holds each file a page loads ---
def _page_loads(page: Path) -> set[str]:
    """The built ui files (backpost/static/ui) a page loads: each src= or href= outside a comment that resolves there."""
    text = re.sub(r"<!--.*?-->", "", page.read_text(encoding="utf-8"), flags=re.S)
    return {Path(ref).name for ref in re.findall(r'\b(?:src|href)="([^"?#]+)"', text)
            if (page.parent / ref).resolve().parent == UI.resolve()}


def _all_page_loads() -> dict[str, set[str]]:
    pages = [*(ROOT / "backpost" / "static").rglob("*.html"), *(ROOT / "ui" / "smoke").glob("*.html")]
    return {page.relative_to(ROOT).as_posix(): _page_loads(page) for page in sorted(pages)}


def _node_tool_lists() -> dict[str, tuple[list[str], set[str]]]:
    """Each node tool's BUNDLE (the built files it requires before it draws) and the pages it names. A tool that names
    no page (tools/ui_bundle_check.mjs) checks the whole bundle, so it must hold every page's files."""
    out = {}
    for tool in sorted((ROOT / "tools").glob("*.mjs")):
        text = tool.read_text(encoding="utf-8")
        found = re.search(r"^(?:export )?const BUNDLE = \[([^\]]*)\]", text, re.M)
        if found:
            pages = set(re.findall(r"resolve\(root, '([^']+\.html)'\)", text))
            out[f"tools/{tool.name} BUNDLE"] = (re.findall(r"'([\w.-]+)'", found.group(1)), pages)
    return out


def _unlisted(loads: dict[str, set[str]], listed, pages=None) -> dict[str, list[str]]:
    """{page: the files it loads that `listed` lacks}, over `pages` (empty or None: every page)."""
    gaps = {page: sorted(names - set(listed)) for page, names in loads.items() if not pages or page in pages}
    return {page: names for page, names in gaps.items() if names}


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_file_a_page_loads_is_in_each_bundle_list(monkeypatch, tmp_path):
    """A review found base.css missing from the release check's list (tools/build_release.py UI_BUNDLE): a build
    that dropped it would ship unstyled windows and no check would go red. Each list that checks the built bundle must
    hold every built ui file a page loads: the release check (check_build, ui_build), the stale-bundle guard
    (tools/ui_bundle_check.py and .mjs) and each node tool's list for the pages it draws. A new bundle file that a page
    loads fails here until every list names it."""
    loads = _all_page_loads()
    assert loads["backpost/static/app/app.html"] == {"base.css", "app.css", "app.js"}, loads
    assert loads["backpost/static/debrief/debrief.html"] == {"base.css", "overlay.css", "overlay.js"}, loads
    assert loads["ui/smoke/mount.html"] == {"base.css", "app.css"}, loads
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))  # build_release reads its data folder at import
    release = _load("build_release_css_once", ROOT / "tools" / "build_release.py")
    guard = _load("ui_bundle_check_css_once", ROOT / "tools" / "ui_bundle_check.py")
    lists = {"tools/build_release.py ui_bundle_names()": (release.ui_bundle_names(ROOT), set()),
             "tools/ui_bundle_check.py BUNDLE": (guard.BUNDLE, set()), **_node_tool_lists()}
    assert "tools/ui_bundle_check.mjs BUNDLE" in lists
    gaps = {what: _unlisted(loads, names, pages) for what, (names, pages) in lists.items()}
    assert not any(gaps.values()), {what: gap for what, gap in gaps.items() if gap}


def test_the_list_check_names_the_missing_file():
    """The check above on made-up pages: a file a page loads that a list lacks is named with its page."""
    loads = {"a.html": {"base.css", "app.css"}, "b.html": {"new.css"}}
    assert _unlisted(loads, ["app.css", "base.css"]) == {"b.html": ["new.css"]}
    assert _unlisted(loads, ["app.css"], {"a.html"}) == {"a.html": ["base.css"]}
    assert _unlisted(loads, ["app.css", "base.css", "new.css"]) == {}
    page = ROOT / "backpost" / "static" / "app" / "app.html"
    assert "base.css" in _page_loads(page) and "app.js" in _page_loads(page)
