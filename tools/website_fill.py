"""Fill a copy of the static website page with release metadata (version, Setup SHA-256, download and repo URLs).

The tracked website/index.html stays untouched with its placeholders; this module writes a verified filled copy
into a destination folder (atomic temp folder beside dest, moved into place only after HTML verification).
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import sys
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
REPO_WEBSITE = ROOT / "website"

REQUIRED_SPOTS = ("url", "version", "sha256")
REPO_LINK_KEYS = ("source", "privacy", "security", "changelog", "license", "issues")
VERSION_PLACEHOLDER = "Version 0.1.0"
SHA256_PLACEHOLDER = "0" * 64
URL_PLACEHOLDER = "#"

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^\d+(?:\.\d+)+$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
RENAME_ATTEMPTS = 5
RENAME_DELAY_S = 0.2

VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


class _Node:
    def __init__(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]] | None = None,
        parts: list[str | _Node] | None = None,
        tag_start: int = 0,
        content_start: int = 0,
        content_end: int = 0,
        tag_end: int = 0,
        raw_start: str = "",
    ) -> None:
        self.tag = tag
        self.attrs: list[tuple[str, str | None]] = list(attrs) if attrs is not None else []
        self.parts: list[str | _Node] = list(parts) if parts is not None else []
        self.tag_start = tag_start
        self.content_start = content_start
        self.content_end = content_end
        self.tag_end = tag_end
        self.raw_start = raw_start

    @property
    def attr_map(self) -> dict[str, str]:
        return {k.lower(): ("" if v is None else v) for k, v in self.attrs}

    def is_element(self) -> bool:
        return not self.tag.startswith("#")

    def iter_elements(self):
        for part in self.parts:
            if isinstance(part, _Node) and part.is_element():
                yield part
                yield from part.iter_elements()

    def iter_with_parent(self):
        for idx, part in enumerate(self.parts):
            if isinstance(part, _Node) and part.is_element():
                yield self, idx, part
                yield from part.iter_with_parent()

    def text(self) -> str:
        out: list[str] = []
        for part in self.parts:
            if isinstance(part, str):
                out.append(part)
            elif part.is_element():
                out.append(part.text())
        return "".join(out)


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    idx = 0
    while True:
        nl = text.find("\n", idx)
        if nl == -1:
            break
        offsets.append(nl + 1)
        idx = nl + 1
    return offsets


class _SpanParser(HTMLParser):
    """Standard-library HTMLParser that records exact character spans for every element."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=False)
        self._text = text
        self._offsets = _line_offsets(text)
        self.root = _Node("document")
        self._stack = [self.root]
        self.errors: list[str] = []

    def _index(self, line: int, col: int) -> int:
        return self._offsets[line - 1] + col

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        start = self._index(*self.getpos())
        raw = self.get_starttag_text() or ""
        end = start + len(raw)
        node = _Node(
            tag=tag_l,
            attrs=list(attrs),
            tag_start=start,
            content_start=end,
            content_end=end,
            tag_end=end,
            raw_start=raw,
        )
        self._stack[-1].parts.append(node)
        if tag_l not in VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        start = self._index(*self.getpos())
        raw = self.get_starttag_text() or ""
        end = start + len(raw)
        node = _Node(
            tag=tag_l,
            attrs=list(attrs),
            tag_start=start,
            content_start=end,
            content_end=end,
            tag_end=end,
            raw_start=raw,
        )
        self._stack[-1].parts.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        line, col = self.getpos()
        if tag_l in VOID_TAGS:
            self.errors.append(f"unexpected closing tag </{tag_l}> at line {line}")
            return
        end_start = self._index(line, col)
        gt = self._text.find(">", end_start)
        end_end = gt + 1 if gt != -1 else end_start
        if len(self._stack) > 1 and self._stack[-1].tag == tag_l:
            node = self._stack.pop()
            node.content_end = end_start
            node.tag_end = end_end
            return
        top = self._stack[-1].tag if len(self._stack) > 1 else "document"
        self.errors.append(f"mismatched </{tag_l}> at line {line} (open: <{top}>)")
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag_l:
                node = self._stack[i]
                node.content_end = end_start
                node.tag_end = end_end
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        self._stack[-1].parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self._stack[-1].parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._stack[-1].parts.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        self._stack[-1].parts.append(_Node("#comment", attrs=[("data", data)]))

    def handle_decl(self, decl: str) -> None:
        self._stack[-1].parts.append(_Node("#decl", attrs=[("data", decl)]))

    def handle_pi(self, data: str) -> None:
        self._stack[-1].parts.append(_Node("#pi", attrs=[("data", data)]))

    def close(self) -> None:
        super().close()
        if len(self._stack) > 1:
            unclosed = ", ".join(f"<{n.tag}>" for n in self._stack[1:])
            self.errors.append(f"unclosed tag(s): {unclosed}")


