"""Tests of the Epic sign-in: launcher and keep-alive."""
from __future__ import annotations
import _winapi
import contextlib
import http.client
import http.server
import io
import os
import socketserver
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import urllib.response
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import pytest
from backpost import epic
from helpers_clipboard import OWN_CLIPBOARD


# --- epic keepalive ---
# The engine's Epic keep-alive (backpost/epic.py KeepAlive, keep_alive_once, refresh_due).
#
# The refresh token lives about 8 h from the last refresh; without keep-alive only
# the replay fetch refreshed it, so the sign-in died 8 h after the last fetch. The keep-alive refreshes when less than
# half of the refresh token's life is left, at engine start, on a 10 min wall-clock tick and after a resume from sleep.
# Fake clock (epic._now) and fake _eos_token: no network, no sleep. Synthetic tokens in the per-test LOCALAPPDATA.
H = 3600.0
START = 1_800_000_000.0
SECRETS = ("ACCESS-SECRET-fake-old", "REFRESH-SECRET-fake-old", "ACCESS-SECRET-fake-new", "REFRESH-SECRET-fake-new",
           "REFRESH-SECRET-fake-other", "ACCESS-SECRET-fake-other")


@pytest.fixture
def world(monkeypatch):
    """clock[0] is the wall clock; calls lists the grant types sent; answers is the queue of fake Epic answers (a
    (status, body) tuple, an exception to raise, or a callable)."""
    class W:
        clock = [START]
        calls: list = []
        answers: list = []
    w = W()
    w.clock, w.calls, w.answers = [START], [], []
    monkeypatch.setattr(epic, "_now", lambda: w.clock[0])
    monkeypatch.setattr(epic, "_rl_running", lambda: False)  # no real process probe
    monkeypatch.setattr(epic, "_post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))

    def fake_eos(params):
        w.calls.append(params.get("grant_type"))
        answer = w.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return answer()
        return answer
    monkeypatch.setattr(epic, "_eos_token", fake_eos)
    return w


def _write(refreshed_at=START, life=8 * H, access_life=2 * H, first=START - 1 * H, **extra):
    base = START if refreshed_at is None else refreshed_at
    data = {"account_id": "acc-fake", "display_name": "TestPlayer", "access_token": SECRETS[0],
            "expires_at": base + access_life, "refresh_token": SECRETS[1],
            "refresh_expires_at": base + life, "refreshed_at": refreshed_at, "first_sign_in_at": first}
    data.update(extra)
    data = {k: v for k, v in data.items() if v is not None}
    epic._save(data)
    return data


def _ok(n="new"):
    return (200, {"access_token": f"ACCESS-SECRET-fake-{n}", "expires_in": 7200,
                  "refresh_token": f"REFRESH-SECRET-fake-{n}", "refresh_expires_in": 28800})


def _waiting(monkeypatch, code="dev-fake", interval=1):
    """A code sign-in waits for the player's approval, and its next poll is due."""
    monkeypatch.setattr(epic, "_device", {"device_code": code, "interval": interval, "fault_wait": 0,
                                          "asking": False, "expires": float("inf"), "next": 0.0})


def _no_secret(text):
    for secret in SECRETS:
        assert secret not in text and secret[:12] not in text, f"a token reached the log: {text!r}"


def test_refresh_at_half_life_not_before(world, capsys):
    _write()
    world.clock[0] = START + 3.9 * H  # 4.1 h of 8 h left: more than half
    assert epic.keep_alive_once("tick") == "fresh" and world.calls == []
    world.clock[0] = START + 4.1 * H  # 3.9 h left: less than half
    world.answers.append(_ok())
    assert epic.keep_alive_once("tick") == "refreshed" and world.calls == ["refresh_token"]
    data = epic._load()
    assert data["access_token"] == "ACCESS-SECRET-fake-new" and data["refresh_token"] == "REFRESH-SECRET-fake-new"
    assert data["refresh_expires_at"] == pytest.approx(START + 4.1 * H + 8 * H)
    assert data["refreshed_at"] == pytest.approx(START + 4.1 * H)
    assert data["first_sign_in_at"] == pytest.approx(START - 1 * H)  # kept through the refresh
    out = capsys.readouterr().out
    lines = [x for x in out.splitlines() if "keep-alive refreshed" in x]
    assert len(lines) == 1, out
    assert "refresh token left 3.90 h" in lines[0] and "refresh token left 8.00 h" in lines[0], lines[0]
    assert "sign-in age 5.10 h" in lines[0], lines[0]
    _no_secret(out)
    world.clock[0] += 60  # just refreshed: nothing due
    assert epic.keep_alive_once("tick") == "fresh" and world.calls == ["refresh_token"]


def test_file_without_refresh_times_uses_the_default_life(world, capsys):
    _write(refreshed_at=None, first=None, expires_at=START + 2 * H, refresh_expires_at=START + 8 * H)
    world.clock[0] = START + 3 * H  # 5 h left > 4 h (half of DEFAULT_REFRESH_LIFE_S)
    assert epic.refresh_due(epic._load(), world.clock[0]) == (False, 8 * H)
    assert epic.keep_alive_once() == "fresh"
    world.clock[0] = START + 4.5 * H
    world.answers.append(_ok())
    assert epic.keep_alive_once() == "refreshed"
    data = epic._load()
    assert data["refreshed_at"] == pytest.approx(START + 4.5 * H) and data.get("first_sign_in_at") is None
    out = capsys.readouterr().out
    assert "sign-in age unknown" in out, out
    _no_secret(out)


def test_device_code_sign_in_sets_first_sign_in_at(world, monkeypatch):
    _waiting(monkeypatch)
    world.answers.append(_ok())
    assert epic.poll_sign_in()["status"] == "done"
    data = epic._load()
    assert data["first_sign_in_at"] == START and data["refreshed_at"] == START


def test_start_tick_and_wake_from_sleep(world, capsys):
    _write(refreshed_at=START - 5 * H)  # 3 h of 8 h left at START: due at engine start
    ka = epic.KeepAlive(wake_s=60)
    world.answers.append(_ok())
    assert ka.tick() == "refreshed" and world.calls == ["refresh_token"]
    assert "keep-alive refreshed (start)" in capsys.readouterr().out
    assert ka.next_check == pytest.approx(START + epic.KEEPALIVE_TICK_S)
    for _ in range(9):  # 9 wakes of 60 s: before the 10 min tick nothing is checked
        world.clock[0] += 60
        assert ka.tick() is None
    world.clock[0] += 60  # the 10 min tick: checked, nothing due
    assert ka.tick() == "fresh"
    world.clock[0] += 300  # a 5 min wall-clock jump between two 60 s wakes: a resume from sleep, checked at once
    assert ka.tick() == "fresh" and ka.next_check == pytest.approx(world.clock[0] + epic.KEEPALIVE_TICK_S)
    world.clock[0] += 6 * H  # a long sleep past the half-life: refreshed at the wake
    world.answers.append(_ok("other"))
    assert ka.tick() == "refreshed" and world.calls == ["refresh_token", "refresh_token"]
    out = capsys.readouterr().out
    assert "keep-alive refreshed (wake)" in out, out
    _no_secret(out)


def test_network_error_keeps_the_sign_in_and_retries(world, capsys):
    _write(refreshed_at=START - 5 * H)
    before = epic._load()
    ka = epic.KeepAlive(wake_s=60)
    world.answers += [urllib.error.URLError("timed out"), (503, {}), TimeoutError("read timed out"), _ok()]
    assert ka.tick() == "failed"
    assert epic._load() == before and not epic._load().get("needs_sign_in") and epic.signed_in()
    assert ka.next_check == pytest.approx(START + 60)
    world.clock[0] += 60
    assert ka.tick() == "failed" and ka.next_check == pytest.approx(world.clock[0] + 120)  # 5xx: kept, backoff
    assert epic._load() == before
    world.clock[0] += 60
    assert ka.tick() is None  # still backing off
    world.clock[0] += 60
    assert ka.tick() == "failed" and ka.next_check == pytest.approx(world.clock[0] + 300)
    world.clock[0] += 300
    assert ka.tick() == "refreshed" and ka.fails == 0
    assert world.calls == ["refresh_token"] * 4
    data = epic._load()
    assert data["refresh_token"] == "REFRESH-SECRET-fake-new" and not data.get("needs_sign_in")
    out = capsys.readouterr().out
    assert out.count("keep-alive refresh failed") == 3 and "sign-in kept" in out, out
    _no_secret(out)


def test_session_network_errors_never_mark_needs_sign_in(world):
    _write(refreshed_at=START - 5 * H, access_life=-1)  # access token ran out: session() must refresh
    world.answers += [(503, {}), urllib.error.URLError("offline")]
    with pytest.raises(epic.EpicError):
        epic.session()
    with pytest.raises(urllib.error.URLError):
        epic.session()
    assert not epic._load().get("needs_sign_in") and epic.signed_in()


def test_401_marks_needs_sign_in_once(world, capsys):
    _write(refreshed_at=START - 5 * H)
    ka = epic.KeepAlive(wake_s=60)
    world.answers.append((401, {"errorCode": "errors.com.epicgames.account.auth_token.invalid_refresh_token"}))
    assert ka.tick() == "rejected"
    assert epic._load().get("needs_sign_in") is True and epic.account().get("needs_sign_in") is True
    assert not epic.signed_in()
    for _ in range(3):  # later checks see needs_sign_in and make no call
        world.clock[0] += epic.KEEPALIVE_TICK_S
        assert ka.tick() == "none"
    assert world.calls == ["refresh_token"]
    out = capsys.readouterr().out
    assert out.count("refused by Epic") == 1 and "HTTP 401" in out and "sign in again in Settings" in out, out
    _no_secret(out)


def test_rotation_by_another_process_is_taken_over(world, capsys):
    _write(refreshed_at=START - 5 * H)

    def other_process_rotated():  # the other Backpost process refreshed first: our old refresh token is spent
        epic._save({"account_id": "acc-fake", "display_name": "TestPlayer", "access_token": SECRETS[5],
                    "expires_at": START + 2 * H, "refresh_token": SECRETS[4], "refresh_expires_at": START + 8 * H,
                    "refreshed_at": START, "first_sign_in_at": START - 6 * H})
        return 400, {"errorCode": "errors.com.epicgames.account.oauth.invalid_grant"}
    world.answers.append(other_process_rotated)
    assert epic.keep_alive_once("tick") == "rotated"
    data = epic._load()
    assert data["refresh_token"] == SECRETS[4] and not data.get("needs_sign_in") and epic.signed_in()
    assert world.calls == ["refresh_token"]
    world.clock[0] += 60
    assert epic.keep_alive_once("tick") == "fresh"  # the taken-over times: nothing due
    out = capsys.readouterr().out
    assert "took over a refresh" in out and "sign-in age 6.00 h" in out, out
    _no_secret(out)


def test_busy_refresh_lock_skips_and_retries(world, capsys):
    import msvcrt
    _write(refreshed_at=START - 5 * H)
    path = epic.tokens_path().with_name("epic.tokens.lock")
    holder = open(path, "a+b")  # another holder of the byte lock (a second handle: refused like another process)
    try:
        holder.seek(0)
        msvcrt.locking(holder.fileno(), msvcrt.LK_NBLCK, 1)
        ka = epic.KeepAlive(wake_s=60)
        assert ka.tick() == "busy" and world.calls == [] and ka.next_check == pytest.approx(START + 60)
        holder.seek(0)
        msvcrt.locking(holder.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        holder.close()
    world.clock[0] += 60
    world.answers.append(_ok())
    assert ka.tick() == "refreshed" and world.calls == ["refresh_token"]
    out = capsys.readouterr().out
    assert "another Backpost process is refreshing" in out, out
    _no_secret(out)


def test_signed_out_or_expired_makes_no_call(world):
    assert epic.keep_alive_once() == "none"  # no file
    _write(refreshed_at=START - 9 * H)  # the refresh token ran out 1 h ago
    assert epic.keep_alive_once() == "none" and world.calls == []


def test_thread_stops_cleanly(world):
    ka = epic.KeepAlive(wake_s=0.01).start()
    ka.stop(timeout=5)
    assert ka._thread is not None and not ka._thread.is_alive()


def test_engine_starts_it_but_not_under_playback(monkeypatch, capsys):
    from backpost import watcher
    monkeypatch.setenv("BACKPOST_PLAYBACK", "1")
    assert watcher._start_epic_keepalive() is None
    assert "epic: keep-alive not used (playback)" in capsys.readouterr().out
    monkeypatch.delenv("BACKPOST_PLAYBACK")
    started = []
    monkeypatch.setattr(epic.KeepAlive, "start", lambda self: started.append(self) or self)
    ka = watcher._start_epic_keepalive()
    assert isinstance(ka, epic.KeepAlive) and started == [ka]


# --- epic launcher ---
# The long-lived Epic sign-in through the launcher client (backpost/epic.py sign_in_with_code, _restore,
# _egs_refresh, the keep-alive's launcher step; backpost/app.py replays_browser_sign_in / replays_sign_in_code /
# replays_clipboard_code).
#
# Owner rule: a user who plays a couple of days a week, PC off for days between, signs in once a month or less. The EOS
# refresh token lives 8 h; the launcher refresh token is stored beside it and restores a dead EOS pair (launcher refresh,
# exchange code, EOS exchange). Fake HTTP (epic._post and epic._egs_http), fake clock (epic._now): no network, no sleep.
# Synthetic tokens in the per-test LOCALAPPDATA (tests/conftest.py).
D = 86400.0
CODE = "0123456789abcdef0123456789ABCDEF"
SECRET_BITS = ("EOS-ACC-", "EOS-REF-", "EGS-ACC-", "EGS-REF-", "EXCH-", CODE, CODE[:12], epic.EGS_CLIENT_SECRET,
               epic.EOS_SECRET)


class FakeEpic:
    """Answers by route ("eos:<grant>", "egs:<grant>", "exchange"): a (status, body) tuple, an exception, or a
    callable; a list is a queue (the last answer repeats). calls lists the routes in order."""

    def __init__(self):
        self.calls: list[str] = []
        self.forms: list[dict] = []
        self.routes: dict = {}
        self.n = 0

    def answer(self, route):
        self.calls.append(route)
        got = self.routes.get(route, (503, {}))
        if isinstance(got, list):
            got = got.pop(0) if len(got) > 1 else got[0]
        if isinstance(got, BaseException):
            raise got
        return got() if callable(got) else got

    def post(self, url, form, basic=True):
        assert url == epic.EOS_TOKEN_URL, url
        self.forms.append(dict(form))
        return self.answer("eos:" + form.get("grant_type", ""))

    def egs(self, method, url, form, auth):
        if url == epic.EGS_EXCHANGE_URL:
            assert method == "GET" and form is None and auth.startswith("bearer "), (method, form)
            return self.answer("exchange")
        assert url == epic.EGS_TOKEN_URL and method == "POST" and auth.startswith("Basic "), (method, url)
        assert form.get("token_type") == "eg1", form
        self.forms.append(dict(form))
        return self.answer("egs:" + form.get("grant_type", ""))

    # synthetic answers
    def eos_ok(self):
        self.n += 1
        return (200, {"access_token": f"EOS-ACC-{self.n}", "expires_in": 7200, "refresh_token": f"EOS-REF-{self.n}",
                      "refresh_expires_in": 28800, "account_id": "acc-fake"})

    def egs_ok(self, life=2592000):
        self.n += 1
        return (200, {"access_token": f"EGS-ACC-{self.n}", "expires_in": 7200, "refresh_token": f"EGS-REF-{self.n}",
                      "refresh_expires": life, "refresh_expires_at": "2027-01-01T00:00:00.000Z",
                      "account_id": "acc-fake", "displayName": "TestPlayer"})

    def exchange_ok(self):
        self.n += 1
        return (200, {"code": f"EXCH-{self.n}", "expiresInSeconds": 300})


@pytest.fixture
def fake(monkeypatch):
    f = FakeEpic()
    clock = [START]
    f.clock = clock
    monkeypatch.setattr(epic, "_now", lambda: clock[0])
    f.rl = [False]
    monkeypatch.setattr(epic, "_rl_running", lambda: f.rl[0])  # no real process probe
    monkeypatch.setattr(epic, "_post", f.post)
    monkeypatch.setattr(epic, "_egs_http", f.egs)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    f.routes = {"eos:refresh_token": lambda: f.eos_ok(), "eos:exchange_code": lambda: f.eos_ok(),
                "egs:refresh_token": lambda: f.egs_ok(), "egs:authorization_code": lambda: f.egs_ok(),
                "exchange": lambda: f.exchange_ok()}
    return f


def _write_epic_launcher(eos_left=8 * H, access_left=2 * H, egs_left=20 * D, egs_access_left=-H, egs=True, **extra):
    data = {"account_id": "acc-fake", "display_name": "TestPlayer", "access_token": "EOS-ACC-old",
            "expires_at": START + access_left, "refresh_token": "EOS-REF-old", "refresh_expires_at": START + eos_left,
            "refreshed_at": START + eos_left - 8 * H, "first_sign_in_at": START - 10 * D}
    if egs:
        data.update({"egs_access_token": "EGS-ACC-old", "egs_expires_at": START + egs_access_left,
                     "egs_refresh_token": "EGS-REF-old", "egs_refresh_expires_at": START + egs_left,
                     "egs_refreshed_at": START + egs_left - 30 * D, "egs_refresh_life_s": 30 * D})
    data.update(extra)
    epic._save(data)
    return data


def _clean(text):
    for bit in SECRET_BITS:
        assert bit not in text, f"{bit!r} reached the log: {text!r}"


# ---------------------------------------------------------------- the code parser
@pytest.mark.parametrize("text, want", [
    (CODE, CODE),
    (f"  {CODE}\n", CODE),
    (f'"{CODE}"', CODE),
    (json.dumps({"warning": "Do not share this code with any 3rd party service.", "redirectUrl":
                 "https://localhost/launcher/authorized?code=" + CODE, "authorizationCode": CODE, "exchangeCode": None,
                 "sid": None}), CODE),
    ('{"redirectUrl":"x", "authorizationCode" : "' + CODE + '"}', CODE),
    ("", None), ("hello", None), (CODE[:31], None), (CODE + "0", None), ("g" * 32, None), (None, None), (123, None),
    ('{"authorizationCode": null}', None), ("x" * 5000, None),
])
def test_parse_auth_code(text, want):
    assert epic.parse_auth_code(text) == want


def test_login_url_is_epics_own_page():
    import hashlib
    import urllib.parse
    # Pin EGS_CLIENT_ID by its sha256 (spaced so this public test holds neither the id nor a 64-hex literal).
    assert hashlib.sha256(epic.EGS_CLIENT_ID.encode("utf-8")).digest() == bytes.fromhex(
        "a941dc89 d581c129 5337be51 a66832dd c290c91a 06268fa2 3d7c500a ba162532"
    )
    client_id = urllib.parse.quote(epic.EGS_CLIENT_ID, safe="")
    assert epic.EGS_LOGIN_URL == ("https://www.epicgames.com/id/login?redirectUrl=https%3A%2F%2Fwww.epicgames.com%2Fid"
                                  f"%2Fapi%2Fredirect%3FclientId%3D{client_id}%26responseType%3Dcode")


# ---------------------------------------------------------------- the browser sign-in
def test_browser_sign_in_runs_the_whole_chain(fake, capsys):
    page = json.dumps({"redirectUrl": "https://localhost/launcher/authorized?code=" + CODE,
                       "authorizationCode": CODE, "sid": None})
    got = epic.sign_in_with_code(page)
    assert got == {"status": "done", "display_name": "TestPlayer"}, got
    assert fake.calls == ["egs:authorization_code", "exchange", "eos:exchange_code"]
    assert fake.forms[0]["code"] == CODE and fake.forms[1]["exchange_code"] == "EXCH-2"
    data = epic._load()
    assert data["egs_refresh_token"] == "EGS-REF-1" and data["access_token"] == "EOS-ACC-3"
    assert data["egs_refresh_expires_at"] == START + 2592000 and data["egs_refresh_life_s"] == 2592000
    assert data["first_sign_in_at"] == START and data["account_id"] == "acc-fake"
    assert epic.signed_in() and epic.account() == {"account_id": "acc-fake", "display_name": "TestPlayer"}
    out = capsys.readouterr().out
    assert "signed in through the browser" in out and "2592000 s" in out, out
    _clean(out)


def test_browser_sign_in_errors(fake, capsys):
    assert epic.sign_in_with_code("not a code")["fallback"] is False and fake.calls == []
    fake.routes["egs:authorization_code"] = (400, {"errorCode": "errors.com.epicgames.account.oauth.authorization_code_not_found"})
    got = epic.sign_in_with_code(CODE)
    assert got["status"] == "error" and got["fallback"] is True and "did not accept" in got["message"]
    fake.routes["egs:authorization_code"] = urllib.error.URLError("offline")
    got = epic.sign_in_with_code(CODE)
    assert got["status"] == "error" and got["fallback"] is True and "Couldn't reach Epic" in got["message"]
    fake.routes["egs:authorization_code"] = lambda: fake.egs_ok()
    fake.routes["exchange"] = (403, {"errorCode": "errors.com.epicgames.common.missing_permission"})
    got = epic.sign_in_with_code(CODE)
    assert got["status"] == "error" and got["fallback"] is True
    assert epic._load() is None  # nothing half-stored
    _clean(capsys.readouterr().out)


# ---------------------------------------------------------------- the chain
def test_dead_eos_live_launcher_is_signed_in_and_restored_with_no_user_action(fake, capsys):
    _write_epic_launcher(eos_left=-3 * D, access_left=-3 * D)  # PC off for days: the EOS pair ran out, the launcher token holds
    assert epic.signed_in() is True and "needs_sign_in" not in epic.account()

    def exchange_after_rotation_stored():
        assert epic._load()["egs_refresh_token"] == "EGS-REF-1", "the rotated launcher token is stored before the next call"
        return fake.exchange_ok()
    fake.routes["exchange"] = exchange_after_rotation_stored
    got = epic.session()
    assert got == {"account_id": "acc-fake", "access_token": "EOS-ACC-3", "display_name": "TestPlayer"}, got
    assert fake.calls == ["egs:refresh_token", "exchange", "eos:exchange_code"]
    data = epic._load()
    assert data["egs_refresh_token"] == "EGS-REF-1" and data["refresh_token"] == "EOS-REF-3"
    assert not data.get("eos_refresh_dead") and not data.get("needs_sign_in")
    assert data["first_sign_in_at"] == START - 10 * D
    out = capsys.readouterr().out
    assert "launcher token refreshed (fetch)" in out and "lives 2592000 s (720.00 h)" in out, out
    assert "sign-in restored through the launcher token" in out and "sign-in age 240.00 h" in out, out
    _clean(out)
    assert epic.session()["access_token"] == "EOS-ACC-3" and len(fake.calls) == 3  # valid now: no call


def test_live_launcher_access_token_skips_the_launcher_refresh(fake):
    _write_epic_launcher(eos_left=-H, access_left=-H, egs_access_left=H)
    assert epic.session()["access_token"] == "EOS-ACC-2"
    assert fake.calls == ["exchange", "eos:exchange_code"]


def test_refused_launcher_access_token_at_the_exchange_is_refreshed_once(fake):
    _write_epic_launcher(eos_left=-H, access_left=-H, egs_access_left=H)
    fake.routes["exchange"] = [(401, {"errorCode": "errors.com.epicgames.common.authentication.token_verification_failed"}),
                               lambda: fake.exchange_ok()]
    assert epic.session()["access_token"] == "EOS-ACC-3"
    assert fake.calls == ["exchange", "egs:refresh_token", "exchange", "eos:exchange_code"]


def test_rejected_eos_refresh_falls_through_to_the_launcher(fake):
    _write_epic_launcher(access_left=-60)  # the EOS refresh token looks alive but Epic rejects it
    fake.routes["eos:refresh_token"] = (400, {"errorCode": "errors.com.epicgames.oauth.invalid_grant"})
    assert epic.session()["access_token"] == "EOS-ACC-3"
    assert fake.calls == ["eos:refresh_token", "egs:refresh_token", "exchange", "eos:exchange_code"]
    assert not epic._load().get("needs_sign_in")


def test_launcher_rejected_needs_sign_in_once(fake, capsys):
    _write_epic_launcher(eos_left=-D, access_left=-D)
    fake.routes["egs:refresh_token"] = (400, {"errorCode": "errors.com.epicgames.account.auth_token.invalid_refresh_token"})
    assert epic.session() is None
    assert epic._load()["needs_sign_in"] is True and not epic.signed_in()
    assert epic.account() == {"account_id": "acc-fake", "display_name": "TestPlayer", "needs_sign_in": True}
    assert epic.session() is None and epic.keep_alive_once("tick") == "none"
    assert fake.calls == ["egs:refresh_token"]
    out = capsys.readouterr().out
    assert out.count("launcher token refused by Epic") == 1 and "sign in again in Settings" in out, out
    _clean(out)


def test_expired_launcher_token_needs_sign_in_only_when_epic_refuses(fake):
    """Past its stated expiry by the wall clock, the launcher token is tried once; Epic's refusal (not the
    clock) saves needs_sign_in, and then no more calls are made."""
    _write_epic_launcher(eos_left=-D, access_left=-D, egs_left=-H)
    assert not epic.signed_in() and epic.account().get("needs_sign_in") is True  # shown, not saved
    assert not epic._load().get("needs_sign_in")
    fake.routes["egs:refresh_token"] = (400, {"errorCode": "errors.com.epicgames.account.auth_token.invalid_refresh_token"})
    assert epic.session() is None and fake.calls == ["egs:refresh_token"]
    assert epic._load()["needs_sign_in"] is True
    assert epic.session() is None and fake.calls == ["egs:refresh_token"]


def test_a_clock_set_ahead_does_not_sign_the_user_out(fake):
    """The clock jumps 60 days ahead: every stored expiry has passed by the wall clock, Epic still accepts the
    tokens. The sign-in is restored and needs_sign_in is never saved."""
    _write_epic_launcher()
    fake.clock[0] = START + 60 * D
    assert epic.session()["access_token"] == "EOS-ACC-3"
    assert fake.calls == ["egs:refresh_token", "exchange", "eos:exchange_code"]
    assert not epic._load().get("needs_sign_in") and epic.signed_in()


@pytest.mark.parametrize("egs", [True, False], ids=["launcher", "eos-only"])
def test_a_clock_set_ahead_with_no_network_keeps_the_sign_in(fake, egs):
    _write_epic_launcher(egs=egs)
    fake.clock[0] = START + 60 * D
    fake.routes["egs:refresh_token" if egs else "eos:refresh_token"] = urllib.error.URLError("offline")
    with pytest.raises((epic.EpicError, OSError)):
        epic.session()
    assert not epic._load().get("needs_sign_in")
    fake.clock[0] = START  # the clock is set right again: still signed in
    assert epic.signed_in() and "needs_sign_in" not in epic.account()


def test_restore_waits_while_rocket_league_runs(fake, capsys):
    """No new Epic session (the launcher chain) while Rocket League runs or that is unknown."""
    _write_epic_launcher(eos_left=-3 * D, access_left=-3 * D)
    fake.rl[0] = True
    with pytest.raises(epic.EpicError):
        epic.session()
    assert epic.keep_alive_once("tick") == "failed"
    assert fake.calls == [] and not epic._load().get("needs_sign_in") and epic.signed_in()
    assert epic.RL_RUNNING_CODE in capsys.readouterr().out
    fake.rl[0] = False
    assert epic.session()["access_token"] == "EOS-ACC-3"


def test_launcher_rotation_by_another_process_is_taken_over(fake):
    _write_epic_launcher(eos_left=-D, access_left=-D)

    def other_rotated():
        data = epic._load()
        data.update({"egs_refresh_token": "EGS-REF-other", "egs_access_token": "EGS-ACC-other",
                     "egs_expires_at": START + 2 * H})
        epic._save(data)
        return 400, {"errorCode": "errors.com.epicgames.account.auth_token.invalid_refresh_token"}
    fake.routes["egs:refresh_token"] = other_rotated
    assert epic.session()["access_token"] == "EOS-ACC-2"
    assert fake.calls == ["egs:refresh_token", "exchange", "eos:exchange_code"]
    data = epic._load()
    assert data["egs_refresh_token"] == "EGS-REF-other" and not data.get("needs_sign_in")


@pytest.mark.parametrize("route, answer", [
    ("egs:refresh_token", urllib.error.URLError("offline")),
    ("egs:refresh_token", TimeoutError("timed out")),
    ("egs:refresh_token", (502, {})),
    ("exchange", (503, {})),
    ("eos:exchange_code", urllib.error.URLError("offline")),
])
def test_network_errors_keep_everything(fake, route, answer, capsys):
    before = _write_epic_launcher(eos_left=-D, access_left=-D)
    fake.routes[route] = answer
    with pytest.raises((epic.EpicError, OSError)):
        epic.session()
    data = epic._load()
    assert not data.get("needs_sign_in") and epic.signed_in() and "needs_sign_in" not in epic.account()
    if route == "egs:refresh_token":
        assert data == before
    assert epic.keep_alive_once("tick") == "failed" and epic.signed_in()
    _clean(capsys.readouterr().out)


def test_old_file_without_launcher_keys(fake):
    _write_epic_launcher(egs=False, access_left=-60)  # a file from before the launcher keys: EOS only
    assert epic.session()["access_token"] == "EOS-ACC-1" and fake.calls == ["eos:refresh_token"]
    assert not any(k.startswith("egs_") for k in epic._load())
    _write_epic_launcher(egs=False, eos_left=-H, access_left=-H)
    fake.routes["eos:refresh_token"] = (400, {"errorCode": "errors.com.epicgames.oauth.invalid_grant"})
    assert not epic.signed_in() and epic.session() is None  # past the clock's expiry, Epic is asked once
    assert fake.calls == ["eos:refresh_token", "eos:refresh_token"] and epic._load()["needs_sign_in"] is True
    _write_epic_launcher(egs=False, access_left=-60)
    fake.routes["eos:refresh_token"] = (401, {})
    assert epic.session() is None and epic._load()["needs_sign_in"] is True  # no launcher: as before


# ---------------------------------------------------------------- the keep-alive
def test_keepalive_start_restores_a_dead_eos_pair(fake, capsys):
    _write_epic_launcher(eos_left=-4 * D, access_left=-4 * D)
    ka = epic.KeepAlive(wake_s=60)
    assert ka.tick() == "refreshed"
    assert fake.calls == ["egs:refresh_token", "exchange", "eos:exchange_code"]
    out = capsys.readouterr().out
    assert "launcher token refreshed (start)" in out and "sign-in restored through the launcher token (start)" in out
    _clean(out)


def test_keepalive_refreshes_the_launcher_token_at_half_life(fake, capsys):
    _write_epic_launcher(egs_left=16 * D)  # 16 of 30 days left: not due
    assert epic.keep_alive_once() == "fresh" and fake.calls == []
    fake.clock[0] = START + 2 * D - 4.1 * H  # EOS 4.1 h left (not due); launcher 14 days left (due)
    _write_epic_launcher(eos_left=2 * D, egs_left=16 * D)
    assert epic.keep_alive_once() == "refreshed" and fake.calls == ["egs:refresh_token"]
    data = epic._load()
    assert data["egs_refresh_token"] == "EGS-REF-1" and data["refresh_token"] == "EOS-REF-old"
    out = capsys.readouterr().out
    assert "launcher token refreshed (tick)" in out and "lives 2592000 s" in out and "sign-in age" in out, out
    _clean(out)


# ---------------------------------------------------------------- the saved file
# The app and the engine both read and save epic.tokens. Epic rotates the launcher refresh token on every refresh, so a
# save that is lost after a refresh means a new sign-in.
def test_a_save_refused_for_a_moment_still_stores_the_rotated_token(fake, monkeypatch):
    """The first replace is refused, as while the other Backpost process has the file open for its read."""
    _write_epic_launcher(eos_left=-3 * D, access_left=-3 * D)
    real_replace, refused = os.replace, []

    def replace(src, dst):
        if Path(dst) == epic.tokens_path() and not refused:
            refused.append(Path(src).name)
            raise PermissionError(13, "the file is open in another process")
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    assert epic.session()["access_token"] == "EOS-ACC-3"
    assert refused and epic._load()["egs_refresh_token"] == "EGS-REF-1"
    assert not list(epic.tokens_path().parent.glob("*.tmp"))


def test_two_saves_at_once_do_not_share_a_temp_file(monkeypatch):
    """The other process saves between this save's write and its replace (a second thread stands in for it)."""
    before = _write_epic_launcher()
    real_replace, temps = os.replace, []

    def replace(src, dst):
        temps.append(Path(src).name)
        if len(temps) == 1:
            with ThreadPoolExecutor(1) as other:
                other.submit(epic._save, dict(before, egs_refresh_token="EGS-REF-other")).result()
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    epic._save(dict(before, egs_refresh_token="EGS-REF-mine"))
    assert len(temps) == 2 and temps[0] != temps[1], temps
    assert epic._load()["egs_refresh_token"] == "EGS-REF-mine"
    assert not list(epic.tokens_path().parent.glob("*.tmp"))


def test_a_save_removes_the_temps_of_saves_killed_before_their_replace():
    """A save killed between its write and its replace leaves its temp (and an older version left its one shared
    name); the next save removes them, and keeps a fresh temp: another process's save in progress."""
    before = _write_epic_launcher()
    folder = epic.tokens_path().parent
    killed = [folder / "epic.tokens.111.222.tmp", folder / "epic.tokens.tmp"]
    in_progress = folder / "epic.tokens.333.444.tmp"
    for temp in (*killed, in_progress):
        temp.write_bytes(b"x")
    an_hour_ago = time.time() - 3600
    for temp in killed:
        os.utime(temp, (an_hour_ago, an_hour_ago))
    epic._save(dict(before, egs_refresh_token="EGS-REF-2"))
    assert [temp.exists() for temp in (*killed, in_progress)] == [False, False, True]
    assert epic._load()["egs_refresh_token"] == "EGS-REF-2"


# ---------------------------------------------------------------- a sign-out while Epic answers
# PRIVACY.md: a sign-out deletes epic.tokens. The app signs out while the engine waits for Epic, so each answer below
# acts for the app before it gives Epic's words to the engine.
REFUSED = (400, {"errorCode": "errors.com.epicgames.oauth.invalid_grant"})
LAUNCHER_DUE = {"eos_left": -D, "access_left": -D}
late_answers = pytest.mark.parametrize("route, answer, state", [
    pytest.param("eos:refresh_token", FakeEpic.eos_ok, {"eos_left": 3 * H, "egs_left": 14 * D}, id="both-tokens-due"),
    pytest.param("eos:refresh_token", lambda f: REFUSED, {"eos_left": 3 * H}, id="game-token-refused"),
    pytest.param("eos:refresh_token", lambda f: REFUSED, {"eos_left": 3 * H, "egs": False}, id="no-launcher-refused"),
    pytest.param("egs:refresh_token", FakeEpic.egs_ok, LAUNCHER_DUE, id="launcher-token"),
    pytest.param("egs:refresh_token", lambda f: REFUSED, LAUNCHER_DUE, id="launcher-token-refused"),
    pytest.param("egs:refresh_token", FakeEpic.egs_ok, {"egs_left": 14 * D}, id="launcher-token-half-life"),
    pytest.param("exchange", FakeEpic.exchange_ok, LAUNCHER_DUE, id="exchange-code"),
    pytest.param("exchange", lambda f: REFUSED, {**LAUNCHER_DUE, "egs_access_left": 2 * H}, id="exchange-code-refused"),
    pytest.param("eos:exchange_code", FakeEpic.eos_ok, LAUNCHER_DUE, id="exchange"),
])


@late_answers
def test_an_answer_after_a_sign_out_saves_nothing(fake, route, answer, state, capsys):
    _write_epic_launcher(**state)

    def late():
        epic.sign_out()
        return answer(fake)
    fake.routes[route] = late
    assert epic.keep_alive_once() == "none"
    assert fake.calls[-1] == route, "Epic is asked again for a signed-out account"
    assert not epic.tokens_path().exists() and not epic.signed_in()
    _clean(capsys.readouterr().out)


@late_answers
def test_an_answer_for_the_old_account_keeps_the_newer_one(fake, route, answer, state):
    newer = dict(_write_epic_launcher(), account_id="acc-newer", refresh_token="EOS-REF-newer",
                 egs_refresh_token="EGS-REF-newer")
    _write_epic_launcher(**state)

    def late():
        epic.sign_out()
        epic._save(newer)
        return answer(fake)
    fake.routes[route] = late
    assert epic.keep_alive_once() == "rotated"
    assert fake.calls[-1] == route and epic._load() == newer


@pytest.mark.parametrize("newer", [None, "EOS-REF-newer"], ids=["signed-out", "switched"])
@pytest.mark.parametrize("failure", [(503, {}), TimeoutError("timed out")], ids=["503", "timeout"])
def test_no_launcher_refresh_follows_a_failed_answer_for_a_sign_in_that_is_gone(fake, failure, newer):
    _write_epic_launcher(eos_left=3 * H, egs_left=14 * D)

    def late():
        epic.sign_out()
        if newer:
            _write_epic_launcher(refresh_token=newer, egs_refresh_token="EGS-REF-newer")
        if isinstance(failure, Exception):
            raise failure
        return failure
    fake.routes["eos:refresh_token"] = late
    epic.keep_alive_once()
    assert fake.calls == ["eos:refresh_token"] and (epic._load() or {}).get("refresh_token") == newer


@pytest.mark.parametrize("access_left", [2 * H, -H], ids=["exchange-next", "launcher-refresh-next"])
def test_no_call_follows_a_sign_out_during_the_check_for_the_game(fake, monkeypatch, access_left):
    _write_epic_launcher(**LAUNCHER_DUE, egs_access_left=access_left)
    monkeypatch.setattr(epic, "_rl_running", lambda: bool(epic.sign_out()))  # None: the game does not run
    assert epic.keep_alive_once() == "none"
    assert fake.calls == [] and not epic.tokens_path().exists()


@pytest.mark.parametrize("route, state", [
    pytest.param("eos:refresh_token", {"access_left": -60}, id="refresh"),
    pytest.param("eos:refresh_token", {"eos_left": -H, "access_left": -H, "egs": False}, id="past-expiry"),
    pytest.param("egs:refresh_token", LAUNCHER_DUE, id="restore"),
])
def test_a_fetch_gets_no_session_after_a_sign_out(fake, route, state):
    _write_epic_launcher(**state)

    def late():
        epic.sign_out()
        return fake.eos_ok() if route.startswith("eos") else fake.egs_ok()
    fake.routes[route] = late
    assert epic.session() is None and not epic.tokens_path().exists()


def test_a_cancelled_device_code_does_not_replace_the_newer_account(world, monkeypatch):
    _waiting(monkeypatch)
    saved = []

    def late():
        epic.cancel_sign_in()
        saved.append(_write(account_id="acc-newer"))
        return _ok()
    world.answers.append(late)
    assert epic.poll_sign_in() == {"status": "pending"}
    assert epic._load() == saved[0]


@pytest.mark.parametrize("fault", [ConnectionResetError("closed"), TimeoutError("timed out"),
                                   urllib.error.URLError("no route"), http.client.IncompleteRead(b""),
                                   (503, {}), (429, {}), (400, {"error": "slow_down"})],
                         ids=["reset", "timeout", "offline", "cut", "503", "429", "slow_down"])
def test_a_code_sign_in_goes_on_after_a_failed_answer(world, monkeypatch, capsys, fault):
    """The player's approval waits at Epic until the code expires, so one bad answer must not end the wait."""
    _waiting(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(epic, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    world.answers += [fault, _ok()]
    assert epic.poll_sign_in() == {"status": "pending"}
    now[0] += 5.9  # the next poll is due 6 s after the failed answer: the interval of 1 s plus 5 s
    assert epic.poll_sign_in() == {"status": "pending"} and len(world.calls) == 1
    now[0] += 0.2
    assert epic.poll_sign_in()["status"] == "done" and len(world.calls) == 2
    assert epic._load()["refresh_token"] == "REFRESH-SECRET-fake-new"
    _no_secret(capsys.readouterr().out)


def test_the_waits_of_a_long_fault_stay_short_and_the_code_still_expires(world, monkeypatch):
    _waiting(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(epic, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    epic._device["expires"] = 1600.0
    world.answers += [ConnectionResetError("closed")] * 100
    asked = []
    while (got := epic.poll_sign_in()) == {"status": "pending"}:
        if len(world.calls) > len(asked):
            asked.append(now[0])
        now[0] += 1
    assert got == {"status": "expired"} and now[0] == 1600.0
    assert max(b - a for a, b in zip(asked, asked[1:])) == 30
    assert epic.poll_sign_in() == {"status": "none"}


def test_each_slow_down_of_epic_adds_five_seconds(world, monkeypatch):
    """RFC 8628 3.5 states no upper limit, unlike the waits after a fault."""
    _waiting(monkeypatch, interval=28)
    monkeypatch.setattr(epic, "time", SimpleNamespace(monotonic=lambda: epic._device["next"], time=time.time))
    waits = []
    for answer in ((400, {"error": "slow_down"}), (400, {"error": "slow_down"}), (503, {})):
        world.answers.append(answer)
        assert epic.poll_sign_in() == {"status": "pending"}
        waits.append(epic._device["interval"])
    assert waits == [33, 38, 38]


def test_the_wait_after_a_fault_ends_when_epic_answers_again(world, monkeypatch):
    """An approval must not wait for the slow step of a fault that is over; the step of a slow_down stays."""
    _waiting(monkeypatch, interval=5)
    now, waits = [1000.0], []
    monkeypatch.setattr(epic, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    pending = (400, {"error": "authorization_pending"})
    for answer in (TimeoutError("timed out"), (503, {}), pending, (503, {}), (400, {"error": "slow_down"}), pending):
        world.answers.append(answer)
        assert epic.poll_sign_in() == {"status": "pending"}
        waits.append(epic._device["next"] - now[0])
        now[0] = epic._device["next"]
    assert waits == [10, 15, 5, 10, 15, 10]


@pytest.mark.parametrize("answer, want", [
    ((400, {"errorCode": "errors.com.epicgames.account.oauth.expired_device_code"}), "expired"),
    ((400, {"error": "access_denied"}), "error"),
], ids=["expired", "denied"])
def test_a_final_refusal_ends_the_code_sign_in(world, monkeypatch, answer, want):
    _waiting(monkeypatch)
    world.answers.append(answer)
    assert epic.poll_sign_in()["status"] == want
    assert epic.poll_sign_in() == {"status": "none"} and len(world.calls) == 1


@pytest.mark.parametrize("old_answer", [(400, {"error": "expired_token"}), (400, {"error": "access_denied"}),
                                        (400, {"error": "slow_down"}), _ok("old"), TimeoutError("timed out")],
                         ids=["expired", "denied", "slow_down", "done", "timeout"])
def test_an_old_answer_does_not_end_or_slow_a_newer_code_sign_in(world, monkeypatch, old_answer):
    _waiting(monkeypatch, "dev-old")

    def late():
        _waiting(monkeypatch, "dev-new")
        if isinstance(old_answer, BaseException):
            raise old_answer
        return old_answer
    world.answers += [late, _ok()]
    assert epic.poll_sign_in() == {"status": "pending"}
    assert (epic._device["device_code"], epic._device["interval"], epic._device["next"]) == ("dev-new", 1, 0.0)
    assert not epic.tokens_path().exists()
    assert epic.poll_sign_in()["status"] == "done"
    assert epic._load()["refresh_token"] == "REFRESH-SECRET-fake-new"


def test_one_code_is_asked_once_at_a_time(world, monkeypatch):
    """Two answers for one approval: the second would be a refusal and would end a sign-in that just worked."""
    _waiting(monkeypatch, interval=0)
    during = []

    def slow():
        during.append(epic.poll_sign_in())
        return _ok()
    world.answers.append(slow)
    assert epic.poll_sign_in()["status"] == "done"
    assert during == [{"status": "pending"}] and len(world.calls) == 1


EPIC_PAGE = "https://www.epicgames.com/activate?userCode=ABCD1234"


def _device_answer(code="dev-new", page=EPIC_PAGE):
    return (200, {"device_code": code, "user_code": "ABCD1234", "verification_uri_complete": page,
                  "expires_in": 600, "interval": 10})


@pytest.mark.parametrize("newer", ["cancel", "start"])
def test_a_start_that_answers_late_does_not_replace_what_came_after_it(monkeypatch, newer):
    answers = []
    monkeypatch.setattr(epic, "_post", lambda *a, **k: answers.pop(0)())

    def late():
        if newer == "cancel":
            epic.cancel_sign_in()
        else:
            answers.append(lambda: _device_answer("dev-newer"))
            assert epic.start_sign_in()["user_code"] == "ABCD1234"
        return _device_answer("dev-older")
    answers.append(late)
    monkeypatch.setattr(epic, "_device", None)
    with pytest.raises(epic.EpicError):
        epic.start_sign_in()
    assert (epic._device or {}).get("device_code") == (None if newer == "cancel" else "dev-newer")


@pytest.mark.parametrize("newer", ["cancel", "code-sign-in", "code-sign-in-while-a-refresh-waits"])
@pytest.mark.parametrize("route", ["egs:authorization_code", "exchange", "eos:exchange_code"])
def test_a_pasted_code_that_answers_late_saves_nothing(fake, monkeypatch, route, newer):
    """The page stops the wait for a paste before the engine does. The player can then cancel or start again."""
    before, answer = _write_epic_launcher(), fake.routes[route]
    monkeypatch.setattr(epic, "_device", None)
    waits = []

    def late():
        app = threading.Thread(target=epic.cancel_sign_in, daemon=True)
        with epic._lock if newer.endswith("waits") else contextlib.nullcontext():
            app.start()
            app.join(5)
            waits.append(app.is_alive())
        if newer != "cancel":
            _waiting(monkeypatch, "dev-new")
        return answer()
    fake.routes[route] = late
    assert epic.sign_in_with_code(CODE)["status"] == "error"
    assert waits == [False], "the cancel waits for the answer of Epic"
    assert epic._load() == before and fake.calls[-1] == route
    assert (epic._device or {}).get("device_code") == (None if newer == "cancel" else "dev-new")


def _sign_in(fake, monkeypatch, route):
    """The last step of a new sign-in, whose answer is an approval; the file holds another account before it."""
    fake.routes["eos:device_code"] = fake.eos_ok
    monkeypatch.setattr(epic, "_device", None)
    if route == "code":
        _waiting(monkeypatch)
    return (lambda: epic.sign_in_with_code(CODE)) if route == "paste" else epic.poll_sign_in


@pytest.mark.parametrize("newer", [False, True], ids=["cancel", "newer-sign-in"])
@pytest.mark.parametrize("route", ["paste", "code"])
def test_no_save_follows_a_cancel_during_the_wait_for_the_save_lock(fake, monkeypatch, route, newer):
    before, run, waits = _write_epic_launcher(), _sign_in(fake, monkeypatch, route), []
    other = epic._file_lock(epic.SAVE_BYTE)

    def wait(_seconds):
        app = threading.Thread(target=epic.cancel_sign_in, daemon=True)
        app.start()
        app.join(5)
        waits.append(app.is_alive())
        if newer:
            _waiting(monkeypatch, "dev-new")
        other.__exit__(None, None, None)
    monkeypatch.setattr(epic.time, "sleep", wait)
    assert other.__enter__()
    assert run()["status"] == ("error" if route == "paste" else "pending")
    assert waits == [False], "the cancel waits for the save lock"
    assert epic._load() == before
    assert (epic._device or {}).get("device_code") == ("dev-new" if newer else None)


@pytest.mark.parametrize("route", ["paste", "code"])
def test_a_cancel_during_the_save_returns_after_it(fake, monkeypatch, route):
    """The page reads the account once the cancel returns: a save after that would sign the player in unseen."""
    _write_epic_launcher()
    run, real_replace, waits = _sign_in(fake, monkeypatch, route), os.replace, []
    app = threading.Thread(target=epic.cancel_sign_in, daemon=True)

    def replace(src, dst):
        app.start()
        app.join(0.2)
        waits.append(app.is_alive())
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    assert run()["status"] == "done" and waits == [True]
    app.join(5)
    assert not app.is_alive() and epic._load()["refresh_token"].startswith("EOS-REF-") and epic._device is None
    assert epic._load()["refresh_token"] != "EOS-REF-old"


@pytest.mark.parametrize("route", ["paste", "code"])
def test_an_old_approval_does_not_wait_for_the_save_lock(fake, monkeypatch, route):
    before, run, waits = _write_epic_launcher(), _sign_in(fake, monkeypatch, route), []

    def late():
        epic.cancel_sign_in()
        return fake.eos_ok()
    fake.routes["eos:exchange_code" if route == "paste" else "eos:device_code"] = late
    monkeypatch.setattr(epic.time, "sleep", waits.append)
    monkeypatch.setattr(epic, "SAVE_LOCK_WAIT_S", 0.2)
    with epic._file_lock(epic.SAVE_BYTE) as held:
        assert held
        got = run()
    assert waits == [] and epic._load() == before
    if route == "code":
        assert got == {"status": "pending"}
    else:
        assert (got["status"], got["fallback"]) == ("error", False) and got["message"]
        _clean(got["message"])


def test_a_code_sign_in_cancelled_during_a_wait_that_fails_is_pending(fake, monkeypatch):
    before, run = _write_epic_launcher(), _sign_in(fake, monkeypatch, "code")
    monkeypatch.setattr(epic, "SAVE_LOCK_WAIT_S", 0.1)
    monkeypatch.setattr(epic.time, "sleep", lambda s: epic.cancel_sign_in())
    with epic._file_lock(epic.SAVE_BYTE) as held:
        assert held
        assert run() == {"status": "pending"}
    assert epic._load() == before


@pytest.mark.parametrize("fault", [ValueError("bad"), epic.EpicError("refused"), "save-lock", "disk"], ids=str)
@pytest.mark.parametrize("newer", [False, True], ids=["alone", "newer-sign-in"])
def test_a_fault_that_ends_a_code_sign_in_forgets_its_page(fake, monkeypatch, fault, newer):
    before = _write_epic_launcher()
    _waiting(monkeypatch)
    epic._device["page"] = EPIC_PAGE
    monkeypatch.setattr(epic, "SAVE_LOCK_WAIT_S", 0)

    def answer():
        if newer:
            _waiting(monkeypatch, "dev-new")
            epic._device["page"] = EPIC_PAGE + "&new"
        if isinstance(fault, Exception):
            raise fault
        return fake.eos_ok()
    fake.routes["eos:device_code"] = answer

    def full(src, dst):
        raise OSError("disk full")
    with contextlib.ExitStack() as faults:
        if fault == "save-lock":
            assert faults.enter_context(epic._file_lock(epic.SAVE_BYTE))
        elif fault == "disk":
            faults.enter_context(monkeypatch.context()).setattr(os, "replace", full)
        if newer:
            assert epic.poll_sign_in() == {"status": "pending"}
        else:
            with pytest.raises((ValueError, OSError, epic.EpicError)):
                epic.poll_sign_in()
    assert epic.device_page() == (EPIC_PAGE + "&new" if newer else "") and epic._load() == before


# ---------------------------------------------------------------- only a page of Epic, and only Epic's own host
@pytest.mark.parametrize("url, want", [
    (epic.EGS_LOGIN_URL, True), (EPIC_PAGE, True), ("https://epicgames.com", True),
    ("https://www.epicgames.com:443/id", True), ("HTTPS://WWW.EPICGAMES.COM/id", True),
    ("http://www.epicgames.com/id", False), ("https://epicgames.com.example.com/", False),
    ("https://notepicgames.com/", False), ("https://www.epicgames.com@example.com/", False),
    ("https://example.com/https://www.epicgames.com/", False), ("https://example.com\\.epicgames.com/", False),
    ("https://example.com#.epicgames.com/", False), ("https://www.epicgames.com:8443/", False),
    ("https://www.epicgames.com/id\nhttps://example.com", False), ("https://www.epicgames.com/\n", False),
    ("https://www.ep\u0131cgames.com/id", False), ("file:///C:/Windows", False), ("", False), (None, False),
])
def test_is_epic_page(url, want):
    assert epic.is_epic_page(url) is want


def test_a_code_sign_in_to_a_page_that_is_not_epics_does_not_start(monkeypatch, tmp_path):
    app, api = _api(tmp_path)
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    monkeypatch.setattr(epic, "_post", lambda *a, **k: _device_answer(page="https://example.com/activate"))
    got = api.replays_sign_in()
    assert got["ok"] is False and got["message"] and "example.com" not in got["message"]
    assert opened == [] and epic.poll_sign_in() == {"status": "none"}


class _LocalServer(http.server.ThreadingHTTPServer):
    # HTTPServer.server_bind also looks up the name of its address, which takes 5 s for 127.0.0.2 on Windows
    server_bind = socketserver.TCPServer.server_bind


@contextlib.contextmanager
def _http(answer, host="127.0.0.1", port=0):
    """A real server on this PC; `answer(path)` gives (status, headers, body). Yields its address and, for each request,
    its path and if it had an Authorization header (never the header: pytest prints a value that fails)."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _go(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, "Authorization" in self.headers))
            status, headers, body = answer(self.path)
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _go

        def log_message(self, *args):
            pass
    server = _LocalServer((host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("call", [
    lambda url: epic._egs_http("GET", url, None, "bearer EGS-ACC-fake"),
    lambda url: epic._post(url, {"device_code": "dev-fake"}),
], ids=["exchange", "token"])
def test_a_token_does_not_follow_a_redirect_to_another_port(call, status, monkeypatch):
    monkeypatch.setattr(epic, "EOS_SECRET", "invented")
    with _http(lambda path: (200, {}, b"{}")) as (elsewhere, reached):
        target = elsewhere + "/take?code=EXCH-fake"
        with _http(lambda path: (status, {"Location": target}, b"")) as (home, seen):
            try:
                said = str(call(home + "/start")[0])
            except epic.EpicError as exc:
                said = str(exc)
    assert seen == [("/start", True)]
    assert reached == [], "the other server got a request"
    assert str(status) in said and "EXCH-fake" not in said and elsewhere not in said


@pytest.mark.parametrize("where", ["http://127.0.0.1:12x4", "http://[127.0.0.1"], ids=["port", "host"])
def test_a_redirect_to_an_address_that_cannot_be_read_is_refused_without_its_text(monkeypatch, where):
    monkeypatch.setattr(epic, "EOS_SECRET", "invented")
    _waiting(monkeypatch)
    with _http(lambda path: (302, {"Location": where + "/take?code=EXCH-fake"}, b"")) as (home, seen):
        monkeypatch.setattr(epic, "EOS_TOKEN_URL", home + "/start")
        with pytest.raises(epic.EpicError) as refused:
            epic.poll_sign_in()
    assert len(seen) == 1 and epic.poll_sign_in() == {"status": "none"}
    said = "".join(traceback.format_exception(refused.value))
    assert "12x4" not in said and "EXCH-fake" not in said


@pytest.mark.parametrize("to_other, saved", [(True, "EOS-REF-old"), (False, "EOS-REF-new")], ids=["other-host", "own-host"])
def test_a_refresh_saves_only_what_epics_own_host_answers(monkeypatch, to_other, saved):
    """Two hosts at one port."""
    monkeypatch.setattr(epic, "EOS_SECRET", "invented")
    monkeypatch.setattr(epic, "_now", lambda: START)
    _write_epic_launcher(eos_left=3 * H, egs=False)
    body = json.dumps({"access_token": "EOS-ACC-new", "expires_in": 7200, "refresh_token": "EOS-REF-new",
                       "refresh_expires_in": 28800}).encode()
    goal = []

    def answer(path):
        return (302, {"Location": goal[0] + "/token"}, b"") if path == "/start" else (200, {}, body)
    with _http(answer) as (home, seen), _http(answer, "127.0.0.2", int(home.rsplit(":", 1)[1])) as (other, reached):
        goal.append(other if to_other else home)
        monkeypatch.setattr(epic, "EOS_TOKEN_URL", home + "/start")
        assert epic.keep_alive_once() == ("failed" if to_other else "refreshed")
    assert reached == [] and len(seen) == (1 if to_other else 2)
    assert epic._load()["refresh_token"] == saved


@pytest.mark.parametrize("goal, follows", [
    ("https://epic.invalid:443/moved", True), ("https://EPIC.invalid/moved", True), ("https://epic.invalid:80/moved", False),
    ("http://epic.invalid/moved", False), ("http://epic.invalid:443/moved", False)])
def test_a_redirect_that_names_the_default_port_stays_on_the_host(goal, follows):
    req = urllib.request.Request("https://epic.invalid/start")
    try:
        new = epic._SameHostRedirects().redirect_request(req, None, 302, "Found", {}, goal)
    except epic.EpicError:
        new = None
    assert (new is not None) is follows


def test_a_redirect_on_the_same_host_is_followed():
    def answer(path):
        return (302, {"Location": "/moved"}, b"") if path == "/start" else (200, {}, b'{"code": "x"}')
    with _http(answer) as (home, seen):
        assert epic._egs_http("GET", home + "/start", None, "bearer EGS-ACC-fake") == (200, {"code": "x"})
    assert [path for path, _ in seen] == ["/start", "/moved"]


def test_a_renewed_token_is_saved_over_a_file_that_cannot_be_read(fake):
    """Epic has spent the old refresh token by then: a dropped answer costs the player a new sign-in."""
    _write_epic_launcher(eos_left=3 * H)

    def unreadable():
        epic.tokens_path().write_bytes(b"not a protected file")
        return fake.eos_ok()
    fake.routes["eos:refresh_token"] = unreadable
    assert epic.keep_alive_once() == "refreshed"
    data = epic._load()
    assert (data["refresh_token"], data["egs_refresh_token"]) == ("EOS-REF-1", "EGS-REF-old")


@pytest.fixture
def other_program(monkeypatch):
    """hold(): another program opens the tokens file and shares nothing; it closes the file at close(), or as soon as a
    save waits for it."""
    handles = []

    def hold():
        handles.append(_winapi.CreateFile(str(epic.tokens_path()), _winapi.GENERIC_READ, 0, 0,
                                          _winapi.OPEN_EXISTING, 0, 0))

    def close(*_):
        while handles:
            _winapi.CloseHandle(handles.pop())
    monkeypatch.setattr(epic.time, "sleep", close)
    yield SimpleNamespace(hold=hold, close=close)
    close()


@pytest.mark.parametrize("answer", [FakeEpic.eos_ok, lambda f: REFUSED], ids=["renewed", "refused"])
def test_an_answer_does_not_replace_a_newer_account_that_cannot_be_read(fake, other_program, answer):
    newer = dict(_write_epic_launcher(), account_id="acc-newer", refresh_token="EOS-REF-newer")
    _write_epic_launcher(eos_left=3 * H)

    def late():
        epic.sign_out()
        epic._save(newer)
        other_program.hold()
        return answer(fake)
    fake.routes["eos:refresh_token"] = late
    assert epic.keep_alive_once() == "failed"
    other_program.close()
    assert epic._load() == newer


@pytest.mark.parametrize("refresh, route, renewed", [
    pytest.param(epic._refresh, "eos:refresh_token", "refresh_token", id="game-token"),
    pytest.param(lambda data: epic._egs_refresh(data, "test"), "egs:refresh_token", "egs_refresh_token",
                 id="launcher-token"),
    pytest.param(epic._mint_eos, "eos:exchange_code", "refresh_token", id="exchange"),
])
def test_a_name_saved_before_the_call_does_not_cost_the_renewed_token(fake, other_program, refresh, route, renewed):
    """The name makes a new file with the same token, and that file cannot be read when Epic answers."""
    _write_epic_launcher()
    data, answer = epic._load(), fake.routes[route]
    epic.set_display_name("NewName")

    def late():
        other_program.hold()
        return answer()
    fake.routes[route] = late
    assert refresh(data)[0] == "ok"
    saved = epic._load()
    assert saved["display_name"] == "NewName" and not saved[renewed].endswith("-old")


def test_an_answer_keeps_the_launcher_token_another_process_renewed(fake):
    before = _write_epic_launcher(eos_left=3 * H)

    def launcher_renewed():
        epic._save(dict(before, egs_refresh_token="EGS-REF-other"))
        return fake.eos_ok()
    fake.routes["eos:refresh_token"] = launcher_renewed
    assert epic.keep_alive_once() == "refreshed"
    data = epic._load()
    assert (data["refresh_token"], data["egs_refresh_token"]) == ("EOS-REF-1", "EGS-REF-other")


def test_a_sign_out_cannot_land_between_the_check_and_the_save(fake, monkeypatch):
    """It waits there for the save, then deletes what the save wrote."""
    _write_epic_launcher(eos_left=3 * H)
    monkeypatch.setattr(epic, "SAVE_LOCK_WAIT_S", 0)
    real_load, real_replace, refused = epic._load, os.replace, []

    def sign_out_at(step):
        try:
            epic.sign_out()
        except epic.EpicError:
            refused.append(step)

    def load():
        data = real_load()
        if fake.calls:  # the read after the answer
            sign_out_at("check")
        return data

    def replace(src, dst):
        sign_out_at("save")
        return real_replace(src, dst)
    monkeypatch.setattr(epic, "_load", load)
    monkeypatch.setattr(os, "replace", replace)
    assert epic.keep_alive_once() == "refreshed" and refused == ["check", "save"]
    assert epic.tokens_path().exists()
    epic.sign_out()
    assert not epic.tokens_path().exists()


@contextlib.contextmanager
def _no_save_lock(how):
    """The two ways the save lock cannot be had: another handle holds it, or the lock file cannot be opened."""
    path = epic.tokens_path().with_name("epic.tokens.lock")
    if how == "held":
        with epic._file_lock(epic.SAVE_BYTE) as held:
            assert held
            yield
        return
    path.touch()
    path.chmod(stat.S_IREAD)
    try:
        yield
    finally:
        path.chmod(stat.S_IWRITE)


no_save_lock = pytest.mark.parametrize("how", ["held", "cannot-be-opened"])


@no_save_lock
def test_without_the_save_lock_a_sign_out_fails_and_a_sign_in_saves_nothing(fake, monkeypatch, how):
    before = _write_epic_launcher()
    monkeypatch.setattr(epic, "SAVE_LOCK_WAIT_S", 0)
    with _no_save_lock(how):
        with pytest.raises(epic.EpicError):
            epic.sign_out()
        assert epic.sign_in_with_code(CODE)["status"] == "error"
        assert epic._load() == before


@no_save_lock
def test_without_the_save_lock_a_late_answer_is_not_saved_and_epic_is_not_asked_again(fake, monkeypatch, how):
    """Epic spends a refresh token on each answer, so none is sent while its answer could not be saved."""
    before = _write_epic_launcher(eos_left=3 * H)
    monkeypatch.setattr(epic, "SAVE_LOCK_WAIT_S", 0)
    with contextlib.ExitStack() as locks:
        def late():
            locks.enter_context(_no_save_lock(how))
            return fake.eos_ok()
        fake.routes["eos:refresh_token"] = late
        assert epic.keep_alive_once() == "failed" and epic._load() == before
        assert epic.keep_alive_once() in ("failed", "busy") and fake.calls == ["eos:refresh_token"]


def test_a_renewed_token_waits_for_the_save_lock(fake, monkeypatch):
    _write_epic_launcher(eos_left=3 * H)
    other = epic._file_lock(epic.SAVE_BYTE)
    monkeypatch.setattr(epic.time, "sleep", lambda s: other.__exit__(None, None, None))  # it is free after one wait

    def late():
        assert other.__enter__()
        return fake.eos_ok()
    fake.routes["eos:refresh_token"] = late
    assert epic.keep_alive_once() == "refreshed" and epic._load()["refresh_token"] == "EOS-REF-1"


def test_a_sign_out_removes_the_temps_of_killed_saves():
    _write_epic_launcher()
    folder = epic.tokens_path().parent
    for name in ("epic.tokens.111.222.tmp", "epic.tokens.tmp"):
        (folder / name).write_bytes(b"x")
    epic.sign_out()
    assert not list(folder.glob("epic.tokens*.tmp"))


each_status = pytest.mark.parametrize("status", [200, 400])
each_call = pytest.mark.parametrize("call", [
    pytest.param(lambda: epic._post("https://epic.invalid/token", {}), id="game"),
    pytest.param(lambda: epic._egs_http("GET", "https://epic.invalid/exchange", None, "bearer x"), id="launcher"),
])


@each_status
@each_call
def test_an_answer_cut_short_is_a_network_error(monkeypatch, call, status):
    """Read as an answer, an empty refusal would end a valid sign-in."""
    whole, received = b'{"code": "x"}', []

    def answer(req):
        raw = b"HTTP/1.1 %d X\r\nContent-Length: %d\r\n\r\n%s" % (status, len(whole), received[-1])
        resp = http.client.HTTPResponse(SimpleNamespace(makefile=lambda mode: io.BytesIO(raw)))
        resp.begin()
        if status == 200:
            return resp
        raise urllib.error.HTTPError(req.full_url, status, "Bad Request", resp.headers, resp)
    monkeypatch.setattr(epic, "_open", answer)
    received.append(whole)
    assert call() == (status, {"code": "x"})
    for cut in (whole[:-1], b""):
        received.append(cut)
        with pytest.raises(http.client.IncompleteRead):
            call()


@each_status
@each_call
def test_epic_answers_have_the_size_limit_of_psynet_answers(monkeypatch, call, status):
    from backpost import psynet
    limit, size, taken = psynet.MAX_HTTP_BYTES, [0], []

    class Body(io.BytesIO):
        def read(self, n=-1):
            taken.append(super().read(n))
            return taken[-1]

    def answer(req):
        body = Body(b'{"code": "x"}'.ljust(size[0]))
        if status == 200:
            return urllib.response.addinfourl(body, {}, req.full_url, status)
        raise urllib.error.HTTPError(req.full_url, status, "Bad Request", {}, body)
    monkeypatch.setattr(epic, "_open", answer)
    size[0] = limit
    assert call() == (status, {"code": "x"})
    size[0] = limit + 5000
    taken.clear()
    with pytest.raises(epic.EpicError):
        call()
    assert sum(map(len, taken)) == limit + 1, "the rest of the answer is not read"


# ---------------------------------------------------------------- the app API
def _api(tmp_path):
    from backpost import app
    return app, app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")


def test_api_browser_sign_in_and_code(fake, tmp_path, monkeypatch):
    app, api = _api(tmp_path)
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    got = api.replays_browser_sign_in()
    assert got == {"ok": True, "opened": True, "url": epic.EGS_LOGIN_URL} and opened == [epic.EGS_LOGIN_URL]
    assert api.replays_sign_in_code("junk")["status"] == "error"
    assert api.replays_sign_in_code(json.dumps({"authorizationCode": CODE}))["status"] == "done"
    status = api.replays_status()
    assert status["signed_in"] is True and status["expired"] is False


@pytest.mark.parametrize("url, opens", [
    (epic.EGS_LOGIN_URL, True), ("https://example.com/activate", False), ("", False)])
def test_api_open_page_opens_only_a_page_of_epic(tmp_path, monkeypatch, url, opens):
    app, api = _api(tmp_path)
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda u: opened.append(u) or True)
    api._epic_url = url
    assert api.replays_open_page() is opens and opened == ([url] if opens else [])


def _no_browser(url):
    raise OSError("no browser")


@pytest.mark.parametrize("browser", [lambda url: False, _no_browser], ids=["refused", "fault"])
def test_api_says_when_epics_page_did_not_open(tmp_path, monkeypatch, browser):
    app, api = _api(tmp_path)
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or browser(url))
    monkeypatch.setattr(epic, "_device", None)
    assert api.replays_open_page() is False and opened == []  # no sign-in started yet
    monkeypatch.setattr(epic, "_post", lambda *a, **k: _device_answer())
    assert api.replays_browser_sign_in() == {"ok": True, "opened": False, "url": epic.EGS_LOGIN_URL}
    assert api.replays_sign_in() == {"ok": True, "opened": False, "user_code": "ABCD1234", "url": EPIC_PAGE,
                                     "expires_in": 600}
    assert api.replays_open_page() is False


def test_api_cancel_ends_the_code_sign_in(world, tmp_path, monkeypatch):
    app, api = _api(tmp_path)
    monkeypatch.setattr("webbrowser.open", lambda url: True)
    monkeypatch.setattr(epic, "_post", lambda *a, **k: _device_answer())
    assert api.replays_sign_in()["user_code"] == "ABCD1234"
    assert api.replays_sign_in_poll() == {"status": "pending"}
    assert api.replays_sign_in_cancel() is True
    assert api.replays_sign_in_poll() == {"status": "none"}
    assert api.replays_sign_in_cancel() is True and world.calls == []


@pytest.mark.parametrize("end", ["done", "expired", "refused", "cancel", "sign-out", "newer-start-fails"])
def test_api_opens_no_page_of_a_code_sign_in_that_ended(world, tmp_path, monkeypatch, end):
    """The address of that page holds the code. The login page was open before it, as the page offers the two."""
    app, api = _api(tmp_path)
    opened, answers = [], [_device_answer(), (503, {})]
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    monkeypatch.setattr(epic, "_post", lambda *a, **k: answers.pop(0))
    api.replays_browser_sign_in()
    assert api.replays_sign_in()["ok"] and api.replays_open_page() is True and opened[1:] == [EPIC_PAGE, EPIC_PAGE]
    epic._device["next"] = 0.0
    if end in ("done", "expired", "refused"):
        world.answers.append({"done": _ok(), "expired": (400, {"error": "expired_token"}),
                              "refused": (400, {"error": "access_denied"})}[end])
        api.replays_sign_in_poll()
    else:
        {"cancel": api.replays_sign_in_cancel, "sign-out": api.replays_sign_out,
         "newer-start-fails": api.replays_sign_in}[end]()
    assert api.replays_open_page() is False and len(opened) == 3


@pytest.mark.parametrize("end, answer", [
    (lambda api: api.replays_sign_in_code(CODE)["status"], "done"),
    (lambda api: api.replays_sign_in_cancel(), True),
    (lambda api: api.replays_sign_out()["ok"], True)], ids=["done", "cancel", "sign-out"])
def test_api_forgets_the_login_page_after_the_sign_in(fake, tmp_path, monkeypatch, end, answer):
    app, api = _api(tmp_path)
    monkeypatch.setattr("webbrowser.open", lambda url: True)
    api.replays_browser_sign_in()
    assert api.replays_sign_in_code("junk")["status"] == "error" and api.replays_open_page() is True
    assert end(api) == answer and api.replays_open_page() is False


@pytest.fixture
def downloads(tmp_path, monkeypatch):
    """Download now with a download that waits: `go` lets it end, `runs` counts the downloads that started."""
    from backpost import playback
    app, api = _api(tmp_path)
    monkeypatch.setattr(playback, "active", lambda: False)
    d = SimpleNamespace(api=api, runs=[], go=threading.Event(), ended=threading.Event())

    def fetch(origin):
        d.runs.append(1)
        d.go.wait(10)
        with api._checks_lock:
            api._fetch_state = {"running": False, "message": "Downloaded 1 new replay"}
        d.ended.set()
    monkeypatch.setattr(api, "_fetch_now", fetch)
    yield d
    d.go.set()


def test_api_download_now_runs_one_download_at_a_time(downloads):
    api = downloads.api
    with ThreadPoolExecutor(8) as clicks:
        started = list(clicks.map(lambda _: api.replays_fetch_now(), range(8)))
    assert sorted(started) == [False] * 7 + [True]
    assert api.replays_status()["fetching"] is True and api.replays_fetch_now() is False
    downloads.go.set()
    assert downloads.ended.wait(10) and downloads.runs == [1]
    status = api.replays_status()
    assert (status["fetching"], status["fetch_message"]) == (False, "Downloaded 1 new replay")
    downloads.ended.clear()
    assert api.replays_fetch_now() is True and downloads.ended.wait(10) and downloads.runs == [1, 1]


def test_api_download_now_starts_nothing_during_a_playback(downloads, monkeypatch):
    from backpost import brand, playback
    monkeypatch.setattr(playback, "active", lambda: True)
    assert downloads.api.replays_fetch_now() is False
    status = downloads.api.replays_status()
    assert (status["fetching"], status["fetch_message"]) == (False, brand.DOWNLOAD_OFF) and downloads.runs == []


def test_api_clipboard_code_gives_only_the_code(tmp_path, monkeypatch, capsys):
    app, api = _api(tmp_path)
    monkeypatch.setattr(app, "_clipboard_text", lambda: json.dumps({"authorizationCode": CODE, "sid": "x"}))
    assert api.replays_clipboard_code() == {"code": CODE}
    monkeypatch.setattr(app, "_clipboard_text", lambda: "my private note")
    assert api.replays_clipboard_code() == {"code": ""}

    def broken():
        raise OSError("clipboard busy")
    monkeypatch.setattr(app, "_clipboard_text", broken)
    assert api.replays_clipboard_code() == {"code": ""}
    out = capsys.readouterr().out
    assert "my private note" not in out and CODE not in out


# The child opens the clipboard with a window of its own: Windows then refuses it while the reader, which has none,
# holds it, and the reader while the child holds it. So each case also proves that the reader closed the clipboard
# after the last one.
CLIPBOARD_CHILD = OWN_CLIPBOARD + """
import json
user32.CreateWindowExW.restype = ctypes.c_void_p
MESSAGE_ONLY = ctypes.c_void_p(-3)
window = ctypes.c_void_p(user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, MESSAGE_ONLY, None, None, None))
if not window:
    sys.exit("no window")
from backpost import app

def put(text):
    if not (user32.OpenClipboard(window) and user32.EmptyClipboard()):
        sys.exit("the clipboard does not open")
    if text is not None:
        block = ctypes.create_unicode_buffer(text)
        handle = ctypes.c_void_p(kernel32.GlobalAlloc(2, ctypes.sizeof(block)))
        ctypes.memmove(ctypes.c_void_p(kernel32.GlobalLock(handle)), block, ctypes.sizeof(block))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):
            sys.exit("the text is not on the clipboard")
    user32.CloseClipboard()

code, got = sys.argv[1], {}
for case, text in (("valid", code), ("empty", None), ("longest", "a" * 8191),
                   ("oversized", "a" * 8208)):
    put(text)
    got[case] = app._clipboard_text()
got["longest"] = len(got["longest"])
put(code)
user32.OpenClipboard(window)
got["busy"] = app._clipboard_text()
user32.CloseClipboard()
got["after busy"] = app._clipboard_text()
put(None)
kernel32.ReleaseMutex(mutex)
print(json.dumps(got))
"""


def test_clipboard_reader_runs():
    """The real Windows calls, on a clipboard that is not the player's."""
    run = subprocess.run([sys.executable, "-c", CLIPBOARD_CHILD, CODE], cwd=Path(__file__).parents[1],
                         capture_output=True, text=True, timeout=60)
    assert (run.stderr, run.returncode) == ("", 0)
    assert json.loads(run.stdout) == {"valid": CODE, "empty": "", "longest": 8191, "oversized": "",
                                      "busy": "", "after busy": CODE}


# ---------------------------------------------------------------- the Setup page
# The reads of Setup.tsx, controller.ts and bridge.ts left with their count pins. The Setup page draws the browser
# sign-in in ui/smoke/progress-setup.fixtures.json setup-browser-open (Sign in asks Api.replays_browser_sign_in; the three numbered
# steps by their words, Open page again, Done held until a paste, Other way to sign in), setup-browser-clipboard (the
# clipboard read on the return of the focus, into an empty field only), -done, -error and
# -cancel (tools/ui_smoke_progress_setup.mjs).
def test_setup_page_offers_the_browser_sign_in_first():
    """The tray stub answers the three calls the Setup page makes."""
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("keepalive_win_tray", root / "tools" / "win_tray.py")
    tray = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tray)
    assert {"replays_browser_sign_in", "replays_sign_in_code", "replays_clipboard_code"} <= set(tray.API_NAMES)


# ---------------------------------------------------------------- the replica's fake Epic answer (BACKPOST_FAKE_EPIC)
def test_fake_epic_answers_only_in_the_replica_sandbox(tmp_path, monkeypatch):
    from backpost import epic
    posts = []
    monkeypatch.setattr(epic, "_post", lambda url, form, basic=True: posts.append(url) or (599, {}))
    answer = tmp_path / "epic-token.json"
    answer.write_text(json.dumps({"status": 200, "body": {"access_token": "replica-refreshed-1", "expires_in": 7200}}))
    monkeypatch.setenv("BACKPOST_FAKE_EPIC", str(answer))
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    assert epic._eos_token({"grant_type": "refresh_token"}) == (599, {}) and len(posts) == 1  # inert outside
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    assert epic._eos_token({"grant_type": "refresh_token", "refresh_token": "secret"}) == \
        (200, {"access_token": "replica-refreshed-1", "expires_in": 7200})
    calls = (tmp_path / "epic-token.json.calls").read_text(encoding="utf-8")
    assert len(posts) == 1 and '"grant_type": "refresh_token"' in calls and "secret" not in calls
    answer.unlink()
    assert epic._eos_token({"grant_type": "refresh_token"}) == (503, {}) and len(posts) == 1  # no file: no network


def test_replica_refuses_non_isolated_localappdata(tmp_path, monkeypatch):
    """Under BACKPOST_REPLICA=1, a non-isolated LOCALAPPDATA stops before touching epic.tokens."""
    real_local = tmp_path / "real-local"
    real_state = real_local / "Backpost"
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(real_local))
    _write()
    real_tokens = real_state / "epic.tokens"
    before_bytes = real_tokens.read_bytes()

    monkeypatch.setattr(epic, "_user_local_appdata", lambda: real_local)
    monkeypatch.setenv("BACKPOST_REPLICA", "1")

    link_local = tmp_path / "link-local"
    indirect_local = tmp_path / "indirect-local"
    indirect_local.mkdir()
    indirect_state = indirect_local / "Backpost"
    _winapi.CreateJunction(str(real_local), str(link_local))
    _winapi.CreateJunction(str(real_state), str(indirect_state))
    try:
        bad_values = (
            str(real_local),
            str(real_local) + "\\",
            str(real_local).upper(),
            "\\\\?\\" + str(real_local),
            str(real_state),
            str(real_local / "Temp" / ".."),
            "",
            "   ",
            "relative\\local",
            str(link_local),
            str(indirect_local),
        )
        for bad in bad_values:
            monkeypatch.setenv("LOCALAPPDATA", bad)
            assert epic.state_isolated() is False, bad
            with pytest.raises(epic.EpicError, match="LOCALAPPDATA"):
                epic.tokens_path()

        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        assert epic.state_isolated() is False
        for fn in (epic.tokens_path, epic.account, epic.signed_in, epic.session, epic.sign_out):
            with pytest.raises(epic.EpicError, match="LOCALAPPDATA"):
                fn()

        # Fail closed when the real Local AppData folder cannot be read from the registry.
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
        monkeypatch.setattr(epic, "_user_local_appdata", lambda: None)
        assert epic.state_isolated() is False
        with pytest.raises(epic.EpicError, match="LOCALAPPDATA"):
            epic.tokens_path()

        # Isolated folders (including under real_local\Temp, like pytest's tmp_path) are allowed.
        monkeypatch.setattr(epic, "_user_local_appdata", lambda: real_local)
        for good in (tmp_path / "isolated-local", real_local / "Temp" / "sandbox-local"):
            monkeypatch.setenv("LOCALAPPDATA", str(good))
            assert epic.state_isolated() is True, good
            assert epic.tokens_path() == good / "Backpost" / "epic.tokens"
    finally:
        for link in (indirect_state, link_local):
            if os.path.isjunction(link):
                os.rmdir(link)

    assert real_tokens.read_bytes() == before_bytes


def test_replica_refuses_epic_and_psynet_network_without_fakes(tmp_path, monkeypatch):
    """Under BACKPOST_REPLICA=1, missing fake env vars stop Epic and PsyNet calls with zero network."""
    from backpost import psynet
    sbx_local = tmp_path / "sbx-local"
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(sbx_local))
    monkeypatch.setattr(epic, "_now", lambda: START + 3 * H)  # access token expired, refresh needed
    _write(refreshed_at=START, life=8 * H, access_life=2 * H)

    net_calls = []
    monkeypatch.setattr(urllib.request, "build_opener",
                        lambda *a, **k: net_calls.append("opener") or (_ for _ in ()).throw(AssertionError("network")))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: net_calls.append("urlopen") or (_ for _ in ()).throw(AssertionError("network")))

    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    for blank in (None, "", "   "):
        if blank is None:
            monkeypatch.delenv("BACKPOST_FAKE_EPIC", raising=False)
            monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
        else:
            monkeypatch.setenv("BACKPOST_FAKE_EPIC", blank)
            monkeypatch.setenv("BACKPOST_FAKE_PSYNET", blank)

        with pytest.raises(epic.EpicError, match="BACKPOST_FAKE_EPIC"):
            epic._eos_token({"grant_type": "refresh_token"})
        with pytest.raises(epic.EpicError, match="BACKPOST_FAKE_EPIC"):
            epic._egs_token({"grant_type": "refresh_token"})
        with pytest.raises(epic.EpicError, match="BACKPOST_FAKE_EPIC"):
            epic._egs_exchange("tok")
        with pytest.raises(epic.EpicError, match="BACKPOST_FAKE_EPIC"):
            epic.session()
        with pytest.raises(epic.EpicError, match="BACKPOST_REPLICA=1"):
            epic.start_sign_in()
        with pytest.raises(epic.EpicError, match="BACKPOST_REPLICA=1"):
            epic._post(epic.EOS_TOKEN_URL, {})
        with pytest.raises(epic.EpicError, match="BACKPOST_REPLICA=1"):
            epic._egs_http("GET", epic.EGS_EXCHANGE_URL, None, "bearer x")
        with pytest.raises(psynet.PsyNetError, match="BACKPOST_FAKE_PSYNET"):
            psynet.match_history("acct", "tok")
        with pytest.raises(psynet.PsyNetError, match="BACKPOST_REPLICA=1"):
            psynet._post_json("Services", {}, "1.0", "sec")

    assert net_calls == []


def test_replica_replay_fetcher_stops_without_isolated_state_or_fake_epic(tmp_path, monkeypatch):
    """ReplayFetcher.fetch_now() under BACKPOST_REPLICA=1 stops when LOCALAPPDATA or BACKPOST_FAKE_EPIC is missing."""
    from backpost import db, replay_fetch
    real_local = tmp_path / "real-local"
    sbx_local = tmp_path / "sbx-local"
    fake_psynet = tmp_path / "psynet.json"
    fake_psynet.write_text(json.dumps({"entries": []}), encoding="utf-8")
    fake_epic = tmp_path / "epic.json"
    fake_epic.write_text(json.dumps({"status": 200, "body": _ok("replica")[1]}), encoding="utf-8")

    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(epic, "_now", lambda: START + 3 * H)
    for folder in (real_local, sbx_local):
        monkeypatch.setenv("LOCALAPPDATA", str(folder))
        _write(refreshed_at=START, life=8 * H, access_life=2 * H)

    net_calls = []
    monkeypatch.setattr(urllib.request, "build_opener",
                        lambda *a, **k: net_calls.append("opener") or (_ for _ in ()).throw(AssertionError("network")))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: net_calls.append("urlopen") or (_ for _ in ()).throw(AssertionError("network")))
    monkeypatch.setattr(epic, "_user_local_appdata", lambda: real_local)

    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setenv("BACKPOST_FAKE_PSYNET", str(fake_psynet))
    monkeypatch.delenv("BACKPOST_FAKE_EPIC", raising=False)

    db_path = tmp_path / "state.db"
    db.connect(db_path).close()

    def make_fetcher():
        demos = tmp_path / "demos"
        demos.mkdir(exist_ok=True)
        logs = []
        fetcher = replay_fetch.ReplayFetcher(SimpleNamespace(data_dir=None), demos, db_path, log=logs.append)
        fetcher.rl_running = lambda: False
        return fetcher, logs

    # Non-isolated LOCALAPPDATA stops before reading the stand-in real tokens.
    monkeypatch.setenv("LOCALAPPDATA", str(real_local))
    f1, _ = make_fetcher()
    with pytest.raises(epic.EpicError, match="LOCALAPPDATA"):
        f1.fetch_now()

    # Isolated LOCALAPPDATA without BACKPOST_FAKE_EPIC stops before calling Epic.
    monkeypatch.setenv("LOCALAPPDATA", str(sbx_local))
    f2, logs2 = make_fetcher()
    assert f2.fetch_now() == 0
    assert f2._failed is True and f2.last_error == "epic: EpicError"
    assert any("BACKPOST_FAKE_EPIC" in line for line in logs2), logs2

    # Isolated LOCALAPPDATA with both fake files succeeds without touching the network.
    monkeypatch.setenv("BACKPOST_FAKE_EPIC", str(fake_epic))
    f3, logs3 = make_fetcher()
    assert f3.fetch_now() == 0
    assert f3._failed is False and f3.last_error is None, logs3
    assert net_calls == []

