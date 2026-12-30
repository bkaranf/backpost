"""config.yaml loading."""
from __future__ import annotations

import io
import math
import os
import re
import threading
from dataclasses import dataclass, field, fields

import yaml

from backpost.constants import DEFAULT_PLAYLISTS

EXAMPLE_FILE = "config.example.yaml"
OVERLAY_OPACITY_DEFAULT = 0.96  # RL shows outside the card, never through it
# Settings of older versions. A key of this list loads with any value, has no effect and gets no log line: the user
# made no mistake. Nothing writes it back
OLD_KEYS = frozenset("""
    capture capture_hz capture_roi clip_audio clip_keep_days clip_keep_gb clip_seconds clips coach_voice effort
    fallback_model license_key live_gatherer live_model live_voice model my_rank my_rank_2v2 my_rank_3v3 obs_buffer_s
    obs_clips obs_exe obs_host obs_password obs_port overlay_hotkey_journal overlay_position overlay_seconds
    overlay_style recorder_codec recorder_ffmpeg recorder_hdr_chain recorder_output report_open rockpload_exe
    rockpload_pause theme toast""".split())
# The Settings rows of these keys left, so the engine uses the default: live match stats on, the
# overlay background at OVERLAY_OPACITY_DEFAULT. An old config.yaml that holds one loads with no fault, the key has no
# effect, one info line per key and process names it, and no file is rewritten to drop it
RETIRED_TO_DEFAULT = {"live": "live match stats stay on",
                      "overlay_opacity": "the overlay background keeps its default"}


class ConfigError(Exception):
    """config.yaml is missing or invalid; the message is one console line."""


def default_data_dir() -> str:
    """data_dir when config.yaml has none, frozen.default_root() read at call time (the checkout
    in dev, %LOCALAPPDATA%\\Backpost\\data frozen)."""
    from backpost import frozen
    return str(frozen.default_root())


def data_dir_at(root) -> str | None:
    """Dev tools: the data_dir key of <root>/config.yaml (plain YAML read, no validation), None
    when the file or the key is missing or unreadable; never raises."""
    try:
        with open(os.path.join(str(root), "config.yaml"), encoding="utf-8-sig") as fh:
            data = yaml.safe_load(fh)
    except Exception:  # silent: the engine reports a config error itself
        return None
    value = data.get("data_dir") if isinstance(data, dict) else None
    return str(value).strip() if value and str(value).strip() else None


@dataclass
class Config:
    player_ids: list[str]
    demos_dir: str | None = None
    playlists: set[int] = field(default_factory=lambda: set(DEFAULT_PLAYLISTS))
    benchmark_overrides: dict[str, dict[int, float]] = field(default_factory=dict)
    stats_port: int = 49124  # The live stats port while TAStatsAPI.ini names no WebPort
    live_record: bool = False  # Record the raw Stats API stream of ranked matches (<data_dir>\live-streams)
    overlay: bool = True  # in-game post-game overlay
    overlay_hotkey_toggle: str = "ctrl+shift+f8"
    overlay_hotkey_report: str = "ctrl+shift+r"
    overlay_hotkey_lobby: str = "ctrl+shift+l"  # Shows or hides the pregame overlay during a ranked match
    lobby_overlay: bool = True  # Both teams over the game at the start of a ranked match
    # The lobby fades out in the kickoff countdown; off = it stays until the match ends
    lobby_hide_at_kickoff: bool = True
    lobby_records: str = "all_time"  # With and Vs scope on the lobby card: all_time, session, hidden
    lobby_pad: str = "off"  # Controller button for the lobby (lobby.PADS), default Not set
    sheet_pad: str = "off"  # The controller button that shows or hides the report sheet (lobby.PADS)
    report_pad: str = "off"  # The controller button that opens the match in Backpost (lobby.PADS)
    journal_enabled: bool = True  # Journal on/off; off = no reminder, no mark, no tab dot; entries stay
    journal_reminders: bool = True  # Show journal prompts over Rocket League
    # Esc pauses Free Play when the report opens; on by default; false = no key goes to the game
    pause_rl_on_sheet: bool = True
    show_session_on_close: bool = True  # Bring Backpost to the front when Rocket League closes
    display_scale: str | int = "auto"  # "auto" or an integer step 50..200 by 10
    replay_download_folder: str = "game"  # "game" (DemosEpic) or "backpost" (<data_dir>/replays)
    replay_download_dir: str | None = None  # Another folder for downloaded replays; null = use replay_download_folder
    ballchasing_token: str = field(default="", repr=False)
    data_dir: str = field(default_factory=default_data_dir)  # frozen.default_root() per Config
    corpus_budget_gb: float = 20
    backup_dir: str | None = None  # The backup folder the player chose; null = none (backup.target_dir)
    backup: bool | None = None  # true/false; null = a settings file from before 0.2.9 (backup.enabled)
    target_rank: str = "ssl"  # Whole rank key (rank_benchmarks.BAND_ORDER) that Session, Progress, Home and sheet compare toward
    psynet_build: dict | None = None  # {version, feature_set, build_secret} for a build not in psynet's table

    @property
    def player_id(self) -> str:
        """The first configured id (compatibility with the old scalar key); "" while no account is picked."""
        return self.player_ids[0] if self.player_ids else ""


