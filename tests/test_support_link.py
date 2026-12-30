"""Settings' Help "Support Backpost" link: the engine's one support address (app.SUPPORT_URL) turns it on.

Empty (as shipped): the settings answer says there is no support address and Api.open_support opens nothing. An
https:// address: the answer says there is one and one click opens it once in the user's browser. The browser is a
fake opener; the real one never starts."""
from __future__ import annotations

import webbrowser
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, rl_launch

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    cfg = tmp_path / "config.yaml"
    cfg.write_text((REPO / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    return app.Api(SimpleNamespace(log_dir=None, _log=lambda line: None), tmp_path / "reports", cfg)


@pytest.fixture
def opened(monkeypatch):
    calls = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: calls.append(url) or True)
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)  # Only the address decides here
    return calls


def test_shipped_support_address_is_kofi_and_empty_shows_no_link(api, opened, monkeypatch):
    assert app.SUPPORT_URL == "https://ko-fi.com/backpost"
    assert api.settings()["support"] is True
    assert api.open_support() == {"ok": True, "url": "https://ko-fi.com/backpost"}
    assert opened == ["https://ko-fi.com/backpost"]
    opened.clear()
    monkeypatch.setattr(app, "SUPPORT_URL", "")
    assert api.settings()["support"] is False
    assert api.open_support() == {"ok": False, "url": ""}
    assert opened == []


@pytest.mark.parametrize("url", ["http://example.com/support", "example.com/support", "https://", "  ",
                                 "javascript:alert(1)", "https://[bad/support"])
def test_an_address_that_is_not_https_is_no_address(api, opened, monkeypatch, url):
    monkeypatch.setattr(app, "SUPPORT_URL", url)
    assert api.settings()["support"] is False
    assert api.open_support()["ok"] is False
    assert opened == []


def test_a_support_address_shows_the_link_and_one_click_opens_it_once(api, opened, monkeypatch):
    monkeypatch.setattr(app, "SUPPORT_URL", "https://example.com/support")
    assert api.settings()["support"] is True
    assert api.open_support() == {"ok": True, "url": "https://example.com/support"}
    assert opened == ["https://example.com/support"]


def test_a_test_run_opens_nothing_even_with_an_address(api, opened, monkeypatch):
    monkeypatch.setattr(app, "SUPPORT_URL", "https://example.com/support")
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: True)
    assert api.open_support() == {"ok": False, "url": "https://example.com/support"}
    assert opened == []


def test_a_browser_that_fails_to_start_says_not_opened(api, monkeypatch):
    monkeypatch.setattr(app, "SUPPORT_URL", "https://example.com/support")
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)

    def broken(url, *a, **k):
        raise webbrowser.Error("no browser")
    monkeypatch.setattr(webbrowser, "open", broken)
    assert api.open_support() == {"ok": False, "url": "https://example.com/support"}
