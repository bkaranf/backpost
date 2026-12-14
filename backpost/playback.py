"""Playback of a recorded ranked match into a sandboxed real engine.

`python -m backpost playback <GUID|path>` builds a sandbox under `<data_dir>\\playback\\<GUID>-<stamp>\\`, serves the
stream recording's raw Stats API frames on a local websocket (a fake Stats API) and runs `python -m backpost` there with
BACKPOST_PLAYBACK=1. Every engine switch is gated on `active()`: with the env unset nothing here runs. Playback never
contacts Epic, PsyNet or ballchasing and never writes the owner's DB or reports.
`playback --diff-all` replays every recording with a golden, each in its own fresh tmp, and reports the drift grouped by
leaf path. `playback --accept-all` backs up and re-accepts only the drifted goldens, then re-verifies each one."""
from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from backpost import brand
from backpost.logutil import warn

ENV = "BACKPOST_PLAYBACK"
ROOT_ENV = "BACKPOST_DATA_ROOT"
REAL_STATS_PORT = 49124  # Rocket League's Stats API port: never served by playback
RL_TCP_PORT = 49123  # Rocket League's Stats API TCP Port (DefaultStatsAPI.ini): free_port never picks it
DEFAULT_PORT = 45180  # preferred fake Stats API port (below 49152, outside world ports); free_port falls back if excluded
OS_PORT_TRIES = 20  # free_port: OS-assigned ports to try before it gives up
PROCESS_WAIT_S = 300.0  # after the replay copy: how long the CLI waits for the engine to store the game
PIPE_SUFFIX = "-playback"

connected = False  # set by live.LiveClient._set_connected under playback; opener.rl_running/rl_foreground return it


class PlaybackRefused(Exception):
    """Playback would touch the real game's port or the owner's data, or the recording is not the owner's."""


def active() -> bool:
    """The engine runs under playback (env BACKPOST_PLAYBACK=1)."""
    return os.environ.get(ENV) == "1"


def root() -> Path:
    """The sandbox under playback: BACKPOST_DATA_ROOT when set, else the engine's cwd."""
    folder = os.environ.get(ROOT_ENV)
    return Path(folder) if folder else Path.cwd()


def _same(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, ValueError):  # silent: an unresolvable path is not the same path
        return False


def guard() -> None:
    """Under playback the engine refuses the owner's real data root (settings.json's folder or the default, never
    BACKPOST_DATA_ROOT) as its cwd, and a sandbox config on the real Stats API port. No-op when not active."""
    if not active():
        return None
    from backpost import frozen
    if _same(Path.cwd(), frozen.real_data_root()):
        raise PlaybackRefused(f"playback: refusing to run on the owner's data root {Path.cwd()}")
    try:
        from backpost import config
        port = config.load(Path.cwd() / "config.yaml").stats_port
    except Exception:  # silent: the engine reports a config error itself
        return None  # the engine reports a config error itself
    if port == REAL_STATS_PORT:
        raise PlaybackRefused(f"playback: refusing stats_port {port} (Rocket League's Stats API)")
    return None


# ---------------------------------------------------------------- recordings
def _stem(path: Path) -> str:
    name = path.name
    for suffix in (".jsonl.gz", ".jsonl.part", ".jsonl"):
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return path.stem


def paired_replay(path) -> Path:
    """`<stem>.replay` beside the recording (the stream writer copies it there once the match is analysed)."""
    path = Path(path)
    return path.with_name(_stem(path) + ".replay")


def read(path) -> tuple[dict, list[dict]]:
    """(header, timed entries) of a stream recording (.jsonl.gz, or a crash .part whose torn last line is skipped)."""
    path = Path(path)
    opener = gzip.open if path.name.endswith(".gz") else open
    header: dict = {}
    entries: list[dict] = []
    with opener(path, "rt", encoding="utf-8") as fh:
        try:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:  # silent: a torn line at a crash
                    continue  # a torn line at a crash
                if not isinstance(item, dict):
                    continue
                if item.get("kind") == "header":
                    header = item
                elif item.get("kind") == "end":
                    continue
                elif "t" in item and ("raw" in item or item.get("kind") in ("open", "close")):
                    entries.append(item)
        except (EOFError, OSError):  # silent: a truncated gzip: play what was read
            pass  # a truncated gzip: play what was read
    if not header:
        raise ValueError(f"{path}: no recording header")
    return header, entries


def find(target, data_dir) -> Path:
    """A recording path, or the newest recording of match GUID `target` in <data_dir>\\live-streams."""
    path = Path(target)
    if path.is_file():
        return path
    folder = Path(data_dir) / "live-streams"
    hits = [p for p in folder.glob(f"*{target}*") if p.name.endswith((".jsonl.gz", ".jsonl.part"))] \
        if folder.is_dir() else []
    if not hits:
        raise FileNotFoundError(f"no recording for {target} in {folder}")
    return max(hits, key=lambda p: (p.name.endswith(".gz"), p.stat().st_mtime))


