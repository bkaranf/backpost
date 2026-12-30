"""Where the app looks for updates. Order: BACKPOST_UPDATE_FEED (a folder, or an https://github.com/<owner>/<repo>
test feed; tools, tests and the replica set it), then the local feed folder when it holds an update index (the
owner's <data_dir>\\releases), then the public GitHub repo's releases when GITHUB_REPO is set, else none.

For a GitHub feed, Backpost fetches the release indexes and update packages over HTTPS with backpost.tls.https_context()
(so Windows' certificate store, including company and school filter roots, is trusted) into a fresh staging folder under
the app state directory, and hands that folder to Velopack for version selection, checksum verification and install.

PUBLIC_REPO ("<owner>/<repo>") is the one setting for the public feed address. GITHUB_REPO is derived from it,
and tools/build_release.py (the upload line of a release) reads GITHUB_REPO from here, so one edit sets both the
app's feed and the upload target."""
from __future__ import annotations

import errno
import http.client
import json
import os
import re
import threading
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlparse

from backpost import brand, fsutil, logutil, tls

# The public repo whose GitHub Releases feed public installs, as "<owner>/<repo>" (the real address). An address
# is_placeholder() refuses (empty, or the placeholder owner "OWNER") means no online check, and
# tools/build_release.py refuses a public release with it.
PLACEHOLDER_OWNER = "OWNER"
PUBLIC_REPO = "bkaranf/backpost"
GITHUB_REPO = f"https://github.com/{PUBLIC_REPO}"
GITHUB_API_BASE = "https://api.github.com"
TOKEN_ENV = "BACKPOST_UPDATE_TOKEN"
INDEX = "releases.win.json"  # the one file Velopack reads to find a version in a folder; without it each check fails
STAGE_FOLDER = "update-stage"
_PACKAGE = re.compile(rf"{brand.INSTALL_FOLDER}-[0-9]+\.[0-9]+\.[0-9]+(?:-win)?-(?:full|delta)\.nupkg")

