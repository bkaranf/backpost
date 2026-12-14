"""Where the app looks for updates. Order: BACKPOST_UPDATE_FEED (a folder, or an https://github.com/<owner>/<repo>
test feed; tools, tests and the replica set it), then the local feed folder when it exists (the owner's
<data_dir>\\releases), then the public GitHub repo's releases when GITHUB_REPO is set, else none. Velopack makes
the request itself; nothing of ours is added to it.

PUBLIC_REPO ("<owner>/<repo>") is the one setting for the public feed address. GITHUB_REPO is derived from it,
and tools/build_release.py (the `vpk upload github --repoUrl` line) reads GITHUB_REPO from here, so one edit sets
both the app's feed and the upload target."""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlparse

# The public repo whose GitHub Releases feed public installs, as "<owner>/<repo>" (the real address). An address
# is_placeholder() refuses (empty, or the placeholder owner "OWNER") means no online check, and
# tools/build_release.py refuses a public release with it.
PLACEHOLDER_OWNER = "OWNER"
PUBLIC_REPO = "bkaranf/backpost"
GITHUB_REPO = f"https://github.com/{PUBLIC_REPO}"
TOKEN_ENV = "BACKPOST_UPDATE_TOKEN"

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def is_placeholder(url: str | None) -> bool:
    """True for an empty address, an address without owner and repo, or one whose owner is the placeholder
    owner "OWNER" (any case, any repo name, trailing slash or .git)."""
    if not url or not str(url).strip():
        return True
    parts = [p for p in urlparse(str(url).strip()).path.split("/") if p]
    if len(parts) < 2 or not parts[1].upper().removesuffix(".GIT"):
        return True
    return parts[0].upper() == PLACEHOLDER_OWNER


def _looks_like_address(value: str) -> bool:
    """True for a URL/scheme address (2+ scheme chars or '://'), never a single-letter Windows drive path."""
    return "://" in value or bool(_SCHEME_RE.match(value))


def parse_github_repo(url: str | None) -> str | None:
    """Return canonical 'https://github.com/<owner>/<repo>' if valid and non-placeholder, else None."""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "github.com":
        return None
    if parsed.params or parsed.query or parsed.fragment or "\\" in parsed.path:
        return None
    if "?" in raw or "#" in raw or ";" in raw:
        return None
    path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
    if not path.startswith("/"):
        return None
    parts = path[1:].split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    owner, repo = parts
    if owner in (".", "..") or repo in (".", ".."):
        return None
    if not _OWNER_RE.fullmatch(owner) or not _REPO_RE.fullmatch(repo):
        return None
    if owner.upper() == PLACEHOLDER_OWNER or not repo.upper().removesuffix(".GIT"):
        return None
    return f"https://github.com/{owner}/{repo}"


def redact(text: str, token: str | None = None) -> str:
    """Remove any occurrence of the update token from `text` so it never reaches logs or error strings."""
    tok = os.environ.get(TOKEN_ENV) if token is None else token
    if not isinstance(tok, str) or not tok.strip():
        return text
    out = text
    for needle in dict.fromkeys((tok, tok.strip())):
        if needle:
            out = out.replace(needle, "[REDACTED]")
    return out


def choose(env_feed: str | None, local_feed: str | None) -> tuple[str, str]:
    """("folder", path) | ("github", url) | ("none", reason). An env feed always wins (even when missing or
    refused, so a test or replica run never falls through to the network); the local folder only when it exists."""
    raw = str(env_feed).strip() if env_feed is not None else ""
    if raw:
        if _looks_like_address(raw):
            repo = parse_github_repo(raw)
            if repo is not None:
                return "github", repo
            return "none", "refused BACKPOST_UPDATE_FEED (must be a folder or https://github.com/<owner>/<repo>)"
        return "folder", str(env_feed)
    if local_feed and Path(local_feed).is_dir():
        return "folder", str(local_feed)
    if not is_placeholder(GITHUB_REPO):
        return "github", GITHUB_REPO
    where = f"no feed folder {local_feed}" if local_feed else "no feed folder"
    return "none", f"{where} and no GitHub repo set"


def describe(choice: tuple[str, str]) -> str:
    """The log text: "feed <folder>", "github <url>" or "none: <why>"."""
    kind, value = choice
    if kind == "folder":
        return f"feed {value}"
    if kind == "github":
        return f"github {value}"
    return f"none: {value}"


def source(choice: tuple[str, str], token: str | None = None):
    """The velopack source for a choice: the folder path string, or velopack.GithubSource(url, ...).
    For a "github" choice, passes access_token from `token` (or BACKPOST_UPDATE_TOKEN when `token` is None)
    only when non-empty; otherwise calls GithubSource(url, prerelease=False). None for a "none" choice."""
    kind, value = choice
    if kind == "folder":
        return value
    if kind == "github":
        import velopack
        raw = os.environ.get(TOKEN_ENV) if token is None else token
        tok = raw.strip() if isinstance(raw, str) else ""
        if tok:
            return velopack.GithubSource(value, access_token=tok, prerelease=False)
        return velopack.GithubSource(value, prerelease=False)
    return None
