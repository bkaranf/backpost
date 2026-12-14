"""An outside string is checked here before it becomes part of a file name.

A match guid comes from PsyNet's match history and from the Stats API socket; a playlist word comes from the same
socket. `safe_guid` says whether a guid may be a file name part, `safe_label` makes a display word harmless.
No import from the package: every module may use it.

Both read text and whole numbers only (what JSON and the database hand over). Any other object counts as no
value, so no foreign `__str__` runs here and neither function can raise."""
from __future__ import annotations

import re

GUID_MAX = 64
LABEL_MAX = 40
_GUID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,%d}" % (GUID_MAX - 1))
_NOT_LABEL = re.compile(r"[^0-9A-Za-z _-]")
# Windows opens these as devices whatever the folder or the extension
_DEVICES = frozenset(["CON", "PRN", "AUX", "NUL"] + [f"{name}{n}" for name in ("COM", "LPT") for n in range(1, 10)])


def _text(value) -> str | None:
    """The text of a str or an int (never a bool), else None."""
    if type(value) is str:
        return value
    if type(value) is int:
        return str(value)
    return None


def safe_guid(value) -> str | None:
    """str(value) when it may be part of a file name: 1 to 64 characters from 0-9A-Za-z_-, the first a letter or
    digit, not a Windows device name. Anything else, None included, gives None. Never raises."""
    text = _text(value)
    if text is None or _GUID.fullmatch(text) is None or text.upper() in _DEVICES:
        return None
    return text


def safe_label(value) -> str:
    """A display word for a file name: every character outside `0-9A-Za-z _-` becomes `_`, cut to 40 characters;
    an empty result (or a value that is no text and no whole number) is `unknown`. Never raises."""
    text = _text(value)
    if text is None:
        return "unknown"
    return _NOT_LABEL.sub("_", text)[:LABEL_MAX] or "unknown"
