"""`build_release.py --ship N`, release.md steps 3a to 5 in one command
with the same refusals. Every step is a fake (`deps`): no backup, promote, close, install or start runs here."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import threading
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backpost import brand, db
from helpers_release_packages import downloads, package

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def br(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))  # FEED and REPLICA_ROOT under tmp
    spec = importlib.util.spec_from_file_location("build_release_a611", ROOT / "tools" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def staging(br, tmp_path):
    folder = tmp_path / "staging"
    folder.mkdir()
    package(folder / f"{br.PACK_ID}-0.1.900-full.nupkg", "0.1.900")
    package(folder / f"{br.PACK_ID}-0.1.899-full.nupkg", "0.1.899")
    downloads(folder, br.PACK_ID, "0.1.900")
    return folder


def _proc(br, pid, name, path):
    return {"pid": pid, "name": name, "path": str(path)}


class World:
    """The fakes of one ship run; `log` keeps the order of the side effects."""

    def __init__(self, br, procs_seq, *, checks=None, install_code=0, installed="0.1.900", start_pid=77,
                 in_job=False, close_error=None, promote_error=None, setup_error=None, install_error=None):
        self.br, self.log = br, []
        self.procs_seq = list(procs_seq)
        self.checks, self.install_code, self.installed_v = checks, install_code, installed
        self.start_pid, self.in_job_v = start_pid, in_job
        self.close_error, self.promote_error = close_error, promote_error
        self.setup_error, self.install_error = setup_error, install_error

    def deps(self):
        def procs():
            self.log.append("procs")
            return self.procs_seq.pop(0) if len(self.procs_seq) > 1 else self.procs_seq[0]

        def promote(s, f):
            self.log.append("promote")
            if self.promote_error:
                raise SystemExit(self.promote_error)

        def close(pids):
            self.log.append(("close", list(pids)))
            if isinstance(self.close_error, BaseException):
                raise self.close_error
            if self.close_error:
                raise RuntimeError(self.close_error)
            return [f"ship: app closed (close) pids {list(pids)}"]

        def start():
            self.log.append("start")
            return self.start_pid

        def setup(feed):
            self.log.append("setup")
            if self.setup_error:
                raise SystemExit(self.setup_error)
            return Path("Setup.exe")

        def install(setup_path, ver):
            self.log.append(("install", ver))
            if self.install_error:
                raise self.install_error
            return self.install_code
        return {"procs": procs,
                "checks": lambda: self.log.append("checks") or self.checks,
                "backup": lambda d, n: self.log.append(("backup", d, n)),
                "promote": promote,
                "close": close,
                "setup": setup,
                "install": install,
                "installed": lambda: self.installed_v,
                "start": start,
                "in_job": lambda pid: self.log.append(("in_job", pid)) or self.in_job_v}


def test_ship_full_run_with_the_app_running(br, staging, tmp_path, capsys):
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "current" / "Backpost.exe")
    w = World(br, [[app], [app], []])
    code = br.ship(23, staging=staging, backup_dir=str(tmp_path / "bk"), feed=tmp_path / "feed", deps=w.deps())
    out = capsys.readouterr().out
    assert code == 0, out
    assert w.log == ["procs", "checks", ("backup", str(tmp_path / "bk"), 23), "promote", "procs", ("close", [10]),
                     "procs", "setup", ("install", "0.1.900"), "start", ("in_job", 77)], w.log
    assert out.strip().splitlines()[-1] == "ship: OK release 23 0.1.900"
    assert "ship: relaunched pid 77; IsProcessInJob False" in out


def test_ship_app_not_running_is_not_relaunched(br, staging, tmp_path, capsys):
    w = World(br, [[]])
    assert br.ship(23, staging=staging, backup_dir="X:\\bk", feed=tmp_path, deps=w.deps()) == 0
    assert "start" not in w.log and not [x for x in w.log if isinstance(x, tuple) and x[0] == "close"]
    assert "ship: the app does not run" in capsys.readouterr().out


def test_ship_refusals_come_before_any_side_effect(br, staging, tmp_path, capsys):
    rl = _proc(br, 5, "RocketLeague.exe", "C:\\Games\\RocketLeague.exe")
    w = World(br, [[rl]])
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 2
    assert w.log == ["procs"]
    assert "ship: refused: Rocket League runs (pid 5); never mid-match" in capsys.readouterr().out
    w = World(br, [[]], checks="release checks: refused: fast tests exit 1: 1 failed")
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == br.GATE_EXIT
    assert w.log == ["procs", "checks"]  # after the Rocket League check, before the backup
    assert "release checks: refused: fast tests exit 1: 1 failed" in capsys.readouterr().out
    for bad in (0, -1, True, "23"):
        w = World(br, [[]])
        assert br.ship(bad, staging=staging, feed=tmp_path, deps=w.deps()) == 1 and w.log == []
    empty = tmp_path / "empty"
    empty.mkdir()
    w = World(br, [[]])
    assert br.ship(23, staging=empty, feed=tmp_path, deps=w.deps()) == 1 and w.log == []


def test_ship_refuses_a_rocket_league_under_the_replica_root(br, staging, tmp_path):
    """A RocketLeague.exe under the replica root is still Rocket League: the ship refuses before any side effect."""
    replica_rl = _proc(br, 6, "RocketLeague.exe", br.REPLICA_ROOT / "sbx" / "game" / "RocketLeague.exe")
    w = World(br, [[replica_rl]])
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 2
    assert w.log == ["procs"]


def test_a_task_build_never_ships(br, tmp_path, monkeypatch, capsys):
    """A per-task build of the release step has the version <major>.<minor>.9000 (docs/WORKFLOW.md, section 3): newer
    than the last release, so the update proof installs it, and never sent to a feed, an install or a GitHub release."""
    task = tmp_path / "staging-task"
    task.mkdir()
    (task / f"{br.PACK_ID}-0.2.9000-full.nupkg").write_bytes(b"task build")
    feed = tmp_path / "feed"
    feed.mkdir()
    never = "a task build (patch 9000 or more) never ships"
    w = World(br, [[]])
    assert br.ship(23, staging=task, feed=feed, deps=w.deps()) == 1
    assert w.log == [], "refused before the Rocket League check, the release checks and the backup"
    assert f"ship: refuse 0.2.9000: {never}" in capsys.readouterr().out
    with pytest.raises(SystemExit) as refused:
        br.promote(task, feed)
    assert str(refused.value) == f"promote: refuse 0.2.9000: {never}"
    github = tmp_path / "github"
    with pytest.raises(SystemExit) as staged:
        br.github_stage(task, github, feed=feed, onedir=tmp_path / "onedir", repo="https://github.com/example/backpost")
    assert str(staged.value) == f"github-stage: refuse 0.2.9000: {never}" and not github.exists()
    setups = []
    monkeypatch.setattr(br, "run_setup_wmi", lambda *a, **k: setups.append(a))
    assert br.install(tmp_path / "Setup.exe", "0.2.9000") == 1 and setups == []
    assert f"install: refuse 0.2.9000: {never}" in capsys.readouterr().out
    checks = []
    monkeypatch.setattr(br, "release_checks", lambda: checks.append("checks"))
    assert br.main(["--promote", str(task), "--output-dir", str(feed)]) == br.GATE_EXIT
    assert br.main(["--install-only", str(tmp_path / "Setup.exe"), "--version", "0.2.9000"]) == br.GATE_EXIT
    assert checks == [] and list(feed.iterdir()) == [], "refused before the release checks; the feed is untouched"
    assert br.task_build_refusal("0.2.2", "promote") is None and br.task_build_refusal("0.2.8999", "ship") is None


def test_a_task_package_among_release_packages_never_ships(br, tmp_path, capsys):
    """A staging folder that holds a release (0.3.0) and a task build (0.2.9000): the newest version is a release,
    but the folder still sends the task package on, so every command refuses it."""
    mixed = tmp_path / "staging-mixed"
    mixed.mkdir()
    for ver in ("0.3.0", "0.2.9000"):
        (mixed / f"{br.PACK_ID}-{ver}-full.nupkg").write_bytes(b"package")
    feed = tmp_path / "feed"
    feed.mkdir()
    never = "a task build (patch 9000 or more) never ships"
    w = World(br, [[]])
    assert br.ship(23, staging=mixed, feed=feed, deps=w.deps()) == 1 and w.log == []
    assert f"ship: refuse 0.2.9000: {never}" in capsys.readouterr().out
    with pytest.raises(SystemExit) as refused:
        br.promote(mixed, feed)
    assert str(refused.value) == f"promote: refuse 0.2.9000: {never}"
    with pytest.raises(SystemExit) as staged:
        br.github_stage(mixed, tmp_path / "github", feed=feed, onedir=tmp_path / "onedir",
                        repo="https://github.com/example/backpost")
    assert str(staged.value) == f"github-stage: refuse 0.2.9000: {never}"
    assert list(feed.iterdir()) == [] and not (tmp_path / "github").exists()


def test_install_only_refuses_a_setup_that_holds_another_build(br, tmp_path, monkeypatch, capsys):
    """--version names the release the install expects; the Setup itself names what it holds. A Setup of a task build
    under a release version is refused before the release checks and before Setup runs."""
    setup = package(tmp_path / f"{br.PACK_ID}-win-Setup.exe", "0.2.9000")
    checks, setups = [], []
    monkeypatch.setattr(br, "release_checks", lambda: checks.append("checks"))
    monkeypatch.setattr(br, "run_setup_wmi", lambda *a, **k: setups.append(a))
    assert br.main(["--install-only", str(setup), "--version", "0.2.2", "--no-start"]) == br.GATE_EXIT
    assert "install: refuse 0.2.9000: a task build (patch 9000 or more) never ships" in capsys.readouterr().err
    (tmp_path / "other").mkdir()
    other = package(tmp_path / "other" / f"{br.PACK_ID}-win-Setup.exe", "0.2.1")
    assert br.main(["--install-only", str(other), "--version", "0.2.2", "--no-start"]) == br.GATE_EXIT
    assert f"install: refuse {other.name}: it holds 0.2.1, not 0.2.2" in capsys.readouterr().err
    assert checks == [] and setups == []
    assert br.setup_refusal(package(tmp_path / "release.zip", "0.2.2"), "0.2.2") is None


@pytest.mark.parametrize("make", [
    lambda path: path.write_bytes(b"MZ, not a package"),
    lambda path: package(path, "0.2.2", sha=None),
], ids=["unreadable", "no commit id"])
def test_install_refuses_a_setup_with_no_usable_build_record(br, tmp_path, monkeypatch, capsys, make):
    """Review findings (unreadable Setup, incomplete package record): a Setup whose build_info.json cannot be read, or
    holds no commit id, could hold any build, a task build too. install and --install-only refuse it before the
    release checks and before Setup runs."""
    setup = tmp_path / f"{br.PACK_ID}-win-Setup.exe"
    make(setup)
    checks, setups = [], []
    monkeypatch.setattr(br, "release_checks", lambda: checks.append("checks"))
    monkeypatch.setattr(br, "app_running_from", lambda *a, **k: None)
    monkeypatch.setattr(br, "install_with_retry", lambda setup, *a, **k: setups.append(setup) or "0.2.2")
    refused = f"install: refuse {setup.name}: no usable backpost/build_info.json in it"
    assert br.install(setup, "0.2.2", start=False) == 1
    assert refused in capsys.readouterr().out
    assert br.main(["--install-only", str(setup), "--no-start"]) == br.GATE_EXIT
    assert refused in capsys.readouterr().err
    assert checks == [] and setups == []


def _index(folder, *names):
    """Write the three indexes of a staging folder, each listing the packages `names`."""
    (folder / "releases.win.json").write_text(json.dumps({"Assets": [{"FileName": n} for n in names]}),
                                              encoding="utf-8")
    (folder / "assets.win.json").write_text(json.dumps([{"RelativeFileName": n} for n in names]), encoding="utf-8")
    (folder / "RELEASES").write_text("".join(f"{'0' * 40} {n} 1\n" for n in names), encoding="utf-8")


def _release_staging(br, folder, ver="0.1.900"):
    """A staging folder that promote and github_stage take: one full package, its Setup and Portable, the three
    indexes and SHA256SUMS.txt."""
    folder.mkdir()
    full = package(folder / f"{br.PACK_ID}-{ver}-full.nupkg", ver).name
    downloads(folder, br.PACK_ID, ver)
    _index(folder, full)
    br.write_sha256sums(ver, folder)
    return folder


def _second_full(br, staging, full):
    """Add a -win full package of the release version beside `full`, of other bytes, and list both."""
    win = package(staging / f"{br.PACK_ID}-0.1.900-win-full.nupkg", "0.1.900", payload=b"another build").name
    _index(staging, full, win)


def test_the_downloads_must_hold_the_build_of_the_full_package(br, tmp_path, capsys):
    """Review findings (staged download identity, release package name, incomplete package record): promote,
    github-stage and ship send the packages, the Setup and the Portable.zip on. A download of another build, a file
    with no usable build_info.json, a full package renamed to another version (a task build among them) or a second
    full package of one version would ship a build that the names do not show. Each command refuses it before it
    copies or backs up anything."""
    setup, portable, full = br.SETUP_EXE, f"{br.PACK_ID}-win-Portable.zip", f"{br.PACK_ID}-0.1.900-full.nupkg"
    member = "current/_internal/backpost/build_info.json"  # the path in a real Portable.zip
    breaks = {
        "a Setup of another commit": (
            lambda s: package(s / setup, "0.1.900", sha="0123abcde"),
            f"refuse {setup}: it holds 0.1.900 built from 0123abcde, the full package {full} holds 0.1.900 built "
            f"from 16448a5da"),
        "a Portable of another version": (
            lambda s: package(s / portable, "0.1.899", member=member),
            f"refuse {portable}: it holds 0.1.899 built from 16448a5da, the full package {full} holds 0.1.900 "
            f"built from 16448a5da"),
        "a Portable with no build record": (
            lambda s: (s / portable).write_bytes(b"not a zip"),
            f"refuse {portable}: no usable backpost/build_info.json in it"),
        "a full package with no build record": (
            lambda s: (s / full).write_bytes(b"not a zip"),
            f"refuse {full}: no usable backpost/build_info.json in it"),
        "three records without a commit id": (
            lambda s: (package(s / full, "0.1.900", sha=None), downloads(s, br.PACK_ID, "0.1.900", sha=None)),
            f"refuse {full}: no usable backpost/build_info.json in it"),
        "a task build renamed to the release version, with its own downloads": (
            lambda s: (package(s / full, "0.1.9000"), downloads(s, br.PACK_ID, "0.1.9000")),
            f"refuse {full}: it holds 0.1.9000, not the 0.1.900 of its name"),
        "a plain and a -win full package of one version": (
            lambda s: _second_full(br, s, full),
            f"refuse {br.PACK_ID}-0.1.900-win-full.nupkg: a second full package of 0.1.900 beside {full}"),
    }
    feed = tmp_path / "feed"
    feed.mkdir()
    for n, (why, (make, line)) in enumerate(breaks.items()):
        staging = _release_staging(br, tmp_path / f"staging-{n}")
        make(staging)
        br.write_sha256sums("0.1.900", staging)  # the list matches the files: only the build record differs
        with pytest.raises(SystemExit) as promoted:
            br.promote(staging, feed)
        assert str(promoted.value).startswith("promote: ") and str(promoted.value).endswith(line), why
        github = tmp_path / f"github-{n}"
        with pytest.raises(SystemExit) as staged:
            br.github_stage(staging, github, feed=feed, onedir=tmp_path / "onedir",
                            repo="https://github.com/example/backpost")
        assert str(staged.value).startswith("github-stage: ") and str(staged.value).endswith(line), why
        w = World(br, [[]])
        capsys.readouterr()
        assert br.ship(23, staging=staging, feed=feed, deps=w.deps()) == 1, why
        assert w.log == [], f"{why}: refused before the Rocket League check, the release checks and the backup"
        assert capsys.readouterr().out.strip().endswith(line), why
        assert list(feed.iterdir()) == [] and not github.exists(), why
    good = _release_staging(br, tmp_path / "staging-good")
    assert br.promote(good, feed)[0] == full and (feed / setup).read_bytes() == (good / setup).read_bytes()


def test_a_task_build_packs_only_into_its_own_replica_folder(br, tmp_path, monkeypatch, capsys):
    """A task version packs into a folder of its own inside the replica root (tools/replica.py build --output-dir),
    never into the feed, the shared staging or a folder outside the replica root. A release version may."""
    # The next check of main: without the refusal, main stops there and never starts a real build
    monkeypatch.setattr(br, "dirty_tree", lambda *a, **k: ["?? stand-in.txt"])
    for out in (br.FEED, br.SHIP_STAGING, br.REPLICA_ROOT, tmp_path / "elsewhere"):
        assert br.main(["--version", "0.2.9000", "--output-dir", str(out)]) == 2, out
        assert f"build: refuse 0.2.9000 into {out}: a task build packs only" in capsys.readouterr().err
        assert not out.exists() or not any(out.iterdir()), "refused before any step wrote"
    assert br.task_output_refusal("0.2.9000", br.REPLICA_ROOT / "staging-820f") is None
    assert br.task_output_refusal("0.2.2", br.FEED) is None, "a release version keeps its folders"


def test_ship_stops_on_a_failed_backup_or_promote(br, staging, tmp_path, capsys):
    w = World(br, [[]], promote_error="promote: refused copy")
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert "setup" not in w.log and "ship: FAILED promote: refused copy" in capsys.readouterr().out


def test_ship_game_started_during_the_close_blocks_the_install(br, staging, tmp_path, capsys):
    """Nothing installed, and no app start while the game runs (CLAUDE.md rule 5): one line says it stays closed."""
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    rl = _proc(br, 5, "RocketLeague.exe", "C:\\Games\\RocketLeague.exe")
    w = World(br, [[app], [app], [rl]])
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert not [x for x in w.log if isinstance(x, tuple) and x[0] == "install"] and "start" not in w.log
    out = capsys.readouterr().out
    assert "ship: FAILED before the install: Rocket League [5], app closed" in out
    assert "ship: the app stays closed: Rocket League runs (pid 5); start it after the match" in out


def test_ship_stop_before_the_install_relaunches_the_app_as_it_was(br, staging, tmp_path, capsys):
    """No Setup in the feed after the app was closed: nothing changed in the install, Rocket League is closed, so
    the owner's app starts again as it was."""
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "current" / "Backpost.exe")
    w = World(br, [[app], [app], []], setup_error="no BackpostApp*Setup*.exe in C:\\feed")
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert w.log[-2:] == ["procs", "start"] and not [x for x in w.log if isinstance(x, tuple) and x[0] == "install"]
    out = capsys.readouterr().out
    assert "ship: FAILED no BackpostApp*Setup*.exe in C:\\feed" in out
    assert "ship: relaunched the app as it was (pid 77); nothing installed" in out


