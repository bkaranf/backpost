"""The in-game hotkeys as the player binds them on Setup and Settings.

The bindings live in config.yaml (overlay_hotkey_toggle, overlay_hotkey_report and overlay_hotkey_lobby;
config.load reads them). This module holds the binding rules and the text of each refusal; Api.apply_bindings saves
a change without asking Windows. The engine reads a saved change from config.yaml and registers it again at once
(overlay.Overlay._rebind_keys); its register pass decides whether Windows gave the chord to Backpost.
"""
from __future__ import annotations

from backpost import brand

DEFAULTS = {"toggle": "ctrl+shift+f8", "report": "ctrl+shift+r", "lobby": "ctrl+shift+l"}
CONFIG_KEYS = {"toggle": "overlay_hotkey_toggle", "report": "overlay_hotkey_report", "lobby": "overlay_hotkey_lobby"}
WHAT = {"toggle": "shows or hides the report sheet", "report": f"opens the match in {brand.NAME}",
        "lobby": "shows or hides the pregame overlay"}
_MOD_ORDER = ("ctrl", "alt", "shift")
_MOD_NAMES = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift"}
_WIN_NAMES = ("win", "meta", "os", "super", "windows")
MOUSE_BUTTONS = {"mouse3": 0x04, "mouse4": 0x05, "mouse5": 0x06}  # VK_MBUTTON, VK_XBUTTON1, VK_XBUTTON2

BAD_KEY = "Use a letter, a digit or a key from F1 to F24."
NO_MODIFIER = "Add Ctrl, Alt or Shift, or use a key from F1 to F24."
NO_WIN = f"{brand.NAME} can't use the Windows key. Use Ctrl, Alt or Shift."
CONFLICT = "{chord} already {what}. Pick other keys."
# A key slot may be "not set": stored "off" in config.yaml (like a controller button), never registered
OFF = "off"
NOT_SET = "Not set"
_OFF_NAMES = ("off", "not set", "not_set")
# The reasons of the Apply answer's "saved" and "taken" slots (the taken text is the Settings page's own line)
SAVED_WAITING = "Works when Rocket League runs."
TAKEN = ("Another program held {chord} the last time Rocket League started, so " + brand.NAME
         + " could not use it. Close that program, or pick other keys with Change.")


def is_function_key(key: str) -> bool:
    return len(key) > 1 and key[0] == "f" and key[1:].isdigit() and 1 <= int(key[1:]) <= 24


def is_not_set(spec) -> bool:
    """Whether `spec` is a not-set key: "off", "Not set" (any case) or False (a hand-written bare `off`, which
    YAML reads as False). An empty spec is not "not set" here: `normalize` keeps refusing it."""
    return spec is False or str(spec if spec is not None else "").strip().lower() in _OFF_NAMES


def is_mouse(spec) -> bool:
    """Whether `spec` names an allowed mouse button (mouse3, mouse4, mouse5; never left or right click)."""
    return str(spec or "").strip().lower() in MOUSE_BUTTONS


def normalize(spec) -> tuple[str | None, str | None]:
    """(canonical chord "ctrl+alt+shift+k" or "mouse4", None) for a binding the rules allow, else (None, refusal).
    Rules: Ctrl, Alt or Shift plus a letter or a digit, or F1-F24 with or without them, or bare mouse3..mouse5;
    no Windows key; no left/right mouse click; no other key (Esc, Enter, Tab, Space, arrows)."""
    parts = [p.strip().lower() for p in str(spec or "").split("+") if p.strip()]
    if not parts:
        return None, BAD_KEY
    if len(parts) == 1 and parts[0] in MOUSE_BUTTONS:
        return parts[0], None
    if any(p in _WIN_NAMES for p in parts):
        return None, NO_WIN
    key, mods = parts[-1], set()
    for p in parts[:-1]:
        if p not in _MOD_NAMES:
            return None, BAD_KEY
        mods.add(_MOD_NAMES[p])
    if key in _MOD_NAMES:
        return None, BAD_KEY
    function = is_function_key(key)
    if not function and not (len(key) == 1 and key.isascii() and key.isalnum()):
        return None, BAD_KEY
    if not function and not mods:
        return None, NO_MODIFIER
    return "+".join([m for m in _MOD_ORDER if m in mods] + [key]), None


def shown(spec) -> str:
    """"ctrl+shift+f8" -> "Ctrl+Shift+F8" (the keycaps' names, debrief.format_hotkey); "Not set" for a not-set key."""
    from backpost.debrief import format_hotkey
    if is_not_set(spec):
        return NOT_SET
    return "+".join(format_hotkey(spec))


def same(a, b) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()
