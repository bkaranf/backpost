"""The ballchasing.com token store, for the owner's tools only (tools/medians_pull.py).
The product never pulls and Settings has no token row; a stored token is ignored by every product surface. The
token is DPAPI-encrypted (current Windows user) in %LOCALAPPDATA%\\Backpost\\ballchasing.token, next to epic.tokens.
It is never logged, never sent to the page and never written to config.yaml. `migrate` moves an old plaintext
yaml token into the store once (verify first, then strip the line).

Inside backpost import it as `from backpost import secrets as token_store` (app.py also uses the standard
library's `secrets`)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from backpost import dpapi, frozen

TOKEN_FILE = "ballchasing.token"
_warned = False  # the undecryptable-store warning goes to the log once per process


def _say(text: str) -> None:
    if sys.stdout is not None:
        print(text, flush=True)


def token_path() -> Path:
    return frozen.state_dir() / TOKEN_FILE


def save_token(value: str) -> None:
    """Store `value` (non-empty) encrypted: temp file in the same folder, then os.replace."""
    value = str(value or "").strip()
    if not value:
        raise ValueError("empty token")
    global _warned
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(dpapi.protect(value.encode("utf-8")))
    os.replace(tmp, path)
    _warned = False


def load_token() -> str:
    """The stored token, or "" when there is none or it cannot be decrypted (logged once); never raises."""
    global _warned
    try:
        raw = token_path().read_bytes()
    except OSError:  # silent: no readable token file: no token
        return ""
    try:
        return dpapi.unprotect(raw).decode("utf-8").strip()
    except Exception as exc:
        if not _warned:
            _warned = True
            _say(f"warning: ballchasing token store unreadable ({type(exc).__name__}); set it again "
                 "(owner tool: ballchasing_token in config.yaml)")
        return ""


def _yaml_token(text: str) -> str:
    import yaml
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:  # silent: no token from unreadable yaml (its text may hold the token: never logged)
        return ""
    return str(data.get("ballchasing_token") or "").strip() if isinstance(data, dict) else ""


def _strip_bak(bak: Path, stored: str) -> None:
    """The settings writer's <config>.bak keeps the old plaintext: rewrite it without the token line, only when
    its token is the one the store holds (verified), temp file then os.replace."""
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
    tmp = bak.with_name(bak.name + ".tmp")
    try:
        tmp.write_bytes(stripped.encode("utf-8"))
        os.replace(tmp, bak)
    except OSError as exc:
        _say(f"warning: could not rewrite {bak}: {type(exc).__name__}")
        try:
            tmp.unlink()
        except OSError:  # silent: cleanup: temp file removal
            pass


def migrate(config_path) -> bool:
    """Once per start (app and engine): a non-empty ballchasing_token in config.yaml goes to the store; only after
    load_token() returns it, the token line is removed through the settings writer (every other line kept) and
    the writer's .bak is stripped too. True when a token was moved; never raises."""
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
    error = app_settings.save_text(path, stripped)
    if error:
        _say(f"warning: config.yaml token line not removed: {error}")
        return False
    _say("ballchasing token moved to DPAPI store; config.yaml line removed")
    _strip_bak(path.with_name(path.name + ".bak"), value)
    return True
