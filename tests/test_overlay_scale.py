"""The in-game overlay keeps its designed size regardless of Display scale."""
from __future__ import annotations

import json
import os
import queue
import threading
from types import SimpleNamespace

from backpost import debriefwin, overlay
from backpost.debrief_ui import LOBBY, PILL_ANALYSING, PILL_READY_COMPACT, SHEET, lobby_place, lobby_scale, place


def _make_overlay(cfg):
    ov = overlay.Overlay.__new__(overlay.Overlay)
    ov.config_path = cfg
    ov._debrief_ops = {}
    ov._debrief_writer_q = queue.Queue()
    ov._debrief_writer_done = None
    ov._debrief_writers = []
    ov._look_stamp = None
    ov._look = {"opacity": 0.96, "pad": "", "report_pad": ""}
    ov._look_sent = None
    ov._chord_front = None
    ov.debrief_proc = None
    ov.debrief_job = None
    ov._warming = False
    ov._debrief_respawns = 0
    ov.controller = None
    return ov


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def _make_host(monitor):
    host = debriefwin._Host.__new__(debriefwin._Host)
    host._op_lock = threading.RLock()
    host.monitor = monitor
    host.pill_box = PILL_READY_COMPACT
    host.lobby_box = LOBBY
    host.visible = set()
    host.windows = {
        "pill": SimpleNamespace(evaluate_js=lambda _js: 178),
        "lobby": SimpleNamespace(evaluate_js=lambda _js: 260),
    }
    return host


