"""Tests for WebView2 runtime detection, GUI entry guard, vpk pack framework flag, and __main__ demos_dir fallback."""
from __future__ import annotations

import importlib.util
import subprocess
import types
from pathlib import Path

import pytest

from backpost import rl_launch, webview_check

REPO = Path(__file__).resolve().parents[1]
CLIENT_ID = webview_check.WEBVIEW2_CLIENT_ID
WOW64_KEY = rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{CLIENT_ID}"
NATIVE_KEY = rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{CLIENT_ID}"


class _FakeKey:
    def __init__(self, values: dict[str, object]):
        self._values = values

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeWinreg:
    HKEY_LOCAL_MACHINE = 1
    HKEY_CURRENT_USER = 2

    def __init__(self, entries: dict[tuple[int, str], object]):
        self._entries = entries
        self.opened: list[tuple[int, str]] = []

    def OpenKey(self, hive: int, subkey: str):
        self.opened.append((hive, subkey))
        entry = self._entries.get((hive, subkey))
        if entry is None:
            raise FileNotFoundError(2, "not found", subkey)
        if isinstance(entry, BaseException):
            raise entry
        return _FakeKey(entry)

    def QueryValueEx(self, key: _FakeKey, name: str):
        if name not in key._values:
            raise FileNotFoundError(2, "value missing", name)
        val = key._values[name]
        if isinstance(val, BaseException):
            raise val
        return val, 1


# --- webview2_installed() -----------------------------------------------------


def test_webview2_installed_hklm_wow6432node(monkeypatch):
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    reg = _FakeWinreg({(_FakeWinreg.HKEY_LOCAL_MACHINE, WOW64_KEY): {"pv": "131.0.2903.86"}})
    assert webview_check.webview2_installed(_winreg=reg) is True
    assert webview_check.webview2_version(_winreg=reg) == "131.0.2903.86"


def test_webview2_installed_hklm_native(monkeypatch):
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    reg = _FakeWinreg({(_FakeWinreg.HKEY_LOCAL_MACHINE, NATIVE_KEY): {"pv": "131.0.2903.86"}})
    assert webview_check.webview2_installed(_winreg=reg) is True


def test_webview2_installed_hkcu(monkeypatch):
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    reg = _FakeWinreg({(_FakeWinreg.HKEY_CURRENT_USER, NATIVE_KEY): {"pv": "131.0.2903.86"}})
    assert webview_check.webview2_installed(_winreg=reg) is True


@pytest.mark.parametrize("pv", ["0.0.0.0", "", "   ", None])
def test_webview2_installed_rejects_empty_or_zero_version(monkeypatch, pv):
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    reg = _FakeWinreg({
        (_FakeWinreg.HKEY_LOCAL_MACHINE, WOW64_KEY): {"pv": pv},
        (_FakeWinreg.HKEY_CURRENT_USER, NATIVE_KEY): {"pv": pv},
    })
    assert webview_check.webview2_installed(_winreg=reg) is False


def test_webview2_installed_missing_returns_false(monkeypatch):
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    reg = _FakeWinreg({})
    assert webview_check.webview2_installed(_winreg=reg) is False
    assert len(reg.opened) == 3


def test_webview2_installed_unexpected_oserror_logs_and_continues(monkeypatch, capsys):
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    reg = _FakeWinreg({
        (_FakeWinreg.HKEY_LOCAL_MACHINE, WOW64_KEY): PermissionError(5, "access denied"),
        (_FakeWinreg.HKEY_CURRENT_USER, NATIVE_KEY): {"pv": "131.0.2903.86"},
    })
    assert webview_check.webview2_installed(_winreg=reg) is True
    assert "webview_check" in capsys.readouterr().out


def test_webview2_installed_non_windows_returns_true(monkeypatch):
    monkeypatch.setattr(webview_check.sys, "platform", "linux")
    assert webview_check.webview2_installed(_winreg=_FakeWinreg({})) is True


# --- ensure_webview2() --------------------------------------------------------


def _ensure(logs, asked, opened, *, yes=True, argv):
    """ensure_webview2 with its log, box and browser recorded; the box answers `yes`."""
    return webview_check.ensure_webview2(log=logs.append, ask=lambda t, b: asked.append((t, b)) or yes,
                                         open_page=lambda url: opened.append(url) or True, argv=argv)


def test_ensure_webview2_returns_true_when_present(monkeypatch):
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    monkeypatch.setattr(webview_check, "webview2_installed", lambda: True)
    logs, asked, opened = [], [], []
    assert _ensure(logs, asked, opened, argv=[]) is True
    assert logs == [] and asked == [] and opened == []


def test_ensure_webview2_returns_true_on_non_windows(monkeypatch):
    monkeypatch.setattr(webview_check.sys, "platform", "linux")
    monkeypatch.setattr(webview_check, "webview2_installed", lambda: False)
    logs, asked, opened = [], [], []
    assert _ensure(logs, asked, opened, argv=[]) is True
    assert logs == [] and asked == [] and opened == []


