"""Replay folder resolution."""
from __future__ import annotations

import ctypes
import os
import sys
import uuid
from pathlib import Path

FOLDERID_DOCUMENTS = "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
TAGAME_SUBDIR = Path("My Games") / "Rocket League" / "TAGame"
EPIC_DEMOS = "DemosEpic"  # The Epic version's replay folder under TAGAME_SUBDIR


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def _replica_documents_dir() -> Path:
    """Documents folder under BACKPOST_REPLICA=1: <USERPROFILE>\\Documents when USERPROFILE is absolute.
    Never calls SHGetKnownFolderPath (which returns the owner's real redirected Documents folder)."""
    profile = (os.environ.get("USERPROFILE") or "").strip()
    if profile:
        base = Path(profile)
        if base.is_absolute():
            return base / "Documents"
    raise OSError("BACKPOST_REPLICA=1 requires an absolute USERPROFILE")


def documents_dir() -> Path:
    """Windows Documents known folder (follows OneDrive redirection); ~/Documents elsewhere.
    Under BACKPOST_REPLICA=1, returns <USERPROFILE>\\Documents without calling SHGetKnownFolderPath."""
    if os.environ.get("BACKPOST_REPLICA") == "1":
        return _replica_documents_dir()
    if sys.platform != "win32":
        return Path.home() / "Documents"
    guid = _GUID.from_buffer_copy(uuid.UUID(FOLDERID_DOCUMENTS).bytes_le)
    out = ctypes.c_wchar_p()
    hr = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
    try:
        if hr != 0 or not out.value:
            raise OSError(f"SHGetKnownFolderPath(Documents) failed: HRESULT {hr & 0xFFFFFFFF:#010x}")
        return Path(out.value)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)


def demos_dir(cfg) -> Path:
    """cfg.demos_dir if set, else Documents/My Games/Rocket League/TAGame/DemosEpic. The Epic version's folder
    only; another folder of that tree (an old install's) is never taken."""
    if getattr(cfg, "demos_dir", None):
        return Path(cfg.demos_dir)
    return documents_dir() / TAGAME_SUBDIR / EPIC_DEMOS
