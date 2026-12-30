"""GitHub update checks and package downloads over backpost.tls (Windows certificate store and strict TLS checks).

Uses local loopback HTTPS servers with ephemeral P-256 certificates and real velopack.UpdateManager against an
isolated Velopack install directory. Verifies loose-root filter certificates, strict certificate rejections,
HTTPS-only redirects with Authorization stripping, multi-release index merging for skipped versions, selective
staging folder cleanup, draft/prerelease filtering, delta fallback, and stop cancellation."""
from __future__ import annotations

import hashlib
import http.server
import io
import json
import ssl
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import velopack

from backpost import playback, tls, update_feed, updater
from test_tls_context import (
    _make_chain,
    _make_intermediate_chain,
    _with_trusted_ca,
)


def _start_https(server_ctx: ssl.SSLContext, handler_cls):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return server, thread


def _make_nupkg(version: str, *, kind: str = "Full", payload: bytes = b"MZ-BACKPOST") -> tuple[bytes, dict]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "BackpostApp.nuspec",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://schemas.microsoft.com/packaging/2010/07/nuspec.xsd">'
            f"<metadata><id>BackpostApp</id><version>{version}</version><title>Backpost</title>"
            "<authors>Backpost</authors><description>Backpost</description><channel>win</channel>"
            "<mainExe>Backpost.exe</mainExe></metadata></package>",
        )
        zf.writestr("lib/app/Backpost.exe", payload)
    raw = buf.getvalue()
    suffix = "full" if kind == "Full" else "delta"
    meta = {
        "PackageId": "BackpostApp",
        "Version": version,
        "Type": kind,
        "FileName": f"BackpostApp-{version}-{suffix}.nupkg",
        "SHA1": hashlib.sha1(raw).hexdigest().upper(),
        "SHA256": hashlib.sha256(raw).hexdigest().upper(),
        "Size": len(raw),
    }
    return raw, meta


def _make_install(root: Path, current_version: str = "0.2.7",
                  base_pkg: tuple[str, bytes] | None = None) -> velopack.VelopackLocatorConfig:
    (root / "current").mkdir(parents=True, exist_ok=True)
    (root / "packages").mkdir(parents=True, exist_ok=True)
    (root / "Update.exe").write_bytes(b"")
    if base_pkg is not None:
        (root / "packages" / base_pkg[0]).write_bytes(base_pkg[1])
    (root / "current" / "sq.version").write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://schemas.microsoft.com/packaging/2010/07/nuspec.xsd">'
        f"<metadata><id>BackpostApp</id><version>{current_version}</version><title>Backpost</title>"
        "<authors>Backpost</authors><description>Backpost</description><channel>win</channel>"
        "<mainExe>Backpost.exe</mainExe></metadata></package>",
        encoding="utf-8",
    )
    return velopack.VelopackLocatorConfig(
        RootAppDir=str(root),
        UpdateExePath=str(root / "Update.exe"),
        PackagesDir=str(root / "packages"),
        ManifestPath=str(root / "current" / "sq.version"),
        CurrentBinaryDir=str(root / "current"),
        IsPortable=False,
    )


def _patch_locator(monkeypatch, loc: velopack.VelopackLocatorConfig) -> None:
    real_um = velopack.UpdateManager
    monkeypatch.setattr(velopack, "UpdateManager", lambda src, opts=None: real_um(src, opts, loc))


def _release_spec(
    tag: str,
    published_at: str,
    files: dict[str, bytes],
    *,
    draft: bool = False,
    prerelease: bool = False,
    fail_index: bool = False,
) -> dict:
    return {
        "tag": tag,
        "published_at": published_at,
        "files": files,
        "draft": draft,
        "prerelease": prerelease,
        "fail_index": fail_index,
    }