def check(header: dict, port: int, player_ids=None, real_port=None) -> None:
    """The refusals: Rocket League's ports (49124 WebPort, 49123 TCP Port), the real config's port, a recording whose
    owner ids are not ours."""
    if int(port) == REAL_STATS_PORT:
        raise PlaybackRefused(f"playback: port {port} is Rocket League's Stats API port")
    if int(port) == RL_TCP_PORT:
        raise PlaybackRefused(f"playback: port {port} is Rocket League's Stats API TCP port")
    if real_port and int(port) == int(real_port):
        raise PlaybackRefused(f"playback: port {port} is the real config's stats_port")
    if player_ids is not None:
        owners = {str(i) for i in header.get("owner_ids") or []}
        if not owners & {str(i) for i in player_ids}:
            raise PlaybackRefused("playback: the recording's owner ids do not match config player_ids")


# ---------------------------------------------------------------- local port
def _bind_error(port: int) -> OSError | None:
    """None when 127.0.0.1:`port` binds now (the probe socket closes again), else the bind's error."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", int(port)))
        except OSError as exc:  # WinError 10013: excluded at this boot; 10048: in use
            return exc
    return None


def free_port(preferred=(DEFAULT_PORT,), avoid=()) -> int:
    """A TCP port that binds on 127.0.0.1 now: the first of `preferred` that binds, else one the OS assigns
    (bind port 0). Never Rocket League's Stats API ports (49123, 49124) and never a port in `avoid` (the owner's
    stats_port). Windows excludes TCP port ranges inside the dynamic range 49152-65535 at each boot (Hyper-V,
    WinNAT: `netsh int ipv4 show excludedportrange protocol=tcp`), so every preferred port can fail to bind.
    Raises OSError only when no port binds at all. The port is free when probed; the caller binds it next."""
    skip = {REAL_STATS_PORT, RL_TCP_PORT, *(int(p) for p in avoid if p)}
    tried = []
    for port in preferred:
        if int(port) in skip:
            continue
        error = _bind_error(port)
        if error is None:
            return int(port)
        tried.append(f"{port} {getattr(error, 'winerror', None) or error.errno}")
    for _ in range(OS_PORT_TRIES):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))  # an OSError here means no local port at all: the caller reports it
            port = int(probe.getsockname()[1])
        if port not in skip:
            return port
        tried.append(f"{port} skipped")
    raise OSError(f"no free local port: {', '.join(tried[:12])}")


# ---------------------------------------------------------------- server
class Server:
    """A fake Stats API on 127.0.0.1:`port` that plays the recording once, across reconnects (close markers are
    real closes); the connection and the server close at the stream end (`done`)."""

    def __init__(self, entries: list[dict], speed: float, gap_cap: float):
        self.entries, self.speed, self.gap_cap = entries, float(speed), float(gap_cap)
        self.cursor = 0
        self.sent = 0
        self.done = threading.Event()
        self._halt = threading.Event()
        self._lock = threading.Lock()
        self._ws = None
        self._thread = None
        self.port = 0

    def _delay(self, prev_t, t) -> float:
        if prev_t is None:
            return 0.0
        return max(0.0, min((float(t) - float(prev_t)) / self.speed, self.gap_cap))

    def _handler(self, ws) -> None:
        with self._lock:  # one connection plays at a time (a second one waits for the first to end)
            prev_t, due = None, time.monotonic()
            while self.cursor < len(self.entries) and not self._halt.is_set():
                item = self.entries[self.cursor]
                if item.get("kind") == "open":
                    self.cursor += 1
                    prev_t = item.get("t")
                    continue
                due += self._delay(prev_t, item.get("t"))
                prev_t = item.get("t")
                if self._halt.wait(max(0.0, due - time.monotonic())):
                    return
                self.cursor += 1
                if item.get("kind") == "close":
                    if self.cursor < len(self.entries):
                        return  # Rocket League closed here; the engine's next connection resumes
                    break
                try:
                    ws.send(item["raw"])
                except Exception:  # silent: the engine went away; the next connection resumes from here
                    return  # the engine went away; the next connection resumes from here
                self.sent += 1
            if self.cursor >= len(self.entries) and not self.done.is_set():
                self.done.set()
                threading.Thread(target=self._shutdown, name="backpost-playback-stop", daemon=True).start()

    def start(self, port: int) -> "Server":
        from websockets.sync.server import serve as ws_serve
        self._ws = ws_serve(self._handler, "127.0.0.1", int(port), compression=None, max_size=None,
                            ping_interval=None)
        self.port = int(self._ws.socket.getsockname()[1])
        self._thread = threading.Thread(target=self._ws.serve_forever, name="backpost-playback", daemon=True)
        self._thread.start()
        return self

    def _shutdown(self) -> None:
        try:
            self._ws.shutdown()
        except Exception:  # silent: cleanup: server shutdown
            pass

    def wait(self, timeout=None) -> bool:
        return self.done.wait(timeout)

    def stop(self) -> None:
        """End the stream and the server (idempotent)."""
        self._halt.set()
        if self._ws is not None:
            self._shutdown()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5.0)


def serve(recording, port: int, speed: float = 1.0, gap_cap: float = 5.0, player_ids=None,
          real_port=None) -> Server:
    """Serve `recording` (a stream recording .jsonl.gz / .jsonl.part) on 127.0.0.1:`port` (0 = ephemeral, see `.port`): raw
    frames verbatim, waiting min(gap / speed, gap_cap) between entries. Raises PlaybackRefused (see check)."""
    if float(speed) <= 0 or float(gap_cap) < 0:
        raise ValueError("playback: speed must be > 0 and gap_cap >= 0")
    header, entries = read(recording)
    check(header, port, player_ids, real_port)
    return Server(entries, speed, gap_cap).start(port)


# ---------------------------------------------------------------- sandbox
def _copy_db(src: Path, dst: Path, guid: str) -> None:
    """sqlite backup of the owner DB into the sandbox, minus this match's rows (so it is new to the engine)."""
    from backpost.backup import readonly_uri
    source = sqlite3.connect(readonly_uri(src), uri=True)  # A # ? or % in the path stays path
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        source.close()
    try:
        tables = [r[0] for r in target.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        cols = {t: {r[1] for r in target.execute(f'PRAGMA table_info("{t}")')} for t in tables}
        games = [r[0] for r in target.execute("SELECT id FROM games WHERE match_guid = ?", (guid,))] \
            if "match_guid" in cols.get("games", ()) else []
        for table in tables:
            if games and "game_id" in cols[table]:
                marks = ",".join("?" * len(games))
                target.execute(f'DELETE FROM "{table}" WHERE game_id IN ({marks})', games)
            if "match_guid" in cols[table]:
                target.execute(f'DELETE FROM "{table}" WHERE match_guid = ?', (guid,))
        target.commit()
    finally:
        target.close()


def _sandbox_config(real_cfg_path: Path, sandbox: Path, port: int) -> Path:
    import yaml
    with open(real_cfg_path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    data.pop("backup_dir", None)
    data.pop("backup", None)
    data.update(stats_port=int(port), toast=False, demos_dir=str(sandbox / "demos"), live_record=False,
                ballchasing_token="", backup=False)
    path = sandbox / "config.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
    return path


def _engine_env(sandbox: Path) -> dict[str, str]:
    from backpost import db
    sandbox = Path(sandbox)
    env = dict(os.environ, **{ENV: "1", ROOT_ENV: str(sandbox),
                              db.SCHEMA_BACKUP_ENV: str(sandbox / "schema-backups")})
    env.pop("BACKPOST_GUARDED", None)
    here = str(Path(__file__).resolve().parent.parent)  # this checkout's backpost, whatever the cwd
    env["PYTHONPATH"] = os.pathsep.join(p for p in (here, env.get("PYTHONPATH")) if p)
    return env


def _tail(path: Path, lines: int = 25) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError:  # silent: no log file: no tail
        return []


def _processed(db_path: Path, guid: str) -> bool:
    try:
        from backpost.backup import readonly_uri
        con = sqlite3.connect(readonly_uri(db_path), uri=True, timeout=1.0)
        try:
            return con.execute("SELECT 1 FROM games WHERE match_guid = ?", (guid,)).fetchone() is not None
        finally:
            con.close()
    except sqlite3.Error as exc:
        warn("playback", exc, "processed check", once="playback-processed")
        return False


def _summary(sandbox: Path, log: Path, guid: str) -> None:
    reports = sandbox / "reports"
    live = sorted(reports.glob("debrief/live-*.json")) if reports.is_dir() else []
    # No report page exists; the stored report is the game's debrief JSON
    pages = sorted(p for p in reports.glob("debrief/*.json") if not p.name.startswith("live-")) \
        if reports.is_dir() else []
    print(f"playback: sandbox {sandbox}", flush=True)
    print(f"playback: match {guid} processed: {_processed(sandbox / brand.DB_NAME, guid)}", flush=True)
    for path in live:
        print(f"playback: live report {path}", flush=True)
    for path in pages:
        print(f"playback: report {path}", flush=True)
    print(f"playback: engine log {log} (tail):", flush=True)
    for line in _tail(log):
        print(f"  {line}", flush=True)


def _sandbox_name(guid, now: datetime) -> str:
    """The sandbox folder's name (no path), `<guid>-<stamp>`. A guid that may not be a file name part (the
    recording header is outside data) gives `noid`, as the stream stem does."""
    from backpost.guids import safe_guid
    return f"{safe_guid(guid) or 'noid'}-{now:%Y%m%d-%H%M%S}"


def cli(args) -> int:
    """`python -m backpost playback`: sandbox, fake Stats API, engine child, simulated replay fetch, summary.
    With --accept: a fresh headless run of that recording written as its golden.
    With --diff-all: every golden's drift, one fresh tmp per run, grouped by leaf path.
    With --accept-all: backup, then re-accept only the drifted goldens and re-verify each."""
    from backpost import config, frozen
    real_root = frozen.real_data_root()
    if active():
        print("playback: already under playback (BACKPOST_PLAYBACK=1)", flush=True)
        return 2
    diff_all, accept_all = bool(getattr(args, "diff_all", False)), bool(getattr(args, "accept_all", False))
    if diff_all or accept_all:
        if (diff_all and accept_all) or getattr(args, "target", None) or getattr(args, "accept", None):
            print("playback: --diff-all and --accept-all take no recording and exclude each other and --accept",
                  flush=True)
            return 2
        return _golden_cli(accept_all, real_root)
    if getattr(args, "accept", None):
        return _accept_cli(args.accept, real_root)
    if not getattr(args, "target", None):
        print("playback: a recording path or match GUID is required (or --accept <GUID|path>)", flush=True)
        return 2
    try:
        cfg = config.load(real_root / "config.yaml")
    except config.ConfigError as exc:
        print(exc, flush=True)
        return 2
    try:
        rec = find(args.target, cfg.data_dir)
        header, entries = read(rec)
        # No --port: DEFAULT_PORT, else a free port the OS assigns (a boot can exclude DEFAULT_PORT); an
        # explicit --port is used as given
        port = free_port((DEFAULT_PORT,), avoid=(cfg.stats_port,)) if args.port is None else int(args.port)
        check(header, port, cfg.player_ids, cfg.stats_port)
        if args.speed <= 0 or args.gap_cap < 0 or args.replay_delay < 0:
            raise ValueError("--speed must be > 0, --gap-cap and --replay-delay >= 0")
    except (OSError, ValueError, PlaybackRefused) as exc:
        print(f"playback: {exc}", flush=True)
        return 2
    guid = str(header.get("match_guid") or _stem(rec).split(" ")[-1])
    sandbox = Path(cfg.data_dir) / "playback" / _sandbox_name(guid, datetime.now())
    if _same(sandbox, real_root):
        print("playback: the sandbox would be the owner's data root", flush=True)
        return 2
    (sandbox / "demos").mkdir(parents=True, exist_ok=True)
    log = sandbox / "engine.log"
    server = proc = None
    rc = 0
    try:
        _sandbox_config(real_root / "config.yaml", sandbox, port)
        owner_db = real_root / brand.DB_NAME
        if args.db == "copy" and owner_db.is_file():
            _copy_db(owner_db, sandbox / brand.DB_NAME, guid)
        print(f"playback: {rec.name} ({sum('raw' in e for e in entries)} frames) -> 127.0.0.1:{port} "
              f"speed {args.speed:g}, sandbox {sandbox}", flush=True)
        server = serve(rec, port, speed=args.speed, gap_cap=args.gap_cap, player_ids=cfg.player_ids,
                       real_port=cfg.stats_port)
        env = _engine_env(sandbox)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if args.with_app:  # the app supervises the engine with cwd = BACKPOST_DATA_ROOT (the sandbox)
            cmd = [frozen.engine_python(), "-m", "backpost", "app"]
            fh = open(log, "ab")
            proc = subprocess.Popen(cmd, cwd=str(sandbox), env=env, stdin=subprocess.DEVNULL, stdout=fh,
                                    stderr=subprocess.STDOUT)
        else:
            cmd = [frozen.engine_python(), "-m", "backpost", "--supervised"]
            fh = open(log, "ab")
            proc = subprocess.Popen(cmd, cwd=str(sandbox), env=env, stdin=subprocess.PIPE, stdout=fh,
                                    stderr=subprocess.STDOUT, creationflags=flags)
        fh.close()
        while not server.wait(1.0):
            if proc.poll() is not None:
                print(f"playback: engine exited early ({proc.returncode})", flush=True)
                rc = 1
                break
        if rc == 0:
            print(f"playback: stream ended ({server.sent} frames sent); replay in {args.replay_delay:g} s", flush=True)
            time.sleep(args.replay_delay)
            replay = paired_replay(rec)
            if replay.is_file():
                shutil.copyfile(replay, sandbox / "demos" / replay.name)
                print(f"playback: replay copied to {sandbox / 'demos' / replay.name}", flush=True)
                end = time.monotonic() + PROCESS_WAIT_S
                while time.monotonic() < end and not _processed(sandbox / brand.DB_NAME, guid):
                    if proc.poll() is not None:
                        break
                    time.sleep(1.0)
                time.sleep(5.0)  # the report after the games row
            else:
                print(f"playback: no paired replay ({replay.name})", flush=True)
            if args.with_app:
                print(f"playback: close the {brand.NAME} app to finish", flush=True)
                proc.wait()
    except KeyboardInterrupt:
        print("playback: interrupted", flush=True)
        rc = 130
    except Exception as exc:
        print(f"playback: failed {type(exc).__name__}: {exc}", flush=True)
        rc = 1
    finally:
        if server is not None:
            server.stop()
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"stop\n")
                    proc.stdin.close()
                proc.wait(timeout=30)
            except Exception:  # silent: cleanup: the engine did not take stop, killed
                proc.kill()
                proc.wait()
        _summary(sandbox, log, guid)
        if not args.keep:
            shutil.rmtree(sandbox, ignore_errors=True)
            print("playback: sandbox deleted (--keep keeps it)", flush=True)
    return rc


def add_arguments(parser) -> None:
    parser.add_argument("target", nargs="?", help="a recording path, or a match GUID in <data_dir>\\live-streams")
    parser.add_argument("--accept", metavar="GUID|path",
                        help="write <stem>.golden.json from a fresh headless replay (after the lead's review)")
    parser.add_argument("--speed", type=float, default=1.0, help="playback speed (default 1)")
    parser.add_argument("--port", type=int, default=None,
                        help=f"fake Stats API port (default {DEFAULT_PORT}, else a free port the OS assigns)")
    parser.add_argument("--gap-cap", type=float, default=5.0, help="longest silence in seconds (default 5)")
    parser.add_argument("--db", choices=("copy", "fresh"), default="copy",
                        help="sandbox DB: copy of the owner DB minus this match (default), or fresh")
    parser.add_argument("--with-app", action="store_true", help=f"run the {brand.NAME} app (supervising the engine)")
    parser.add_argument("--keep", action="store_true", help="keep the sandbox after the run")
    parser.add_argument("--replay-delay", type=float, default=20.0,
                        help="seconds after the stream end before the replay is copied (default 20)")
    parser.add_argument("--diff-all", action="store_true",
                        help="replay every golden in a fresh tmp each and report the drift grouped by leaf path")
    parser.add_argument("--accept-all", action="store_true",
                        help="back up, re-accept only the drifted goldens and re-verify them")



# ---------------------------------------------------------------- Headless gate replay (design section 3)
GOLDEN_SUFFIX = ".golden.json"
# log lines that fail a headless run (plus `live: <where> error`)
ERROR_MARKERS = ("debrief: live report failed", "ERROR ", "report failed", "Traceback")
# volatile keys dropped from the summary: wall-clock stamps, the checkout sha, the own-band reference
_VOLATILE = {"received_at", "ended_at", "ended_at_epoch", "band_ref",
             "coach_version"}
# Run wall-clock derived values kept as a fixed token (the key's presence still compared, not its value);
# a wall-clock offset key (live received_at, the headless run's clock, minus a replay time)
_WALL_KEYS = {"wall_offset"}
WALL_TOKEN = "<wall>"


def golden_path(rec) -> Path:
    """`<stem>.golden.json` beside the recording."""
    rec = Path(rec)
    return rec.with_name(_stem(rec) + GOLDEN_SUFFIX)


def _error_line(line: str) -> bool:
    text = str(line)
    if text.startswith("live: ") and " error " in text:
        return True
    return any(marker in text for marker in ERROR_MARKERS)


class _Capture:
    """sys.stdout / sys.stderr while a headless run lasts: every line kept, nothing printed."""

    def __init__(self):
        self.lines: list[str] = []
        self._part = ""
        self._lock = threading.Lock()

    def write(self, text) -> int:
        with self._lock:
            self._part += str(text)
            *done, self._part = self._part.split("\n")
            self.lines.extend(done)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def all(self) -> list[str]:
        return self.lines + ([self._part] if self._part else [])


class _Overlay:
    """The fake overlay: records the q messages."""

    def __init__(self):
        self.messages: list = []
        self.q = self

    def put(self, msg) -> None:
        self.messages.append(msg)


def _headless_config(tmp: Path, header: dict) -> Path:
    import yaml
    from backpost import config
    playlists = set(config.DEFAULT_PLAYLISTS)
    if isinstance(header.get("playlist"), int):
        playlists.add(header["playlist"])
    data = {"player_ids": [str(i) for i in header.get("owner_ids") or []], "playlists": sorted(playlists),
            "demos_dir": str(tmp / "demos"), "data_dir": str(tmp), "toast": False, "live_record": False,
            "ballchasing_token": "", "stats_port": DEFAULT_PORT}
    path = tmp / "config.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=True), encoding="utf-8", newline="\n")
    return path


def _clean(value, prefixes: tuple):
    """Volatile keys out, wall-clock offsets as a token, the run's tmp folder as <tmp>."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            key = str(key)
            if key in _VOLATILE:
                continue
            if key in _WALL_KEYS:
                out[key] = WALL_TOKEN if item is not None else None
                continue
            out[key] = _clean(item, prefixes)
        return out
    if isinstance(value, (list, tuple)):
        return [_clean(item, prefixes) for item in value]
    if isinstance(value, str):
        for prefix in prefixes:
            value = value.replace(prefix, "<tmp>")
        return value
    return value


def _query(db_path: Path, sql: str) -> list:
    if not db_path.is_file():
        return []
    from backpost.backup import readonly_uri
    con = sqlite3.connect(readonly_uri(db_path), uri=True, timeout=2.0)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _run(rec, tmp) -> tuple[dict, list[str]]:
    """One headless replay of recording `rec` with every write under `tmp` (design section 3): the summary and
    the captured log lines."""
    import contextlib
    from backpost import config, debrief, debrief_ui, live
    global connected
    rec, tmp = Path(rec).resolve(), Path(tmp).resolve()
    header, entries = read(rec)
    (tmp / "demos").mkdir(parents=True, exist_ok=True)
    cfg_path = _headless_config(tmp, header)
    cfg = config.load(cfg_path)
    db_path = tmp / brand.DB_NAME
    capture = _Capture()
    saved_env = {key: os.environ.get(key) for key in (ENV, ROOT_ENV)}
    saved_now, saved_connected, saved_cwd = live._ledger_now, connected, Path.cwd()
    saved_year = debrief._now
    wall = {"w": float(header.get("started_wall") or 0.0)}  # the current frame's recorded wall time
    overlay = _Overlay()
    live_report = home = view = None
    client = None
    try:
        # under playback the engine's switches keep every write in the sandbox (data_root)
        os.environ.update({ENV: "1", ROOT_ENV: str(tmp)})
        live._ledger_now = lambda: datetime.fromtimestamp(wall["w"])  # the ledger's ended_at: recorded, not now
        debrief._now = lambda: datetime.fromtimestamp(wall["w"])  # "this year" of the date forms: recorded too
        os.chdir(tmp)  # the engine's cwd is its data root (reports\)
        with contextlib.redirect_stdout(capture), contextlib.redirect_stderr(capture):
            client = live.LiveClient(cfg.player_ids, db_path, port=DEFAULT_PORT, overlay=overlay)
            last = 0.0
            for item in entries:
                if "raw" not in item:
                    continue
                last = float(item.get("t") or 0.0)
                wall["w"] = float(item.get("w") or wall["w"])
                client._handle(item["raw"], last)
            client._handle(None, last + 1.0)
            client._handle(None, last + 2.0)
            if client._con is not None:
                client._con.close()
                client._con = None
            controller = debrief_ui.DebriefController(time.monotonic, lambda op: None, cfg.playlists)
            for msg in overlay.messages:
                if msg and msg[0] == "ended":
                    controller.on_message(msg)
            live_report = controller.payload if controller._live else None
            replay = paired_replay(rec)
            if replay.is_file():
                _process_replay(cfg, db_path, replay, tmp)
            from backpost import app
            api = app.Api(None, tmp / "reports", config_path=cfg_path)
            home, view = api.latest_report(), api.matches()
    finally:
        if client is not None and client._con is not None:
            client._con.close()
            client._con = None
        os.chdir(saved_cwd)
        live._ledger_now = saved_now
        debrief._now = saved_year
        connected = saved_connected
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    matches = _query(db_path, "SELECT mode, playlist, own_score, opp_score, won, outcome FROM matches ORDER BY id")
    events = _query(db_path, "SELECT event, source, COUNT(*) FROM live_events GROUP BY event, source")
    moments = _query(db_path, "SELECT kind, clock, data_json FROM moments ORDER BY rowid")
    row = None
    if matches:
        mode, playlist, own, opp, won, outcome = matches[-1]
        row = {"mode": mode, "playlist": playlist, "own": own, "opp": opp,
               "won": None if won is None else bool(won), "outcome": outcome}
    counts: dict = {}
    for event, source, n in events:
        counts.setdefault(str(event), {})[str(source)] = n
    ended = [msg[1] for msg in overlay.messages if msg and msg[0] == "ended"]
    summary = {
        "matches": row,
        "live_events": counts,
        "moments": [{"kind": kind, "clock": clock, "data": json.loads(data or "{}")}
                    for kind, clock, data in moments],
        "overlay": {"ended": ended[-1] if ended else None},
        "live_report": live_report,
        "home": home,
        "matches_view": view,
    }
    prefixes = (tmp.as_uri(), str(tmp), tmp.as_posix())
    summary = _clean(json.loads(json.dumps(summary, default=str)), prefixes)
    return json.loads(json.dumps(summary, sort_keys=True)), capture.all()


def _process_replay(cfg, db_path: Path, replay: Path, tmp: Path) -> None:
    """The paired replay through pipeline.process_game (a copy in <tmp>\\demos), so Home and Matches read its game."""
    from backpost import db, pipeline
    local = tmp / "demos" / replay.name
    shutil.copyfile(replay, local)
    con = db.connect(str(db_path))
    try:
        pipeline.process_game(cfg, con, local, media=False)
    finally:
        con.close()


def replay_headless(rec, tmp) -> dict:
    """The recording replayed in-process (no sockets, no Rocket League) into a fresh engine under `tmp`; the
    normalised summary: JSON-serialisable, stable key order."""
    return _run(rec, tmp)[0]


_MISSING = object()


def _fmt(value) -> str:
    return "<missing>" if value is _MISSING else json.dumps(value, sort_keys=True, ensure_ascii=False)


def diff(summary, golden, path: str = "") -> list[str]:
    """Differences of a summary against its golden, one `<path> old->new` per leaf (old = golden)."""
    if isinstance(summary, dict) and isinstance(golden, dict):
        out = []
        for key in sorted(set(summary) | set(golden), key=str):
            sub = f"{path}.{key}" if path else str(key)
            out += diff(summary.get(key, _MISSING), golden.get(key, _MISSING), sub)
        return out
    if isinstance(summary, list) and isinstance(golden, list):
        out = []
        for i in range(max(len(summary), len(golden))):
            out += diff(summary[i] if i < len(summary) else _MISSING,
                        golden[i] if i < len(golden) else _MISSING, f"{path}[{i}]")
        return out
    if summary is not _MISSING and golden is not _MISSING and type(summary) is type(golden) and summary == golden:
        return []
    return [f"{path or '<root>'} {_fmt(golden)}->{_fmt(summary)}"]


def verify(rec, tmp) -> list[str]:
    """A headless run against `<stem>.golden.json`: every diff, then every captured error log line."""
    try:
        golden = json.loads(golden_path(rec).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"golden unreadable: {type(exc).__name__}: {exc}"]
    try:
        summary, lines = _run(rec, tmp)
    except Exception as exc:
        return [f"Traceback: {type(exc).__name__}: {exc}"]
    return diff(summary, golden) + [f"log: {line}" for line in lines if _error_line(line)]


def accept(rec, tmp) -> Path:
    """Write `<stem>.golden.json` from a fresh headless run of `rec` (the lead's call after reviewing the summary);
    error log lines of that run are printed, never stored."""
    summary, lines = _run(rec, tmp)
    for line in lines:
        if _error_line(line):
            print(f"playback: run logged {line}", flush=True)
    path = golden_path(rec)
    path.write_text(json.dumps(summary, sort_keys=True, indent=1, ensure_ascii=False) + "\n", encoding="utf-8",
                    newline="\n")
    return path


def _accept_cli(target, real_root: Path) -> int:
    import tempfile
    from backpost import config
    try:
        cfg = config.load(Path(real_root) / "config.yaml")
        rec = find(target, cfg.data_dir)
        with tempfile.TemporaryDirectory(prefix="backpost-accept-", ignore_cleanup_errors=True) as tmp:
            path = accept(rec, tmp)
    except (config.ConfigError, OSError, ValueError) as exc:
        print(f"playback: {exc}", flush=True)
        return 2
    print(f"playback: golden written {path}", flush=True)
    return 0


GATE_WORKERS_CAP = 6  # The gate's replay pool: one worker per CPU, at most this many


def gate_workers(jobs: int) -> int:
    """The pool size for `jobs` recordings: the CPU count, capped at GATE_WORKERS_CAP and at `jobs`."""
    return max(1, min(GATE_WORKERS_CAP, os.cpu_count() or 1, int(jobs)))


def gate_one(rec, golden: bool) -> list[str]:
    """One recording of the gate, replayed headless in its own fresh tmp folder. With a golden: `verify` (every
    diff, then every error log line). Without: no golden is read or written, only the run's error log lines (the
    `_error_line` rule) as `log: <line>`, or `Traceback: <Type>: <text>` when the run raises. [] = clean.
    Independent of every other call: the recording and its paired replay are only read; every write (DB, config,
    reports, demos copy) is under the tmp folder; the run's process-wide switches (env, cwd, stdout, live's ledger
    clock, `connected`) are set and restored in this process; no socket is opened (frames go to LiveClient._handle)."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="backpost-gate-", ignore_cleanup_errors=True) as tmp:
        if golden:
            return verify(rec, tmp)
        try:
            _, lines = _run(rec, tmp)
        except Exception as exc:
            return [f"Traceback: {type(exc).__name__}: {exc}"]
        return [f"log: {line}" for line in lines if _error_line(line)]


