"""Tests for the live ranked session MMR tracker (backpost/live_mmr.py) and its LiveClient wiring."""
from __future__ import annotations

import json
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from backpost import db, launchlog, live, live_mmr, lobby

OWNER = "Epic:fakeowner000000000000000000000001"
OTHER = "Epic:fakeother000000000000000000000002"
GUID_1 = "A" * 32
GUID_2 = "B" * 32
GUID_3 = "C" * 32
GUID_4 = "D" * 32
GUID_5 = "E" * 32
GUID_6 = "F" * 32
GUID_7 = "1" * 32

FAKE_AUTH = "FAKEEXCHANGECODE9a8b7c6d5e4f"
FAKE_JWT = "eyJhbGciOiJGQUtFIn0.eyJzdWIiOiJmYWtlIn0.ZmFrZXNpZw"
FAKE_EPIC = "fakeepicaccount0123456789abcdef0"
SECRETS = (FAKE_AUTH, FAKE_JWT, FAKE_EPIC, "AUTH_PASSWORD", "DSRToken", "StartMatchmaking")

BASE_EPOCH = datetime(2026, 12, 27, 19, 0, 0, tzinfo=timezone.utc).timestamp()

HEAD_LINES = [
    "Log: Log file open, 27/12/2026 14:00:00",
    "Log: GPsyonixBuildID 261031.63733.533021",
    f'Log: Command line: -AUTH_LOGIN=unused -AUTH_PASSWORD={FAKE_AUTH} -AUTH_TYPE=exchangecode '
    f'-epicapp=Sugar -epicusername="FakeName" -epicuserid={FAKE_EPIC}',
    f'[0002.40] JoinGame: StartJoin Reservation=((ReservationID="deadbeef",DSRToken="{FAKE_JWT}"))',
]


class _Clock:
    def __init__(self, start: float = BASE_EPOCH):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def set(self, sec: float) -> float:
        self.now = BASE_EPOCH + sec
        return self.now