@pytest.fixture
def no_webview2(monkeypatch):
    """Windows without the runtime, on a start that may show a window."""
    monkeypatch.setattr(webview_check.sys, "platform", "win32")
    monkeypatch.setattr(webview_check, "webview2_installed", lambda: False)
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)


@pytest.mark.parametrize("yes", [True, False])
def test_a_start_without_webview2_asks_once_and_opens_the_page_on_yes(no_webview2, yes):
    logs, asked, opened = [], [], []
    assert _ensure(logs, asked, opened, yes=yes, argv=[]) is False
    assert asked == [("Backpost", "Backpost needs Microsoft Edge WebView2. Open the download page?")]
    assert opened == ([webview_check.WEBVIEW2_DOWNLOAD_URL] if yes else [])
    assert len(logs) == 1 and "WebView2 is not installed" in logs[0], logs


def test_the_logon_start_without_webview2_leaves_one_line_in_the_engine_log(no_webview2, monkeypatch, tmp_path):
    """--tray: no box, no page; the line lands in the engine log although the app has not run."""
    from backpost import app_log, frozen
    monkeypatch.setattr(frozen, "data_root", lambda *a, **k: tmp_path)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: root / "logs")
    asked, opened = [], []
    assert webview_check.ensure_webview2(ask=lambda t, b: asked.append(b) or True, open_page=opened.append,
                                         argv=["--tray"]) is False
    assert asked == [] and opened == []
    lines = [ln for f in (tmp_path / "logs").glob("engine-*.txt") for ln in f.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 and "app: not started: Microsoft Edge WebView2 is not installed" in lines[0], lines


def test_a_run_that_may_not_open_anything_asks_nothing(no_webview2, monkeypatch):
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: True)
    logs, asked, opened = [], [], []
    assert _ensure(logs, asked, opened, argv=[]) is False
    assert len(logs) == 1 and asked == [] and opened == []


@pytest.mark.parametrize("error", [None, OSError("no handler")])
def test_a_page_that_does_not_open_is_in_the_log(no_webview2, error):
    def open_page(url):
        if error is not None:
            raise error
        return False
    logs = []
    assert webview_check.ensure_webview2(log=logs.append, ask=lambda t, b: True, open_page=open_page, argv=[]) is False
    assert len(logs) == 2 and "download page did not open" in logs[1], logs


# --- packaging/entry.py GUI entry guard ---------------------------------------


def test_entry_main_exits_1_when_webview2_missing(monkeypatch):
    import backpost.__main__ as cli_main
    from backpost import app

    spec = importlib.util.spec_from_file_location("entry_webview_test", REPO / "packaging" / "entry.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)

    runs, clis, checks = [], [], []
    monkeypatch.setattr(app, "run", lambda *a, **k: runs.append((a, k)) or 0)
    monkeypatch.setattr(cli_main, "main", lambda argv: clis.append(list(argv)) or 0)
    monkeypatch.setattr(webview_check, "ensure_webview2", lambda argv=None, **kw: checks.append(argv) or False)

    assert entry.main([]) == 1
    assert entry.main(["--tray"]) == 1
    assert runs == []
    assert checks == [[], ["--tray"]]

    # CLI paths bypass the GUI WebView2 check
    assert entry.main(["--backfill"]) == 0
    assert clis == [["--backfill"]]
    assert checks == [[], ["--tray"]]


# --- tools/build_release.py pack() --framework webview2 -----------------------


def test_build_release_pack_passes_framework_webview2(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "data"))
    spec = importlib.util.spec_from_file_location("build_release_pack_wv2", REPO / "tools" / "build_release.py")
    br = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(br)

    monkeypatch.setattr(br, "vpk_exe", lambda: "vpk")
    cmds = []

    def fake_run(cmd, **kw):
        cmds.append(list(cmd))
        out_dir = Path(cmd[cmd.index("--outputDir") + 1])
        (out_dir / f"{br.PACK_ID}-win-Setup.exe").write_bytes(b"MZ")
        return subprocess.CompletedProcess(cmd, 0)

    setup = br.pack("0.2.0", tmp_path / "stage", run=fake_run)
    assert setup.name == f"{br.PACK_ID}-win-Setup.exe"
    assert len(cmds) == 1
    cmd = cmds[0]
    idx = cmd.index("--framework")
    assert cmd[idx + 1] == "webview2", cmd


# --- backpost/__main__.py demos_dir OSError fallback --------------------------


def test_main_resolve_demos_dir_falls_back_on_oserror(monkeypatch, tmp_path, capsys):
    import backpost.__main__ as main_mod

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    cfg = types.SimpleNamespace(demos_dir=None)

    def broken(_cfg):
        raise OSError("SHGetKnownFolderPath(Documents) failed: HRESULT 0x80070002")

    got = main_mod._resolve_demos_dir(broken, cfg)
    assert got == tmp_path / "Documents" / "My Games" / "Rocket League" / "TAGame" / "DemosEpic"
    out = capsys.readouterr().out
    assert "engine" in out and "demos folder" in out, out