HTTP_TIMEOUT_S = 30.0
DOWNLOAD_SOCKET_TIMEOUT_S = 120.0  # longer than JSON calls because an HTTPS filter may buffer a package while scanning
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 64 * 1024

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
    refused, so a test or replica run never falls through to the network); the local folder only when it holds
    INDEX, so an empty folder does not stop the updates of an installed app."""
    raw = str(env_feed).strip() if env_feed is not None else ""
    if raw:
        if _looks_like_address(raw):
            repo = parse_github_repo(raw)
            if repo is not None:
                return "github", repo
            return "none", "refused BACKPOST_UPDATE_FEED (must be a folder or https://github.com/<owner>/<repo>)"
        return "folder", str(env_feed)
    if local_feed and fsutil.is_file(Path(local_feed) / INDEX):
        return "folder", str(local_feed)
    if not is_placeholder(GITHUB_REPO):
        return "github", GITHUB_REPO
    where = f"no update index in {local_feed}" if local_feed else "no feed folder"
    return "none", f"{where} and no GitHub repo set"


def describe(choice: tuple[str, str]) -> str:
    """The log text: "feed <folder>", "github <url>" or "none: <why>"."""
    kind, value = choice
    if kind == "folder":
        return f"feed {value}"
    if kind == "github":
        return f"github {value}"
    return f"none: {value}"


def _allowed_initial_hosts() -> set[str]:
    hosts = {"api.github.com", "github.com"}
    api_host = (urllib.parse.urlsplit(GITHUB_API_BASE).hostname or "").lower()
    if api_host:
        hosts.add(api_host)
    return hosts


def _check_https_url(url, *, allowed_hosts: set[str] | None = None) -> str:
    if not isinstance(url, str) or not url or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        raise OSError("update request refused: unreadable URL")
    try:
        parts = urllib.parse.urlsplit(url)
        scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    except Exception:
        raise OSError("update request refused: unreadable URL") from None
    if scheme != "https" or not host:
        raise OSError(f"update request refused: {scheme or 'missing scheme'} URL")
    if parts.username is not None or parts.password is not None:
        raise OSError("update request refused: credentials in URL")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise OSError(f"update request refused: unexpected host {host}")
    return url


class _UpdateRedirects(urllib.request.HTTPRedirectHandler):
    """Enforce HTTPS-only redirects and strip Authorization whenever a redirect changes origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_https_url(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and tls.origin(newurl) != tls.origin(req.full_url):
            for store in (new_req.headers, new_req.unredirected_hdrs):
                for key in [k for k in store if k.lower() == "authorization"]:
                    del store[key]
        return new_req


def _opener():
    return urllib.request.build_opener(
        _UpdateRedirects(),
        urllib.request.HTTPSHandler(context=tls.https_context()),
    )


def _github_headers(token: str, accept: str) -> dict[str, str]:
    headers = {"User-Agent": brand.NAME, "Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _safe_asset_name(name) -> bool:
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    if any(ch in name for ch in ("/", "\\", ":", "\x00")):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        return False
    return Path(name).name == name


def _fetch_bytes(url: str, headers: dict[str, str], *, max_bytes: int,
                 allowed_hosts: set[str] | None = None) -> bytes:
    _check_https_url(url, allowed_hosts=allowed_hosts)
    req = urllib.request.Request(url, headers=headers)
    try:
        with _opener().open(req, timeout=HTTP_TIMEOUT_S) as resp:
            if resp.status != 200:
                raise OSError(f"update request failed: HTTP {resp.status}")
            raw = resp.read(max_bytes + 1)
    except http.client.HTTPException as exc:
        raise OSError(f"update request failed: {exc}") from exc
    if len(raw) > max_bytes:
        raise OSError(f"update response exceeds {max_bytes} bytes")
    return raw


def _stage_dir() -> Path:
    from backpost import playback
    return playback.instance_dir() / STAGE_FOLDER


def _clear_stage(folder: Path, *, finished: bool = False) -> None:
    if folder.parent.is_symlink() or folder.parent.is_junction() or folder.is_symlink() or folder.is_junction():
        return
    try:
        for path in folder.iterdir():
            if path.name == INDEX or _PACKAGE.fullmatch(path.name.removesuffix(".part")):
                if path.is_file(follow_symlinks=False):
                    path.unlink()
        folder.rmdir()
        if finished and folder.parent == _stage_dir():
            folder.parent.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
            logutil.warn("app", exc, "update folder cleanup")


def _reset_stage_dir(path: Path) -> Path:
    if path.is_symlink() or path.is_junction():
        raise OSError("update staging folder is a link")
    path.mkdir(parents=True, exist_ok=True)
    # The root may also hold player data. Only a check subfolder reserves the update names.
    for old in path.iterdir():
        if re.fullmatch(r"backpost-[0-9a-f]{32}", old.name) and old.is_dir(follow_symlinks=False):
            _clear_stage(old)
    folder = path / f"backpost-{uuid.uuid4().hex}"
    folder.mkdir()
    return folder


class GitHubStage:
    """Staging folder under %LOCALAPPDATA%\\Backpost\\update-stage for one GitHub update check and download."""

    def __init__(self, stage_dir: Path, assets: dict[str, str], token: str = ""):
        self.stage_dir = stage_dir
        self.assets = assets
        self._token = token

    def has_asset(self, file_name: str) -> bool:
        return file_name in self.assets

    def download_asset(self, asset, *, stop: threading.Event | None = None) -> Path:
        fn = getattr(asset, "FileName", None)
        url = self.assets.get(fn) if isinstance(fn, str) else None
        if not url or not _PACKAGE.fullmatch(fn):
            raise OSError(f"update asset {fn} not found in release")
        dest = self.stage_dir / fn
        _check_https_url(url, allowed_hosts=_allowed_initial_hosts())
        req = urllib.request.Request(url, headers=_github_headers(self._token, "application/octet-stream"))
        part = self.stage_dir / f"{fn}.part"
        total = 0
        created = False
        try:
            with _opener().open(req, timeout=DOWNLOAD_SOCKET_TIMEOUT_S) as resp:
                if resp.status != 200:
                    raise OSError(f"update download failed: HTTP {resp.status}")
                cl_text = str(resp.headers.get("Content-Length") or "").strip() if resp.headers is not None else ""
                if cl_text.isdigit() and int(cl_text) > MAX_PACKAGE_BYTES:
                    raise OSError(f"update package {fn} exceeds {MAX_PACKAGE_BYTES} bytes")
                read_fn = getattr(resp, "read1", None) or resp.read
                with part.open("xb") as fh:
                    created = True
                    while True:
                        if stop is not None and stop.is_set():
                            raise OSError("update download cancelled")
                        chunk = read_fn(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_PACKAGE_BYTES:
                            raise OSError(f"update package {fn} exceeds {MAX_PACKAGE_BYTES} bytes")
                        fh.write(chunk)
            if total == 0:
                raise OSError(f"update package {fn} is empty")
            part.rename(dest)  # Unlike replace, rename on Windows refuses an existing destination.
            created = False
            return dest
        except http.client.HTTPException as exc:
            raise OSError(f"update download failed: {exc}") from exc
        finally:
            if created:
                part.unlink(missing_ok=True)

    def cleanup(self) -> None:
        _clear_stage(self.stage_dir, finished=True)


def prepare_github_feed(repo_url: str, token: str | None = None) -> GitHubStage:
    """Fetch and merge all eligible GitHub releases' update indexes over backpost.tls into the staging folder."""
    canonical = parse_github_repo(repo_url)
    if canonical is None:
        raise ValueError("invalid GitHub repository address")
    owner, repo = urlparse(canonical).path.strip("/").split("/")
    raw_tok = os.environ.get(TOKEN_ENV) if token is None else token
    tok = raw_tok.strip() if isinstance(raw_tok, str) else ""
    hosts = _allowed_initial_hosts()

    stage_dir = _reset_stage_dir(_stage_dir())
    try:
        api_url = f"{GITHUB_API_BASE.rstrip('/')}/repos/{owner}/{repo}/releases?per_page=10&page=1"
        raw_releases = _fetch_bytes(
            api_url,
            _github_headers(tok, "application/vnd.github+json"),
            max_bytes=MAX_JSON_BYTES,
            allowed_hosts=hosts,
        )
        releases = json.loads(raw_releases.decode("utf-8-sig"))
        if not isinstance(releases, list):
            raise ValueError("GitHub releases response is not a list")

        eligible = [
            r for r in releases
            if isinstance(r, dict) and not r.get("draft") and not r.get("prerelease")
        ]
        eligible.sort(key=lambda r: str(r.get("published_at") or ""), reverse=True)

        merged_assets: list[dict] = []
        seen_names: set[str] = set()
        assets_map: dict[str, str] = {}
        for release in eligible:
            rel_list = [a for a in (release.get("assets") or ()) if isinstance(a, dict)]
            index_asset = next((a for a in rel_list if a.get("name") == INDEX), None)
            if index_asset is None:
                continue
            index_url = index_asset.get("url") if tok else index_asset.get("browser_download_url")
            raw_index = _fetch_bytes(
                index_url,
                _github_headers(tok, "application/octet-stream"),
                max_bytes=MAX_JSON_BYTES,
                allowed_hosts=hosts,
            )
            feed = json.loads(raw_index.decode("utf-8-sig"))
            if not isinstance(feed, dict) or not isinstance(feed.get("Assets"), list):
                raise ValueError("update index is malformed")

            release_assets = {
                a["name"]: a for a in rel_list if _safe_asset_name(a.get("name"))
            }
            for entry in feed["Assets"]:
                if not isinstance(entry, dict):
                    continue
                fn = entry.get("FileName")
                if not _safe_asset_name(fn):
                    raise ValueError("update index has unsafe file name")
                if fn in seen_names:
                    continue
                seen_names.add(fn)
                merged_assets.append(entry)
                rel_asset = release_assets.get(fn)
                if rel_asset is not None:
                    dl_url = rel_asset.get("url") if tok else rel_asset.get("browser_download_url")
                    if dl_url:
                        _check_https_url(dl_url, allowed_hosts=hosts)
                        assets_map[fn] = dl_url

        with (stage_dir / INDEX).open("xb") as fh:
            fh.write(json.dumps({"Assets": merged_assets}).encode("utf-8"))
        return GitHubStage(stage_dir, assets_map, tok)
    except BaseException:
        _clear_stage(stage_dir, finished=True)
        raise


def open_source(choice: tuple[str, str], token: str | None = None) -> tuple[str | None, GitHubStage | None]:
    """Return (folder_path, stage_or_none) for velopack.UpdateManager.

    For a local "folder" choice, returns (path, None). For a "github" choice, fetches the release indexes
    using backpost.tls.https_context() into a fresh staging folder and returns (str(stage.stage_dir), stage);
    the caller must call stage.cleanup(). Returns (None, None) for a "none" choice."""
    kind, value = choice
    if kind == "folder":
        return value, None
    if kind == "github":
        stage = prepare_github_feed(value, token=token)
        return str(stage.stage_dir), stage
    return None, None
