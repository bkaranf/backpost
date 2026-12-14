"""Suspend heavy CLI process trees while Rocket League is running. The engine guards no command of its own any
more."""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from backpost import timeutil, winjob


# Game probe timing (moved from the deleted supervisor).
POLL_SECONDS = 0.25
PROBE_STALE_SECONDS = 2.0
RESUME_SECONDS = 60.0
LOG_MAX_BYTES = 5 * 1024 * 1024  # game-guard.jsonl above this is renamed to game-guard.jsonl.1 before an append


def game_running() -> bool:
    """Use the actual RocketLeague.exe process check from Backpost."""
    from backpost import opener

    # An empty inventory (enumeration failure) cannot establish that the game is absent: raise.
    return opener.rl_process_running(strict=True)


class _GameProbe:
    """A stuck process enumeration cannot block the supervisor's cancellation."""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread = None
        self._answer = None
        self._answered_at = None
        self._started_at = None
        self._stop = threading.Event()

    def _query(self):
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                answer = bool(game_running())
                reason = "game running" if answer else ""
            except Exception as exc:
                answer, reason = True, "game probe failed: " + type(exc).__name__
            with self._lock:
                self._answer = (answer, reason)
                self._answered_at = time.monotonic()
            # Refresh more frequently than the supervisor consumes answers so
            # ordinary scheduler jitter cannot make every answer stale.
            self._stop.wait(max(0.0, POLL_SECONDS / 2 - (time.monotonic() - started)))

    def read(self):
        now = time.monotonic()
        with self._lock:
            answer, answered = self._answer, self._answered_at
            thread, started = self._thread, self._started_at
            if thread is None:
                self._started_at = now
                self._thread = threading.Thread(target=self._query, daemon=True,
                                                name="sim-game-probe")
                self._thread.start()
            if answer is not None and now - answered <= PROBE_STALE_SECONDS:
                return answer
            if started is None or (answer is None and now - started <= PROBE_STALE_SECONDS):
                return None, "game probe pending"
            return True, "game probe stale"

    def close(self):
        self._stop.set()


class _Job:
    """Windows job with descendant ownership and native process suspension."""

    def __init__(self):
        from ctypes import wintypes

        self.kernel32 = k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.ntdll = ctypes.WinDLL("ntdll")
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        for name in ("NtSuspendProcess", "NtResumeProcess"):
            fn = getattr(self.ntdll, name)
            fn.argtypes = [wintypes.HANDLE]
            fn.restype = ctypes.c_long
        self.handle = winjob.create()

    def attach(self, child):
        winjob.assign(self.handle, int(child._handle))

    def pids(self):
        return winjob.pids(self.handle)

    def change(self, suspend):
        fn = self.ntdll.NtSuspendProcess if suspend else self.ntdll.NtResumeProcess
        count = 0
        # Suspend the inventory, then enumerate again: a process can spawn a
        # descendant between the first inventory and its own suspension.
        changed = set()
        while True:
            pending = set(self.pids()) - changed
            if not pending:
                return count
            for pid in pending:
                handle = self.kernel32.OpenProcess(0x0800, False, pid)  # SUSPEND_RESUME
                if not handle:
                    error = ctypes.get_last_error()
                    if error == 87:  # process exited after enumeration
                        changed.add(pid)
                        continue
                    raise ctypes.WinError(error)
                try:
                    status = fn(handle)
                    if status < 0 and status != -1073741558:  # STATUS_PROCESS_IS_TERMINATING
                        raise OSError(f"native process suspension failed: NTSTATUS {status:#x}")
                    if status >= 0:
                        count += 1
                    changed.add(pid)
                finally:
                    self.kernel32.CloseHandle(handle)
            if not suspend:
                return count

    def terminate(self):
        if self.handle:
            winjob.terminate(self.handle)

    def close(self):
        if self.handle:
            winjob.close(self.handle)
            self.handle = None


