"""tools/proc_counters.py pure parts on fixtures (IP helper tables, PDH items, roles, deltas)."""
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import proc_counters as pc  # noqa: E402


def _nport(port):
    """A port as the IP helper stores it: network byte order in the low 16 bits of a DWORD."""
    return ((port & 0xFF) << 8) | (port >> 8)


def _tcp4(rows, count=None):
    body = b"".join(struct.pack("<6I", state, 0x0100007F, _nport(lp), 0x0100007F, _nport(rp), pid)
                    for state, lp, rp, pid in rows)
    return struct.pack("<I", len(rows) if count is None else count) + body


def _tcp6(rows):
    body = b"".join(b"\0" * 15 + b"\1" + struct.pack("<2I", 0, _nport(lp)) + b"\0" * 16
                    + struct.pack("<4I", 0, _nport(rp), state, pid) for state, lp, rp, pid in rows)
    return struct.pack("<I", len(rows)) + body


def _udp4(rows):
    return struct.pack("<I", len(rows)) + b"".join(struct.pack("<3I", 0, _nport(lp), pid) for lp, pid in rows)


def _udp6(rows):
    return struct.pack("<I", len(rows)) + b"".join(b"\0" * 16 + struct.pack("<3I", 0, _nport(lp), pid)
                                                   for lp, pid in rows)


def test_parse_tcp4_rows_states_ports():
    buf = _tcp4([(5, 50123, 443, 100), (11, 50124, 80, 100), (2, 49124, 0, 200)])
    rows = pc.parse_tcp4(buf)
    assert rows == [{"pid": 100, "state": "ESTABLISHED", "lport": 50123, "rport": 443},
                    {"pid": 100, "state": "TIME_WAIT", "lport": 50124, "rport": 80},
                    {"pid": 200, "state": "LISTEN", "lport": 49124, "rport": 0}]


def test_parse_tcp4_cut_buffer_and_empty():
    buf = _tcp4([(5, 1, 2, 7), (5, 3, 4, 8)], count=5)  # the count says 5, the bytes hold 2
    assert [r["pid"] for r in pc.parse_tcp4(buf)] == [7, 8]
    assert pc.parse_tcp4(b"") == []
    assert pc.parse_tcp4(struct.pack("<I", 0)) == []
    assert pc.parse_tcp4(_tcp4([(5, 1, 2, 9)])[:-1]) == []  # a row cut short is not read


def test_parse_tcp6_and_udp():
    assert pc.parse_tcp6(_tcp6([(5, 50000, 443, 300), (99, 1, 2, 301)])) == [
        {"pid": 300, "state": "ESTABLISHED", "lport": 50000, "rport": 443},
        {"pid": 301, "state": "99", "lport": 1, "rport": 2}]
    assert pc.parse_udp4(_udp4([(5353, 10), (123, 11)])) == [{"pid": 10, "lport": 5353}, {"pid": 11, "lport": 123}]
    assert pc.parse_udp6(_udp6([(5355, 12)])) == [{"pid": 12, "lport": 5355}]


def test_endpoint_counts_per_pid_and_states():
    tcp = pc.parse_tcp4(_tcp4([(5, 1, 2, 100), (11, 3, 4, 100), (11, 5, 6, 200)])) + \
        pc.parse_tcp6(_tcp6([(2, 7, 0, 200)]))
    udp = pc.parse_udp4(_udp4([(9, 100)])) + pc.parse_udp6(_udp6([(10, 300)]))
    got = pc.endpoint_counts(tcp, udp)
    assert got["per_pid"] == {100: {"tcp": 2, "udp": 1}, 200: {"tcp": 2, "udp": 0}, 300: {"tcp": 0, "udp": 1}}
    assert got["tcp_states"] == {"ESTABLISHED": 1, "TIME_WAIT": 2, "LISTEN": 1}
    assert (got["tcp"], got["udp"]) == (4, 2)


