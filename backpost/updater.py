"""The app's updates: when it checks the feed, the download, and the hand-over of a downloaded version to Velopack."""
from __future__ import annotations

import threading
from pathlib import Path

from backpost import frozen, fsutil
from backpost.app_log import _default_data_dir, _say


UPDATE_CHECK_INTERVAL_S = 4 * 3600  # The running app re-checks the feed every 4 h
# The waits after a check or download that failed (at logon the network may not be up yet), for the first, second and
# third failure in a row; from the next one on the 4 h step holds again. PRIVACY.md names these times.
UPDATE_RETRY_S = (60.0, 300.0, 1800.0)
UPDATE_GAME_POLL_S = 30.0  # A check that is due while Rocket League runs waits for its end and asks this often
UPDATE_CHECK_FAILED_TEXT = "Couldn't check for updates. Try again later."  # A failed check, or its failed download
# An automatic install waits for the engine's session close or backup (Api._engine_busy) at most this long in a
# row; a run left in a close state can never hold an update back for good
UPDATE_BUSY_MAX_S = 600.0


class Updater:
    """Velopack updates (design section 8), frozen only. check() runs on a background thread: check, then
    download; a ready update only sets a flag the page polls (no popup, no focus). Each check picks its source
    with update_feed.choose (BACKPOST_UPDATE_FEED, else the local feed folder when it holds an update index, else the
    public GitHub repo when set, else none), so an index that appears later wins at the next check.
    Any error (no feed folder, not installed, network or download failure) is one app log line and no banner.
    The thread checks at start, then every UPDATE_CHECK_INTERVAL_S (sooner after a failure: UPDATE_RETRY_S) until
    `stopped` is set (run() sets it on exit); a found update downloads silently and sets ready as the start check
    does. This thread never checks or downloads while Rocket League runs or its state is unknown; the player's own
    Check for updates (check_now) does. A download that already runs when the game starts goes on to its end
    (GitHub downloads stop when the app exits; local folder copies run in Velopack).
    A version whose install failed stays ready for Home's Restart to update, and the checks go on: a later version
    takes its place."""

    def __init__(self, feed=None, log=_say, env_feed=None, rl_check=None):
        self.feed = str(feed if feed is not None else Path(_default_data_dir()) / "releases")  # UPDATE_FEED
        self.env_feed = env_feed or None  # BACKPOST_UPDATE_FEED as run() read it: always wins, never falls through
        self.log = log
        self.version: str | None = None
        self.applying = False  # An install runs (claim); no finished download replaces its version meanwhile
        # The version whose install failed, in this run or right before this start (failed_update): it gets no
        # automatic try until the next app start (Home's Restart to update still tries it)
        self.failed_version: str | None = None
        self.rl_check = rl_check  # A test injects it; None: app_engine.rl_state
        self._failures = 0  # Automatic checks that failed in a row, a failed download included
        self._game_wait_said = False  # The line of the wait that goes on now is written
        # Guards version, _manager and _info against `applying`: held for the assignments only. Never _lock for
        # these: a check holds that one while the network hangs, and an install must not wait for it
        self._swap_lock = threading.Lock()
        self._manager = None
        self._info = None
        self.checks = 0
        self.downloading: str | None = None  # The found version while its download runs (outside _lock)
        self.check_failed = False  # The last check or its download failed, until the next check (update_status)
        self._download_thread: threading.Thread | None = None  # A download that check_now started
        self._lock = threading.Lock()
        self.stopped = threading.Event()  # set by run() on exit: the re-check timer ends with the app

    def start(self) -> None:
        if frozen.is_frozen():
            threading.Thread(target=self._loop, name="backpost-update-check", daemon=True).start()

    def _loop(self) -> None:
        while self._game_closed():
            wait = UPDATE_CHECK_INTERVAL_S if self.applying else self._after(self.check())
            if self.stopped.wait(wait):
                return

    def _after(self, outcome: str) -> float:
        """Seconds from a check's outcome (check()) to the next one."""
        if outcome == "game":
            return 0.0  # _game_closed holds the next check until the game ends
        self._failures = self._failures + 1 if outcome == "failed" else 0
        if 0 < self._failures <= len(UPDATE_RETRY_S):
            return UPDATE_RETRY_S[self._failures - 1]
        return UPDATE_CHECK_INTERVAL_S

    def _game_up(self) -> bool:
        """Rocket League runs, or its state is unknown. A fresh look: the answer that this process shares can be
        seconds old, and the game starts in them."""
        from backpost import opener
        from backpost.app_engine import rl_state
        with opener.fresh_checks():
            return (self.rl_check or rl_state)() is not False

    def _game_closed(self) -> bool:
        """Waits until Rocket League is closed: True then, False when the app ends first. One log line per wait."""
        while self._game_up():
            if not self._game_wait_said:
                self._game_wait_said = True
                self.log("app: update: the check waits (Rocket League runs)")
            if self.stopped.wait(UPDATE_GAME_POLL_S):
                return False
        self._game_wait_said = False
        return not self.stopped.is_set()

    def stop(self) -> None:
        self.stopped.set()

    def check(self) -> str:
        """The start and periodic check, on the update thread: the check, then the download, both here. "ok",
        "failed" (the check or its download), or "game": Rocket League started meanwhile, so nothing downloads and
        the check runs again after the game."""
        with self._lock:
            if self._game_up():  # Under the lock: a click's check can hold it for as long as the network takes
                return "game"
            found = self._find_locked()
        if not isinstance(found, tuple):
            return "failed" if found == "error" else "ok"
        if self._game_up():
            _, _, stage = found
            if stage is not None:
                stage.cleanup()
            with self._lock:
                self.downloading = None
            return "game"
        return "ok" if self._download(*found) else "failed"

    def _find_locked(self):
        """The check phase, under _lock: "ready", "downloading" (a download already runs), "up_to_date", "none",
        "error", or (manager, info, stage) when a newer version is found; then self.downloading holds its version and
        the caller runs _download outside the lock. A found version that is ready or downloading is never checked
        or downloaded a second time, but one whose install failed is: a later version takes its place, and a feed
        that offers nothing newer withdraws it."""
        from backpost import update_feed
        if self._info is not None and (self.applying or not self.failed()):
            return "ready"
        if self.downloading is not None:
            return "downloading"
        self.check_failed = False
        self.checks += 1
        stage = None
        handed_off = False
        try:  # the choice too: Windows can deny the look into the local folder, and an error would end _loop
            choice = update_feed.choose(self.env_feed, self.feed)
            self.log(f"app: update: check {self.checks} ({update_feed.describe(choice)})")
            kind, where = choice
            if kind == "none":
                return "none"
            if kind == "folder" and not fsutil.is_dir(where):  # only an BACKPOST_UPDATE_FEED folder gets here missing
                self.log(f"app: update feed {where} not found")
                return "none"
            import velopack
            token = None if (self.env_feed and str(self.env_feed).strip()) else ""
            src, stage = update_feed.open_source(choice, token=token)
            manager = velopack.UpdateManager(src)
            info = manager.check_for_updates()
            if info is None:
                self._replace(None, None)
                return "up_to_date"
            if self._info is not None and info.TargetFullRelease.Version == self.version:
                return "ready"  # The failed version again: its package is here
            self.downloading = info.TargetFullRelease.Version
            handed_off = True
            return manager, info, stage
        except Exception as exc:
            self.log(f"app: update check failed: {type(exc).__name__}: {update_feed.redact(str(exc))}")
            self.check_failed = True
            return "error"
        finally:
            if stage is not None and not handed_off:
                stage.cleanup()

    def _replace(self, manager, info) -> bool:
        """Make this downloaded version the ready one (None: none is ready). False, and nothing changes, while an
        install runs: the version it hands over is the one it named in the marker."""
        with self._swap_lock:
            if self.applying:
                return False
            self._manager, self._info = manager, info
            self.version = info.TargetFullRelease.Version if info is not None else None
            return True

    def claim(self) -> bool:
        """Start an install: `applying` is set and the ready version stays as it is until `applying` ends. False
        when none is ready or an install runs already."""
        with self._swap_lock:
            if self.applying or not self.ready():
                return False
            self.applying = True
            return True

    def _stage_and_download(self, manager, info, stage) -> None:
        """Download needed release package(s) into the GitHub staging folder via backpost.tls, then let
        Velopack verify and move them into packages/. Skips downloading when packages/ already holds the
        target full package; falls back to the full package if delta patching fails."""
        full = info.TargetFullRelease
        pending = manager.get_update_pending_restart() if hasattr(manager, "get_update_pending_restart") else None
        if pending is not None and getattr(pending, "FileName", None) == full.FileName:
            manager.download_updates(info)
            return
        deltas = list(getattr(info, "DeltasToTarget", None) or ())
        if deltas and all(stage.has_asset(d.FileName) for d in deltas):
            for delta in deltas:
                stage.download_asset(delta, stop=self.stopped)
            try:
                manager.download_updates(info)
                return
            except Exception as exc:
                if self.stopped.is_set():
                    raise
                self.log(f"app: update delta failed, trying full package: {type(exc).__name__}")
        stage.download_asset(full, stop=self.stopped)
        manager.download_updates(info)

    def _download(self, manager, info, stage=None) -> bool:
        """The download phase, outside _lock (a click answers while it runs). Ready, or one log line on failure and
        check_failed set; either way self.downloading ends (also on an error that is not an Exception). True when it
        is downloaded; during an install of another version it is not ready yet (the next check finds it)."""
        done = ready = False
        try:
            if stage is not None:
                self._stage_and_download(manager, info, stage)
            else:
                manager.download_updates(info)
            done = True
        except Exception as exc:
            from backpost import update_feed
            self.log(f"app: update download failed: {type(exc).__name__}: {update_feed.redact(str(exc))}")
        finally:
            if stage is not None:
                stage.cleanup()
            with self._lock:
                if done:
                    ready = self._replace(manager, info)
                else:
                    self.check_failed = True
                self.downloading = None
        if ready:
            self.log(f"app: update {info.TargetFullRelease.Version} ready")
        return done

    def _downloading_answer(self) -> dict:
        return {"ok": True, "state": "downloading", "version": self.downloading,
                "message": f"Version {self.downloading} is downloading. The bar shows when it is ready."}

    def check_now(self) -> dict:
        """The manual update check (Settings > Help). It answers once the check answers: a found version downloads
        on its own thread (the bar shows when it is ready), and a click while a download runs answers at once.
        _lock serializes it with the periodic check; no download runs under _lock."""
        if not frozen.is_frozen():
            return {"ok": True, "state": "dev", "message": "Updates are off when running from source."}
        with self._lock:
            found = self._find_locked()
            if isinstance(found, tuple):
                self._download_thread = threading.Thread(target=self._download, args=found,
                                                         name="backpost-update-download", daemon=True)
                self._download_thread.start()
                found = "downloading"
            if found == "ready":
                return {"ok": True, "state": "ready", "version": self.version,
                        "message": f"Update {self.version} is ready. Restart to update."}
            if found == "downloading":
                return self._downloading_answer()
            if found == "up_to_date":
                return {"ok": True, "state": "up_to_date", "message": "You are on the latest version."}
            if found == "none":
                return {"ok": True, "state": "none", "message": "No update source is configured."}
            return {"ok": False, "state": "error", "message": UPDATE_CHECK_FAILED_TEXT}

    def ready(self) -> bool:
        return self._info is not None

    def failed(self) -> bool:
        """The downloaded version's install failed (no automatic try until the next start)."""
        return self.failed_version is not None and self.failed_version == (self.version or "")

    def apply(self, restart_args=None) -> str | None:
        """Hand the downloaded update to Velopack's Update.exe, which waits for this process to exit, applies
        it and restarts the app (with `restart_args`, ["--tray"] keeps a window in the tray there). None when
        handed over, else the error (the current version keeps running)."""
        try:
            self._manager.wait_exit_then_apply_updates(self._info, silent=True, restart=True,
                                                       restart_args=restart_args)
            return None
        except Exception as exc:
            from backpost import update_feed
            return f"{type(exc).__name__}: {update_feed.redact(str(exc))}"