def _start_multi_release_server(
    srv_ctx: ssl.SSLContext,
    specs: list[dict],
    *,
    cdn_base: str | None = None,
    host: str = "127.0.0.1",
):
    alpn_seen: list[tuple[str, str | None]] = []
    requests_seen: list[tuple[str, dict[str, str]]] = []
    by_tag = {s["tag"]: s for s in specs}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            alpn_seen.append((self.path, self.connection.selected_alpn_protocol()))
            requests_seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            base = f"https://{host}:{self.server.server_port}"
            if self.path == "/repos/tester/backpost/releases?per_page=10&page=1":
                releases = []
                for idx, spec in enumerate(specs, start=1):
                    tag = spec["tag"]
                    assets = []
                    for aid, fname in enumerate(spec["files"], start=1):
                        assets.append({
                            "name": fname,
                            "url": f"{base}/repos/tester/backpost/releases/assets/{idx}-{aid}/{tag}/{fname}",
                            "browser_download_url": f"{base}/tester/backpost/releases/download/{tag}/{fname}",
                        })
                    releases.append({
                        "name": tag,
                        "draft": spec["draft"],
                        "prerelease": spec["prerelease"],
                        "published_at": spec["published_at"],
                        "assets": assets,
                    })
                self._send(200, json.dumps(releases).encode("utf-8"), "application/json")
                return

            parts = [p for p in self.path.split("/") if p]
            if len(parts) >= 3 and parts[0] == "cdn":
                tag, fname = parts[1], parts[2]
                spec = by_tag.get(tag)
                if spec is None or fname not in spec["files"]:
                    self._send(404, b"{}", "application/json")
                    return
                if fname == update_feed.INDEX and spec["fail_index"]:
                    self._send(500, b"boom", "text/plain")
                    return
                self._send(200, spec["files"][fname], "application/octet-stream")
                return

            if len(parts) >= 2:
                tag, fname = parts[-2], parts[-1]
                spec = by_tag.get(tag)
                if spec is not None and fname in spec["files"]:
                    if cdn_base is not None:
                        self._redir(f"{cdn_base}/cdn/{tag}/{fname}")
                        return
                    if fname == update_feed.INDEX and spec["fail_index"]:
                        self._send(500, b"boom", "text/plain")
                        return
                    self._send(200, spec["files"][fname], "application/octet-stream")
                    return

            self._send(404, b"{}", "application/json")

        def _redir(self, target: str):
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    server, thread = _start_https(srv_ctx, Handler)
    return server, thread, alpn_seen, requests_seen


def _stop_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5.0)