def test_ship_exception_is_one_line_and_names_the_app_state(br, staging, tmp_path, capsys):
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "current" / "Backpost.exe")
    w = World(br, [[app], [app], []], install_error=RuntimeError("Setup run failed: timeout"))
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    out = capsys.readouterr().out
    assert "ship: FAILED RuntimeError: Setup run failed: timeout" in out and "Traceback" not in out
    assert "ship: the app stays closed (the install step ran and failed)" in out and "start" not in w.log

    def broken():
        raise RuntimeError("powershell failed (1)")
    deps = World(br, [[]]).deps()
    deps["procs"] = broken
    assert br.ship(23, staging=staging, feed=tmp_path, deps=deps) == 1
    out = capsys.readouterr().out
    assert out.strip().splitlines() == ["ship: FAILED RuntimeError: powershell failed (1)"], out


def test_ship_failed_install_with_the_app_closed_says_so(br, staging, tmp_path, capsys):
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "current" / "Backpost.exe")
    w = World(br, [[app], [app], []], install_code=5)
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 5
    out = capsys.readouterr().out
    assert "ship: FAILED install exit 5" in out and "ship: the app stays closed (the install step ran" in out
    assert "start" not in w.log


def test_ship_never_closes_the_app_while_rocket_league_runs(br, staging, tmp_path, capsys):
    """CLAUDE.md rule 5: a game started during the backup and promote stops the ship before the close."""
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    rl = _proc(br, 5, "RocketLeague.exe", "C:\\Games\\RocketLeague.exe")
    w = World(br, [[app], [app, rl]])
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 2
    assert w.log == ["procs", "checks", ("backup", w.log[2][1], 23), "promote", "procs"], w.log
    assert "ship: FAILED Rocket League started (pid 5); promoted, the app not closed" in capsys.readouterr().out


