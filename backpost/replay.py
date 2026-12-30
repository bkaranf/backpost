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
    forfeit: bool = False
    winning_team: int | None = None
    started_at: float | None = None  # epoch seconds of the match start; None: a 2024-era header holds none


def _winning_team(headers: dict) -> int | None:
    raw = headers.get("WinningTeam")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    team = int(raw)
    return team if team in (0, 1) else None


def _started_at(headers: dict) -> float | None:
    raw = str(headers.get("MatchStartEpoch") or "")
    return float(raw) if raw.isdecimal() else None


def replay_won_decided(forfeit: bool, winning_team: int | None, owner_team: int, own_score: int,
                       opp_score: int) -> bool | None:
    """True/False when the replay settles the winner, or None when it cannot decide.
    Rocket League omits WinningTeam when Blue (team 0) wins, so a forfeit with no WinningTeam means Blue won."""
    if forfeit:
        resolved = winning_team if winning_team in (0, 1) else 0
        return owner_team == resolved
    if own_score != opp_score:
        return own_score > opp_score
    if winning_team in (0, 1):
        return owner_team == winning_team
    return None


def replay_won_from_headers(headers: dict, owner_team: int, own_score: int, opp_score: int) -> bool | None:
    """replay_won_decided from raw replay all_headers."""
    return replay_won_decided(bool(headers.get("bForfeit", False)), _winning_team(headers),
                              owner_team, own_score, opp_score)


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
        raw_guid = headers.get("MatchGUID")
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
            match_guid="" if raw_guid is None else str(raw_guid),
            forfeit=bool(headers.get("bForfeit", False)),
            winning_team=_winning_team(headers),
            started_at=_started_at(headers),
        )
    except OSError:  # A file lock or missing file is not a corrupt replay
        raise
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


PREDICTED_PLACE_MAX = 0.5  # Game units. In ten measured replays a predicted place is up to 0.26 off the place that the
# last velocity gives


def _predicted(car: dict, before: dict, seconds: float) -> bool:
    """True when a frame's car data is only the frame before it, moved on at the same velocity. Another place, boost,
    jump or powerslide is data of the replay. The camera and the held keys go on without the car and prove nothing."""
    body, last = car.get("rigid_body") or {}, before.get("rigid_body") or {}
    if body.get("linear_velocity") != last.get("linear_velocity") or any(
            before.get(k) != v for k, v in car.items() if k not in ("rigid_body", "camera", "input")):
        return False
    velocity, place, start = body.get("linear_velocity") or {}, body.get("location"), last.get("location")
    return bool(place and start) and all(
        abs(start[axis] + velocity.get(axis, 0.0) * seconds - place[axis]) <= PREDICTED_PLACE_MAX for axis in "xyz")


def _drop_predicted(frames: dict) -> dict:
    """Empty the car frames that hold no data of the replay. After a car's last update the parser moves it on at its
    last velocity until the car is gone (the goal replay, the end of the match). The replay site stops at the last
    update; counted, these frames put the percents up to 0.4 points off its numbers."""
    data = frames.get("frame_data") or {}
    times = [m["time"] for m in data.get("metadata_frames") or []]
    for _, player in data.get("players") or []:
        seq = player.get("frames") or []
        cars = [f.get("Data") if isinstance(f, dict) else None for f in seq]
        past_update = True
        for i in range(len(seq) - 1, 0, -1):
            car, before = cars[i], cars[i - 1]
            if not car:
                past_update = True
            elif past_update and before and _predicted(car, before, times[i] - times[i - 1]):
                seq[i] = "Empty"
            else:
                past_update = False
    return frames


def load_frames(path: str | os.PathLike) -> dict:
    try:
        return _drop_predicted(_subtr().get_replay_frames_data(str(path)))
    except OSError:  # A file lock or missing file is not a corrupt replay
        raise
    except Exception as exc:  # any subtr failure
        raise _parse_error(path, exc) from exc
    except BaseException as exc:
        if not _parser_panic(exc):
            raise
        raise _parse_error(path, exc) from exc
