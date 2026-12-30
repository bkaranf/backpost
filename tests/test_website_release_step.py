"""Tests for filling a release copy of the static website page via tools/website_fill.py and tools/build_release.py."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from backpost import update_feed
from helpers_release_packages import describe, downloads, package
from tests import test_website_page as twp

ROOT = Path(__file__).resolve().parent.parent
REAL_WEBSITE = ROOT / "website"

SAMPLE_VERSION = "0.2.0"
SAMPLE_SHA = "a1b2c3d4" * 8
SAMPLE_URL = "https://github.com/example/backpost/releases/download/v0.2.0/BackpostApp-win-Setup.exe"

MINI_PAGE = (
    "<!doctype html>\n"
    "<html lang=\"en\">\n"
    "<body>\n"
    "  <a class=\"btn\" href=\"#\" data-release=\"url\">Download</a>\n"
    "  <p><b data-release=\"version\">Version 0.1.0</b><span class=\"ph\">placeholder</span></p>\n"
    "  <p><code data-release=\"sha256\">" + ("0" * 64) + "</code><span class=\"ph\">placeholder</span></p>\n"
    "  <a href=\"#\" data-release=\"privacy\">Privacy</a>\n"
    "</body>\n"
    "</html>\n"
)


@pytest.fixture
def wf():
    spec = importlib.util.spec_from_file_location("website_fill_under_test", ROOT / "tools" / "website_fill.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("BACKPOST_DOWNLOAD_URL", raising=False)
    spec = importlib.util.spec_from_file_location("build_release_website_test", ROOT / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _copy_real_website(tmp_path: Path) -> Path:
    src = tmp_path / "website-src"
    shutil.copytree(REAL_WEBSITE, src)
    return src


def _write_mini_site(folder: Path, html: str = MINI_PAGE) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_bytes(html.encode("utf-8"))
    (folder / "site.css").write_bytes(b"body { color: #fff; }\n")
    return folder


def _strip_expected_spans_from_source(src_text: str) -> str:
    """Cut the exact changed spans out of the real source index.html so the remaining bytes can be compared."""
    out = src_text
    out = out.replace('href="#" data-release="url"', 'href="<URL>" data-release="url"', 1)
    for key in ("source", "privacy", "security", "changelog", "license", "issues"):
        out = out.replace(f'href="#" data-release="{key}"', f'href="<{key.upper()}>" data-release="{key}"')
    out = out.replace(
        '<b data-release="version">Version 0.1.0</b><span class="ph">placeholder</span>',
        '<b data-release="version"><VER></b>',
        1,
    )
    out = out.replace(
        f'<code data-release="sha256">{"0" * 64}</code><span\n'
        '            class="ph">placeholder, the real hash comes with the release</span>',
        '<code data-release="sha256"><SHA></code>',
        1,
    )
    return out


def _strip_expected_spans_from_filled(
    filled_text: str, *, version: str, sha256: str, url: str, link_urls: dict[str, str]
) -> str:
    out = filled_text
    out = out.replace(f'href="{url}" data-release="url"', 'href="<URL>" data-release="url"', 1)
    for key, target in link_urls.items():
        out = out.replace(f'href="{target}" data-release="{key}"', f'href="<{key.upper()}>" data-release="{key}"')
    out = out.replace(
        f'<b data-release="version">Version {version}</b>',
        '<b data-release="version"><VER></b>',
        1,
    )
    out = out.replace(
        f'<code data-release="sha256">{sha256}</code>',
        '<code data-release="sha256"><SHA></code>',
        1,
    )
    return out


def test_fill_real_website_replaces_only_release_spots_and_copies_all_assets(wf, tmp_path, capsys):
    src = _copy_real_website(tmp_path)
    dest = tmp_path / "filled"
    src_bytes = (src / "index.html").read_bytes()

    result = wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
    assert result == dest.resolve()
    out = capsys.readouterr().out
    assert SAMPLE_URL in out

    filled_bytes = (dest / "index.html").read_bytes()
    assert b"\r\n" not in filled_bytes
    filled_text = filled_bytes.decode("utf-8")
    src_text = src_bytes.decode("utf-8")
    link_urls = wf.repo_link_urls()

    # Parse with standard library parser and verify spots, repo links, and removed badges.
    doc, errors = twp._parse_html_text(filled_text)
    assert errors == []
    url_el = [el for el in doc.iter_elements() if el.attrs.get("data-release") == "url"]
    ver_el = [el for el in doc.iter_elements() if el.attrs.get("data-release") == "version"]
    sha_el = [el for el in doc.iter_elements() if el.attrs.get("data-release") == "sha256"]
    assert len(url_el) == 1 and url_el[0].attrs["href"] == SAMPLE_URL
    assert len(ver_el) == 1 and ver_el[0].text() == f"Version {SAMPLE_VERSION}"
    assert len(sha_el) == 1 and sha_el[0].text() == SAMPLE_SHA
    for key, expected_href in link_urls.items():
        els = [el for el in doc.iter_elements() if el.attrs.get("data-release") == key]
        assert els and all(el.attrs.get("href") == expected_href for el in els), (key, els)
    assert [el for el in doc.iter_elements() if "data-release" in el.attrs and el.attrs.get("href") == "#"] == []
    assert [el for el in doc.iter_elements() if "ph" in el.attrs.get("class", "").split()] == []

    # Every other byte of index.html is identical once the changed spans are cut out.
    assert _strip_expected_spans_from_filled(
        filled_text, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL, link_urls=link_urls
    ) == _strip_expected_spans_from_source(src_text)

    # site.css and every picture are copied byte for byte.
    src_files = sorted(p.relative_to(src) for p in src.rglob("*") if p.is_file())
    dest_files = sorted(p.relative_to(dest) for p in dest.rglob("*") if p.is_file())
    assert dest_files == src_files
    for rel in src_files:
        if rel != Path("index.html"):
            assert (dest / rel).read_bytes() == (src / rel).read_bytes(), rel

    # Tracked website/index.html is untouched and its placeholder test still passes.
    tracked_doc, tracked_errors = twp._parse_html(REAL_WEBSITE / "index.html")
    assert tracked_errors == []
    twp.test_release_placeholders_intact(tracked_doc)


def test_fill_without_url_uses_public_repo_versioned_release_url_and_fills_all_links(wf, tmp_path, capsys):
    src = _copy_real_website(tmp_path)
    dest = tmp_path / "filled"

    wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=None)
    expected_url = (
        f"https://github.com/{update_feed.PUBLIC_REPO}/releases/download/v{SAMPLE_VERSION}/BackpostApp-win-Setup.exe"
    )
    assert wf.default_download_url(version=SAMPLE_VERSION) == expected_url
    out = capsys.readouterr().out
    assert expected_url in out

    filled_text = (dest / "index.html").read_bytes().decode("utf-8")
    src_text = (src / "index.html").read_bytes().decode("utf-8")
    link_urls = wf.repo_link_urls()
    doc, errors = twp._parse_html_text(filled_text)
    assert errors == []
    url_el = [el for el in doc.iter_elements() if el.attrs.get("data-release") == "url"][0]
    assert url_el.attrs["href"] == expected_url
    source_els = [el for el in doc.iter_elements() if el.attrs.get("data-release") == "source"]
    assert len(source_els) == 2 and all(el.attrs["href"] == update_feed.GITHUB_REPO for el in source_els)
    assert [el for el in doc.iter_elements() if "data-release" in el.attrs and el.attrs.get("href") == "#"] == []
    assert _strip_expected_spans_from_filled(
        filled_text, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=expected_url, link_urls=link_urls
    ) == _strip_expected_spans_from_source(src_text)


def test_spaced_ph_badge_leaves_no_doubled_space(wf, tmp_path):
    html = MINI_PAGE.replace(
        '<b data-release="version">Version 0.1.0</b><span class="ph">placeholder</span>',
        '<b data-release="version">Version 0.1.0</b> <span class="ph">placeholder</span> beta',
    )
    src = _write_mini_site(tmp_path / "src", html)
    dest = tmp_path / "dest"
    wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA)
    filled = (dest / "index.html").read_bytes().decode("utf-8")
    assert '<b data-release="version">Version 0.2.0</b> beta' in filled
    assert "  beta" not in filled


@pytest.mark.parametrize("bad_sha", ["0" * 63, "0" * 65, "A" * 64, "g" * 64])
def test_refuses_invalid_sha256_and_writes_nothing(wf, tmp_path, bad_sha):
    src = _write_mini_site(tmp_path / "src")
    dest = tmp_path / "dest"
    with pytest.raises(SystemExit, match="sha256"):
        wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=bad_sha)
    assert not dest.exists()


def test_refuses_version_mismatch_and_invalid_version(wf, tmp_path):
    src = _write_mini_site(tmp_path / "src")
    dest = tmp_path / "dest"
    with pytest.raises(SystemExit, match="does not match built version"):
        wf.fill_website(src, dest, version="0.2.1", sha256=SAMPLE_SHA, built_version="0.2.0")
    assert not dest.exists()

    with pytest.raises(SystemExit, match="version"):
        wf.fill_website(src, dest, version="not-a-version", sha256=SAMPLE_SHA)
    assert not dest.exists()


@pytest.mark.parametrize("mutator, pattern", [
    (lambda h: h.replace('data-release="url"', 'data-other="url"'), "lacks data-release='url'"),
    (lambda h: h.replace('data-release="version"', 'data-other="version"'), "lacks data-release='version'"),
    (lambda h: h.replace('data-release="sha256"', 'data-other="sha256"'), "lacks data-release='sha256'"),
    (
        lambda h: h.replace("</body>", '  <a href="#" data-release="url">Again</a>\n</body>'),
        "holds data-release='url' 2 times",
    ),
    (
        lambda h: h.replace("</body>", '  <b data-release="version">Version 0.1.0</b>\n</body>'),
        "holds data-release='version' 2 times",
    ),
    (
        lambda h: h.replace("</body>", f'  <code data-release="sha256">{"0" * 64}</code>\n</body>'),
        "holds data-release='sha256' 2 times",
    ),
    (
        lambda h: h.replace('href="#" data-release="url"', f'href="{SAMPLE_URL}" data-release="url"'),
        "expected placeholder '#'",
    ),
    (
        lambda h: h.replace("Version 0.1.0", "Version 0.9.9"),
        "expected placeholder 'Version 0.1.0'",
    ),
    (
        lambda h: h.replace("0" * 64, SAMPLE_SHA),
        "expected placeholder 64 zeros",
    ),
    (
        lambda h: h.replace("</body>", '  <a href="#" data-release="unknown">X</a>\n</body>'),
        "unknown data-release",
    ),
    (
        lambda h: h.replace('href="#" data-release="privacy"',
                            'href="https://github.com/example/backpost/blob/main/PRIVACY.md" data-release="privacy"'),
        "data-release='privacy' href is 'https://github.com/example/backpost/blob/main/PRIVACY.md', "
        "expected placeholder '#'",
    ),
])
def test_refuses_missing_duplicate_or_prefilled_spots(wf, tmp_path, mutator, pattern):
    src = _write_mini_site(tmp_path / "src", mutator(MINI_PAGE))
    dest = tmp_path / "dest"
    with pytest.raises(SystemExit, match=re.escape(pattern)):
        wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA)
    assert not dest.exists()


def test_refuses_dest_inside_src_or_tracked_website(wf, tmp_path):
    src = _write_mini_site(tmp_path / "src")
    for bad_dest in (src, src / "nested", REAL_WEBSITE, REAL_WEBSITE / "out"):
        with pytest.raises(SystemExit, match="inside"):
            wf.fill_website(src, bad_dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA)
    assert not (src / "nested").exists()
    assert not (REAL_WEBSITE / "out").exists()


def test_mid_copy_failure_leaves_no_dest_and_no_temp_dir(wf, tmp_path):
    src = _write_mini_site(tmp_path / "src")
    (src / "img").mkdir()
    (src / "img" / "a.png").write_bytes(b"png-a")
    (src / "img" / "b.png").write_bytes(b"png-b")
    dest = tmp_path / "out" / "website"

    copied_count = 0

    def failing_copy(s, d):
        nonlocal copied_count
        copied_count += 1
        if copied_count == 2:
            raise OSError("simulated disk full")
        shutil.copy2(s, d)

    with pytest.raises(OSError, match="simulated disk full"):
        wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, copy=failing_copy)
    assert not dest.exists()
    assert list(dest.parent.iterdir()) == []


def test_verify_filled_html_rejects_tampered_copy(wf):
    filled = wf._render_filled_html(MINI_PAGE, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
    wf.verify_filled_html(MINI_PAGE, filled, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)

    with pytest.raises(SystemExit, match="verify failed"):
        wf.verify_filled_html(
            MINI_PAGE,
            filled.replace("Download", "Tampered"),
            version=SAMPLE_VERSION,
            sha256=SAMPLE_SHA,
            url=SAMPLE_URL,
        )

    with pytest.raises(SystemExit, match="verify failed"):
        wf.verify_filled_html(
            MINI_PAGE,
            filled.replace("Version 0.2.0</b>", 'Version 0.2.0</b><span class="ph">left</span>'),
            version=SAMPLE_VERSION,
            sha256=SAMPLE_SHA,
            url=SAMPLE_URL,
        )


def test_pack_skips_the_vpk_update_check(br, tmp_path, monkeypatch):
    monkeypatch.setattr(br, "vpk_exe", lambda: "vpk")
    out_dir = tmp_path / "staging"
    out_dir.mkdir()
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        (out_dir / br.SETUP_EXE).write_bytes(b"fake-setup-installer-bytes")
        return subprocess.CompletedProcess(cmd, 0)

    br.pack("0.2.0", out_dir, run=fake_run)
    assert [c[:3] for c in calls] == [["vpk", "--skip-updates", "pack"]]


def test_pack_writes_filled_website_matching_sha256sums_and_reads_download_url(br, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(br, "vpk_exe", lambda: "vpk")
    pid = br.PACK_ID
    out_dir = tmp_path / "staging"
    out_dir.mkdir()

    def fake_run(cmd, **kw):
        (out_dir / br.SETUP_EXE).write_bytes(b"fake-setup-installer-bytes")
        (out_dir / f"{pid}-win-Portable.zip").write_bytes(b"fake-portable-bytes")
        (out_dir / f"{pid}-0.2.0-full.nupkg").write_bytes(b"fake-full-bytes")
        (out_dir / "releases.win.json").write_text('{"Assets": []}', encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    # Each execution of tools/website_fill.py is counted: both pack calls use one loaded copy of it.
    fill_runs = []
    real_spec = importlib.util.spec_from_file_location

    def counted_spec(name, location, *args, **kwargs):
        spec = real_spec(name, location, *args, **kwargs)
        if Path(location).name == "website_fill.py":
            real_exec = spec.loader.exec_module
            spec.loader.exec_module = lambda module: (fill_runs.append(name), real_exec(module))[1]
        return spec

    monkeypatch.setattr(importlib.util, "spec_from_file_location", counted_spec)

    # First run without BACKPOST_DOWNLOAD_URL: fills the default versioned release URL from PUBLIC_REPO.
    expected_default_url = f"https://github.com/{update_feed.PUBLIC_REPO}/releases/download/v0.2.0/{br.SETUP_EXE}"
    br.pack("0.2.0", out_dir, run=fake_run)
    out = capsys.readouterr().out
    assert expected_default_url in out

    sums_lines = (out_dir / br.SHA256SUMS).read_text(encoding="utf-8").splitlines()
    setup_line = [ln for ln in sums_lines if ln.endswith(f"  {br.SETUP_EXE}")]
    assert len(setup_line) == 1
    expected_sha = setup_line[0].split("  ", 1)[0]

    filled_index = out_dir / br.WEBSITE_DIR / "index.html"
    assert filled_index.is_file()
    doc, errors = twp._parse_html(filled_index)
    assert errors == []
    assert [el for el in doc.iter_elements() if el.attrs.get("data-release") == "sha256"][0].text() == expected_sha
    assert [el for el in doc.iter_elements() if el.attrs.get("data-release") == "version"][0].text() == "Version 0.2.0"
    assert (
        [el for el in doc.iter_elements() if el.attrs.get("data-release") == "url"][0].attrs["href"]
        == expected_default_url
    )
    assert [el for el in doc.iter_elements() if "data-release" in el.attrs and el.attrs.get("href") == "#"] == []

    # Second run with BACKPOST_DOWNLOAD_URL set: replaces website/ atomically and overrides href.
    monkeypatch.setenv(br.DOWNLOAD_URL_ENV, SAMPLE_URL)
    br.pack("0.2.0", out_dir, run=fake_run)
    doc2, errors2 = twp._parse_html(filled_index)
    assert errors2 == []
    assert [el for el in doc2.iter_elements() if el.attrs.get("data-release") == "url"][0].attrs["href"] == SAMPLE_URL
    # No stray temp or backup directories left beside website/.
    assert [p.name for p in out_dir.iterdir() if p.name.startswith(".website.")] == []
    # One run when this test loads the helper first, none when an earlier test in this process loaded it.
    assert len(fill_runs) <= 1, fill_runs


def test_no_release_step_copies_or_changes_the_website_folder(br, tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", "https://github.com/example/backpost")
    pid = br.PACK_ID
    staging = tmp_path / "staging"
    staging.mkdir()

    full_name = f"{pid}-0.2.0-full.nupkg"
    delta_name = f"{pid}-0.2.0-delta.nupkg"
    portable_name = f"{pid}-win-Portable.zip"
    package(staging / full_name, "0.2.0")
    (staging / delta_name).write_bytes(b"delta-2")
    assert [p.name for p in downloads(staging, pid, "0.2.0")] == [br.SETUP_EXE, portable_name]
    sha1 = hashlib.sha1((staging / full_name).read_bytes()).hexdigest().upper()
    (staging / "releases.win.json").write_text(
        json.dumps({"Assets": [{"FileName": full_name}, {"FileName": delta_name}]}),
        encoding="utf-8",
    )
    (staging / "assets.win.json").write_text(
        json.dumps([{"RelativeFileName": full_name}, {"RelativeFileName": delta_name}]),
        encoding="utf-8",
    )
    (staging / "RELEASES").write_text(f"{sha1} {full_name} 6\n", encoding="utf-8")
    # A leftover crashed temp folder beside website/ is never listed in SHA256SUMS.txt or touched by prune_feed.
    crashed_tmp = staging / ".website.tmp-crashed"
    crashed_tmp.mkdir()
    (crashed_tmp / "index.html").write_bytes(b"half")
    br.write_sha256sums("0.2.0", staging)
    sums_text = (staging / br.SHA256SUMS).read_text(encoding="utf-8")
    assert ".website" not in sums_text and "website" not in sums_text
    describe(br, staging, "0.2.0", SAMPLE_URL)
    assert not crashed_tmp.exists()
    website_before = (staging / br.WEBSITE_DIR / "index.html").read_bytes()

    # prune_feed leaves website/ intact (and ignores any leftover .website.tmp-*).
    crashed_tmp.mkdir()
    br.prune_feed(staging, keep=1)
    assert not (staging / delta_name).exists()
    assert (staging / br.WEBSITE_DIR / "index.html").read_bytes() == website_before
    assert crashed_tmp.is_dir()

    # promote() copies no website/ folder and keeps the exact feed file order.
    feed = tmp_path / "feed"
    feed.mkdir()
    copied = br.promote(staging, feed)
    assert br.WEBSITE_DIR not in copied
    assert not (feed / br.WEBSITE_DIR).exists()
    assert copied[-3:] == ["RELEASES", "releases.win.json", "assets.win.json"]

    # github_stage() reads the filled page, with its custom download link, and copies no website/ folder.
    gh_out = tmp_path / "gh"
    staged = br.github_stage(staging, gh_out, feed=tmp_path / "other-feed", onedir=tmp_path / "onedir")
    assert br.WEBSITE_DIR not in staged
    assert not (gh_out / "0.2.0" / br.WEBSITE_DIR).exists()
    assert (staging / br.WEBSITE_DIR / "index.html").read_bytes() == website_before


def test_html_edge_cases_fill_correctly_or_refuse_without_writing(wf, tmp_path):
    """Point 1 edge cases: CRLF, tabs, before/after badges, line breaks, entities, href forms,
    comments/scripts/styles, non-adjacent ph badges, non-ASCII offsets, BOM, and duplicate href."""
    # CRLF preserved everywhere except filled spans.
    crlf_src = MINI_PAGE.replace("\n", "\r\n")
    src = _write_mini_site(tmp_path / "crlf-src", crlf_src)
    dest = tmp_path / "crlf-dest"
    wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
    crlf_out = (dest / "index.html").read_bytes().decode("utf-8")
    assert "\r\n" in crlf_out and f"Version {SAMPLE_VERSION}" in crlf_out and SAMPLE_SHA in crlf_out
    assert crlf_out.count("\r\n") == crlf_src.count("\r\n")

    # Tab before badge, badge BEFORE and AFTER spot, line break before badge, non-adjacent ph badge stays.
    tricky = (
        "<!doctype html>\n<html lang=\"en\">\n<body>\n"
        "  <!-- <b data-release=\"version\">Version 0.1.0</b> -->\n"
        "  <script>var s = '<code data-release=\"sha256\">000</code>';</script>\n"
        "  <style>/* <a href=\"#\" data-release=\"url\">x</a> */</style>\n"
        "  <span>\u00b7 \u2014 \u00e9 \U0001f680</span>"
        "<a class=\"btn\" HREF='#' data-release=\"url\">Download &amp; install</a>\n"
        "  <p><span class=\"ph\">pre</span> <b data-release=\"version\">Version 0.1.0</b>\t"
        "<span class=\"ph\">post</span></p>\n"
        "  <p><code data-release=\"sha256\">" + ("0" * 64) + "</code>\n"
        "  <span class=\"ph\">after-nl</span></p>\n"
        "  <p><span class=\"ph\">keep-me</span></p>\n"
        "</body>\n</html>\n"
    )
    t_src = _write_mini_site(tmp_path / "tricky-src", tricky)
    t_dest = tmp_path / "tricky-dest"
    wf.fill_website(t_src, t_dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
    filled = (t_dest / "index.html").read_bytes().decode("utf-8")
    assert f"HREF='{SAMPLE_URL}'" in filled
    assert "Download &amp; install" in filled
    assert f"<p><b data-release=\"version\">Version {SAMPLE_VERSION}</b></p>" in filled
    assert "pre</span>" not in filled and "post</span>" not in filled and "after-nl</span>" not in filled
    assert '<span class="ph">keep-me</span>' in filled
    assert '<!-- <b data-release="version">Version 0.1.0</b> -->' in filled
    assert "<script>var s = '<code data-release=\"sha256\">000</code>';</script>" in filled
    assert '<style>/* <a href="#" data-release="url">x</a> */</style>' in filled

    # Unquoted href=# and comment right after a spaced badge.
    unquoted = (
        MINI_PAGE
        .replace('href="#"', "href=#")
        .replace('</b><span class="ph">placeholder</span>', '</b> <span class="ph">placeholder</span><!-- note -->')
    )
    u_src = _write_mini_site(tmp_path / "unq-src", unquoted)
    u_dest = tmp_path / "unq-dest"
    wf.fill_website(u_src, u_dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
    u_out = (u_dest / "index.html").read_bytes().decode("utf-8")
    assert f"href={SAMPLE_URL} data-release=\"url\"" in u_out
    assert f'<b data-release="version">Version {SAMPLE_VERSION}</b> <!-- note -->' in u_out

    # UTF-8 BOM (including a spot on line 1 right after the BOM) fills with exact offsets.
    bom_html = (
        "\ufeff<a href=\"#\" data-release=\"url\">dl</a>"
        "<b data-release=\"version\">Version 0.1.0</b><span class=\"ph\">ph</span>"
        "<code data-release=\"sha256\">" + ("0" * 64) + "</code><span class=\"ph\">ph</span>\n"
    )
    b_src = _write_mini_site(tmp_path / "bom-src", bom_html)
    b_dest = tmp_path / "bom-dest"
    wf.fill_website(b_src, b_dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
    b_bytes = (b_dest / "index.html").read_bytes()
    assert b_bytes.startswith(b"\xef\xbb\xbf")
    assert f'<a href="{SAMPLE_URL}" data-release="url">dl</a>' in b_bytes.decode("utf-8")

    # Entity inside version spot or duplicate href attribute is refused before writing.
    for tag, bad_html, msg in (
        ("entity", MINI_PAGE.replace("Version 0.1.0", "Version &amp; 0.1.0"), "expected placeholder"),
        ("duphref", MINI_PAGE.replace('href="#"', 'href="https://other.invalid/" href="#"'), "exactly one href"),
    ):
        e_src = _write_mini_site(tmp_path / f"bad-{tag}", bad_html)
        e_dest = tmp_path / f"out-{tag}"
        with pytest.raises(SystemExit, match=msg):
            wf.fill_website(e_src, e_dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
        assert not e_dest.exists()


@pytest.mark.parametrize("bad_version", ["0.2.0<script>", "0.2.0\n"])
def test_refuses_unsafe_version_characters(wf, tmp_path, bad_version):
    src = _write_mini_site(tmp_path / "src")
    dest = tmp_path / "dest"
    with pytest.raises(SystemExit, match="version"):
        wf.fill_website(src, dest, version=bad_version, sha256=SAMPLE_SHA)
    assert not dest.exists()


@pytest.mark.parametrize("bad_url", [
    # urlparse lowers the scheme, so only the "https://" prefix check refuses this one
    "HTTPS://github.com/example/backpost/releases/download/v0.2.0/BackpostApp-win-Setup.exe",
    "http://github.com/example/backpost/releases/download/v0.2.0/BackpostApp-win-Setup.exe",
    "https:///BackpostApp-win-Setup.exe",
    "https://:443/BackpostApp-win-Setup.exe",
    "https://user@/BackpostApp-win-Setup.exe",
    "https://user:pass@example.com/BackpostApp-win-Setup.exe",
    "https://github.com/example/backpost/releases/download/v0.2.0/BackpostApp-win-Setup.exe?",
    "https://github.com/example/backpost/releases/download/v0.2.0/BackpostApp-win-Setup.exe#",
    "https://github.com/example/backpost/releases/download/v0.2.0/BackpostApp-win-Setup.exe#frag",
    'https://github.com/a"b/BackpostApp-win-Setup.exe',
    "https://github.com/a'b/BackpostApp-win-Setup.exe",
    "https://github.com/a b/BackpostApp-win-Setup.exe",
    "https://github.com/a<b/BackpostApp-win-Setup.exe",
    "https://github.com/a\nb/BackpostApp-win-Setup.exe",
    "https://github.com/a&b/BackpostApp-win-Setup.exe",
    "https://github.com/a`b/BackpostApp-win-Setup.exe",
    "https://github.com/example/backpost/releases/download/v0.2.0/evilBackpostApp-win-Setup.exe",
    "https://github.com/example/backpost/releases/latest/download/BackpostApp-win-Setup.exe",
    "https://BackpostApp-win-Setup.exe",  # the file name as the host: no path
])
def test_refuses_unsafe_or_malformed_download_urls(wf, tmp_path, bad_url):
    src = _write_mini_site(tmp_path / "src")
    dest = tmp_path / "dest"
    with pytest.raises(SystemExit, match="download_url"):
        wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=bad_url)
    assert not dest.exists()


def test_verify_filled_html_checks_all_tamper_classes_and_rejects_self_compare(wf):
    filled = wf._render_filled_html(MINI_PAGE, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)
    wf.verify_filled_html(MINI_PAGE, filled, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)

    # Cannot pass by comparing a filled copy with itself.
    with pytest.raises(SystemExit, match="verify failed"):
        wf.verify_filled_html(filled, filled, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)

    # Cannot pass when source is already pre-filled even if filled differs slightly.
    with pytest.raises(SystemExit, match="verify failed"):
        wf.verify_filled_html(
            filled + " ",
            filled,
            version=SAMPLE_VERSION,
            sha256=SAMPLE_SHA,
            url=SAMPLE_URL,
        )

    tampered_cases = [
        ("dropped attr", filled.replace(' class="btn"', "")),
        ("reordered attrs", filled.replace(f'class="btn" href="{SAMPLE_URL}"', f'href="{SAMPLE_URL}" class="btn"')),
        ("wrong hash", filled.replace(SAMPLE_SHA, "f" * 64)),
        (
            "badge left before",
            filled.replace('<b data-release="version">', '<span class="ph">x</span><b data-release="version">'),
        ),
        (
            "badge left after",
            filled.replace(
                f"Version {SAMPLE_VERSION}</b>",
                f'Version {SAMPLE_VERSION}</b><span class="ph">x</span>',
            ),
        ),
    ]
    for _label, bad in tampered_cases:
        with pytest.raises(SystemExit, match="verify failed"):
            wf.verify_filled_html(MINI_PAGE, bad, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, url=SAMPLE_URL)


def test_move_into_place_replaces_whole_retries_permission_error_and_cleans_stale_temps(wf, tmp_path):
    src = _write_mini_site(tmp_path / "src")
    dest = tmp_path / "deep" / "parent" / "website"

    # Missing parent is created and filled cleanly.
    wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA)
    assert (dest / "index.html").is_file()

    # Existing folder with an extra stale file is replaced whole; stale crashed temp dirs are cleaned up.
    (dest / "stale.txt").write_bytes(b"old-build")
    stale_tmp = dest.parent / ".website.tmp-crashed"
    stale_old = dest.parent / ".website.old-crashed"
    stale_tmp.mkdir()
    stale_old.mkdir()

    # Simulate transient Windows Defender PermissionError on first two renames, then succeed.
    attempts = 0
    sleeps: list[float] = []
    real_rename = os.rename

    def flaky_rename(s, d):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError(13, "locked by scanner")
        return real_rename(s, d)

    wf.fill_website(
        src, dest, version="0.2.1", sha256=SAMPLE_SHA, url=SAMPLE_URL,
        rename=flaky_rename, sleep=sleeps.append,
    )
    assert attempts >= 4 and sleeps == [wf.RENAME_DELAY_S, wf.RENAME_DELAY_S]
    assert not (dest / "stale.txt").exists()
    assert not stale_tmp.exists() and not stale_old.exists()
    assert "Version 0.2.1" in (dest / "index.html").read_text(encoding="utf-8")

    # Persistent PermissionError on second rename rolls back the old folder cleanly.
    rename_calls = 0

    def fail_second_rename(s, d):
        nonlocal rename_calls
        rename_calls += 1
        if rename_calls == 1:
            return real_rename(s, d)  # dest -> backup succeeds
        if rename_calls <= 1 + wf.RENAME_ATTEMPTS:
            raise PermissionError(13, "persistent lock")
        return real_rename(s, d)  # rollback backup -> dest succeeds

    sleeps.clear()
    with pytest.raises(PermissionError, match="persistent lock"):
        wf.fill_website(
            src, dest, version="0.2.2", sha256=SAMPLE_SHA,
            rename=fail_second_rename, sleep=sleeps.append,
        )
    assert "Version 0.2.1" in (dest / "index.html").read_text(encoding="utf-8")
    assert [p.name for p in dest.parent.iterdir() if p.name.startswith(".website.")] == []


def test_refuses_dest_through_junction_or_dotdot_escape_and_non_dir_dest(wf, tmp_path):
    src = _write_mini_site(tmp_path / "src")
    # Relative dot-dot path climbing out of sibling and back into src.
    dotdot = tmp_path / "sibling" / ".." / "src" / "sub"
    with pytest.raises(SystemExit, match="inside"):
        wf.fill_website(src, dotdot, version=SAMPLE_VERSION, sha256=SAMPLE_SHA)
    assert not (src / "sub").exists()

    # Junction pointing to src.
    junc = tmp_path / "junc-to-src"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(src), str(junc))
    else:
        os.symlink(src, junc, target_is_directory=True)
    with pytest.raises(SystemExit, match="inside"):
        wf.fill_website(src, junc / "sub", version=SAMPLE_VERSION, sha256=SAMPLE_SHA)
    assert not (src / "sub").exists()

    # Existing regular file at dest is refused before writing.
    file_dest = tmp_path / "dest-file"
    file_dest.write_bytes(b"not-a-dir")
    with pytest.raises(SystemExit, match="not a folder"):
        wf.fill_website(src, file_dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA)
    assert file_dest.read_bytes() == b"not-a-dir"


def test_pack_checks_built_version_from_onedir_and_handles_empty_env_and_missing_website(
    br, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(br, "vpk_exe", lambda: "vpk")
    out_dir = tmp_path / "staging"
    out_dir.mkdir()
    onedir = tmp_path / "onedir"
    info_path = onedir / "_internal" / "backpost" / "build_info.json"
    info_path.parent.mkdir(parents=True)
    info_path.write_text(json.dumps({"version": "0.2.0", "sha": "abc1234"}), encoding="utf-8")

    def fake_run(cmd, **kw):
        target = Path(cmd[cmd.index("--outputDir") + 1])
        (target / br.SETUP_EXE).write_bytes(b"setup-payload")
        (target / f"{br.PACK_ID}-0.2.0-full.nupkg").write_bytes(b"full-payload")
        return subprocess.CompletedProcess(cmd, 0)

    # Version mismatch against onedir build_info.json is refused and writes no website/.
    with pytest.raises(SystemExit, match="does not match built version"):
        br.pack("0.2.1", out_dir, run=fake_run, onedir=onedir)
    assert not (out_dir / br.WEBSITE_DIR).exists()

    # Empty BACKPOST_DOWNLOAD_URL env falls back to default PUBLIC_REPO versioned release URL.
    monkeypatch.setenv(br.DOWNLOAD_URL_ENV, "")
    br.pack("0.2.0", out_dir, run=fake_run, onedir=onedir)
    out = capsys.readouterr().out
    assert f"https://github.com/{update_feed.PUBLIC_REPO}/releases/download/v0.2.0/{br.SETUP_EXE}" in out
    assert (out_dir / br.WEBSITE_DIR / "index.html").is_file()

    # Missing build_info.json when onedir is provided is refused.
    info_path.unlink()
    with pytest.raises(SystemExit, match="built version file missing"):
        br.pack("0.2.0", tmp_path / "staging2", run=fake_run, onedir=onedir)

    # Fallback setup with non-SETUP_EXE name cannot diverge from SHA256SUMS.txt: refused.
    other_dir = tmp_path / "other-setup"
    other_dir.mkdir()

    def wrong_setup_run(cmd, **kw):
        (other_dir / f"{br.PACK_ID}-Setup.exe").write_bytes(b"other-setup")
        return subprocess.CompletedProcess(cmd, 0)

    with pytest.raises(SystemExit, match=re.escape(br.SETUP_EXE)):
        br.pack("0.2.0", other_dir, run=wrong_setup_run)
    assert not (other_dir / br.WEBSITE_DIR).exists()

    # When default WEBSITE_SRC is absent (stripped tree), pack() skips website with one clear line.
    monkeypatch.setattr(br, "WEBSITE_SRC", tmp_path / "absent-website")
    skip_dir = tmp_path / "skip-stage"
    skip_dir.mkdir()

    def skip_run(cmd, **kw):
        (skip_dir / br.SETUP_EXE).write_bytes(b"setup-skip")
        return subprocess.CompletedProcess(cmd, 0)

    br.pack("0.2.0", skip_dir, run=skip_run)
    skip_out = capsys.readouterr().out
    assert "website: skipped" in skip_out
    assert not (skip_dir / br.WEBSITE_DIR).exists()

    # Explicit --download-url when default WEBSITE_SRC is absent is refused rather than silently skipped.
    with pytest.raises(SystemExit, match="not a folder"):
        br.pack("0.2.0", skip_dir, run=skip_run, download_url=SAMPLE_URL)


@pytest.mark.parametrize("argv", [
    ["--no-pack", "--download-url", SAMPLE_URL],
    ["--install-only", "x.exe", "--download-url", SAMPLE_URL],
    ["--ship", "1", "--download-url", SAMPLE_URL],
    ["--promote", "staging", "--download-url", SAMPLE_URL],
    ["--github-stage", "staging", "out", "--download-url", SAMPLE_URL],
    ["--backup-owner-db", "dest", "--release", "1", "--download-url", SAMPLE_URL],
])
def test_non_pack_cli_modes_refuse_download_url_by_name(br, argv, capsys):
    with pytest.raises(SystemExit) as exc:
        br.main(argv)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--download-url" in err, (argv, err)


@pytest.mark.parametrize("bad_repo", ["", f"{update_feed.PLACEHOLDER_OWNER}/backpost", "../backpost", "acme/..", "acme/.", "no-slash"])
def test_refuses_invalid_or_placeholder_repo(wf, tmp_path, bad_repo):
    src = _write_mini_site(tmp_path / "src")
    dest = tmp_path / "dest"
    with pytest.raises(SystemExit, match="repo"):
        wf.fill_website(src, dest, version=SAMPLE_VERSION, sha256=SAMPLE_SHA, repo=bad_repo)
    assert not dest.exists()
