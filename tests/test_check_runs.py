"""Setup's check run (Api.run_checks): one run at a time, and a request during a run gets one more run after it, so
the rows end on the settings as they are saved. The checks are stand-ins; no thread sleeps."""
import threading
from types import SimpleNamespace

from backpost import app as rapp
from backpost import app_settings


def _api(tmp_path, monkeypatch, run):
    monkeypatch.setattr(app_settings, "run_checks", run)
    return rapp.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml", check_env=lambda: {})


def _row(text):
    return app_settings.Check("replays", "ok", text)


def _ended(api):
    for t in threading.enumerate():
        if t.name == "backpost-checks":
            t.join(30)
    assert api.checks()["running"] is False


def test_requests_during_a_run_get_one_more_run_on_the_newest_settings(tmp_path, monkeypatch):
    in_run, go_on, seen, at_once = threading.Event(), threading.Event(), [], []

    def run(config_path, on_result):
        at_once.append(1)
        assert len(at_once) == 1, "two runs at once"
        seen.append(config_path)
        if len(seen) == 1:
            in_run.set()
            assert go_on.wait(30)
        on_result(_row(config_path.parent.name))
        at_once.pop()

    api = _api(tmp_path, monkeypatch, run)
    assert api.run_checks() is True and in_run.wait(30)
    api._config = tmp_path / "new" / "config.yaml"
    assert [api.run_checks() for _ in range(3)] == [False, False, False]
    assert api.checks()["running"] is True
    go_on.set()
    _ended(api)
    assert seen == [tmp_path / "config.yaml", tmp_path / "new" / "config.yaml"]
    assert [i["text"] for i in api.checks()["items"] if i["name"] == "replays"] == ["new"]
    assert api.run_checks() is True, "a later request starts a run of its own"
    _ended(api)
    assert len(seen) == 3


def test_the_rows_of_the_folder_that_was_left_go_at_once_and_never_come_back(tmp_path, monkeypatch):
    in_run, go_on, in_next, end, runs, after_late = *(threading.Event() for _ in range(4)), [], []

    def run(config_path, on_result):
        runs.append(config_path)
        on_result(_row(config_path.parent.name))
        if len(runs) == 1:
            in_run.set()
            assert go_on.wait(30)
            on_result(_row("left, late"))
            after_late.append(row())
        else:
            in_next.set()
            assert end.wait(30)

    def row():
        return [i["text"] for i in api.checks()["items"] if i["name"] == "replays"]

    left, new = tmp_path / "left", tmp_path / "new"
    api = _api(left, monkeypatch, run)
    api._sup._log = lambda line: None
    api.run_checks()
    assert in_run.wait(30) and row() == ["left"]
    api._rebind_root(new)
    assert row() == ["Checking\u2026"], "the rows go with the folder, not with the next run"
    go_on.set()
    assert in_next.wait(30) and row() == ["new"]
    assert after_late == [["Checking\u2026"]], "a late row of the folder that was left is never shown"
    end.set()
    _ended(api)
    assert row() == ["new"] and runs == [left / "config.yaml", new.resolve() / "config.yaml"]


def test_a_request_during_a_run_that_breaks_still_gets_its_run(tmp_path, monkeypatch):
    in_run, go_on, runs = threading.Event(), threading.Event(), []

    def run(config_path, on_result):
        runs.append(1)
        if len(runs) == 1:
            in_run.set()
            assert go_on.wait(30)
            raise RuntimeError("boom")
        on_result(_row("fine"))

    api = _api(tmp_path, monkeypatch, run)
    api.run_checks()
    assert in_run.wait(30)
    api.run_checks()
    go_on.set()
    _ended(api)
    assert [i["level"] for i in api.checks()["items"]].count("problem") == 0 and len(runs) == 2