def _parse_spans(text: str) -> tuple[_Node, list[str]]:
    parser = _SpanParser(text)
    parser.feed(text)
    parser.close()
    return parser.root, parser.errors


def _find_href_value_span(raw_start: str) -> tuple[int, int] | None:
    """Return (val_start, val_end) inside `raw_start` for the href attribute's value, or None."""
    n = len(raw_start)
    i = 1  # skip '<'
    while i < n and not raw_start[i].isspace() and raw_start[i] not in "/>":
        i += 1
    while i < n:
        while i < n and raw_start[i].isspace():
            i += 1
        if i >= n or raw_start[i] in "/>":
            break
        name_start = i
        while i < n and not raw_start[i].isspace() and raw_start[i] not in "=/>":
            i += 1
        name = raw_start[name_start:i].lower()
        while i < n and raw_start[i].isspace():
            i += 1
        if i < n and raw_start[i] == "=":
            i += 1
            while i < n and raw_start[i].isspace():
                i += 1
            if i < n and raw_start[i] in ('"', "'"):
                q = raw_start[i]
                val_start = i + 1
                val_end = raw_start.find(q, val_start)
                if val_end == -1:
                    return None
                i = val_end + 1
            else:
                val_start = i
                while i < n and not raw_start[i].isspace() and raw_start[i] not in "/>":
                    i += 1
                val_end = i
            if name == "href":
                return val_start, val_end
    return None


def _is_ph_badge(node: _Node) -> bool:
    return node.is_element() and node.tag == "span" and "ph" in node.attr_map.get("class", "").split()


def _adjacent_ph_badges(parent: _Node, spot_idx: int) -> list[tuple[int, _Node, str]]:
    """Return [(part_idx, badge_node, side)] for any <span class='... ph ...'> right before or after `spot_idx`."""
    found: list[tuple[int, _Node, str]] = []
    i = spot_idx - 1
    while i >= 0:
        part = parent.parts[i]
        if isinstance(part, str):
            if part.strip() != "":
                break
            i -= 1
            continue
        if _is_ph_badge(part):
            found.append((i, part, "before"))
        break
    i = spot_idx + 1
    while i < len(parent.parts):
        part = parent.parts[i]
        if isinstance(part, str):
            if part.strip() != "":
                break
            i += 1
            continue
        if _is_ph_badge(part):
            found.append((i, part, "after"))
        break
    return found


def _plan_badge_removals(parent: _Node, filled_indices: set[int]) -> list[tuple[int, int, str, bool]]:
    """Return [(badge_idx, spot_idx, side, trim_between)] for each adjacent ph badge beside a filled spot."""
    plan: list[tuple[int, int, str, bool]] = []
    seen_badges: set[int] = set()
    for spot_idx in sorted(filled_indices):
        for badge_idx, _badge, side in _adjacent_ph_badges(parent, spot_idx):
            if badge_idx in seen_badges:
                continue
            seen_badges.add(badge_idx)
            lo, hi = (badge_idx + 1, spot_idx) if side == "before" else (spot_idx + 1, badge_idx)
            between_parts = parent.parts[lo:hi]
            trim_between = False
            if between_parts and all(isinstance(p, str) for p in between_parts):
                between = "".join(p for p in between_parts if isinstance(p, str))
                if between and all(ch in " \t" for ch in between):
                    if side == "after":
                        after_part = parent.parts[badge_idx + 1] if badge_idx + 1 < len(parent.parts) else None
                        if after_part is None or (
                            isinstance(after_part, str) and after_part.startswith((" ", "\t", "\n", "\r"))
                        ):
                            trim_between = True
                    else:
                        before_part = parent.parts[badge_idx - 1] if badge_idx > 0 else None
                        if before_part is None or (
                            isinstance(before_part, str) and before_part.endswith((" ", "\t", "\n", "\r"))
                        ):
                            trim_between = True
            plan.append((badge_idx, spot_idx, side, trim_between))
    return plan


