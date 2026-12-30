"""The made-up evening of the replay count tests (test_replay_count.py, test_replay_notice.py), of
test_session_after_cut_close.py and of test_timed_sign_in_limit.py: a player, Rocket League, PsyNet and Backpost's engine on one clock.

The real fetch loop, database and Session answer run. Epic, PsyNet and the downloads are stand-ins: PsyNet lists the
newest 20 matches that were played, seen by Backpost or not, 40 s after their end. Not collected here: no test
function."""
import json
import os
import struct
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from backpost import app, brand, db, epic, psynet, replay_fetch, replay_progress, session_strip

SAVED = "0A1B2C3D4E5F6789ABCDEF0123456789"  # Synthetic MatchGUID written into a minimal .replay header
START = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc).timestamp()
LENGTH_S, LISTED_S = 330, 40


def _replay_bytes(guid: str) -> bytes:
    """Minimal .replay bytes whose MatchGUID subtr_actor parses (keeps public tests free of *.replay fixtures)."""
    def rl_str(text: str) -> bytes:
        raw = text.encode("ascii") + b"\x00"
        return struct.pack("<i", len(raw)) + raw
    props = (rl_str("MatchGUID") + rl_str("StrProperty") + struct.pack("<q", 4 + len(guid) + 1) + rl_str(guid)
             + rl_str("TeamSize") + rl_str("IntProperty") + struct.pack("<qi", 4, 2) + rl_str("None"))
    header = struct.pack("<III", 868, 18, 0) + rl_str("TAGame.Replay_Soccar_TA") + props
    body = struct.pack("<10I", *(0,) * 10)
    return struct.pack("<II", len(header), 0) + header + struct.pack("<II", len(body), 0) + body