def test_ship_close_failure_installs_nothing(br, staging, tmp_path, capsys):
    """Pids still alive after Stop-Process: the app runs, so the line says nothing was installed and no more."""
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    w = World(br, [[app]], close_error=br.AppStillAlive("ship: app pids [10] still alive after Stop-Process"))
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert "setup" not in w.log and "start" not in w.log
    out = capsys.readouterr().out
    assert out.strip().splitlines() == [
        "ship: FAILED ship: app pids [10] still alive after Stop-Process; nothing installed"], out


def _real_close(br, *, alive):
    """The ship's close dep through the real close_app: the quit is taken, the pids never end on their own."""
    return lambda pids: br.close_app(pids, alive=alive, close=lambda p: None, stop=lambda p: None,
                                     send_quit=lambda: (True, "delivered"), sleep=lambda s: None,
                                     clock=iter(range(1000)).__next__, wait=2)


def test_ship_still_alive_after_stop_prints_the_close_lines_first(br, staging, tmp_path, capsys):
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    deps = World(br, [[app]]).deps()
    deps["close"] = _real_close(br, alive=lambda p: True)
    assert br.ship(23, staging=staging, feed=tmp_path, deps=deps) == 1
    assert capsys.readouterr().out.strip().splitlines() == [
        "ship: quit sent over the app pipe",
        "ship: Stop-Process -Id [10] (the quit did not end them in 2 s)",
        "ship: FAILED ship: app pids [10] still alive after Stop-Process; nothing installed"]