class _FromStore:
    """The marker load() stores when config.yaml has no ballchasing_token: the DPAPI store is read on access.
    A class, so copy.deepcopy keeps it as is."""


class _LazyToken:
    """Config.ballchasing_token. A plain value reads as set; the _FromStore marker reads the DPAPI store
    (secrets.load_token) at each access, so a plain load never decrypts. Only the owner's rank tools read
    the token (tools/rank_pull.py, tools/medians_pull.py)."""
    _slot = "_ballchasing_token"

    def __get__(self, obj, owner=None):
        if obj is None:
            return ""
        value = obj.__dict__.get(self._slot, "")
        if value is _FromStore:
            from backpost import secrets as token_store
            return token_store.load_token()
        return value

    def __set__(self, obj, value) -> None:
        obj.__dict__[self._slot] = value


# The dataclass __init__ (default "") assigns through the descriptor; the field keeps repr=False
Config.ballchasing_token = _LazyToken()

# The keys that get no "unknown" line. In the file benchmark_overrides is `benchmarks`; player_id is the old form of
# player_ids; the player_* names are read by config_redact
KNOWN_KEYS = (frozenset(f.name for f in fields(Config)) - {"benchmark_overrides"} | OLD_KEYS | set(RETIRED_TO_DEFAULT)
              | {"benchmarks", "overlay_park_open", "player_id", "player_name", "player_names", "player_aliases"})
_KEY_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")

def _player_ids(data: dict, path) -> list[str]:
    """player_ids (list) or the old scalar player_id, as a list of strings. A missing or empty list is no error:
    the engine watches with no account until the player picks one on Setup."""
    raw = data.get("player_ids")
    if raw is None:
        raw = data.get("player_id")
    if isinstance(raw, (str, int)):
        raw = [raw]
    if not isinstance(raw, list):
        raw = []
    return [str(x).strip() for x in raw if x is not None and str(x).strip()]


# The config.yaml a first start writes. No account id, no path: the player picks the account on Setup. The backup key
# is always in it: a file without the key is from before 0.2.9, and backup.target_dir then looks for its copies.
_BOOTSTRAP = """\
# Backpost settings. Change them in the app (Settings), or here; the app checks every save.
# Your accounts, as Epic:<id>. Empty until you pick yourself on Setup after your first match.
player_ids: []
# demos_dir: the Rocket League replay folder; left out = the game's default folder.
# overlay: true       # the stats sheet over the game after a match
# backup: true copies the database, reports and settings to the backup folder each night.
# backup_dir: the backup folder. Choose it in the app: Setup, Backup folder.
backup: false
"""


def bootstrap_text() -> str:
    """The default config.yaml text (commented YAML; `player_ids: []`)."""
    return _BOOTSTRAP