GPU_ITEMS = [
    ("pid_100_luid_0x00000000_0x0000C2F1_phys_0_eng_0_engtype_3D", 0, 40.0),
    ("pid_100_luid_0x00000000_0x0000C2F1_phys_0_eng_1_engtype_3D", 0, 15.0),
    ("pid_100_luid_0x00000000_0x0000C2F1_phys_0_eng_5_engtype_VideoDecode", 0, 30.0),
    ("pid_200_luid_0x00000000_0x0000C2F1_phys_0_eng_0_engtype_3D", 1, 0.5),
    ("pid_300_luid_0x00000000_0x0000C2F1_phys_0_eng_0_engtype_3D", 0xC0000BC6, 99.0),  # invalid data: skipped
    ("_Total", 0, 80.0),  # no pid: skipped
]


def test_gpu_util_by_pid_task_manager_rule():
    assert pc.gpu_util_by_pid(GPU_ITEMS) == {100: 55.0, 200: 0.5}
    assert pc.gpu_util_by_pid([]) == {}


def test_gpu_mem_by_pid_sums_adapters():
    items = [("pid_100_luid_0x00000000_0x0000C2F1_phys_0", 0, 100.0 * pc.MB),
             ("pid_100_luid_0x00000000_0x0000D111_phys_0", 0, 28.0 * pc.MB),
             ("pid_200_luid_0x00000000_0x0000C2F1_phys_0", 2, 5.0)]
    assert pc.gpu_mem_by_pid(items) == {100: 128.0 * pc.MB}


def _procs():
    return {
        4: {"pid": 4, "ppid": 0, "name": "System"},
        10: {"pid": 10, "ppid": 4, "name": "Backpost.exe", "create": 1000},
        11: {"pid": 11, "ppid": 10, "name": "backpost-engine.exe", "create": 1010},
        12: {"pid": 12, "ppid": 11, "name": "conhost.exe", "create": 1011},
        13: {"pid": 13, "ppid": 10, "name": "msedgewebview2.exe", "create": 1020},
        14: {"pid": 14, "ppid": 13, "name": "msedgewebview2.exe", "create": 1021},
        15: {"pid": 15, "ppid": 10, "name": "notepad.exe", "create": 500},  # older than its "parent": reused pid
        20: {"pid": 20, "ppid": 4, "name": "RocketLeague.exe", "create": 900},
        30: {"pid": 30, "ppid": 4, "name": "explorer.exe", "create": 1},
    }


def test_classify_roles_and_groups():
    got = pc.classify(_procs())
    assert got == {10: ("app", "app"), 11: ("engine", "engine"), 12: ("child", "engine"),
                   13: ("webview", "app"), 14: ("webview", "app"), 20: ("rl", "rl")}


def test_classify_without_create_times_keeps_children():
    procs = {k: {kk: vv for kk, vv in v.items() if kk != "create"} for k, v in _procs().items()}
    assert pc.classify(procs)[15] == ("child", "app")


def _sample(wall, mono, procs, *, gpu=True, self_cpu=1.0):
    per = {}
    for pid, p in procs.items():
        per[pid] = {"pid": pid, "ppid": p["ppid"], "name": p["name"], "create": p["create"], "cpu_s": p["cpu"],
                    "private": p.get("private", 100 * pc.MB), "ws": 50 * pc.MB, "handles": 300, "threads": 20,
                    "gdi": 5, "user": 7, "path": None}
    roles = pc.classify(per)
    for pid in per:
        per[pid]["role"], per[pid]["group"] = roles[pid]
    return {"wall": wall, "mono": mono, "procs": per,
            "system": {"avail_mb": 9000.0, "commit_pct": 40.0, "nonpaged_pool_mb": 500.0},
            "endpoints": {"per_pid": {11: {"tcp": 2, "udp": 1}}, "tcp_states": {"ESTABLISHED": 2}, "tcp": 2, "udp": 1},
            "gpu_util": {20: 61.5, 13: 0.4} if gpu else None, "gpu_mem": {20: 2048 * pc.MB} if gpu else None,
            "hard_faults_s": 3.0, "self": {"cpu_s": self_cpu, "ws": 22 * pc.MB}}


