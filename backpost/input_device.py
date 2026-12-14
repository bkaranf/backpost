"""The last input device, so the hints over the game name one option: the controller button when the
controller was used last, else the key (`"keyboard"` means keyboard or mouse).

While Rocket League runs (the overlay's own check) a poll asks four times a second:
- XInput: did a controller button or trigger change on one of the four pads? (`wButtons` and the two triggers as
  pressed or not; the sticks never count, so `dwPacketNumber`, which a stick move also moves, is not read);
- Windows: did the time of the last keyboard or mouse input change (GetLastInputInfo)?
The one that changed is the device. No key and no button content is kept, and no input hook is used.

The device is stored in `input-device.json` in the app's state folder (frozen.state_dir()), written on a change
only, and read at start: before any input the stored device decides; with nothing stored, `"keyboard"`.

Backpost's own Esc press (the host's Free Play pause, backpost/debriefwin.py) moves the Windows last-input time.
The overlay calls `quiet()` when it queues a `sheet`, `hide` or `pill` op, or an `rl` op with "resume" (the host's
deferred resume Esc): for QUIET_S after it a change of that time is taken into the baseline and does not count. The
action's own trigger sets the device first (`set`): a Backpost hotkey sets "keyboard", a Backpost controller button
"controller".

BACKPOST_INPUT_DEVICE ("controller" or "keyboard") fixes the device: no poll runs and no file is read or written. The
test suite and the replica set it."""
from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
from pathlib import Path

from backpost.debriefwin import ESC_ACK_S, HANDBACK_WAIT_S, MODIFIER_WAIT_S, REVEAL_SETTLE_S
from backpost.logutil import warn

CONTROLLER, KEYBOARD = "controller", "keyboard"
DEVICES = (CONTROLLER, KEYBOARD)
ENV = "BACKPOST_INPUT_DEVICE"
FILE_NAME = "input-device.json"
POLL_S = 0.25  # four times a second: a hint follows the hand within about 0.3 s
IDLE_S = 1.0  # the wait between checks while Rocket League does not run
EMPTY_S = 2.0  # an empty pad slot is tried again only this often (XInput is slow on empty slots)
# After a sheet, hide or pill op (or an `rl` resume op) the last-input time does not count for QUIET_S: the host's
# worst case before its own Esc, from the host's own waits, plus QUIET_MARGIN_S. Opening a sheet over Free Play: the
# paint wait of the reveal, the settle, then the wait for released modifiers, then the pause Esc (debriefwin.py
# _dispatch "sheet", _reveal, _pause_rl). Closing: the Esc hotkey release, the focus hand-back, the modifier wait, then
# the resume Esc (_give_back_focus, _esc_arm, _resume_rl).
PAINT_WAIT_S = 3.0  # debriefwin._Host._reveal: "deadline = time.monotonic() + 3", a literal there (pinned by a test)
QUIET_MARGIN_S = 1.5
QUIET_S = max(PAINT_WAIT_S + REVEAL_SETTLE_S + MODIFIER_WAIT_S,
              ESC_ACK_S + HANDBACK_WAIT_S + MODIFIER_WAIT_S) + QUIET_MARGIN_S  # 5.55 s
TRIGGER_PRESSED = 30  # XINPUT_GAMEPAD_TRIGGER_THRESHOLD: a trigger above it is pressed
CHANGED_LINE = "input: device {device}"


def normalize(value) -> str:
    """Any value: "controller" stays, everything else is "keyboard"."""
    return CONTROLLER if value == CONTROLLER else KEYBOARD


def fixed() -> str | None:
    """The device BACKPOST_INPUT_DEVICE fixes, or None when it is not set to one of the two values."""
    value = str(os.environ.get(ENV) or "").strip().lower()
    return value if value in DEVICES else None


def state_path() -> Path:
    from backpost import frozen
    return frozen.state_dir() / FILE_NAME


def read_stored(path: Path | None = None) -> str:
    """The stored device; "keyboard" with no file or a file that does not read."""
    path = state_path() if path is None else Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:  # silent: nothing stored yet, the key is the hint
        return KEYBOARD
    except (OSError, ValueError) as exc:
        warn("input", exc, "stored device not read, keyboard", once="input-device-read")
        return KEYBOARD
    return normalize(data.get("device")) if isinstance(data, dict) else KEYBOARD


def write_stored(device: str, path: Path | None = None) -> None:
    """{"device": "controller" | "keyboard"}, written whole (a temp file, then a replace). Never raises."""
    path = state_path() if path is None else Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"device": normalize(device)}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        warn("input", exc, "device not stored", once="input-device-write")


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_ulong)]