def write_default(path: str | os.PathLike) -> bool:
    """Create `path` with bootstrap_text() only when no file is there (exclusive create, never an overwrite).
    True when it wrote the file; False when a file already exists."""
    try:
        with open(path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(bootstrap_text())
    except FileExistsError as exc:
        from backpost import logutil
        logutil.warn("config", exc, "default config.yaml not written, a file is there")
        return False
    return True


def _bool_flag(raw, path, key: str, default: bool = True) -> bool:
    """A true/false key (live, overlay, ...); a missing or null key means `default`."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    raise ConfigError(f"{path}: {key} must be true or false")


def _port(raw, path) -> int:
    """stats_port: an integer 1-65535; missing or null means 49124."""
    if raw is None:
        return 49124
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 < raw < 65536:
        raise ConfigError(f"{path}: stats_port must be a port number (TAStatsAPI.ini WebPort)")
    return raw


def _positive(raw, path, key: str, default: float) -> float:
    """corpus_budget_gb: a positive number; missing or null means the default."""
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
        raise ConfigError(f"{path}: {key} must be a positive number")
    return raw


# One YAML parse serves until the file changes. The key is the absolute path; an entry holds the file's bytes
# and their parse, and a call reuses the parse only when the bytes it reads now are the same. So an edit, a replace,
# a delete and a write in the same mtime tick with the same size all give a fresh parse at the next call, in this
# process and in the other (engine and app read the same file). A read or parse error is never stored. The stored
# parse is private to this module and never changed: load() builds a new Config (new lists, sets and dicts) each
# call, and the *_at readers only read it.
_PARSE_LOCK = threading.Lock()
_PARSED: dict[str, tuple[bytes, object]] = {}
_PARSED_MAX = 32  # distinct paths kept (tests use many); past this the cache starts again
_park_said = False  # the overlay_park_open line prints once per process
_retired_said: set[str] = set()  # The RETIRED_TO_DEFAULT keys whose line printed in this process
_unknown_said: set[str] = set()  # The unknown keys whose line printed in this process
_BOOTSTRAP_KEY = "<bootstrap config.yaml>"  # a missing file parses bootstrap_text() under this cache key


class _NamedText(io.StringIO):
    """The file's text with the path as `name`: a YAMLError names the file as a parse of the open file did."""

    def __init__(self, text: str, name) -> None:
        super().__init__(text, newline=None)  # newline=None: universal newlines, as open(..., encoding=) read it
        self.name = name


def _read_bytes(path) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _parse(path, raw: bytes):
    """yaml.safe_load of `raw` (the bytes of `path`), from the cache when the bytes are unchanged. Raises
    UnicodeDecodeError or yaml.YAMLError as open(path, encoding="utf-8") and safe_load did. Callers never mutate
    the result."""
    key = os.path.abspath(path)
    with _PARSE_LOCK:
        hit = _PARSED.get(key)
    if hit is not None and hit[0] == raw:
        return hit[1]
    text = raw.decode("utf-8")
    try:
        data = yaml.safe_load(_NamedText(text, path))
    except ValueError as exc:  # PyYAML lets a value's own error out, such as the date 2026-02-30
        raise yaml.YAMLError(str(exc)) from exc
    with _PARSE_LOCK:
        if len(_PARSED) >= _PARSED_MAX and key not in _PARSED:
            _PARSED.clear()
        _PARSED[key] = (raw, data)
    return data


def _yaml_at(path):
    """The parsed config.yaml at `path` for the *_at readers (shared: never mutate). Raises OSError,
    UnicodeDecodeError or yaml.YAMLError as their old open-and-parse did."""
    return _parse(path, _read_bytes(path))


# Rank comes only from automatic detection; old configs' my_rank_2v2 / my_rank_3v3 keys load and
# are ignored silently. Dark only; an old config's theme key loads and is ignored the same way.


def overlay_opacity_at(path: str | os.PathLike = "config.yaml") -> float:
    """The overlay background's opacity for the overlay's next sheet. Always
    OVERLAY_OPACITY_DEFAULT now the Settings slider left; an old overlay_opacity key has no effect (config.load names
    it once). `path` stays for the overlay's call."""
    return OVERLAY_OPACITY_DEFAULT


def _say_retired(data: dict) -> None:
    """One info line per RETIRED_TO_DEFAULT key the file holds, once per process (the engine's log)."""
    found = [key for key in RETIRED_TO_DEFAULT if key in data]
    if not found:
        return
    with _PARSE_LOCK:
        new = [key for key in found if key not in _retired_said]
        _retired_said.update(new)
    from backpost import logutil
    for key in new:
        logutil.emit(f"config: {key} retired; {RETIRED_TO_DEFAULT[key]} (key ignored)")


def _say_unknown(data: dict) -> None:
    """One line per key of the file that is no setting, once per process, so a typing mistake shows in the log.
    The line never holds the value: a wrong key can carry a token or a folder of the user. A key that does not look
    like a setting's name can be such a value itself, so its line does not name it."""
    names = {key if isinstance(key, str) and _KEY_NAME.fullmatch(key) else "" for key in data if key not in KNOWN_KEYS}
    with _PARSE_LOCK:
        new = sorted(names - _unknown_said)
        _unknown_said.update(new)
    from backpost import logutil
    for name in new:
        logutil.emit(f"config: unknown key {name} (key ignored)" if name
                     else "config: a line that is no setting (line ignored)")


def _hotkey(raw, path, key: str, default: str) -> str:
    """overlay_hotkey_*: "ctrl+shift+f8" style; missing or null means the default. "off" or "Not set" (any case;
    a bare `off` reads as False) is a key that is not set, held as "off" (hotkeys.OFF)."""
    if raw is None:
        return default
    from backpost.hotkeys import OFF, is_not_set
    if is_not_set(raw):
        return OFF
    from backpost.overlay import parse_hotkey
    try:
        parse_hotkey(raw)
    except ValueError:
        raise ConfigError(f"{path}: {key} must look like ctrl+shift+f8") from None
    return str(raw)


def _pad(raw, path, key="lobby_pad") -> str:
    """lobby_pad, sheet_pad, report_pad: any digital button in lobby.PADS (or "off"/"Not set"); missing or null means
    "off" (default Not set)."""
    from backpost.lobby import DEFAULT_PAD, PADS, normalize_pad
    if raw is None:
        return DEFAULT_PAD
    normalized = normalize_pad(raw)
    if normalized is None:
        raise ConfigError(f"{path}: {key} must be one of {', '.join(PADS)}")
    return normalized


def _lobby_records(raw) -> str:
    """lobby_records: 'all_time', 'session', or 'hidden'; missing, boolean, or unknown falls back to 'all_time'."""
    from backpost.lobby import normalize_records
    return normalize_records(raw)


def _target_rank(raw) -> str:
    """target_rank: a whole rank in rank_benchmarks.BAND_ORDER; missing or unknown falls back to 'ssl'."""
    from backpost import rank_benchmarks
    return rank_benchmarks.normalize_target_rank(raw)


def _is_target_rank(value) -> bool:
    from backpost import rank_benchmarks
    return isinstance(value, str) and value in rank_benchmarks.BAND_ORDER


def target_rank_at(path: str | os.PathLike = "config.yaml") -> str:
    """target_rank read fresh from config.yaml; returns 'ssl' when missing, unreadable or invalid. Never raises."""
    from backpost import logutil, rank_benchmarks
    try:
        data = _yaml_at(path) or {}
        raw = data.get("target_rank") if isinstance(data, dict) else None
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logutil.warn("config", exc, "target_rank not read, ssl", once=f"config.target_rank.{type(exc).__name__}")
        return rank_benchmarks.DEFAULT_TARGET_RANK
    return rank_benchmarks.normalize_target_rank(raw)


def lobby_at(path: str | os.PathLike = "config.yaml") -> dict:
    """{"on", "hide_at_kickoff", "pad", "sheet_pad", "records"} read fresh from config.yaml for the overlay's lobby
    (the sheet's button rides along); each key that is missing or invalid takes its default. Never raises."""
    from backpost.lobby import DEFAULT_SETTINGS
    try:
        data = _yaml_at(path) or {}
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError, yaml.YAMLError):  # silent: the defaults (the engine reports a bad file)
        data = {}
    out = dict(DEFAULT_SETTINGS)
    for key, name, read in (("on", "lobby_overlay", lambda v: _bool_flag(v, path, "lobby_overlay")),
                            ("hide_at_kickoff", "lobby_hide_at_kickoff",
                             lambda v: _bool_flag(v, path, "lobby_hide_at_kickoff")),
                            ("pad", "lobby_pad", lambda v: _pad(v, path)),
                            ("sheet_pad", "sheet_pad", lambda v: _pad(v, path, "sheet_pad")),
                            ("records", "lobby_records", _lobby_records)):
        try:
            out[key] = read(data.get(name))
        except ConfigError:  # silent: an invalid key: its default (config.load names it)
            pass
    return out