def test_ship_powershell_error_after_the_quit_says_the_app_may_be_closed(br, staging, tmp_path, capsys):
    """processes() fails in the wait loop after a taken quit (_powershell raises a plain
    RuntimeError, with stderr text over more lines). The app may have quit: the may-be-closed line, on one line,
    after the quit line; no install, no relaunch."""
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    reads = []

    def alive(pid):
        reads.append(pid)
        if len(reads) > 1:
            raise RuntimeError("powershell failed (1):\n  Get-CimInstance : access denied\r\n")
        return True
    w = World(br, [[app]])
    deps = w.deps()
    deps["close"] = _real_close(br, alive=alive)
    assert br.ship(23, staging=staging, feed=tmp_path, deps=deps) == 1
    assert "setup" not in w.log and "start" not in w.log
    assert capsys.readouterr().out.strip().splitlines() == [
        "ship: quit sent over the app pipe",
        "ship: FAILED close error RuntimeError: powershell failed (1): Get-CimInstance : access denied; nothing "
        "installed; the app may be closed: start it with start_app_wmi() while Rocket League is closed"]


def test_ship_plain_runtime_error_in_the_close_says_the_app_may_be_closed(br, staging, tmp_path, capsys):
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    w = World(br, [[app]], close_error=RuntimeError("powershell failed (1): x"))
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert "setup" not in w.log and "start" not in w.log
    assert capsys.readouterr().out.strip().splitlines() == [
        "ship: FAILED close error RuntimeError: powershell failed (1): x; nothing installed; the app may be closed: "
        "start it with start_app_wmi() while Rocket League is closed"]


def test_ship_other_close_error_after_the_quit_says_the_app_may_be_closed(br, staging, tmp_path, capsys):
    """A non-RuntimeError in the close (for example the process read in the wait loop, after the quit was
    taken) stops the ship with one line that names the error and says how to start the app; nothing installed,
    no relaunch. KeyboardInterrupt and SystemExit are not caught."""
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    w = World(br, [[app]], close_error=OSError("processes not read"))
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert "setup" not in w.log and "start" not in w.log
    out = capsys.readouterr().out
    assert out.strip().splitlines() == [
        "ship: FAILED close error OSError: processes not read; nothing installed; the app may be closed: start it "
        "with start_app_wmi() while Rocket League is closed"], out
    for stop in (KeyboardInterrupt(), SystemExit(9)):
        w = World(br, [[app]], close_error=stop)
        with pytest.raises(type(stop)):
            br.ship(23, staging=staging, feed=tmp_path, deps=w.deps())


def test_ship_install_and_relaunch_failures(br, staging, tmp_path, capsys):
    w = World(br, [[]], install_code=1)
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    w = World(br, [[]], installed="0.1.899")
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert "ship: FAILED installed version 0.1.899, expected 0.1.900" in capsys.readouterr().out
    app = _proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")
    w = World(br, [[app], [app], []], in_job=True)
    assert br.ship(23, staging=staging, feed=tmp_path, deps=w.deps()) == 1
    assert "the relaunched app is in a job" in capsys.readouterr().out


def test_pid_filters(br):
    procs = [_proc(br, 1, "backpost.exe", br.INSTALL_DIR / "current" / "Backpost.exe"),
             _proc(br, 2, "Backpost.exe", br.REPLICA_ROOT / "sbx" / "Local" / "Backpost.exe"),  # a sandbox app
             _proc(br, 3, "RocketLeague.exe", "C:\\Games\\RocketLeague.exe"),
             _proc(br, 4, "RocketLeague.exe", br.REPLICA_ROOT / "s" / "RocketLeague.exe"),
             {"pid": 5, "name": "Backpost.exe", "path": None}]
    assert br.app_pids(procs) == [1]
    assert br.rl_pids(procs) == [3, 4]  # the game at any path, pid 4 under the replica root included


def test_close_app_closes_then_stops_by_exact_pid(br):
    alive = {10, 11}
    calls = []
    clock = iter(range(0, 1000)).__next__

    def close(pid):
        calls.append(("close", pid))
        if pid == 11:
            alive.discard(11)  # 11 answers CloseMainWindow, 10 does not

    def stop(pid):
        calls.append(("stop", pid))
        alive.discard(pid)
    lines = br.close_app([10, 11], alive=lambda p: p in alive, close=close, stop=stop, sleep=lambda s: None,
                         clock=lambda: float(clock()), wait=5)
    assert calls == [("close", 10), ("close", 11), ("stop", 10)], calls
    assert lines[-1] == "ship: app closed (stop) pids [10, 11]"
    with pytest.raises(br.AppStillAlive, match=r"\[10\] still alive"):
        br.close_app([10], alive=lambda p: True, close=lambda p: None, stop=lambda p: None,
                     sleep=lambda s: None, clock=lambda: float(clock()), wait=2)


def test_a_reused_pid_is_never_closed_or_stopped(br, monkeypatch):
    """The close and the stop act only while the pid is still an app image in the install folder: a pid that Rocket
    League (or any other process) got since is never touched."""
    seen = [[_proc(br, 10, "Backpost.exe", br.INSTALL_DIR / "Backpost.exe")],
            [_proc(br, 10, "RocketLeague.exe", "C:\\Games\\RocketLeague.exe")]]
    monkeypatch.setattr(br, "processes", lambda: seen[0])
    assert br._ps_alive(10) is True
    monkeypatch.setattr(br, "processes", lambda: seen[1])
    assert br._ps_alive(10) is False
    calls = []
    lines = br.close_app([10], alive=lambda p: False, close=lambda p: calls.append(("close", p)),
                         stop=lambda p: calls.append(("stop", p)), sleep=lambda s: None, clock=lambda: 0.0, wait=1)
    assert calls == [] and lines == ["ship: app closed (close) pids [10]"]
    # No quit message either: the pipe may belong to an app that started since, under another pid
    lines = br.close_app([10], alive=lambda p: False, close=lambda p: calls.append(("close", p)),
                         stop=lambda p: calls.append(("stop", p)),
                         send_quit=lambda: calls.append("quit") or (True, "delivered"),
                         sleep=lambda s: None, clock=lambda: 0.0, wait=1)
    assert calls == [] and lines == ["ship: app closed (close) pids [10]"]


class FakeApp:
    """App pids under a fake clock. A taken quit ends them `ends_after` s later (None: never, as an app without
    the quit message); `sleep` moves the clock on; `calls` keeps the side effects in order."""

    def __init__(self, pids, *, taken=True, reason="delivered", ends_after=None):
        self.now, self.pids, self.calls = 0.0, set(pids), []
        self.taken, self.reason, self.ends_after, self.quit_at = taken, reason, ends_after, None

    def send_quit(self):
        self.calls.append("quit")
        if self.taken:
            self.quit_at = self.now
        return self.taken, self.reason

    def alive(self, pid):
        if self.quit_at is not None and self.ends_after is not None and self.now >= self.quit_at + self.ends_after:
            self.pids.clear()
        return pid in self.pids

    def close(self, pid):
        self.calls.append(("close", pid))

    def stop(self, pid):
        self.calls.append(("stop", pid))
        self.pids.discard(pid)

    def sleep(self, seconds):
        self.now += seconds

    def run(self, br, pids, **kw):
        return br.close_app(pids, alive=self.alive, close=self.close, stop=self.stop, send_quit=self.send_quit,
                            sleep=self.sleep, clock=lambda: self.now, **kw)