def test_loose_root_github_update_check_redirect_and_draft_prerelease_filter(tmp_path, monkeypatch):
    """Loose filter root CA fails Python 3.15 default and succeeds end-to-end; draft/prerelease higher versions are skipped."""
    loose_ca, api_ctx = _make_chain(
        tmp_path, "upd-loose-api", ca_is_ca=True, bc_critical=False, alpn_protocols=["http/1.1", "h2"],
    )
    loose_ca2, cdn_ctx = _make_chain(
        tmp_path, "upd-loose-cdn", ca_is_ca=True, bc_critical=False, alpn_protocols=["http/1.1", "h2"],
    )
    pkg_bytes, pkg_meta = _make_nupkg("0.2.8")
    draft_bytes, draft_meta = _make_nupkg("0.9.9")
    pre_bytes, pre_meta = _make_nupkg("0.9.8")
    loc = _make_install(tmp_path / "install", "0.2.7")
    _patch_locator(monkeypatch, loc)

    stage_dir = playback.instance_dir() / update_feed.STAGE_FOLDER
    stale = update_feed._reset_stage_dir(stage_dir)
    for name in (update_feed.INDEX, "BackpostApp-0.2.7-full.nupkg", "BackpostApp-0.2.8-delta.nupkg.part"):
        (stale / name).write_bytes(b"interrupted")
    keep = ["config.yaml", "data/backpost.db", "backups/save.zip", "match.replay", "unrelated.part",
            update_feed.INDEX, pkg_meta["FileName"], pkg_meta["FileName"] + ".part",
            "backpost-not-a-check/releases.win.json", f"{stale.name}/BackpostApp-notes-full.nupkg",
            f"{stale.name}/other.nupkg.part", f"{stale.name}/notes.part"]
    for name in keep:
        path = stage_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep")

    def check_files():
        assert {p.name for p in stage_dir.iterdir() if p.is_dir()} == {
            "data", "backups", "backpost-not-a-check", stale.name,
        }
        assert {p.relative_to(stage_dir).as_posix(): p.read_bytes()
                for p in stage_dir.rglob("*") if p.is_file()} == dict.fromkeys(keep, b"keep")

    specs = [
        _release_spec(
            "v0.9.9-draft", "2026-12-30T00:00:00Z",
            {update_feed.INDEX: json.dumps({"Assets": [draft_meta]}).encode("utf-8"), draft_meta["FileName"]: draft_bytes},
            draft=True,
        ),
        _release_spec(
            "v0.9.8-rc1", "2026-12-29T12:00:00Z",
            {update_feed.INDEX: json.dumps({"Assets": [pre_meta]}).encode("utf-8"), pre_meta["FileName"]: pre_bytes},
            prerelease=True,
        ),
        _release_spec("v0.2.9-no-idx", "2026-12-29T06:00:00Z", {}),
        _release_spec(
            "v0.2.8", "2026-12-28T12:00:00Z",
            {update_feed.INDEX: json.dumps({"Assets": [pkg_meta]}).encode("utf-8"), pkg_meta["FileName"]: pkg_bytes},
        ),
    ]
    cdn_srv, cdn_t, cdn_alpn, cdn_reqs = _start_multi_release_server(cdn_ctx, specs, host="127.0.0.1")
    api_srv, api_t, api_alpn, api_reqs = _start_multi_release_server(
        api_ctx, specs, cdn_base=f"https://127.0.0.1:{cdn_srv.server_port}", host="127.0.0.1",
    )
    try:
        # Confirm Python 3.15 default context rejects the loose root CA.
        default_ctx = ssl.create_default_context()
        default_ctx.load_verify_locations(cadata=loose_ca)
        with pytest.raises(urllib.error.URLError) as def_err:
            urllib.request.urlopen(f"https://127.0.0.1:{api_srv.server_port}/", context=default_ctx, timeout=5.0)
        assert isinstance(def_err.value.reason, ssl.SSLCertVerificationError)
        assert "Basic Constraints of CA cert not marked critical" in str(def_err.value.reason)

        orig_https = tls.https_context

        def trusted_loose():
            ctx = orig_https()
            ctx.load_verify_locations(cadata=loose_ca)
            ctx.load_verify_locations(cadata=loose_ca2)
            return ctx

        monkeypatch.setattr(tls, "https_context", trusted_loose)
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{api_srv.server_port}")
        monkeypatch.setattr(update_feed, "GITHUB_REPO", "https://github.com/tester/backpost")
        monkeypatch.setenv(update_feed.TOKEN_ENV, "must-not-be-sent-on-public-path")

        lines: list[str] = []
        u = updater.Updater(feed=str(tmp_path / "no-local-releases"), log=lines.append, rl_check=lambda: False)
        assert u.check() == "ok", lines
        assert u.ready() and u.version == "0.2.8" and not u.check_failed
        pending = u._manager.get_update_pending_restart()
        assert pending is not None and pending.Version == "0.2.8"
        assert (tmp_path / "install" / "packages" / pkg_meta["FileName"]).is_file()
        check_files()
        assert all(proto == "http/1.1" for _p, proto in api_alpn + cdn_alpn)
        assert all("authorization" not in hdrs for _p, hdrs in api_reqs + cdn_reqs)

        # A second Updater on the same install becomes ready without downloading the package again.
        before_api, before_cdn = len(api_reqs), len(cdn_reqs)
        u2 = updater.Updater(feed=str(tmp_path / "no-local-releases"), log=lines.append, rl_check=lambda: False)
        assert u2.check() == "ok", lines
        assert u2.ready() and u2.version == "0.2.8" and not u2.check_failed
        new_paths = [p for p, _h in api_reqs[before_api:] + cdn_reqs[before_cdn:]]
        assert not any(pkg_meta["FileName"] in p for p in new_paths), new_paths
        check_files()

        specs[-1]["fail_index"] = True
        u3 = updater.Updater(feed=str(tmp_path / "no-local-releases"), log=lines.append, rl_check=lambda: False)
        assert u3.check() == "failed", lines
        check_files()
    finally:
        _stop_server(api_srv, api_t)
        _stop_server(cdn_srv, cdn_t)


