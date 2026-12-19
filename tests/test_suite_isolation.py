"""Tests that the test suite is isolated from the PC's real Launch.log, live rlapi, and Rocket League process list."""
import sys
import threading
import urllib.request

import pytest

from backpost import epic, opener, paths, psynet, stats_ini
from conftest import _band_psynet_mod as band_psynet  # None only in the public tree, which leaves the band tool out


def test_default_launch_log_is_absent_and_version_uses_game_version():
    """By default psynet.launch_log() and the band tool's log path point to a non-existent file outside the PC's
    Documents folder, and both version() return (GAME_VERSION, its built-in feature set) whatever the PC's log."""
    real_log = paths.documents_dir() / paths.TAGAME_SUBDIR / "Logs" / "Launch.log"
    logs = [psynet.launch_log()]
    if band_psynet is not None:
        logs.append(band_psynet.launch_log())
    for log in logs:
        assert not log.exists()
        assert log != real_log
    assert psynet.version() == (psynet.GAME_VERSION, psynet.KNOWN_BUILDS[psynet.GAME_VERSION][0])
    if band_psynet is not None:
        assert band_psynet.version() == (
            band_psynet.GAME_VERSION,
            band_psynet.KNOWN_BUILDS[band_psynet.GAME_VERSION][0],
        )


def test_unpatched_rlapi_get_fails_loudly(tmp_path, rlapi_guard):
    """Any unpatched attempt to fetch the rlapi URL fails the test loudly, even through rlapi_build(), which
    otherwise catches normal Exceptions, and through an opener object."""
    unknown_ver = "269999.99999.999999"
    assert unknown_ver not in psynet.KNOWN_BUILDS
    expected_hits = 4
    with pytest.raises(pytest.fail.Exception, match="rlapi"):
        psynet._rlapi_get()
    with pytest.raises(pytest.fail.Exception, match="rlapi"):
        psynet.rlapi_build(unknown_ver, tmp_path)
    if band_psynet is not None:
        expected_hits += 1
        with pytest.raises(pytest.fail.Exception, match="rlapi"):
            band_psynet.rlapi_build(unknown_ver, tmp_path)
    with pytest.raises(pytest.fail.Exception, match="rlapi"):
        urllib.request.urlopen(psynet.RLAPI_URL)
    with pytest.raises(pytest.fail.Exception, match="rlapi"):
        urllib.request.build_opener().open(psynet.RLAPI_URL + "?raw=1")
    assert len(rlapi_guard.hits) == expected_hits
    with pytest.raises(pytest.fail.Exception, match=f"{expected_hits} refused"):
        rlapi_guard.check()
    assert rlapi_guard.hits == []


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_rlapi_get_in_a_thread_still_fails_the_test(tmp_path, rlapi_guard):
    """A refusal inside a thread (the replay fetcher's) cannot fail the test by its raise; the guard records it and
    the check at teardown fails the test."""
    results = []
    fetch = threading.Thread(target=lambda: results.append(psynet.rlapi_build("269999.1.1", tmp_path)))
    fetch.start()
    fetch.join(10)
    assert results == []  # the refusal ended the thread, no GET was made
    assert rlapi_guard.hits == [psynet.RLAPI_URL]
    with pytest.raises(pytest.fail.Exception, match="maybe in a thread"):
        rlapi_guard.check()