def test_close_app_quit_over_the_pipe_ends_the_app_in_the_close_phase(br):
    fake = FakeApp([10, 11], ends_after=3.0)
    lines = fake.run(br, [10, 11])
    assert lines == ["ship: quit sent over the app pipe", "ship: app closed (close) pids [10, 11]"], lines
    assert fake.calls == ["quit"]  # no CloseMainWindow, no Stop-Process


def test_close_app_falls_back_to_close_main_window_when_no_app_takes_the_quit(br):
    fake = FakeApp([10], taken=False, reason="no_app")
    lines = fake.run(br, [10], wait=5)
    assert fake.calls == ["quit", ("close", 10), ("stop", 10)], fake.calls
    assert lines == ["ship: quit not taken over the app pipe (no_app)", "ship: CloseMainWindow sent to pid 10",
                     "ship: Stop-Process -Id [10] (CloseMainWindow did not end them in 5 s)",
                     "ship: app closed (stop) pids [10]"], lines


def test_close_app_judges_by_pid_exit_not_by_a_taken_quit(br):
    """An app built before the quit message: its pipe takes "quit" (signal_quit True) and the app runs on."""
    fake = FakeApp([10], ends_after=None)
    lines = fake.run(br, [10], wait=5)
    assert fake.calls == ["quit", ("stop", 10)], fake.calls
    assert lines == ["ship: quit sent over the app pipe", "ship: Stop-Process -Id [10] (the quit did not end them in 5 s)",
                     "ship: app closed (stop) pids [10]"], lines


def test_close_wait_outlasts_the_apps_own_engine_stop(br):
    """The app's quit waits up to QUIT_ENGINE_SECONDS for its engine, then closes its window and exits: the tool's
    close phase is longer, so that clean quit is never hard-stopped at its end."""
    from backpost import app
    assert br.app_close_wait() >= app.QUIT_ENGINE_SECONDS + 10.0, (br.app_close_wait(), app.QUIT_ENGINE_SECONDS)
    late = app.QUIT_ENGINE_SECONDS + 2.0  # an engine that used its whole stop time; the app ends 2 s later
    fake = FakeApp([10, 11], ends_after=late)
    assert fake.run(br, [10, 11])[-1] == "ship: app closed (close) pids [10, 11]" and fake.calls == ["quit"]
    fake = FakeApp([10, 11], ends_after=late)  # the old wait, equal to the app's own, hard-stopped that app
    assert fake.run(br, [10, 11], wait=app.QUIT_ENGINE_SECONDS)[-1] == "ship: app closed (stop) pids [10, 11]"
    assert ("stop", 10) in fake.calls


def test_ship_closes_the_installed_app_of_this_users_env(br, tmp_path, monkeypatch):
    from backpost import brand
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "owner-local"))
    monkeypatch.setenv("USERNAME", "playerone")
    seen = []
    monkeypatch.setattr(br, "close_target", lambda pids, target: seen.append((list(pids), target)) or ["done"])
    assert br._ship_deps(None)["close"]([10]) == ["done"]
    assert seen == [([10], br.app_target())]
    assert seen[0][1]["key_dir"] == tmp_path / "owner-local" / brand.STATE_FOLDER


def test_close_target_quits_a_real_listener_through_its_pipe(br, tmp_path, monkeypatch):
    """Both sides of the pipe in one process, no window: the app's listener on the key folder and pipe that run()
    takes under a sandbox env (_inst_dir, _default_pipe), and the tool's quit aimed by app_target(env)."""
    from backpost import app, lock, playback
    env = {"LOCALAPPDATA": str(tmp_path / "Local"), "USERNAME": f"close-{uuid.uuid4().hex}"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(app, "_instance", {})
    quit_seen = threading.Event()
    assert app.acquire_or_signal(app._inst_dir(), lambda: None, on_quit=quit_seen.set) == "acquired"
    try:
        touched = []
        lines = br.close_app([10], alive=lambda pid: not quit_seen.is_set(), close=touched.append,
                             stop=touched.append, send_quit=br.pipe_quit(br.app_target(env)), sleep=quit_seen.wait)
    finally:
        app._instance["listener"].close()
        lock.release(app._instance["lock"])
    assert lines == ["ship: quit sent over the app pipe", "ship: app closed (close) pids [10]"], lines
    assert touched == [] and app.last_signal_reason == "delivered"


def test_process_in_job_reads_this_process(br):
    assert br.process_in_job(os.getpid()) in (True, False)
    assert br.process_in_job(0x7FFFFFF0) is None


def test_ui_bundle_names_hold_each_layout(br, tmp_path):
    """The release ships the shared stylesheets once as base.css, and the chart engine as chart.js beside app.js (app.js
    loads it when a chart first shows): a tree with ui/src/base-entry.ts or ui/src/chart-entry.ts needs that file in
    the build, a tree without the entry does not; the four bundle files stay in each."""
    assert br.ui_bundle_names(tmp_path) == ("app.js", "app.css", "overlay.js", "overlay.css")
    (tmp_path / "ui" / "src").mkdir(parents=True)
    (tmp_path / "ui" / "src" / "base-entry.ts").write_text("import './x.css';\n", encoding="utf-8")
    assert br.ui_bundle_names(tmp_path) == ("app.js", "app.css", "overlay.js", "overlay.css", "base.css")
    (tmp_path / "ui" / "src" / "chart-entry.ts").write_text("export {};\n", encoding="utf-8")
    assert br.ui_bundle_names(tmp_path) == ("app.js", "app.css", "overlay.js", "overlay.css", "base.css", "chart.js")


def test_check_build_static_walk_covers_base_css(br, tmp_path):
    """Whatever the pinned list holds, check_build's static walk asks for every built source file, base.css too."""
    src = tmp_path / "static"
    (src / "ui").mkdir(parents=True)
    for name in ("app.js", "base.css"):
        (src / "ui" / name).write_text("x", encoding="utf-8")
    internal = tmp_path / "onedir" / "_internal"
    (internal / "backpost" / "static" / "ui").mkdir(parents=True)
    (internal / "backpost" / "static" / "ui" / "app.js").write_text("x", encoding="utf-8")
    probs = br._runtime_problems(internal, src)
    assert any(p.startswith("static: 1 of 2 source file(s) missing in the build: ui/base.css") for p in probs), probs


def test_github_stage_refuses_a_download_the_sha256_list_does_not_hold(br, tmp_path):
    """The GitHub release carries Portable.zip beside Setup, each with its line in SHA256SUMS.txt: a staging without
    Portable.zip, without its line, or with a line of other bytes for either download is refused before anything is
    staged."""
    import hashlib
    portable, setup = f"{br.PACK_ID}-win-Portable.zip", br.SETUP_EXE
    staging = tmp_path / "staging"
    staging.mkdir()
    for name in ("releases.win.json", f"{br.PACK_ID}-0.1.900-full.nupkg", setup):
        (staging / name).write_bytes(name.encode())
    kw = {"feed": tmp_path / "feed", "onedir": tmp_path / "onedir", "repo": "https://github.com/example/backpost"}
    good = f"{hashlib.sha256(b'portable').hexdigest()}  {portable}\n"
    setup_sha = hashlib.sha256(setup.encode()).hexdigest()
    setup_line = f"{setup_sha}  {setup}\n"
    cases = ((None, setup_line + good, f"without {portable}"),
             (b"portable", setup_line, f"{portable} not uniquely listed"),
             (b"portable", setup_line + good + good, f"{portable} not uniquely listed"),
             (b"other bytes", setup_line + good, f"lists {portable} with sha256 {good[:12]}, the file has "
                                                 f"{hashlib.sha256(b'other bytes').hexdigest()[:12]}"),
             (b"portable", f"{'0' * 64}  {setup}\n{good}", f"lists {setup} with sha256 {'0' * 12}, the file has "
                                                           f"{setup_sha[:12]}"))
    for data, sums, why in cases:
        (staging / portable).unlink(missing_ok=True)
        if data is not None:
            (staging / portable).write_bytes(data)
        (staging / br.SHA256SUMS).write_text(sums, encoding="utf-8")
        with pytest.raises(SystemExit, match=f"^github-stage: refuse.*{why}"):
            br.github_stage(staging, tmp_path / "out", **kw)
        assert not (tmp_path / "out").exists(), why
    package(staging / f"{br.PACK_ID}-0.1.900-full.nupkg", "0.1.900")
    files = downloads(staging, br.PACK_ID, "0.1.900")
    sums = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in files)
    (staging / br.SHA256SUMS).write_text(sums, encoding="utf-8")
    assert br.github_stage(staging, tmp_path / "out", **kw)[1:4] == [setup, portable, br.SHA256SUMS]