def test_skipped_release_merges_all_eligible_indexes_and_fails_on_broken_index(tmp_path, monkeypatch):
    """Merges releases.win.json from all eligible releases so Velopack sees the full delta chain across a skipped version."""
    ca, srv_ctx = _make_chain(tmp_path, "upd-merge", ca_is_ca=True, bc_critical=True)
    pkg_7, meta_7 = _make_nupkg("0.2.7", kind="Full", payload=b"base-7")
    pkg_8_full, meta_8_full = _make_nupkg("0.2.8", kind="Full", payload=b"full-8")
    pkg_8_delta, meta_8_delta = _make_nupkg("0.2.8", kind="Delta", payload=b"delta-8")
    pkg_9_full, meta_9_full = _make_nupkg("0.2.9", kind="Full", payload=b"full-9")
    pkg_9_delta, meta_9_delta = _make_nupkg("0.2.9", kind="Delta", payload=b"delta-9")

    loc = _make_install(tmp_path / "install", "0.2.7", base_pkg=(meta_7["FileName"], pkg_7))
    _patch_locator(monkeypatch, loc)

    specs = [
        _release_spec(
            "v0.2.9", "2026-12-29T12:00:00Z",
            {
                update_feed.INDEX: json.dumps({"Assets": [meta_9_full, meta_9_delta]}).encode("utf-8"),
                meta_9_full["FileName"]: pkg_9_full,
                meta_9_delta["FileName"]: pkg_9_delta,
            },
        ),
        _release_spec(
            "v0.2.8", "2026-12-28T12:00:00Z",
            {
                update_feed.INDEX: json.dumps({"Assets": [meta_8_full, meta_8_delta]}).encode("utf-8"),
                meta_8_full["FileName"]: pkg_8_full,
                meta_8_delta["FileName"]: pkg_8_delta,
            },
        ),
        _release_spec(
            "v0.2.7", "2026-12-27T12:00:00Z",
            {
                update_feed.INDEX: json.dumps({"Assets": [meta_7]}).encode("utf-8"),
                meta_7["FileName"]: pkg_7,
            },
        ),
    ]
    srv, th, _, _ = _start_multi_release_server(srv_ctx, specs, host="127.0.0.1")
    try:
        orig_https = tls.https_context
        monkeypatch.setattr(tls, "https_context", lambda: _with_trusted_ca(orig_https, ca))
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{srv.server_port}")
        monkeypatch.setattr(update_feed, "GITHUB_REPO", "https://github.com/tester/backpost")

        u = updater.Updater(feed=str(tmp_path / "empty"), log=lambda _: None, rl_check=lambda: False)
        found = u._find_locked()
        assert isinstance(found, tuple), found
        _manager, info, stage = found
        try:
            assert info.TargetFullRelease.Version == "0.2.9"
            delta_names = [d.FileName for d in info.DeltasToTarget]
            assert delta_names == [meta_8_delta["FileName"], meta_9_delta["FileName"]], delta_names
            assert all(stage.has_asset(n) for n in delta_names + [meta_9_full["FileName"]])
        finally:
            stage.cleanup()
        assert not (playback.instance_dir() / update_feed.STAGE_FOLDER).exists()

        # If any eligible release's index fails to read, the whole check fails so no delta chain has a gap.
        specs[1]["fail_index"] = True
        lines: list[str] = []
        u2 = updater.Updater(feed=str(tmp_path / "empty"), log=lines.append, rl_check=lambda: False)
        assert u2.check() == "failed"
        assert u2.check_failed and not u2.ready()
        assert not (playback.instance_dir() / update_feed.STAGE_FOLDER).exists()
    finally:
        _stop_server(srv, th)


def test_cross_origin_redirect_strips_authorization_header_with_env_token(tmp_path, monkeypatch):
    """Private test feed sends Bearer token to api.github.com and strips it on cross-origin redirect to CDN."""
    ca, srv_ctx = _make_chain(tmp_path, "upd-token", ca_is_ca=True, bc_critical=True)
    pkg_bytes, pkg_meta = _make_nupkg("0.2.8")
    loc = _make_install(tmp_path / "install", "0.2.7")
    _patch_locator(monkeypatch, loc)

    specs = [
        _release_spec(
            "v0.2.8", "2026-12-28T12:00:00Z",
            {update_feed.INDEX: json.dumps({"Assets": [pkg_meta]}).encode("utf-8"), pkg_meta["FileName"]: pkg_bytes},
        ),
    ]
    cdn_srv, cdn_t, _, cdn_reqs = _start_multi_release_server(srv_ctx, specs, host="127.0.0.1")
    api_srv, api_t, _, api_reqs = _start_multi_release_server(
        srv_ctx, specs, cdn_base=f"https://127.0.0.1:{cdn_srv.server_port}", host="127.0.0.1",
    )
    token = "test-private-token-xyz"
    try:
        orig_https = tls.https_context
        monkeypatch.setattr(tls, "https_context", lambda: _with_trusted_ca(orig_https, ca))
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{api_srv.server_port}")
        monkeypatch.setenv(update_feed.TOKEN_ENV, token)

        lines: list[str] = []
        u = updater.Updater(
            feed=str(tmp_path / "unused"),
            env_feed="https://github.com/tester/backpost",
            log=lines.append,
            rl_check=lambda: False,
        )
        assert u.check() == "ok", lines
        assert u.ready() and u.version == "0.2.8"
        assert len(api_reqs) == 3
        assert all(hdrs.get("authorization") == f"Bearer {token}" for _p, hdrs in api_reqs)
        assert len(cdn_reqs) == 2
        assert all("authorization" not in hdrs for _p, hdrs in cdn_reqs), cdn_reqs
        assert all(token not in ln for ln in lines)
        assert not (playback.instance_dir() / update_feed.STAGE_FOLDER).exists()
    finally:
        _stop_server(api_srv, api_t)
        _stop_server(cdn_srv, cdn_t)


