"""Record the raw Stats API stream of ranked matches.

The live thread only enqueues (`put`, `mark`); one writer thread owns every file. One JSONL per match:
header `{kind: "header", v: 1, match_guid, playlist, owner_ids, started_wall, backpost_sha, stats_port}`, frames
`{t, w, raw}` (t seconds from the first recorded line, raw verbatim), markers `{t, w, kind: "open"|"close"}`, trailer
`{kind: "end", reason, messages}` (a ws drop only writes markers; a recording ends on a new GUID, the end grace,
RL exit or stop). Written as `<stem>.jsonl.part` (flushed at least once a second, so a crash leaves
it playable), gzipped to `<stem>.jsonl.gz` at the end; stem `<YYYY-MM-DD HH-MM> <playlist> <GUID>`."""
from __future__ import annotations

import gzip
import json
import os
import queue
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from backpost.guids import safe_guid, safe_label

RECORD_PLAYLISTS = frozenset({10, 11, 13})  # Ranked only
KEEP = 200            # finished recordings kept (a stem with a .golden.json is never pruned)
PREROLL_S = 10.0      # lines kept before a match's first MatchGuid (empty-guid frames like PlayerLeft)
END_GRACE_S = 30.0    # a recording ends this long after the match's end event
FLUSH_S = 1.0         # the .part file is flushed at least this often
QUEUE_MAX = 20000     # frames beyond this many unwritten ones are dropped (counted, logged once at stop)
BUFFER_MAX = 20000    # lines buffered for a match whose playlist / owner is still unknown
POLL_S = 0.25


class StreamState(NamedTuple):
    """The live state after `_handle`, as the stream writer needs it. `info` is constant per client:
    {"owner_ids": [...], "backpost_sha": str, "stats_port": int}."""
    match_guid: str | None
    playlist: int | None
    owner_seen: bool
    ended_seen: bool
    info: dict


class _Recording:
    def __init__(self, guid: str):
        self.guid = guid
        self.lines: list[tuple] = []   # (mono, wall, raw or None, marker kind or None) until the file opens
        self.t0: float | None = None
        self.wall0: float | None = None
        self.fh = None
        self.part: Path | None = None
        self.stem: str | None = None
        self.messages = 0
        self.skip = False              # not recorded (playlist outside RECORD_PLAYLISTS, or too long unknown)
        self.ended_at: float | None = None
        self.playlist: int | None = None
        self.owner_seen = False
        self.info: dict = {}