WALL0 = 1_764_000_000.0


def test_delta_record_per_minute_cpu():
    ft0 = pc.filetime_of(WALL0)
    before = {10: {"ppid": 4, "name": "Backpost.exe", "create": ft0 - 10**9, "cpu": 100.0},
              11: {"ppid": 10, "name": "backpost-engine.exe", "create": ft0 - 10**9, "cpu": 50.0},
              20: {"ppid": 4, "name": "RocketLeague.exe", "create": ft0 - 10**8, "cpu": 300.0}}
    after = {10: {**before[10], "cpu": 101.5},
             11: {**before[11], "cpu": 58.0},
             20: {**before[20], "cpu": 345.0},
             13: {"ppid": 10, "name": "msedgewebview2.exe", "create": ft0 + 10**7, "cpu": 0.75},  # new in the minute
             14: {"ppid": 10, "name": "msedgewebview2.exe", "create": ft0 - 10**7, "cpu": 9.0}}  # missed before
    rec = pc.delta_record(_sample(WALL0, 100.0, before, self_cpu=1.0),
                          _sample(WALL0 + 60, 160.0, after, self_cpu=1.08))
    cpu = {p["pid"]: p["cpu_s"] for p in rec["procs"]}
    assert cpu == {10: 1.5, 11: 8.0, 13: 0.75, 14: None, 20: 45.0}
    assert rec["interval_s"] == 60.0
    g = rec["groups"]
    assert g["app"]["cpu_s"] == 2.25 and g["app"]["cpu_unknown"] == 1 and g["app"]["count"] == 3
    assert g["engine"]["cpu_s"] == 8.0 and g["engine"]["tcp"] == 2 and g["engine"]["udp"] == 1
    assert g["backpost"]["cpu_s"] == 10.25
    assert g["rl"]["gpu_pct"] == 61.5 and g["rl"]["gpu_mem_mb"] == 2048.0
    assert g["backpost"]["gpu_pct"] == 0.4
    assert rec["rl_running"] and rec["app_running"] and rec["engine_alive"]
    assert rec["gpu"] == "ok"
    assert rec["self"] == {"cpu_s": 0.08, "ws_mb": 22.0}
    assert rec["system"]["hard_faults_s"] == 3.0 and rec["system"]["tcp"] == 2


def test_delta_record_pid_reuse_is_not_the_same_process():
    ft0 = pc.filetime_of(WALL0)
    before = {10: {"ppid": 4, "name": "Backpost.exe", "create": ft0 - 500, "cpu": 100.0}}
    after = {10: {"ppid": 4, "name": "Backpost.exe", "create": ft0 + 500, "cpu": 2.0}}  # a new app, same pid
    rec = pc.delta_record(_sample(WALL0, 0.0, before), _sample(WALL0 + 60, 60.0, after))
    assert rec["procs"][0]["cpu_s"] == 2.0


def test_delta_record_engine_missing_and_gpu_na():
    ft0 = pc.filetime_of(WALL0)
    procs = {10: {"ppid": 4, "name": "Backpost.exe", "create": ft0 - 1, "cpu": 1.0},
             20: {"ppid": 4, "name": "RocketLeague.exe", "create": ft0 - 1, "cpu": 1.0}}
    rec = pc.delta_record(_sample(WALL0, 0.0, procs, gpu=False), _sample(WALL0 + 10, 10.0, procs, gpu=False))
    assert rec["rl_running"] and rec["app_running"] and not rec["engine_alive"]
    assert rec["gpu"] == "n/a"
    assert rec["groups"]["backpost"]["gpu_pct"] is None
    assert all(p["gpu_pct"] is None for p in rec["procs"])
    assert rec["interval_s"] == 10.0


