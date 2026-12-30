"""config.yaml for the diagnostics zip: its player names, its folders and a text that shows neither.

`read` works on the text itself, so a config.yaml that is not valid YAML gives its names and folders too. A YAML parse,
when there is one, only adds to what the text gave. Nothing here logs a value of the file.
"""
from __future__ import annotations

import datetime as _dt
import io
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, fields
from itertools import islice
from pathlib import Path

import yaml

from backpost import app_settings, config, fsutil

HIDDEN = "<hidden>"
READ_CAP = 256 * 1024  # bytes of a config.yaml read; a real one is under 10 KB
PATH_KEYS = ("data_dir", "demos_dir", "backup_dir", "replay_download_dir")
_ID_KEYS = ("player_id", "player_ids")
_NAME_KEYS = (*_ID_KEYS, "player_name", "player_names", "player_aliases")
_KNOWN_KEYS = frozenset({*(f.name for f in fields(config.Config)), *config.RETIRED_TO_DEFAULT, *_NAME_KEYS}
                        - {"ballchasing_token", "psynet_build"})
_MAX_PER_LINE = 20  # keys or paths searched in one line; a damaged file can be one long line

# With a separator any key that starts with "player" counts (player_nam: is one typo away). Without one only the exact
# keys do, so the word "player" in a comment names nobody.
_NAME_KEY = re.compile(r"(?<![A-Za-z0-9_])[\"']?(?:player[\w-]*(?: \w+)?[\"']?[ \t]*[:=]"
                       r"|(?:player_names?|player_aliases|player_ids?)\b[\"']?)", re.IGNORECASE)
_KEY_LINE = re.compile(r"^(?P<indent>[ \t]*(?:-[ \t]+)?)(?P<head>(?P<q>[\"']?)(?P<key>[A-Za-z_]\w*)(?P=q)[ \t]*:)"
                       r"(?P<rest>.*)$")
_OPEN_KEY = re.compile(r"^(?P<indent>[ \t]*(?:-[ \t]+)?)(?P<head>[\"']?(?P<key>[A-Za-z_]\w*)[\"']?(?:[ \t]*=)?)"
                       r"(?P<rest>.*)$")  # a key whose colon is missing
# A name typed as a line of its own under an empty name key: "Bravo:", also in quotes, with a tag, or with no colon
_TYPED_KEY = re.compile(r"^[ \t]*(?:[?!&]\S*[ \t]+)*"
                        r"((?:\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*')[ \t]*(?=:|$)|.+?)(?::(.*))?$")
_COMMENT = re.compile(r"(?:^|(?<=[ \t]))#")
_DASHES = re.compile(r"^[ \t]*(?:-[ \t]*)*")  # "-name" too: the space is easy to forget
_LIST_COMMENT = re.compile(r"^[ \t]*#+[ \t]*-[ \t]+")  # "#  - name": a list item that was switched off
_PATH_START = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\|//|(?<![^\s\"'\[,:=])/")
_QUOTED = re.compile(r"\"([^\"]+)\"|'([^']+)'")
_INTACT = re.compile(r"(?<![^\s\[\]{},:=\"'])(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*')")  # whole, with its escapes
_REPLAY_KEY = re.compile(r"^[^#\n]*?(?<!\w)(?:demos_dir|replay_download_dir)\b[\"']?[ \t]*[:=]?(.*)$", re.IGNORECASE | re.MULTILINE)
_WORD = re.compile(r"[^\s,\[\]{}\"':=+|]+")
_OPENING = re.compile(r"^[\s\[{\"'-]*")
_CLOSING = re.compile(r"[\s\]}\"',]*")  # matched on the reversed value: a search for the end tries every space
# The two ids that the Redactor tags wherever they stand. Only these are exempt from the names: any other text in the
# place of an id, a number too, would stay in the logs with no tag and no placeholder.
EPIC_ID = r"[0-9a-fA-F]{32}"
STEAM_ID = r"7656\d{13}"
_ACCOUNT_ID = re.compile(f"{EPIC_ID}|{STEAM_ID}")
_ACCOUNT = re.compile(rf"(?:\w+[:|])?(?:{EPIC_ID}|{STEAM_ID})(?:\|\d+)?")
_PLATFORM_NAME = re.compile(r"\w+[:|][ \t]*([^:|]+?)(?:\|\d+)?")  # "Epic:Some Name": a name typed where the id belongs
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_FUNCTION_KEY = re.compile(r"f\d{1,2}")
_YAML_WORDS = frozenset({"true", "false", "yes", "no", "on", "off", "null", "~", "none", "-", ">", "|", "#"})
_ID_WORDS = frozenset({"epic", "steam", "null", "~", "-", "0"})