def test_cert_rejections_enforced_on_github_update_check(tmp_path, monkeypatch):
    """Untrusted root, wrong hostname, expired cert, intermediate-only chain, and non-CA issuer are all refused."""
    pkg_bytes, pkg_meta = _make_nupkg("0.2.8")
    loc = _make_install(tmp_path / "install", "0.2.7")
    _patch_locator(monkeypatch, loc)
    orig_https = tls.https_context
    monkeypatch.setattr(update_feed, "GITHUB_REPO", "https://github.com/tester/backpost")
    specs = [
        _release_spec(
            "v0.2.8", "2026-12-28T12:00:00Z",
            {update_feed.INDEX: json.dumps({"Assets": [pkg_meta]}).encode("utf-8"), pkg_meta["FileName"]: pkg_bytes},
        ),
    ]

    def run_case(srv_ctx, host: str, trust_der: bytes | None, expected_reason: str):
        srv, th, _, _ = _start_multi_release_server(srv_ctx, specs, host=host)
        try:
            if trust_der is None:
                monkeypatch.setattr(tls, "https_context", orig_https)
            else:
                monkeypatch.setattr(tls, "https_context", lambda: _with_trusted_ca(orig_https, trust_der))
            monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://{host}:{srv.server_port}")
            lines: list[str] = []
            u = updater.Updater(feed=str(tmp_path / "empty"), log=lines.append, rl_check=lambda: False)
            assert u.check() == "failed"
            assert u.check_failed and not u.ready()
            assert any(expected_reason in ln for ln in lines), lines
        finally:
            _stop_server(srv, th)

    _, untrusted_ctx = _make_chain(tmp_path, "upd-untrusted", ca_is_ca=True, bc_critical=False)
    run_case(untrusted_ctx, "127.0.0.1", None, "unable to get local issuer certificate")

    wrong_ca, wrong_ctx = _make_chain(
        tmp_path, "upd-wrong-host", ca_is_ca=True, bc_critical=False, dns_names=("wrong.example.test",), ip_addrs=(),
    )
    run_case(wrong_ctx, "localhost", wrong_ca, "Hostname mismatch")

    exp_ca, exp_ctx = _make_chain(
        tmp_path, "upd-expired", ca_is_ca=True, bc_critical=False, not_after=b"210101000000Z",
    )
    run_case(exp_ctx, "127.0.0.1", exp_ca, "certificate has expired")

    _root_der, inter_der, partial_ctx = _make_intermediate_chain(tmp_path, "upd-partial")
    run_case(partial_ctx, "127.0.0.1", inter_der, "issuer certificate")

    non_ca, non_ca_ctx = _make_chain(tmp_path, "upd-non-ca", ca_is_ca=False, bc_critical=False)
    run_case(non_ca_ctx, "127.0.0.1", non_ca, "invalid CA certificate")

    assert not (playback.instance_dir() / update_feed.STAGE_FOLDER).exists()


