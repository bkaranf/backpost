"""Truth and hygiene checks for the static website page (website/index.html, website/site.css)."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import urlparse

from PIL import Image
import pytest

from backpost import app as bp_app
from backpost import app_settings, backup, brand, config, paths, psynet, stat_list
from tests import rulings

ROOT = Path(__file__).resolve().parent.parent
WEBSITE = ROOT / "website"
INDEX_HTML = WEBSITE / "index.html"
SITE_CSS = WEBSITE / "site.css"

# Plain clickable external <a href="https://..."> links the page intentionally holds.
# Release/repo links stay "#" placeholders; only the plain Ko-fi footer link is fixed.
KOFI_URL = "https://ko-fi.com/backpost"
ALLOWED_EXTERNAL_LINKS: tuple[str, ...] = (KOFI_URL,)
KOFI_HOST_RE = re.compile(
    r"(?:https?:)?//[^\s\"'<>)\]]*ko-fi\.com[^\s\"'<>)\]]*"
    r"|(?<![A-Za-z0-9.-])(?:[A-Za-z0-9-]+\.)*ko-fi\.com[^\s\"'<>)\]]*",
    re.I,
)

VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

NESTED_AT_RULES = ("@supports", "@layer", "@container", "@scope")
HOVER_MEDIA_RE = re.compile(r"\(\s*hover\s*:\s*hover\s*\)", re.I)
REDUCED_MOTION_RE = re.compile(r"\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)", re.I)

EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001FAFF"
    "\u23E9-\u23FA"
    "\u2600-\u27BF"
    "\uFE0F"
    "\u200D"
    "]"
)


@dataclass
class Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Node] = field(default_factory=list)
    parts: list[str | Node] = field(default_factory=list)

    def iter_elements(self):
        for child in self.children:
            yield child
            yield from child.iter_elements()

    def text(self, *, skip_tags: frozenset[str] = frozenset({"style", "script"})) -> str:
        out: list[str] = []
        for part in self.parts:
            if isinstance(part, str):
                out.append(part)
            elif part.tag not in skip_tags:
                out.append(part.text(skip_tags=skip_tags))
        return "".join(out)


class _TreeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("document")
        self._stack = [self.root]
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = Node(tag_l, attr_map)
        parent = self._stack[-1]
        parent.children.append(node)
        parent.parts.append(node)
        if tag_l not in VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = Node(tag_l, attr_map)
        parent = self._stack[-1]
        parent.children.append(node)
        parent.parts.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        line, _ = self.getpos()
        if tag_l in VOID_TAGS:
            self.errors.append(f"unexpected closing tag </{tag_l}> at line {line}")
            return
        if len(self._stack) > 1 and self._stack[-1].tag == tag_l:
            self._stack.pop()
            return
        top = self._stack[-1].tag if len(self._stack) > 1 else "document"
        self.errors.append(f"mismatched </{tag_l}> at line {line} (open: <{top}>)")
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag_l:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        self._stack[-1].parts.append(data)

    def close(self) -> None:
        super().close()
        if len(self._stack) > 1:
            unclosed = ", ".join(f"<{node.tag}>" for node in self._stack[1:])
            self.errors.append(f"unclosed tag(s): {unclosed}")


@dataclass(frozen=True)
class CssRule:
    selector: str
    declarations: tuple[tuple[str, str], ...]
    media: tuple[str, ...]


def _parse_html_text(text: str) -> tuple[Node, list[str]]:
    parser = _TreeParser()
    parser.feed(text)
    parser.close()
    return parser.root, parser.errors


def _parse_html(path: Path = INDEX_HTML) -> tuple[Node, list[str]]:
    return _parse_html_text(path.read_text(encoding="utf-8"))


def _strip_css_comments(css: str) -> str:
    """Strip /* ... */ comments outside quoted strings."""
    out: list[str] = []
    i = 0
    n = len(css)
    quote: str | None = None
    while i < n:
        ch = css[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(css[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_top_level(text: str, sep: str) -> list[str]:
    """Split text on `sep` outside quotes and parentheses."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _parse_declarations(body: str) -> tuple[tuple[str, str], ...]:
    decls: list[tuple[str, str]] = []
    for item in _split_top_level(body, ";"):
        item = item.strip()
        if not item or ":" not in item:
            continue
        prop, val = item.split(":", 1)
        decls.append((prop.strip().lower(), val.strip()))
    return tuple(decls)