def gate_line(data_dir, workers=None) -> str:
    """The gate's one line over <data_dir>\\live-streams (read only): every recording replayed headless, each in
    its own tmp folder (gate_one): a recording with a golden must match it, a recording without one must log no
    error line (none is written or required). `workers` None = gate_workers (a process pool; 1 runs in this
    process). `playback: none` (no recording) | `playback: ok N golden, M replayed without a golden (0 error lines)`
    | `playback: FAIL <guid> <first failure>` (golden) | `playback: FAIL <guid> (no golden, K error lines) <first>`;
    the first failure in recording order (goldens first) is the one named."""
    recs, accepted = _accepted(data_dir)
    if not recs:
        return "playback: none"
    jobs = [(rec, True) for rec in accepted] + [(rec, False) for rec in recs if rec not in accepted]
    size = gate_workers(len(jobs)) if workers is None else max(1, int(workers))
    if size == 1:
        for rec, golden in jobs:
            failures = gate_one(rec, golden)
            if failures:
                return _gate_fail(rec, golden, failures)
    else:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(max_workers=size) as pool:
            futures = [(rec, golden, pool.submit(gate_one, rec, golden)) for rec, golden in jobs]
            for rec, golden, future in futures:
                failures = future.result()
                if failures:
                    for _, _, rest in futures:
                        rest.cancel()
                    return _gate_fail(rec, golden, failures)
    return (f"playback: ok {len(accepted)} golden, {len(jobs) - len(accepted)} replayed without a golden "
            f"(0 error lines)")