def test_main_ship_arguments(br, monkeypatch):
    seen = {}
    monkeypatch.setattr(br, "ship", lambda n, **kw: seen.update(n=n, **kw) or 0)
    assert br.main(["--ship", "23", "--staging", "C:\\s", "--backup-dir", "C:\\b"]) == 0
    assert seen == {"n": 23, "staging": Path("C:\\s"), "backup_dir": "C:\\b", "feed": br.FEED}
    for argv in (["--ship", "23", "--install"], ["--ship", "23", "--promote", "C:\\s"], ["--staging", "C:\\s"],
                 ["--backup-dir", "C:\\b"]):
        with pytest.raises(SystemExit):
            br.main(argv)


# --- a release refuses stale band data ---------------------------------------
# The surfaces show each stat beside the rank-band median of backpost/site_baseline.json; an old file gives the user
# wrong reference values with no sign of it. The rule: 60 days, no override; 30 to 60 days warns.
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


def _band_file(folder, name, key, value):
    path = Path(folder) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({key: value, "playlists": {}}), encoding="utf-8")
    return path


def _iso(at):
    return at.isoformat(timespec="seconds")


def test_baseline_age_45_days_warns_and_passes(br, tmp_path):
    root = tmp_path / "tree"
    path = _band_file(root / "backpost", "site_baseline.json", "built_at", _iso(NOW - timedelta(days=45)))
    verdict, line = br.baseline_age(path, "built_at", NOW)
    assert verdict == "warn" and "WARNING" in line and "45 days old" in line and "\n" not in line, line
    refused, lines = br.band_data_check(root, NOW)
    warned = [ln for ln in lines if "45 days old" in ln]
    assert refused == [] and len(warned) == 1 and "WARNING backpost/site_baseline.json" in warned[0], lines


@pytest.mark.parametrize("days, verdict, age", [
    (0, "ok", "0 days old"),
    (1, "ok", "1 day old"),
    (29, "ok", "29 days old"),
    (30, "warn", "30 days old"),
    (60, "warn", "60 days old"),
    (61, "refuse", "61 days old"),
])
def test_baseline_age_limits(br, tmp_path, days, verdict, age):
    """A file built today is ok; 30 to 60 whole days warns; more than 60 refuses. The line gives the age in days."""
    path = _band_file(tmp_path, "site_baseline.json", "built_at", _iso(NOW - timedelta(days=days, hours=1)))
    got, line = br.baseline_age(path, "built_at", NOW)
    assert got == verdict and age in line, line


@pytest.mark.parametrize("data", [{}, {"built_at": None}, {"built_at": ""}, {"built_at": 20261117},
                                  {"built_at": "soon"}, {"built_at": "2026-13-45T00:00:00+00:00"}])
def test_baseline_age_missing_or_unparseable_date_is_refused(br, tmp_path, data):
    """A value is never invented: no date, or one that does not parse, refuses the release."""
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({**data, "playlists": {}}), encoding="utf-8")
    verdict, line = br.baseline_age(path, "built_at", NOW)
    assert verdict == "refuse" and "site_baseline.json" in line and "built_at" in line, line
    assert "refresh the band data" in line and "\n" not in line, line


def test_baseline_age_missing_or_broken_file_is_refused(br, tmp_path):
    path = tmp_path / "site_baseline.json"
    verdict, line = br.baseline_age(path, "built_at", NOW)
    assert verdict == "refuse" and "site_baseline.json missing" in line, line
    for raw in ("{not json", "[]", "", "\xff"):
        path.write_bytes(raw.encode("latin-1"))
        verdict, line = br.baseline_age(path, "built_at", NOW)
        assert verdict == "refuse" and "site_baseline.json" in line and "\n" not in line, (raw, line)


def test_baseline_age_future_date_is_refused(br, tmp_path):
    path = _band_file(tmp_path, "site_baseline.json", "built_at", _iso(NOW + timedelta(days=3)))
    verdict, line = br.baseline_age(path, "built_at", NOW)
    assert verdict == "refuse" and "in the future" in line and "built_at 2026-11-29" in line, line
    _band_file(tmp_path, "site_baseline.json", "built_at", _iso(NOW + timedelta(hours=20)))  # clock skew: up to a day
    assert br.baseline_age(path, "built_at", NOW)[0] == "ok"


def test_baseline_age_checks_both_files(br, tmp_path):
    """site_baseline.json built_at and rank_medians.json pulled_at. The release no longer holds rank_medians.json,
    so its absence is no refusal; a missing site_baseline.json is."""
    root = tmp_path / "tree"
    pkg = root / "backpost"
    _band_file(pkg, "site_baseline.json", "built_at", _iso(NOW - timedelta(days=1)))
    _band_file(pkg, "rank_medians.json", "pulled_at", _iso(NOW - timedelta(days=200)))
    refused, _ = br.band_data_check(root, NOW)
    assert len(refused) == 1 and "rank_medians.json pulled_at" in refused[0] and "200 days" in refused[0], refused
    _band_file(pkg, "site_baseline.json", "built_at", _iso(NOW - timedelta(days=200)))
    _band_file(pkg, "rank_medians.json", "pulled_at", _iso(NOW - timedelta(days=1)))
    refused, _ = br.band_data_check(root, NOW)
    assert len(refused) == 1 and "site_baseline.json built_at" in refused[0], refused
    _band_file(pkg, "rank_medians.json", "pulled_at", "not a date")
    refused, _ = br.band_data_check(root, NOW)
    assert len(refused) == 2, refused
    (pkg / "rank_medians.json").unlink()
    _band_file(pkg, "site_baseline.json", "built_at", _iso(NOW))
    refused, lines = br.band_data_check(root, NOW)
    assert refused == [] and any("rank_medians.json" in ln for ln in lines), lines
    (pkg / "site_baseline.json").unlink()
    refused, _ = br.band_data_check(root, NOW)
    assert len(refused) == 1 and "site_baseline.json missing" in refused[0], refused


