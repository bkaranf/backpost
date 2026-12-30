"""config.load parses config.yaml once until the file changes; the DPAPI token is read only on access; the
overlay_park_open line prints once per process. Every caller gets its own Config with the same values as a fresh
parse."""
import os
import threading

import pytest
import yaml

from backpost import config


def _cfg_text(pid: str, port: int, extra: str = "") -> str:
    return f'player_ids: ["{pid}"]\nstats_port: {port}\n{extra}'


@pytest.fixture
def parses(monkeypatch):
    """Counts yaml.safe_load calls made by config.py."""
    seen = []
    real = yaml.safe_load

    def counted(*a, **k):
        seen.append(1)
        return real(*a, **k)

    monkeypatch.setattr(config.yaml, "safe_load", counted)
    return seen


def test_unchanged_file_parses_once_and_each_caller_gets_its_own_config(tmp_path, parses):
    path = tmp_path / "config.yaml"
    path.write_text(_cfg_text("Epic:me", 49200, "playlists: [13]\nbenchmarks: {bcpm: {13: 900}}\n"),
                    encoding="utf-8")
    first = config.load(path)
    second = config.load(path)
    assert len(parses) == 1, "an unchanged config.yaml must not parse again"
    assert first is not second and first.player_ids is not second.player_ids
    assert first.playlists is not second.playlists and first.benchmark_overrides is not second.benchmark_overrides
    first.player_ids.append("Epic:other")
    first.playlists.add(99)
    first.benchmark_overrides["bcpm"][13] = 1.0
    third = config.load(path)
    assert third.player_ids == ["Epic:me"] and third.playlists == {13}
    assert third.benchmark_overrides == {"bcpm": {13: 900.0}}, "a caller's edit reached the cache"
    assert len(parses) == 1


def test_edit_replace_delete_give_a_fresh_load(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(_cfg_text("Epic:a", 49200), encoding="utf-8")
    assert config.load(path).player_ids == ["Epic:a"]
    path.write_text(_cfg_text("Epic:bb", 49201), encoding="utf-8")  # in-place edit
    assert (config.load(path).player_ids, config.load(path).stats_port) == (["Epic:bb"], 49201)
    new = tmp_path / "new.yaml"
    new.write_text(_cfg_text("Epic:ccc", 49202), encoding="utf-8")
    os.replace(new, path)  # the settings writer's way
    assert config.load(path).player_ids == ["Epic:ccc"]
    path.unlink()
    gone = config.load(path)  # a missing file loads as the bootstrap text
    assert gone.player_ids == [] and gone.stats_port == 49124


def test_same_tick_same_size_write_is_seen(tmp_path, parses):
    path = tmp_path / "config.yaml"
    path.write_text(_cfg_text("Epic:aaaa", 49200), encoding="utf-8")
    before = os.stat(path)
    assert config.load(path).player_ids == ["Epic:aaaa"]
    path.write_text(_cfg_text("Epic:bbbb", 49201), encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))  # the same mtime tick
    after = os.stat(path)
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size), "setup: same tick, same size"
    loaded = config.load(path)
    assert (loaded.player_ids, loaded.stats_port) == (["Epic:bbbb"], 49201), "a same-tick same-size write missed"
    assert len(parses) == 2


def test_every_writer_leaves_the_next_load_fresh(tmp_path):
    from backpost import app_settings
    path = tmp_path / "config.yaml"
    assert config.write_default(path) is True  # the first-start write
    assert config.load(path).player_ids == []
    text = path.read_text(encoding="utf-8")
    # account pick, settings save, hotkey save and the Advanced text all write through save_text
    assert app_settings.save_text(path, app_settings.apply_form(text, {"player_ids": ["Epic:me"]})) is None
    assert config.load(path).player_ids == ["Epic:me"]
    text = path.read_text(encoding="utf-8")
    assert app_settings.save_text(path, app_settings.apply_form(text, {"overlay_hotkey_toggle": "ctrl+shift+f9"})) \
        is None
    assert config.load(path).overlay_hotkey_toggle == "ctrl+shift+f9"
    assert config.hotkeys_at(path)["toggle"] == "ctrl+shift+f9"


def test_an_error_is_not_cached(tmp_path, capsys):
    path = tmp_path / "config.yaml"
    path.write_text(_cfg_text("Epic:me", 49200), encoding="utf-8")
    assert config.load(path).stats_port == 49200
    path.write_text('player_ids: ["Epic:me"]\nstats_port: [\n', encoding="utf-8")
    for _ in range(2):
        with pytest.raises(config.ConfigError, match="is not valid YAML") as bad:
            config.load(path)
        assert str(path) in str(bad.value) and "line" in str(bad.value), "the YAML error must name the file"
    path.write_text(_cfg_text("Epic:me", 70000), encoding="utf-8")  # valid YAML, an invalid value
    for _ in range(2):
        with pytest.raises(config.ConfigError, match="stats_port must be a port number"):
            config.load(path)
    path.write_bytes(b'player_ids: ["\xff"]\n')
    for _ in range(2):
        with pytest.raises(config.ConfigError, match="could not be read"):
            config.load(path)
    assert config.pause_rl_at(path) is False and config.lobby_at(path)["pad"] == "off"  # the default is Off
    capsys.readouterr()
    path.write_text(_cfg_text("Epic:me", 49201), encoding="utf-8")
    assert config.load(path).stats_port == 49201