def test_explicit_launch_log_and_patched_urlopen_still_work(tmp_path, monkeypatch):
    """Tests that provide their own Launch.log path or patch urlopen override the defaults cleanly."""
    known_ver = next(iter(psynet.KNOWN_BUILDS))
    known_fs = psynet.KNOWN_BUILDS[known_ver][0]
    custom_log = tmp_path / "Launch.log"
    custom_log.write_text(f"Init GPsyonixBuildID {known_ver}\n", encoding="utf-8")
    assert psynet.version(log_path=custom_log) == (known_ver, known_fs)

    monkeypatch.setattr(psynet, "launch_log", lambda: custom_log)
    assert psynet.version() == (known_ver, known_fs)

    new_ver = "269901.11111.555555"
    new_fs = "PrimeUpdate99_TEST"
    new_secret = "a" * 64
    fake_go = (
        f'\tgameVersion  = "{new_ver}"\n'
        f'\tfeatureSet   = "{new_fs}"\n'
        f'\tbuildSecret  = "{new_secret}"\n'
    ).encode("utf-8")

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            return fake_go if n is None or n < 0 else fake_go[:n]

    seen = []

    def fake_urlopen(req, *args, **kwargs):
        seen.append(getattr(req, "full_url", str(req)))
        return _FakeResp()

    monkeypatch.setattr(psynet.urllib.request, "urlopen", fake_urlopen)
    table, note = psynet.rlapi_build(new_ver, tmp_path)
    assert seen == [psynet.RLAPI_URL]
    assert note == "fetched"
    assert table == {"version": new_ver, "feature_set": new_fs, "build_secret": new_secret}


def test_default_rl_process_checks_report_closed_without_real_snapshot(monkeypatch):
    """By default no test reads the real process list for Rocket League: every product check answers False
    (including strict, fresh, and from a background thread), without touching CreateToolhelp32Snapshot."""
    class _NoSnapshot:
        def CreateToolhelp32Snapshot(self, *_args):
            raise AssertionError("real process snapshot taken in test")

    if sys.platform == "win32":
        monkeypatch.setattr(opener, "_k32", _NoSnapshot())
        if band_psynet is not None:
            monkeypatch.setattr(
                band_psynet.ctypes, "WinDLL",
                lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("real WinDLL in test")),
            )

    def check_all():
        res = {
            "rl_running": opener.rl_running(),
            "rl_running_fresh": opener.rl_running(fresh=True),
            "rl_running_strict": opener.rl_running_strict(),
            "rl_up_or_unknown": opener.rl_up_or_unknown(),
            "rl_up_or_unknown_fresh": opener.rl_up_or_unknown(fresh=True),
            "rl_process_running": opener.rl_process_running(),
            "rl_process_running_strict": opener.rl_process_running(strict=True, fresh=True),
            "rl_last_unknown": opener.rl_last_unknown(),
            "epic_rl_running": epic._rl_running(),
            "stats_ini": stats_ini.rl_running_now(),
        }
        if band_psynet is not None:
            res["band_psynet"] = band_psynet.rl_running()
        return res

    got = check_all()
    assert all(val is False for val in got.values()), got

    thread_result = []
    worker = threading.Thread(target=lambda: thread_result.append(check_all()))
    worker.start()
    worker.join(10)
    assert len(thread_result) == 1
    assert all(val is False for val in thread_result[0].values()), thread_result[0]


def test_explicit_rl_process_fake_overrides_default_and_reverts(monkeypatch):
    """A test's own fake for opener._processes, epic._rl_running, or band_psynet.rl_running wins over the
    default, and monkeypatch undo restores the closed default."""
    with monkeypatch.context() as mp:
        mp.setattr(opener, "_processes", lambda: [(4, 0, "system"), (900, 4, opener.RL_EXE)])
        opener._reset_rl_state()
        assert opener.rl_running(fresh=True) is True
        assert opener.rl_running_strict() is True
        assert opener.rl_up_or_unknown(fresh=True) is True
        assert opener.rl_process_running(strict=True, fresh=True) is True
        assert epic._rl_running() is True
        assert stats_ini.rl_running_now() is True
    opener._reset_rl_state()
    assert opener.rl_running(fresh=True) is False
    assert epic._rl_running() is False

    with monkeypatch.context() as mp:
        mp.setattr(epic, "_rl_running", lambda: True)
        if band_psynet is not None:
            mp.setattr(band_psynet, "rl_running", lambda: True)
        assert epic._rl_running() is True
        if band_psynet is not None:
            assert band_psynet.rl_running() is True
    assert epic._rl_running() is False
    if band_psynet is not None:
        assert band_psynet.rl_running() is False
