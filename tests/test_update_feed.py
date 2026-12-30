"""GitHub Releases as the update feed. update_feed.choose order (env, folder, GitHub, none), the placeholder,
Updater.check building its velopack source per check, and build_release.github_stage. Fakes only: velopack is a
stub module in sys.modules, no network, no subprocess, tmp folders only."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from backpost import app as rapp
from backpost import update_feed
from helpers_release_packages import describe, downloads, indexes, package, tagged

ROOT = Path(__file__).resolve().parent.parent
REAL_REPO = "https://github.com/someone/backpost"
# built at run time, so no tracked file holds a placeholder the release gate or the public cut would find
PLACEHOLDER_OWNER = update_feed.PLACEHOLDER_OWNER
PLACEHOLDER_REPO = f"https://github.com/{PLACEHOLDER_OWNER}/backpost"


@pytest.fixture
def fake_velopack(tmp_path, monkeypatch):
    """Stand-ins for velopack.UpdateManager and update_feed.prepare_github_feed; no network."""
    seen = {"managers": [], "github": [], "stages": []}
    mod = types.ModuleType("velopack")

    def fake_prepare(repo_url, token=None):
        stage_dir = tmp_path / f"gh-stage-{len(seen['github'])}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        (stage_dir / update_feed.INDEX).write_bytes(b'{"Assets":[]}')
        rec = types.SimpleNamespace(repo_url=repo_url, token=token, stage_dir=stage_dir)
        seen["github"].append(rec)
        stage = update_feed.GitHubStage(stage_dir, {})
        seen["stages"].append(stage)
        return stage

    class UpdateManager:
        def __init__(self, source=None, options=None, locator=None):
            seen["managers"].append(source)

        def check_for_updates(self):
            return None

    mod.UpdateManager = UpdateManager
    monkeypatch.setitem(sys.modules, "velopack", mod)
    monkeypatch.setattr(update_feed, "prepare_github_feed", fake_prepare)
    return seen


# ---------------------------------------------------------------- choose: the order
def test_env_feed_wins_over_everything(tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    local = tmp_path / "releases"
    local.mkdir()
    (local / update_feed.INDEX).write_bytes(b'{"Assets":[]}')
    assert update_feed.choose(str(tmp_path / "env"), str(local)) == ("folder", str(tmp_path / "env"))


def test_a_local_folder_with_an_index_comes_before_github(tmp_path, monkeypatch):
    """Without its index a folder offers no version, and each check in it fails: a PC with an empty `releases` folder
    would stay on its version for good."""
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    local = tmp_path / "releases"
    local.mkdir()
    assert update_feed.choose(None, str(local)) == ("github", REAL_REPO)
    (local / "RELEASES").write_bytes(b"")
    (local / update_feed.INDEX).mkdir()
    assert update_feed.choose(None, str(local)) == ("github", REAL_REPO), "an index is a file"
    (local / update_feed.INDEX).rmdir()
    (local / update_feed.INDEX).write_bytes(b'{"Assets":[]}')
    assert update_feed.choose(None, str(local)) == ("folder", str(local))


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


def test_open_source_gives_folder_github_stage_or_none(fake_velopack, tmp_path):
    assert update_feed.open_source(("folder", str(tmp_path))) == (str(tmp_path), None)
    src, stage = update_feed.open_source(("github", REAL_REPO))
    assert stage is not None and src == str(stage.stage_dir)
    assert fake_velopack["github"][0].repo_url == REAL_REPO and fake_velopack["github"][0].token is None
    stage.cleanup()
    assert not stage.stage_dir.exists()
    assert update_feed.open_source(("none", "why")) == (None, None)


# ---------------------------------------------------------------- Updater.check
def test_updater_check_with_placeholder_and_no_folder_makes_no_manager(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", PLACEHOLDER_REPO)
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append)
    u.check()
    assert fake_velopack["managers"] == [] and fake_velopack["github"] == []
    assert len(lines) == 1 and lines[0].startswith("app: update: check 1 (none: "), lines
    assert not u.ready()


def test_an_index_that_appears_later_wins_at_the_next_check(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    feed = tmp_path / "releases"
    lines = []
    u = rapp.Updater(feed=str(feed), log=lines.append)
    u.check()
    feed.mkdir()
    u.check()
    (feed / update_feed.INDEX).write_bytes(b'{"Assets":[]}')
    u.check()
    first, second, third = fake_velopack["managers"]
    assert [g.repo_url for g in fake_velopack["github"]] == [REAL_REPO] * 2
    assert first == str(fake_velopack["stages"][0].stage_dir)
    assert second == str(fake_velopack["stages"][1].stage_dir)
    assert all(not st.stage_dir.exists() for st in fake_velopack["stages"]), "temp stages cleaned up"
    assert third == str(feed), third
    assert lines == [f"app: update: check 1 (github {REAL_REPO})", f"app: update: check 2 (github {REAL_REPO})",
                     f"app: update: check 3 (feed {feed})"], lines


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


def test_a_denied_local_folder_is_a_failed_check_and_the_next_one_runs(tmp_path, monkeypatch, fake_velopack):
    """Windows can deny the look for the index. The check fails like any other: one log line, the manual check's own
    answer, no check on GitHub in its place, and the periodic check goes on."""
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    monkeypatch.setattr(rapp.frozen, "is_frozen", lambda: True)
    denied, real = [True], Path.stat

    def blocked_stat(self, *args, **kwargs):
        if self.name == update_feed.INDEX and denied:
            raise PermissionError(13, "Access is denied")
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", blocked_stat)
    lines = []
    u = rapp.Updater(feed=str(tmp_path / "releases"), log=lines.append)
    answer = u.check_now()
    assert (answer["ok"], answer["state"]) == (False, "error") and u.check_failed, answer
    waits = []

    def wait(seconds):  # the pause between two periodic checks: access comes back, then the app stops
        waits.append(seconds)
        denied.clear()
        return len(waits) == 2
    monkeypatch.setattr(u.stopped, "wait", wait)
    u._loop()
    assert lines == ["app: update check failed: PermissionError: [Errno 13] Access is denied"] * 2 + [
        f"app: update: check 3 (github {REAL_REPO})"], lines
    assert len(fake_velopack["managers"]) == 1 and not u.check_failed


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
    """What `pack` leaves for 0.1.7 in a folder that started from the feed's newest package, 0.1.6: both packages, and
    indexes that name both. Returns the bytes of each file."""
    folder.mkdir(parents=True)
    full, delta, older = (f"{pid}-{part}.nupkg" for part in ("0.1.7-full", "0.1.7-delta", "0.1.6-full"))
    package(folder / full, "0.1.7")
    (folder / delta).write_bytes(b"delta 7")
    package(folder / older, "0.1.6")
    indexes(folder, full, delta, older)
    (folder / "SHA256SUMS.txt").write_bytes("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
        for p in (folder / full, folder / delta, *downloads(folder, pid, "0.1.7"))).encode("ascii"))
    (folder / "notes.txt").write_bytes(b"not a release file")
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def test_github_stage_copies_the_release_files_and_writes_the_command(br, tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    pid = br.PACK_ID
    files = _fake_pack(tmp_path / "staging", pid)
    describe(br, tmp_path / "staging", "0.1.7")
    out = tmp_path / "github"
    names = br.github_stage(tmp_path / "staging", out, feed=tmp_path / "feed", onedir=tmp_path / "onedir")
    dest = out / "0.1.7"
    portable = f"{pid}-win-Portable.zip"
    expected = {f"{pid}-0.1.7-full.nupkg", f"{pid}-0.1.7-delta.nupkg", f"{pid}-win-Setup.exe", portable,
                br.SHA256SUMS, "RELEASES", "assets.win.json", "releases.win.json"}
    assert set(names) == expected and names[-1] == "releases.win.json", names
    sums = (dest / br.SHA256SUMS).read_text(encoding="utf-8")  # the staged list holds Portable's line
    assert f"{hashlib.sha256(files[portable]).hexdigest()}  {portable}\n" in sums, sums
    assert {p.name for p in dest.iterdir()} == expected | {br.GITHUB_UPLOAD_NOTE, br.RELEASE_NOTES}
    for name in expected - {"RELEASES", "releases.win.json"}:
        assert (dest / name).read_bytes() == files[name], name
    command = (dest / br.GITHUB_UPLOAD_NOTE).read_text(encoding="utf-8")
    assert command == br.github_upload_command(dest.resolve(), "0.1.7", names) + "\n", command
    left = {p.name: p.read_bytes() for p in (tmp_path / "staging").iterdir() if p.is_file()}
    assert left == files, "staging untouched"


def test_the_staged_indexes_name_only_the_packages_of_the_release(br, tmp_path):
    """The build starts from the feed's newest package, so its indexes also name 0.1.6. The GitHub release holds no
    such file. The staged indexes keep the layout that vpk writes: only the entries of 0.1.6 go."""
    pid, staging = br.PACK_ID, tmp_path / "staging"
    files = _fake_pack(staging, pid)
    describe(br, staging, "0.1.7")
    br.github_stage(staging, tmp_path / "out", feed=tmp_path / "feed", onedir=tmp_path / "onedir")
    dest = tmp_path / "out" / "0.1.7"
    full, delta = f"{pid}-0.1.7-full.nupkg", f"{pid}-0.1.7-delta.nupkg"
    built = json.loads(files["releases.win.json"])["Assets"]
    assert [a["FileName"] for a in built] == [full, delta, f"{pid}-0.1.6-full.nupkg"]
    alone = tmp_path / "alone"  # the same release, built into a folder with no older package
    alone.mkdir()
    for name in (full, delta):
        (alone / name).write_bytes(files[name])
    indexes(alone, full, delta)
    for name in ("RELEASES", "releases.win.json"):
        assert (dest / name).read_bytes() == (alone / name).read_bytes() != files[name], name


@pytest.mark.parametrize("name, spoil, why", [
    ("releases.win.json", lambda text: text.replace("0.1.7-full", "0.1.5-full"), "does not name .*-0.1.7-full.nupkg$"),
    ("releases.win.json", lambda text: text.replace("0.1.7-delta", "0.1.5-delta"),
     "does not name .*-0.1.7-delta.nupkg$"),
    ("releases.win.json", lambda text: "[]", "does not name .*-0.1.7-full.nupkg, .*-0.1.7-delta.nupkg$"),
    ("RELEASES", lambda text: text.replace("0.1.7-full", "0.1.5-full"), "does not name .*-0.1.7-full.nupkg$"),
    ("releases.win.json", lambda text: text[:-1], "unreadable releases.win.json: JSONDecodeError"),
    ("releases.win.json", lambda text: text.replace("[{", "[null,{"), "releases.win.json: .* an entry names no file"),
    ("releases.win.json", lambda text: text.replace("[{", '[{"Version":"0.1.6"},{'),
     "releases.win.json: .* an entry names no file"),
    ("RELEASES", lambda text: text + "\n0123 BackpostApp-0.1.6-full.nupkg", "unreadable RELEASES: .* a row is not"),
    ("RELEASES", lambda text: text + "\n0123", "unreadable RELEASES: .* a row is not"),
], ids=["no full", "no delta", "no list", "RELEASES without the full", "cut off", "null entry", "entry without a file",
        "RELEASES row without a size", "RELEASES row without a file"])
def test_github_stage_refuses_an_index_without_its_own_packages(br, tmp_path, name, spoil, why):
    """An app reads the index to find the release: one that does not name it offers no update."""
    staging = tmp_path / "staging"
    _fake_pack(staging, br.PACK_ID)
    index = staging / name
    index.write_text(spoil(index.read_text(encoding="utf-8")), encoding="utf-8")
    describe(br, staging, "0.1.7")
    with pytest.raises(SystemExit, match=f"github-stage: refuse.*{why}"):
        br.github_stage(staging, tmp_path / "out", feed=tmp_path / "feed", onedir=tmp_path / "onedir")
    assert not (tmp_path / "out").exists(), "refused before anything is staged"


def test_the_staged_index_drops_an_older_row_with_another_line_ending(br, tmp_path):
    staging = tmp_path / "staging"
    files = _fake_pack(staging, br.PACK_ID)
    older, own = files["RELEASES"][3:].split(b"\n")
    (staging / "RELEASES").write_bytes(own + b"\n" + older + b"\r\n")
    describe(br, staging, "0.1.7")
    br.github_stage(staging, tmp_path / "out", feed=tmp_path / "feed", onedir=tmp_path / "onedir")
    assert (tmp_path / "out" / "0.1.7" / "RELEASES").read_bytes() == own + b"\n"


def test_github_stage_takes_only_the_build_of_the_tag(br, tmp_path):
    """The checkout may be past the tag: github-stage runs no tests, so it asks only for the tag."""
    staging, kw = tmp_path / "staging", {"feed": tmp_path / "feed", "onedir": tmp_path / "onedir"}
    _fake_pack(staging, br.PACK_ID)
    describe(br, staging, "0.1.7")
    tagged(br, "0123abcde")
    with pytest.raises(SystemExit, match="built from 16448a5da, the tag v0.1.7 is on 0123abcde"):
        br.github_stage(staging, tmp_path / "out", **kw)
    assert not (tmp_path / "out").exists()
    asked = []
    br.commit_of = lambda rev, root=None: asked.append(rev) or "16448a5da".ljust(40, "0")
    assert br.github_stage(staging, tmp_path / "out", **kw) and "HEAD" not in asked, asked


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
    indexes(staging, package(staging / f"{pid}-0.1.9-full.nupkg", "0.1.9").name)
    (staging / "RELEASES").unlink()
    (staging / "assets.win.json").unlink()
    downloads(staging, pid, "0.1.9")
    br.write_sha256sums("0.1.9", staging)
    describe(br, staging, "0.1.9")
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
    describe(br, tmp_path / "staging", "0.1.7")
    kw = {"feed": tmp_path / "feed", "onedir": tmp_path / "onedir"}
    br.github_stage(tmp_path / "staging", tmp_path / "out", **kw)
    with pytest.raises(SystemExit, match="already holds files"):
        br.github_stage(tmp_path / "staging", tmp_path / "out", **kw)


# ---------------------------------------------------------------- private test repo & token
TEST_REPO = "https://github.com/tester/backpost-test"
SENTINEL_TOKEN = "test-feed-token-sentinel-99"


def test_env_github_url_returns_github_choice_and_passes_token_arg(tmp_path, monkeypatch, fake_velopack):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    local = tmp_path / "releases"
    local.mkdir()
    (local / update_feed.INDEX).write_bytes(b'{"Assets":[]}')
    # Env GitHub URL wins over an existing local folder and normalizes trailing slash.
    choice = update_feed.choose(TEST_REPO + "/", str(local))
    assert choice == ("github", TEST_REPO)

    src_env, stage_env = update_feed.open_source(choice)
    assert stage_env is not None and src_env == str(stage_env.stage_dir)
    assert fake_velopack["github"][-1].repo_url == TEST_REPO and fake_velopack["github"][-1].token is None
    stage_env.cleanup()

    src_pub, stage_pub = update_feed.open_source(choice, token="")
    assert stage_pub is not None and src_pub == str(stage_pub.stage_dir)
    assert fake_velopack["github"][-1].repo_url == TEST_REPO and fake_velopack["github"][-1].token == ""
    stage_pub.cleanup()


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
    f"https://github.com/{PLACEHOLDER_OWNER.lower()}/backpost-test",  # the placeholder owner in any case
    "ftp://github.com/tester/backpost-test",
])
def test_bad_env_feed_url_is_refused_with_one_log_line_and_no_network(bad_url, tmp_path, monkeypatch):
    monkeypatch.setattr(update_feed, "GITHUB_REPO", REAL_REPO)
    mod = types.ModuleType("velopack")

    def boom(*a, **k):
        raise AssertionError(f"network/velopack called for refused URL {bad_url!r}: {a!r} {k!r}")

    mod.UpdateManager = boom
    monkeypatch.setitem(sys.modules, "velopack", mod)
    monkeypatch.setattr(update_feed, "prepare_github_feed", boom)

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
    assert len(fake_velopack["github"]) == 1 and fake_velopack["github"][0].token is None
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
        assert gh.repo_url == REAL_REPO and gh.token == ""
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
    dest = tmp_path / "it's dest"
    names = ["BackpostApp-0.2.1-full.nupkg", "assets.win.json", "releases.win.json"]
    quoted = str(dest).replace("'", "''")
    expected = (f"Set-Location -LiteralPath '{quoted}'; gh release create v0.2.1 --repo someone/backpost --verify-tag "
                f"--draft --latest=false --title 'Backpost 0.2.1' --notes-file '{quoted}\\release-notes.md' "
                f"'{quoted}\\BackpostApp-0.2.1-full.nupkg' '{quoted}\\releases.win.json'")
    assert br.github_upload_command(dest, "0.2.1", names) == expected

    monkeypatch.setattr(update_feed, "GITHUB_REPO", PLACEHOLDER_REPO)
    assert br.github_upload_command(dest, "0.2.1", names, repo=TEST_REPO + "/") == expected.replace(
        "someone/backpost", "tester/backpost-test")

    with pytest.raises(ValueError, match="invalid GitHub repository address"):
        br.github_upload_command(dest, "0.2.1", names, repo="http://github.com/tester/backpost-test")

    _fake_pack(tmp_path / "staging", br.PACK_ID)
    describe(br, tmp_path / "staging", "0.1.7")
    out = tmp_path / "github"
    br.github_stage(tmp_path / "staging", out, feed=tmp_path / "feed", onedir=tmp_path / "onedir", repo=TEST_REPO)
    written = (out / "0.1.7" / br.GITHUB_UPLOAD_NOTE).read_text(encoding="utf-8").strip()
    assert "--repo tester/backpost-test " in written and SENTINEL_TOKEN not in written
    notes = (out / "0.1.7" / br.RELEASE_NOTES).read_text(encoding="utf-8")
    assert f"({TEST_REPO}/releases/download/v0.1.7/BackpostApp-win-Setup.exe)" in notes, notes

    with pytest.raises(SystemExit, match="invalid repository address"):
        br.github_stage(tmp_path / "staging", tmp_path / "bad_out",
                        feed=tmp_path / "feed", onedir=tmp_path / "onedir", repo="https://gitlab.com/a/b")


def test_main_github_stage_with_repo_option(br, tmp_path):
    _fake_pack(tmp_path / "staging", br.PACK_ID)
    seen = []
    br.github_stage = lambda *a, **k: seen.append((a, k)) or []
    assert br.main(["--github-stage", str(tmp_path / "staging"), str(tmp_path / "out")]) == 0
    assert br.main(["--github-stage", str(tmp_path / "staging"), str(tmp_path / "out"),
                    "--repo", TEST_REPO]) == 0
    assert seen == [((tmp_path / "staging", tmp_path / "out"), {}),
                    ((tmp_path / "staging", tmp_path / "out"), {"repo": TEST_REPO})], seen

    with pytest.raises(SystemExit):
        br.main(["--repo", TEST_REPO])