def test_delta_record_orphan_engine_is_not_alive():
    ft0 = pc.filetime_of(WALL0)
    procs = {11: {"ppid": 999, "name": "backpost-engine.exe", "create": ft0 - 1, "cpu": 1.0}}
    rec = pc.delta_record(_sample(WALL0, 0.0, procs), _sample(WALL0 + 60, 60.0, procs))
    assert not rec["engine_alive"] and not rec["app_running"]


def test_filetime_of_epoch():
    assert pc.filetime_of(0) == 116444736000000000


@pytest.mark.parametrize("name,size", [("TCP4_ROW", 24), ("TCP6_ROW", 56), ("UDP4_ROW", 12), ("UDP6_ROW", 28)])
def test_row_sizes_match_the_owner_pid_structs(name, size):
    assert getattr(pc, name) == size


# ------------------------------------------------------------------ harness snapshot
def _snap(procs, wall=0.0, **system):
    base = {"avail_mb": 8000, "commit_mb": 20000, "commit_limit_mb": 40000, "nonpaged_pool_mb": 900}
    base.update(system)
    return {"wall": wall, "system": {**base, "processes": len(procs), "tcp": 10, "tcp_time_wait": 2, "udp": 5},
            "procs": procs}


def test_system_snapshot_from_seams():
    procs = {4: {"ppid": 0, "name": "System"}, 100: {"ppid": 4, "name": "python.exe"}}
    snap = pc.system_snapshot(
        procs=procs, system={"avail_mb": 5, "commit_mb": 6, "commit_limit_mb": 7, "nonpaged_pool_mb": 8,
                             "handles": 9, "x": 1},
        endpoints={"tcp": 3, "udp": 2, "tcp_states": {"TIME_WAIT": 1, "ESTABLISHED": 2}},
        counters=lambda pid: {"create": pid * 10, "path": "C:\\py\\python.exe"} if pid != 4 else None,
        wall=lambda: 12.5)
    assert snap == {"wall": 12.5,
                    "system": {"avail_mb": 5, "commit_mb": 6, "commit_limit_mb": 7, "nonpaged_pool_mb": 8,
                               "handles": 9, "processes": 2, "tcp": 3, "tcp_time_wait": 1, "udp": 2},
                    "procs": {4: {"ppid": 0, "name": "System", "create": None, "path": None},
                              100: {"ppid": 4, "name": "python.exe", "create": 1000, "path": "C:\\py\\python.exe"}}}


def test_system_snapshot_unreadable_counters_are_none(monkeypatch):
    def fail():
        raise OSError("no access")
    monkeypatch.setattr(pc, "system_counters", fail)
    monkeypatch.setattr(pc, "ip_tables", fail)
    snap = pc.system_snapshot(procs={}, counters=lambda pid: None, wall=lambda: 1.0)
    assert snap["system"] == {k: (0 if k == "processes" else None) for k in pc.SNAP_KEYS}


def test_left_over_children_orphans_and_old_processes():
    root = 50
    before = _snap({50: {"ppid": 1, "name": "python.exe", "create": 500},
                    60: {"ppid": 1, "name": "node.exe", "create": 400}})
    after = _snap({
        1: {"ppid": 0, "name": "explorer.exe", "create": 10},
        50: {"ppid": 1, "name": "python.exe", "create": 500},  # the gate itself: never listed
        60: {"ppid": 1, "name": "node.exe", "create": 400},  # there before
        70: {"ppid": 50, "name": "python.exe", "create": 600},  # child of the gate
        71: {"ppid": 70, "name": "conhost.exe", "create": 610},  # grandchild
        80: {"ppid": 999, "name": "msedge.exe", "create": 700},  # orphan of a harness image
        81: {"ppid": 999, "name": "notepad.exe", "create": 700},  # orphan, not a harness image
        90: {"ppid": 1, "name": "python.exe", "create": 650},  # new, but not ours (parent alive, not the gate)
        95: {"ppid": 999, "name": "node.exe", "create": 100},  # older than the gate start
    })
    got = pc.left_over(before, after, root, started=500)
    assert got == [{"pid": 70, "name": "python.exe", "ppid": 50, "how": "child"},
                   {"pid": 71, "name": "conhost.exe", "ppid": 70, "how": "child"},
                   {"pid": 80, "name": "msedge.exe", "ppid": 999, "how": "orphan"}]
    # a reused pid (same pid, new create time) is new; started None counts every new pid
    after2 = _snap({50: {"ppid": 1, "name": "python.exe", "create": 500},
                    60: {"ppid": 50, "name": "node.exe", "create": 900}})
    assert [r["pid"] for r in pc.left_over(before, after2, root)] == [60]