def _parse_css_rules(css: str, media: tuple[str, ...] = ()) -> list[CssRule]:
    """Parse CSS into flat rules with their enclosing @media query chain."""
    text = _strip_css_comments(css)
    rules: list[CssRule] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        quote: str | None = None
        j = i
        delim = ""
        while j < n:
            ch = text[j]
            if quote is not None:
                if ch == "\\" and j + 1 < n:
                    j += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch in ("{", ";"):
                delim = ch
                break
            j += 1
        if not delim:
            break
        if delim == ";":
            i = j + 1
            continue
        header = " ".join(text[i:j].split())
        depth = 1
        k = j + 1
        quote = None
        while k < n and depth > 0:
            ch = text[k]
            if quote is not None:
                if ch == "\\" and k + 1 < n:
                    k += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            k += 1
        body = text[j + 1 : k - 1]
        low = header.lower()
        if re.match(r"^@media(?:\s|\(|$)", low):
            query = header[len("@media") :].strip()
            rules.extend(_parse_css_rules(body, media + (query,)))
        elif any(re.match(rf"^{re.escape(at)}(?:\s|\(|$)", low) for at in NESTED_AT_RULES):
            rules.extend(_parse_css_rules(body, media))
        else:
            rules.append(CssRule(header, _parse_declarations(body), media))
        i = k
    return rules


def _split_selectors(selector: str) -> list[str]:
    return [" ".join(part.split()) for part in _split_top_level(selector, ",") if part.strip()]


def _css_urls(css: str) -> list[str]:
    text = _strip_css_comments(css)
    urls = [m.group(1).strip().strip("\"'") for m in re.finditer(r"url\(\s*([^)]+?)\s*\)", text, re.I)]
    urls.extend(m.group(1).strip() for m in re.finditer(r"@import\s+['\"]([^'\"]+)['\"]", text, re.I))
    return urls


def _is_network_url(ref: str) -> bool:
    low = ref.strip().lower()
    return low.startswith(("http://", "https://", "//"))


def _local_website_file(ref: str, asset_root: Path = WEBSITE) -> Path:
    rel = urlparse(ref).path
    resolved = (asset_root / rel).resolve()
    assert asset_root.resolve() in resolved.parents, f"asset escapes website/: {ref!r}"
    return resolved


def _query_requires_feature(mq: str, feature_re: re.Pattern[str]) -> bool:
    """True only when every comma-separated branch of `mq` requires `feature_re` without negation."""
    branches = [part.strip() for part in _split_top_level(mq, ",") if part.strip()]
    if not branches:
        return False
    for branch in branches:
        if re.match(r"^not\b", branch, re.I):
            return False
        matches = list(feature_re.finditer(branch))
        if not matches:
            return False
        if not any(not re.search(r"\bnot\s+$", branch[: m.start()], re.I) for m in matches):
            return False
    return True


def _strip_important(val: str) -> str:
    return re.sub(r"\s*!important\s*$", "", val, flags=re.I).strip().lower()


def _check_no_code(doc: Node) -> list[str]:
    problems: list[str] = []
    for el in doc.iter_elements():
        if el.tag == "script":
            problems.append("unexpected <script> element")
        if el.tag == "iframe" and "srcdoc" in el.attrs:
            problems.append("unexpected <iframe srcdoc>")
        for attr, val in el.attrs.items():
            if attr.startswith("on"):
                problems.append(f"inline event handler <{el.tag} {attr}>")
            if attr in ("href", "src", "action", "formaction", "data", "xlink:href"):
                compact = re.sub(r"[\x00-\x20]+", "", val).lower()
                if compact.startswith("javascript:"):
                    problems.append(f"javascript: URI on <{el.tag} {attr}>")
    return problems