def test_http_downgrade_redirect_tampered_package_and_unsafe_filename_are_refused(tmp_path, monkeypatch):
    """HTTP downgrade redirects, tampered packages (rejected by Velopack), and path-traversal FileNames are refused."""
    ca, srv_ctx = _make_chain(tmp_path, "upd-sec", ca_is_ca=True, bc_critical=True)
    pkg_bytes, pkg_meta = _make_nupkg("0.2.8")
    loc = _make_install(tmp_path / "install", "0.2.7")
    _patch_locator(monkeypatch, loc)
    orig_https = tls.https_context
    monkeypatch.setattr(tls, "https_context", lambda: _with_trusted_ca(orig_https, ca))
    monkeypatch.setattr(update_feed, "GITHUB_REPO", "https://github.com/tester/backpost")

    # 1. HTTP redirect downgrade is refused.
    good_specs = [
        _release_spec(
            "v0.2.8", "2026-12-28T12:00:00Z",
            {update_feed.INDEX: json.dumps({"Assets": [pkg_meta]}).encode("utf-8"), pkg_meta["FileName"]: pkg_bytes},
        ),
    ]
    srv_http, th_http, _, _ = _start_multi_release_server(
        srv_ctx, good_specs, cdn_base="http://127.0.0.1:9", host="127.0.0.1",
    )
    try:
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{srv_http.server_port}")
        lines: list[str] = []
        u = updater.Updater(feed=str(tmp_path / "empty"), log=lines.append, rl_check=lambda: False)
        assert u.check() == "failed"
        assert any("http URL" in ln for ln in lines), lines
    finally:
        _stop_server(srv_http, th_http)

    # 2. Tampered package bytes are refused by Velopack's checksum verification.
    tampered_specs = [
        _release_spec(
            "v0.2.8", "2026-12-28T12:00:00Z",
            {
                update_feed.INDEX: json.dumps({"Assets": [pkg_meta]}).encode("utf-8"),
                pkg_meta["FileName"]: pkg_bytes[:-4] + b"XXXX",
            },
        ),
    ]
    srv_bad, th_bad, _, _ = _start_multi_release_server(srv_ctx, tampered_specs, host="127.0.0.1")
    try:
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{srv_bad.server_port}")
        lines = []
        u = updater.Updater(feed=str(tmp_path / "empty"), log=lines.append, rl_check=lambda: False)
        assert u.check() == "failed"
        assert not u.ready() and u.check_failed
        assert any("Checksum did not match" in ln for ln in lines), lines
        assert not (tmp_path / "install" / "packages" / pkg_meta["FileName"]).exists()
    finally:
        _stop_server(srv_bad, th_bad)

    # 3. Path-traversal FileName in releases.win.json is refused during check.
    bad_meta = dict(pkg_meta, FileName="..\\evil.nupkg")
    trav_specs = [
        _release_spec(
            "v0.2.8", "2026-12-28T12:00:00Z",
            {update_feed.INDEX: json.dumps({"Assets": [bad_meta]}).encode("utf-8"), pkg_meta["FileName"]: pkg_bytes},
        ),
    ]
    srv_trav, th_trav, _, _ = _start_multi_release_server(srv_ctx, trav_specs, host="127.0.0.1")
    try:
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{srv_trav.server_port}")
        lines = []
        u = updater.Updater(feed=str(tmp_path / "empty"), log=lines.append, rl_check=lambda: False)
        assert u.check() == "failed"
        assert any("update check failed" in ln and "unsafe file name" in ln for ln in lines), lines
    finally:
        _stop_server(srv_trav, th_trav)

    assert not (playback.instance_dir() / update_feed.STAGE_FOLDER).exists()