def sheet_pad_at(path: str | os.PathLike = "config.yaml") -> str:
    """The sheet's controller button (lobby.PADS key) read fresh from config.yaml; "off" when the file or the key
    is missing or invalid. Never raises."""
    return lobby_at(path)["sheet_pad"]


def report_pad_at(path: str | os.PathLike = "config.yaml") -> str:
    """The open-in-app controller button (lobby.PADS key) read fresh from config.yaml; "off" when the file or the
    key is missing or invalid. Never raises."""
    from backpost import logutil
    from backpost.lobby import DEFAULT_PAD
    try:
        data = _yaml_at(path) or {}
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logutil.warn("config", exc, "report_pad not read, off", once=f"config.report_pad.{type(exc).__name__}")
        return DEFAULT_PAD
    try:
        return _pad(data.get("report_pad"), path, "report_pad")
    except ConfigError as exc:
        logutil.warn("config", exc, "report_pad invalid, off", once="config.report_pad.invalid")
        return DEFAULT_PAD


def journal_at(path: str | os.PathLike = "config.yaml") -> dict:
    """{"enabled", "reminders"} read fresh from config.yaml for the journal tracker; each missing or invalid key
    takes its default (True). Never raises."""
    from backpost import logutil
    out = {"enabled": True, "reminders": True}
    try:
        data = _yaml_at(path) or {}
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logutil.warn("config", exc, "journal settings not read, on", once=f"config.journal.{type(exc).__name__}")
        return out
    for key, name in (("enabled", "journal_enabled"), ("reminders", "journal_reminders")):
        try:
            out[key] = _bool_flag(data.get(name), path, name, True)
        except ConfigError as exc:
            logutil.warn("config", exc, f"{name} invalid, on", once=f"config.{name}.invalid")
    return out