def _check_no_network_assets(doc: Node, css_text: str, asset_root: Path = WEBSITE) -> list[str]:
    problems: list[str] = []

    def check_ref(kind: str, ref: str, *, allow_data: bool = False) -> None:
        if not ref:
            problems.append(f"empty asset ref for {kind}")
            return
        if _is_network_url(ref):
            problems.append(f"network asset forbidden for {kind}: {ref}")
            return
        scheme = urlparse(ref).scheme.lower()
        if scheme == "data" and allow_data:
            return
        if scheme:
            problems.append(f"unexpected scheme {scheme!r} for {kind}: {ref}")
            return
        try:
            path = _local_website_file(ref, asset_root)
        except AssertionError as exc:
            problems.append(str(exc))
            return
        if not path.is_file():
            problems.append(f"missing local asset for {kind}: {ref!r}")

    inline_css: list[str] = []
    for el in doc.iter_elements():
        if "src" in el.attrs:
            check_ref(f"<{el.tag} src>", el.attrs["src"].strip())
        if "srcset" in el.attrs:
            for candidate in el.attrs["srcset"].split(","):
                tokens = candidate.strip().split()
                if tokens:
                    check_ref(f"<{el.tag} srcset>", tokens[0])
        if el.tag in ("link", "base") and "href" in el.attrs:
            check_ref(f"<{el.tag} href>", el.attrs["href"].strip())
        if el.tag == "object" and "data" in el.attrs:
            check_ref("<object data>", el.attrs["data"].strip())
        if el.tag == "style":
            inline_css.append(el.text(skip_tags=frozenset()))
        if "style" in el.attrs:
            inline_css.append(el.attrs["style"])

    for ref in _css_urls("\n".join([css_text, *inline_css])):
        check_ref("CSS url()", ref, allow_data=True)
    return problems


def _kofi_urls(text: str) -> list[str]:
    return [m.group(0) for m in KOFI_HOST_RE.finditer(text)]


def _check_footer_kofi_css(css_rules: list[CssRule]) -> list[str]:
    problems: list[str] = []
    has_mobile_tap_target = False
    for rule in css_rules:
        if "ko-fi" in rule.selector.lower():
            problems.append(f"unexpected Ko-fi CSS selector: {rule.selector}")
        for prop, val in rule.declarations:
            if "ko-fi" in val.lower():
                problems.append(f"unexpected Ko-fi CSS value in {rule.selector}: {prop}: {val}")
        selectors = [s.lower() for s in _split_selectors(rule.selector)]
        in_phone_media = any(re.search(r"max-width\s*:\s*720px", mq, re.I) for mq in rule.media)
        if in_phone_media and "footer nav a" in selectors:
            for prop, val in rule.declarations:
                if prop == "min-height":
                    m = re.fullmatch(r"(\d+(?:\.\d+)?)px", _strip_important(val))
                    if m and float(m.group(1)) >= 44.0:
                        has_mobile_tap_target = True
    if not has_mobile_tap_target:
        problems.append("missing >=44px min-height for footer nav a in @media (max-width: 720px)")
    return problems


def _check_external_links(doc: Node, allowed: tuple[str, ...] = ALLOWED_EXTERNAL_LINKS) -> list[str]:
    external: list[str] = []
    for el in doc.iter_elements():
        if el.tag != "a":
            continue
        href = el.attrs.get("href", "").strip()
        if not href or href.startswith("#"):
            continue
        if _is_network_url(href) or urlparse(href).scheme:
            external.append(href)
    if tuple(external) != allowed:
        return [f"external <a href> list changed: {tuple(external)!r} != {allowed!r}"]
    return []


def _check_rulings(doc: Node) -> list[str]:
    chunks = [" ".join(doc.text().split())]
    for el in doc.iter_elements():
        for attr in ("alt", "aria-label", "title"):
            if el.attrs.get(attr):
                chunks.append(" ".join(el.attrs[attr].split()))
        if el.tag == "meta" and (
            el.attrs.get("name", "").lower() == "description"
            or el.attrs.get("property") in {"og:title", "og:description", "og:image:alt"}
        ):
            chunks.append(" ".join(el.attrs.get("content", "").split()))
    combined = "\n".join(chunks)

    problems: list[str] = []
    judgement_hits = [
        word for word in rulings.JUDGEMENT_WORDS
        if re.search(rf"\b{re.escape(word)}\b", combined, re.I)
    ]
    if judgement_hits:
        problems.append(f"advice/judgement words found: {judgement_hits}")

    chevron_hits = re.findall(rulings.CHEVRONS, combined)
    if chevron_hits:
        problems.append(f"chevron characters found: {chevron_hits}")
    if ">" in combined:
        problems.append("'>' chevron character found in visible text")

    emoji_hits = EMOJI_RE.findall(combined)
    if emoji_hits:
        problems.append(f"emoji found: {emoji_hits}")
    return problems


