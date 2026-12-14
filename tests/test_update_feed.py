"""GitHub Releases as the update feed. update_feed.choose order (env, folder, GitHub, none), the placeholder,
Updater.check building its velopack source per check, and build_release.github_stage. Fakes only: velopack is a
stub module in sys.modules, no network, no subprocess, tmp folders only."""
from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from backpost import app as rapp
from backpost import update_feed

ROOT = Path(__file__).resolve().parent.parent
REAL_REPO = "https://github.com/someone/backpost"
# built at run time, so no tracked file holds a placeholder the release gate or the public cut would find
PLACEHOLDER_OWNER = update_feed.PLACEHOLDER_OWNER
PLACEHOLDER_REPO = f"https://github.com/{PLACEHOLDER_OWNER}/backpost"


@pytest.fixture
def fake_velopack(monkeypatch):
    """A velopack stand-in: records each UpdateManager source and GithubSource; check_for_updates finds nothing."""
    seen = {"managers": [], "github": []}
    mod = types.ModuleType("velopack")

    class GithubSource:
        def __init__(self, repo_url, access_token=None, prerelease=False):
            self.repo_url, self.access_token, self.prerelease = repo_url, access_token, prerelease
            seen["github"].append(self)

    class UpdateManager:
        def __init__(self, source=None, options=None, locator=None):
            seen["managers"].append(source)

        def check_for_updates(self):
            return None

    mod.GithubSource, mod.UpdateManager = GithubSource, UpdateManager
    monkeypatch.setitem(sys.modules, "velopack", mod)
    return seen