def test_delta_fallback_game_start_cleanup_and_stop_cancellation(tmp_path, monkeypatch):
    """Delta patching falls back to full package, game-start cleans up stage, and stop cancels download."""
    downloaded: list[str] = []

    class FakeStage:
        def __init__(self):
            self.cleaned = False

        def has_asset(self, fn):
            return fn in ("d.nupkg", "f.nupkg")

        def download_asset(self, asset, *, stop=None):
            downloaded.append(asset.FileName)

        def cleanup(self):
            self.cleaned = True

    class FakeManager:
        def __init__(self):
            self.calls = 0

        def download_updates(self, info):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("delta patch failed")

    full = SimpleNamespace(Version="0.2.8", FileName="f.nupkg")
    delta = SimpleNamespace(Version="0.2.8", FileName="d.nupkg")
    info = SimpleNamespace(TargetFullRelease=full, DeltasToTarget=[delta])
    stage = FakeStage()
    lines: list[str] = []
    u = updater.Updater(feed=str(tmp_path / "empty"), log=lines.append, rl_check=lambda: False)
    assert u._download(FakeManager(), info, stage) is True
    assert downloaded == ["d.nupkg", "f.nupkg"]
    assert stage.cleaned is True
    assert any("trying full package" in ln for ln in lines)

    stage2 = FakeStage()
    rl_answers = [False, True]
    u2 = updater.Updater(feed=str(tmp_path / "empty"), log=lambda _: None, rl_check=lambda: rl_answers.pop(0))
    monkeypatch.setattr(u2, "_find_locked", lambda: (FakeManager(), info, stage2))
    assert u2.check() == "game"
    assert stage2.cleaned is True

    ca, srv_ctx = _make_chain(tmp_path, "upd-stop", ca_is_ca=True, bc_critical=True)
    pkg_bytes, pkg_meta = _make_nupkg("0.2.8")
    specs = [_release_spec("v0.2.8", "2026-12-28T12:00:00Z", {pkg_meta["FileName"]: pkg_bytes})]
    srv, th, _, _ = _start_multi_release_server(srv_ctx, specs, host="127.0.0.1")
    try:
        orig_https = tls.https_context
        monkeypatch.setattr(tls, "https_context", lambda: _with_trusted_ca(orig_https, ca))
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{srv.server_port}")
        dl_dir = tmp_path / "dl-stop"
        dl_dir.mkdir()
        real_stage = update_feed.GitHubStage(
            dl_dir,
            {pkg_meta["FileName"]: f"https://127.0.0.1:{srv.server_port}/cdn/v0.2.8/{pkg_meta['FileName']}"},
        )
        stopped = threading.Event()
        stopped.set()
        with pytest.raises(OSError, match="cancelled"):
            real_stage.download_asset(SimpleNamespace(**pkg_meta), stop=stopped)
        assert list(dl_dir.iterdir()) == []
    finally:
        _stop_server(srv, th)


def test_no_releases_oversized_response_bad_host_and_symlink_stage(tmp_path, monkeypatch):
    """Empty releases list returns ok; oversized JSON, foreign host, and symlink staging folder are refused."""
    ca, srv_ctx = _make_chain(tmp_path, "upd-edge", ca_is_ca=True, bc_critical=True)
    loc = _make_install(tmp_path / "install", "0.2.7")
    _patch_locator(monkeypatch, loc)
    orig_https = tls.https_context
    monkeypatch.setattr(tls, "https_context", lambda: _with_trusted_ca(orig_https, ca))
    monkeypatch.setattr(update_feed, "GITHUB_REPO", "https://github.com/tester/backpost")

    mode = ["empty"]

    class EdgeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if mode[0] == "empty":
                body = b"[]"
            elif mode[0] == "huge":
                body = b"[" + b" " * 1024 + b"]"
            elif mode[0] == "bad-host":
                body = json.dumps([{
                    "name": "v0.2.8",
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-28T12:00:00Z",
                    "assets": [{
                        "name": update_feed.INDEX,
                        "browser_download_url": "https://evil.example.test/releases.win.json",
                    }],
                }]).encode("utf-8")
            else:
                body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    srv, th = _start_https(srv_ctx, EdgeHandler)
    try:
        monkeypatch.setattr(update_feed, "GITHUB_API_BASE", f"https://127.0.0.1:{srv.server_port}")
        lines: list[str] = []
        u = updater.Updater(feed=str(tmp_path / "empty"), log=lines.append, rl_check=lambda: False)
        assert u.check() == "ok" and not u.ready() and not u.check_failed

        mode[0] = "bad-host"
        lines.clear()
        assert u.check() == "failed"
        assert any("unexpected host" in ln for ln in lines), lines

        mode[0] = "huge"
        monkeypatch.setattr(update_feed, "MAX_JSON_BYTES", 256)
        lines.clear()
        assert u.check() == "failed"
        assert any("exceeds 256 bytes" in ln for ln in lines), lines
    finally:
        _stop_server(srv, th)

    # A junction at update-stage is refused and its target is left untouched.
    import _winapi
    target = tmp_path / "keep-me"
    target.mkdir()
    marker = target / "safe.txt"
    marker.write_text("ok", encoding="utf-8")
    link = playback.instance_dir() / update_feed.STAGE_FOLDER
    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    try:
        with pytest.raises(OSError, match="is a link"):
            update_feed._reset_stage_dir(link)
        assert marker.read_text(encoding="utf-8") == "ok"
    finally:
        link.rmdir()

    assert not (playback.instance_dir() / update_feed.STAGE_FOLDER).exists()