def test_chain_breaks_on_a_reused_parent_pid():
    procs = {70: {"ppid": 50, "create": 600}, 50: {"ppid": 1, "create": 900}}  # parent younger than child
    assert not pc._chain_reaches(70, 1, procs)
    assert pc._chain_reaches(70, 50, procs)
    loop = {1: {"ppid": 2, "create": None}, 2: {"ppid": 1, "create": None}}
    assert not pc._chain_reaches(1, 3, loop)


def test_snapshot_lines_report_only():
    before = _snap({}, wall=100.0)
    after = _snap({}, wall=161.6, avail_mb=7000, nonpaged_pool_mb=None)
    lines = pc.snapshot_lines(before, after, [])
    assert lines[0].startswith("harness: ok 62 s; avail_mb 8000->7000 (-1000), commit_mb 20000->20000 (+0),")
    assert "nonpaged_pool_mb 900->n/a" in lines[0] and "handles n/a->n/a" in lines[0]
    assert lines[1] == "harness: left-over processes: none"
    many = [{"pid": i, "name": "node.exe", "how": "orphan"} for i in range(23)]
    line = pc.snapshot_lines(before, after, many, label="smoke")[1]
    assert line.startswith("smoke: WARN left-over processes: 23: node.exe 0 (orphan), ") and line.endswith(
        ", ... 3 more")
    assert not any("FAIL" in ln for ln in lines)


def test_snapshot_lines_warn_past_the_design_limits():
    """Available memory down more than 2 GB, commit up more than 2 GB, nonpaged pool up more than
    256 MB, system handles up more than 20 000, TIME_WAIT up more than 2 000, UDP up more than 200: WARN, never
    FAIL; exactly at a limit is no WARN."""
    before = _snap({}, wall=0.0, handles=1000)
    assert pc.over_limits(before, _snap({}, avail_mb=8000 - 2048, commit_mb=20000 + 2048, handles=21000)) == []
    after = _snap({}, wall=10.0, avail_mb=8000 - 2049, commit_mb=20000 + 2049, nonpaged_pool_mb=900 + 257,
                  handles=21001)
    after["system"].update(tcp_time_wait=2 + 2001, udp=5 + 201)
    over = pc.over_limits(before, after)
    assert over == ["avail_mb", "commit_mb", "nonpaged_pool_mb", "handles", "tcp_time_wait", "udp"], over
    line = pc.snapshot_lines(before, after, [])[0]
    assert line.startswith("harness: WARN 10 s; ") and line.endswith(
        "; over: avail_mb, commit_mb, nonpaged_pool_mb, handles, tcp_time_wait, udp"), line
    assert pc.over_limits(before, _snap({}, avail_mb=None)) == [], "a value not read is never over"


def test_history_row():
    before = _snap({}, wall=100.0)
    after = _snap({}, wall=161.66, avail_mb=5000)
    row = pc.history_row(before, after, [{"pid": 7, "name": "node.exe", "ppid": 1, "how": "orphan"}],
                         label="gate", at="2026-11-26T12:00:00")
    assert row == {"label": "gate", "at": "2026-11-26T12:00:00", "secs": 61.7,
                   "before": before["system"], "after": after["system"], "over": ["avail_mb"],
                   "left": [{"pid": 7, "name": "node.exe", "how": "orphan"}]}