def _gate_fail(rec, golden: bool, failures: list[str]) -> str:
    what = "" if golden else f"(no golden, {len(failures)} error lines) "
    return f"playback: FAIL {_guid(rec)} {what}{failures[0]}"[:300]


# ---------------------------------------------------------------- --diff-all / --accept-all

_NOT_DRIFT = ("log: ", "Traceback", "golden unreadable")  # verify lines that are errors, not golden drift


def _accepted(data_dir) -> tuple[list[Path], list[Path]]:
    """Recordings in <data_dir>\\live-streams (sorted; no recursion, so backup folders are ignored) and those with a
    golden."""
    folder = Path(data_dir) / "live-streams"
    recs = sorted(folder.glob("*.jsonl.gz")) if folder.is_dir() else []
    return recs, [rec for rec in recs if golden_path(rec).is_file()]


def _guid(rec) -> str:
    try:
        return read(rec)[0].get("match_guid") or _stem(rec).split(" ")[-1]
    except (OSError, ValueError):  # silent: unreadable recording: guid from the file name
        return _stem(rec).split(" ")[-1]


def _diff_pass(data_dir):
    """Every accepted recording verified in its own fresh tmp (never two runs in one tmp), one progress
    line per recording, then the report grouped by index-stripped leaf path. Returns (rc, accepted, drift, errors),
    drift and errors as {rec: (guid, lines)}."""
    import tempfile
    recs, accepted = _accepted(data_dir)
    drift: dict = {}
    errors: dict = {}
    for rec in accepted:
        guid = _guid(rec)
        with tempfile.TemporaryDirectory(prefix="backpost-diff-", ignore_cleanup_errors=True) as tmp:
            failures = verify(rec, tmp)
        real = [line for line in failures if not line.startswith(_NOT_DRIFT)]
        if real:
            drift[rec] = (guid, real)
            print(f"drift {guid} ({len(real)})", flush=True)
        elif failures:
            errors[rec] = (guid, failures)
            print(f"error {guid}", flush=True)
        else:
            print(f"ok {guid}", flush=True)
    groups: dict = {}
    for guid, lines in drift.values():
        for line in lines:
            path, _, pair = line.partition(" ")
            groups.setdefault(re.sub(r"\[\d+\]", "[]", path), {}).setdefault(pair, set()).add(guid)
    for path in sorted(groups):
        print(f"## {path}", flush=True)
        for pair, guids in sorted(groups[path].items(), key=lambda item: (-len(item[1]), item[0])):
            print(f"  {pair}  x{len(guids)}  {' '.join(sorted(guids))}", flush=True)
    if errors:
        print("## errors", flush=True)
        for guid, lines in sorted(errors.values()):
            print(f"  {guid}: {lines[0]}", flush=True)
    for rec in recs:
        if rec not in accepted:
            print(f"unaccepted {_guid(rec)} {rec.name}", flush=True)  # Named, never run
    print(f"playback: diff-all drifted {len(drift)} of {len(accepted)}, errors {len(errors)}, "
          f"unaccepted {len(recs) - len(accepted)}", flush=True)
    return (0 if not drift and not errors else 1), accepted, drift, errors


