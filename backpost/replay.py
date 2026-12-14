"""Thin wrapper over subtr-actor-py: replay header info, qualifying rules, frame data."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

from backpost.constants import MIN_TOTAL_SECONDS, ONLINE_MATCH_TYPE


def _subtr():
    mod = globals().get("subtr_actor")
    if mod is not None:
        return mod
    import subtr_actor
    return subtr_actor


def __getattr__(name: str):
    if name == "subtr_actor":
        import subtr_actor
        globals()["subtr_actor"] = subtr_actor
        return subtr_actor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ParseError(Exception):
    """subtr-actor-py could not read the replay. The original exception is chained as __cause__.

    A panic inside the Rust parser is one too: one replay that crashes the parser is an unreadable replay."""


def _parser_panic(exc: BaseException) -> bool:
    """True for pyo3's `pyo3_runtime.PanicException`, the error a panic inside the Rust parser raises. It derives
    from BaseException, not Exception, and the parser does not export it, so it is known by its module and name;
    every other BaseException (KeyboardInterrupt, SystemExit: the engine's stop) is not."""
    cls = type(exc)
    return cls.__module__ == "pyo3_runtime" and cls.__name__ == "PanicException"


def remote_id_str(remote_id, local_id=None) -> str:
    """subtr's {"Epic": "<id>"} mapping -> "Epic:<id>"; never raises.

    Scalar value -> "<Platform>:<value>"; dict value (PlayStation) -> its online_id;
    anything else -> "<Platform>:<json of the value>". Used by metrics too, so keys agree.
    A UniqueId local_id (splitscreen index) other than 0 gives the distinct key "<key>#<n>" (the
    primary_to_player_id form), so a splitscreen guest never matches the owner's player id.
    """
    try:
        if isinstance(remote_id, dict) and len(remote_id) == 1:
            ((platform, value),) = remote_id.items()
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                key = f"{platform}:{value}"
            elif isinstance(value, dict) and value.get("online_id") is not None:
                key = f"{platform}:{value['online_id']}"
            else:
                key = f"{platform}:{json.dumps(value, sort_keys=True, default=str)}"
        else:
            key = str(remote_id)
        try:
            index = int(local_id) if local_id is not None and not isinstance(local_id, bool) else 0
        except (TypeError, ValueError):  # silent: parse fallback: not a local id
            index = 0
        return key if index == 0 else f"{key}#{index}"
    except Exception:  # silent: an odd remote id is shown as its repr
        return repr(remote_id)


@dataclass
class Player:
    remote_id: str
    name: str
    team: int
    is_bot: bool
    goals: int
    shots: int
    saves: int
    assists: int
    score: int


@dataclass
class ReplayInfo:
    path: str
    playlist_id: int | None
    match_type: str
    team_size: int
    date: str
    total_seconds: float | None  # None: header has no TotalSecondsPlayed (2024-era replays)
    team0_score: int
    team1_score: int
    players: list[Player] = field(default_factory=list)
    record_fps: float = 30.0
    match_guid: str = ""


def roster(meta: dict) -> list[Player]:
    """Players from a subtr meta dict (team_zero, team_one) with header PlayerStats counts."""
    players = []
    for team, key in ((0, "team_zero"), (1, "team_one")):
        for entry in meta.get(key) or []:
            stats = entry.get("stats") or {}
            players.append(Player(
                remote_id=remote_id_str(entry.get("remote_id"), entry.get("local_id")),
                name=str(entry.get("name", "")),
                team=team,
                is_bot=bool(stats.get("bBot", False)),
                goals=int(stats.get("Goals", 0) or 0),
                shots=int(stats.get("Shots", 0) or 0),
                saves=int(stats.get("Saves", 0) or 0),
                assists=int(stats.get("Assists", 0) or 0),
                score=int(stats.get("Score", 0) or 0),
            ))
    return players


def _parse_error(path, exc: BaseException) -> ParseError:
    return ParseError(f"parser could not read {path} (game patch?): {type(exc).__name__}: {exc}")


def header_seconds(headers: dict) -> float | None:
    """Header TotalSecondsPlayed as a float, or None when the header has none (never 0.0 for a missing one)."""
    total = headers.get("TotalSecondsPlayed")
    return float(total) if total is not None else None


def load_info(path: str | os.PathLike) -> ReplayInfo:
    try:
        meta = _subtr().get_replay_meta(str(path))["replay_meta"]
        headers = dict(meta["all_headers"])
        game_type = meta.get("game_type") or {}
        playlist_id = game_type.get("playlist_id")
        return ReplayInfo(
            path=str(path),
            playlist_id=int(playlist_id) if playlist_id is not None else None,
            match_type=str(headers.get("MatchType", game_type.get("header_match_type", ""))),
            team_size=int(headers.get("TeamSize", 0)),
            date=str(headers.get("Date", "")),
            total_seconds=header_seconds(headers),
            team0_score=int(headers.get("Team0Score", 0)),
            team1_score=int(headers.get("Team1Score", 0)),
            players=roster(meta),
            record_fps=float(headers.get("RecordFPS", 30.0)),
            match_guid=str(headers.get("MatchGUID", "")),
        )
    except Exception as exc:  # any subtr failure or unexpected shape
        raise _parse_error(path, exc) from exc
    except BaseException as exc:
        if not _parser_panic(exc):
            raise
        raise _parse_error(path, exc) from exc


def qualify(info: ReplayInfo, player_id: str, playlists: set[int]) -> tuple[bool, str]:
    """(True, "") for a qualifying game, else (False, reason).

    total_seconds None (no header TotalSecondsPlayed) means the length is not known yet; only the length
    rule is skipped and the caller judges the frame play seconds (backfill._process)."""
    if info.playlist_id not in playlists:
        return False, f"playlist {info.playlist_id} not in {sorted(playlists)}"
    if info.match_type != ONLINE_MATCH_TYPE:
        return False, f"match type {info.match_type!r} is not {ONLINE_MATCH_TYPE!r}"
    if any(p.is_bot for p in info.players):
        return False, "bot in lobby"
    if info.total_seconds is not None and info.total_seconds < MIN_TOTAL_SECONDS:
        return False, f"too short: {info.total_seconds:.0f}s < {MIN_TOTAL_SECONDS:.0f}s"
    if not any(p.remote_id == player_id for p in info.players):
        return False, f"player {player_id} not on a roster"
    return True, ""


def load_frames(path: str | os.PathLike) -> dict:
    try:
        return _subtr().get_replay_frames_data(str(path))
    except Exception as exc:  # any subtr failure
        raise _parse_error(path, exc) from exc
    except BaseException as exc:
        if not _parser_panic(exc):
            raise
        raise _parse_error(path, exc) from exc
