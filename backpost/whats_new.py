"""Release highlights for Settings > Help > "What is new".

Reads locally from build_info.json (packed into frozen builds by tools/build_release.py) or directly from
CHANGELOG.md in a source checkout. Makes no network call and ships no .md file."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from backpost import frozen
from backpost.logutil import warn

_SECTION_HEAD = re.compile(r"^## \[?([^\]\s-]+)\]?(?:\s*-\s*.*)?$")
_SUBHEAD = re.compile(r"^###\s+(.+?)\s*$")
IN_SHORT = "in short"  # The one part of a section that the app shows: a whole section is far too long for the page
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_CODE = re.compile(r"`([^`]+)`")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_WS = re.compile(r"\s+")


def _clean_bullet(raw: str) -> str:
    for mark in (_LINK, _BOLD, _CODE):
        raw = mark.sub(r"\1", raw)
    return _WS.sub(" ", raw).strip()


def parse_changelog(changelog_text: str, version: str | None = None) -> dict | None:
    """{"version", "items"} from the `### In short` lines of one CHANGELOG.md section: the section of `version`, else
    `[Unreleased]` (shown as `version`), else the newest one. None when that section has no such line."""
    sections: dict[str, tuple[str, list[str]]] = {}
    items: list[str] = []
    in_short = False
    for line in changelog_text.splitlines():
        head, part = _SECTION_HEAD.match(line.strip()), _SUBHEAD.match(line.strip())
        if head:
            items, in_short = [], False
            sections[head.group(1).lower()] = head.group(1), items
        elif part:
            in_short = part.group(1).lower() == IN_SHORT
        elif in_short and line.startswith("- "):
            items.append(_clean_bullet(line[2:]))
    target = (version or "").split("+", 1)[0].strip()
    key = next((k for k in (target.lower(), "unreleased", *sections) if k in sections), None)
    if key is None or not sections[key][1]:
        return None
    name, items = sections[key]
    return {"version": target if key == "unreleased" and target else name, "items": items}


def for_build(version: str, changelog_path: Path) -> dict | None:
    """Build-time release notes for build_info.json from CHANGELOG.md. Never raises."""
    try:
        text = Path(changelog_path).read_text(encoding="utf-8")
    except OSError as exc:
        warn("whats_new", exc, "changelog read")
        return None
    return parse_changelog(text, version)


def _from_build_info(build_info_path: Path | None = None) -> dict | None:
    if build_info_path is None:
        if not frozen.is_frozen():
            return None
        bundle = getattr(sys, "_MEIPASS", None)
        if not bundle:
            return None
        build_info_path = Path(bundle) / "backpost" / "build_info.json"
    if not build_info_path.is_file():
        return None
    try:
        data = json.loads(build_info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warn("whats_new", exc, "build_info read", once="whats-new-build-info")
        return None
    wn = data.get("whats_new") if isinstance(data, dict) else None
    if isinstance(wn, dict) and isinstance(wn.get("items"), list):
        items = [str(x).strip() for x in wn["items"] if isinstance(x, str) and x.strip()]
        ver = str(wn.get("version") or data.get("version") or "").strip()
        if items and ver:
            return {"version": ver, "items": items}
    return None


def current(version: str | None = None, *, build_info: Path | None = None,
            changelog: Path | None = None) -> dict | None:
    """Return {"version", "items"} for the installed version, or None when unavailable. Never raises."""
    found = _from_build_info(build_info)
    if found is not None:
        return found
    if changelog is None:
        if frozen.is_frozen():
            return None
        changelog = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
    if not Path(changelog).is_file():
        return None
    try:
        text = Path(changelog).read_text(encoding="utf-8")
    except OSError as exc:
        warn("whats_new", exc, "changelog read", once="whats-new-changelog")
        return None
    return parse_changelog(text, version)
