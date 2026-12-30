"""The ballchasing.com token store, for the developer's tools only (tools/medians_pull.py).
The product never pulls and Settings has no token row; a stored token is ignored by every product surface. The
token is DPAPI-encrypted (current Windows user) in %LOCALAPPDATA%\\Backpost\\ballchasing.token, next to epic.tokens.
It is never logged, never sent to the page and never written to config.yaml. `migrate` moves an old plaintext
yaml token into the store once (verify first, then strip the line).

Inside backpost import it as `from backpost import secrets as token_store` (app.py also uses the standard
library's `secrets`)."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from backpost import dpapi, frozen, fsutil, logutil

TOKEN_FILE = "ballchasing.token"
BUSY_WAIT_S = 1.0
_warned = False  # the undecryptable-store warning goes to the log once per process


def _say(text: str) -> None:
    if sys.stdout is not None:
        print(text, flush=True)


def token_path() -> Path:
    return frozen.state_dir() / TOKEN_FILE


def _publish(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = fsutil.temp_path(path)
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        fsutil.replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_store(path: Path) -> bytes:
    """Windows refuses a read for a moment while another process replaces the file: that is not "no token"."""
    deadline = time.monotonic() + BUSY_WAIT_S
    while True:
        try:
            return path.read_bytes()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def save_token(value: str) -> None:
    """Store `value` (non-empty) encrypted. The app and the engine both run migrate at their start, so the temp file is
    this process's own (fsutil.temp_path) and a replace waits while the other process reads the store."""
    value = str(value or "").strip()
    if not value:
        raise ValueError("empty token")
    global _warned
    path = token_path()
    _publish(path, dpapi.protect(value.encode("utf-8")))
    _warned = False


def load_token() -> str:
    """The stored token, or "" when there is none or it cannot be read or decrypted (logged once); never raises."""
    global _warned
    try:
        raw = _read_store(token_path())
    except FileNotFoundError:  # silent: no token file: no token
        return ""
    except OSError as exc:
        logutil.warn("backpost", exc, "ballchasing token store read", once="token-store-read")
        return ""
    try:
        return dpapi.unprotect(raw).decode("utf-8").strip()
    except Exception as exc:
        if not _warned:
            _warned = True
            _say(f"warning: ballchasing token store unreadable ({type(exc).__name__}); set it again "
                 "(ballchasing_token in config.yaml)")
        return ""


def _yaml_token(text: str) -> str:
    import yaml
    try:
        data = yaml.safe_load(text) or {}
    except (yaml.YAMLError, ValueError):  # silent: the text may hold the token: never logged
        return ""
    return str(data.get("ballchasing_token") or "").strip() if isinstance(data, dict) else ""


def _strip_bak(bak: Path, stored: str) -> None:
    """The settings writer's <config>.bak keeps the old plaintext: rewrite it without the token line, only when
    its token is the one the store holds (verified)."""
    from backpost import app_settings
    try:
        if not bak.is_file() or bak.is_symlink():
            return
        text = bak.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):  # silent: no readable backup: nothing to strip
        return
    if not stored or _yaml_token(text) != stored:
        return
    stripped = app_settings.strip_secret_lines(text)
    if stripped == text:
        return
    _say(f"ballchasing token line removed from {bak}")
    try:
        _publish(bak, stripped.encode("utf-8"))
    except OSError as exc:
        _say(f"warning: could not rewrite {bak}: {type(exc).__name__}")


def migrate(config_path) -> bool:
    """Once per start (app and engine): a non-empty ballchasing_token in config.yaml goes to the store; only after
    load_token() returns it, the token line is removed through the settings writer (every other line kept) and
    the writer's .bak is stripped too. True when a token was moved and its line is gone; a line that
    strip_secret_lines cannot find (a quoted key, a byte-order mark before it) stays, with a warning. Never raises."""
    from backpost import app_settings
    path = Path(config_path)
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):  # silent: no readable config: nothing to migrate
        return False
    value = _yaml_token(text)
    if not value:
        return False
    try:
        save_token(value)
    except Exception as exc:
        _say(f"warning: ballchasing token not moved to the DPAPI store ({type(exc).__name__}); config.yaml kept")
        return False
    if load_token() != value:
        _say("warning: ballchasing token store did not read back; config.yaml kept")
        return False
    stripped = app_settings.strip_secret_lines(text)
    if _yaml_token(stripped):  # No save: it would copy the plaintext over a .bak that may be clean
        _strip_bak(path.with_name(path.name + ".bak"), value)
        _say("warning: ballchasing token is in the DPAPI store, but its line is still in config.yaml; "
             "delete the ballchasing_token line from config.yaml, and from config.yaml.bak if it is there")
        return False
    error = app_settings.save_text(path, stripped)
    if error:
        _say(f"warning: config.yaml token line not removed: {error}")
        return False
    _say("ballchasing token moved to DPAPI store; config.yaml line removed")
    _strip_bak(path.with_name(path.name + ".bak"), value)
    return True