@dataclass(frozen=True)
class ConfigFacts:
    """What `read` found. `line` is the 1-based line of the YAML error, 0 when the parser names none; `cut` is True
    when the file is over READ_CAP and only its start was read; `replay_folder` is True when the file names one."""
    names: list[str] = field(default_factory=list)
    roots: list[str] = field(default_factory=list)
    text: str = ""
    valid: bool = True
    line: int = 0
    cut: bool = False
    replay_folder: bool = False


def normalize_root(path) -> str:
    """Normalise one custom path root; "" when blank, relative, or a bare drive/UNC root."""
    if path is None:
        return ""
    raw = str(path).strip().strip("\"'")
    if not raw:
        return ""
    raw = raw.rstrip("\\/")
    if not raw or re.match(r"^[A-Za-z]:$", raw):
        return ""
    if raw.startswith(("\\\\", "//")):
        parts = [p for p in re.split(r"[\\/]+", raw.lstrip("\\/")) if p]
        return raw if len(parts) >= 2 else ""
    if re.match(r"^[A-Za-z]:[\\/]", raw):
        parts = [p for p in re.split(r"[\\/]+", raw) if p]
        return raw if len(parts) >= 2 else ""
    if raw.startswith("/"):
        parts = [p for p in raw.split("/") if p]
        return raw if len(parts) >= 2 else ""
    return ""


def _setting_words() -> frozenset[str]:
    from backpost import hotkeys, lobby
    return frozenset({*_KNOWN_KEYS, *_YAML_WORDS, *lobby.PADS, *lobby.RECORDS_SCOPES, *hotkeys.MOUSE_BUTTONS,
                      "auto", "ctrl", "alt", "shift", "win", "epic", "steam", "not", "set"})


def _parse(text: str) -> tuple[object, bool, int]:
    """(data, valid, error line). A plain sentence is YAML too, but no settings, so only a mapping is valid."""
    try:
        # A stream, not the string: a YAMLError of a string quotes the line it failed on
        data = yaml.safe_load(io.StringIO(text))
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        return None, False, mark.line + 1 if mark is not None else 0
    return data, data is None or isinstance(data, dict), 0