class GameGuard:
    def __init__(self, argv, *, probe=None, clock=time.monotonic, poll_s=0.5,
                 resume_s=RESUME_SECONDS, log_path=None,
                 suspend=None, resume=None, env=None, command=None):
        self.argv = list(argv)
        self.command = command or self.argv[0]  # the name in the log records (the tool passes its own)
        self.probe, self.clock = probe, clock
        self.poll_s, self.resume_s = poll_s, resume_s
        self.log_path = Path(log_path) if log_path is not None else None
        self.env = dict(os.environ if env is None else env)
        self.env["BACKPOST_GUARDED"] = "1"
        self.child_pid = None
        self._child = self._job = self._monitor = None
        self._suspend = suspend or self._suspend_job
        self._resume = resume or self._resume_job
        self._paused = False
        self._absent_since = None
        self._stopped = threading.Event()
        self._lock = threading.RLock()

    def _suspend_job(self):
        return self._job.change(True)

    def _resume_job(self):
        return self._job.change(False)

    def tick(self, now):
        if self.probe is None:
            if self._monitor is None:
                self._monitor = _GameProbe()
            running, _ = self._monitor.read()
            if running is None:
                self._absent_since = None
                return None  # first inventory is pending; stale answers fail closed
        else:
            running = self.probe()
        event = None
        if running:
            self._absent_since = None
            if not self._paused:
                processes = self._suspend()
                self._paused, event = True, "pause"
        elif self._paused:
            if self._absent_since is None:
                self._absent_since = now
            if now - self._absent_since >= self.resume_s:
                processes = self._resume()
                self._paused, event = False, "resume"
                self._absent_since = None
        if event:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._cap_log()
                with self.log_path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(json.dumps(dict(time=now, ts=timeutil.now_iso(), event=event,
                                                 command=self.command, child_pid=self.child_pid,
                                                 processes=processes)) + "\n")
            except OSError as exc:  # A failed log write never ends run() (its finally kills the job)
                kind = type(exc).__name__
                reported = self.__dict__.setdefault("_log_errors", set())
                if kind not in reported:
                    reported.add(kind)
                    print(f"game-guard log not written: {kind}: {exc}", flush=True)
            print("paused: Rocket League running" if event == "pause" else "resumed", flush=True)
        return event

    def _cap_log(self):
        """A log larger than LOG_MAX_BYTES becomes <name>.1 (replacing an older one) before the append. A
        failed rename is reported once per error type and the append goes to the old file. Never raises."""
        try:
            if self.log_path.is_file() and self.log_path.stat().st_size > LOG_MAX_BYTES:
                os.replace(self.log_path, str(self.log_path) + ".1")
        except OSError as exc:
            kind = "cap " + type(exc).__name__
            reported = self.__dict__.setdefault("_log_errors", set())
            if kind not in reported:
                reported.add(kind)
                print(f"game-guard log not capped: {type(exc).__name__}: {exc}", flush=True)

    def terminate(self):
        self._stopped.set()
        with self._lock:
            if self._job is not None:
                self._job.terminate()

    def run(self) -> int:
        if os.name != "nt":
            raise OSError("GameGuard process supervision requires Windows")
        if self.log_path is None:
            from backpost import config
            try:
                from backpost import playback  # Under playback the log stays in the sandbox
                if playback.active():
                    logs = playback.root() / "logs"
                else:
                    logs = Path(config.load("config.yaml").data_dir) / "logs"
                self.log_path = logs / "game-guard.jsonl"
            except config.ConfigError as exc:
                print(exc)
                return 2
        try:
            with self._lock:
                if self._stopped.is_set():
                    return 1
                self._job = _Job()
                # Attach before any child code runs, so even immediate descendants
                # inherit the job. Popen closes the initial thread handle; resume
                # the initial process through ntdll after assignment.
                self._child = subprocess.Popen(self.argv, env=self.env, creationflags=0x4)
                self.child_pid = self._child.pid
                self._job.attach(self._child)
                self._job.change(False)
            while self._child.poll() is None:
                with self._lock:
                    if self._stopped.is_set():
                        break
                    self.tick(self.clock())
                self._stopped.wait(self.poll_s)
            return self._child.wait()
        except KeyboardInterrupt:  # silent: Ctrl+C: terminate and exit 130
            self.terminate()
            return 130
        finally:
            with self._lock:
                if self._monitor is not None:
                    self._monitor.close()
                if self._job is not None:
                    self._job.close()
                    self._job = None
                if self._child is not None:
                    # Assignment can fail; that child still needs explicit cleanup.
                    if self._child.poll() is None:
                        self._child.kill()
                    self._child.wait()