def test_left_over_never_names_the_owner_app_or_the_game(tmp_path):
    """The rule: the report never points at the owner's installed Backpost or Rocket League, even when the rule
    would list them (an orphan of a harness image, or a pid whose chain reaches the gate); a stand-in under the
    replica root is the harness's and is listed."""
    install, replica = tmp_path / "Local" / "BackpostApp", tmp_path / "data" / "replica"
    before = _snap({50: {"ppid": 1, "name": "python.exe", "create": 500}})
    after = _snap({
        50: {"ppid": 1, "name": "python.exe", "create": 500},
        70: {"ppid": 999, "name": "Backpost.exe", "create": 600, "path": str(install / "current" / "Backpost.exe")},
        71: {"ppid": 70, "name": "backpost-engine.exe", "create": 601,
             "path": str(install / "current" / "backpost-engine.exe")},
        72: {"ppid": 999, "name": "RocketLeague.exe", "create": 602, "path": "C:\\Games\\RocketLeague.exe"},
        73: {"ppid": 50, "name": "RocketLeague.exe", "create": 603, "path": None},  # no path read: the game
        74: {"ppid": 999, "name": "RocketLeague.exe", "create": 604, "path": str(replica / "s" / "RocketLeague.exe")},
        75: {"ppid": 999, "name": "Backpost.exe", "create": 605, "path": str(tmp_path / "wt" / "dist" / "Backpost.exe")},
    })
    got = pc.left_over(before, after, 50, started=500, install_dir=install, replica_root=replica)
    assert [r["pid"] for r in got] == [74, 75], got
    assert pc.protected({"name": "RocketLeague.exe", "path": None})
    assert not pc.protected({"name": "node.exe", "path": None}, install, replica)


def test_owner_install_name_is_the_release_pack_id():
    text = (Path(__file__).resolve().parents[1] / "tools" / "build_release.py").read_text(encoding="utf-8")
    assert f'PACK_ID, PACK_TITLE, PACK_AUTHORS, MAIN_EXE = "{pc.OWNER_INSTALL_NAME}",' in text


# ------------------------------------------------------------------ process objects and the memory lines
SAMPLE = {"free_mb": 12400, "committed_gb": 16.5, "proc_objects": 1500, "live_procs": 250, "pool_np_mb": 820}


def test_mem_sample_from_seams():
    class Objects:
        def read(self):
            return 1500
    got = pc.mem_sample(Objects(), system={"avail_mb": 12399.6, "commit_mb": 16896.2, "nonpaged_pool_mb": 820.4},
                        live=250)
    assert got == SAMPLE, got


def test_mem_sample_unread_values_are_none(monkeypatch):
    class Broken:
        def read(self):
            raise OSError("pdh gone")

    def no_system():
        raise OSError("no access")
    monkeypatch.setattr(pc, "system_counters", no_system)
    monkeypatch.setattr(pc, "list_processes", no_system)
    assert pc.mem_sample(Broken()) == dict.fromkeys(pc.MEM_KEYS)


def test_mem_sample_reads_this_pc_in_this_process(monkeypatch):
    """Every value reads in this process (GetPerformanceInfo, Toolhelp, one PDH query): a process start
    through subprocess fails the read here. No assumption about the leak: only that the counter reads."""
    import subprocess

    def no_process(*a, **k):
        raise AssertionError("mem_sample started a process")
    monkeypatch.setattr(subprocess, "Popen", no_process)
    objects = pc.ProcObjects()
    try:
        got = pc.mem_sample(objects)
        again = objects.read()  # the kept query reads again
    finally:
        objects.close()
    assert all(got[k] is not None for k in pc.MEM_KEYS), got
    assert got["proc_objects"] > 0 and got["live_procs"] > 0 and got["free_mb"] > 0, got
    assert isinstance(again, int) and again > 0
    assert pc.mem_sample()["proc_objects"] is not None, "a one-shot read opens and closes its own query"