def _utc_at(sec: float) -> str:
    return datetime.fromtimestamp(BASE_EPOCH + sec, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _queue_block(sec: float, playlists: str, post: float, pre: float | None = None,
                 *, include_pre: bool = True, utc: str | None = None) -> list[str]:
    stamp = _utc_at(sec) if utc is None else utc
    lines = []
    if include_pre:
        pre_val = post if pre is None else pre
        lines.append(f"[{sec:07.2f}] Matchmaking: Pre-divide PartyLeaderMMR: {pre_val:.4f}")
    lines.append(f"[{sec:07.2f}] Matchmaking: Post-divide PartyLeaderMMR: {post:.4f}")
    lines.append(f"[{sec:07.2f}] Matchmaking: PartyLeaderTier=(16)")
    lines.append(
        f"[{sec:07.2f}] Matchmaking: StartMatchmaking at {stamp} in USE1 for playlists {playlists} on game server "
    )
    return lines


def _append(path: Path, lines: list[str], *, end_newline: bool = True) -> None:
    text = "\r\n".join(lines) + ("\r\n" if end_newline else "")
    with open(path, "ab") as fh:
        fh.write(text.encode("utf-8"))


def _tracker(tmp_path: Path, owner_ids=(OWNER,)):
    clk = _Clock()
    log_path = tmp_path / "Launch.log"
    _append(log_path, HEAD_LINES)
    return log_path, live_mmr.LiveMmrTracker(owner_ids=owner_ids, log_path=log_path, clock=clk), clk


def test_first_match_zero_immediate_count_and_roundtrip_step(tmp_path):
    """Before match 1 shows ±0, match end counts immediately, and reversing a confirmed +10 step
    (55.4120 -> 55.8835) returns to 0 (±0) without rounding drift."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(52.3)
    _append(log_path, _queue_block(52.3, "11", 55.4120))  # 1208.24 -> 1208
    assert tr.poll() == []

    clk.set(65.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    assert tr.session_mmr(11) == 0
    assert tr.session_mmr(13) == 0
    assert tr.session_mmr(10) == 0

    clk.set(415.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True, no_contest=False)
    assert tr.session_mmr(11) == 9
    assert tr.session_mmr(13) == 0

    # 55.8835 -> 1217.67 -> 1218 (+10 displayed): exact step 9.43 reverses cleanly to 1208.24 -> 0
    clk.set(420.1)
    _append(log_path, _queue_block(420.1, "11", 55.8835))
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 10}]
    assert tr.session_mmr(11) == 10

    # Cancelling matchmaking and re-queuing with the same fresh 55.8835 keeps +10
    clk.set(428.0)
    _append(log_path, _queue_block(428.0, "11", 55.8835))
    assert tr.poll() == []
    assert tr.session_mmr(11) == 10

    clk.set(435.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(755.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=False, no_contest=False)
    assert tr.session_mmr(11) == 0

    clk.set(760.0)
    _append(log_path, _queue_block(760.0, "11", 55.4120))
    assert tr.poll() == []
    assert tr.session_mmr(11) == 0


def test_repeated_old_mmr_keeps_counted_total_and_raw_cancel_learns_step(tmp_path):
    """Repeated old MMR preserves counted totals; a raw float change on 1W+1L cancellation settles
    open matches so the next single win teaches step 8."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 65.5125))  # 1410.25 -> 1410
    tr.poll()

    clk.set(25.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    assert tr.session_mmr(11) == 0
    clk.set(345.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=False)
    assert tr.session_mmr(11) == -9
    clk.set(350.0)
    _append(log_path, _queue_block(350.0, "11", 65.5125))
    assert tr.poll() == []
    assert tr.session_mmr(11) == -9

    clk.set(365.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(695.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 0
    clk.set(700.0)
    _append(log_path, _queue_block(700.0, "11", 65.5125))
    assert tr.poll() == []
    assert tr.session_mmr(11) == 0

    clk.set(715.0)
    tr.on_match_start(GUID_3, owner_id=OWNER)
    clk.set(1045.0)
    tr.on_match_end(GUID_3, playlist=11, owner_id=OWNER, won=False)
    assert tr.session_mmr(11) == -9
    clk.set(1050.0)
    _append(log_path, _queue_block(1050.0, "11", 65.1295))  # 1402.59 -> 1403 (-7)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": -7}]
    assert tr.session_mmr(11) == -7

    # 1W + 1L shifts raw float (65.1295 -> 65.1260) while rounded int stays 1403
    clk.set(1065.0)
    tr.on_match_start(GUID_4, owner_id=OWNER)
    clk.set(1395.0)
    tr.on_match_end(GUID_4, playlist=11, owner_id=OWNER, won=True)
    clk.set(1400.0)
    _append(log_path, _queue_block(1400.0, "11", 65.1295))
    assert tr.poll() == []
    assert tr.session_mmr(11) == 2

    clk.set(1415.0)
    tr.on_match_start(GUID_5, owner_id=OWNER)
    clk.set(1745.0)
    tr.on_match_end(GUID_5, playlist=11, owner_id=OWNER, won=False)
    clk.set(1750.0)
    _append(log_path, _queue_block(1750.0, "11", 65.1260))  # 1402.52 -> 1403
    assert tr.poll() == []
    assert tr.session_mmr(11) == -7

    # Next single win (+8 displayed: 1403 -> 1411) teaches step 8; verify the following win adds 8 (not 9)
    clk.set(1765.0)
    tr.on_match_start(GUID_6, owner_id=OWNER)
    clk.set(2095.0)
    tr.on_match_end(GUID_6, playlist=11, owner_id=OWNER, won=True)
    clk.set(2100.0)
    _append(log_path, _queue_block(2100.0, "11", 65.5260))  # 1410.52 -> 1411 (+1)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 1}]
    assert tr.session_mmr(11) == 1

    clk.set(2115.0)
    tr.on_match_start(GUID_7, owner_id=OWNER)
    clk.set(2445.0)
    tr.on_match_end(GUID_7, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9  # 1 + learned step 8


def test_ambiguous_prefix_and_partial_late_correction_keep_every_match(tmp_path):
    """Intent (late correction rule): tied prefixes stay alive until later readings resolve them (W,W,L,L
    two games behind stays 0, not +18); an unknown match then a known win does not tie at +9."""
    # Case A: W, W, L, L from 1200 with delayed 1200, 1200, 1209, 1218
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()

    for idx, (guid, won) in enumerate(((GUID_1, True), (GUID_2, True), (GUID_3, False), (GUID_4, False))):
        clk.set(20.0 + idx * 350.0)
        tr.on_match_start(guid, owner_id=OWNER)
        clk.set(340.0 + idx * 350.0)
        tr.on_match_end(guid, playlist=11, owner_id=OWNER, won=won)
        clk.set(345.0 + idx * 350.0)
        if idx < 2:
            _append(log_path, _queue_block(345.0 + idx * 350.0, "11", 55.0000))
            tr.poll()
    assert tr.session_mmr(11) == 0

    # First catch-up +9 fits [W] or [W, W, L]; second +9 resolves it as [W] then [W], keeping [L, L]
    clk.set(1400.0)
    _append(log_path, _queue_block(1400.0, "11", 55.4500))  # 1209 (+9)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 0

    clk.set(1450.0)
    _append(log_path, _queue_block(1450.0, "11", 55.9000))  # 1218 (+9)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 0  # +18 from log minus two remaining losses

    clk.set(1800.0)
    _append(log_path, _queue_block(1800.0, "11", 55.0000))  # 1200 (-18 settles both losses)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 0

    # Case B: unknown match (win) followed by known win, then +9 arrives for the unknown match only
    sub = tmp_path / "unk_win"
    sub.mkdir()
    log2, tr2, clk2 = _tracker(sub)
    clk2.set(10.0)
    _append(log2, _queue_block(10.0, "11", 55.0000))  # 1200
    tr2.poll()
    clk2.set(20.0)
    tr2.on_match_start(GUID_1, owner_id=OWNER)
    clk2.set(340.0)
    tr2.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=None)
    clk2.set(360.0)
    tr2.on_match_start(GUID_2, owner_id=OWNER)
    clk2.set(680.0)
    tr2.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    assert tr2.session_mmr(11) == 9
    clk2.set(685.0)
    _append(log2, _queue_block(685.0, "11", 55.4500))  # 1209 (+9 settles unknown win; known win stays open)
    assert tr2.poll() == [{"event": "session", "playlist": 11, "total": 18}]
    assert tr2.session_mmr(11) == 18

    # Case C: partial catch-up on [W, L] with +10 keeps L open (+1), then -9 settles L without double-counting
    clk.set(1810.0)
    tr.on_match_start(GUID_5, owner_id=OWNER)
    clk.set(2130.0)
    tr.on_match_end(GUID_5, playlist=11, owner_id=OWNER, won=True)
    clk.set(2150.0)
    tr.on_match_start(GUID_6, owner_id=OWNER)
    clk.set(2470.0)
    tr.on_match_end(GUID_6, playlist=11, owner_id=OWNER, won=False)
    assert tr.session_mmr(11) == 0
    clk.set(2475.0)
    _append(log_path, _queue_block(2475.0, "11", 55.5000))  # 1210 (+10 settles GUID_5 only)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 1}]
    assert tr.session_mmr(11) == 1
    clk.set(2500.0)
    _append(log_path, _queue_block(2500.0, "11", 55.0500))  # 1201 (-9 settles GUID_6)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 1


def test_old_queue_cutoff_retains_later_loss_after_fault(tmp_path, monkeypatch):
    """Intent (queue-time cutoff): a delayed +44 placement reading queued before a later loss must not
    consume that loss when read after a fault."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()

    real_open = launchlog._open_shared
    monkeypatch.setattr(launchlog, "_open_shared", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(340.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    _append(log_path, _queue_block(345.0, "11", 57.2000))  # 1244 (+44, queued at 345s)

    clk.set(360.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(680.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=False)  # ended at 680s > 345s

    monkeypatch.setattr(launchlog, "_open_shared", real_open)
    # Recovering even more than 7,200 s later still honors the earlier queue timestamp cutoff.
    clk.set(8000.0)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 35}]
    assert tr.session_mmr(11) == 35


def test_cancelled_multi_search_fault_and_late_party_attribution(tmp_path, monkeypatch):
    """Intent (queue-to-match association): a cancelled multi-playlist search before a fault never shifts
    the solo baseline to double-count a win, and a late party queue line still marks its match non-solo."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11,13", 55.0000))  # cancelled search
    assert tr.poll() == []

    real_open = launchlog._open_shared
    monkeypatch.setattr(launchlog, "_open_shared", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    _append(log_path, _queue_block(50.0, "11", 55.0000))  # solo 1200 queued at 50s
    clk.set(65.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(380.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)  # ended at 380s > 50s
    _append(log_path, _queue_block(385.0, "11", 55.4500))  # solo 1209 queued at 385s

    monkeypatch.setattr(launchlog, "_open_shared", real_open)
    clk.set(390.0)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 9

    # Late party line written at 400s (buffered until after match 2 ends) must prevent step learning from match 2
    monkeypatch.setattr(launchlog, "_open_shared", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    _append(log_path, _queue_block(400.0, "11", 70.0000, pre=55.4500))  # party at 400s
    clk.set(415.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(730.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    _append(log_path, _queue_block(735.0, "11", 56.0500))  # solo 1221 (+12 from 1209, party game)

    monkeypatch.setattr(launchlog, "_open_shared", real_open)
    clk.set(740.0)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 21}]
    # Because match 2 was attributed to the late party queue at 400s, step stayed 9 (not 12)
    clk.set(760.0)
    tr.on_match_start(GUID_3, owner_id=OWNER)
    clk.set(1080.0)
    tr.on_match_end(GUID_3, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 30


def test_party_full_correction_party_first_and_no_queue_first(tmp_path):
    """Intent (party rules): four party wins at +8.6 after solo step 10 snap to full +44; party-first with
    either fresh or stale first solo line reconciles accurately; matches without a first queue line do too."""
    # Case A: Solo 1200 -> 1210 (step 10), then 4 party wins at +8.6 -> solo 1244.4 shows +44 (not +54)
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(340.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk.set(345.0)
    _append(log_path, _queue_block(345.0, "11", 55.5000))  # 1210 (+10 -> learns step 10)
    tr.poll()
    assert tr.session_mmr(11) == 10

    for idx, guid in enumerate((GUID_2, GUID_3, GUID_4, GUID_5)):
        t_q = 400.0 + idx * 350.0
        clk.set(t_q)
        _append(log_path, _queue_block(t_q, "11", 70.0000, pre=55.5000))  # party
        assert tr.poll() == []
        clk.set(t_q + 15.0)
        tr.on_match_start(guid, owner_id=OWNER)
        clk.set(t_q + 335.0)
        tr.on_match_end(guid, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 50  # 10 + 4*10

    clk.set(1800.0)
    _append(log_path, _queue_block(1800.0, "11", 57.2200))  # 1244.4 -> 1244 (+34.4 across 4 party wins)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 44}]
    assert tr.session_mmr(11) == 44

    # Case B: Party first (W, W), first solo line REPEATS pre-party 1200 (stale!), then Loss -> +9
    sub = tmp_path / "party_stale"
    sub.mkdir()
    log2, tr2, clk2 = _tracker(sub)
    for idx, guid in enumerate((GUID_1, GUID_2)):
        clk2.set(10.0 + idx * 350.0)
        _append(log2, _queue_block(10.0 + idx * 350.0, "11", 70.0, pre=55.0))
        tr2.poll()
        clk2.set(25.0 + idx * 350.0)
        tr2.on_match_start(guid, owner_id=OWNER)
        clk2.set(345.0 + idx * 350.0)
        tr2.on_match_end(guid, playlist=11, owner_id=OWNER, won=True)
    assert tr2.session_mmr(11) == 18

    clk2.set(700.0)
    _append(log2, _queue_block(700.0, "11", 55.0000))  # stale 1200 (neither party win reflected yet)
    assert tr2.poll() == []
    assert tr2.session_mmr(11) == 18

    clk2.set(715.0)
    tr2.on_match_start(GUID_3, owner_id=OWNER)
    clk2.set(1035.0)
    tr2.on_match_end(GUID_3, playlist=11, owner_id=OWNER, won=False)
    assert tr2.session_mmr(11) == 9

    clk2.set(1040.0)
    _append(log2, _queue_block(1040.0, "11", 55.4500))  # 1209 (+9 = W + W + L)
    assert tr2.poll() == []
    assert tr2.session_mmr(11) == 9

    clk2.set(1055.0)
    tr2.on_match_start(GUID_4, owner_id=OWNER)
    clk2.set(1375.0)
    tr2.on_match_end(GUID_4, playlist=11, owner_id=OWNER, won=True)
    clk2.set(1380.0)
    _append(log2, _queue_block(1380.0, "11", 55.9000))  # 1218 (+18)
    assert tr2.poll() == []
    assert tr2.session_mmr(11) == 18

    # Case C: Party first (W, W), fresh solo 1218, then Loss -> 1209 (+9); also no-queue-first (rejoin)
    for tag, with_party_q in (("party_fresh", True), ("no_queue_first", False)):
        d = tmp_path / tag
        d.mkdir()
        lp, t, c = _tracker(d)
        for idx, guid in enumerate((GUID_1, GUID_2)):
            if with_party_q:
                c.set(10.0 + idx * 350.0)
                _append(lp, _queue_block(10.0 + idx * 350.0, "11", 70.0, pre=55.0, include_pre=(idx == 0)))
                t.poll()
            c.set(25.0 + idx * 350.0)
            t.on_match_start(guid, owner_id=OWNER)
            c.set(345.0 + idx * 350.0)
            t.on_match_end(guid, playlist=11, owner_id=OWNER, won=True)
        c.set(700.0)
        _append(lp, _queue_block(700.0, "11", 55.9000))  # fresh solo 1218
        assert t.poll() == []
        assert t.session_mmr(11) == 18
        c.set(715.0)
        t.on_match_start(GUID_3, owner_id=OWNER)
        c.set(1035.0)
        t.on_match_end(GUID_3, playlist=11, owner_id=OWNER, won=False)
        c.set(1040.0)
        _append(lp, _queue_block(1040.0, "11", 55.4500))  # 1209 (-9 -> +9)
        assert t.poll() == []
        assert t.session_mmr(11) == 9


def test_mid_run_start_protects_multiple_wins_and_handles_rl_restart(tmp_path):
    """Intent (mid-run start & RL restart): protects multiple open wins from an earlier opposite-sign loss,
    also resolves two unseen losses plus one win cleanly, and resets on log rotation."""
    # Case A: 1200 repeated, win twice, then 1191 (earlier loss) -> preserves both wins (+9), then 1209 -> +9
    log_path, tr, clk = _tracker(tmp_path)
    _append(log_path, _queue_block(10.0, "11", 55.0000))
    _append(log_path, _queue_block(350.0, "11", 55.0000))
    clk.set(360.0)
    tr.poll()

    clk.set(370.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(690.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk.set(710.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(1030.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 18

    clk.set(1035.0)
    _append(log_path, _queue_block(1035.0, "11", 54.5500))  # 1191 (-9 earlier loss)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 9}]
    assert tr.session_mmr(11) == 9

    clk.set(1080.0)
    _append(log_path, _queue_block(1080.0, "11", 55.4500))  # 1209 (+18 settles both wins)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 9

    # Case B: 2 unseen losses before mid-run start, then 1 win, then 1191 (-9 covering all 3), then win -> 0
    sub = tmp_path / "midrun_two_losses"
    sub.mkdir()
    log2, tr2, clk2 = _tracker(sub)
    _append(log2, _queue_block(10.0, "11", 55.0000))
    _append(log2, _queue_block(350.0, "11", 55.0000))
    clk2.set(360.0)
    tr2.poll()
    clk2.set(370.0)
    tr2.on_match_start(GUID_1, owner_id=OWNER)
    clk2.set(690.0)
    tr2.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk2.set(695.0)
    _append(log2, _queue_block(695.0, "11", 54.5500))  # 1191 (-9 = L + L + W)
    tr2.poll()
    assert tr2.session_mmr(11) == -9
    clk2.set(710.0)
    tr2.on_match_start(GUID_2, owner_id=OWNER)
    clk2.set(1030.0)
    tr2.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    clk2.set(1035.0)
    _append(log2, _queue_block(1035.0, "11", 55.0000))  # 1200 (+9 -> 0)
    tr2.poll()
    assert tr2.session_mmr(11) == 0

    # Case C: mid-run start after changed solo lines (not repeated) still learns an unsettled +15 step on match 1
    sub3 = tmp_path / "midrun_learns_step"
    sub3.mkdir()
    log3, tr3, clk3 = _tracker(sub3)
    _append(log3, _queue_block(10.0, "11", 55.0000))  # 1200
    _append(log3, _queue_block(350.0, "11", 55.7500))  # 1215 (+15 before Backpost opened)
    clk3.set(360.0)
    tr3.poll()
    clk3.set(370.0)
    tr3.on_match_start(GUID_1, owner_id=OWNER)
    clk3.set(690.0)
    tr3.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk3.set(695.0)
    _append(log3, _queue_block(695.0, "11", 56.5000))  # 1230 (+15 -> learns 15)
    tr3.poll()
    assert tr3.session_mmr(11) == 30
    clk3.set(710.0)
    tr3.on_match_start(GUID_2, owner_id=OWNER)
    clk3.set(1030.0)
    tr3.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    assert tr3.session_mmr(11) == 45  # 30 + learned 15

    # Log rotation resets cleanly
    log_path.write_bytes(b"")
    clk.set(2000.0)
    _append(log_path, HEAD_LINES + _queue_block(2000.0, "11", 55.9000))
    assert tr.poll() == []
    assert tr.session_mmr(11) is None
    tr.on_match_start(GUID_3, owner_id=OWNER)
    assert tr.session_mmr(11) == 0


def test_early_poll_reconciles_once_without_double_count(tmp_path):
    """An early Launch.log poll ahead of on_match_end (both with no backlog and with an earlier open win)
    reconciles once without double-counting or learning a doubled step."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)

    # Case A: poll advances before match 1 ends
    clk.set(345.0)
    _append(log_path, _queue_block(345.0, "11", 55.4500))  # 1209 (+9)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 9}]
    assert tr.session_mmr(11) == 9
    clk.set(346.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9

    # Case B: repeat after win 1, then +18 polled while win 2 is active before win 2 ends
    sub = tmp_path / "backlog"
    sub.mkdir()
    log2, tr2, clk2 = _tracker(sub)
    clk2.set(10.0)
    _append(log2, _queue_block(10.0, "11", 55.0000))  # 1200
    tr2.poll()
    clk2.set(20.0)
    tr2.on_match_start(GUID_1, owner_id=OWNER)
    clk2.set(320.0)
    tr2.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk2.set(330.0)
    _append(log2, _queue_block(330.0, "11", 55.0000))  # repeated 1200
    tr2.poll()
    clk2.set(350.0)
    tr2.on_match_start(GUID_2, owner_id=OWNER)
    clk2.set(649.0)
    _append(log2, _queue_block(649.0, "11", 55.9000))  # 1218 polled before GUID_2 ends
    tr2.poll()
    clk2.set(650.0)
    tr2.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    assert tr2.session_mmr(11) == 18
    # Learned step stayed 9 (not 18), so win 3 counts +9 -> +27
    clk2.set(670.0)
    tr2.on_match_start(GUID_3, owner_id=OWNER)
    clk2.set(970.0)
    tr2.on_match_end(GUID_3, playlist=11, owner_id=OWNER, won=True)
    assert tr2.session_mmr(11) == 27


def test_delayed_unsettled_step_preserves_later_loss(tmp_path):
    """A delayed +15 reading for an earlier win after a later loss settles the win and preserves the loss."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(320.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk.set(330.0)
    _append(log_path, _queue_block(330.0, "11", 55.0000))  # repeated 1200
    tr.poll()
    clk.set(350.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(650.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=False)
    assert tr.session_mmr(11) == 0

    clk.set(660.0)
    _append(log_path, _queue_block(660.0, "11", 55.7500))  # 1215 (+15 for GUID_1 only)
    tr.poll()
    assert tr.session_mmr(11) == 6  # +15 anchor minus preserved -9 loss


def test_party_mixed_results_applies_full_correction(tmp_path):
    """Four party wins of 10.25 and four party losses of 8.5 settle to the full +7 solo reading."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()

    t = 20.0
    for idx, won in enumerate([True, False, True, False, True, False, True, False], start=1):
        clk.set(t)
        _append(log_path, _queue_block(t, "11", 55.0000, pre=58.0000))  # party queue
        tr.poll()
        g = f"{idx:032X}"
        clk.set(t + 10.0)
        tr.on_match_start(g, owner_id=OWNER)
        clk.set(t + 300.0)
        tr.on_match_end(g, playlist=11, owner_id=OWNER, won=won)
        t += 320.0
    assert tr.session_mmr(11) == 0

    clk.set(t)
    _append(log_path, _queue_block(t, "11", 55.3500))  # 1207 (+7 net from 4x10.25 - 4x8.5)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 7}]
    assert tr.session_mmr(11) == 7

    # Three party wins of 10 and two party losses of 8.5 move 1207 to 1220 (+13 net -> +20 total, not +11).
    for idx, won in enumerate([True, True, True, False, False], start=9):
        clk.set(t + 10.0)
        _append(log_path, _queue_block(t + 10.0, "11", 55.3500, pre=58.0000))  # party queue
        tr.poll()
        g = f"{idx:032X}"
        clk.set(t + 20.0)
        tr.on_match_start(g, owner_id=OWNER)
        clk.set(t + 310.0)
        tr.on_match_end(g, playlist=11, owner_id=OWNER, won=won)
        t += 330.0
    clk.set(t)
    _append(log_path, _queue_block(t, "11", 56.0000))  # 1220 (+13 from 1207 -> +20 total)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 20}]
    assert tr.session_mmr(11) == 20


def test_exact_fractional_step_avoids_drift_over_five_wins(tmp_path):
    """Keeping the exact fractional step (8.6) and rounding only the shown total avoids losing points
    over five consecutive wins with repeated log lines."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200.0
    tr.poll()

    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(320.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk.set(330.0)
    _append(log_path, _queue_block(330.0, "11", 55.4300))  # 1208.6 (+8.6 -> displays +9, learns 8.6)
    tr.poll()
    assert tr.session_mmr(11) == 9

    t = 350.0
    for idx in range(2, 7):
        g = f"{idx:032X}"
        clk.set(t)
        tr.on_match_start(g, owner_id=OWNER)
        clk.set(t + 300.0)
        tr.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
        clk.set(t + 310.0)
        _append(log_path, _queue_block(t + 310.0, "11", 55.4300))  # repeated
        tr.poll()
        t += 320.0
    # 1208.6 + 5 * 8.6 = 1251.6 -> rounds to 1252 (+52), not +49 (from truncated 8) or +54 (from rounded 9)
    assert tr.session_mmr(11) == 52


def test_placement_and_unsettled_rank_steps(tmp_path):
    """Intent (step range): unsettled-rank steps in [5, 18] (e.g. +15) are learned, while an extreme
    placement jump (+44) snaps the total without corrupting future step estimates."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()

    # Unsettled rank step +15 is learned even when the queue written at 345s is polled after match 2 starts at 354s.
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(340.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    _append(log_path, _queue_block(345.0, "11", 55.7500))  # 1215 (+15), queued 9s before match 2 starts
    clk.set(354.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(355.0)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 15}]
    clk.set(680.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=False)
    assert tr.session_mmr(11) == 0  # 15 - learned 15 (not +6 from stale early_credit)

    # Extreme placement jump (+44) snaps the total while keeping learned step 15 (not 44).
    clk.set(685.0)
    _append(log_path, _queue_block(685.0, "11", 55.0000))  # 1200 (0)
    tr.poll()
    clk.set(700.0)
    tr.on_match_start(GUID_3, owner_id=OWNER)
    clk.set(1000.0)
    tr.on_match_end(GUID_3, playlist=11, owner_id=OWNER, won=True)
    clk.set(1005.0)
    _append(log_path, _queue_block(1005.0, "11", 57.2000))  # 1244 (+44 placement)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 44}]
    clk.set(1020.0)
    tr.on_match_start(GUID_4, owner_id=OWNER)
    clk.set(1320.0)
    tr.on_match_end(GUID_4, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 59  # 44 + 15 (not +44)

    # Delayed +44 placement after three wins never teaches 44 / 3 (~15) as the normal step
    sub = tmp_path / "placement_after_three"
    sub.mkdir()
    log2, tr2, clk2 = _tracker(sub)
    clk2.set(10.0)
    _append(log2, _queue_block(10.0, "11", 55.0000))  # 1200
    tr2.poll()
    for idx, g in enumerate((GUID_1, GUID_2, GUID_3), start=1):
        clk2.set(idx * 350.0 - 300.0)
        tr2.on_match_start(g, owner_id=OWNER)
        clk2.set(idx * 350.0)
        tr2.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
    clk2.set(1060.0)
    _append(log2, _queue_block(1060.0, "11", 57.2000))  # 1244 (+44 over 3 wins)
    tr2.poll()
    assert tr2.session_mmr(11) == 44
    clk2.set(1080.0)
    tr2.on_match_start(GUID_4, owner_id=OWNER)
    clk2.set(1380.0)
    tr2.on_match_end(GUID_4, playlist=11, owner_id=OWNER, won=True)
    assert tr2.session_mmr(11) == 53  # 44 + 9 (not 44 + 15)


def test_multi_playlist_and_non_ranked_modes(tmp_path):
    """Multi-playlist queues keep counted totals visible and separate per playlist; non-ranked playlists return None."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11,13", 55.0000))
    assert tr.poll() == []
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    assert tr.session_mmr(11) == 0 and tr.session_mmr(13) == 0
    clk.set(340.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9 and tr.session_mmr(13) == 0

    for idx, pl in enumerate((2, 28, 34), start=1):
        clk.set(400.0 + idx * 10.0)
        _append(log_path, _queue_block(400.0 + idx * 10.0, str(pl), 56.0 + idx))
        assert tr.poll() == []
        assert tr.session_mmr(pl) is None
        tr.on_match_end(f"{idx:032X}", playlist=pl, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9 and tr.session_mmr(13) == 0

    clk.set(500.0)
    _append(log_path, _queue_block(500.0, "11", 55.4500))  # 1209
    assert tr.poll() == []
    assert tr.session_mmr(11) == 9 and tr.session_mmr(13) == 0


def test_no_contest_forfeit_unknown_result_and_rejoin(tmp_path):
    """No-contest counts 0, forfeit counts win/loss, unknown result settles from log, and rejoin counts once."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()

    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(40.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=None, no_contest=True)
    assert tr.session_mmr(11) == 0

    clk.set(50.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(370.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True, no_contest=False)
    assert tr.session_mmr(11) == 9
    clk.set(375.0)
    _append(log_path, _queue_block(375.0, "11", 55.4500))  # 1209
    tr.poll()

    clk.set(390.0)
    tr.on_match_start(GUID_3, owner_id=OWNER)
    clk.set(600.0)
    tr.on_match_end(GUID_3, playlist=11, owner_id=OWNER, won=None, no_contest=False)
    assert tr.session_mmr(11) == 9
    clk.set(605.0)
    _append(log_path, _queue_block(605.0, "11", 55.0000))  # 1200 (-9)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 0}]
    assert tr.session_mmr(11) == 0

    # Unknown result + Win, then -9 settles only the unknown Loss while Win stays open
    clk.set(620.0)
    tr.on_match_start(GUID_4, owner_id=OWNER)
    clk.set(800.0)
    tr.on_match_end(GUID_4, playlist=11, owner_id=OWNER, won=None)
    clk.set(820.0)
    tr.on_match_start(GUID_5, owner_id=OWNER)
    clk.set(1140.0)
    tr.on_match_end(GUID_5, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9
    clk.set(1145.0)
    _append(log_path, _queue_block(1145.0, "11", 54.5500))  # 1191 (-9)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 0}]
    clk.set(1180.0)
    _append(log_path, _queue_block(1180.0, "11", 55.0000))  # 1200 (+9)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 0

    # Rejoin removes premature open entry and counts final result once
    clk.set(1200.0)
    tr.on_match_start(GUID_6, owner_id=OWNER)
    clk.set(1300.0)
    tr.on_match_end(GUID_6, playlist=11, owner_id=OWNER, won=None)
    clk.set(1320.0)
    tr.on_match_start(GUID_6, owner_id=OWNER)
    clk.set(1500.0)
    tr.on_match_end(GUID_6, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9


def test_account_unconfirmed_or_foreign_run_shows_nothing(tmp_path):
    """Unconfirmed runs, foreign accounts, and empty owner_ids show nothing; spectated matches do not taint."""
    log_path, tr, clk = _tracker(tmp_path, owner_ids=(OWNER,))
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))
    clk.set(350.0)
    _append(log_path, _queue_block(350.0, "11", 55.4500))
    tr.poll()
    assert tr.session_mmr(11) is None

    clk.set(360.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(680.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 18
    clk.set(700.0)
    tr.on_match_start(GUID_2, owner_id=None)
    clk.set(1000.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=None, won=False)
    assert tr.session_mmr(11) == 18

    tr.on_match_start(GUID_3, owner_id=OTHER)
    tr.on_match_end(GUID_3, playlist=11, owner_id=OTHER, won=True)
    clk.set(1050.0)
    _append(log_path, _queue_block(1050.0, "11", 56.3500))
    assert tr.poll() == []
    assert tr.session_mmr(11) is None

    sub = tmp_path / "sub"
    sub.mkdir()
    log2, tr2, clk2 = _tracker(sub, owner_ids=())
    clk2.set(10.0)
    _append(log2, _queue_block(10.0, "11", 55.0000))
    tr2.poll()
    tr2.on_match_start(GUID_1, owner_id=OWNER)
    tr2.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    assert tr2.session_mmr(11) is None


def test_cut_line_waits_for_newline_then_parses_cleanly(tmp_path):
    """A partial line without a trailing newline stays unread until its rest arrives."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))
    tr.poll()
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(345.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9

    q2 = _queue_block(350.0, "11", 55.5000)  # 1210 (+10)
    _append(log_path, q2[:3], end_newline=True)
    half, rest = q2[3][:48], q2[3][48:]
    with open(log_path, "ab") as fh:
        fh.write(half.encode("utf-8"))
    clk.set(350.0)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 9

    with open(log_path, "ab") as fh:
        fh.write((rest + "\r\n").encode("utf-8"))
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 10}]
    assert tr.session_mmr(11) == 10


def test_secrets_and_raw_lines_are_never_kept_or_logged(tmp_path, capsys):
    """The reader never retains or logs the log head, tokens, or any raw log line."""
    log_path, tr, clk = _tracker(tmp_path)
    malformed_secret = "MALFORMED_SECRET_TOKEN_XYZ987"
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))
    tr.poll()
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(345.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk.set(350.0)
    _append(log_path, [
        f"[9999.99] Matchmaking: Pre-divide PartyLeaderMMR: {'9' * 400} {malformed_secret}",
        f"[12.34.56] Matchmaking: {malformed_secret}",
        *_queue_block(350.0, "11", 55.5000),
    ])
    ev = tr.poll()
    captured = capsys.readouterr()

    blob = repr(tr.__dict__) + repr(tr._tail.__dict__) + repr(ev) + captured.out + captured.err
    for secret in (*SECRETS, malformed_secret):
        assert secret not in blob, secret


def test_read_fault_keeps_counted_total_and_recovers_without_double_count(tmp_path, monkeypatch):
    """Read faults never hide counted totals, preserve the cursor, and reconcile without double-counting."""
    log_path, tr, clk = _tracker(tmp_path)
    real_open = launchlog._open_shared
    monkeypatch.setattr(launchlog, "_open_shared", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # Q1: 1200 at 10s
    clk.set(12.0)
    assert tr.poll() == []
    clk.set(25.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    assert tr.session_mmr(11) == 0
    clk.set(345.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 9
    _append(log_path, _queue_block(350.0, "11", 55.4500))  # Q2: 1209 at 350s

    monkeypatch.setattr(launchlog, "_open_shared", real_open)
    clk.set(355.0)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 9

    monkeypatch.setattr(launchlog, "_open_shared", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    clk.set(370.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(695.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    _append(log_path, _queue_block(700.0, "11", 55.9500))  # Q3: 1219 (+10)
    clk.set(702.0)
    assert tr.poll() == []
    assert tr.session_mmr(11) == 18

    monkeypatch.setattr(launchlog, "_open_shared", real_open)
    clk.set(705.0)
    assert tr.poll() == [{"event": "session", "playlist": 11, "total": 19}]
    assert tr.session_mmr(11) == 19

    tr.rl_closed()
    assert tr.session_mmr(11) is None


def test_off_thread_watch_polls_and_emits_without_touching_real_log(tmp_path):
    """LiveMmrWatch polls off-thread and posts session corrections without pill events."""
    clk = _Clock()
    log_path = tmp_path / "Launch.log"
    _append(log_path, HEAD_LINES + _queue_block(10.0, "11", 55.0000))
    got = []
    arrived = threading.Event()

    def emit(msg):
        got.append(msg)
        if msg[1].get("event") == "session":
            arrived.set()

    watch = live_mmr.LiveMmrWatch(
        owner_ids=(OWNER,),
        emit=emit,
        rl_running=lambda: True,
        log_path=log_path,
        poll_s=0.02,
        clock=clk,
    )
    thread = watch.start()
    try:
        assert thread is not None and thread is not threading.current_thread() and thread.daemon
        deadline = time.monotonic() + 2.0
        while not watch.has_baseline(11) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert watch.has_baseline(11)
        clk.set(20.0)
        watch.on_match_start(GUID_1, owner_id=OWNER)
        assert watch.session_mmr(11) == 0
        clk.set(345.0)
        watch.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
        assert watch.session_mmr(11) == 9
        clk.set(350.0)
        _append(log_path, _queue_block(350.0, "11", 55.5000))
        assert arrived.wait(2.0), got
        assert got == [("mmr", {"event": "session", "playlist": 11, "total": 10})]
        assert watch.session_mmr(11) == 10
    finally:
        watch.stop()
        if thread is not None:
            thread.join(2.0)


def test_switching_playlists_keeps_each_playlist_total_and_step_separate(tmp_path):
    """Switching from 2v2 to 3v3 keeps each playlist's total and learned step separate."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))
    tr.poll()
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(345.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk.set(350.0)
    _append(log_path, _queue_block(350.0, "11", 55.5000))  # 2v2 learns 10
    tr.poll()
    assert tr.session_mmr(11) == 10 and tr.session_mmr(13) == 0

    clk.set(400.0)
    _append(log_path, _queue_block(400.0, "13", 50.0000))
    assert tr.poll() == []
    clk.set(415.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(735.0)
    tr.on_match_end(GUID_2, playlist=13, owner_id=OWNER, won=True)
    assert tr.session_mmr(13) == 9  # 3v3 keeps default step 9
    assert tr.session_mmr(11) == 10


def test_overlay_mmr_routes_session_to_lobby_and_ignores_pill():
    """Overlay routes session MMR updates to lobby and ignores any pill MMR event."""
    from backpost import overlay
    panel = overlay.Overlay(playlists=[11, 13])
    ctrl_msgs, lobby_msgs = [], []
    panel.controller = SimpleNamespace(on_message=ctrl_msgs.append, payload=None, state="hidden")
    panel.lobby = SimpleNamespace(active=True, guid=GUID_1, on_watch=lobby_msgs.append)
    panel.mmr_watch = SimpleNamespace(session_mmr=lambda pid: 18 if pid == 11 else None)

    assert panel._lobby_session_mmr(11) == 18
    assert panel._lobby_session_mmr(13) is None

    panel._mmr_message({"event": "pill", "match_guid": GUID_1, "playlist": 11, "delta": 9})
    assert ctrl_msgs == []
    panel._mmr_message({"event": "session", "playlist": 11, "total": 18})
    assert lobby_msgs == [{"event": "mmr", "guid": GUID_1, "playlist": 11, "total": 18}]


def test_live_client_wires_lobby_view_outcomes_hooks_and_abandon(tmp_path, monkeypatch):
    """Intent (end-to-end LiveClient -> LiveMmrWatch -> LobbyView): verifies Game.Teams scores, match 1
    LobbyView payload showing ±0, match 2 showing +9, counting before match_end_hooks, score-decided
    MatchDestroyed (win and loss), early departure (> TEARDOWN_LEAVE_S), unresolved _abandon departure,
    forfeit win while trailing, no-contest, rejoin, and foreign account suppression."""
    db_path = tmp_path / "backpost.db"
    db.connect(str(db_path)).close()
    clk = _Clock()
    monkeypatch.setattr(live.time, "time", clk)
    log_path = tmp_path / "Launch.log"
    _append(log_path, HEAD_LINES + _queue_block(10.0, "11", 55.0000))  # 1200

    overlay_q: queue.Queue = queue.Queue()
    watch = live_mmr.LiveMmrWatch(owner_ids=(OWNER,), emit=overlay_q.put, rl_running=lambda: True,
                                  log_path=log_path, clock=clk)
    watch.tracker.poll()
    client = live.LiveClient(owner_ids=(OWNER,), db_path=db_path, overlay=SimpleNamespace(q=overlay_q))
    client.mmr_watch = watch

    sink: list[dict] = []
    view = lobby.LobbyView(
        sink=sink.append,
        settings=lambda: dict(lobby.DEFAULT_SETTINGS),
        post=overlay_q.put,
        runner=lambda fn: fn(),
        numbers_fn=lambda *a, **kw: {"players": {}, "session": {"wins": 0, "losses": 0}},
        session_mmr=watch.session_mmr,
    )

    def drain_lobby():
        while not overlay_q.empty():
            msg = overlay_q.get_nowait()
            if msg[0] == "lobby":
                view.on_watch(msg[1])

    owner_primary = "Epic|fakeowner000000000000000000000001|0"
    mate_primary = "Epic|fakemate000000000000000000000000009|0"
    rival_primary = "Epic|fakerival000000000000000000000002|0"
    rival2_primary = "Epic|fakerival000000000000000000000003|0"
    full_players = [
        {"PrimaryId": owner_primary, "Name": "Me", "TeamNum": 0, "Score": 200, "Goals": 2, "Assists": 0, "Saves": 1, "Shots": 3},
        {"PrimaryId": mate_primary, "Name": "Mate", "TeamNum": 0, "Score": 150, "Goals": 0, "Assists": 1, "Saves": 1, "Shots": 1},
        {"PrimaryId": rival_primary, "Name": "Rival", "TeamNum": 1, "Score": 100, "Goals": 1, "Assists": 0, "Saves": 0, "Shots": 2},
        {"PrimaryId": rival2_primary, "Name": "Rival2", "TeamNum": 1, "Score": 90, "Goals": 0, "Assists": 0, "Saves": 1, "Shots": 1},
    ]

    def send(ev_name, data, sec):
        clk.set(sec)
        client._handle(json.dumps({"Event": ev_name, "Data": data}), now_s=sec)

    def state_data(guid, own_score, opp_score, clock_s=300, players=full_players):
        return {
            "MatchGuid": guid,
            "Game": {
                "PlaylistId": 11,
                "TimeSeconds": clock_s,
                "Teams": [{"TeamNum": 0, "Score": own_score}, {"TeamNum": 1, "Score": opp_score}],
            },
            "Players": players,
        }

    hook_saw_total: list[int | None] = []
    client.match_end_hooks.append(lambda _st: hook_saw_total.append(watch.session_mmr(11)))

    try:
        # Match 1: LobbyView payload immediately receives session_mmr == 0 (±0)
        send("UpdateState", state_data(GUID_1, 0, 0, 300), 20.0)
        drain_lobby()
        assert sink[-1]["data"]["session_mmr"] == 0

        # Missing owner on final UpdateState does not taint run; Win counts BEFORE match_end_hooks run
        send("UpdateState", state_data(GUID_1, 2, 1, 0, players=full_players[1:]), 330.0)
        send("RoundStarted", {"MatchGuid": GUID_1}, 331.0)
        send("MatchEnded", {"MatchGuid": GUID_1, "WinnerTeamNum": 0}, 340.0)
        assert hook_saw_total[-1] == 9
        assert watch.session_mmr(11) == 9

        # Match 2: LobbyView payload immediately receives session_mmr == 9 before any new queue line
        send("UpdateState", state_data(GUID_2, 0, 0, 300), 360.0)
        drain_lobby()
        assert sink[-1]["data"]["session_mmr"] == 9
        # Forfeit win while trailing (0-2 in Game.Teams, WinnerTeamNum=0) counts +9 -> +18
        send("UpdateState", state_data(GUID_2, 0, 2, 200), 460.0)
        send("MatchEnded", {"MatchGuid": GUID_2, "WinnerTeamNum": 0}, 465.0)
        assert watch.session_mmr(11) == 18

        # Match 3: No-contest (WinnerTeamNum=-1) counts 0 -> stays +18
        send("UpdateState", state_data(GUID_3, 0, 0, 300), 500.0)
        send("MatchEnded", {"MatchGuid": GUID_3, "WinnerTeamNum": -1}, 505.0)
        assert watch.session_mmr(11) == 18

        # Match 4: MatchDestroyed decided by score (Win 2-1, no MatchEnded) counts +9 -> +27
        send("UpdateState", state_data(GUID_4, 2, 1, 150), 550.0)
        send("MatchDestroyed", {"MatchGuid": GUID_4}, 560.0)
        assert watch.session_mmr(11) == 27

        # Match 5: MatchDestroyed decided by score (Loss 0-2, no MatchEnded) counts -9 -> +18
        send("UpdateState", state_data(GUID_5, 0, 2, 150), 600.0)
        send("MatchDestroyed", {"MatchGuid": GUID_5}, 610.0)
        assert watch.session_mmr(11) == 18

        # Match 6: Owner early leave with > TEARDOWN_LEAVE_S (9 s) before MatchDestroyed counts 0 (unknown),
        # then rejoining GUID_6 clears the premature open entry (requires _mmr_guid reset at end) before losing once.
        send("UpdateState", state_data(GUID_6, 0, 1, 250), 650.0)
        send("PlayerLeft", {"PrimaryId": owner_primary, "MatchGuid": GUID_6}, 660.0)
        send("MatchDestroyed", {"MatchGuid": GUID_6}, 669.0)
        assert watch.session_mmr(11) == 18
        send("UpdateState", state_data(GUID_6, 0, 2, 100), 680.0)
        # While rejoined GUID_6 is still live, a new log number covering prior matches must not see GUID_6 open.
        assert all(m.guid != live.normalize_guid(GUID_6) for m in watch.tracker._playlists[11].open)
        send("MatchEnded", {"MatchGuid": GUID_6, "WinnerTeamNum": 1}, 690.0)
        assert watch.session_mmr(11) == 9

        # Match 7: Unresolved departure with NO end event (_abandon fires on next match start):
        # Case 7a (queue line still stale before next start): delayed -9 settles GUID_7 without erasing next win.
        clk.set(695.0)
        _append(log_path, _queue_block(695.0, "11", 55.4500))  # settle session at 1209 (+9)
        watch.tracker.poll()
        assert watch.session_mmr(11) == 9
        send("UpdateState", state_data(GUID_7, 0, 2, 200), 710.0)
        send("RoundStarted", {"MatchGuid": GUID_7}, 712.0)
        send("PlayerLeft", {"PrimaryId": owner_primary, "MatchGuid": GUID_7}, 715.0)
        clk.set(780.0)
        _append(log_path, _queue_block(780.0, "11", 55.4500))  # real queue line (still stale 1209) before next start
        watch.tracker.poll()
        guid_8 = "2" * 32
        send("UpdateState", state_data(guid_8, 1, 0, 0), 800.0)
        send("MatchEnded", {"MatchGuid": guid_8, "WinnerTeamNum": 0}, 810.0)
        assert watch.session_mmr(11) == 18  # +9 anchor + GUID_7(0) + guid_8(+9)
        clk.set(815.0)
        _append(log_path, _queue_block(815.0, "11", 55.0000))  # 1200 (-9 settles GUID_7, keeps guid_8 +9)
        watch.tracker.poll()
        assert watch.session_mmr(11) == 9
        clk.set(840.0)
        _append(log_path, _queue_block(840.0, "11", 55.4500))  # 1209 (+9 settles guid_8)
        watch.tracker.poll()
        assert watch.session_mmr(11) == 9

        # Case 7b (real queue line already settled both prior win and lost match BEFORE next match start):
        # _abandon reports GUID_9 late; it must not be re-added as open to double-count the following win.
        guid_9a, guid_9b, guid_9c = "4" * 32, "5" * 32, "6" * 32
        send("UpdateState", state_data(guid_9a, 1, 0, 0), 850.0)
        send("MatchEnded", {"MatchGuid": guid_9a, "WinnerTeamNum": 0}, 860.0)  # +9 -> +18
        clk.set(865.0)
        _append(log_path, _queue_block(865.0, "11", 55.4500))  # stale 1209
        watch.tracker.poll()
        send("UpdateState", state_data(guid_9b, 0, 2, 200), 880.0)
        send("RoundStarted", {"MatchGuid": guid_9b}, 882.0)
        send("PlayerLeft", {"PrimaryId": owner_primary, "MatchGuid": guid_9b}, 885.0)
        clk.set(920.0)
        _append(log_path, _queue_block(920.0, "11", 55.4700))  # 1209.4 (net of guid_9a +9 & guid_9b -9) BEFORE next start
        watch.tracker.poll()
        send("UpdateState", state_data(guid_9c, 1, 0, 0), 940.0)
        send("MatchEnded", {"MatchGuid": guid_9c, "WinnerTeamNum": 0}, 950.0)  # +9 -> +18
        clk.set(960.0)
        _append(log_path, _queue_block(960.0, "11", 55.9200))  # 1218.4 (+18 total)
        watch.tracker.poll()
        assert watch.session_mmr(11) == 18
        # Late unknown match whose end precedes anchor_at (with no early_credit) must not reopen a settled match.
        watch.on_match_end("7" * 32, playlist=11, owner_id=OWNER, won=None, no_contest=False, at=clk() - 75.0)
        assert not watch.tracker._playlists[11].open

        # Separate run whose matches never name the owner shows nothing
        sub = tmp_path / "other_run"
        sub.mkdir()
        other_log = sub / "Launch.log"
        _append(other_log, HEAD_LINES + _queue_block(10.0, "11", 55.0000))
        other_watch = live_mmr.LiveMmrWatch(owner_ids=(OWNER,), emit=overlay_q.put, rl_running=lambda: True,
                                            log_path=other_log, clock=clk)
        other_watch.tracker.poll()
        client.mmr_watch = other_watch
        send("UpdateState", state_data("3" * 32, 1, 0, 10, players=full_players[2:]), 900.0)
        send("MatchEnded", {"MatchGuid": "3" * 32, "WinnerTeamNum": 0}, 905.0)
        clk.set(910.0)
        _append(other_log, _queue_block(910.0, "11", 55.4500))
        assert other_watch.tracker.poll() == []
        assert other_watch.session_mmr(11) is None
    finally:
        if client._con is not None:
            client._con.close()


def test_early_leave_while_ahead_within_teardown_window_counts_as_unknown(tmp_path, monkeypatch):
    """Leaving while ahead (1-0) with MatchDestroyed within 1 s counts as unknown (0) until the log settles it."""
    db_path = tmp_path / "backpost.db"
    db.connect(str(db_path)).close()
    clk = _Clock()
    monkeypatch.setattr(live.time, "time", clk)
    log_path = tmp_path / "Launch.log"
    _append(log_path, HEAD_LINES + _queue_block(10.0, "11", 55.0000))  # 1200

    overlay_q: queue.Queue = queue.Queue()
    watch = live_mmr.LiveMmrWatch(owner_ids=(OWNER,), emit=overlay_q.put, rl_running=lambda: True,
                                  log_path=log_path, clock=clk)
    watch.tracker.poll()
    client = live.LiveClient(owner_ids=(OWNER,), db_path=db_path, overlay=SimpleNamespace(q=overlay_q))
    client.mmr_watch = watch

    owner_primary = "Epic|fakeowner000000000000000000000001|0"
    rival_primary = "Epic|fakerival000000000000000000000002|0"
    players = [
        {"PrimaryId": owner_primary, "Name": "Me", "TeamNum": 0, "Score": 150, "Goals": 1, "Assists": 0, "Saves": 0, "Shots": 1},
        {"PrimaryId": rival_primary, "Name": "Rival", "TeamNum": 1, "Score": 50, "Goals": 0, "Assists": 0, "Saves": 0, "Shots": 0},
    ]

    def send(ev_name, data, sec):
        clk.set(sec)
        client._handle(json.dumps({"Event": ev_name, "Data": data}), now_s=sec)

    try:
        send("UpdateState", {
            "MatchGuid": GUID_1,
            "Game": {"PlaylistId": 11, "TimeSeconds": 180, "Teams": [{"TeamNum": 0, "Score": 1}, {"TeamNum": 1, "Score": 0}]},
            "Players": players,
        }, 100.0)
        send("PlayerLeft", {"PrimaryId": owner_primary, "MatchGuid": GUID_1}, 120.0)
        # Closed within TEARDOWN_LEAVE_S (0.5 s): scoreboard says 1-0, but leaving mid-match costs MMR.
        send("MatchDestroyed", {"MatchGuid": GUID_1}, 120.5)
        assert watch.session_mmr(11) == 0

        clk.set(130.0)
        _append(log_path, _queue_block(130.0, "11", 54.5500))  # 1191 (-9)
        watch.tracker.poll()
        assert watch.session_mmr(11) == -9

        # Own-team forfeit while trailing (0-3, PlayerLeft + MatchDestroyed in the same tick) still counts -9.
        send("UpdateState", {
            "MatchGuid": GUID_2,
            "Game": {"PlaylistId": 11, "TimeSeconds": 160, "Teams": [{"TeamNum": 0, "Score": 0}, {"TeamNum": 1, "Score": 3}]},
            "Players": players,
        }, 200.0)
        send("PlayerLeft", {"PrimaryId": owner_primary, "MatchGuid": GUID_2}, 210.0)
        send("MatchDestroyed", {"MatchGuid": GUID_2}, 210.0)
        assert watch.session_mmr(11) == -18
    finally:
        if client._con is not None:
            client._con.close()


def test_uncounted_loss_recovers_when_log_keeps_disagreeing(tmp_path):
    """When the server omits a loss (L, W, L counted -9 while game moved -1), a later opposite-sign match snaps
    back to the game's number instead of staying permanently 9 off."""
    log_path, tr, clk = _tracker(tmp_path)
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000))  # 1200
    tr.poll()

    # L1 (server does not count it), W2 (+9), L3 (-10) -> true game delta = -1, counted = -9
    for idx, (g, won, t0, t1) in enumerate([
        (GUID_1, False, 20.0, 200.0),
        (GUID_2, True, 220.0, 520.0),
        (GUID_3, False, 540.0, 840.0),
    ]):
        clk.set(t0)
        tr.on_match_start(g, owner_id=OWNER)
        clk.set(t1)
        tr.on_match_end(g, playlist=11, owner_id=OWNER, won=won)
        if idx < 2:
            clk.set(t1 + 10.0)
            _append(log_path, _queue_block(t1 + 10.0, "11", 55.0000))  # stale 1200
            tr.poll()
    assert tr.session_mmr(11) == -9

    # Game logs 1199 (-1): initially indistinguishable from 1-behind [L1, W2], so L3 stays open (-10).
    clk.set(850.0)
    _append(log_path, _queue_block(850.0, "11", 54.9500))  # 1199 (-1)
    tr.poll()
    assert tr.session_mmr(11) == -10

    # W4 (+9) arrives -> true game moves to 1208 (+8); neither L3 (-9) nor [L3, W4] (0) explains +9 from 1199.
    clk.set(870.0)
    tr.on_match_start(GUID_4, owner_id=OWNER)
    clk.set(1170.0)
    tr.on_match_end(GUID_4, playlist=11, owner_id=OWNER, won=True)
    clk.set(1180.0)
    _append(log_path, _queue_block(1180.0, "11", 55.4000))  # 1208 (+8)
    tr.poll()
    assert tr.session_mmr(11) == 8

    # Following match stays exact from the recovered anchor.
    clk.set(1200.0)
    tr.on_match_start(GUID_5, owner_id=OWNER)
    clk.set(1500.0)
    tr.on_match_end(GUID_5, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 17


def test_party_first_tied_baseline_prefers_counted_total(tmp_path):
    """When two initial baselines from a party-first run tie on covered count, display picks the baseline
    closest to the counted session total instead of subtracting earlier party wins."""
    log_path, tr, clk = _tracker(tmp_path)
    # Two party wins (+18) before first solo line
    clk.set(10.0)
    _append(log_path, _queue_block(10.0, "11", 55.0000, pre=58.0000))
    tr.poll()
    clk.set(20.0)
    tr.on_match_start(GUID_1, owner_id=OWNER)
    clk.set(320.0)
    tr.on_match_end(GUID_1, playlist=11, owner_id=OWNER, won=True)
    clk.set(330.0)
    _append(log_path, _queue_block(330.0, "11", 55.0000, pre=58.0000))
    tr.poll()
    clk.set(350.0)
    tr.on_match_start(GUID_2, owner_id=OWNER)
    clk.set(650.0)
    tr.on_match_end(GUID_2, playlist=11, owner_id=OWNER, won=True)
    assert tr.session_mmr(11) == 18

    # First solo line reflects both party wins: 1218 (true baseline 1200), keeping (0,1218), (1,1209), (2,1200).
    clk.set(660.0)
    _append(log_path, _queue_block(660.0, "11", 55.9000))  # 1218
    tr.poll()
    assert tr.session_mmr(11) == 18

    # Two party wins + two solo wins (+40 to 1258 -> +58 total): from (2,1200) the 4 matches fit +40,
    # and from (0,1218) all 6 matches (4 party W + 2 solo W) also fit +40, tying at c=6.
    # Breaking the tie by closeness to counted total selects (6,1200) (+58) rather than larger numeric base 1218 (+40).
    clk.set(670.0)
    _append(log_path, _queue_block(670.0, "11", 55.9000, pre=59.0000))  # party
    tr.poll()
    for g, t0, t1 in [(GUID_3, 680.0, 980.0), (GUID_4, 1000.0, 1300.0)]:
        clk.set(t0)
        tr.on_match_start(g, owner_id=OWNER)
        clk.set(t1)
        tr.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
    clk.set(1310.0)
    _append(log_path, _queue_block(1310.0, "11", 55.9000))  # stale solo 1218
    tr.poll()
    for g, t0, t1 in [(GUID_5, 1330.0, 1630.0), (GUID_6, 1650.0, 1950.0)]:
        clk.set(t0)
        tr.on_match_start(g, owner_id=OWNER)
        clk.set(t1)
        tr.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
    clk.set(1960.0)
    _append(log_path, _queue_block(1960.0, "11", 57.9000))  # 1258 (+40 from 1218 -> +58 total)
    tr.poll()
    assert tr.session_mmr(11) == 58


def test_watcher_wires_mmr_watch_to_both_panel_and_client(tmp_path, monkeypatch):
    """Intent (watcher wiring): watcher.run attaches LiveMmrWatch to both panel.mmr_watch and client.mmr_watch."""
    from backpost import config, watcher

    cfg = config.Config(player_ids=[OWNER], demos_dir=str(tmp_path))
    panel = SimpleNamespace(q=queue.Queue(), restart=lambda: None, stop=lambda: None,
                            phase_fn=None, freeplay_fn=None, mmr_watch=None)
    client = SimpleNamespace(connected=False, overlay_phase=lambda: "menu", freeplay_snapshot=lambda: None,
                             on_match_end=None, on_connection=None, mmr_watch=None, shutdown=lambda: None)
    started = []

    class _FakeWatch:
        def __init__(self, owner_ids, emit, rl_running, db_path=None):
            self.owner_ids = owner_ids
            self.emit = emit
            self.rl_running = rl_running
            self.db_path = db_path

        def start(self):
            started.append("start")

        def stop(self):
            started.append("stop")

    monkeypatch.setattr(watcher.overlay, "set_dpi_awareness", lambda: None)
    monkeypatch.setattr(watcher.overlay, "start", lambda _cfg: panel)
    monkeypatch.setattr(watcher, "_start_live", lambda *a, **kw: client)
    monkeypatch.setattr(watcher, "_start_replay_fetch", lambda *a, **kw: None)
    monkeypatch.setattr(watcher, "_start_epic_keepalive", lambda *a, **kw: None)
    monkeypatch.setattr(watcher, "_start_replay_share", lambda *a, **kw: None)
    monkeypatch.setattr(watcher, "_journal_start", lambda *a, **kw: None)
    monkeypatch.setattr(watcher, "_red_notice_start", lambda *a, **kw: None)
    monkeypatch.setattr(watcher, "resume_parsed", lambda *a, **kw: None)
    monkeypatch.setattr(watcher, "_start_repair", lambda *a, **kw: None)
    monkeypatch.setattr(watcher, "drain_sessions", lambda **kw: True)
    monkeypatch.setattr(watcher.opener, "rl_up_or_unknown", lambda: False)
    monkeypatch.setattr(watcher.pipeline, "scan_missing_details", lambda *a, **kw: None)
    monkeypatch.setattr(watcher.leaks, "recompute_if_changed", lambda *a, **kw: None)
    monkeypatch.setattr(watcher.backfill, "backfill_game_keys", lambda *a, **kw: None)
    monkeypatch.setattr(watcher.backfill, "prune_replay_keys", lambda *a, **kw: None)
    monkeypatch.setattr(watcher.fsutil, "sweep_temps", lambda *a, **kw: None)
    monkeypatch.setattr(live_mmr, "LiveMmrWatch", _FakeWatch)
    monkeypatch.setattr(watcher, "_loop", lambda *a, **kw: None)

    monkeypatch.chdir(tmp_path)
    con = db.connect(str(tmp_path / "backpost.db"))
    try:
        watcher.run(cfg, con, {}, folder=tmp_path)
    finally:
        con.close()

    assert isinstance(panel.mmr_watch, _FakeWatch)
    assert client.mmr_watch is panel.mmr_watch
    assert Path(panel.mmr_watch.db_path) == tmp_path / "backpost.db"
    assert started == ["start", "stop"]


def _iso_at(sec: float) -> str:
    return datetime.fromtimestamp(BASE_EPOCH + sec, tz=timezone.utc).isoformat(timespec="seconds")


def test_party_and_multi_playlist_restart_preserve_session_mmr_and_respect_boundaries(tmp_path):
    """Intent (restart recovery for party & multi-playlist): engine restarts between matches restore ranked totals
    for parties, multi-playlist queues, and solo-then-party runs from backpost.db read-only, emit updates if a
    lobby opened before poll, never leak prior Rocket League runs, and suppress foreign runs."""
    # Case A: 5 party wins -> restart -> match 6 shows +45 (even if on_match_start races ahead of poll),
    # then a later solo queue snaps to exact +55 using the proved pre-session DB baseline (1200).
    db_path = tmp_path / "party.db"
    con = db.connect(str(db_path))
    try:
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                    (_iso_at(0.0),))
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (?, ?, ?, 'psynet', ?)",
            (11, 1200, _iso_at(-3600.0), OWNER),
        )
        log_path, tr1, clk = _tracker(tmp_path)
        sec = 50.0
        mmr = 1200.0
        for i in range(5):
            val = (mmr - 100.0) / 20.0
            _append(log_path, _queue_block(sec, "11", val - 0.8, pre=val + 0.8))
            clk.set(sec + 8.0)
            tr1.poll()
            guid = f"{i + 1:032X}"
            clk.set(sec + 15.0)
            tr1.on_match_start(guid, owner_id=OWNER)
            clk.set(sec + 345.0)
            tr1.on_match_end(guid, playlist=11, owner_id=OWNER, won=True, no_contest=False)
            db.insert_match(
                con, guid, _iso_at(sec + 345.0), "2v2", 11, 3, 1, 1, "win", "test",
                player_id=OWNER, started_at=_iso_at(sec + 15.0),
            )
            mmr += 9.2
            sec += 360.0
        con.commit()
    finally:
        con.close()
    assert tr1.session_mmr(11) == 45

    # Restart: on_match_start races ahead of the first poll, then poll restores +45 and emits the session event.
    tr2 = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_path, db_path=db_path, clock=clk)
    val = (mmr - 100.0) / 20.0
    _append(log_path, _queue_block(sec, "11", val - 0.8, pre=val + 0.8))
    clk.set(sec + 15.0)
    tr2.on_match_start(GUID_6, owner_id=OWNER)
    assert tr2.poll() == [{"event": "session", "playlist": 11, "total": 45}]
    assert tr2.session_mmr(11) == 45

    clk.set(sec + 345.0)
    tr2.on_match_end(GUID_6, playlist=11, owner_id=OWNER, won=True, no_contest=False)
    assert tr2.session_mmr(11) == 54
    mmr += 9.2  # 1255.2 -> +55
    sec += 360.0
    clk.set(sec)
    _append(log_path, _queue_block(sec, "11", (mmr - 100.0) / 20.0))
    assert tr2.poll() == [{"event": "session", "playlist": 11, "total": 55}]
    assert tr2.session_mmr(11) == 55

    # Case B: two playlists queued together (11,13) + no-contest + casual -> restart restores +27 and -18 cleanly.
    sub_b = tmp_path / "multi"
    sub_b.mkdir()
    db_b = sub_b / "backpost.db"
    log_b = sub_b / "Launch.log"
    _append(log_b, HEAD_LINES)
    clk_b = _Clock()
    con_b = db.connect(str(db_b))
    try:
        con_b.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso_at(0.0),))
        seq_b = [
            (11, "win", 1, False), (13, "loss", 0, False), (11, "win", 1, False),
            (11, "abandoned", None, True), (2, "win", 1, False), (13, "loss", 0, False), (11, "win", 1, False),
        ]
        t = 50.0
        for idx, (pl, outcome, won, is_nc) in enumerate(seq_b, start=1):
            _append(log_b, _queue_block(t, "11,13", 55.0))
            guid = f"{idx:032X}"
            db.insert_match(
                con_b, guid, _iso_at(t + 300.0), "2v2", pl, 2, 1, won, outcome, "test",
                player_id=OWNER, started_at=_iso_at(t + 15.0),
            )
            if is_nc:
                db.insert_live_event(con_b, guid, BASE_EPOCH + t + 300.0, "MatchEnded",
                                     json.dumps({"MatchGuid": guid, "WinnerTeamNum": -1}), "stats_api")
            t += 350.0
        con_b.commit()
    finally:
        con_b.close()

    clk_b.set(t)
    tr_b = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_b, db_path=db_b, clock=clk_b)
    tr_b.poll()
    assert tr_b.session_mmr(11) == 27
    assert tr_b.session_mmr(13) == -18
    assert tr_b.session_mmr(2) is None
    assert len(tr_b._playlists[11].open) == 3  # no_contest was skipped

    # Case C: Solo 1200 -> 1210 (learns step 10) -> 3 party wins -> restart preserves step 10 (+40) and solo snap (+46).
    sub_c = tmp_path / "solo_then_party"
    sub_c.mkdir()
    db_c = sub_c / "backpost.db"
    log_c = sub_c / "Launch.log"
    _append(log_c, HEAD_LINES)
    clk_c = _Clock()
    con_c = db.connect(str(db_c))
    try:
        con_c.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso_at(0.0),))
        _append(log_c, _queue_block(10.0, "11", 55.0000))  # 1200 solo
        db.insert_match(con_c, GUID_1, _iso_at(330.0), "2v2", 11, 2, 1, 1, "win", "test",
                        player_id=OWNER, started_at=_iso_at(20.0))
        _append(log_c, _queue_block(340.0, "11", 55.5000))  # 1210 solo (+10 -> learns step 10)
        for idx, g in enumerate((GUID_2, GUID_3, GUID_4)):
            t_q = 400.0 + idx * 350.0
            _append(log_c, _queue_block(t_q, "11", 65.0, pre=55.5))
            db.insert_match(con_c, g, _iso_at(t_q + 320.0), "2v2", 11, 2, 1, 1, "win", "test",
                            player_id=OWNER, started_at=_iso_at(t_q + 15.0))
        con_c.commit()
    finally:
        con_c.close()

    clk_c.set(1500.0)
    tr_c = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_c, db_path=db_c, clock=clk_c)
    tr_c.poll()
    assert tr_c.session_mmr(11) == 40
    _append(log_c, _queue_block(1510.0, "11", 57.3000))  # 1246 solo
    clk_c.set(1515.0)
    assert tr_c.poll() == [{"event": "session", "playlist": 11, "total": 46}]
    assert tr_c.session_mmr(11) == 46

    # Case D: New RL run does not leak previous run even if stale rl_sessions is still open; foreign match suppresses.
    sub_d = tmp_path / "bounds"
    sub_d.mkdir()
    db_d = sub_d / "backpost.db"
    log_d = sub_d / "Launch.log"
    _append(log_d, HEAD_LINES + _queue_block(50.0, "11", 60.0, pre=55.0))
    clk_d = _Clock()
    con_d = db.connect(str(db_d))
    try:
        con_d.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso_at(-3600.0),))
        db.insert_match(con_d, GUID_1, _iso_at(-3000.0), "2v2", 11, 3, 1, 1, "win", "test",
                        player_id=OWNER, started_at=_iso_at(-3300.0))
        con_d.commit()
    finally:
        con_d.close()
    clk_d.set(60.0)
    tr_d = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_d, db_path=db_d, clock=clk_d)
    tr_d.poll()
    tr_d.on_match_start(GUID_2, owner_id=OWNER)
    assert tr_d.session_mmr(11) == 0

    con_d = db.connect(str(db_d))
    try:
        db.insert_match(con_d, GUID_3, _iso_at(100.0), "2v2", 11, 3, 1, 1, "win", "test",
                        player_id=OTHER, started_at=_iso_at(65.0))
        con_d.commit()
    finally:
        con_d.close()
    tr_d2 = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_d, db_path=db_d, clock=clk_d)
    tr_d2.poll()
    tr_d2.on_match_start(GUID_4, owner_id=OWNER)
    assert tr_d2.session_mmr(11) is None


def test_party_later_solo_corrects_drift_keeps_late_readings_and_retries_seed(tmp_path, monkeypatch):
    """Intent (party solo correction & seed resilience): ordinary party 1-match-behind readings stay exact
    (never over-cover), party-first proved baselines correct ~1/match drift while rejecting hidden off-PC wins
    and intervening matches, a failed first DB seed read retries on the next poll, and Launch.log read faults
    after restart still seed without doubling."""
    # Case A: Solo 1200 -> party W, W, W, L at 9.3 each (true +19); 1-match-behind log (+27.9) keeps +19 (not +28).
    log_a, tr_a, clk_a = _tracker(tmp_path)
    clk_a.set(10.0)
    _append(log_a, _queue_block(10.0, "11", 55.0000))  # 1200
    tr_a.poll()
    t = 50.0
    for idx, won in enumerate((True, True, True, False), start=1):
        _append(log_a, _queue_block(t, "11", 70.0, pre=55.0))
        clk_a.set(t + 5.0)
        tr_a.poll()
        g = f"{idx:032X}"
        clk_a.set(t + 15.0)
        tr_a.on_match_start(g, owner_id=OWNER)
        clk_a.set(t + 315.0)
        tr_a.on_match_end(g, playlist=11, owner_id=OWNER, won=won)
        t += 340.0
    clk_a.set(t)
    _append(log_a, _queue_block(t, "11", 56.3950))  # 1227.9 (+27.9 = 3 wins only, L4 still unsettled)
    assert tr_a.poll() == [{"event": "session", "playlist": 11, "total": 19}]
    assert tr_a.session_mmr(11) == 19

    # Case B: Solo 1200 -> 2 party wins at 10.2 each (true +20); 1-match-behind log (+10.2) shows +19 (not +10).
    sub_b = tmp_path / "late_two_wins"
    sub_b.mkdir()
    log_b, tr_b, clk_b = _tracker(sub_b)
    clk_b.set(10.0)
    _append(log_b, _queue_block(10.0, "11", 55.0000))  # 1200
    tr_b.poll()
    t = 50.0
    for idx in range(1, 3):
        _append(log_b, _queue_block(t, "11", 70.0, pre=55.0))
        clk_b.set(t + 5.0)
        tr_b.poll()
        g = f"{idx:032X}"
        clk_b.set(t + 15.0)
        tr_b.on_match_start(g, owner_id=OWNER)
        clk_b.set(t + 315.0)
        tr_b.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
        t += 340.0
    clk_b.set(t)
    _append(log_b, _queue_block(t, "11", 55.5100))  # 1210.2 (+10.2 = W1 only, W2 still open)
    assert tr_b.poll() == [{"event": "session", "playlist": 11, "total": 19}]
    assert tr_b.session_mmr(11) == 19

    # Case C: Party-first with proved DB baseline (1200): 4 party wins at +10.0 (+40 vs counted +36):
    # stale solo 1200 keeps +36, fresh solo 1240 snaps to +40.
    sub_c = tmp_path / "prior_proved"
    sub_c.mkdir()
    db_c = sub_c / "backpost.db"
    log_c = sub_c / "Launch.log"
    _append(log_c, HEAD_LINES)
    clk_c = _Clock()
    con_c = db.connect(str(db_c))
    try:
        con_c.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso_at(0.0),))
        con_c.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (11, 1200, ?, 'psynet', ?)",
            (_iso_at(-3600.0), OWNER),
        )
        con_c.commit()
    finally:
        con_c.close()
    tr_c = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_c, db_path=db_c, clock=clk_c)
    tr_c.poll()
    t = 50.0
    for idx in range(1, 5):
        _append(log_c, _queue_block(t, "11", 70.0, pre=55.0))
        clk_c.set(t + 5.0)
        tr_c.poll()
        g = f"{idx:032X}"
        clk_c.set(t + 15.0)
        tr_c.on_match_start(g, owner_id=OWNER)
        clk_c.set(t + 315.0)
        tr_c.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
        t += 340.0
    clk_c.set(t)
    _append(log_c, _queue_block(t, "11", 55.0000))  # stale 1200
    assert tr_c.poll() == []
    assert tr_c.session_mmr(11) == 36
    clk_c.set(t + 30.0)
    _append(log_c, _queue_block(t + 30.0, "11", 57.0000))  # fresh 1240 (+40, within 4.5 of +36)
    assert tr_c.poll() == [{"event": "session", "playlist": 11, "total": 40}]
    assert tr_c.session_mmr(11) == 40

    # Case D: Hidden off-PC win before the run (stored 1200, hidden win -> 1209, then 4 party wins at +9.2 -> 1245.8):
    # half-match rule (> 4.5 from counted +36) rejects 1200 so the hidden win is not folded into this session.
    sub_d = tmp_path / "hidden_win"
    sub_d.mkdir()
    db_d = sub_d / "backpost.db"
    log_d = sub_d / "Launch.log"
    _append(log_d, HEAD_LINES)
    clk_d = _Clock()
    con_d = db.connect(str(db_d))
    try:
        con_d.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso_at(0.0),))
        con_d.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (11, 1200, ?, 'psynet', ?)",
            (_iso_at(-3600.0), OWNER),
        )
        con_d.commit()
    finally:
        con_d.close()
    tr_d = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_d, db_path=db_d, clock=clk_d)
    tr_d.poll()
    t = 50.0
    for idx in range(1, 5):
        _append(log_d, _queue_block(t, "11", 70.0, pre=55.45))
        clk_d.set(t + 5.0)
        tr_d.poll()
        g = f"{idx:032X}"
        clk_d.set(t + 15.0)
        tr_d.on_match_start(g, owner_id=OWNER)
        clk_d.set(t + 315.0)
        tr_d.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
        t += 340.0
    clk_d.set(t)
    _append(log_d, _queue_block(t, "11", 57.2900))  # 1245.8 (+45.8 vs 1200, diff 9.8 > 4.5 -> rejected)
    assert tr_d.poll() == []
    assert tr_d.session_mmr(11) == 36

    # Case E: Outdated DB baseline (dropped to 1150, then 2 party wins to 1168) and intervening ledger match.
    sub_e = tmp_path / "stale_db"
    sub_e.mkdir()
    db_e = sub_e / "backpost.db"
    log_e = sub_e / "Launch.log"
    _append(log_e, HEAD_LINES)
    clk_e = _Clock()
    con_e = db.connect(str(db_e))
    try:
        con_e.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso_at(0.0),))
        con_e.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (11, 1200, ?, 'psynet', ?)",
            (_iso_at(-3600.0), OWNER),
        )
        con_e.commit()
    finally:
        con_e.close()
    tr_e = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_e, db_path=db_e, clock=clk_e)
    tr_e.poll()
    for idx, t0 in enumerate((50.0, 400.0), start=1):
        _append(log_e, _queue_block(t0, "11", 65.0, pre=52.5))
        clk_e.set(t0 + 5.0)
        tr_e.poll()
        g = f"{idx:032X}"
        clk_e.set(t0 + 15.0)
        tr_e.on_match_start(g, owner_id=OWNER)
        clk_e.set(t0 + 315.0)
        tr_e.on_match_end(g, playlist=11, owner_id=OWNER, won=True)
    clk_e.set(800.0)
    _append(log_e, _queue_block(800.0, "11", 53.4000))  # 1168 (contradicts 1200 -> falls back to +18)
    assert tr_e.poll() == []
    assert tr_e.session_mmr(11) == 18

    sub_e2 = tmp_path / "intervening_match"
    sub_e2.mkdir()
    db_e2 = sub_e2 / "backpost.db"
    log_e2 = sub_e2 / "Launch.log"
    _append(log_e2, HEAD_LINES)
    clk_e2 = _Clock()
    con_e2 = db.connect(str(db_e2))
    try:
        con_e2.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                       (_iso_at(0.0),))
        con_e2.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (11, 1200, ?, 'psynet', ?)",
            (_iso_at(-3600.0), OWNER),
        )
        db.insert_match(con_e2, "9" * 32, _iso_at(-1800.0), "2v2", 11, 1, 2, 0, "loss", "test",
                        player_id=OWNER, started_at=_iso_at(-2100.0))
        con_e2.commit()
    finally:
        con_e2.close()
    tr_e2 = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_e2, db_path=db_e2, clock=clk_e2)
    tr_e2.poll()
    assert tr_e2._prior_baselines == {}

    # Case F: One failed first DB seed read retries on the next poll and replays both Launch.log and DB matches.
    sub_f1 = tmp_path / "db_retry"
    sub_f1.mkdir()
    db_f1 = sub_f1 / "backpost.db"
    log_f1 = sub_f1 / "Launch.log"
    _append(log_f1, HEAD_LINES)
    clk_f1 = _Clock()
    con_f1 = db.connect(str(db_f1))
    try:
        con_f1.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                       (_iso_at(0.0),))
        t_q = 50.0
        for idx in range(1, 6):
            _append(log_f1, _queue_block(t_q, "11", 65.0, pre=55.0))
            db.insert_match(con_f1, f"{idx:032X}", _iso_at(t_q + 300.0), "2v2", 11, 3, 1, 1, "win", "test",
                            player_id=OWNER, started_at=_iso_at(t_q + 15.0))
            t_q += 350.0
        con_f1.commit()
    finally:
        con_f1.close()

    real_connect = live_mmr.sqlite3.connect
    calls = {"n": 0}

    def fail_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise live_mmr.sqlite3.OperationalError("database is locked")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(live_mmr.sqlite3, "connect", fail_once)
    clk_f1.set(t_q)
    tr_f1 = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_f1, db_path=db_f1, clock=clk_f1)
    tr_f1.on_match_start(GUID_6, owner_id=OWNER)
    assert tr_f1.poll() == []
    assert tr_f1.session_mmr(11) == 0
    assert tr_f1.poll() == [{"event": "session", "playlist": 11, "total": 45}]
    assert tr_f1.session_mmr(11) == 45
    assert tr_f1.poll() == []  # Subsequent poll does not re-read DB or re-emit.
    assert calls["n"] == 2
    monkeypatch.setattr(live_mmr.sqlite3, "connect", real_connect)

    # Case G: Read fault on Launch.log right after restart still seeds DB matches and recovers without doubling.
    sub_f = tmp_path / "fault_restart"
    sub_f.mkdir()
    db_f = sub_f / "backpost.db"
    log_f = sub_f / "Launch.log"
    _append(log_f, HEAD_LINES + _queue_block(50.0, "11", 65.0, pre=55.0))
    clk_f = _Clock()
    con_f = db.connect(str(db_f))
    try:
        con_f.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso_at(0.0),))
        db.insert_match(con_f, GUID_1, _iso_at(350.0), "2v2", 11, 2, 1, 1, "win", "test",
                        player_id=OWNER, started_at=_iso_at(65.0))
        db.insert_match(con_f, GUID_2, _iso_at(700.0), "2v2", 11, 2, 1, 1, "win", "test",
                        player_id=OWNER, started_at=_iso_at(415.0))
        con_f.commit()
    finally:
        con_f.close()
    real_open = launchlog._open_shared
    monkeypatch.setattr(launchlog, "_open_shared", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    clk_f.set(720.0)
    tr_f = live_mmr.LiveMmrTracker(owner_ids=(OWNER,), log_path=log_f, db_path=db_f, clock=clk_f)
    assert tr_f.poll() == [{"event": "session", "playlist": 11, "total": 18}]
    assert tr_f.session_mmr(11) == 18
    monkeypatch.setattr(launchlog, "_open_shared", real_open)
    assert tr_f.poll() == []
    assert tr_f.session_mmr(11) == 18


def test_early_leave_while_ahead_stays_zero_across_restart(tmp_path, monkeypatch):
    """Intent (restart parity with live path): a match the player left while ahead with no MatchEnded
    counts 0 before a restart and still counts 0 (not +9) after the engine restarts."""
    db_path = tmp_path / "backpost.db"
    con = db.connect(str(db_path))
    try:
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                    (_iso_at(0.0),))
        con.commit()
    finally:
        con.close()

    clk = _Clock()
    monkeypatch.setattr(live.time, "time", clk)
    monkeypatch.setattr(live, "_ledger_now", lambda: datetime.fromtimestamp(clk(), tz=timezone.utc))
    log_path = tmp_path / "Launch.log"
    _append(log_path, HEAD_LINES + _queue_block(50.0, "11", 65.0, pre=55.0))

    owner_primary = "Epic|fakeowner000000000000000000000001|0"
    rival_primary = "Epic|fakerival000000000000000000000002|0"
    players = [
        {"PrimaryId": owner_primary, "Name": "Me", "TeamNum": 0, "Score": 150, "Goals": 1, "Assists": 0, "Saves": 0, "Shots": 1},
        {"PrimaryId": rival_primary, "Name": "Rival", "TeamNum": 1, "Score": 50, "Goals": 0, "Assists": 0, "Saves": 0, "Shots": 0},
    ]

    q1: queue.Queue = queue.Queue()
    w1 = live_mmr.LiveMmrWatch(owner_ids=(OWNER,), emit=q1.put, rl_running=lambda: True,
                               log_path=log_path, db_path=db_path, clock=clk)
    w1.tracker.poll()
    c1 = live.LiveClient(owner_ids=(OWNER,), db_path=db_path, overlay=SimpleNamespace(q=q1))
    c1.mmr_watch = w1
    try:
        clk.set(100.0)
        c1._handle(json.dumps({
            "Event": "UpdateState",
            "Data": {
                "MatchGuid": GUID_1,
                "Game": {"PlaylistId": 11, "TimeSeconds": 180, "Teams": [{"TeamNum": 0, "Score": 1}, {"TeamNum": 1, "Score": 0}]},
                "Players": players,
            },
        }), now_s=100.0)
        clk.set(120.0)
        c1._handle(json.dumps({"Event": "PlayerLeft", "Data": {"PrimaryId": owner_primary, "MatchGuid": GUID_1}}), now_s=120.0)
        clk.set(120.5)
        c1._handle(json.dumps({"Event": "MatchDestroyed", "Data": {"MatchGuid": GUID_1}}), now_s=120.5)
        assert w1.session_mmr(11) == 0
    finally:
        c1.shutdown()
        if c1._con is not None:
            c1._con.close()

    # Restart after leaving while ahead: total must stay 0 (unknown), not jump to +9.
    clk.set(150.0)
    w2 = live_mmr.LiveMmrWatch(owner_ids=(OWNER,), emit=q1.put, rl_running=lambda: True,
                               log_path=log_path, db_path=db_path, clock=clk)
    w2.tracker.poll()
    w2.on_match_start(GUID_2, owner_id=OWNER)
    assert w2.session_mmr(11) == 0
    assert len(w2.tracker._playlists[11].open) == 1
    assert w2.tracker._playlists[11].open[0].sign == 0