def pause_rl_at(path: str | os.PathLike = "config.yaml") -> bool:
    """pause_rl_on_sheet read fresh from config.yaml for the overlay's next sheet; True when the file is
    missing or the key is missing or null in a file `load` accepts (an empty or comment-only file included); False when
    the file is unreadable, not valid YAML, or refused by `load` for any reason. Read at every sheet open, so each cause
    logs one line per process (a `once` key per error type). Never raises."""
    from backpost import logutil
    try:
        _yaml_at(path)
    except FileNotFoundError as exc:
        logutil.warn("config", exc, "pause_rl_on_sheet not read, on", once="config.pause_rl.FileNotFoundError")
        return True
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logutil.warn("config", exc, "pause_rl_on_sheet not read, off", once=f"config.pause_rl.{type(exc).__name__}")
        return False
    try:
        return load(path).pause_rl_on_sheet
    except ConfigError as exc:
        logutil.warn("config", exc, "pause_rl_on_sheet invalid, off", once="config.pause_rl.invalid")
        return False


REPLAY_DOWNLOAD_FOLDERS = ("game", "backpost")


def _replay_download_folder(raw, path) -> str:
    """replay_download_folder: 'game' (default) or 'backpost'; missing or null means 'game'."""
    if raw is None or raw == "":
        return "game"
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in REPLAY_DOWNLOAD_FOLDERS:
            return val
    raise ConfigError(f"{path}: replay_download_folder must be game or backpost")


def _replay_download_dir(raw, path) -> str | None:
    """replay_download_dir: another folder for downloaded replays; missing, null or blank means None."""
    if raw is None:
        return None
    if isinstance(raw, str):
        val = raw.strip()
        return val or None
    raise ConfigError(f"{path}: replay_download_dir must be a folder path")