def _accept_all(data_dir) -> int:
    """Pass 1 = `_diff_pass`; then a timestamped backup of every drifted golden (refused when the folder exists)
    before any golden write; per drifted recording `accept` in a fresh tmp, `verify` in another.
    Error recordings and recordings without a golden are never accepted."""
    import tempfile
    _, accepted, drift, errors = _diff_pass(data_dir)
    written = still = 0
    backup = None
    if drift:
        backup = Path(data_dir) / "live-streams" / f"golden-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        try:
            backup.mkdir()  # never exist_ok: an existing folder is refused before any golden is touched
        except FileExistsError:
            print(f"playback: backup folder exists {backup}", flush=True)
            return 2
        for rec in drift:
            shutil.copy2(golden_path(rec), backup / golden_path(rec).name)
        print(f"playback: backup {backup}", flush=True)
    for rec, (guid, _) in drift.items():
        with tempfile.TemporaryDirectory(prefix="backpost-accept-", ignore_cleanup_errors=True) as tmp:
            accept(rec, tmp)
        with tempfile.TemporaryDirectory(prefix="backpost-diff-", ignore_cleanup_errors=True) as tmp:
            left = verify(rec, tmp)
        if left:
            still += 1
            print(f"still-differs {guid} ({len(left)})", flush=True)
        else:
            written += 1
            print(f"written {guid}", flush=True)
    kept = len(accepted) - len(drift) - len(errors)
    print(f"playback: accept-all written {written}, kept {kept}, still-differs {still}, errors {len(errors)}, "
          f"backup {backup or 'none'}", flush=True)
    return 0 if not still and not errors else 1


def _golden_cli(accept_all: bool, real_root: Path) -> int:
    """data_dir = BACKPOST_DATA_DIR when set, else the owner config's (the invoked checkout is the code under test)."""
    from backpost import config
    try:
        env = os.environ.get("BACKPOST_DATA_DIR")
        data_dir = Path(env) if env else Path(config.load(Path(real_root) / "config.yaml").data_dir)
        return _accept_all(data_dir) if accept_all else _diff_pass(data_dir)[0]
    except (config.ConfigError, OSError, ValueError) as exc:
        print(f"playback: {exc}", flush=True)
        return 2