def _last_input():
    """A callable() -> the Windows last-input tick (GetLastInputInfo), or None when it cannot be read."""
    if sys.platform != "win32":
        return None
    try:
        fn = ctypes.WinDLL("user32", use_last_error=True).GetLastInputInfo
    except (OSError, AttributeError) as exc:
        warn("input", exc, "GetLastInputInfo")
        return None
    fn.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
    fn.restype = ctypes.c_int

    def read():
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        return int(info.dwTime) if fn(ctypes.byref(info)) else None
    return read


class DeviceWatch:
    """The last input device. `wanted()`: the poll reads only while it is true (Rocket League runs); `on_change(device)`
    is called on the poll's thread (or the caller's, for `set`) after each change, so it only posts. `get_state`: an
    XInputGetState (backpost.lobby._xinput); `last_input`: a callable() -> the last-input tick; `path`: the stored file.
    """

    def __init__(self, wanted=None, on_change=None, get_state=None, last_input=None, path=None, clock=time.monotonic):
        self.wanted = wanted or (lambda: True)
        self.on_change = on_change or (lambda device: None)
        self.clock = clock
        self.path = path
        self.fixed = fixed()
        if get_state is None and self.fixed is None:
            from backpost import lobby
            get_state = lobby._xinput()
        self.get_state = get_state
        self.last_input = last_input if last_input is not None or self.fixed is not None else _last_input()
        self._device = self.fixed or read_stored(path)
        self._lock = threading.Lock()
        self._pads: list[tuple | None] = [None] * 4  # per slot: (buttons, left pressed, right pressed) last read
        self._empty_until = [0.0] * 4
        self._tick = None  # the last-input tick last read
        self._armed = False  # the first read after an idle spell only notes the baseline
        self._quiet_until = 0.0
        self.stop = threading.Event()

    @property
    def device(self) -> str:
        return self._device

    def set(self, device: str) -> bool:
        """The device of a Backpost trigger (a hotkey "keyboard", a controller button "controller"). True on a
        change."""
        device = normalize(device)
        if self.fixed is not None:
            return False
        with self._lock:
            if device == self._device:
                return False
            self._device = device
        write_stored(device, self.path)
        print(CHANGED_LINE.format(device=device), flush=True)
        try:
            self.on_change(device)
        except Exception as exc:
            warn("input", exc, "device change", once="input-device-change")
        return True

    def quiet(self, now: float | None = None) -> None:
        """For QUIET_S from now a change of the last-input time does not count (Backpost's own Esc)."""
        now = self.clock() if now is None else now
        self._quiet_until = max(self._quiet_until, now + QUIET_S)

    def _read_pads(self, now: float) -> bool:
        """One read of the four pads: True when a button or a trigger changed on a pad read before."""
        from backpost.lobby import _XINPUT_STATE
        state, changed = _XINPUT_STATE(), False
        for slot in range(4):
            if now < self._empty_until[slot]:
                continue
            if self.get_state(slot, ctypes.byref(state)) != 0:  # no pad in this slot
                self._empty_until[slot] = now + EMPTY_S
                self._pads[slot] = None
                continue
            pad = state.Gamepad
            seen = (int(pad.wButtons), pad.bLeftTrigger > TRIGGER_PRESSED, pad.bRightTrigger > TRIGGER_PRESSED)
            if self._armed and self._pads[slot] is not None and seen != self._pads[slot]:
                changed = True
            self._pads[slot] = seen
        return changed

    def _read_keys(self, now: float) -> bool:
        """True when the last-input time moved since the last read, outside a quiet spell."""
        tick = self.last_input()
        if tick is None:
            return False
        moved = self._armed and self._tick is not None and tick != self._tick  # the tick wraps: compare, never order
        self._tick = tick
        return moved and now >= self._quiet_until

    def poll(self, now: float | None = None) -> bool:
        """One turn: True when the pads and the last-input time were read. When both changed in one turn the
        controller wins (a pad press may also move the last-input time)."""
        if self.fixed is not None:
            return False
        now = self.clock() if now is None else now
        if not self.wanted():
            self._armed, self._tick = False, None
            self._pads = [None] * 4
            return False
        pad = self._read_pads(now) if self.get_state is not None else False
        keys = self._read_keys(now) if self.last_input is not None else False
        self._armed = True
        if pad:
            self.set(CONTROLLER)
        elif keys:
            self.set(KEYBOARD)
        return True

    def start(self) -> "DeviceWatch | None":
        """The poll thread; None (no thread) when the device is fixed or nothing can be read."""
        if self.fixed is not None or (self.get_state is None and self.last_input is None):
            return None
        threading.Thread(target=self._run, name="backpost-input-device", daemon=True).start()
        return self

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                if self.poll():
                    self.stop.wait(POLL_S)
                    continue
            except Exception as exc:
                warn("input", exc, "device poll", once="input-device-poll")
            self.stop.wait(IDLE_S)