def test_live_client_restart_restores_party_session_mmr_in_lobby_view(tmp_path, monkeypatch):
    """Intent (end-to-end LiveClient -> backpost.db -> restart -> LiveMmrWatch -> LobbyView):
    five party wins written by LiveClient survive an engine restart and show +45 in LobbyView before match 6,
    then snap to +46 when a later solo reading arrives."""
    db_path = tmp_path / "backpost.db"
    con = db.connect(str(db_path))
    try:
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                    (_iso_at(0.0),))
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (11, 1200, ?, 'psynet', ?)",
            (_iso_at(-1800.0), OWNER),
        )
        con.commit()
    finally:
        con.close()

    clk = _Clock()
    monkeypatch.setattr(live.time, "time", clk)
    monkeypatch.setattr(live, "_ledger_now", lambda: datetime.fromtimestamp(clk(), tz=timezone.utc))
    log_path = tmp_path / "Launch.log"
    _append(log_path, HEAD_LINES)

    owner_primary = "Epic|fakeowner000000000000000000000001|0"
    mate_primary = "Epic|fakemate000000000000000000000000009|0"
    rival_primary = "Epic|fakerival000000000000000000000002|0"
    rival2_primary = "Epic|fakerival000000000000000000000003|0"
    players = [
        {"PrimaryId": owner_primary, "Name": "Me", "TeamNum": 0, "Score": 200, "Goals": 2, "Assists": 0, "Saves": 1, "Shots": 3},
        {"PrimaryId": mate_primary, "Name": "Mate", "TeamNum": 0, "Score": 150, "Goals": 0, "Assists": 1, "Saves": 1, "Shots": 1},
        {"PrimaryId": rival_primary, "Name": "Rival", "TeamNum": 1, "Score": 100, "Goals": 1, "Assists": 0, "Saves": 0, "Shots": 2},
        {"PrimaryId": rival2_primary, "Name": "Rival2", "TeamNum": 1, "Score": 90, "Goals": 0, "Assists": 0, "Saves": 1, "Shots": 1},
    ]

    def state_data(guid, own_score, opp_score, clock_s=300):
        return {
            "MatchGuid": guid,
            "Game": {
                "PlaylistId": 11,
                "TimeSeconds": clock_s,
                "Teams": [{"TeamNum": 0, "Score": own_score}, {"TeamNum": 1, "Score": opp_score}],
            },
            "Players": players,
        }

    q1: queue.Queue = queue.Queue()
    w1 = live_mmr.LiveMmrWatch(owner_ids=(OWNER,), emit=q1.put, rl_running=lambda: True,
                               log_path=log_path, db_path=db_path, clock=clk)
    w1.tracker.poll()
    c1 = live.LiveClient(owner_ids=(OWNER,), db_path=db_path, overlay=SimpleNamespace(q=q1))
    c1.mmr_watch = w1

    mmr = 1200.0
    sec = 50.0
    try:
        for i in range(5):
            val = (mmr - 100.0) / 20.0
            _append(log_path, _queue_block(sec, "11", val - 0.8, pre=val + 0.8))
            clk.set(sec + 5.0)
            w1.tracker.poll()
            g = f"{i + 1:032X}"
            clk.set(sec + 15.0)
            c1._handle(json.dumps({"Event": "UpdateState", "Data": state_data(g, 0, 0, 300)}), now_s=sec + 15.0)
            clk.set(sec + 340.0)
            c1._handle(json.dumps({"Event": "UpdateState", "Data": state_data(g, 3, 1, 0)}), now_s=sec + 340.0)
            clk.set(sec + 345.0)
            c1._handle(json.dumps({"Event": "MatchEnded", "Data": {"MatchGuid": g, "WinnerTeamNum": 0}}), now_s=sec + 345.0)
            mmr += 9.2
            sec += 360.0
        assert w1.session_mmr(11) == 45
    finally:
        c1.shutdown()
        if c1._con is not None:
            c1._con.close()

    # Engine restarts between match 5 and match 6.
    q2: queue.Queue = queue.Queue()
    w2 = live_mmr.LiveMmrWatch(owner_ids=(OWNER,), emit=q2.put, rl_running=lambda: True,
                               log_path=log_path, db_path=db_path, clock=clk)
    w2.tracker.poll()
    c2 = live.LiveClient(owner_ids=(OWNER,), db_path=db_path, overlay=SimpleNamespace(q=q2))
    c2.mmr_watch = w2
    sink: list[dict] = []
    view = lobby.LobbyView(
        sink=sink.append,
        settings=lambda: dict(lobby.DEFAULT_SETTINGS),
        post=q2.put,
        runner=lambda fn: fn(),
        numbers_fn=lobby.numbers,
        session_mmr=w2.session_mmr,
    )

    def drain():
        while not q2.empty():
            kind, msg = q2.get_nowait()
            if kind == "lobby":
                view.on_watch(msg)
            elif kind == "mmr" and msg.get("event") == "session":
                view.on_watch({"event": "mmr", "guid": view.guid, "playlist": msg["playlist"], "total": msg["total"]})

    try:
        clk.set(sec + 15.0)
        c2._handle(json.dumps({"Event": "UpdateState", "Data": state_data(GUID_6, 0, 0, 300)}), now_s=sec + 15.0)
        drain()
        assert sink[-1]["data"]["session"] == {"wins": 5, "losses": 0}
        assert sink[-1]["data"]["session_mmr"] == 45

        # Solo queue arrives at 1246.0 (exact +46 from proved 1200 baseline) -> LobbyView updates live to +46.
        clk.set(sec + 20.0)
        _append(log_path, _queue_block(sec + 20.0, "11", (mmr - 100.0) / 20.0))
        for ev in w2.tracker.poll():
            q2.put(("mmr", ev))
        drain()
        assert sink[-1]["data"]["session_mmr"] == 46
    finally:
        c2.shutdown()
        if c2._con is not None:
            c2._con.close()