def _check_css_no_transition_all(css_rules: list[CssRule]) -> list[str]:
    bad: list[str] = []
    for rule in css_rules:
        for prop, val in rule.declarations:
            if prop in ("transition", "transition-property") and re.search(r"\ball\b", val, re.I):
                bad.append(f"{rule.selector}: {prop}: {val}")
    return bad


def _check_css_hover_media(css_rules: list[CssRule]) -> list[str]:
    outside: list[str] = []
    for rule in css_rules:
        if ":hover" in rule.selector.lower():
            in_hover_media = any(_query_requires_feature(mq, HOVER_MEDIA_RE) for mq in rule.media)
            if not in_hover_media:
                outside.append(f"{rule.selector} (media={rule.media})")
    return outside


def _check_css_reduced_motion(css_rules: list[CssRule]) -> list[str]:
    transitioned: set[str] = set()
    reduced_off: set[str] = set()
    reduced_blocks = 0

    for rule in css_rules:
        is_global_reduced = bool(rule.media) and all(
            _query_requires_feature(mq, REDUCED_MOTION_RE)
            and not re.search(r"\b(?:max|min)-(?:width|height)\b", mq, re.I)
            for mq in rule.media
        )
        if is_global_reduced:
            reduced_blocks += 1
            for prop, val in rule.declarations:
                clean = _strip_important(val)
                if (prop == "transition" and clean == "none") or (
                    prop == "transition-duration" and re.fullmatch(r"0(?:\.0+)?m?s", clean)
                ):
                    reduced_off.update(_split_selectors(rule.selector))
        else:
            for prop, val in rule.declarations:
                clean = _strip_important(val)
                if prop in ("transition", "transition-duration") and clean not in ("none", "0s", "0ms"):
                    transitioned.update(_split_selectors(rule.selector))

    problems: list[str] = []
    if reduced_blocks == 0:
        problems.append("missing @media (prefers-reduced-motion: reduce) block")
    elif "*" not in reduced_off:
        missing = sorted(transitioned - reduced_off)
        if missing:
            problems.append(f"transitions not switched off under prefers-reduced-motion: reduce: {missing}")
    return problems