class World:
    def __init__(self, folder, monkeypatch):
        self.folder, self.t, self.rl, self.linked, self.in_match = folder, START, False, True, False
        self.engine, self.lines, self.played, self.n = None, [], [], 0
        self.refuse = self.offline = False  # The downloads fail; PsyNet does not answer
        # What happens while a fetch is under way, once each: "sign-in" (before the request goes out), "list" (PsyNet
        # was asked and answers after it), or a number (that many files of the fetch are saved)
        self.meanwhile: dict = {}
        self._failed: Exception | None = None  # What failed in one of them
        self.held: set[str] = set()  # The matches whose file does not come yet
        self._files, self._saved = threading.Condition(), 0
        self.asks = 0  # How often PsyNet was asked for the match list: each is a sign-in
        self.asked_in_game: list[float] = []  # PsyNet was asked while Rocket League ran: never
        self.open_match = None  # (match, last event, playlist, account, reason) with no end event: its row comes later
        self.phase, self.hooks, self.tick = "unknown", [], None  # The live client's phase and end hooks; the overlay
        self.account = {"account_id": "me", "display_name": "P"}
        self.demos, self.logs = folder / "demos", folder / "Logs"
        self.demos.mkdir()
        self.logs.mkdir()
        self.new_folder("data")
        self.t -= 7200  # The evening before Backpost: three matches, then the game closed
        self.open_game()
        self.matches(3)
        self.close_game()
        self.t = START
        monkeypatch.setattr(replay_fetch, "_wall", self.iso)
        monkeypatch.setattr(replay_fetch, "CLOSING", set())
        monkeypatch.setattr(replay_progress, "TRACKER", replay_progress.Tracker(
            wall=lambda: self.t, clock=lambda: self.t))
        monkeypatch.setattr(session_strip, "STATUS_GAP_S", 0.0)
        monkeypatch.setattr(session_strip, "_full", None)  # Every world's first run has the same id and start
        monkeypatch.setattr("backpost.timeutil.now_iso", self.iso)
        monkeypatch.setattr(epic, "session", lambda: {**self.account, "access_token": "t"})
        monkeypatch.setattr(epic, "account", lambda: self.account)
        monkeypatch.setattr(epic, "signed_in", lambda: self.account is not None)
        monkeypatch.setattr(psynet, "version", lambda *_a, **_k: (psynet.GAME_VERSION, "fs"))
        monkeypatch.setattr(psynet, "launch_log", lambda: self.logs / "Launch.log")
        monkeypatch.setattr(psynet, "match_history", self._history)
        monkeypatch.setattr(replay_fetch, "_get", self._get)

    def iso(self, at=None) -> str:
        return datetime.fromtimestamp(self.t if at is None else at, timezone.utc).isoformat(timespec="seconds")

    def new_folder(self, name: str) -> None:
        self.data = self.folder / name
        self.data.mkdir()
        self.con = db.connect(self.data / brand.DB_NAME)
        self.con.execute("PRAGMA synchronous = OFF")  # No test here loses power, and the disk takes 2 s of each file
        self.updated = False  # The game has a version that Backpost does not know
        self.cfg = SimpleNamespace(data_dir=str(self.data), demos_dir=str(self.demos), player_ids=("Epic:me",),
                                   playlists={10, 11, 13}, target_rank=None)

    # ---------------------------------------------------------------- PsyNet
    def _then(self, moment) -> None:
        try:
            self.meanwhile.pop(moment, lambda: None)()
        except Exception as exc:
            self._failed = exc  # The engine logs what its callbacks raise and goes on, so go() raises it for the test
            self.let_go()
            raise

    def _history(self, account_id, *_a, may_sign_in, **_k):
        self.asks += 1
        if self.rl:
            self.asked_in_game.append(self.t)
        self._then("sign-in")
        if not may_sign_in():
            raise psynet.PsyNetError("Rocket League running")
        self._then("list")
        self._saved = 0
        if self.updated:
            raise psynet.GameUpdated("999999.1.1")
        if self.offline:
            raise OSError("no answer")
        listed = [m for m in self.played if m["account"] == account_id and m["end"] + LISTED_S <= self.t]
        return [{"guid": m["guid"], "replay_url": f"https://replays.invalid/{m['guid']}" if m["file"] else "",
                 "start": m["start"], "playlist": m["playlist"],
                 "match": {"MatchGUID": m["guid"], "Playlist": m["playlist"], "RecordStartTimestamp": m["start"],
                           "SecondsPlayed": m["end"] - m["start"], "bNoContest": False}} for m in listed[:-21:-1]]

    def _file_saved(self) -> None:
        """The engine's fetch thread, after each file (and at the end of a fetch)."""
        self._saved += 1
        self._then(self._saved)

    def let_go(self, *guids) -> None:
        """The files of these matches come now; with none named, every held one."""
        with self._files:
            self.held -= set(guids) or set(self.held)
            self._files.notify_all()

    def _get(self, url, dest, **_k):
        with self._files:
            assert self._files.wait_for(lambda: url.rpartition("/")[2] not in self.held, 30), "the file never came"
        if self.refuse:
            raise OSError("download failed: HTTP 503")
        dest.write(b"replay")
        return "saved"

    # ---------------------------------------------------------------- the player
    def go(self, seconds: float, step: float = 5.0) -> None:
        end = self.t + seconds
        while self.t < end:
            self.t = min(end, self.t + step)
            if self.engine is not None:
                self.engine.tick(self.t)
            if self.tick is not None:
                self.tick()
            if self._failed is not None:
                failed, self._failed = self._failed, None
                raise failed

    def start_engine(self, wait: float = 60) -> None:
        self.engine = replay_fetch.ReplayFetcher(self.cfg, self.demos, self.con, log=self.lines.append,
                                                 clock=lambda: self.t)
        self.engine._next_timer = self.t + replay_fetch.STARTUP_DELAY_S
        self.engine.in_match, self.engine.rl_running = (lambda: self.in_match), (lambda: self.rl)
        self.engine.live_up = lambda: self.rl and self.linked
        self.engine.on_saved = self._file_saved
        self.engine.rl_started = lambda: self.opened if self.rl else None
        self.go(wait)

    def stop_engine(self) -> None:
        self.engine = None

    def open_game(self, menu: float = 60) -> None:
        log = self.logs / "Launch.log"
        if log.exists():
            log.rename(self.logs / f"Launch-backup-{self.t:.0f}.log")
        self.rl, self.opened, self.phase = True, self.t, "menu"
        self._touch_log()
        self.go(menu)

    def close_game(self, wait: float = 60) -> None:
        self._touch_log()
        self.rl, self.phase = False, "unknown"
        if self.engine is not None:
            self._lost()
        self.go(wait, step=1.0)

    def _touch_log(self) -> None:
        (self.logs / "Launch.log").write_text("Log: Log file open\n", encoding="utf-8")
        os.utime(self.logs / "Launch.log", (self.t, self.t))

    def match(self, *, playlist=11, winner=0, account="me", players=True, left=False, rejoin=False, late_end=0.0,
              row=True, file=True, guid=None, engine_stops=False, crash=None, menu=LISTED_S) -> str:
        """One match, then `menu` s in the menu; what Session says at its end ("" for nothing, with no engine and with
        an overlay, whose tests read the notices). A match that the player left gets its ledger row with the next one
        or when the game closes, or none (`row` False), as the live client does for a leave before the kickoff
        (test_match_ledger.py) or an account not in player_ids. `players` False writes an empty Players list (left in
        the first 5 s before players appeared). `rejoin`: leave mid-match, go to menu, rejoin and finish. `late_end`:
        leave early, then receive MatchEnded that many seconds later. `crash()`: closes and opens the game inside the
        match; the player then rejoins it and finishes it."""
        self.n += 1
        guid, start, sees, said = guid or f"{self.n:032d}", self.t + 20, self.engine is not None, ""
        state = {"Game": {"PlaylistId": playlist}, "Players": [{"PrimaryId": f"Epic|{account}|0"}] if players else []}
        self.go(20)
        if sees:
            self._event(guid, "UpdateState", state)
            self._lost()
        self.in_match, self.phase = True, "live"
        self.go(LENGTH_S / 2)
        if sees:
            self._event(guid, "UpdateState", state)
        if sees and (rejoin or crash):  # Out of the match, then into it again to finish it
            self.in_match, self.phase = False, "menu"
            if crash:
                self.open_match = guid, self.t, playlist, account, "game_exited"
                crash()
            else:
                self.go(10)
            self.in_match, self.phase = True, "live"
            self.go(LENGTH_S / 2)
            self._event(guid, "UpdateState", state)
        else:
            if engine_stops:
                self.open_match = guid, self.t, playlist, account, "engine_restart"
                self.stop_engine()
            self.go(20 if engine_stops else LENGTH_S / 2)
        self.in_match = False
        if winner != -1:
            self.played.append({"guid": guid, "start": start, "end": self.t, "playlist": playlist, "account": account,
                                "file": file and playlist != 6})
        if self.engine is not None and left:  # Rocket League sends no end to a player who left (or sends it late)
            self._event(guid, "UpdateState", state)
            self.phase = "menu"
            if late_end > 0:
                self.go(late_end, step=1.0)
                self._event(guid, "MatchEnded", {"WinnerTeamNum": winner})
                if row:
                    self._ledger(guid, self.t, playlist, account, None, "abandoned", "owner_left")
                for hook in self.hooks:
                    hook(SimpleNamespace(match_guid=guid, playlist_id=playlist, owner_team=0, player_count=4))
            else:
                self.open_match = (guid, self.t, playlist, account, "owner_left") if row else None
        elif self.engine is not None:
            self._event(guid, "MatchEnded", {"WinnerTeamNum": winner})
            if row:
                self._ledger(guid, self.t, playlist, account, 1, "abandoned" if winner == -1 else "win", None)
            for hook in self.hooks:  # The phase stays the match's until every hook ran, as LiveClient does it
                hook(SimpleNamespace(match_guid=guid, playlist_id=playlist, owner_team=0, player_count=4))
            self.phase = "ended"
            if self.tick is None:
                said = (self.session() or {"text": ""})["text"]
        self.go(menu / 2)
        self.phase = "menu"
        self.go(menu / 2)
        return said

    def _lost(self) -> None:
        """The next match, or the game's close, stores the open match as lost, as live._abandon_orphan and
        live.link_down do."""
        if self.open_match is not None:
            guid, at, playlist, account, reason = self.open_match
            self.open_match = None
            self._ledger(guid, at, playlist, account, None, "abandoned", reason)

    def _ledger(self, guid, at, playlist, account, won, outcome, reason) -> None:
        db.insert_match(self.con, guid, self.iso(at), "2v2", playlist, 2, 1, won, outcome, "rules", f"Epic:{account}",
                        end_reason=reason, end_json="{}" if reason else None)
        self.con.commit()

    def _event(self, guid, event, data) -> None:
        db.insert_live_event(self.con, guid, self.t, event, json.dumps({"MatchGuid": guid, **data}), "stats_api")
        self.con.commit()

    def matches(self, count: int, **more) -> list[str]:
        return [self.match(**more) for _ in range(count)]

    def save_in_game(self) -> None:
        """The player saves SAVED's replay in Match History: the game gives the file a name of its own."""
        file = self.demos / "0123456789ABCDEF0123456789ABCDEF.replay"
        file.write_bytes(_replay_bytes(SAVED))
        os.utime(file, (self.t, self.t))

    # ---------------------------------------------------------------- the pages
    def session(self) -> dict | None:
        """The count on the Session page's Playing now card."""
        self.con.commit()
        return app.session_detail(self.con, self._run(), self.data / "reports", self.cfg, rl_up=lambda: self.rl,
                                  now=datetime.fromtimestamp(self.t, timezone.utc))["waiting"]

    def _run(self) -> int:
        return self.con.execute("SELECT MAX(id) FROM rl_sessions").fetchone()[0]

    def again(self, sid: int | None = None) -> str:
        """The strip's line about the game's next start, as the closing Session page of that run (None: the last one)
        reads it."""
        assert replay_progress.TRACKER.flush()
        run = session_strip.run_of(self.con, self._run() if sid is None else sid)
        return session_strip.progress_of(self.con, run, session_strip.shown_state(run, lambda: self.rl), self.cfg,
                                         follow=True, wall=self.t, clock=self.t)[1]["again"]

    def close_lines(self) -> list[str]:
        return [line for line in self.lines if line.startswith("replays: count")]