# ---------------------------------------------------------------- choose: the order
def test_env_feed_wins_over_everything(tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    local = tmp_path / "releases"
    local.mkdir()
    assert update_feed.choose(str(tmp_path / "env"), str(local)) == ("folder", str(tmp_path / "env"))


def test_existing_local_folder_comes_before_github(tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    local = tmp_path / "releases"
    local.mkdir()
    assert update_feed.choose(None, str(local)) == ("folder", str(local))


def test_missing_local_folder_falls_to_github(tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    assert update_feed.choose(None, str(tmp_path / "releases")) == ("github", REAL_REPO)


def test_placeholder_repo_gives_none(tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", PLACEHOLDER_REPO)
    kind, why = update_feed.choose(None, str(tmp_path / "releases"))
    assert kind == "none" and str(tmp_path / "releases") in why, (kind, why)
    low = PLACEHOLDER_OWNER.lower()
    for url in ("", None, f"https://github.com/{low}/repo/", f"https://github.com/{PLACEHOLDER_OWNER}/REPO.git",
                "https://github.com", PLACEHOLDER_REPO, f"https://github.com/{low}/backpost.git"):
        assert update_feed.is_placeholder(url), url
    assert not update_feed.is_placeholder(REAL_REPO)


def test_the_shipped_address_checks_github_when_no_folder(tmp_path):
    """the real public address is set, so an install without a local feed folder (every public user) checks
    the public repo's releases; with the old placeholder it made no online check at all."""
    assert not update_feed.is_placeholder(update_feed.GITHUB_REPO)
    assert update_feed.choose(None, str(tmp_path / "releases")) == ("github", update_feed.GITHUB_REPO)


def test_source_gives_folder_string_or_github_source(fake_velopack, tmp_path):
    assert update_feed.source(("folder", str(tmp_path))) == str(tmp_path)
    gh = update_feed.source(("github", REAL_REPO))
    assert gh.repo_url == REAL_REPO and gh.prerelease is False and gh.access_token is None
    assert update_feed.source(("none", "why")) is None


# ---------------------------------------------------------------- Updater.check
def test_updater_check_uses_github_when_no_folder_and_logs_it(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append)
    u.check()
    assert len(fake_velopack["managers"]) == 1, fake_velopack
    source = fake_velopack["managers"][0]
    assert source is fake_velopack["github"][0] and source.repo_url == REAL_REPO and source.prerelease is False
    assert lines == [f"app: update: check 1 (github {REAL_REPO})"], lines


def test_updater_check_with_placeholder_and_no_folder_makes_no_manager(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", PLACEHOLDER_REPO)
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append)
    u.check()
    assert fake_velopack["managers"] == [] and fake_velopack["github"] == []
    assert len(lines) == 1 and lines[0].startswith("app: update: check 1 (none: "), lines
    assert not u.ready()


def test_a_folder_created_later_wins_at_the_next_check(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    feed = tmp_path / "releases"
    lines = []
    u = rapp.Updater(feed=str(feed), log=lines.append)
    u.check()
    feed.mkdir()
    u.check()
    first, second = fake_velopack["managers"]
    assert getattr(first, "repo_url", None) == REAL_REPO, first
    assert second == str(feed), second
    assert lines == [f"app: update: check 1 (github {REAL_REPO})", f"app: update: check 2 (feed {feed})"], lines


def test_missing_env_feed_never_falls_through_to_github(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    lines = []
    env = str(tmp_path / "env-feed")
    u = rapp.Updater(feed=env, log=lines.append, env_feed=env)
    u.check()
    assert fake_velopack["managers"] == [], fake_velopack
    assert lines == [f"app: update: check 1 (feed {env})", f"app: update feed {env} not found"], lines


def test_network_error_is_one_log_line_and_no_ready(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)

    def offline(self):
        raise OSError("network down")
    monkeypatch.setattr(sys.modules["velopack"].UpdateManager, "check_for_updates", offline)
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append)
    u.check()
    assert not u.ready() and u.version is None
    assert lines[1:] == ["app: update check failed: OSError: network down"], lines


def test_loop_rechecks_on_the_stopped_event(tmp_path, monkeypatch, fake_velopack):
    """The 4 h loop takes its wait from `stopped`: an Event whose wait() returns False once, then True."""
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append)
    answers = iter([False, True])
    waits = []

    class Stopped(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return next(answers)
    u.stopped = Stopped()
    u._loop()
    assert waits == [rapp.UPDATE_CHECK_INTERVAL_S] * 2 and u.checks == 2, (waits, u.checks)


# ---------------------------------------------------------------- build_release.github_stage
@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))  # FEED under tmp, never the owner's data dir
    spec = importlib.util.spec_from_file_location("build_release_under_test", ROOT / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def no_process(*a, **k):
        raise AssertionError(f"github_stage ran a process: {a!r}")
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, no_process)
    return mod


def _fake_pack(folder: Path, pid: str) -> dict[str, bytes]:
    folder.mkdir(parents=True)
    files = {
        "releases.win.json": b'{"Assets": []}',
        "assets.win.json": b"[]",
        "RELEASES": b"abc BackpostApp-0.1.7-full.nupkg 3",
        f"{pid}-0.1.7-full.nupkg": b"full 7",
        f"{pid}-0.1.7-delta.nupkg": b"delta 7",
        f"{pid}-0.1.6-full.nupkg": b"full 6",  # an older full: not this release's
        f"{pid}-win-Setup.exe": b"setup",
        f"{pid}-win-Portable.zip": b"portable",
        "SHA256SUMS.txt": (hashlib.sha256(b"setup").hexdigest().encode("ascii")
                           + f"  {pid}-win-Setup.exe\n".encode("ascii")
                           + hashlib.sha256(b"portable").hexdigest().encode("ascii")
                           + f"  {pid}-win-Portable.zip\n".encode("ascii")),
        "notes.txt": b"not a release file",
    }
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return files


def test_github_stage_copies_the_release_files_and_writes_the_command(br, tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    pid = br.PACK_ID
    files = _fake_pack(tmp_path / "staging", pid)
    out = tmp_path / "github"
    names = br.github_stage(tmp_path / "staging", out, feed=tmp_path / "feed", onedir=tmp_path / "onedir")
    dest = out / "0.1.7"
    portable = f"{pid}-win-Portable.zip"
    expected = {f"{pid}-0.1.7-full.nupkg", f"{pid}-0.1.7-delta.nupkg", f"{pid}-win-Setup.exe", portable,
                br.SHA256SUMS, "RELEASES", "assets.win.json", "releases.win.json"}
    assert set(names) == expected and names[-1] == "releases.win.json", names
    sums = (dest / br.SHA256SUMS).read_text(encoding="utf-8")  # the staged list holds Portable's line
    assert f"{hashlib.sha256(b'portable').hexdigest()}  {portable}\n" in sums, sums
    assert {p.name for p in dest.iterdir()} == expected | {br.GITHUB_UPLOAD_NOTE, br.RELEASE_NOTES}
    notes = (dest / br.RELEASE_NOTES).read_text(encoding="utf-8")  # one SHA256 row per staged file
    for name in expected:
        assert f"| {name} | {len(files[name])} | `{hashlib.sha256(files[name]).hexdigest()}` |" in notes, name
    for name in expected:
        assert (dest / name).read_bytes() == files[name], name
    command = (dest / br.GITHUB_UPLOAD_NOTE).read_text(encoding="utf-8").strip()
    assert command.startswith("vpk upload github "), command
    assert f"--repoUrl {REAL_REPO}" in command and "--tag v0.1.7" in command
    assert f'--outputDir "{dest.resolve()}"' in command and '--releaseName "Backpost 0.1.7"' in command
    assert "--publish" not in command and "--pre" not in command, command
    assert sorted(p.name for p in (tmp_path / "staging").iterdir()) == sorted(files), "staging untouched"


def test_github_stage_refuses_the_placeholder_feed_address(br, tmp_path, monkeypatch):
    """with the placeholder address the upload line would point nowhere and the staged app would never check
    for updates; github-stage refuses before it copies or writes anything."""
    monkeypatch.setattr(update_feed, "GITHUB_REPO", PLACEHOLDER_REPO)
    files = _fake_pack(tmp_path / "staging", br.PACK_ID)
    out = tmp_path / "github"
    with pytest.raises(SystemExit, match=r"github-stage: refuse: the feed address .* is a placeholder; set PUBLIC_REPO"):
        br.github_stage(tmp_path / "staging", out, feed=tmp_path / "feed", onedir=tmp_path / "onedir")
    assert not out.exists()
    assert sorted(p.name for p in (tmp_path / "staging").iterdir()) == sorted(files), "staging untouched"


def test_github_stage_without_optional_files(br, tmp_path):
    pid = br.PACK_ID
    staging = tmp_path / "staging"
    staging.mkdir()
    setup, portable = f"{pid}-win-Setup.exe", f"{pid}-win-Portable.zip"
    for name in ("releases.win.json", f"{pid}-0.1.9-full.nupkg", setup, portable):
        (staging / name).write_bytes(name.encode())
    (staging / br.SHA256SUMS).write_text("".join(f"{hashlib.sha256(n.encode()).hexdigest()}  {n}\n"
                                                 for n in (setup, portable)), encoding="utf-8")
    names = br.github_stage(staging, tmp_path / "out", feed=tmp_path / "feed", onedir=tmp_path / "onedir")
    assert names == [f"{pid}-0.1.9-full.nupkg", f"{pid}-win-Setup.exe", portable, br.SHA256SUMS,
                     "releases.win.json"], names


def test_github_stage_refuses_out_dir_inside_the_feed_or_onedir(br, tmp_path):
    _fake_pack(tmp_path / "staging", br.PACK_ID)
    feed, onedir = tmp_path / "feed", tmp_path / "onedir"
    feed.mkdir()
    for out in (feed, feed / "github", onedir / "x"):
        with pytest.raises(SystemExit, match="refuse"):
            br.github_stage(tmp_path / "staging", out, feed=feed, onedir=onedir)
    assert list(feed.iterdir()) == [] and not onedir.exists()


def test_github_stage_refuses_the_default_feed(br, tmp_path):
    _fake_pack(tmp_path / "staging", br.PACK_ID)
    with pytest.raises(SystemExit, match="inside the update feed"):
        br.github_stage(tmp_path / "staging", br.FEED / "gh")


def test_github_stage_never_overwrites_a_staged_version(br, tmp_path):
    _fake_pack(tmp_path / "staging", br.PACK_ID)
    kw = {"feed": tmp_path / "feed", "onedir": tmp_path / "onedir"}
    br.github_stage(tmp_path / "staging", tmp_path / "out", **kw)
    with pytest.raises(SystemExit, match="already holds files"):
        br.github_stage(tmp_path / "staging", tmp_path / "out", **kw)


def test_main_github_stage_option(br, tmp_path):
    _fake_pack(tmp_path / "staging", br.PACK_ID)
    seen = []
    br.github_stage = lambda *a, **k: seen.append((a, k)) or []
    assert br.main(["--github-stage", str(tmp_path / "staging"), str(tmp_path / "out")]) == 0
    assert seen == [((tmp_path / "staging", tmp_path / "out"), {})], seen


# ---------------------------------------------------------------- private test repo & token
TEST_REPO = "https://github.com/tester/backpost-test"
SENTINEL_TOKEN = "test-feed-token-sentinel-99"


def test_env_github_url_returns_github_choice_with_and_without_token(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    local = tmp_path / "releases"
    local.mkdir()
    # Env GitHub URL wins over an existing local folder and normalizes trailing slash.
    choice = update_feed.choose(TEST_REPO + "/", str(local))
    assert choice == ("github", TEST_REPO)

    monkeypatch.delenv(update_feed.TOKEN_ENV, raising=False)
    gh_no_tok = update_feed.source(choice)
    assert gh_no_tok.repo_url == TEST_REPO and gh_no_tok.access_token is None and gh_no_tok.prerelease is False

    monkeypatch.setenv(update_feed.TOKEN_ENV, SENTINEL_TOKEN)
    gh_tok = update_feed.source(choice)
    assert gh_tok.repo_url == TEST_REPO and gh_tok.access_token == SENTINEL_TOKEN and gh_tok.prerelease is False


@pytest.mark.parametrize("bad_url", [
    "http://github.com/tester/backpost-test",
    "http:github.com/tester/backpost-test",
    "https://gitlab.com/tester/backpost-test",
    "https://github.com.example.com/tester/backpost-test",
    "https://github.com/tester",
    "https://github.com/tester/backpost-test/extra",
    "https://github.com",
    "https://user:secret@" + "github.com/tester/backpost-test",
    "https://github.com:443/tester/backpost-test",
    "https://github.com/tester/backpost-test?foo=bar",
    "https://github.com/tester/backpost-test?",
    "https://github.com/tester/backpost-test#frag",
    "https://github.com/tester/backpost-test#",
    "https://github.com/tester/backpost-test;",
    "https://github.com//tester/backpost-test",
    "https://github.com/tester//backpost-test",
    "https://github.com/tester/backpost-test//",
    f"https://github.com/{PLACEHOLDER_OWNER}/backpost-test",
    "ftp://github.com/tester/backpost-test",
])
def test_bad_env_feed_url_is_refused_with_one_log_line_and_no_network(bad_url, tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    mod = types.ModuleType("velopack")

    def boom(*a, **k):
        raise AssertionError(f"network/velopack called for refused URL {bad_url!r}: {a!r} {k!r}")

    mod.GithubSource = boom
    mod.UpdateManager = boom
    monkeypatch.setitem(sys.modules, "velopack", mod)

    choice = update_feed.choose(bad_url, str(tmp_path / "releases"))
    assert choice[0] == "none" and "refused" in choice[1], choice
    assert "secret" not in choice[1]
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append, env_feed=bad_url)
    u.check()
    assert len(lines) == 1 and lines[0].startswith("app: update: check 1 (none: refused "), lines


def test_token_never_appears_in_describe_logs_or_error_text(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setenv(update_feed.TOKEN_ENV, SENTINEL_TOKEN)
    choice = update_feed.choose(TEST_REPO, str(tmp_path / "releases"))
    assert SENTINEL_TOKEN not in update_feed.describe(choice)

    def boom(self):
        raise RuntimeError(f"auth header {SENTINEL_TOKEN} rejected")

    monkeypatch.setattr(sys.modules["velopack"].UpdateManager, "check_for_updates", boom)
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append, env_feed=TEST_REPO)
    u.check()
    assert len(fake_velopack["github"]) == 1 and fake_velopack["github"][0].access_token == SENTINEL_TOKEN
    assert len(lines) == 2 and all(SENTINEL_TOKEN not in ln for ln in lines), lines
    assert "[REDACTED]" in lines[1]

    class BadApply:
        def wait_exit_then_apply_updates(self, *a, **k):
            raise OSError(f"apply failed with {SENTINEL_TOKEN}")

    u._manager, u._info = BadApply(), object()
    err = u.apply()
    assert err and SENTINEL_TOKEN not in err and "[REDACTED]" in err


def test_public_path_ignores_token_env_and_stays_unchanged(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    monkeypatch.setenv(update_feed.TOKEN_ENV, SENTINEL_TOKEN)
    for blank_env in (None, "", "   "):
        fake_velopack["github"].clear()
        lines = []
        u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append, env_feed=blank_env)
        u.check()
        assert len(fake_velopack["github"]) == 1
        gh = fake_velopack["github"][0]
        assert gh.repo_url == REAL_REPO and gh.access_token is None and gh.prerelease is False
        assert lines == [f"app: update: check 1 (github {REAL_REPO})"]


def test_redact_leaves_text_intact_when_token_is_blank_or_whitespace(monkeypatch):
    monkeypatch.setenv(update_feed.TOKEN_ENV, "   ")
    text = "app:   spaced   error"
    assert update_feed.redact(text) == text
    assert update_feed.redact(text, "   ") == text


def test_github_upload_command_and_stage_with_test_repo(br, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL_TOKEN)
    monkeypatch.setenv(update_feed.TOKEN_ENV, SENTINEL_TOKEN)
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    default_cmd = br.github_upload_command(tmp_path / "dest", "0.2.1")
    expected_default = (f'vpk upload github --outputDir "{tmp_path / "dest"}" --repoUrl {REAL_REPO} '
                        '--token $env:GITHUB_TOKEN --releaseName "Backpost 0.2.1" --tag v0.2.1')
    assert default_cmd == expected_default
    assert SENTINEL_TOKEN not in default_cmd

    monkeypatch.setattr(update_feed, "GITHUB_REPO", PLACEHOLDER_REPO)
    cmd = br.github_upload_command(tmp_path / "dest", "0.2.1", repo=TEST_REPO + "/")
    assert f"--repoUrl {TEST_REPO} " in cmd
    assert "--token $env:GITHUB_TOKEN" in cmd
    assert SENTINEL_TOKEN not in cmd

    with pytest.raises(ValueError, match="invalid GitHub repository address"):
        br.github_upload_command(tmp_path / "dest", "0.2.1", repo="http://github.com/tester/backpost-test")

    _fake_pack(tmp_path / "staging", br.PACK_ID)
    out = tmp_path / "github"
    br.github_stage(tmp_path / "staging", out, feed=tmp_path / "feed", onedir=tmp_path / "onedir", repo=TEST_REPO)
    written = (out / "0.1.7" / br.GITHUB_UPLOAD_NOTE).read_text(encoding="utf-8").strip()
    assert f"--repoUrl {TEST_REPO} " in written and "--token $env:GITHUB_TOKEN" in written

    with pytest.raises(SystemExit, match="invalid repository address"):
        br.github_stage(tmp_path / "staging", tmp_path / "bad_out",
                        feed=tmp_path / "feed", onedir=tmp_path / "onedir", repo="https://gitlab.com/a/b")


def test_main_github_stage_with_repo_option(br, tmp_path):
    _fake_pack(tmp_path / "staging", br.PACK_ID)
    seen = []
    br.github_stage = lambda *a, **k: seen.append((a, k)) or []
    assert br.main(["--github-stage", str(tmp_path / "staging"), str(tmp_path / "out"),
                    "--repo", TEST_REPO]) == 0
    assert seen == [((tmp_path / "staging", tmp_path / "out"), {"repo": TEST_REPO})], seen

    with pytest.raises(SystemExit):
        br.main(["--repo", TEST_REPO])