def _build_release_pack_id() -> str:
    """Read PACK_ID from tools/build_release.py:156 without executing module-level code."""
    tree = ast.parse((ROOT / "tools" / "build_release.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    for name_node, val_node in zip(target.elts, node.value.elts):
                        if isinstance(name_node, ast.Name) and name_node.id == "PACK_ID":
                            return ast.literal_eval(val_node)
                elif isinstance(target, ast.Name) and target.id == "PACK_ID":
                    return ast.literal_eval(node.value)
    raise AssertionError("PACK_ID not found in tools/build_release.py")


@pytest.fixture(scope="module")
def parsed_html() -> tuple[Node, list[str]]:
    return _parse_html(INDEX_HTML)


@pytest.fixture(scope="module")
def doc(parsed_html: tuple[Node, list[str]]) -> Node:
    return parsed_html[0]


@pytest.fixture(scope="module")
def css_text() -> str:
    return SITE_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css_rules(css_text: str) -> list[CssRule]:
    return _parse_css_rules(css_text)


# ---------------------------------------------------------------------------- 1. No network and no code


def test_no_script_or_inline_event_handlers(doc: Node) -> None:
    assert _check_no_code(doc) == []


def test_no_network_assets_and_local_files_exist(doc: Node, css_text: str) -> None:
    assert _check_no_network_assets(doc, css_text) == []


def test_shared_link_has_a_large_preview_from_the_site(doc: Node) -> None:
    """The website's share preview must work for crawlers that read only the static head."""
    head, = (el for el in doc.iter_elements() if el.tag == "head")
    meta = [el.attrs for el in head.children if el.tag == "meta"]

    def content(key: str, attr: str = "property") -> str:
        values = [entry["content"].strip() for entry in meta if entry.get(attr) == key]
        assert len(values) == 1 and values[0], (key, values)
        return values[0]

    site = "https://bkaranf.github.io/backpost/"
    assert content("og:url") == site
    assert content("og:type") == "website"
    assert content("og:title") == next(el.text() for el in head.children if el.tag == "title")
    assert content("og:description")
    assert content("twitter:card", "name") == "summary_large_image"
    image = content("og:image")
    assert image.startswith(site)
    with Image.open(_local_website_file(image.removeprefix(site))) as preview:
        preview.load()
        assert preview.format == "PNG"
        assert preview.size == (1200, 630)
        assert preview.size == (int(content("og:image:width")), int(content("og:image:height")))


def test_external_anchor_links_are_explicitly_listed(doc: Node) -> None:
    assert _check_external_links(doc) == []


# ---------------------------------------------------------------------------- 2. No ruling word, chevron or emoji


def test_no_ruling_words_chevrons_or_emoji(doc: Node) -> None:
    assert _check_rulings(doc) == []


# ---------------------------------------------------------------------------- 3. Placeholders


def test_release_placeholders_intact(doc: Node) -> None:
    release_els = [el for el in doc.iter_elements() if "data-release" in el.attrs]
    assert release_els, "no data-release elements found"

    keys = {el.attrs["data-release"] for el in release_els}
    assert keys == {"url", "version", "sha256", "source", "privacy", "security", "changelog", "license", "issues"}

    for el in release_els:
        kind = el.attrs["data-release"]
        if el.tag == "a":
            assert el.attrs.get("href") == "#", f"data-release={kind!r} link should be '#' placeholder"
        elif kind == "version":
            assert el.text().strip() == "Version 0.1.0", f"unexpected version placeholder: {el.text()!r}"
        elif kind == "sha256":
            sha = el.text().strip()
            assert sha == "0" * 64, f"sha256 placeholder must be 64 zeros, got {sha!r}"
        else:
            pytest.fail(f"unhandled data-release={kind!r} on <{el.tag}>")

    # Source link appears in top links and footer with plain text "Source".
    nav_links = [
        el for nav in doc.iter_elements() if nav.tag == "nav" and "links" in nav.attrs.get("class", "").split()
        for el in nav.iter_elements() if el.tag == "a" and el.attrs.get("data-release") == "source"
    ]
    footer_links = [
        el for ft in doc.iter_elements() if ft.tag == "footer"
        for el in ft.iter_elements() if el.tag == "a" and el.attrs.get("data-release") == "source"
    ]
    assert [el.text().strip() for el in nav_links] == ["Source"]
    assert [el.text().strip() for el in footer_links] == ["Source"]

    ph_badges = [el for el in doc.iter_elements() if "ph" in el.attrs.get("class", "").split()]
    assert len(ph_badges) >= 2, "expected placeholder badges for version and sha256"


def test_kofi_support_link_and_readme_line(doc: Node, css_rules: list[CssRule]) -> None:
    """The plain Ko-fi support link the owner asked for: one link, in the footer beside Source, a 44 px phone
    tap target, and one Support line in README.md after the Source and licence paragraph."""
    # Page: exactly one Ko-fi link, plain, in the footer nav beside Source, never outside the footer.
    bodies = [el for el in doc.iter_elements() if el.tag == "body"]
    assert len(bodies) == 1
    for child in bodies[0].children:
        if child.tag == "footer":
            continue
        assert "ko-fi" not in child.text().lower(), f"unexpected Ko-fi mention in <{child.tag}>"
        for el in (child, *child.iter_elements()):
            if el.tag == "a":
                assert "ko-fi" not in el.attrs.get("href", "").lower(), f"unexpected Ko-fi link in <{child.tag}>"

    all_kofi = [el for el in doc.iter_elements() if el.tag == "a" and el.attrs.get("href") == KOFI_URL]
    assert len(all_kofi) == 1, f"expected 1 Ko-fi link on page, got {len(all_kofi)}"

    footers = [el for el in doc.iter_elements() if el.tag == "footer"]
    assert len(footers) == 1
    footer = footers[0]
    footer_navs = [el for el in footer.iter_elements() if el.tag == "nav"]
    assert len(footer_navs) == 1
    footer_links = [el for el in footer_navs[0].iter_elements() if el.tag == "a"]
    footer_kofi = [el for el in footer_links if el.attrs.get("href") == KOFI_URL]
    assert len(footer_kofi) == 1
    link = footer_kofi[0]
    assert link.text().strip() == "Support on Ko-fi"
    assert set(link.attrs) == {"href"}, f"Ko-fi link must carry only href like its neighbours, got {link.attrs!r}"
    assert link.children == [], f"Ko-fi link must be plain text with no child elements, got {link.children!r}"

    idx_source = next(i for i, el in enumerate(footer_links) if el.attrs.get("data-release") == "source")
    idx_kofi = footer_links.index(link)
    assert abs(idx_kofi - idx_source) == 1, "Ko-fi link must sit beside Source in the footer"

    index_raw = INDEX_HTML.read_text(encoding="utf-8")
    assert _kofi_urls(index_raw) == [KOFI_URL], "website/index.html must hold only the single Ko-fi URL"
    footer_text = " ".join(footer.text().split())
    assert "Backpost is free. Donations help cover its running costs." in footer_text
    assert _check_footer_kofi_css(css_rules) == []

    # README: exact Support line once after the Source and licence paragraph.
    readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
    expected_readme_line = (
        f"**Support:** Backpost is free. Donations help cover its running costs: [Ko-fi]({KOFI_URL})."
    )
    lines = readme_text.splitlines()
    assert lines.count(expected_readme_line) == 1
    assert _kofi_urls(readme_text) == [KOFI_URL], "README.md must hold only the single Ko-fi URL"
    src_idx = next(i for i, line in enumerate(lines) if line.startswith("**Source and licence:**"))
    sup_idx = lines.index(expected_readme_line)
    pol_idx = next(i for i, line in enumerate(lines) if line.startswith("**Policies & Docs:**"))
    assert src_idx < sup_idx < pol_idx


# ---------------------------------------------------------------------------- 4. Facts read from their source


def test_facts_match_code_constants(doc: Node) -> None:
    page_text = " ".join(doc.text().split())
    code_texts = {el.text().strip() for el in doc.iter_elements() if el.tag == "code"}

    # Product name from backpost/brand.py:6 (NAME = "Backpost").
    h1s = [el.text().strip() for el in doc.iter_elements() if el.tag == "h1"]
    assert h1s == [brand.NAME], f"<h1> must match brand.NAME ({brand.NAME!r}), got {h1s!r}"

    # Installer file name from tools/build_release.py:156 (PACK_ID) and :818/:901 (f"{PACK_ID}-win-Setup.exe").
    installer = f"{_build_release_pack_id()}-win-Setup.exe"
    found_installers = re.findall(r"[A-Za-z0-9_.-]+-win-Setup\.exe", page_text)
    assert found_installers, f"installer name {installer!r} missing from page"
    assert set(found_installers) == {installer}, (
        f"mismatched installer names: got {found_installers!r}, expected {installer!r}"
    )
    assert any(installer in c for c in code_texts), f"installer name {installer!r} missing from <code> blocks"

    # Update check interval from backpost/app.py:3499 (UPDATE_CHECK_INTERVAL_S = 4 * 3600).
    update_hours = bp_app.UPDATE_CHECK_INTERVAL_S // 3600
    assert bp_app.UPDATE_CHECK_INTERVAL_S % 3600 == 0
    assert f"every {update_hours} hours" in page_text, f"expected 'every {update_hours} hours' on page"

    # Stats API port from backpost/config.py:56 (Config.stats_port: int = 49124).
    stats_port = config.Config(player_ids=[]).stats_port
    found_ports = re.findall(r"\bport\s+(\d+)\b", page_text, re.I)
    assert found_ports, f"expected 'port {stats_port}' on page"
    assert set(found_ports) == {str(stats_port)}, (
        f"mismatched port numbers: got {found_ports!r}, expected {str(stats_port)!r}"
    )

    # Replay folder from backpost/paths.py:10-11 (TAGAME_SUBDIR, EPIC_DEMOS) and INI name from
    # backpost/app_settings.py:33 (STATS_USER_INI).
    demos_rel = "\\".join(("Documents", *paths.TAGAME_SUBDIR.parts, paths.EPIC_DEMOS))
    assert demos_rel in code_texts, f"expected replay folder {demos_rel!r} in <code>"
    assert app_settings.STATS_USER_INI.name in code_texts, (
        f"expected {app_settings.STATS_USER_INI.name!r} in <code>"
    )

    # Data folder name from backpost/brand.py:31 (STATE_FOLDER = "Backpost")
    # and default backup folder from backpost/backup.py:29 (BACKUP_FOLDER = "BackpostBackup").
    state_folder = f"%LOCALAPPDATA%\\{brand.STATE_FOLDER}\\"
    assert state_folder in code_texts, f"expected {state_folder!r} in <code>"
    backup_folder = f"OneDrive\\{backup.BACKUP_FOLDER}"
    assert backup_folder in code_texts, f"expected {backup_folder!r} in <code>"

    # The "New in 0.2" list states how many copies the backup keeps and the replay count under which a band shows it.
    assert f"keeps its newest {backup.KEEP} copies" in page_text, f"expected 'keeps its newest {backup.KEEP} copies'"
    assert f"under {stat_list.MARK_REPLAYS} replays" in page_text, f"expected 'under {stat_list.MARK_REPLAYS} replays'"

    # Licence from LICENSE (GNU GPL v3, tests/test_licence_wording.py): the footer names it.
    footers = [el for el in doc.iter_elements() if el.tag == "footer"]
    assert len(footers) == 1
    assert "GPL-3.0" in " ".join(footers[0].text().split()), "the footer must name the GPL-3.0 licence"


def test_build_table_retry_times_on_the_website_and_in_the_privacy_notice(doc: Node) -> None:
    """The public notices must distinguish automatic retries from Settings' Download now for the same version."""
    url = urlparse(psynet.RLAPI_URL)
    host = url.hostname
    assert host
    repo = "/".join(url.path.strip("/").split("/")[:2])
    [row] = [el for el in doc.iter_elements() if el.tag == "li" and host in el.text()]
    code = {el.text().strip() for el in row.iter_elements() if el.tag == "code"}
    assert {host, repo} <= code

    notice = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    [line] = [line for line in notice.splitlines() if line.startswith(f"| `{host}` |")]
    _, request, when = line.strip("|").split("|")
    assert repo in request

    hours, remainder = divmod(psynet.RLAPI_HOLD_S, 3600)
    assert remainder == 0
    for text in (" ".join(row.text().split()), when.replace("**", "")):
        assert f"at least {hours} hours before an automatic retry" in text
        assert f"With Download now, you can retry after {psynet.RLAPI_MANUAL_HOLD_S} seconds" in text


# ---------------------------------------------------------------------------- 5. Page shape


def test_screens_shows_the_pregame_overlay_then_the_pill_and_report(doc: Node) -> None:
    """The requested match sequence follows the release news, with each picture under its own phase."""
    sections = [el.attrs.get("id") for el in doc.iter_elements() if el.tag == "section"]
    assert sections[:2] == ["new", "screens"]
    gallery = next(el for el in doc.iter_elements() if el.attrs.get("id") == "screens")
    items = [el for el in gallery.iter_elements() if el.tag in ("h2", "figure")]
    assert items[0].text() == "Before the match"
    assert items[2].text() == "After the match"
    pictures = set()
    for index, src, label in (
        (1, "img/lobby.png", "Pregame overlay"),
        (3, "img/pill.png", "Post-match pill"),
        (4, "img/report.png", "Report sheet"),
    ):
        figure = items[index]
        image = next(el for el in figure.iter_elements() if el.tag == "img")
        caption = next(el for el in figure.iter_elements() if el.tag == "figcaption")
        assert image.attrs["src"] == src
        assert image.attrs["alt"].startswith(label)
        assert caption.text().strip().startswith(label)
        pictures.add(_local_website_file(src).read_bytes())
    assert len(pictures) == 3


def test_page_shape_and_accessibility(doc: Node) -> None:
    html_els = [el for el in doc.iter_elements() if el.tag == "html"]
    assert len(html_els) == 1
    assert html_els[0].attrs.get("lang", "").strip(), "<html lang> must be set"

    headings = [
        int(el.tag[1])
        for el in doc.iter_elements()
        if len(el.tag) == 2 and el.tag[0] == "h" and el.tag[1] in "123456"
    ]
    assert headings.count(1) == 1, f"expected exactly one <h1>, got {headings.count(1)}"
    assert headings[0] == 1, f"first heading must be <h1>, got <h{headings[0]}>"
    for prev, cur in zip(headings, headings[1:]):
        assert cur <= prev + 1, f"heading level skipped: <h{prev}> followed by <h{cur}>"

    imgs = [el for el in doc.iter_elements() if el.tag == "img"]
    assert imgs, "expected at least one <img>"
    for img in imgs:
        assert img.attrs.get("alt", "").strip(), f"<img> missing non-empty alt: {img.attrs}"

    dl_controls = [el for el in doc.iter_elements() if el.attrs.get("data-release") == "url"]
    assert len(dl_controls) == 1, f"expected one download control, got {len(dl_controls)}"
    ctrl = dl_controls[0]
    assert ctrl.tag in ("a", "button"), f"download control must be <a> or <button>, got <{ctrl.tag}>"
    name = (ctrl.attrs.get("aria-label") or ctrl.text()).strip()
    assert name, "download control must have an accessible name"


# ---------------------------------------------------------------------------- 6. CSS rules


def test_css_no_transition_all(css_rules: list[CssRule]) -> None:
    assert _check_css_no_transition_all(css_rules) == []


def test_css_hover_inside_hover_media(css_rules: list[CssRule]) -> None:
    assert _check_css_hover_media(css_rules) == []


def test_css_reduced_motion_switches_transitions_off(css_rules: list[CssRule]) -> None:
    assert _check_css_reduced_motion(css_rules) == []


# ---------------------------------------------------------------------------- 7. Guard self-checks


def test_no_code_and_no_network_catch_planted_faults(tmp_path: Path) -> None:
    """One planted fault per checker, so an empty checker cannot pass the real page."""
    (tmp_path / "site.css").write_text("", encoding="utf-8")
    base = "<!doctype html><html lang='en'><head><link rel='stylesheet' href='site.css'></head><body></body></html>"

    code_node, _ = _parse_html_text(base.replace("</body>", "<script>1</script></body>"))
    assert _check_no_code(code_node)

    net_node, _ = _parse_html_text(
        base.replace("</head>", "<link rel='stylesheet' href='https://fonts.example/f.css'></head>")
    )
    assert _check_no_network_assets(net_node, "", tmp_path)

    ext_node, _ = _parse_html_text(base.replace("<body>", "<body><a href='https://example.invalid/'>x</a>"))
    assert _check_external_links(ext_node)


def test_rulings_and_html_balance_catch_planted_faults() -> None:
    """One planted fault per checker: a judgement phrase split by a line wrap, and a mismatched closing tag."""
    wrapped, _ = _parse_html_text("<p>You can try\n  to do this.</p>")
    assert _check_rulings(wrapped)

    _, mismatch_err = _parse_html_text("<div><span></div></span>")
    assert mismatch_err


def test_css_checks_handle_comments_spacing_and_nested_blocks() -> None:
    commented = "/* .a:hover { transition: all 1s; } */\n.a { color: #fff; }\n"
    assert _check_css_no_transition_all(_parse_css_rules(commented)) == []
    assert _check_css_hover_media(_parse_css_rules(commented)) == []

    no_space = ".a { transition:all 150ms ease; }"
    assert _check_css_no_transition_all(_parse_css_rules(no_space))

    nested_ok = "@media (max-width: 720px) { @media (hover: hover) { .a:hover { color: red; } } }"
    assert _check_css_hover_media(_parse_css_rules(nested_ok)) == []

    for bad_hover in (
        ".a:hover { color: red; }",
        ".a:HOVER { color: red; }",
        "@media (max-width: 720px) { .a:hover { color: red; } }",
        "@supports (display: grid) { .a:hover { color: red; } }",
        "@media not (hover: hover) { .a:hover { color: red; } }",
        "@media (max-width: 720px), (hover: hover) { .a:hover { color: red; } }",
    ):
        assert _check_css_hover_media(_parse_css_rules(bad_hover)), bad_hover

    narrow_rm = (
        ".a { transition: color 150ms; }\n"
        "@media (max-width: 720px) { @media (prefers-reduced-motion: reduce) { .a { transition: none; } } }\n"
    )
    assert _check_css_reduced_motion(_parse_css_rules(narrow_rm))


def test_kofi_guards_catch_planted_faults() -> None:
    """One planted fault per Ko-fi checker: a second Ko-fi URL, and a phone footer link under 44 px."""
    assert _kofi_urls(f"[Ko-fi]({KOFI_URL}).") == [KOFI_URL]
    assert _kofi_urls(f"[Ko-fi]({KOFI_URL}) and [other](https://ko-fi.com/other)") != [KOFI_URL]

    good_css = "@media (max-width: 720px) { footer nav a { min-height: 44px; } }"
    assert _check_footer_kofi_css(_parse_css_rules(good_css)) == []
    assert _check_footer_kofi_css(_parse_css_rules(good_css.replace("44px", "36px")))