def test_baseline_age_prints_newest_replay_date_and_keeps_built_at_refuse_rule(br, tmp_path):
    """The band data line prints replay_dates.to for ok, warn, and age-refused verdicts (including the shipped file),
    while keeping the 60-day refuse rule on built_at unchanged (old or missing replay_dates never refuses)."""
    # Shipped backpost/site_baseline.json prints its replay_dates.to date.
    shipped = ROOT / "backpost" / "site_baseline.json"
    shipped_raw = json.loads(shipped.read_text(encoding="utf-8"))
    shipped_at = datetime.fromisoformat(shipped_raw["built_at"])
    v_ship, line_ship = br.baseline_age(shipped, "built_at", shipped_at + timedelta(days=1))
    assert v_ship == "ok" and f"newest replay {shipped_raw['replay_dates']['to']}" in line_ship, line_ship

    # Fresh built_at with old replay_dates.to still passes and prints replay_dates.to.
    p_ok = tmp_path / "ok.json"
    p_ok.write_text(json.dumps({
        "built_at": _iso(NOW - timedelta(days=1)),
        "replay_dates": {"from": "2024-05-31", "to": "2025-01-15"},
        "playlists": {},
    }), encoding="utf-8")
    verdict, line = br.baseline_age(p_ok, "built_at", NOW)
    assert verdict == "ok" and "newest replay 2025-01-15" in line and "\n" not in line, line

    # 45-day built_at warns and prints replay_dates.to.
    p_warn = tmp_path / "warn.json"
    p_warn.write_text(json.dumps({
        "built_at": _iso(NOW - timedelta(days=45)),
        "replay_dates": {"from": "2025-11-02", "to": "2026-04-29"},
        "playlists": {},
    }), encoding="utf-8")
    verdict, line = br.baseline_age(p_warn, "built_at", NOW)
    assert verdict == "warn" and "45 days old" in line and "newest replay 2026-04-29" in line, line

    # 61-day built_at refuses and still prints replay_dates.to.
    p_ref = tmp_path / "refuse.json"
    p_ref.write_text(json.dumps({
        "built_at": _iso(NOW - timedelta(days=61)),
        "replay_dates": {"from": "2025-11-02", "to": "2026-04-29"},
        "playlists": {},
    }), encoding="utf-8")
    verdict, line = br.baseline_age(p_ref, "built_at", NOW)
    assert verdict == "refuse" and "61 days old" in line and "limit 60" in line and "newest replay 2026-04-29" in line, line

    # Missing replay_dates on site_baseline.json prints unknown and does not refuse a fresh built_at.
    p_missing = tmp_path / "no_rd.json"
    p_missing.write_text(json.dumps({"built_at": _iso(NOW - timedelta(days=2)), "playlists": {}}), encoding="utf-8")
    verdict, line = br.baseline_age(p_missing, "built_at", NOW)
    assert verdict == "ok" and "newest replay unknown" in line, line


def test_baseline_age_main_refuses_a_packing_build_before_any_step(br, tmp_path, monkeypatch, capsys):
    """main: the check runs after the clean-tree check and before every build step; a packing
    build with a stale file exits 2 with one line on stderr. --no-pack makes no package (nothing ships): the line is
    printed and the build goes on. A 45-day file warns and the build goes on."""
    root = tmp_path / "tree"
    now = datetime.now(timezone.utc)
    _band_file(root / "backpost", "site_baseline.json", "built_at", _iso(now - timedelta(days=200)))
    monkeypatch.setattr(br, "ROOT", root)
    monkeypatch.setattr(br, "dirty_tree", lambda *a, **k: [])

    class Built(Exception):
        pass

    def no_step(*a, **k):
        raise Built()
    for name in ("release_checks", "version", "write_build_info", "write_version_files", "ui_build", "build", "pack"):
        monkeypatch.setattr(br, name, no_step)
    for argv in ([], ["--install"]):
        assert br.main([*argv, "--output-dir", str(tmp_path / "feed")]) == 2
        got = capsys.readouterr()
        lines = [ln for ln in got.err.splitlines() if "site_baseline.json" in ln]
        assert len(lines) == 1 and "200 days old" in lines[0] and "refused" in lines[0], got
    with pytest.raises(Built):
        br.main(["--no-pack"])
    out = capsys.readouterr().out
    assert [ln for ln in out.splitlines() if "200 days old" in ln and "--no-pack" in ln], out
    _band_file(root / "backpost", "site_baseline.json", "built_at", _iso(now - timedelta(days=45)))
    with pytest.raises(Built):
        br.main(["--output-dir", str(tmp_path / "feed")])
    assert [ln for ln in capsys.readouterr().out.splitlines() if "WARNING" in ln and "45 days old" in ln]


def test_dirty_tree_refuses_build(br, monkeypatch, capsys, tmp_path):
    """A dirty-tree build exits 2 with a listing on stderr (no decision number); a clean build
    reaches the build steps. dirty_tree(root, run) returns the `git status --porcelain` lines. Fakes only: no git,
    no PyInstaller."""
    seen = []

    def fake_status(cmd, **k):
        seen.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout=" M tools/x.py\n?? y.txt\n", stderr="")

    dirty = br.dirty_tree(tmp_path, run=fake_status)
    assert dirty == [" M tools/x.py", "?? y.txt"], f"dirty_tree lines: {dirty!r}"
    assert seen and seen[0][:2] == ["git", "status"], seen

    class Built(Exception):
        pass

    def no_build(*a, **k):
        raise Built()

    for name in ("write_build_info", "write_version_files", "build", "pack"):
        monkeypatch.setattr(br, name, no_build)
    monkeypatch.setattr(br, "dirty_tree", lambda *a, **k: list(dirty))
    capsys.readouterr()
    assert br.main(["--version", "0.1.1", "--no-pack"]) == 2
    err = capsys.readouterr().err
    assert "refusing to build" in err and "uncommitted change(s)" in err, err
    assert not re.search(r"decisions?\s+\d", err, re.IGNORECASE), ("the refusal cites a number", err)
    assert "M tools/x.py" in err and "?? y.txt" in err, f"no listing on stderr: {err!r}"

    monkeypatch.setattr(br, "dirty_tree", lambda *a, **k: [])
    with pytest.raises(Built):
        br.main(["--version", "0.1.1", "--no-pack"])
    assert "refusing to build" not in capsys.readouterr().err


def test_no_npm_ci_flag_passes_through_and_refuses_non_build_modes(br, monkeypatch, tmp_path):
    """--no-npm-ci passes allow_npm_ci=False to ui_build and is refused on non-build modes."""
    for bad_argv in (["--ship", "1", "--no-npm-ci"], ["--promote", str(tmp_path), "--no-npm-ci"],
                     ["--install-only", "--no-npm-ci"], ["--backup-owner-db", str(tmp_path), "--release", "1", "--no-npm-ci"],
                     ["--github-stage", str(tmp_path), str(tmp_path / "out"), "--no-npm-ci"]):
        with pytest.raises(SystemExit) as ex:
            br.main(bad_argv)
        assert ex.value.code == 2, bad_argv

    seen = []
    monkeypatch.setattr(br, "dirty_tree", lambda *a, **k: [])
    monkeypatch.setattr(br, "band_data_check", lambda *a, **k: ([], []))
    monkeypatch.setattr(br, "write_build_info", lambda *a, **k: tmp_path / "info.json")
    monkeypatch.setattr(br, "write_version_files", lambda *a, **k: None)

    def fake_ui_build(*, allow_npm_ci=None):
        seen.append(allow_npm_ci)
        raise SystemExit("stop-after-ui")

    monkeypatch.setattr(br, "ui_build", fake_ui_build)
    with pytest.raises(SystemExit, match="stop-after-ui"):
        br.main(["--version", "0.1.1", "--no-pack", "--no-npm-ci"])
    with pytest.raises(SystemExit, match="stop-after-ui"):
        br.main(["--version", "0.1.1", "--no-pack"])
    assert seen == [False, None]


