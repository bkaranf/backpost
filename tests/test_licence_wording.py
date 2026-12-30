"""GPL-3.0 licence wording across public documents and notices."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent

_FORBIDDEN_OLD_LICENCE = (
    "proprietary",
    "closed source",
    "closed-source",
    "source-available",
    "all rights reserved",
    "backpost software license",
    "non-commercial",
)

# Canonical FSF GNU GPL v3.0 text (35,147 bytes, 674 lines, LF); spaces avoid the 64-hex secret-scan regex.
_CANONICAL_GPL3_SHA256 = bytes.fromhex(
    "8ceb4b9e e5adedde 47b31e97 5c1d90c7 3ad27b6b 165a1dcd 80c7c545 eb65b903"
)


def test_license_file_is_gpl_v3() -> None:
    raw = (ROOT / "LICENSE").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "LICENSE must not have a UTF-8 BOM"
    assert b"\r" not in raw, "LICENSE must use LF line endings"
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) == 674, f"expected 674 lines in LICENSE, got {len(lines)}"
    assert lines[0].strip() == "GNU GENERAL PUBLIC LICENSE"
    assert lines[1].strip() == "Version 3, 29 June 2007"
    assert lines[3] == " Copyright (C) 2007 Free Software Foundation, Inc. <http://fsf.org/>"
    assert lines[-1] == "<http://www.gnu.org/philosophy/why-not-lgpl.html>."
    assert hashlib.sha256(raw).digest() == _CANONICAL_GPL3_SHA256


def test_readme_states_gpl3_and_no_closed_source_wording() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert 'alt="License: GPL-3.0"' in text
    assert "License-GPL--3.0-" in text
    assert "free and open source" in text.lower()
    assert "GPL-3.0" in text
    assert "Copyright 2026 Backpost" in text
    assert "source is in this repository" in text.lower()
    for forbidden in _FORBIDDEN_OLD_LICENCE:
        assert forbidden not in text.lower(), f"unexpected {forbidden!r} in README.md"


def test_contributing_licenses_contributions_under_gpl3() -> None:
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "GPL-3.0" in text
    assert not re.search(r"\bMIT\s+licen[cs]e\b", text, re.IGNORECASE)


def test_security_and_privacy_docs_state_gpl3() -> None:
    for name in ("SECURITY.md", "PRIVACY.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "GPL-3.0" in text, f"{name} must state GPL-3.0"
        assert "(LICENSE)" in text, f"{name} must link LICENSE"
        for forbidden in _FORBIDDEN_OLD_LICENCE:
            assert forbidden not in text.lower(), f"unexpected {forbidden!r} in {name}"


def test_winget_locale_manifest_declares_gpl3() -> None:
    manifest = ROOT / "packaging" / "winget" / "Backpost.Backpost.locale.en-US.yaml"
    lines = manifest.read_text(encoding="utf-8").splitlines()
    assert "License: GPL-3.0" in lines
    assert "proprietary" not in "\n".join(lines).lower()


def test_third_party_notices_intro_and_notes_match_gpl3() -> None:
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    head = text.split("## 6. Licence texts", 1)[0]
    first_para = head.split("\n\n", 2)[1]
    assert "GPL-3.0" in first_para
    assert "Backpost Software License" not in head
    assert "closed-source binary" not in head.lower()


def test_third_party_notices_names_settings_preview_game_footage() -> None:
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    head = text.split("## 6. Licence texts", 1)[0]
    flat = " ".join(head.split()).lower()
    assert "backpost ships no game art" not in flat
    assert "backpost/static/previews/" in head
    assert "recorded" in flat and "gameplay" in flat
    clips = json.loads((ROOT / "tools" / "preview_clips.json").read_text(encoding="utf-8"))
    for clip in clips:
        assert clip["name"] in head, f"missing Settings preview clip {clip['name']!r} in THIRD_PARTY_NOTICES.md"