def test_two_threads_see_whole_configs_and_the_last_write(tmp_path):
    from backpost import fsutil
    path = tmp_path / "config.yaml"
    texts = {pid: _cfg_text(pid, port) for pid, port in (("Epic:a", 49201), ("Epic:b", 49202))}
    ports = {"Epic:a": 49201, "Epic:b": 49202}
    path.write_text(texts["Epic:a"], encoding="utf-8")
    errors = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                try:
                    cfg = config.load(path)
                except config.ConfigError as exc:
                    # Windows: an open during the writer's replace can be refused (sharing); as before the cache, a
                    # ConfigError naming the read, never a mixed Config
                    assert "could not be read" in str(exc), exc
                    continue
                assert ports[cfg.player_id] == cfg.stats_port, cfg
                stop.wait(0.002)  # pacing only: leaves the writer's replace a gap (Windows sharing)
        except Exception as exc:  # the main thread asserts on it
            errors.append(exc)

    def writer():
        try:
            for i in range(30):
                pid = ("Epic:a", "Epic:b")[i % 2]
                tmp = tmp_path / f"w{i}.yaml"
                tmp.write_text(texts[pid], encoding="utf-8")
                fsutil.replace_with_retry(tmp, path)  # save_text's replace (a reader may hold the file a moment)
                assert config.load(path).player_id == pid
        except Exception as exc:
            errors.append(exc)

    readers = [threading.Thread(target=reader) for _ in range(2)]
    for t in readers:
        t.start()
    w = threading.Thread(target=writer)
    w.start()
    w.join(60)
    stop.set()
    for t in readers:
        t.join(60)
    assert not w.is_alive() and not any(t.is_alive() for t in readers)
    assert errors == [], errors
    assert config.load(path).player_id == "Epic:b"


def test_the_token_is_read_only_on_access(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    from backpost import dpapi
    from backpost import secrets as token_store
    token_store.save_token("tok-cache-made-up")
    decrypts = []
    real = dpapi.unprotect
    monkeypatch.setattr(dpapi, "unprotect", lambda data: decrypts.append(1) or real(data))
    path = tmp_path / "config.yaml"
    path.write_text(_cfg_text("Epic:me", 49200), encoding="utf-8")
    cfg = config.load(path)
    config.load(path)
    assert decrypts == [], "a plain load decrypted the token"
    assert "tok-cache-made-up" not in repr(cfg)
    assert cfg.ballchasing_token == "tok-cache-made-up" and len(decrypts) == 1
    token_store.save_token("tok-cache-second")  # the store read at each access, as each old load did
    assert cfg.ballchasing_token == "tok-cache-second"
    # A yaml token still wins and needs no decrypt; an explicit Config keeps its plain value
    path.write_text(_cfg_text("Epic:me", 49200, 'ballchasing_token: "tok-yaml"\n'), encoding="utf-8")
    decrypts.clear()
    assert config.load(path).ballchasing_token == "tok-yaml" and decrypts == []
    assert config.Config(player_ids=[]).ballchasing_token == ""
    assert config.Config(player_ids=[], ballchasing_token="x").ballchasing_token == "x"


def test_park_line_prints_once_per_process(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "_park_said", False)
    a, b = tmp_path / "a.yaml", tmp_path / "b.yaml"
    a.write_text(_cfg_text("Epic:me", 49200, "overlay_park_open: true\n"), encoding="utf-8")
    b.write_text(_cfg_text("Epic:you", 49201, "overlay_park_open: false\n"), encoding="utf-8")
    capsys.readouterr()
    for _ in range(3):
        config.load(a)
        config.load(b)
    lines = [line for line in capsys.readouterr().out.splitlines() if "overlay_park_open retired" in line]
    assert len(lines) == 1, lines


def test_an_unknown_key_prints_one_line_per_process_and_never_its_value(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "_unknown_said", set())
    path = tmp_path / "config.yaml"
    path.write_text(_cfg_text("Epic:me", 49200, "overlay_hotkey_togle: ctrl+f7\nballchasing_tokn: made-up-secret\n"
                              "'D:\\Replays\\someone': 1\n7: 2\ntoast: true\nplayer_name: Someone\n"),
                    encoding="utf-8")
    capsys.readouterr()
    for _ in range(3):
        config.load(path)
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["config: a line that is no setting (line ignored)",
                     "config: unknown key ballchasing_tokn (key ignored)",
                     "config: unknown key overlay_hotkey_togle (key ignored)"], lines
    path.write_text(_cfg_text("Epic:me", 49200, "sheet_pat: y\n"), encoding="utf-8")  # a later edit
    config.load(path)
    assert capsys.readouterr().out.splitlines() == ["config: unknown key sheet_pat (key ignored)"]


class _ReadKeys(dict):
    """A parsed config.yaml that records each key a reader asks for (get, [], in)."""

    def __init__(self, data, asked):
        super().__init__(data)
        self._asked = asked

    def get(self, key, default=None):
        self._asked.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._asked.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self._asked.add(key)
        return super().__contains__(key)


def test_every_key_of_the_example_file_is_read_by_the_loader(monkeypatch):
    """config.example.yaml lists only keys a config reader asks for (config.load and the *_at readers
    the overlay and the engine use); a retired key (model, toast, overlay_style, ...) fails here."""
    from pathlib import Path
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    asked: set = set()
    real = config._parse

    def recording(path, raw):
        data = real(path, raw)
        return _ReadKeys(data, asked) if isinstance(data, dict) else data
    monkeypatch.setattr(config, "_parse", recording)
    cfg = config.load(example)
    assert cfg.playlists == {10, 11, 13}
    config.overlay_opacity_at(example)
    config.lobby_at(example)
    config.pause_rl_at(example)
    assert config.hotkeys_at(example) is not None
    keys = set(yaml.safe_load(example.read_text(encoding="utf-8")))
    assert keys and keys <= asked, f"keys no reader takes: {sorted(keys - asked)}"
    assert asked <= config.KNOWN_KEYS, f"keys the log would call unknown: {sorted(asked - config.KNOWN_KEYS)}"