def show_session_on_close_at(path: str | os.PathLike = "config.yaml") -> bool:
    """show_session_on_close read fresh from config.yaml; True when missing or unreadable. Never raises."""
    from backpost import logutil
    try:
        data = _yaml_at(path) or {}
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logutil.warn("config", exc, "show_session_on_close not read, on",
                     once=f"config.show_session_on_close.{type(exc).__name__}")
        return True
    try:
        return _bool_flag(data.get("show_session_on_close"), path, "show_session_on_close", True)
    except ConfigError as exc:
        logutil.warn("config", exc, "show_session_on_close invalid, on", once="config.show_session_on_close.invalid")
        return True


def _display_scale(raw, path) -> str | int:
    """display_scale: 'auto' or an integer step 50..200 in steps of 10; missing or null means 'auto'."""
    from backpost import display_scale
    if raw is None:
        return display_scale.SCALE_AUTO
    try:
        return display_scale.parse_scale(raw)
    except ValueError:
        raise ConfigError(f"{path}: display_scale must be auto or a step from 50 to 200") from None


def display_scale_at(path: str | os.PathLike = "config.yaml") -> str | int:
    """display_scale read fresh from config.yaml; 'auto' when the file is missing, unreadable,
    not valid YAML, or refused by `load` for any reason. Never raises."""
    from backpost import logutil
    from backpost.display_scale import SCALE_AUTO
    try:
        _yaml_at(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logutil.warn("config", exc, "display_scale not read, auto",
                     once=f"config.display_scale.{type(exc).__name__}")
        return SCALE_AUTO
    try:
        return load(path).display_scale
    except ConfigError as exc:
        logutil.warn("config", exc, "display_scale invalid, auto", once="config.display_scale.invalid")
        return SCALE_AUTO


def hotkeys_at(path: str | os.PathLike = "config.yaml") -> dict | None:
    """{"toggle", "report"} bindings read fresh from config.yaml for the engine's re-register; None when the file
    cannot be read or a binding is invalid (the engine keeps its chords). Never raises."""
    try:
        data = _yaml_at(path) or {}
        data = data if isinstance(data, dict) else {}
        return {"toggle": _hotkey(data.get("overlay_hotkey_toggle"), path, "overlay_hotkey_toggle", "ctrl+shift+f8"),
                "report": _hotkey(data.get("overlay_hotkey_report"), path, "overlay_hotkey_report", "ctrl+shift+r"),
                "lobby": _hotkey(data.get("overlay_hotkey_lobby"), path, "overlay_hotkey_lobby", "ctrl+shift+l")}
    except (OSError, ValueError, yaml.YAMLError, ConfigError) as exc:
        print(f"config: hotkeys not read ({type(exc).__name__})", flush=True)
        return None


_BUILD_KEYS = {"version", "feature_set", "build_secret"}


def _psynet_build(raw, path) -> dict | None:
    """psynet_build: null or {version, feature_set, build_secret} (64-character hex secret)."""
    if raw is None:
        return None
    bad = ConfigError(f"{path}: psynet_build must be {{version, feature_set, build_secret}} "
                      "with a 64-character hex build_secret")
    if not isinstance(raw, dict) or set(raw) != _BUILD_KEYS:
        raise bad
    out = {k: str(raw[k]).strip() for k in ("version", "feature_set", "build_secret")}
    if (not re.fullmatch(r"\d+(?:\.\d+)+", out["version"]) or not out["feature_set"]
            or re.search(r"\s", out["feature_set"]) or not re.fullmatch(r"[0-9a-fA-F]{64}", out["build_secret"])):
        raise bad
    return out


# The default before Ranked 1v1 joined. No form, first start or setup step writes `playlists` (the bootstrap
# text has no such key; app_settings.FORM_KEYS lacks it; the Advanced text editor left), so a stored list equal
# to it is the old example's default, not a choice: it reads as today's DEFAULT_PLAYLISTS.
OLD_DEFAULT_PLAYLISTS = frozenset({11, 13})


def _playlists(raw) -> set[int]:
    """config.yaml's playlists as a set of ids: missing or empty, or exactly OLD_DEFAULT_PLAYLISTS, gives
    DEFAULT_PLAYLISTS; any other list stays as written."""
    found = {int(p) for p in raw} if raw else set()
    return set(DEFAULT_PLAYLISTS) if not found or found == OLD_DEFAULT_PLAYLISTS else found


def _reads(read, *args):
    """The check of one value by the reader load() uses for it, which raises ConfigError."""
    return lambda value: read(value, EXAMPLE_FILE, *args)


def _shaped(fits):
    """A check for a setting that load() turns into text or a default when its value has another shape."""
    def check(value) -> None:
        if value is not None and not fits(value):
            raise ConfigError(f"{EXAMPLE_FILE} shows the shape of this setting")
    return check


def _is_text(value) -> bool:
    return isinstance(value, str)


def _is_whole(value) -> bool:
    return isinstance(value, (int, str)) and str(value).strip().isdigit()


def _is_ids(value) -> bool:
    return all(item is None or isinstance(item, (int, str)) for item in (value if isinstance(value, list) else [value]))


def _is_scope(value) -> bool:
    from backpost.lobby import RECORDS_SCOPES
    return isinstance(value, str) and value.strip().lower() in RECORDS_SCOPES


def _is_benchmarks(value) -> bool:
    return isinstance(value, dict) and all(
        isinstance(metric, str) and isinstance(per_playlist, dict)
        and all(_is_whole(playlist) and isinstance(number, (int, float)) for playlist, number in per_playlist.items())
        for metric, per_playlist in value.items())


# The keys of config.yaml that go into a backup, which a cloud service or a network folder can hold, each with the check
# of its value (ConfigError refuses it). load() is no such check: it ignores a mapping under lobby_records, say, and
# that mapping can hold a token. ballchasing_token and psynet_build hold secrets and are never here.
COPIED = {
    "player_id": _shaped(_is_ids), "player_ids": _shaped(_is_ids),
    **dict.fromkeys(("demos_dir", "data_dir", "backup_dir", "replay_download_dir"), _shaped(_is_text)),
    "playlists": _shaped(lambda value: isinstance(value, list) and all(map(_is_whole, value))),
    "benchmarks": _shaped(_is_benchmarks),
    "lobby_records": _shaped(_is_scope),
    "target_rank": _shaped(_is_target_rank),
    **dict.fromkeys(("live_record", "overlay", "lobby_overlay", "lobby_hide_at_kickoff", "journal_enabled",
                     "journal_reminders", "pause_rl_on_sheet", "backup", "show_session_on_close"),
                    _reads(_bool_flag, "")),
    **dict.fromkeys(("overlay_hotkey_toggle", "overlay_hotkey_report", "overlay_hotkey_lobby"),
                    _reads(_hotkey, "", "")),
    **dict.fromkeys(("lobby_pad", "sheet_pad", "report_pad"), _reads(_pad)),
    "stats_port": _reads(_port),
    "corpus_budget_gb": _reads(_positive, "", 20),
    "display_scale": _reads(_display_scale),
    "replay_download_folder": _reads(_replay_download_folder),
}


def load(path: str | os.PathLike = "config.yaml", quiet: bool = False, required: bool = False) -> Config:
    """config.yaml as a Config. A missing file loads as bootstrap_text() (no account yet); nothing is written
    here (the app writes the file at its first start, config.write_default). With `required` a missing file
    is a ConfigError.
    The YAML parse is cached by the file's bytes (_parse) and the token is read only on access (_LazyToken), so
    a call on an unchanged file reads the file and builds a new Config; each caller gets its own object."""
    global _park_said
    try:
        try:
            raw = _read_bytes(path)
        except OSError:
            if required or os.path.exists(path):
                raise
            raw = None  # No file yet
        data = (_parse(_BOOTSTRAP_KEY, bootstrap_text().encode("utf-8")) if raw is None
                else _parse(path, raw)) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}".replace("\n", " ")) from exc
    except (OSError, UnicodeDecodeError) as exc:  # Exit 2 and Settings, not a crash loop
        raise ConfigError(f"{path} could not be read: {exc} (save it as UTF-8)".replace("\n", " ")) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must be a mapping of keys (see {EXAMPLE_FILE})")
    player_ids = _player_ids(data, path)
    # OLD_KEYS load and are ignored with no line; `data` is the shared parse and is never changed here
    if not quiet and "overlay_park_open" in data:  # Park-to-open is gone; the key is ignored (one line per process)
        with _PARSE_LOCK:
            say, _park_said = not _park_said, True
        if say:
            print("config: overlay_park_open retired; the sheet opens by the chord only (key ignored)", flush=True)
    if not quiet:
        _say_retired(data)  # live, overlay_opacity: read, ignored, named once
        _say_unknown(data)
    try:
        overrides = {}
        for metric, per_playlist in (data.get("benchmarks") or {}).items():
            if not isinstance(per_playlist, dict):
                raise ConfigError(f"{path}: benchmarks.{metric} must be {{playlist_id: value}}")
            overrides[str(metric)] = {int(pl): float(v) for pl, v in per_playlist.items()}
        playlists = data.get("playlists")
        token = str(data.get("ballchasing_token") or "")
        if not token.strip():  # The token lives in the DPAPI store, not in config.yaml: read on access
            token = _FromStore
        cfg = Config(
            player_ids=player_ids,
            demos_dir=str(data["demos_dir"]) if data.get("demos_dir") else None,
            playlists=_playlists(playlists),
            benchmark_overrides=overrides,
            stats_port=_port(data.get("stats_port"), path),
            live_record=_bool_flag(data.get("live_record"), path, "live_record", False),
            overlay=_bool_flag(data.get("overlay", True), path, "overlay"),
            overlay_hotkey_toggle=_hotkey(data.get("overlay_hotkey_toggle"), path, "overlay_hotkey_toggle",
                                          "ctrl+shift+f8"),
            overlay_hotkey_report=_hotkey(data.get("overlay_hotkey_report"), path, "overlay_hotkey_report",
                                          "ctrl+shift+r"),
            overlay_hotkey_lobby=_hotkey(data.get("overlay_hotkey_lobby"), path, "overlay_hotkey_lobby",
                                         "ctrl+shift+l"),
            lobby_overlay=_bool_flag(data.get("lobby_overlay"), path, "lobby_overlay", True),
            lobby_hide_at_kickoff=_bool_flag(data.get("lobby_hide_at_kickoff"), path, "lobby_hide_at_kickoff", True),
            lobby_records=_lobby_records(data.get("lobby_records")),
            lobby_pad=_pad(data.get("lobby_pad"), path),
            sheet_pad=_pad(data.get("sheet_pad"), path, "sheet_pad"),
            report_pad=_pad(data.get("report_pad"), path, "report_pad"),
            journal_enabled=_bool_flag(data.get("journal_enabled"), path, "journal_enabled", True),
            journal_reminders=_bool_flag(data.get("journal_reminders"), path, "journal_reminders", True),
            pause_rl_on_sheet=_bool_flag(data.get("pause_rl_on_sheet"), path, "pause_rl_on_sheet", True),
            show_session_on_close=_bool_flag(data.get("show_session_on_close"), path, "show_session_on_close", True),
            display_scale=_display_scale(data.get("display_scale"), path),
            replay_download_folder=_replay_download_folder(data.get("replay_download_folder"), path),
            replay_download_dir=_replay_download_dir(data.get("replay_download_dir"), path),
            ballchasing_token=token,
            data_dir=str(data.get("data_dir") or default_data_dir()),
            corpus_budget_gb=_positive(data.get("corpus_budget_gb"), path, "corpus_budget_gb", 20),
            psynet_build=_psynet_build(data.get("psynet_build"), path),
            backup_dir=(str(data["backup_dir"]).strip() or None) if data.get("backup_dir") else None,
            backup=_bool_flag(data.get("backup"), path, "backup", None),
            target_rank=_target_rank(data.get("target_rank")),
        )
        cfg._source_path = os.fspath(path)
        return cfg
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ConfigError(f"{path}: invalid value: {exc}") from exc