def _decodings(data: bytes) -> list[str]:
    """The readings of the file's bytes, the shown one first. An old editor saves in a Windows code page: its names
    match the logs only when the file is read that way too."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return [data.decode("utf-16", errors="replace")]
    text = data.decode("utf-8-sig", errors="replace")
    return [text, data.decode("cp1252", errors="replace")] if "\ufffd" in text else [text]


def _bare(piece: str) -> str:
    return piece.strip(" \t\r\n[]{},").rstrip(" \t:").lstrip("*&!%@`").strip("\"' \t")


def _intact(text: str) -> set[str]:
    """The values that stand in whole quotes, decoded as YAML does. The quotes say where each value starts and ends,
    whatever else is broken in the file."""
    out: set[str] = set()
    for quoted in _INTACT.findall(text):
        data = _parse(quoted)[0] if "\\" in quoted or "''" in quoted else quoted[1:-1]
        if isinstance(data, str) and data.strip():
            out.add(data.strip())
    return out


def _pieces(value: str) -> set[str]:
    """Every reading of a broken value that can be the name or the folder: whole, before a comment, each list item,
    each quoted part, and each of these with its quotes and brackets off. A comment often names the player of an
    account, so it counts too, but not a part of it in small letters only: "# main" would hide that word in every log."""
    before, comment = app_settings._split_value(value)
    parts: set[str] = set()
    for said in (comment, *_COMMENT.split(value, maxsplit=1)[1:]):  # the second one stands after an unclosed quote
        said = said.lstrip("# \t")
        parts |= {said, *re.split(r"[,#\[\]{}]", said), *(a or b for a, b in _QUOTED.findall(said)), *_intact(said)}
    parts = {p for p in parts if any(ch.isalpha() and not ch.islower() for ch in p)}
    parts |= {value, before, value.split(" #", 1)[0], *re.split(r"[,\[\]{}]", before), *before.split(",")}
    parts |= {a or b for a, b in _QUOTED.findall(before)}
    out: set[str] = set()
    for part in parts:
        part = _DASHES.sub("", part)
        if part.startswith("#"):  # a whole comment, whose parts were read above
            continue
        out.update((part.strip(), _bare(part)))
    return {p for p in out if p}


def _strings(value) -> Iterator[str]:
    """Each scalar of parsed YAML as text. Aliases can put one list in a thousand places, or in itself: it counts
    once."""
    seen: set[int] = set()
    left = [value]
    while left:
        item = left.pop()
        if isinstance(item, (dict, list, tuple, set)):
            if id(item) not in seen:
                seen.add(id(item))
                left += [*item, *item.values()] if isinstance(item, dict) else item
        elif isinstance(item, (str, int, float, _dt.date)) and not isinstance(item, bool):
            text = str(item).strip()
            if text:
                yield text


def _names_in(pieces, values=frozenset()) -> Iterator[str]:
    """The names in a name key's value: of its `pieces` not an account id, a YAML word or the next setting, and of its
    whole `values` only not an account id, since "True" in quotes is a name."""
    for piece in {*pieces, *values}:
        m = _KEY_LINE.match(piece)
        if _ACCOUNT.fullmatch(piece) or (piece not in values and (
                piece.lower() in _YAML_WORDS or (m and m.group("key").lower() in _KNOWN_KEYS))):
            continue
        yield piece
        platform = _PLATFORM_NAME.fullmatch(piece)
        if platform:
            yield platform.group(1)


def _is_item(m: re.Match) -> bool:
    """True when the "key" of a _KEY_LINE match is an item of the open list: "- Epic:Some Name" can stand at the left
    edge, and the settings hold no list of keys."""
    return "-" in m.group("indent") or m.group("key").lower() in _ID_WORDS


def _default_lines() -> set[str]:
    return {line.strip() for line in config.bootstrap_text().splitlines()}


def _scan(text: str) -> tuple[set[str], set[str]]:
    """(names, folders) in `text`, line by line. The lines after a name key belong to it until the next key that is no
    item, at its indentation or left of it: the items of a broken list can stand anywhere. Right under a name key with
    no value, a line that is no setting is an item too ("Bravo:" for "- Bravo"): config.load logs such a key. In any
    other line only a comment can name a player."""
    defaults = _default_lines()
    names: set[str] = set()
    folders: set[str] = set()
    block: int | None = None  # the indentation of the open name key
    empty = False  # nothing but such items came since that key
    for line in text.splitlines():
        for m in islice(_PATH_START.finditer(line), _MAX_PER_LINE):
            folders.update(_pieces(line[m.start():]))
        folders |= _intact(line)  # from its quote on: the search above starts inside it
        indent = len(line) - len(line.lstrip())
        found = list(islice(_NAME_KEY.finditer(line), _MAX_PER_LINE))
        said = _COMMENT.split(line, maxsplit=1)[0]
        typed = None
        if said.strip():  # a comment, also one with a name key in it, neither starts nor ends the place of typed names
            active = [m for m in found if m.end() <= len(said)]
            if active:
                empty = said[active[-1].end():].strip(" \t:=").lower() in ("", "null", "~")
            elif empty:
                # a list or an indented text is the value of the name key itself
                m = _TYPED_KEY.match(line)
                word = _bare(m.group(1)).lower()
                value = said.lstrip().startswith("-") or (m.group(2) is None and indent > block)
                empty = not value and word not in config.KNOWN_KEYS
                if empty and word not in _ID_WORDS:
                    typed = m
        if found:
            block = indent
            values = [line[m.end():] for m in found]
            values += [line[m.end():n.start()] for m, n in zip(found, found[1:])]
        elif block is not None and _LIST_COMMENT.match(line):
            values = [_LIST_COMMENT.sub("", line)]
        else:
            comment_only = line.lstrip().startswith("#")
            key = _KEY_LINE.match(line)
            if key and not typed and not _is_item(key) and block is not None and indent <= block:
                block = None
            if typed:
                values = []
            elif block is not None and not comment_only:
                values = [line]
            elif line.strip() in defaults:
                continue
            else:
                values = [f"#{said}" for said in _COMMENT.split(line, maxsplit=1)[1:]]
        if typed:
            values += [line[:typed.end(1)], typed.group(1), typed.group(2) or ""]
        for value in values:
            value = _DASHES.sub("", value.lstrip(" \t:="))  # _split_value knows no quote after a dash
            names.update(_names_in(_pieces(value), _intact(app_settings._split_value(value)[0])))
    return names, folders


def _is_safe(word: str, words: frozenset[str]) -> bool:
    low = word.lower()
    return (len(low) == 1 or low in words or bool(_NUMBER.fullmatch(low)) or bool(_FUNCTION_KEY.fullmatch(low))
            or bool(_ACCOUNT_ID.fullmatch(low)))


def _shows_only(text: str, words: frozenset[str]) -> bool:
    """True when `text` holds words of the settings only, and no name key whose value can be such a word."""
    return all(_is_safe(w, words) for w in _WORD.findall(text)) and not _NAME_KEY.search(text)


def _shows_only_ids(text: str) -> bool:
    return all(w.lower() in _ID_WORDS or _ACCOUNT_ID.fullmatch(w) for w in _WORD.findall(text))


def _hide(value: str, keep: bool) -> str:
    """`value` as it is, or with its words hidden; its brackets and quotes stay, so a missing one still shows."""
    if keep or not _WORD.search(value):
        return value
    opening = _OPENING.match(value).group()
    closing = _CLOSING.match(value[len(opening):][::-1]).group()[::-1]
    return f"{opening}{HIDDEN}{closing}"


def _mask(text: str, valid: bool, words: frozenset[str]) -> str:
    """`text` with every value hidden that can hold a name or a folder. What stays is what the settings can say: known
    keys, numbers, switches, keys and buttons, account ids (the Redactor tags them), and in a valid file the folder of
    a path key (the Redactor replaces its private part). Of the comments only the lines that Backpost wrote stay, and a
    setting that is switched off."""
    defaults = _default_lines()

    def comment(part: str) -> str:
        said = part.strip("# \t")
        m = _KEY_LINE.match(said)
        off = m is not None and m.group("key").lower() in _KNOWN_KEYS and _shows_only(said, words)
        return part if off or part.strip() in defaults else f"# {HIDDEN}"

    out: list[str] = []
    block = ""  # the name or path key whose value the next lines can continue
    for line in text.splitlines():
        stripped = line.strip()
        m = _KEY_LINE.match(line)
        if m is None or _is_item(m):
            m = m or _OPEN_KEY.match(line)
            if m and block and m.group("key").lower() not in (*_NAME_KEYS, *PATH_KEYS):
                m = None  # an item of the open block: a name can start with the word of a setting
        key = m.group("key").lower() if m else ""
        if not stripped:
            out.append("")
        elif stripped.startswith("#"):
            out.append(line[:len(line) - len(line.lstrip())] + comment(stripped))
        elif key in _KNOWN_KEYS:
            value, tail = app_settings._split_value(m.group("rest"))
            block = key if key in _NAME_KEYS or key in PATH_KEYS else ""
            if key in _ID_KEYS:
                keep = _shows_only_ids(value)
            elif key in PATH_KEYS:
                keep = value.strip() in ("null", "~") or (valid and bool(normalize_root(value)))
            else:
                keep = key not in _NAME_KEYS and _shows_only(value, words)
            out.append(f"{m.group('indent')}{m.group('head')}{_hide(value, keep)}{comment(tail) if tail else ''}")
        elif block:
            out.append(_hide(line, block in _ID_KEYS and _shows_only_ids(line)))
        else:
            out.append(_hide(line, _shows_only(line, words)))
    return "\n".join(out) + ("\n" if out else "")


def _names_replay_folder(text: str) -> bool:
    """True when a line of `text` sets demos_dir. An empty value counts: the folder can stand on the next line."""
    values = (app_settings._split_value(m.group(1))[0].strip() for m in _REPLAY_KEY.finditer(text))
    return any(value.lower() not in ("null", "~", '""', "''") for value in values)


def read(path) -> ConfigFacts:
    """The names, the folders and the shown text of the config file at `path`. Raises OSError when it can't be read."""
    with open(Path(path), "rb") as fh:
        data = fh.read(READ_CAP + 1)
    cut = len(data) > READ_CAP
    texts = _decodings(data[:READ_CAP])
    parsed, valid, line = _parse(texts[0])
    names: set[str] = set()
    folders: set[str] = set()
    for text in texts:
        more_names, more_folders = _scan(text)
        names |= more_names
        folders |= more_folders
    replay_folder = _names_replay_folder(texts[0])
    if isinstance(parsed, dict):
        replay_folder = bool(parsed.get("demos_dir") or parsed.get("replay_download_dir"))
        folders.update(_strings(parsed))
        found = set(_strings([v for k, v in parsed.items() if str(k).lower().startswith("player")]))
        empty = False  # as in _scan, for the forms of a key that no line shows, such as "? Bravo"
        for key, value in parsed.items():
            word = str(key).lower()
            if word.startswith("player"):
                empty = value is None
            elif empty and word not in config.KNOWN_KEYS:
                found.update(_strings(key))
            else:
                empty = False
        names.update(_names_in((), found))
    roots = sorted({root for root in map(normalize_root, folders) if root})
    text = _mask(app_settings.strip_secret_lines(texts[0]), valid and not cut, _setting_words())
    return ConfigFacts(sorted(names), roots, text, valid, line, cut, replay_folder)


def read_backup(path) -> ConfigFacts:
    """`read` of the copy that a save keeps beside config.yaml: older logs hold the names and folders of the settings
    from before the typo. No copy gives nothing. Raises OSError when the copy can't be read."""
    bak = Path(path).with_name(Path(path).name + ".bak")
    return read(bak) if fsutil.is_file(bak) else ConfigFacts()
