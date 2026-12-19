"""Tests of the Epic sign-in: launcher and keep-alive."""
from __future__ import annotations
import os
import time
import urllib.error
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import pytest
from backpost import epic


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
    monkeypatch.setattr(epic, "_device", {"device_code": "dev-fake", "interval": 1, "expires": float("inf"),
                                          "next": 0.0})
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
    assert got["status"] == "error" and got["fallback"] is True and "Could not reach Epic" in got["message"]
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


def test_clipboard_reader_runs(monkeypatch):
    from backpost import app
    assert isinstance(app._clipboard_text(), str)  # the real Windows call; its text is not looked at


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