def test_mem_text_and_cost():
    first = dict(SAMPLE)
    later = dict(SAMPLE, proc_objects=5500, free_mb=10800, live_procs=252, pool_np_mb=None)
    assert pc.mem_text(first) == ("free_mb 12400, committed_gb 16.5, proc_objects 1500, live_procs 250, "
                                  "pool_np_mb 820")
    assert pc.mem_text(later, first) == ("free_mb 10800, committed_gb 16.5, proc_objects 5500 (+4000), "
                                         "live_procs 252, pool_np_mb n/a")
    assert pc.mem_cost(first, later) == ("process objects +4000 (1500 -> 5500), live processes 250 -> 252, "
                                         "free 12400 -> 10800 MB")
    assert pc.mem_cost(first, dict(later, proc_objects=None)).startswith(
        "process objects n/a (\\Objects\\Processes not read), live processes 250 -> 252")


def test_memlog_row_is_ascii_without_commas():
    row = pc.memlog_row(dict(SAMPLE, pool_np_mb=None), 'gate end step 1, step 2 "x"\r\nexit 0 → ok',
                        "2026-04-12T08:30:00")
    assert row == "2026-04-12T08:30:00,gate end step 1 step 2 x exit 0 ? ok,12400,16.5,1500,250,", row
    assert row.isascii() and row.count(",") == len(pc.MEMLOG_COLUMNS) - 1


def test_memlog_append_only_keeps_the_file(tmp_path):
    """An existing file (CR LF, a label with a comma) keeps every byte; a row follows with the file's line end; a
    last line without its end gets one first; a new file starts with the column line."""
    lead = (b"time,label,free_mb,committed_gb,proc_objects,live_procs,pool_np_mb\r\n"
            b"2026-04-12T08:00:00,run1 start, no agents,1200,40,90000,300,1500\r\n")
    path = tmp_path / "memlog.csv"
    path.write_bytes(lead)
    pc.memlog_append(path, "2026-04-12T08:30:00,gate start step 1,1,2.0,3,4,5")
    assert path.read_bytes() == lead + b"2026-04-12T08:30:00,gate start step 1,1,2.0,3,4,5\r\n"
    cut = tmp_path / "cut.csv"
    cut.write_bytes(b"time,label\nrow without end")
    pc.memlog_append(cut, "r2")
    assert cut.read_bytes() == b"time,label\nrow without end\nr2\n"
    new = tmp_path / "sub" / "new.csv"
    pc.memlog_append(new, "r1")
    assert new.read_bytes() == b"time,label,free_mb,committed_gb,proc_objects,live_procs,pool_np_mb\r\nr1\r\n"


def test_memlog_columns_are_the_lead_file_columns():
    assert ",".join(pc.MEMLOG_COLUMNS) == "time,label,free_mb,committed_gb,proc_objects,live_procs,pool_np_mb"


# --- the AMD display driver guard ---
AMD_IGPU = {"ProviderName": "Advanced Micro Devices, Inc.",
            "MatchingDeviceId": "PCI\\VEN_1002&DEV_1A01&SUBSYS_12345678&REV_A1"}
OTHER_ADAPTERS = [{"ProviderName": "Example Display, Inc.", "DriverVersion": "12.40.10.100",
                   "MatchingDeviceId": "Root\\exdisp"},
                  {"ProviderName": "NVIDIA", "DriverVersion": "32.0.15.4200",
                   "MatchingDeviceId": "pci\\ven_10de&dev_2400"}]
OLD_DRIVER_WARN = ("WARN amdkmdag 31.0.12000.1 is older than 32.0.21045.29003: exited processes stay in memory until a "
                   "restart")


