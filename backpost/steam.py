"""Detect a Steam install of Rocket League, for one purpose only: Backpost works with the Epic Games version
only, and a PC with only the Steam version gets one state that says so (app_settings.steam_only). Nothing else reads a
Steam install. Reads only (the registry and Steam's own text files); never raises; never starts Steam and never goes on
the network.

Steam's root comes from HKCU\\Software\\Valve\\Steam "SteamPath", else HKLM\\SOFTWARE\\WOW6432Node\\Valve\\Steam
"InstallPath". Its libraries are listed in <root>\\steamapps\\libraryfolders.vdf (the "path" values; the root itself is
always one). The install is the library that holds steamapps\\appmanifest_<RL_STEAM_APP_ID>.acf, joined with
steamapps\\common\\<installdir> of that manifest, when that folder exists."""
from __future__ import annotations

import os
import re
from pathlib import Path

from backpost import brand
from backpost import fsutil
from backpost.logutil import warn

DISABLE_ENV = "BACKPOST_NO_STEAM_REG"  # "1": steam_root reads no registry (the test suite sets it; a steam test clears it)
# Backpost's own Setup sentence for a PC with only the Steam version
EPIC_ONLY_TEXT = f"{brand.NAME} works with the Epic Games version of Rocket League only."

# Rocket League's Steam app id (not verified against a local Steam install): keep it here only.
RL_STEAM_APP_ID = 252950
DEFAULT_INSTALLDIR = "rocketleague"

_HKCU_KEY = r"Software\Valve\Steam"
_HKLM_KEY = r"SOFTWARE\WOW6432Node\Valve\Steam"
# One VDF token: a quoted string (with \" and \\ escapes), or a brace
_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])')


def _reg_value(hive_name: str, key: str, name: str) -> str | None:
    """One string value of the registry, read only; None when winreg, the key or the value is missing."""
    try:
        import winreg
    except ImportError as exc:  # not Windows
        warn("steam", exc, "winreg", once="steam-winreg")
        return None
    try:
        with winreg.OpenKey(getattr(winreg, hive_name), key) as handle:
            value, _kind = winreg.QueryValueEx(handle, name)
    except FileNotFoundError:  # silent: normal on an Epic-only PC when the Steam key or value does not exist
        return None
    except OSError as exc:
        warn("steam", exc, f"registry {hive_name} {name}", once=f"steam-reg-{hive_name}")
        return None
    return value if isinstance(value, str) and value.strip() else None


def steam_root() -> Path | None:
    """Steam's folder from the registry (HKCU SteamPath, else HKLM InstallPath), or None. Never raises.
    None at once while DISABLE_ENV is set (the test suite sets it; a steam test clears it)."""
    if os.environ.get(DISABLE_ENV):
        return None
    try:
        for hive, key, name in (("HKEY_CURRENT_USER", _HKCU_KEY, "SteamPath"),
                                ("HKEY_LOCAL_MACHINE", _HKLM_KEY, "InstallPath")):
            value = _reg_value(hive, key, name)
            if value:
                return Path(value.strip())
    except Exception as exc:
        warn("steam", exc, "Steam root")
    return None


def parse_vdf(text: str) -> dict:
    """A tolerant reader of Valve's KeyValues text: quoted keys and values, nested braces. Keys keep their case;
    an unclosed block ends at the end of the text; a stray token is skipped."""
    root: dict = {}
    stack = [root]
    key = None
    for m in _TOKEN.finditer(text):
        quoted, brace = m.group(1), m.group(2)
        if brace == "{":
            child: dict = {}
            if key is not None:
                stack[-1][key] = child
            stack.append(child)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        elif key is None:
            key = quoted.replace('\\"', '"').replace("\\\\", "\\")
        else:
            stack[-1][key] = quoted.replace('\\"', '"').replace("\\\\", "\\")
            key = None
    return root


def _read_vdf(path: Path) -> dict:
    try:
        return parse_vdf(path.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        warn("steam", exc, f"read {path.name}", once=f"steam-read-{path.name}")
        return {}


def _paths(node) -> list[str]:
    """Every "path" value under `node`, depth first."""
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, str) and k.lower() == "path":
                found.append(v)
            elif isinstance(v, dict):
                found.extend(_paths(v))
    return found


def library_folders(root) -> list[Path]:
    """The root itself, then each library "path" of <root>\\steamapps\\libraryfolders.vdf (no repeats). Never raises."""
    if root is None:
        return []
    root = Path(root)
    out = [root]
    try:
        for raw in _paths(_read_vdf(root / "steamapps" / "libraryfolders.vdf")):
            p = Path(raw)
            if raw.strip() and all(str(p).lower() != str(q).lower() for q in out):
                out.append(p)
    except Exception as exc:
        warn("steam", exc, "library folders")
    return out


def install(root=None) -> Path | None:
    """Rocket League's folder in a Steam library, or None. `root`: Steam's folder (None: steam_root()). Never raises."""
    try:
        root = steam_root() if root is None else Path(root)
        for lib in library_folders(root):
            manifest = lib / "steamapps" / f"appmanifest_{RL_STEAM_APP_ID}.acf"
            if not fsutil.is_file(manifest):
                continue
            state = _read_vdf(manifest)
            app = next((v for k, v in state.items() if k.lower() == "appstate" and isinstance(v, dict)), state)
            installdir = next((v for k, v in app.items() if k.lower() == "installdir" and isinstance(v, str)), "")
            folder = lib / "steamapps" / "common" / (installdir.strip() or DEFAULT_INSTALLDIR)
            if fsutil.is_dir(folder):
                return folder
    except Exception as exc:
        warn("steam", exc, "Steam install check")
    return None