class StreamWriter:
    """`put(raw, mono, wall, state)` per Stats API message and `mark(kind, mono, wall)` at socket open/close
    only enqueue; the writer thread does all disk I/O. `stop()` drains, finishes the file and joins the writer."""

    def __init__(self, folder, keep: int = KEEP):
        self.dir = Path(folder)
        self.keep = int(keep)
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._in = 0        # written by the caller's thread only
        self._out = 0       # written by the writer thread only
        self._dropped = 0   # caller's thread only
        self._stopped = False
        self._reported: set[str] = set()
        self._preroll: deque = deque()
        self._cur: _Recording | None = None
        self._done: str | None = None   # guid of the last finished recording (its later lines are pre-roll)
        self._last_flush = time.monotonic()
        self._dirty = False
        self._thread = threading.Thread(target=self._run, name="backpost-livestream", daemon=True)
        self._thread.start()

    # ---------- caller's thread: enqueue only ----------

    def put(self, raw, mono: float, wall: float, state) -> None:
        if self._stopped:
            return
        if self._in - self._out >= QUEUE_MAX:
            self._dropped += 1
            return
        self._in += 1
        self._q.put(("frame", raw, mono, wall, state))

    def mark(self, kind: str, mono: float, wall: float) -> None:
        if not self._stopped:
            self._q.put(("mark", kind, mono, wall, None))

    def end(self, reason: str = "rl_exit") -> None:
        """Rocket League exited: finish the current recording (a ws 'close' alone never does)."""
        if not self._stopped:
            self._q.put(("end", reason, None, None, None))

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._q.put(("stop", None, None, None, None))
        self._thread.join()
        if self._dropped:
            print(f"live-stream: dropped {self._dropped} frames (writer queue full)", flush=True)

    # ---------- writer thread ----------

    def _report(self, where: str, exc: BaseException) -> None:
        key = f"{where}:{type(exc).__name__}"
        if key not in self._reported:
            self._reported.add(key)
            print(f"live-stream: {where} error {type(exc).__name__}: {exc}", flush=True)

    def _clean_tmp(self) -> None:
        """A failed finish may leave *.jsonl.gz.tmp; this writer is the folder's only one, so none is live."""
        try:
            stale = [p for p in self.dir.glob("*.jsonl.gz.tmp") if p.is_file()]
        except OSError as exc:
            self._report("cleanup", exc)
            return
        for path in stale:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                self._report("cleanup", exc)

    def _run(self) -> None:
        self._clean_tmp()
        while True:
            cur = self._cur
            timeout = POLL_S if (cur is not None and (cur.ended_at is not None or self._dirty)) else None
            try:
                item = self._q.get(timeout=timeout)
            except queue.Empty:  # silent: no item this poll
                item = None
            if item is not None and item[0] == "stop":
                try:
                    self._finish("exit")
                except Exception as exc:
                    self._report("finish", exc)
                return
            try:
                if item is not None:
                    if item[0] == "frame":
                        self._out += 1
                        self._frame(*item[1:])
                    elif item[0] == "end":
                        self._finish(item[1])
                    else:
                        self._mark(*item[1:4])
                self._timers(item is None)
            except Exception as exc:
                self._report("writer", exc)

    def _timers(self, idle: bool) -> None:
        now = time.monotonic()
        cur = self._cur
        if cur is not None and cur.ended_at is not None and now - cur.ended_at >= END_GRACE_S:
            self._finish("ended")
        elif self._dirty and (idle or now - self._last_flush >= FLUSH_S) and cur is not None and cur.fh:
            cur.fh.flush()
            self._dirty = False
            self._last_flush = now

    def _add_preroll(self, entry: tuple) -> None:
        self._preroll.append(entry)
        while self._preroll and entry[0] - self._preroll[0][0] > PREROLL_S:
            self._preroll.popleft()

    def _mark(self, kind: str, mono: float, wall: float) -> None:
        entry = (mono, wall, None, kind)
        if self._cur is None:
            self._add_preroll(entry)
            return
        self._line(self._cur, entry)  # A ws drop is not a match end; after the reconnect frames append here

    def _frame(self, raw, mono: float, wall: float, state) -> None:
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8", "replace")
        entry = (mono, wall, raw, None)
        guid = state.match_guid if state is not None else None
        cur = self._cur
        if cur is not None and guid != cur.guid:
            self._finish("new_match")
            cur = None
        if cur is None:
            if not guid or guid == self._done:
                self._add_preroll(entry)
                return
            cur = self._cur = _Recording(guid)
            cur.lines = [e for e in self._preroll if mono - e[0] <= PREROLL_S]
            self._preroll.clear()
        cur.playlist = state.playlist if state.playlist is not None else cur.playlist
        cur.owner_seen = cur.owner_seen or bool(state.owner_seen)
        cur.info = state.info or cur.info
        if state.ended_seen and cur.ended_at is None:
            cur.ended_at = time.monotonic()
        self._line(cur, entry)

    def _line(self, cur: _Recording, entry: tuple) -> None:
        if cur.skip:
            return
        if cur.fh is None:
            cur.lines.append(entry)
            if cur.playlist is not None and cur.playlist not in RECORD_PLAYLISTS:
                cur.skip, cur.lines = True, []
            elif cur.playlist is not None and cur.owner_seen:
                self._open(cur)
            elif len(cur.lines) > BUFFER_MAX:
                cur.skip, cur.lines = True, []
            return
        self._write(cur, entry)

    def _open(self, cur: _Recording) -> None:
        cur.t0, cur.wall0 = cur.lines[0][0], cur.lines[0][1]
        # The name takes the checked id and label; the header below keeps the raw values
        cur.stem = (f"{datetime.fromtimestamp(cur.wall0).strftime('%Y-%m-%d %H-%M')} {safe_label(cur.playlist)} "
                    f"{safe_guid(cur.guid) or 'noid'}")
        self.dir.mkdir(parents=True, exist_ok=True)
        cur.part = self.dir / f"{cur.stem}.jsonl.part"
        cur.fh = open(cur.part, "w", encoding="utf-8", newline="\n")
        info = cur.info or {}
        cur.fh.write(json.dumps({"kind": "header", "v": 1, "match_guid": cur.guid, "playlist": cur.playlist,
                                 "owner_ids": list(info.get("owner_ids") or []), "started_wall": cur.wall0,
                                 "backpost_sha": info.get("backpost_sha"), "stats_port": info.get("stats_port")})
                     + "\n")
        lines, cur.lines = cur.lines, []
        for entry in lines:
            self._write(cur, entry)

    def _write(self, cur: _Recording, entry: tuple) -> None:
        mono, wall, raw, kind = entry
        line = {"t": round(max(0.0, mono - cur.t0), 3), "w": round(wall, 3)}
        if raw is not None:
            line["raw"] = raw
            cur.messages += 1
        else:
            line["kind"] = kind
        cur.fh.write(json.dumps(line) + "\n")
        self._dirty = True

    def _finish(self, reason: str) -> None:
        cur, self._cur = self._cur, None
        if cur is None:
            return
        self._done = cur.guid
        self._dirty = False
        if cur.fh is None:
            return  # never opened: not ranked, or the owner was never seen
        cur.fh.write(json.dumps({"kind": "end", "reason": reason, "messages": cur.messages}) + "\n")
        cur.fh.close()
        gz = self.dir / f"{cur.stem}.jsonl.gz"
        tmp = self.dir / f"{cur.stem}.jsonl.gz.tmp"
        try:
            with open(cur.part, "rb") as src, gzip.open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, gz)
            cur.part.unlink()
        except OSError as exc:  # Keep the complete .part (playable), drop the half-written .gz.tmp
            try:
                tmp.unlink(missing_ok=True)
            except OSError:  # silent: the tmp name is not a file (e.g. a directory): nothing of ours to delete
                pass  # the tmp name is not a file (e.g. a directory): nothing of ours to delete
            self._report("finish", exc)
            return
        self._prune()

    def _prune(self) -> None:
        """Keep the newest `keep` recordings without a golden; the oldest go (stream and its .replay copy)."""
        suffix, part = ".jsonl.gz", ".jsonl.part"
        stems = sorted({p.name[:-len(suffix)] for p in self.dir.glob(f"*{suffix}")}
                       | {p.name[:-len(part)] for p in self.dir.glob(f"*{part}")})  # Stranded .parts age out
        loose = [s for s in stems if not (self.dir / f"{s}.golden.json").exists()]
        for stem in loose[:max(0, len(loose) - self.keep)]:
            for name in (f"{stem}{suffix}", f"{stem}{part}", f"{stem}.replay"):
                try:
                    (self.dir / name).unlink(missing_ok=True)
                except OSError as exc:
                    self._report("prune", exc)