def _registry(*amd_versions, **amd):
    """A fake registry reader: two non-AMD adapters, then one AMD adapter per version."""
    return lambda: OTHER_ADAPTERS + [dict(AMD_IGPU, DriverVersion=v, **amd) for v in amd_versions]


def test_amd_driver_line_older_equal_newer():
    assert pc.AMD_DRIVER_MIN == "32.0.21045.29003"
    assert pc.amd_driver_line(_registry("31.0.12000.1")) == OLD_DRIVER_WARN
    assert pc.amd_driver_line(_registry("32.0.21045.29003")) == ("ok amdkmdag 32.0.21045.29003 "
                                                                 "(not older than 32.0.21045.29003)")
    assert pc.amd_driver_line(_registry(" 32.0.21045.29004 ")) == ("ok amdkmdag 32.0.21045.29004 "
                                                                   "(not older than 32.0.21045.29003)")
    assert pc.amd_driver_line(_registry("33.0.1.0")).startswith("ok amdkmdag 33.0.1.0 ")
    # numbers, not text: 9999 < 21045 although "9" sorts after "2"
    assert pc.amd_driver_line(_registry("32.0.9999.29003")).startswith("WARN amdkmdag 32.0.9999.29003 is older ")
    # two AMD adapters: the older driver counts
    assert pc.amd_driver_line(_registry("32.0.21045.29003", "31.0.12000.1")) == OLD_DRIVER_WARN
    # the PCI vendor id alone or the provider name alone marks an AMD adapter
    assert pc.amd_driver_line(_registry("31.0.12000.1", ProviderName="")) == OLD_DRIVER_WARN
    assert pc.amd_driver_line(_registry("31.0.12000.1", MatchingDeviceId=None)) == OLD_DRIVER_WARN


def test_amd_driver_line_none_without_an_amd_adapter_or_a_readable_version():
    assert pc.amd_driver_line(_registry()) is None, "no AMD adapter (NVIDIA 32.0.15.4200 is no AMD driver)"
    assert pc.amd_driver_line(lambda: []) is None
    for bad in (None, "", "32.0.x.1", "unknown", 32):
        assert pc.amd_driver_line(_registry(bad)) is None, bad
    assert pc.amd_driver_line(_registry(None, "31.0.12000.1")) == OLD_DRIVER_WARN, (
        "the readable AMD adapter still counts")

    def denied():
        raise PermissionError(13, "Access is denied")

    def missing():
        raise FileNotFoundError(2, "The system cannot find the file specified")

    def broken():
        raise RuntimeError("not a registry error")

    for reader in (denied, missing, broken, lambda: None, lambda: [None, 1, "x"]):
        assert pc.amd_driver_line(reader) is None, reader


def test_amd_driver_line_reads_this_pc_in_this_process(monkeypatch):
    """The default reader reads the display adapter keys with winreg in this process: a process start through
    subprocess fails the read here. No assumption about the host's driver: only the form of what it reads."""
    import subprocess

    def no_process(*a, **k):
        raise AssertionError("the driver read started a process")
    monkeypatch.setattr(subprocess, "Popen", no_process)
    adapters = pc.display_adapters()
    assert adapters and all(set(a) == set(pc.DRIVER_VALUES) for a in adapters), adapters
    line = pc.amd_driver_line()
    assert line is None or line.startswith(("ok amdkmdag ", "WARN amdkmdag ")), line


def test_harness_code_stops_no_process():
    """The left-over rule reports; it never ends a process (by name or otherwise)."""
    import ast
    source = (Path(__file__).resolve().parents[1] / "tools" / "proc_counters.py").read_text(encoding="utf-8")
    names = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(ast.parse(source))
             if isinstance(n, (ast.Attribute, ast.Name))}
    assert not names & {"TerminateProcess", "kill", "killpg", "terminate", "Popen", "startfile"}, names
    assert "taskkill" not in source.lower() and "stop-process" not in source.lower()