# ---------------------------------------------------------------- promote keeps the previous installers; the
# pre-install backup of the owner database
def _sha256_of(path):
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_promote_keeps_the_previous_installers(br, tmp_path, capsys):
    """keep_previous copies the feed's fixed-name Setup and Portable to versioned names
    beside them before promote overwrites them: hashes equal, originals untouched, a rerun reuses the copy, a copy
    with other bytes is refused (never overwritten), a feed without the file is fine, newest_setup ignores copies."""
    feed = tmp_path / "releases"
    feed.mkdir()
    setup, portable = f"{br.PACK_ID}-win-Setup.exe", f"{br.PACK_ID}-win-Portable.zip"
    (feed / setup).write_bytes(b"setup of release 19")
    (feed / portable).write_bytes(b"portable of release 19")
    before = {n: _sha256_of(feed / n) for n in (setup, portable)}
    kept = br.keep_previous(feed, (setup, portable), "0.1.5560")
    assert [p.name for p in kept] == [f"previous-{br.PACK_ID}-0.1.5560-win-Setup.exe",
                                      f"previous-{br.PACK_ID}-0.1.5560-win-Portable.zip"], kept
    for copy, name in zip(kept, (setup, portable)):
        assert _sha256_of(copy) == before[name] == _sha256_of(feed / name)
    out = capsys.readouterr().out
    assert out.count("promote: kept the previous installer as previous-") == 2, out
    assert br.newest_setup(feed) == feed / setup  # a kept copy is never taken for the newest Setup
    assert br.keep_previous(feed, (setup, portable), "0.1.5560") == kept  # rerun: same bytes, reused
    (feed / setup).write_bytes(b"setup of another build")
    with pytest.raises(SystemExit, match="other bytes"):
        br.keep_previous(feed, (setup, portable), "0.1.5560")
    assert _sha256_of(kept[0]) == before[setup]  # the kept copy was not overwritten
    empty = tmp_path / "empty"
    empty.mkdir()
    assert br.keep_previous(empty, (setup, portable), None) == [] and list(empty.iterdir()) == []
    stamped = br.keep_previous(feed, (portable,), None, now=0.0)
    assert re.fullmatch(rf"previous-{br.PACK_ID}-\d{{8}}-\d{{6}}-win-Portable\.zip", stamped[0].name), stamped
    with pytest.raises(SystemExit):
        br.previous_name(setup, "..\\x")


def _owner_db_file(path, games=3, stats=5, moments=4):
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE games (id INTEGER); CREATE TABLE stat_values (id INTEGER);"
                      "CREATE TABLE moments (id INTEGER);")
    for table, n in (("games", games), ("stat_values", stats), ("moments", moments)):
        con.executemany(f"INSERT INTO {table} VALUES (?)", [(i,) for i in range(n)])
    con.commit()
    con.close()
    return path


def test_backup_owner_db(br, tmp_path, capsys, monkeypatch):
    """--backup-owner-db DEST --release N: a dated copy through the SQLite backup API, the
    source unchanged (sha256), quick_check and the three counts printed; an existing copy is refused (never
    overwritten); counts that differ fail; DEST and --release are required."""
    src = _owner_db_file(tmp_path / "backpost.db")
    dest = tmp_path / "backups"
    dest.mkdir()
    sha = _sha256_of(src)
    copy = br.backup_owner_db(dest, 20, source=src, today="20261124")
    assert copy == dest / "backpost.db.pre-r20-20261124" and _sha256_of(src) == sha
    out = capsys.readouterr().out
    for line in ("backup: games: source 3, copy 3", "backup: stat_values: source 5, copy 5",
                 "backup: moments: source 4, copy 4",
                 "backup: quick_check ok", f"backup: OK {copy}"):
        assert line in out, (line, out)
    con = sqlite3.connect(copy)
    assert con.execute("SELECT COUNT(*) FROM stat_values").fetchone()[0] == 5
    con.close()
    copy_sha = _sha256_of(copy)
    with pytest.raises(SystemExit, match="exists"):
        br.backup_owner_db(dest, 20, source=src, today="20261124")
    assert _sha256_of(copy) == copy_sha and _sha256_of(src) == sha
    real_counts = br._counts
    calls = []

    def short(con):
        got = real_counts(con)
        calls.append(got)
        return dict(got, games=got["games"] - 1) if len(calls) == 2 else got  # the copy's read
    monkeypatch.setattr(br, "_counts", short)
    with pytest.raises(SystemExit, match="row counts differ"):
        br.backup_owner_db(dest, 20, source=src, today="20261125")
    monkeypatch.setattr(br, "_counts", real_counts)
    for bad_dest in ("", "relative\\folder", str(tmp_path / "missing")):
        with pytest.raises(SystemExit):
            br.backup_owner_db(bad_dest, 20, source=src, today="20261126")
    with pytest.raises(SystemExit, match="no database"):
        br.backup_owner_db(dest, 20, source=tmp_path / "none.db", today="20261126")
    with pytest.raises(SystemExit):
        br.backup_owner_db(dest, 0, source=src, today="20261126")
    with pytest.raises(SystemExit):  # argparse: --release is required with --backup-owner-db
        br.main(["--backup-owner-db", str(dest)])
    assert _sha256_of(src) == sha and not (dest / "backpost.db.pre-r20-20261126").exists()


def test_backup_owner_db_v14_v15_and_missing_table(br, tmp_path):
    """Pre-install backup passes on a schema-14 DB (with situations), a migrated schema-15 DB, and a DB missing
    a BACKUP_TABLES entry."""
    dest = tmp_path / "backups"
    dest.mkdir()
    src = tmp_path / brand.DB_NAME
    con = db.connect(src, backup_dir=tmp_path / "schema-bk")
    con.execute("INSERT INTO games (path, player_id, played_at, playlist_id) VALUES ('a.replay', 'Epic:me', 't', 11)")
    con.execute("CREATE TABLE situations (game_id INTEGER, n INTEGER, PRIMARY KEY (game_id, n))")
    con.execute("INSERT INTO situations VALUES (1, 1)")
    con.execute("PRAGMA user_version = 14")
    con.commit()
    con.close()

    copy14 = br.backup_owner_db(dest, 36, source=src, today="20261209")
    assert copy14.is_file()

    up = db.connect(src, backup_dir=tmp_path / "schema-bk")
    assert db.schema_version(up) == 16
    up.close()

    copy15 = br.backup_owner_db(dest, 37, source=src, today="20261209")
    assert copy15.is_file()

    partial = tmp_path / "partial.db"
    pcon = sqlite3.connect(partial)
    pcon.executescript("CREATE TABLE games (id INTEGER); INSERT INTO games VALUES (1);")
    pcon.commit()
    pcon.close()
    copy_partial = br.backup_owner_db(dest, 38, source=partial, today="20261209")
    assert copy_partial.is_file()