def _inside(path: Path, folder: Path) -> bool:
    real = Path(os.path.realpath(os.path.abspath(path)))
    base = Path(os.path.realpath(os.path.abspath(folder)))
    return real == base or real.is_relative_to(base)


def _reraise(exc: OSError) -> None:
    raise exc


def _default_setup_exe() -> str:
    """Read PACK_ID / SETUP_EXE from tools/build_release.py without duplicating the constant."""
    loaded = sys.modules.get("build_release")
    if loaded is not None and hasattr(loaded, "SETUP_EXE"):
        return str(loaded.SETUP_EXE)
    tree = ast.parse((ROOT / "tools" / "build_release.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    for name_node, val_node in zip(target.elts, node.value.elts):
                        if isinstance(name_node, ast.Name) and name_node.id == "PACK_ID":
                            return f"{ast.literal_eval(val_node)}-win-Setup.exe"
                elif isinstance(target, ast.Name) and target.id == "PACK_ID":
                    return f"{ast.literal_eval(node.value)}-win-Setup.exe"
    raise SystemExit("website: refuse: PACK_ID not found in tools/build_release.py")


def check_download_url(url: str, setup_name: str) -> None:
    """Refuse a download address that is not an https:// URL of the file `setup_name`."""
    if (
        not isinstance(url, str)
        or not url.startswith("https://")
        or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() or ch in "\"'<>`&\\" for ch in url)
    ):
        raise SystemExit(f"website: refuse: download_url {url!r} must be an https:// URL")
    parsed = urlparse(url)
    try:
        _ = parsed.port
    except ValueError:
        raise SystemExit(f"website: refuse: download_url {url!r} has an invalid port")
    if parsed.scheme != "https" or not parsed.netloc or not parsed.hostname or "@" in parsed.netloc:
        raise SystemExit(f"website: refuse: download_url {url!r} must be an https:// URL with a host")
    if (
        parsed.query
        or parsed.fragment
        or "?" in url
        or "#" in url
        or not parsed.path.endswith("/" + setup_name)
        or not url.endswith("/" + setup_name)
    ):
        raise SystemExit(
            f"website: refuse: download_url {url!r} must end with /{setup_name}"
        )
    if "/releases/latest/download/" in parsed.path:
        raise SystemExit(
            f"website: refuse: download_url {url!r} uses /releases/latest/download/; use a versioned release URL"
        )


def _validate_inputs(
    src,
    dest,
    *,
    version: str,
    sha256: str,
    url: str | None,
    built_version: str | None,
    setup_name: str,
    tracked_website: Path,
) -> tuple[Path, Path]:
    """Check every refusal condition before touching the filesystem."""
    raw_src = str(src if src is not None else "").strip()
    if raw_src in ("", "."):
        raise SystemExit(f"website: refuse: empty source folder {src!r}")
    src_path = Path(os.path.realpath(os.path.abspath(raw_src)))
    if not src_path.is_dir():
        raise SystemExit(f"website: refuse: source {src} is not a folder")
    if not (src_path / "index.html").is_file():
        raise SystemExit(f"website: refuse: source {src_path} has no index.html")

    raw_dest = str(dest if dest is not None else "").strip()
    if raw_dest in ("", "."):
        raise SystemExit(f"website: refuse: empty destination folder {dest!r}")
    dest_path = Path(os.path.realpath(os.path.abspath(raw_dest)))

    if _inside(dest_path, src_path):
        raise SystemExit(f"website: refuse: destination {dest_path} is inside source {src_path}")
    if _inside(dest_path, tracked_website):
        raise SystemExit(f"website: refuse: destination {dest_path} is inside tracked website folder {tracked_website}")
    if _inside(src_path, dest_path):
        raise SystemExit(f"website: refuse: source {src_path} is inside destination {dest_path}")
    if os.path.lexists(dest_path) and not dest_path.is_dir():
        raise SystemExit(f"website: refuse: destination {dest_path} exists and is not a folder")

    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise SystemExit(f"website: refuse: sha256 {sha256!r} must be 64 lowercase hex characters")

    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise SystemExit(f"website: refuse: version {version!r} is not a valid release version")
    if built_version is not None and version != built_version:
        raise SystemExit(f"website: refuse: version {version!r} does not match built version {built_version!r}")

    if url is not None:
        check_download_url(url, setup_name)

    return src_path, dest_path


def _update_feed():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backpost import update_feed
    return update_feed


def _default_repo() -> str:
    return str(_update_feed().PUBLIC_REPO)


def _validate_repo(repo: str) -> str:
    if not isinstance(repo, str):
        raise SystemExit(f"website: refuse: repo {repo!r} must be '<owner>/<name>'")
    clean = repo.strip()
    if not REPO_RE.fullmatch(clean) or _update_feed().is_placeholder(f"https://github.com/{clean}"):
        raise SystemExit(f"website: refuse: repo {repo!r} is not a valid public GitHub repository")
    owner, name = clean.split("/")
    if owner in (".", "..") or name in (".", ".."):
        raise SystemExit(f"website: refuse: repo {repo!r} is not a valid public GitHub repository")
    return clean


def default_download_url(
    repo: str | None = None,
    setup_name: str | None = None,
    *,
    version: str,
) -> str:
    """The versioned GitHub release installer URL for `version`, `repo` (default PUBLIC_REPO), and `setup_name`."""
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise SystemExit(f"website: refuse: version {version!r} is not a valid release version")
    resolved_repo = _validate_repo(repo if repo is not None else _default_repo())
    exe = setup_name if setup_name is not None else _default_setup_exe()
    return f"https://github.com/{resolved_repo}/releases/download/v{version}/{exe}"


def repo_link_urls(repo: str | None = None) -> dict[str, str]:
    """The public GitHub repository URLs for every non-download `data-release` link on the page."""
    resolved_repo = _validate_repo(repo if repo is not None else _default_repo())
    base = f"https://github.com/{resolved_repo}"
    return {
        "source": base,
        "privacy": f"{base}/blob/main/PRIVACY.md",
        "security": f"{base}/blob/main/SECURITY.md",
        "changelog": f"{base}/blob/main/CHANGELOG.md",
        "license": f"{base}/blob/main/LICENSE",
        "issues": f"{base}/issues",
    }


def _find_spots(
    root: _Node,
) -> tuple[dict[str, tuple[_Node, int, _Node]], list[tuple[str, _Node, int, _Node]]]:
    """Find the three required spots (url, version, sha256) and all repo link spots; refuse missing/dup/unknown."""
    found: dict[str, list[tuple[_Node, int, _Node]]] = {k: [] for k in REQUIRED_SPOTS}
    repo_links: list[tuple[str, _Node, int, _Node]] = []
    for parent, idx, node in root.iter_with_parent():
        if "data-release" not in node.attr_map:
            continue
        key = node.attr_map["data-release"]
        if key in found:
            found[key].append((parent, idx, node))
        elif key in REPO_LINK_KEYS:
            repo_links.append((key, parent, idx, node))
        else:
            raise SystemExit(f"website: refuse: index.html has unknown data-release={key!r}")
    spots: dict[str, tuple[_Node, int, _Node]] = {}
    for key in REQUIRED_SPOTS:
        matches = found[key]
        if len(matches) == 0:
            raise SystemExit(f"website: refuse: index.html lacks data-release={key!r}")
        if len(matches) > 1:
            raise SystemExit(f"website: refuse: index.html holds data-release={key!r} {len(matches)} times")
        spots[key] = matches[0]
    return spots, repo_links


def _check_href_placeholder(node: _Node, key: str, *, prefix: str) -> tuple[int, int]:
    href_attrs = [(k, v) for k, v in node.attrs if k.lower() == "href"]
    if len(href_attrs) != 1:
        raise SystemExit(f"{prefix}: data-release={key!r} must have exactly one href attribute")
    href_val = node.attr_map.get("href")
    href_span = _find_href_value_span(node.raw_start)
    if href_val != URL_PLACEHOLDER or href_span is None:
        raise SystemExit(
            f"{prefix}: data-release={key!r} href is {href_val!r}, expected placeholder {URL_PLACEHOLDER!r}"
        )
    return href_span


def _check_source_placeholders(
    root: _Node, *, prefix: str = "website: refuse"
) -> tuple[
    dict[str, tuple[_Node, int, _Node]],
    tuple[int, int],
    list[tuple[str, _Node, int, _Node, tuple[int, int]]],
]:
    """Verify the required spots and all repo link spots still hold their unfilled placeholders."""
    spots, repo_links = _find_spots(root)
    _url_parent, _url_idx, url_node = spots["url"]
    _ver_parent, _ver_idx, ver_node = spots["version"]
    _sha_parent, _sha_idx, sha_node = spots["sha256"]

    href_span = _check_href_placeholder(url_node, "url", prefix=prefix)

    if any(isinstance(p, _Node) for p in ver_node.parts) or ver_node.text().strip() != VERSION_PLACEHOLDER:
        raise SystemExit(
            f"{prefix}: data-release='version' is {ver_node.text()!r}, "
            f"expected placeholder {VERSION_PLACEHOLDER!r}"
        )

    if any(isinstance(p, _Node) for p in sha_node.parts) or sha_node.text().strip() != SHA256_PLACEHOLDER:
        raise SystemExit(
            f"{prefix}: data-release='sha256' is {sha_node.text()!r}, expected placeholder 64 zeros"
        )

    link_spans: list[tuple[str, _Node, int, _Node, tuple[int, int]]] = []
    for key, parent, idx, node in repo_links:
        if node.tag != "a":
            raise SystemExit(f"{prefix}: data-release={key!r} must be an <a> element")
        span = _check_href_placeholder(node, key, prefix=prefix)
        link_spans.append((key, parent, idx, node, span))

    return spots, href_span, link_spans


def _render_filled_html(
    src_html: str,
    *,
    version: str,
    sha256: str,
    url: str,
    link_urls: dict[str, str] | None = None,
) -> str:
    """Validate source placeholders and return filled index.html, changing only the release spots and their badges."""
    resolved_links = link_urls if link_urls is not None else repo_link_urls()
    root, errors = _parse_spans(src_html)
    if errors:
        raise SystemExit(f"website: refuse: index.html has HTML errors: {errors[0]}")

    spots, href_span, link_spans = _check_source_placeholders(root, prefix="website: refuse")
    url_parent, url_idx, url_node = spots["url"]
    ver_parent, ver_idx, ver_node = spots["version"]
    sha_parent, sha_idx, sha_node = spots["sha256"]

    val_start, val_end = href_span
    edits: list[tuple[int, int, str]] = [
        (ver_node.content_start, ver_node.content_end, f"Version {version}"),
        (sha_node.content_start, sha_node.content_end, sha256),
        (url_node.tag_start + val_start, url_node.tag_start + val_end, url),
    ]
    filled_spots: list[tuple[_Node, int]] = [(ver_parent, ver_idx), (sha_parent, sha_idx), (url_parent, url_idx)]
    for key, parent, idx, node, (ls, le) in link_spans:
        edits.append((node.tag_start + ls, node.tag_start + le, resolved_links[key]))
        filled_spots.append((parent, idx))

    filled_by_parent: dict[int, tuple[_Node, set[int]]] = {}
    for parent, idx in filled_spots:
        entry = filled_by_parent.setdefault(id(parent), (parent, set()))
        entry[1].add(idx)

    for parent, filled_indices in filled_by_parent.values():
        for badge_idx, spot_idx, side, trim_between in _plan_badge_removals(parent, filled_indices):
            badge = parent.parts[badge_idx]
            spot_node = parent.parts[spot_idx]
            assert isinstance(badge, _Node) and isinstance(spot_node, _Node)
            del_start = badge.tag_start
            del_end = badge.tag_end
            if trim_between:
                if side == "after":
                    del_start = spot_node.tag_end
                else:
                    del_end = spot_node.tag_start
            edits.append((del_start, del_end, ""))

    out = src_html
    for start, end, repl in sorted(edits, key=lambda e: e[0], reverse=True):
        out = out[:start] + repl + out[end:]
    return out


def _normalize_parts(parts: list[str | _Node]) -> list[str | _Node]:
    """Coalesce adjacent text nodes and skip empty text nodes for structural comparison."""
    merged: list[str | _Node] = []
    for part in parts:
        if isinstance(part, str):
            if not part:
                continue
            if merged and isinstance(merged[-1], str):
                merged[-1] += part
            else:
                merged.append(part)
        else:
            merged.append(part)
    return merged


def _strip_expected_changes(
    node: _Node,
    *,
    version: str,
    sha256: str,
    url: str,
    link_urls: dict[str, str],
) -> _Node:
    """Return a copy of `node` with the expected spot updates and adjacent ph-badge removals applied."""
    attrs = list(node.attrs)
    rel = node.attr_map.get("data-release")
    if rel == "url":
        attrs = [(k, url if k.lower() == "href" else v) for k, v in attrs]
    elif rel in link_urls:
        target_href = link_urls[rel]
        attrs = [(k, target_href if k.lower() == "href" else v) for k, v in attrs]
    if rel == "version":
        return _Node(tag=node.tag, attrs=attrs, parts=[f"Version {version}"])
    if rel == "sha256":
        return _Node(tag=node.tag, attrs=attrs, parts=[sha256])

    # Identify indices of adjacent ph badges before/after filled spots in this parent.
    drop_indices: set[int] = set()
    trim_space_indices: set[int] = set()
    filled_keys = {"version", "sha256", "url"} | set(link_urls)
    filled_indices = {
        idx
        for idx, part in enumerate(node.parts)
        if isinstance(part, _Node) and part.is_element() and part.attr_map.get("data-release") in filled_keys
    }
    for badge_idx, spot_idx, side, trim_between in _plan_badge_removals(node, filled_indices):
        drop_indices.add(badge_idx)
        if trim_between:
            lo, hi = (badge_idx + 1, spot_idx) if side == "before" else (spot_idx + 1, badge_idx)
            trim_space_indices.update(range(lo, hi))

    new_parts: list[str | _Node] = []
    for idx, part in enumerate(node.parts):
        if idx in drop_indices or idx in trim_space_indices:
            continue
        if isinstance(part, _Node):
            new_parts.append(
                _strip_expected_changes(part, version=version, sha256=sha256, url=url, link_urls=link_urls)
            )
        else:
            new_parts.append(part)
    return _Node(tag=node.tag, attrs=attrs, parts=_normalize_parts(new_parts))


def _compare_trees(expected: _Node, actual: _Node, path: str = "document") -> list[str]:
    diffs: list[str] = []
    if expected.tag != actual.tag:
        return [f"{path}: tag {actual.tag!r} != {expected.tag!r}"]
    if expected.attrs != actual.attrs:
        diffs.append(f"{path}<{actual.tag}>: attrs {actual.attrs!r} != {expected.attrs!r}")
    exp_parts = _normalize_parts(expected.parts)
    act_parts = _normalize_parts(actual.parts)
    if len(exp_parts) != len(act_parts):
        diffs.append(f"{path}<{actual.tag}>: {len(act_parts)} child part(s) != expected {len(exp_parts)}")
        return diffs
    for i, (ep, ap) in enumerate(zip(exp_parts, act_parts)):
        if isinstance(ep, str) and isinstance(ap, str):
            if ep != ap:
                diffs.append(f"{path}<{actual.tag}>[{i}]: text {ap!r} != {ep!r}")
        elif isinstance(ep, _Node) and isinstance(ap, _Node):
            diffs.extend(_compare_trees(ep, ap, f"{path}/{ap.tag}[{i}]"))
        else:
            diffs.append(f"{path}<{actual.tag}>[{i}]: node/text mismatch")
    return diffs


def verify_filled_html(
    src_html: str,
    filled_html: str,
    *,
    version: str,
    sha256: str,
    url: str,
    link_urls: dict[str, str] | None = None,
) -> None:
    """Parse the written page with html.parser and verify spots, removed badges, and unchanged text/attrs."""
    resolved_links = link_urls if link_urls is not None else repo_link_urls()
    if src_html == filled_html:
        raise SystemExit("website: verify failed: filled HTML is identical to source HTML")
    src_root, src_errors = _parse_spans(src_html)
    if src_errors:
        raise SystemExit(f"website: verify failed: source HTML errors: {src_errors[0]}")
    _check_source_placeholders(src_root, prefix="website: verify failed")
    filled_root, filled_errors = _parse_spans(filled_html)
    if filled_errors:
        raise SystemExit(f"website: verify failed: filled HTML errors: {filled_errors[0]}")

    spots, repo_links = _find_spots(filled_root)
    url_parent, url_idx, url_node = spots["url"]
    ver_parent, ver_idx, ver_node = spots["version"]
    sha_parent, sha_idx, sha_node = spots["sha256"]

    if url_node.attr_map.get("href") != url:
        raise SystemExit(
            f"website: verify failed: url href is {url_node.attr_map.get('href')!r}, expected {url!r}"
        )
    if ver_node.text() != f"Version {version}":
        raise SystemExit(
            f"website: verify failed: version text is {ver_node.text()!r}, expected {'Version ' + version!r}"
        )
    if sha_node.text() != sha256:
        raise SystemExit(f"website: verify failed: sha256 text is {sha_node.text()!r}, expected {sha256!r}")

    checked_spots: list[tuple[str, _Node, int]] = [
        ("version", ver_parent, ver_idx),
        ("sha256", sha_parent, sha_idx),
        ("url", url_parent, url_idx),
    ]
    for key, parent, idx, node in repo_links:
        got_href = node.attr_map.get("href")
        want = resolved_links[key]
        if got_href != want:
            raise SystemExit(
                f"website: verify failed: data-release={key!r} href is {got_href!r}, expected {want!r}"
            )
        checked_spots.append((key, parent, idx))

    for key, parent, idx in checked_spots:
        if _adjacent_ph_badges(parent, idx):
            raise SystemExit(f"website: verify failed: placeholder badge left beside data-release={key!r}")

    expected_tree = _strip_expected_changes(
        src_root, version=version, sha256=sha256, url=url, link_urls=resolved_links
    )
    diffs = _compare_trees(expected_tree, filled_root)
    if diffs:
        raise SystemExit(f"website: verify failed: {diffs[0]}")


def _rename_with_retry(src: Path, dst: Path, *, rename=os.rename, sleep=time.sleep) -> None:
    """Rename `src` -> `dst`, retrying transient Windows PermissionError (e.g. virus scanner hold)."""
    for attempt in range(RENAME_ATTEMPTS):
        try:
            rename(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= RENAME_ATTEMPTS:
                raise
            sleep(RENAME_DELAY_S)


def _rmtree_with_retry(path: Path, *, rmtree=shutil.rmtree, sleep=time.sleep) -> None:
    """Remove a directory tree, retrying transient Windows PermissionError."""
    for attempt in range(RENAME_ATTEMPTS):
        try:
            rmtree(path)
            return
        except PermissionError:
            if attempt + 1 >= RENAME_ATTEMPTS:
                raise
            sleep(RENAME_DELAY_S)


def _move_into_place(
    tmp_dir: Path,
    dest_path: Path,
    *,
    rename=os.rename,
    rmtree=shutil.rmtree,
    sleep=time.sleep,
) -> None:
    """Move `tmp_dir` into `dest_path`, replacing an existing folder safely with rollback and retries."""
    if not os.path.lexists(dest_path):
        _rename_with_retry(tmp_dir, dest_path, rename=rename, sleep=sleep)
        return
    backup = Path(tempfile.mkdtemp(prefix=f".{dest_path.name}.old-", dir=dest_path.parent))
    backup.rmdir()
    _rename_with_retry(dest_path, backup, rename=rename, sleep=sleep)
    try:
        _rename_with_retry(tmp_dir, dest_path, rename=rename, sleep=sleep)
    except OSError as move_exc:
        try:
            _rename_with_retry(backup, dest_path, rename=rename, sleep=sleep)
        except OSError as rb_exc:
            raise OSError(
                f"website: move to {dest_path} failed ({move_exc}); rollback from {backup} failed ({rb_exc})"
            ) from move_exc
        raise
    _rmtree_with_retry(backup, rmtree=rmtree, sleep=sleep)


def _cleanup_stale_temps(
    parent: Path,
    dest_name: str,
    *,
    rmtree=shutil.rmtree,
    sleep=time.sleep,
) -> None:
    """Remove leftover .{dest_name}.tmp-* / .{dest_name}.old-* folders from earlier crashed runs."""
    prefixes = (f".{dest_name}.tmp-", f".{dest_name}.old-")
    for entry in sorted(parent.iterdir()):
        if entry.is_dir() and entry.name.startswith(prefixes):
            try:
                _rmtree_with_retry(entry, rmtree=rmtree, sleep=sleep)
            except OSError as exc:
                print(f"website: warning: could not remove stale temp folder {entry}: {exc}", flush=True)


def fill_website(
    src,
    dest,
    *,
    version: str,
    sha256: str,
    url: str | None = None,
    built_version: str | None = None,
    setup_name: str | None = None,
    repo: str | None = None,
    tracked_website: Path = REPO_WEBSITE,
    copy: Callable[[Path, Path], object] = shutil.copy2,
    rename=os.rename,
    sleep=time.sleep,
) -> Path:
    """Copy `src` (website/) to `dest` with `index.html` filled for `version`, `sha256`, download and repo links.

    Refuses invalid inputs, missing/duplicate/pre-filled spots, or unsafe destinations before writing anything.
    Writes to a temp folder beside `dest`, verifies the filled `index.html`, then moves it into place.
    """
    setup_exe = setup_name if setup_name is not None else _default_setup_exe()
    resolved_repo = _validate_repo(repo if repo is not None else _default_repo())
    resolved_url = url if url is not None else default_download_url(resolved_repo, setup_exe, version=version)
    link_urls = repo_link_urls(resolved_repo)
    src_path, dest_path = _validate_inputs(
        src,
        dest,
        version=version,
        sha256=sha256,
        url=resolved_url,
        built_version=built_version,
        setup_name=setup_exe,
        tracked_website=tracked_website,
    )

    try:
        src_html = (src_path / "index.html").read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemExit(f"website: refuse: cannot read {src_path / 'index.html'}: {exc}")
    filled_html = _render_filled_html(
        src_html, version=version, sha256=sha256, url=resolved_url, link_urls=link_urls
    )

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{dest_path.name}.tmp-", dir=dest_path.parent))
    try:
        for folder, _dirs, names in os.walk(src_path, onerror=_reraise):
            rel_dir = Path(folder).relative_to(src_path)
            target_dir = tmp_dir / rel_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            for name in sorted(names):
                src_file = Path(folder) / name
                rel_file = rel_dir / name
                dst_file = tmp_dir / rel_file
                if rel_file == Path("index.html"):
                    dst_file.write_bytes(filled_html.encode("utf-8"))
                else:
                    copy(src_file, dst_file)

        written_html = (tmp_dir / "index.html").read_bytes().decode("utf-8")
        verify_filled_html(
            src_html, written_html, version=version, sha256=sha256, url=resolved_url, link_urls=link_urls
        )
        _move_into_place(tmp_dir, dest_path, rename=rename, sleep=sleep)
    except BaseException:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    _cleanup_stale_temps(dest_path.parent, dest_path.name, sleep=sleep)

    print(
        f"website: wrote {dest_path} (Version {version}, sha256 {sha256[:12]}, download_url {resolved_url})",
        flush=True,
    )
    return dest_path