def _boxes_for_setting(tmp_path, setting_text, monitor):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(setting_text, encoding="utf-8")
    st = cfg.stat()
    os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    ov = _make_overlay(cfg)
    ov._send_debrief({"op": "chords", "report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    ov._send_debrief({"op": "pill", "state": "ready"})
    ov._send_debrief({"op": "sheet", "open": True, "trigger": "chord"})
    ov._send_debrief({"op": "lobby", "open": True, "data": {"players": []}})

    raw_lines = _drain(ov._debrief_writer_q)
    ops = [json.loads(line) for line in raw_lines]
    assert all(op["op"] != "scale" for op in ops), ops
    assert "scale" not in ov._debrief_ops

    host = _make_host(monitor)
    for line in raw_lines:
        parsed = debriefwin.parse_line(line)
        assert parsed is not None, line
        assert parsed["op"] != "scale"

    # The host's boxes follow only what the overlay sends: the same ops at every setting give the same boxes.
    return {
        "ops": ops,
        "pill": host._rect("pill"),
        "pill_card": host._card_rect("pill", (0, 0, 10, 10)),
        "sheet": host._rect("sheet"),
        "lobby": host._rect("lobby"),
        "lobby_card": host._card_rect("lobby", (0, 0, 10, 10)),
    }


def test_overlay_ignores_display_scale_for_pill_sheet_and_lobby(tmp_path):
    monitors = (
        (0, 0, 1920, 1080),
        (0, 0, 2560, 1440),
        (0, 0, 3840, 2160),
        (1920, 0, 1920, 1080),
    )
    for mon in monitors:
        at_100 = _boxes_for_setting(tmp_path, "display_scale: 100\n", mon)
        at_170 = _boxes_for_setting(tmp_path, "display_scale: 170\n", mon)
        at_auto = _boxes_for_setting(tmp_path, "display_scale: auto\n", mon)
        assert at_170 == at_100, (mon, at_170, at_100)
        assert at_auto == at_100, (mon, at_auto, at_100)
        assert at_100["pill"] == place(PILL_READY_COMPACT, mon)
        assert at_100["sheet"] == place(SHEET, mon)
        assert at_100["lobby"] == lobby_place(LOBBY, mon)


def test_designed_size_placement_and_scale_op_rejected():
    assert "scale" not in debriefwin.OPS
    assert debriefwin.parse_line('{"op":"scale","factor":1.7}') is None
    assert debriefwin.parse_line('{"op":"scale","factor":1.0}') is None

    mon = (0, 0, 1920, 1080)
    assert place(PILL_ANALYSING, mon) == PILL_ANALYSING
    assert place(SHEET, mon) == SHEET
    assert lobby_scale(mon) == 1.0
    assert lobby_place(LOBBY, mon) == (1584, 132, 312, 220)


def test_place_keeps_sheet_and_pill_on_narrow_monitors():
    assert place(SHEET, (0, 0, 1280, 800)) == (729, 96, 533, 607)
    assert place(PILL_READY_COMPACT, (0, 0, 1280, 800)) == (995, 18, 267, 71)
    assert place(PILL_ANALYSING, (0, 0, 1280, 800)) == (995, 18, 267, 71)
    assert place(SHEET, (0, 0, 1600, 1200)) == (773, 144, 800, 911)
    assert place(PILL_READY_COMPACT, (0, 0, 1600, 1200)) == (1173, 27, 400, 107)
    for mon in (
        (0, 0, 1280, 800),
        (0, 0, 1280, 1024),
        (0, 0, 1024, 768),
        (0, 0, 1600, 1200),
        (1920, 100, 1280, 800),
        (-1280, -800, 1280, 800),
    ):
        left, top, width, height = mon
        sx, sy, sw, sh = place(SHEET, mon)
        px, py, pw, ph = place(PILL_READY_COMPACT, mon)
        assert left <= sx and sx + sw <= left + width
        assert top <= sy and sy + sh <= top + height
        assert left <= px and px + pw <= left + width
        assert top <= py and py + ph <= top + height
        assert sx + sw == px + pw
    # Centred and left-docked boxes keep sensible positions on a narrow monitor.
    assert place((600, 130, 720, 820), (0, 0, 1280, 800)) == (374, 96, 533, 607)
    assert place((24, 130, 360, 96), (0, 0, 1280, 800)) == (18, 96, 267, 71)
    # Zero-size monitors and monitors narrower than the box raise nothing.
    assert place(SHEET, (0, 0, 0, 0)) == (0, 0, 0, 0)
    assert place(SHEET, (100, 50, 0, 0)) == (100, 50, 0, 0)
    assert place(SHEET, (0, 0, 0, 1080)) == (0, 130, 720, 820)
    assert place(SHEET, (0, 0, 1920, 0)) == (960, 0, 0, 0)
    assert place(SHEET, (0, 0, 600, 1080)) == (0, 130, 720, 820)
    assert place(SHEET, (-600, 50, 600, 1080)) == (-600, 180, 720, 820)


def test_place_unchanged_on_16_9_and_wider_with_negative_origins():
    assert place(SHEET, (0, 0, 1366, 768)) == (837, 92, 512, 583)
    assert place(PILL_READY_COMPACT, (0, 0, 1366, 768)) == (1093, 17, 256, 68)
    assert place(SHEET, (1920, 0, 2560, 1440)) == (3488, 173, 960, 1093)
    assert place(SHEET, (-1920, 120, 1920, 1080)) == (-744, 250, 720, 820)
    # Negative origins with .5 fractional offsets round as one sum, matching the original 16:9+ rule.
    assert place(SHEET, (0, -810, 1440, 810)) == (882, -713, 540, 615)
    assert place(SHEET, (-1921, 0, 1921, 1080)) == (-745, 130, 720, 820)


def _fake_host_start(monkeypatch):
    """overlay._start_debrief with no process, job or writer thread."""
    class _FakeProc:
        pid = 4242
        _handle = 1

    class _NoopThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(overlay.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(overlay, "_job_for", lambda proc: 99)
    monkeypatch.setattr(overlay.threading, "Thread", _NoopThread)


def test_each_new_host_gets_the_monitor_once(tmp_path, monkeypatch):
    ov = _make_overlay(tmp_path / "config.yaml")
    _fake_host_start(monkeypatch)
    monitor = {"op": "monitor", "rect": [1920, 0, 1920, 1080]}

    def host_reads(*ops):
        for op in ops:
            ov._send_debrief(op)
        return [json.loads(line) for line in _drain(ov._debrief_writer_q)]
    ov._start_debrief()
    assert host_reads(monitor, monitor) == [monitor]
    ov._start_debrief()  # A respawn replays it
    assert host_reads(monitor) == [monitor]
    ov._debrief_ops.clear()  # Rocket League closed: the next host starts with no replay
    ov._start_debrief()
    assert host_reads(monitor) == [monitor]


def test_overlay_respawn_replay_never_sends_scale_op(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("display_scale: 170\n", encoding="utf-8")
    ov = _make_overlay(cfg)
    ov._debrief_ops = {
        "monitor": {"op": "monitor", "rect": [0, 0, 1920, 1080]},
        "chords": {"op": "chords", "report": None, "hide": None},
        "payload": {"op": "payload", "path": "report.json"},
    }
    ov._send_debrief({"op": "pill", "state": "ready"})
    _drain(ov._debrief_writer_q)
    _fake_host_start(monkeypatch)
    ov._start_debrief()
    replayed = [json.loads(line) for line in _drain(ov._debrief_writer_q)]
    assert [m["op"] for m in replayed] == ["monitor", "chords", "payload", "pill"]
