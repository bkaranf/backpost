"""Tests for tools/preview_clips.py and tools/preview_clips.json.

Fast tier: no ffmpeg and no recordings needed; one test verifies the committed backpost/static/previews/ folder.
The slow-tier tests exercise --source, --recover and --crop end to end with real ffmpeg.
"""
from __future__ import annotations

import ast
import dataclasses
import importlib.util
import io
import json
import math
import operator
import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("preview_clips_tool", ROOT / "tools" / "preview_clips.py")
pc = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = pc
_SPEC.loader.exec_module(pc)


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _tkhd(width: int, height: int) -> bytes:
    """Version 0 track header: 76 bytes of fields, then width and height as 16.16 fixed point."""
    return _box(b"tkhd", b"\x00" * 76 + struct.pack(">II", width << 16, height << 16))


def _make_mp4(*handlers: bytes, pad: int = 0, size: tuple[int, int] = (1920, 1080)) -> bytes:
    """Build a minimal ISO BMFF MP4 byte string with one track per 4-byte handler."""
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    traks = b""
    for handler in handlers:
        # FullBox: version(1) + flags(3) + pre_defined(4) + handler_type(4) + reserved(12) + name(1)
        hdlr = _box(b"hdlr", b"\x00" * 8 + handler + b"\x00" * 13)
        traks += _box(b"trak", _tkhd(*size) + _box(b"mdia", hdlr))
    moov = _box(b"moov", traks)
    free = _box(b"free", b"\x00" * pad) if pad > 0 else b""
    return ftyp + moov + free


VIDEO_ONLY_MP4 = _make_mp4(b"vide")
VIDEO_AND_AUDIO_MP4 = _make_mp4(b"vide", b"soun")
def _make_jpg(width: int = 1920, height: int = 1080) -> bytes:
    """SOI, a JFIF segment, a baseline start-of-frame segment with the picture size, EOI."""
    jfif = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + jfif + sof0 + b"\xff\xd9"


TINY_JPG = _make_jpg()


_NAME_COVER = {
    "kind": "name",
    "box": [100, 200, 100, 20],
    "name": "kestrel",
    "fill": "#1e1e1e",
    "shape": "rect",
    "font": "regular",
    "size": 14,
    "color": "#f5f5f7",
}


def _valid_entry(**overrides) -> dict:
    base = {
        "name": "podium",
        "source": "sample-recording.mp4",
        "start": 10.5,
        "length": 2.5,
        "shows": "The podium after a ranked match",
    }
    base.update(overrides)
    return base


# ------------------------------------------------------------------------------------------------ loader


def test_checked_in_list_loads_the_five_expected_clips():
    clips = pc.load_clips(pc.DEFAULT_LIST)
    assert [c.name for c in clips] == ["podium", "freeplay", "freeplay-paused", "lineup", "countdown"]
    stems = {Path(c.source).stem for c in clips}
    assert len(stems) == 1, stems
    dated = [s for s in stems if re.search(r"\d{4}\D?\d{2}\D?\d{2}|\d{1,2}\D\d{2}", s)]
    assert dated == [], f"a source name in the shipped list holds a date or clock: {dated}"
    assert all(pc.MIN_LENGTH <= c.length <= pc.MAX_LENGTH for c in clips)
    assert all(c.start >= 0 for c in clips)
    assert all(c.shows for c in clips)
    by_name = {c.name: c for c in clips}
    assert by_name["podium"].still_at == 0.0
    assert by_name["freeplay"].still_at == 0.0
    assert by_name["freeplay-paused"].still_at == 1.8
    assert by_name["lineup"].still_at == 0.0
    assert by_name["countdown"].still_at == 2.5


@pytest.mark.parametrize(
    "bad_entry, reason",
    [
        (_valid_entry(source="sub/recording.mp4"), "bare file name"),
        (_valid_entry(source=r"sub\recording.mp4"), "bare file name"),
        (_valid_entry(source=".."), "bare file name"),
        (_valid_entry(source="C:recording.mp4"), "bare file name"),
        (_valid_entry(source="recording.mp4."), "bare file name"),
        (_valid_entry(source="recording.mp4 "), "bare file name"),
        (_valid_entry(source="rec\x00.mp4"), "bare file name"),
        (_valid_entry(source="NUL.mp4"), "reserved Windows"),
        (_valid_entry(source="com1.mp4"), "reserved Windows"),
        (_valid_entry(source=""), "non-empty"),
        (_valid_entry(name="Upper"), "lowercase"),
        (_valid_entry(name="bad_name"), "lowercase"),
        (_valid_entry(name="bad name"), "lowercase"),
        (_valid_entry(name="bad.name"), "lowercase"),
        (_valid_entry(name="a/b"), "lowercase"),
        (_valid_entry(name=r"a\b"), "lowercase"),
        (_valid_entry(name="C:podium"), "lowercase"),
        (_valid_entry(name="-podium"), "lowercase"),
        (_valid_entry(name="con"), "reserved Windows"),
        (_valid_entry(name="com1"), "reserved Windows"),
        (_valid_entry(name="lpt9"), "reserved Windows"),
        (_valid_entry(name=""), "lowercase"),
        (_valid_entry(length=1.9), "between 2.0 and 4.0"),
        (_valid_entry(length=4.1), "between 2.0 and 4.0"),
        (_valid_entry(length=True), "between 2.0 and 4.0"),
        (_valid_entry(start=-0.1), "non-negative"),
        (_valid_entry(start=False), "non-negative"),
        (_valid_entry(still_at=-0.1), "still_at .* must be"),
        (_valid_entry(still_at=False), "still_at .* must be"),
        (_valid_entry(still_at="1.0"), "still_at .* must be"),
        (_valid_entry(length=2.5, still_at=2.5), "still_at .* must be"),
        (_valid_entry(covers="0,0,10,10"), "covers must be"),
        (_valid_entry(covers=[1, 2, 3, 4]), "four integers"),
        (_valid_entry(covers=[[1, 2, 3]]), "four integers"),
        (_valid_entry(covers=[[1.5, 2, 10, 10]]), "four integers"),
        (_valid_entry(covers=[[True, 2, 10, 10]]), "four integers"),
        (_valid_entry(covers=[[-1, 2, 10, 10]]), "out of bounds"),
        (_valid_entry(covers=[[0, -1, 10, 10]]), "out of bounds"),
        (_valid_entry(covers=[[0, 0, 0, 10]]), "out of bounds"),
        (_valid_entry(covers=[[0, 0, 10, 0]]), "out of bounds"),
        (_valid_entry(covers=[[1910, 0, 11, 10]]), "out of bounds"),
        (_valid_entry(covers=[[0, 1071, 10, 10]]), "out of bounds"),
        (_valid_entry(covers=[{"kind": "smudge", "box": [0, 0, 10, 10]}]), "kind 'smudge' must be one of"),
        (_valid_entry(covers=[{"kind": "blur", "box": [0, 0, 10, 10], "fill": "#000000"}]), "unknown key"),
        (_valid_entry(covers=[{"kind": "plate", "box": [0, 0, 10, 10]}]), "missing key"),
        (_valid_entry(covers=[{"kind": "plate", "box": [0, 0, 10, 10], "fill": "red"}]), "colour #rrggbb"),
        (
            _valid_entry(covers=[{"kind": "plate", "box": [0, 0, 10, 10], "fill": ["#112233", "#445566"]}]),
            "colour #rrggbb",
        ),
        (_valid_entry(covers=[{"kind": "plate", "box": [1900, 0, 30, 10], "fill": "#000000"}]), "out of bounds"),
        (_valid_entry(covers=[{"kind": "name", "box": [0, 0, 100, 20]}]), "missing key"),
        (_valid_entry(covers=[{**_NAME_COVER, "name": "someone"}]), "made-up names"),
        (_valid_entry(covers=[{**_NAME_COVER, "name": "KESTREL"}]), "made-up names"),
        (_valid_entry(covers=[{**_NAME_COVER, "shape": "star"}]), "shape 'star'"),
        (_valid_entry(covers=[{**_NAME_COVER, "font": "comic"}]), "font 'comic'"),
        (_valid_entry(covers=[{**_NAME_COVER, "size": 21}]), "size 21"),
        (_valid_entry(covers=[{**_NAME_COVER, "color": "#fff"}]), "colour #rrggbb"),
        (_valid_entry(covers=[{**_NAME_COVER, "border": "#12345g"}]), "colour #rrggbb"),
        (_valid_entry(covers=[{**_NAME_COVER, "fill": ["#000000"]}]), "pair"),
        (_valid_entry(covers=[{**_NAME_COVER, "align": "right"}]), "align 'right'"),
        (_valid_entry(covers=[{**_NAME_COVER, "upper": 1}]), "upper must be"),
        (_valid_entry(covers=[{**_NAME_COVER, "pad": 100}]), "pad 100"),
        (_valid_entry(covers=[{**_NAME_COVER, "shape": "pill", "fade": 10}]), "fade 10"),
        (_valid_entry(covers=[{**_NAME_COVER, "from": -1}]), "from -1"),
        (_valid_entry(covers=[{**_NAME_COVER, "label": "x"}]), "unknown key"),
        (_valid_entry(covers=[{**_NAME_COVER, "track": [[0, 0, 0]]}]), "at least two"),
        (_valid_entry(covers=[{**_NAME_COVER, "track": [[0, 0, 0], [0, 5, 0]]}]), "times must rise"),
        (_valid_entry(covers=[{**_NAME_COVER, "track": [[0, 0, 0], [1, 0.5, 0]]}]), "whole pixel"),
        (_valid_entry(covers=[{**_NAME_COVER, "track": [[0, 0, 0], [1, 1830, 0]]}]), "moved box .* out of bounds"),
        ({**_valid_entry(), "extra": 1}, "unknown key"),
        ({k: v for k, v in _valid_entry().items() if k != "shows"}, "missing key"),
        (_valid_entry(shows="   "), "non-empty"),
        (_valid_entry(crop=[0, 0, 1920]), "four integers"),
        (_valid_entry(crop=[368, 0, 1552, 990]), "multiples of 16"),
        (_valid_entry(crop=[368, 0, 1568, 992]), "out of bounds"),
    ],
)
def test_loader_refuses_bad_entries(tmp_path: Path, bad_entry: dict, reason: str):
    spec_path = tmp_path / "clips.json"
    spec_path.write_text(json.dumps([bad_entry]), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        pc.load_clips(spec_path)


def test_loader_refuses_duplicate_names_and_malformed_files(tmp_path: Path):
    dup = tmp_path / "dup.json"
    dup.write_text(json.dumps([_valid_entry(name="podium"), _valid_entry(name="podium")]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate name"):
        pc.load_clips(dup)

    obj = tmp_path / "obj.json"
    obj.write_text(json.dumps({"clips": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON array"):
        pc.load_clips(obj)

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON"):
        pc.load_clips(broken)

    with pytest.raises(ValueError, match="cannot read"):
        pc.load_clips(tmp_path / "missing.json")


# ------------------------------------------------------------------------------------------------ argument builder


def _option(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


# A browser plays each clip: H.264 in yuv420p, with the index at the front so playback starts before the whole file
# arrives. The cut and the recover write their own encoder options; the slow real-ffmpeg tests do not read the codec.
BROWSER_ENCODING = {"-c:v": "libx264", "-pix_fmt": "yuv420p", "-movflags": "+faststart"}


def _encoding(args: list[str]) -> dict[str, str]:
    return {flag: _option(args, flag) for flag in BROWSER_ENCODING}


def _drops_audio(args: list[str]) -> bool:
    """True when the ffmpeg command writes no audio stream: -an, or every -map picks a video stream."""
    maps = [args[i + 1] for i, arg in enumerate(args) if arg == "-map"]
    return "-an" in args or bool(maps) and all(re.fullmatch(r"\d+:v(?::\d+)?", m) for m in maps)


def test_clip_command_is_deterministic_and_cuts_the_listed_span_without_audio(tmp_path: Path):
    """The cut reads the listed recording from `start` for `length` seconds and writes <name>.mp4 in the previews
    folder, with the same command on each run. The clip keeps no audio track and no metadata: the page plays it
    muted."""
    clip = pc.ClipSpec(
        name="freeplay-paused",
        source="match.mp4",
        start=57.6,
        length=2.0,
        shows="Free Play with the game's pause menu up",
    )
    args = pc.clip_ffmpeg_args(clip, tmp_path, pc.PREVIEWS_DIR)
    assert args == pc.clip_ffmpeg_args(clip, tmp_path, pc.PREVIEWS_DIR)

    assert _drops_audio(args), args
    assert _option(args, "-map_metadata") == "-1"
    assert _encoding(args) == BROWSER_ENCODING
    assert Path(_option(args, "-i")) == (tmp_path / "match.mp4").resolve()
    assert (_option(args, "-ss"), _option(args, "-t")) == ("57.6", "2")
    assert Path(args[-1]) == (pc.PREVIEWS_DIR / "freeplay-paused.mp4").resolve()


@pytest.mark.parametrize("still_at, seek", [(0.0, None), (2.5, "2.5")])
def test_still_command_takes_one_frame_of_the_cut_clip_at_still_at(still_at: float, seek: str | None):
    """The still is one frame of the cut clip at still_at seconds (the first frame at 0), saved beside the clip as
    <name>.jpg with no metadata."""
    clip = pc.ClipSpec(
        name="countdown", source="match.mp4", start=936.3, length=3.0, shows="Countdown", still_at=still_at
    )
    args = pc.still_ffmpeg_args(clip, pc.PREVIEWS_DIR)
    assert Path(_option(args, "-i")) == (pc.PREVIEWS_DIR / "countdown.mp4").resolve()
    assert Path(args[-1]) == (pc.PREVIEWS_DIR / "countdown.jpg").resolve()
    assert _option(args, "-frames:v") == "1"
    assert _option(args, "-map_metadata") == "-1"
    assert (_option(args, "-ss") if "-ss" in args else None) == seek


def test_still_command_refuses_a_still_at_outside_the_clip():
    """still_ffmpeg_args checks still_at itself, also for a clip that did not come through the loader."""
    for still_at in (-0.5, 3.0):
        clip = pc.ClipSpec(name="countdown", source="match.mp4", start=0.0, length=3.0, shows="x", still_at=still_at)
        with pytest.raises(ValueError, match="still_at"):
            pc.still_ffmpeg_args(clip, pc.PREVIEWS_DIR)


@pytest.mark.parametrize(
    "bad_name",
    ["a/b", r"a\b", "..", "../escape", "/tmp/x", r"C:\tmp\x", "C:podium", "podium.", "podium ", "con", "nul", "lpt1"],
)
def test_write_helpers_refuse_unsafe_names_even_when_loader_bypassed(tmp_path: Path, bad_name: str):
    bad_clip = pc.ClipSpec(name=bad_name, source="rec.mp4", start=1.0, length=2.5, shows="Shows")
    with pytest.raises(ValueError):
        pc.clip_ffmpeg_args(bad_clip, tmp_path / "src", tmp_path / "out")
    with pytest.raises(ValueError):
        pc.still_ffmpeg_args(bad_clip, tmp_path / "out")
    with pytest.raises(ValueError):
        pc.recover_ffmpeg_args(bad_clip, tmp_path / "out")
    with pytest.raises(ValueError):
        pc.cut_previews([bad_clip], tmp_path / "src", tmp_path / "out", ffmpeg="fake-ffmpeg")
    with pytest.raises(ValueError):
        pc.recover_previews([bad_clip], tmp_path / "out", ffmpeg="fake-ffmpeg")


@pytest.mark.parametrize(
    "bad_child",
    [
        "../x.mp4",
        "a/b.mp4",
        r"a\b.mp4",
        "C:x.mp4",
        "podium.mp4:ads",
        "podium.mp4.",
        "podium.mp4 ",
        "con.mp4",
        "aux.jpg",
    ],
)
def test_safe_child_refuses_escape_ads_trailing_and_reserved_names(tmp_path: Path, bad_child: str):
    with pytest.raises(ValueError):
        pc._safe_child(tmp_path, bad_child)


# ------------------------------------------------------------------------------------------------ mp4 audio check


def _box64(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4sQ", 1, box_type, 16 + len(payload)) + payload


def test_mp4_has_audio_reads_soun_handler_and_ignores_sample_data():
    assert pc.mp4_has_audio(VIDEO_ONLY_MP4) is False
    assert pc.mp4_has_audio(VIDEO_AND_AUDIO_MP4) is True
    assert pc.mp4_has_audio(_make_mp4(b"soun", b"vide")) is True

    # Bytes "soun" and even a fake hdlr box inside mdat sample data must never fool the parser
    fake_hdlr = _box(b"hdlr", b"\x00" * 8 + b"soun" + b"\x00" * 13)
    fake_moov = _box(b"moov", _box(b"trak", _box(b"mdia", fake_hdlr)))
    mdat_with_soun = _box(b"mdat", b"rawsounbytes" + fake_hdlr + fake_moov)
    assert pc.mp4_has_audio(VIDEO_ONLY_MP4 + mdat_with_soun) is False

    # 64-bit extended size box (size == 1) with an audio track is detected
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    hdlr_soun = _box(b"hdlr", b"\x00" * 8 + b"soun" + b"\x00" * 13)
    moov64 = _box64(b"moov", _box(b"trak", _box(b"mdia", hdlr_soun)))
    assert pc.mp4_has_audio(ftyp + moov64) is True


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"",
        b"not an mp4 file at all",
        b"\x00\x00\x00\x02moov",  # size < header
        VIDEO_ONLY_MP4[:-3],  # truncated box
        VIDEO_ONLY_MP4 + b"\x00\x01\x02",  # trailing unparsed bytes
        struct.pack(">I4s", 1, b"moov") + b"\x00\x00",  # truncated 64-bit header
        _box(b"ftyp", b"isom\x00\x00\x02\x00isom"),  # missing moov
        _box(b"moov", _box(b"trak", _box(b"mdia", _box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 13)))),  # no ftyp
        _box(b"ftyp", b"isom\x00\x00\x02\x00isom") + _box(b"moov", b""),  # moov with no trak
        _box(b"ftyp", b"isom\x00\x00\x02\x00isom") + _box(b"moov", _box(b"trak", b"")),  # trak without mdia
        _box(b"ftyp", b"isom\x00\x00\x02\x00isom") + _box(b"moov", _box(b"trak", _box(b"mdia", b""))),  # no hdlr
        _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
        + _box(b"moov", _box(b"trak", _box(b"mdia", _box(b"hdlr", b"\x00" * 6)))),  # truncated hdlr
    ],
)
def test_mp4_has_audio_fails_closed_on_unparseable_bytes(bad_bytes: bytes):
    with pytest.raises(ValueError):
        pc.mp4_has_audio(bad_bytes)


# ------------------------------------------------------------------------------------------------ --check


def _populate(folder: Path, clips: list[pc.ClipSpec], *, mp4: bytes = VIDEO_ONLY_MP4, jpg: bytes = TINY_JPG) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for clip in clips:
        (folder / f"{clip.name}.mp4").write_bytes(mp4)
        (folder / f"{clip.name}.jpg").write_bytes(jpg)


def test_check_previews_clean_and_each_fault_class(tmp_path: Path):
    clips = [
        pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium"),
        pc.ClipSpec("lineup", "rec.mp4", 20.0, 2.8, "Lineup"),
    ]
    previews = tmp_path / "previews"
    _populate(previews, clips)
    assert pc.check_previews(clips, previews) == []

    # Missing clip
    (previews / "podium.mp4").unlink()
    faults = pc.check_previews(clips, previews)
    assert any("podium.mp4: missing" in f for f in faults), faults
    (previews / "podium.mp4").write_bytes(VIDEO_ONLY_MP4)

    # Missing still
    (previews / "lineup.jpg").unlink()
    faults = pc.check_previews(clips, previews)
    assert any("lineup.jpg: missing" in f for f in faults), faults
    (previews / "lineup.jpg").write_bytes(TINY_JPG)

    # Extra unlisted file
    (previews / "stray.mp4").write_bytes(VIDEO_ONLY_MP4)
    faults = pc.check_previews(clips, previews)
    assert any("stray.mp4: not in preview_clips.json" in f for f in faults), faults
    (previews / "stray.mp4").unlink()

    # Clip with an audio track
    (previews / "podium.mp4").write_bytes(VIDEO_AND_AUDIO_MP4)
    faults = pc.check_previews(clips, previews)
    assert any("podium.mp4: contains an audio track" in f for f in faults), faults
    (previews / "podium.mp4").write_bytes(VIDEO_ONLY_MP4)

    # Unparseable MP4 fails closed as a fault
    (previews / "podium.mp4").write_bytes(b"not an mp4 file")
    faults = pc.check_previews(clips, previews)
    assert any("podium.mp4: unparseable MP4" in f for f in faults), faults
    (previews / "podium.mp4").write_bytes(VIDEO_ONLY_MP4)

    # Clip or still with a picture that is not 1920 x 1080
    (previews / "podium.mp4").write_bytes(_make_mp4(b"vide", size=(480, 270)))
    faults = pc.check_previews(clips, previews)
    assert "podium.mp4: picture 480x270, expected 1920x1080" in faults, faults
    (previews / "podium.mp4").write_bytes(VIDEO_ONLY_MP4)
    (previews / "lineup.jpg").write_bytes(_make_jpg(480, 270))
    faults = pc.check_previews(clips, previews)
    assert "lineup.jpg: picture 480x270, expected 1920x1080" in faults, faults
    (previews / "lineup.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    faults = pc.check_previews(clips, previews)
    assert any("lineup.jpg: picture size unreadable" in f for f in faults), faults
    (previews / "lineup.jpg").write_bytes(TINY_JPG)
    assert pc.check_previews(clips, previews) == []


def test_check_and_crop_take_only_the_listed_part_of_the_stage(tmp_path: Path):
    """The package holds only the part of the stage the Settings pictures show (the owner's "Package only the union of
    the visible regions at the existing pixel scale"): a listed crop is the size --check wants of both files, so a
    whole-stage file is a fault, and --crop refuses a clip of another size, whose place on the stage is not known,
    before it writes."""
    clips = [pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium", crop=(368, 0, 1552, 992))]
    previews = tmp_path / "previews"
    _populate(previews, clips, mp4=_make_mp4(b"vide", size=(1552, 992)), jpg=_make_jpg(1552, 992))
    assert pc.check_previews(clips, previews) == []

    _populate(previews, clips)
    assert pc.check_previews(clips, previews) == [
        "podium.mp4: picture 1920x1080, expected 1552x992",
        "podium.jpg: picture 1920x1080, expected 1552x992",
    ]

    other = _make_mp4(b"vide", size=(1280, 720))
    _populate(previews, clips, mp4=other)
    started = []
    err = io.StringIO()
    code = pc.recover_previews(
        clips, previews, ffmpeg="fake-ffmpeg", runner=lambda cmd, **_kw: started.append(cmd), err_stream=err,
        crop_only=True,
    )
    assert (code, started) == (pc.EXIT_REFUSED, [])
    assert "podium.mp4: picture 1280x720" in err.getvalue()
    assert (previews / "podium.mp4").read_bytes() == other


@pytest.mark.parametrize("remake", [pc.recover_previews, pc.cut_stills])
def test_recover_and_stills_replace_no_file_when_one_clip_still_holds_the_whole_stage(tmp_path: Path, remake):
    """Bug: with a whole-stage Free Play clip, which has a crop and no cover, --recover and --stills replaced the
    other files first and reported its size after. Both now name the clip and write nothing; once it holds its crop
    they run, and the clip with no cover keeps its video."""
    paused = pc.ClipSpec(
        "freeplay-paused", "rec.mp4", 20.0, 2.0, "Paused", covers=((896, 236, 84, 24),), crop=(448, 112, 1472, 864)
    )
    clips = [paused, dataclasses.replace(paused, name="freeplay", covers=())]
    cropped, whole = _make_mp4(b"vide", size=(1472, 864)), _make_mp4(b"vide", size=(1920, 1080))
    remade = _make_mp4(b"vide", size=(1472, 864), pad=8)
    previews = tmp_path / "previews"
    _populate(previews, clips, mp4=cropped)
    (previews / "freeplay.mp4").write_bytes(whole)

    def files() -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in previews.iterdir()}

    def runner(cmd, **_kw):
        dest = Path(cmd[-1])
        dest.write_bytes(remade if dest.suffix == ".mp4" else _make_jpg(1472, 864))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    before = files()
    err = io.StringIO()
    assert remake(clips, previews, ffmpeg="fake-ffmpeg", runner=runner, err_stream=err) == pc.EXIT_REFUSED
    assert "freeplay.mp4: holds the whole stage" in err.getvalue()
    assert files() == before

    (previews / "freeplay.mp4").write_bytes(cropped)
    out = io.StringIO()
    assert remake(clips, previews, ffmpeg="fake-ffmpeg", runner=runner, out_stream=out) == pc.EXIT_OK, out.getvalue()
    assert (previews / "freeplay.mp4").read_bytes() == cropped


def test_cli_check_exit_codes_and_one_line_per_fault(tmp_path: Path):
    list_path = tmp_path / "clips.json"
    list_path.write_text(json.dumps([_valid_entry(name="podium")]), encoding="utf-8")
    previews = tmp_path / "previews"
    previews.mkdir()

    out, err = io.StringIO(), io.StringIO()
    code = pc.main(["--check", "--list", str(list_path)], out_stream=out, err_stream=err, previews_dir=previews)
    assert code == pc.EXIT_FAULTS
    lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 2
    assert any("podium.mp4: missing" in ln for ln in lines)
    assert any("podium.jpg: missing" in ln for ln in lines)

    (previews / "podium.mp4").write_bytes(VIDEO_ONLY_MP4)
    (previews / "podium.jpg").write_bytes(TINY_JPG)
    out, err = io.StringIO(), io.StringIO()
    code = pc.main(["--check", "--list", str(list_path)], out_stream=out, err_stream=err, previews_dir=previews)
    assert code == pc.EXIT_OK, out.getvalue()


def test_cli_refuses_out_argument_outside_previews(tmp_path: Path):
    with pytest.raises(SystemExit) as exc_info:
        pc.main(["--source", str(tmp_path), "--out", str(tmp_path / "elsewhere")])
    assert exc_info.value.code == pc.EXIT_REFUSED


def test_cli_source_file_reads_that_recording_for_every_clip(tmp_path: Path, monkeypatch):
    """The list names a neutral source; --source <file> cuts every clip from that one file under its own name."""
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    real = recordings / "My Match 2030-01-07.mp4"
    real.write_bytes(b"recording")
    list_path = tmp_path / "clips.json"
    list_path.write_text(
        json.dumps([_valid_entry(name="podium"), _valid_entry(name="lineup", start=20.0)]), encoding="utf-8"
    )
    # A wrong path fails with one line that names it; a folder without the list's name points at the file form
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(pc.shutil, "which", lambda _name: "fake-ffmpeg")
    for bad, words in ((recordings / "Typo.mp4", "file or folder does not exist"), (empty, "--source <file>")):
        err = io.StringIO()
        code = pc.main(["--source", str(bad), "--list", str(list_path)], err_stream=err, previews_dir=tmp_path / "pv")
        lines = err.getvalue().splitlines()
        assert code == pc.EXIT_REFUSED and len(lines) == 1 and str(bad) in lines[0] and words in lines[0], lines
    assert not (tmp_path / "pv").exists()

    seen: list[tuple[list, Path]] = []

    def fake_cut(clips, source_dir, previews_dir, **_kw):
        seen.append((clips, Path(source_dir)))
        return pc.EXIT_OK

    monkeypatch.setattr(pc, "cut_previews", fake_cut)
    assert pc.main(["--source", str(real), "--list", str(list_path)], previews_dir=tmp_path / "previews") == pc.EXIT_OK
    ((clips, source_dir),) = seen
    assert source_dir == recordings
    assert [(c.name, c.source) for c in clips] == [("podium", real.name), ("lineup", real.name)]
    for clip in clips:
        args = pc.clip_ffmpeg_args(clip, source_dir)
        assert args[args.index("-i") + 1] == str(real)

    # A folder still reads each list name inside it
    seen.clear()
    assert pc.main(["--source", str(recordings), "--list", str(list_path)], previews_dir=tmp_path / "p") == pc.EXIT_OK
    assert [c.source for c in seen[0][0]] == ["sample-recording.mp4", "sample-recording.mp4"]

    # One file cannot stand for a list that names two recordings
    seen.clear()
    list_path.write_text(
        json.dumps([_valid_entry(name="podium"), _valid_entry(name="lineup", source="other.mp4")]), encoding="utf-8"
    )
    err = io.StringIO()
    code = pc.main(["--source", str(real), "--list", str(list_path)], err_stream=err, previews_dir=tmp_path / "p")
    assert code == pc.EXIT_REFUSED and seen == []
    assert "2 source files" in err.getvalue()


# ------------------------------------------------------------------------------------------------ cutting / errors


def test_cut_exits_2_when_ffmpeg_or_source_missing_and_leaves_folder_untouched(tmp_path: Path, monkeypatch):
    clips = [
        pc.ClipSpec("podium", "rec-a.mp4", 10.0, 2.5, "Podium"),
        pc.ClipSpec("lineup", "rec-b.mp4", 20.0, 2.8, "Lineup"),
    ]
    source = tmp_path / "recordings"
    source.mkdir()
    previews = tmp_path / "previews"

    monkeypatch.setattr(pc.shutil, "which", lambda _name: None)
    err = io.StringIO()
    assert pc.cut_previews(clips, source, previews, err_stream=err) == pc.EXIT_REFUSED
    err_lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
    assert len(err_lines) == 1 and "ffmpeg not found" in err_lines[0]
    assert not previews.exists()

    # Existing previews folder stays intact when source files are missing; one clear line reported
    previews.mkdir()
    kept = previews / "podium.mp4"
    kept.write_bytes(b"existing-clip")
    err = io.StringIO()
    assert pc.cut_previews(clips, source, previews, ffmpeg="fake-ffmpeg", err_stream=err) == pc.EXIT_REFUSED
    err_lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
    assert len(err_lines) == 1 and "missing source" in err_lines[0]
    assert kept.read_bytes() == b"existing-clip"

    # Overlapping source and previews folder is refused before any write
    err = io.StringIO()
    assert pc.cut_previews(clips, source, source, ffmpeg="fake-ffmpeg", err_stream=err) == pc.EXIT_REFUSED
    assert "overlaps source" in err.getvalue()

    # FileNotFoundError when launching ffmpeg exits 2 and leaves existing files intact
    (source / "rec-a.mp4").write_bytes(b"a")
    (source / "rec-b.mp4").write_bytes(b"b")

    def missing_bin(_cmd, **_kw):
        raise FileNotFoundError("ffmpeg missing")

    err = io.StringIO()
    assert (
        pc.cut_previews(clips, source, previews, ffmpeg="gone-ffmpeg", runner=missing_bin, err_stream=err)
        == pc.EXIT_REFUSED
    )
    assert kept.read_bytes() == b"existing-clip"


def test_cut_failure_mid_run_leaves_existing_clips_intact_and_no_temp_files(tmp_path: Path):
    clips = [
        pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium"),
        pc.ClipSpec("lineup", "rec.mp4", 20.0, 2.8, "Lineup"),
    ]
    source = tmp_path / "recordings"
    source.mkdir()
    (source / "rec.mp4").write_bytes(b"recording")

    previews = tmp_path / "previews"
    previews.mkdir()
    (previews / "podium.mp4").write_bytes(b"old-podium-mp4")
    (previews / "podium.jpg").write_bytes(b"old-podium-jpg")

    calls = 0

    def failing_runner(cmd, **kw):
        nonlocal calls
        calls += 1
        assert isinstance(cmd, list)
        assert not kw.get("shell", False)
        if calls <= 2:
            dest = Path(cmd[-1])
            dest.write_bytes(VIDEO_ONLY_MP4 if dest.suffix == ".mp4" else TINY_JPG)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        # Partial write on failing third call must be cleaned up
        Path(cmd[-1]).write_bytes(b"half-written")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="encode failed")

    err = io.StringIO()
    code = pc.cut_previews(clips, source, previews, ffmpeg="fake-ffmpeg", runner=failing_runner, err_stream=err)
    assert code == pc.EXIT_FAULTS
    assert (previews / "podium.mp4").read_bytes() == b"old-podium-mp4"
    assert (previews / "podium.jpg").read_bytes() == b"old-podium-jpg"
    assert sorted(p.name for p in previews.iterdir()) == ["podium.jpg", "podium.mp4"]


def test_cut_removes_only_stale_clip_files_and_spares_non_clip_entries_and_source(tmp_path: Path):
    clips = [pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium")]
    source = tmp_path / "recordings"
    source.mkdir()
    source_file = source / "rec.mp4"
    source_file.write_bytes(b"original-recording")
    unrelated = source / "other.mp4"
    unrelated.write_bytes(b"other-recording")

    previews = tmp_path / "previews"
    previews.mkdir()
    stale_mp4 = previews / "old-clip.mp4"
    stale_jpg = previews / "old-clip.jpg"
    stale_mp4.write_bytes(VIDEO_ONLY_MP4)
    stale_jpg.write_bytes(TINY_JPG)

    # Non-clip files and folders inside previews must never be deleted by stale cleanup
    spared_files = [
        previews / "README.md",
        previews / "notes.txt",
        previews / ".gitkeep",
        previews / "frame.png",
        previews / "Upper.mp4",
        previews / ".tmp-other.mp4",
    ]
    for path in spared_files:
        path.write_bytes(b"keep-me")
    spared_dir = previews / "subdir"
    spared_dir.mkdir()
    (spared_dir / "nested.mp4").write_bytes(b"nested")

    seen_cmds: list[tuple[list[str], dict]] = []

    def fake_runner(cmd, **kw):
        seen_cmds.append((cmd, kw))
        dest = Path(cmd[-1])
        dest.write_bytes(VIDEO_ONLY_MP4 if dest.suffix == ".mp4" else TINY_JPG)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out, err = io.StringIO(), io.StringIO()
    code = pc.cut_previews(
        clips, source, previews, ffmpeg="fake-ffmpeg", runner=fake_runner, out_stream=out, err_stream=err
    )
    # Non-clip files survive cleanup (and check_previews reports them as unlisted)
    assert code == pc.EXIT_FAULTS
    assert not stale_mp4.exists()
    assert not stale_jpg.exists()
    assert (previews / "podium.mp4").is_file()
    assert (previews / "podium.jpg").is_file()
    for path in spared_files:
        assert path.read_bytes() == b"keep-me", path.name
    assert (spared_dir / "nested.mp4").read_bytes() == b"nested"
    assert source_file.read_bytes() == b"original-recording"
    assert unrelated.read_bytes() == b"other-recording"
    assert seen_cmds and all(isinstance(cmd, list) and not kw.get("shell", False) for cmd, kw in seen_cmds)

    # Once only clip files remain, a clean cut removes stale clip files and exits 0
    for path in spared_files:
        path.unlink()
    (spared_dir / "nested.mp4").unlink()
    spared_dir.rmdir()
    (previews / "removed-clip.mp4").write_bytes(VIDEO_ONLY_MP4)
    out, err = io.StringIO(), io.StringIO()
    code = pc.cut_previews(
        clips, source, previews, ffmpeg="fake-ffmpeg", runner=fake_runner, out_stream=out, err_stream=err
    )
    assert code == pc.EXIT_OK, err.getvalue() + out.getvalue()
    assert not (previews / "removed-clip.mp4").exists()


def test_cut_stills_rewrites_only_jpegs_from_existing_mp4s_and_handles_errors(tmp_path: Path, monkeypatch):
    clips = [
        pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium", still_at=0.0),
        pc.ClipSpec("countdown", "rec.mp4", 20.0, 3.0, "Countdown", still_at=2.5),
    ]
    previews = tmp_path / "previews"

    # Missing previews folder exits 2
    err = io.StringIO()
    assert pc.cut_stills(clips, previews, ffmpeg="fake-ffmpeg", err_stream=err) == pc.EXIT_REFUSED
    assert "does not exist" in err.getvalue()

    previews.mkdir()
    (previews / "podium.mp4").write_bytes(VIDEO_ONLY_MP4)
    (previews / "podium.jpg").write_bytes(b"old-podium-jpg")

    # Missing ffmpeg exits 2 without modifying existing files
    monkeypatch.setattr(pc.shutil, "which", lambda _name: None)
    err = io.StringIO()
    assert pc.cut_stills(clips, previews, err_stream=err) == pc.EXIT_REFUSED
    assert "ffmpeg not found" in err.getvalue()
    assert (previews / "podium.jpg").read_bytes() == b"old-podium-jpg"

    # Missing mp4 clip exits 2 without modifying existing files
    err = io.StringIO()
    assert pc.cut_stills(clips, previews, ffmpeg="fake-ffmpeg", err_stream=err) == pc.EXIT_REFUSED
    assert "countdown.mp4" in err.getvalue()
    assert (previews / "podium.jpg").read_bytes() == b"old-podium-jpg"

    # Populate second mp4; failure mid-run leaves existing stills intact and removes temps
    (previews / "countdown.mp4").write_bytes(VIDEO_ONLY_MP4)
    (previews / "countdown.jpg").write_bytes(b"old-countdown-jpg")

    calls = 0

    def failing_runner(cmd, **_kw):
        nonlocal calls
        calls += 1
        dest = Path(cmd[-1])
        if calls == 1:
            dest.write_bytes(TINY_JPG)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        dest.write_bytes(b"partial")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="still failed")

    err = io.StringIO()
    assert (
        pc.cut_stills(clips, previews, ffmpeg="fake-ffmpeg", runner=failing_runner, err_stream=err) == pc.EXIT_FAULTS
    )
    assert (previews / "podium.jpg").read_bytes() == b"old-podium-jpg"
    assert (previews / "countdown.jpg").read_bytes() == b"old-countdown-jpg"
    assert sorted(p.name for p in previews.iterdir()) == [
        "countdown.jpg",
        "countdown.mp4",
        "podium.jpg",
        "podium.mp4",
    ]

    # Clean run writes new jpegs, never touches mp4s, and passes -ss only for still_at > 0
    seen_cmds: list[list[str]] = []

    def ok_runner(cmd, **_kw):
        seen_cmds.append(cmd)
        Path(cmd[-1]).write_bytes(TINY_JPG)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out, err = io.StringIO(), io.StringIO()
    code = pc.cut_stills(
        clips, previews, ffmpeg="fake-ffmpeg", runner=ok_runner, out_stream=out, err_stream=err
    )
    assert code == pc.EXIT_OK, err.getvalue() + out.getvalue()
    assert len(seen_cmds) == 2
    assert "-ss" not in seen_cmds[0]
    assert seen_cmds[1][seen_cmds[1].index("-ss") + 1] == "2.5"
    assert (previews / "podium.mp4").read_bytes() == VIDEO_ONLY_MP4
    assert (previews / "countdown.mp4").read_bytes() == VIDEO_ONLY_MP4
    assert (previews / "podium.jpg").read_bytes() == TINY_JPG
    assert (previews / "countdown.jpg").read_bytes() == TINY_JPG

    # CLI refuses combining --stills with --check or --source
    list_path = tmp_path / "clips.json"
    list_path.write_text(json.dumps([_valid_entry(name="podium")]), encoding="utf-8")
    for bad_argv in (
        ["--stills", "--check", "--list", str(list_path)],
        ["--stills", "--source", str(tmp_path), "--list", str(list_path)],
    ):
        err = io.StringIO()
        assert pc.main(bad_argv, err_stream=err, previews_dir=previews) == pc.EXIT_REFUSED


def test_checked_in_list_covers_every_clip_with_player_names():
    clips = pc.load_clips(pc.DEFAULT_LIST)
    by_name = {c.name: c for c in clips}
    covered = {"podium", "freeplay-paused", "lineup", "countdown"}
    for name in covered:
        assert by_name[name].covers, f"{name} must declare cover rectangles"
    assert by_name["freeplay"].covers == ()


def test_the_podium_clip_starts_after_the_name_list_and_has_no_blur_over_the_top_right_quarter():
    """The podium clip starts at 879.8 s of its recording or later, after the game's list of player names in the top
    right has gone, so no blur box sits there: that corner is the "Journal reminders" picture. An earlier start with
    no blur would show the real names."""
    (podium,) = [c for c in pc.load_clips(pc.DEFAULT_LIST) if c.name == "podium"]
    assert podium.start >= 879.8, podium.start
    top_right = [c.box for c in podium.covers if c.kind == "blur" and c.box[0] + c.box[2] > pc.WIDTH // 2
                 and c.box[1] < pc.HEIGHT // 2]
    assert top_right == [], top_right


def _split_unquoted(text: str, sep: str) -> list[str]:
    """Split ffmpeg filter text at `sep` outside its single-quoted values."""
    parts, part, quoted = [], [], False
    for ch in text:
        quoted ^= ch == "'"
        if ch == sep and not quoted:
            parts.append("".join(part))
            part = []
        else:
            part.append(ch)
    parts.append("".join(part))
    return parts


def _filter_graph(vf: str) -> list[tuple[str, dict[str, str]]]:
    """Each filter of an ffmpeg filter graph in order: its name and its options, a positional one keyed by its place."""
    graph = []
    for chain in _split_unquoted(vf, ";"):
        for item in _split_unquoted(chain, ","):
            name, _, args = re.sub(r"^(?:\[\w+\])+|(?:\[\w+\])+$", "", item).partition("=")
            options = {}
            for place, option in enumerate(_split_unquoted(args, ":") if args else []):
                key, eq, value = option.partition("=")
                options[key if eq else str(place)] = value.strip("'") if eq else option
            graph.append((name, options))
    return graph


_FF_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_FF_FUNCTIONS = {
    "if_": lambda cond, yes, no: yes if cond else no,
    "lt": lambda a, b: float(a < b),
    "gt": lambda a, b: float(a > b),
    "gte": lambda a, b: float(a >= b),
    "clip": lambda value, low, high: min(max(value, low), high),
    "hypot": math.hypot,
    "max": max,
    "min": min,
    "abs": abs,
}


def _ff_value(expr: str, **names: float) -> float:
    """The value of an ffmpeg expression for the given names (t, X, Y, w, text_w). The expressions the covers use are
    Python syntax once if() is renamed, so ast reads them; only the operators and functions above are known."""

    def value(node: ast.AST) -> float:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return names[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -value(node.operand)
        if isinstance(node, ast.BinOp):
            return _FF_OPERATORS[type(node.op)](value(node.left), value(node.right))
        if isinstance(node, ast.Call):
            return _FF_FUNCTIONS[node.func.id](*map(value, node.args))
        raise ValueError(f"unknown ffmpeg expression part: {ast.unparse(node)}")

    return value(ast.parse(re.sub(r"\bif\(", "if_(", expr), mode="eval").body)


def test_cut_and_recover_draw_the_same_covers_and_the_still_draws_none(tmp_path: Path):
    """--recover draws a clip's covers again on the cut clip: the same filters as the cut, each blur cropped to its own
    box, over the whole clip in the browser encoding, with no audio and no metadata. The still comes from the covered
    clip, so it draws no cover. test_recover_with_real_ffmpeg_blurs_covered_region_and_strips_metadata shows the blur
    on the pixels."""
    covers = ((24, 236, 84, 24), (4, 4, 24, 10))
    clip = pc.ClipSpec(
        name="freeplay-paused",
        source="match.mp4",
        start=57.6,
        length=2.0,
        shows="Free Play with the game's pause menu up",
        still_at=1.8,
        covers=covers,
    )
    bare = dataclasses.replace(clip, covers=())
    rec_args = pc.recover_ffmpeg_args(clip, pc.PREVIEWS_DIR)
    assert rec_args == pc.recover_ffmpeg_args(clip, pc.PREVIEWS_DIR)

    covered_vf = _option(pc.clip_ffmpeg_args(clip, tmp_path, pc.PREVIEWS_DIR), "-vf")
    assert _option(rec_args, "-vf") == covered_vf
    assert covered_vf != _option(pc.clip_ffmpeg_args(bare, tmp_path, pc.PREVIEWS_DIR), "-vf")
    crops = [options for name, options in _filter_graph(covered_vf) if name == "crop"]
    assert [tuple(int(crop[k]) for k in "2301") for crop in crops] == list(covers)

    assert Path(_option(rec_args, "-i")) == (pc.PREVIEWS_DIR / "freeplay-paused.mp4").resolve()
    assert "-ss" not in rec_args
    assert _drops_audio(rec_args), rec_args
    assert _option(rec_args, "-map_metadata") == "-1"
    assert _encoding(rec_args) == BROWSER_ENCODING

    assert pc.still_ffmpeg_args(clip, pc.PREVIEWS_DIR) == pc.still_ffmpeg_args(bare, pc.PREVIEWS_DIR)


def _vf_for(tmp_path: Path, *covers) -> str:
    clip = pc.ClipSpec("podium", "match.mp4", 1.0, 2.5, "Podium", covers=tuple(covers))
    args = pc.clip_ffmpeg_args(clip, tmp_path, pc.PREVIEWS_DIR)
    return args[args.index("-vf") + 1]


def _name_filters(tmp_path: Path, **changes) -> dict[str, dict[str, str]]:
    """The filters of one name cover (_NAME_COVER with `changes`), by filter name."""
    return dict(_filter_graph(_vf_for(tmp_path, {**_NAME_COVER, **changes})))


def _plate_rgb(geq: dict[str, str], x: int, y: int) -> tuple[int, ...]:
    return tuple(round(_ff_value(geq[channel], X=x, Y=y)) for channel in "rgb")


def _plate_alpha(geq: dict[str, str], x: int, y: int) -> float:
    return _ff_value(geq["a"], X=x, Y=y)


def _font_file(filters: dict[str, dict[str, str]]) -> Path:
    return Path(filters["drawtext"]["fontfile"].replace("\\:", ":"))


def test_covers_reach_the_edges_of_the_full_size_picture(tmp_path: Path):
    """A cover may touch the right and bottom edges or fill the whole 1920 x 1080 picture. Each blur radius stays
    under half the box's smaller side: ffmpeg's boxblur refuses a larger one."""
    entry = _valid_entry(covers=[[1900, 1060, 20, 20], [0, 0, 1920, 1080]])
    spec_path = tmp_path / "clips.json"
    spec_path.write_text(json.dumps([entry]), encoding="utf-8")
    (clip,) = pc.load_clips(spec_path)
    assert [c.box for c in clip.covers] == [(1900, 1060, 20, 20), (0, 0, 1920, 1080)]

    graph = _filter_graph(_vf_for(tmp_path, *clip.covers))
    sides = [min(int(options["0"]), int(options["1"])) for name, options in graph if name == "crop"]
    radii = [int(options["lr"]) for name, options in graph if name == "boxblur"]
    assert sides == [20, 1080]
    assert all(0 < 2 * radius < side for radius, side in zip(radii, sides, strict=True)), radii


def test_picture_size_readers_take_the_size_from_the_file_headers():
    assert pc.mp4_picture_size(_make_mp4(b"soun", b"vide", size=(1280, 720))) == (1280, 720)
    # Version 1 tkhd (64-bit timestamps: 88 bytes before width/height) and optional trailing bytes
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    hdlr_vide = _box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 13)
    tkhd_v1 = _box(b"tkhd", b"\x01" + b"\x00" * 87 + struct.pack(">II", 1920 << 16, 1080 << 16))
    mp4_v1 = ftyp + _box(b"moov", _box(b"trak", tkhd_v1 + _box(b"mdia", hdlr_vide)))
    assert pc.mp4_picture_size(mp4_v1) == (1920, 1080)

    assert pc.jpeg_picture_size(_make_jpg(640, 360)) == (640, 360)

    trunc_v1 = _box(b"tkhd", b"\x01" + b"\x00" * 83)
    mp4_trunc_v1 = ftyp + _box(b"moov", _box(b"trak", trunc_v1 + _box(b"mdia", hdlr_vide)))
    trunc_hdlr = _box(b"hdlr", b"\x00" * 8)
    mp4_trunc_hdlr = ftyp + _box(b"moov", _box(b"trak", _tkhd(1920, 1080) + _box(b"mdia", trunc_hdlr)))
    for bad in (_make_mp4(b"soun"), _box(b"ftyp", b"isom"), mp4_trunc_v1, mp4_trunc_hdlr):
        with pytest.raises(ValueError):
            pc.mp4_picture_size(bad)

    sof_after_eoi = b"\xff\xd8\xff\xd9" + _make_jpg(1920, 1080)[2:]
    bad_seg_len = b"\xff\xd8\xff\xe0\x00\x01\xff\xc0" + struct.pack(">HBHHB", 11, 8, 1080, 1920, 1) + b"\x01\x11\x00"
    for bad in (b"", b"GIF89a", b"\xff\xd8\xff\xd9", sof_after_eoi, bad_seg_len):
        with pytest.raises(ValueError):
            pc.jpeg_picture_size(bad)


def test_plate_cover_paints_a_flat_box_in_its_colour(tmp_path: Path):
    """A plate cover paints its box in one flat colour."""
    graph = _filter_graph(_vf_for(tmp_path, {"kind": "plate", "box": [40, 50, 300, 60], "fill": "#2A3B4C"}))
    boxes = [options for name, options in graph if name == "drawbox"]
    assert boxes == [{"x": "40", "y": "50", "w": "300", "h": "60", "color": "0x2a3b4c", "t": "fill"}]


def test_name_cover_draws_a_made_up_name_on_a_plate_with_a_windows_font(tmp_path: Path):
    """A name cover paints a game-style plate over a real name, at the cover's box, and writes the made-up name on it
    in a font that ships with Windows. The plate's middle takes the fill (top to bottom for a pair), its edge the
    border; a tag and a pill cut their ends; a fade clears the right end. The name is upper case with `upper`, and
    sits at `pad` from the left or in the centre."""
    tag = _name_filters(
        tmp_path,
        box=[909, 470, 104, 19],
        name="Okapi Rush",
        shape="tag",
        fill="#f2802a",
        border="#fff4e8",
        font="narrow-bold",
        color="#ffffff",
        upper=True,
        align="left",
        pad=12,
    )
    assert tag["color"]["s"] == "104x19"
    assert (tag["overlay"]["x"], tag["overlay"]["y"]) == ("909", "470")
    assert {key: tag["drawtext"][key] for key in ("text", "fontsize", "fontcolor", "x")} == {
        "text": "OKAPI RUSH", "fontsize": "14", "fontcolor": "0xffffff", "x": "12",
    }
    assert _plate_rgb(tag["geq"], 52, 9) == (0xF2, 0x80, 0x2A)
    assert _plate_rgb(tag["geq"], 52, 0) == (0xFF, 0xF4, 0xE8)
    assert (_plate_alpha(tag["geq"], 52, 9), _plate_alpha(tag["geq"], 0, 0)) == (255, 0)

    centred = _name_filters(tmp_path, fill=["#000000", "#0a0a0a"])
    assert centred["drawtext"]["text"] == "kestrel"
    assert _ff_value(centred["drawtext"]["x"], w=100, text_w=40) == 30
    assert (_plate_rgb(centred["geq"], 50, 0), _plate_rgb(centred["geq"], 50, 19)) == ((0, 0, 0), (10, 10, 10))
    assert {_plate_alpha(centred["geq"], x, y) for x in (0, 99) for y in (0, 19)} == {255}

    assert (_font_file(tag), _font_file(centred)) == (Path("C:/Windows/Fonts/ARIALNB.TTF"),
                                                      Path("C:/Windows/Fonts/bahnschrift.ttf"))

    faded = _name_filters(tmp_path, fade=25)["geq"]
    assert _plate_alpha(faded, 74, 10) == 255 > _plate_alpha(faded, 87, 10) > _plate_alpha(faded, 99, 10) > 0

    pill = _name_filters(tmp_path, shape="pill", border="#2a6bd8")["geq"]
    assert (_plate_alpha(pill, 0, 0), _plate_alpha(pill, 50, 10)) == (0, 255)
    assert (_plate_rgb(pill, 0, 10), _plate_rgb(pill, 50, 10)) == ((0x2A, 0x6B, 0xD8), (0x1E, 0x1E, 0x1E))


def test_name_cover_follows_its_track_and_waits_for_its_start(tmp_path: Path):
    """A name cover moves with the name it hides: in a straight line between its track points, held at the first and
    the last, and drawn only from its `from` time on."""
    overlay = _name_filters(tmp_path, track=[[0, 0, 0], [1, 10, -4], [2, 10, -4]], **{"from": 0.5})["overlay"]
    place = {t: (_ff_value(overlay["x"], t=t), _ff_value(overlay["y"], t=t)) for t in (0, 0.5, 1, 1.5, 3)}
    assert place == {0: (100, 200), 0.5: (105, 198), 1: (110, 196), 1.5: (110, 196), 3: (110, 196)}
    assert [_ff_value(overlay["enable"], t=t) for t in (0, 0.49, 0.5, 2)] == [0, 0, 1, 1]


def _mp4_of(size: int) -> bytes:
    return _make_mp4(b"vide", pad=size - len(VIDEO_ONLY_MP4) - 8)


def _jpg_of(size: int) -> bytes:
    return TINY_JPG + b"\x00" * (size - len(TINY_JPG))


def test_check_caps_a_clip_at_4_mb_a_still_at_half_a_mb_and_the_folder_at_16_mb(tmp_path: Path):
    """The previews ship inside the app: a clip may hold 4,000,000 bytes, a still 500,000 and the folder 16,000,000.
    One byte more is a fault that names the file, or the folder total."""
    one = [pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium")]
    single = tmp_path / "single"
    _populate(single, one, mp4=_mp4_of(4_000_000), jpg=_jpg_of(500_000))
    assert pc.check_previews(one, single) == []
    _populate(single, one, mp4=_mp4_of(4_000_001), jpg=_jpg_of(500_001))
    faults = pc.check_previews(one, single)
    assert [f.split(":")[0] for f in faults] == ["podium.mp4", "podium.jpg"], faults
    assert all("exceeds cap" in f for f in faults), faults

    names = ("podium", "freeplay", "lineup", "countdown")
    four = [pc.ClipSpec(name, "rec.mp4", 10.0, 2.5, name.title()) for name in names]
    folder = tmp_path / "folder"
    _populate(folder, four, mp4=_mp4_of(3_875_000), jpg=_jpg_of(125_000))
    assert pc.check_previews(four, folder) == []
    (folder / "podium.jpg").write_bytes(_jpg_of(125_001))
    faults = pc.check_previews(four, folder)
    assert len(faults) == 1 and faults[0].startswith("total size") and "exceeds cap" in faults[0], faults


def test_checked_in_list_draws_each_clip_s_names_from_one_team():
    blue = {"kestrel", "mossridge", "fernwick"}
    orange = {"lanternfish", "Okapi Rush", "Tidal Mule"}
    assert set(pc.MADE_UP_NAMES) == blue | orange
    for clip in pc.load_clips(pc.DEFAULT_LIST):
        names = [c.name for c in clip.covers if c.kind == "name"]
        assert set(names) <= blue or set(names) <= orange, clip.name



def test_cli_check_fails_when_covers_is_malformed(tmp_path: Path):
    previews = tmp_path / "previews"
    _populate(previews, [pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium")])

    for bad_covers in (
        [[0, 0, 1921, 20]],
        [[0, 1075, 20, 10]],
        [[-1, 0, 10, 10]],
        "bad",
        [{**_NAME_COVER, "name": "someone"}],
    ):
        list_path = tmp_path / "bad_covers.json"
        list_path.write_text(json.dumps([_valid_entry(name="podium", covers=bad_covers)]), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        code = pc.main(["--check", "--list", str(list_path)], out_stream=out, err_stream=err, previews_dir=previews)
        assert code == pc.EXIT_REFUSED, bad_covers
        assert "covers" in err.getvalue(), bad_covers


def test_recover_previews_handles_errors_and_leaves_uncovered_mp4_untouched(tmp_path: Path, monkeypatch):
    clips = [
        pc.ClipSpec("freeplay", "rec.mp4", 10.0, 2.5, "Free Play"),
        pc.ClipSpec("freeplay-paused", "rec.mp4", 20.0, 2.0, "Paused", still_at=1.5, covers=((24, 236, 84, 24),)),
    ]
    previews = tmp_path / "previews"

    # Out-of-bounds covers are refused up front before any ffmpeg call
    bad_cover_clip = pc.ClipSpec("podium", "rec.mp4", 10.0, 2.5, "Podium", covers=((0, 1075, 20, 10),))
    with pytest.raises(ValueError, match="out of bounds"):
        pc.recover_previews([bad_cover_clip], previews, ffmpeg="fake-ffmpeg")
    with pytest.raises(ValueError, match="out of bounds"):
        pc.cut_previews([bad_cover_clip], tmp_path / "src", previews, ffmpeg="fake-ffmpeg")
    with pytest.raises(ValueError, match="out of bounds"):
        pc.cut_stills([bad_cover_clip], previews, ffmpeg="fake-ffmpeg")

    # Missing previews folder exits 2
    err = io.StringIO()
    assert pc.recover_previews(clips, previews, ffmpeg="fake-ffmpeg", err_stream=err) == pc.EXIT_REFUSED
    assert "does not exist" in err.getvalue()

    previews.mkdir()
    uncovered_mp4 = _make_mp4(b"vide", pad=4)
    old_covered_mp4 = _make_mp4(b"vide", pad=8)
    new_covered_mp4 = _make_mp4(b"vide", pad=16)
    (previews / "freeplay.mp4").write_bytes(uncovered_mp4)
    (previews / "freeplay.jpg").write_bytes(b"old-freeplay-jpg")

    # Missing ffmpeg exits 2 without modifying existing files
    monkeypatch.setattr(pc.shutil, "which", lambda _name: None)
    err = io.StringIO()
    assert pc.recover_previews(clips, previews, err_stream=err) == pc.EXIT_REFUSED
    assert "ffmpeg not found" in err.getvalue()
    assert (previews / "freeplay.jpg").read_bytes() == b"old-freeplay-jpg"

    # Missing mp4 exits 2 without modifying existing files
    err = io.StringIO()
    assert pc.recover_previews(clips, previews, ffmpeg="fake-ffmpeg", err_stream=err) == pc.EXIT_REFUSED
    assert "freeplay-paused.mp4" in err.getvalue()

    # FileNotFoundError when launching ffmpeg exits 2 and leaves existing files intact
    (previews / "freeplay-paused.mp4").write_bytes(old_covered_mp4)
    (previews / "freeplay-paused.jpg").write_bytes(b"old-paused-jpg")

    def missing_bin(_cmd, **_kw):
        raise FileNotFoundError("ffmpeg missing")

    err = io.StringIO()
    assert (
        pc.recover_previews(clips, previews, ffmpeg="gone-ffmpeg", runner=missing_bin, err_stream=err)
        == pc.EXIT_REFUSED
    )
    assert (previews / "freeplay-paused.mp4").read_bytes() == old_covered_mp4
    assert (previews / "freeplay-paused.jpg").read_bytes() == b"old-paused-jpg"

    # Mid-run failure during still extraction (after tmp_mp4 succeeded) preserves originals and cleans both temps
    calls = 0

    def failing_runner(cmd, **_kw):
        nonlocal calls
        calls += 1
        dest = Path(cmd[-1])
        if calls == 1:
            dest.write_bytes(TINY_JPG)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if calls == 2:
            dest.write_bytes(new_covered_mp4)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        dest.write_bytes(b"partial")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="still failed")

    err = io.StringIO()
    assert (
        pc.recover_previews(clips, previews, ffmpeg="fake-ffmpeg", runner=failing_runner, err_stream=err)
        == pc.EXIT_FAULTS
    )
    assert (previews / "freeplay.mp4").read_bytes() == uncovered_mp4
    assert (previews / "freeplay.jpg").read_bytes() == b"old-freeplay-jpg"
    assert (previews / "freeplay-paused.mp4").read_bytes() == old_covered_mp4
    assert (previews / "freeplay-paused.jpg").read_bytes() == b"old-paused-jpg"
    assert sorted(p.name for p in previews.iterdir()) == [
        "freeplay-paused.jpg",
        "freeplay-paused.mp4",
        "freeplay.jpg",
        "freeplay.mp4",
    ]

    # Clean run writes only inside previews_dir, replaces covered mp4 with new bytes, and leaves uncovered mp4 untouched
    seen_cmds: list[list[str]] = []

    def ok_runner(cmd, **_kw):
        seen_cmds.append(cmd)
        dest = Path(cmd[-1])
        assert dest.parent == previews.resolve()
        dest.write_bytes(new_covered_mp4 if dest.suffix == ".mp4" else TINY_JPG)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out, err = io.StringIO(), io.StringIO()
    code = pc.recover_previews(
        clips, previews, ffmpeg="fake-ffmpeg", runner=ok_runner, out_stream=out, err_stream=err
    )
    assert code == pc.EXIT_OK, err.getvalue() + out.getvalue()
    # 1 still for freeplay (no mp4 re-encode) + 1 mp4 + 1 still for freeplay-paused
    assert len(seen_cmds) == 3
    assert seen_cmds[0][-1].endswith(".jpg")
    assert seen_cmds[1][-1].endswith(".mp4")
    assert "boxblur=" in seen_cmds[1][seen_cmds[1].index("-vf") + 1]
    assert seen_cmds[2][-1].endswith(".jpg")
    assert (previews / "freeplay.mp4").read_bytes() == uncovered_mp4
    assert (previews / "freeplay-paused.mp4").read_bytes() == new_covered_mp4
    assert (previews / "freeplay.jpg").read_bytes() == TINY_JPG
    assert (previews / "freeplay-paused.jpg").read_bytes() == TINY_JPG

    # CLI refuses combining --recover with other mode flags
    list_path = tmp_path / "clips.json"
    list_path.write_text(json.dumps([_valid_entry(name="podium")]), encoding="utf-8")
    for bad_argv in (
        ["--recover", "--check", "--list", str(list_path)],
        ["--recover", "--stills", "--list", str(list_path)],
        ["--recover", "--source", str(tmp_path), "--list", str(list_path)],
    ):
        err = io.StringIO()
        assert pc.main(bad_argv, err_stream=err, previews_dir=previews) == pc.EXIT_REFUSED


@pytest.mark.slow
def test_recover_with_real_ffmpeg_blurs_covered_region_and_strips_metadata(tmp_path: Path):
    ffmpeg_bin = pc.shutil.which("ffmpeg")
    assert ffmpeg_bin, "ffmpeg is required to run preview clip recovery"

    previews = tmp_path / "previews"
    previews.mkdir()
    clip_path = previews / "sample.mp4"

    # Build a 2.0s 1920x1080 clip with sharp white stripes inside (20, 20, 80, 40) and outside (300, 20, 80, 40),
    # plus a title metadata tag that --recover must strip.
    make_cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=1920x1080:r=30:d=2.0",
        "-vf",
        (
            "drawbox=x=30:y=24:w=4:h=32:color=white:t=fill,"
            "drawbox=x=46:y=24:w=4:h=32:color=white:t=fill,"
            "drawbox=x=310:y=24:w=4:h=32:color=white:t=fill"
        ),
        "-metadata",
        "title=secret-tag",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        str(clip_path),
    ]
    subprocess.run(make_cmd, check=True)

    spec_list = tmp_path / "clips.json"
    spec_list.write_text(
        json.dumps([_valid_entry(name="sample", length=2.0, still_at=0.5, covers=[[20, 20, 80, 40]])]),
        encoding="utf-8",
    )

    out, err = io.StringIO(), io.StringIO()
    code = pc.main(["--recover", "--list", str(spec_list)], out_stream=out, err_stream=err, previews_dir=previews)
    assert code == pc.EXIT_OK, err.getvalue() + out.getvalue()
    assert pc.mp4_has_audio(clip_path.read_bytes()) is False
    assert b"secret-tag" not in clip_path.read_bytes()
    assert (previews / "sample.jpg").is_file()

    # Decode one raw RGB frame from the recovered clip and verify:
    # - the sharp white stripe inside the cover (x=31, y=40) is strongly blurred (luma far below 255)
    # - the sharp white stripe outside the cover (x=311, y=40) stays bright white (> 220)
    raw = subprocess.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(clip_path),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert len(raw) == 1920 * 1080 * 3
    covered_r = raw[(40 * 1920 + 31) * 3]
    uncovered_r = raw[(40 * 1920 + 311) * 3]
    assert covered_r < 120, f"expected blurred region (<120), got {covered_r}"
    assert uncovered_r > 220, f"expected sharp uncovered region (>220), got {uncovered_r}"


def _pixels(path: Path, width: int, height: int):
    """The first picture of a clip or still as luma, read by pixels[x, y]."""
    raw = subprocess.run(
        [pc.shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
         "-pix_fmt", "gray", "pipe:1"],
        capture_output=True, check=True,
    ).stdout
    assert len(raw) == width * height, (path.name, len(raw))
    return lambda x, y: raw[y * width + x]


@pytest.mark.slow
def test_crop_with_real_ffmpeg_keeps_the_pixels_and_recover_keeps_the_covers_place(tmp_path: Path):
    """--crop cuts a whole-stage clip and its still to the listed part at the same pixel scale (the owner's "at the
    existing pixel scale"), and leaves a cropped clip alone. --recover on the cropped clip still draws a cover at its
    place on the stage ("Preserve every ... name mask") and writes no larger picture."""
    ffmpeg_bin = pc.shutil.which("ffmpeg")
    assert ffmpeg_bin, "ffmpeg is required to crop preview clips"
    previews = tmp_path / "previews"
    previews.mkdir()
    clip = previews / "sample.mp4"
    # White on the stage: 16 px squares in the crop at (928, 128) and (1200, 400), and lines 1 px wide and 1 px apart
    # from (1008, 208), which any scaling turns grey
    boxes = [(928, 128, 16), (1200, 400, 16), *((x, 208, 1) for x in range(1008, 1024, 2))]
    marks = ",".join(f"drawbox=x={x}:y={y}:w={w}:h=16:color=white:t=fill" for x, y, w in boxes)
    subprocess.run(
        [ffmpeg_bin, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=30:d=2.0", "-vf",
         marks, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-qp", "0", str(clip)],
        check=True,
    )
    spec_list = tmp_path / "clips.json"

    def run(mode: str, **changes) -> str:
        entry = _valid_entry(name="sample", length=2.0, crop=[912, 112, 1008, 576], **changes)
        spec_list.write_text(json.dumps([entry]), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        code = pc.main([mode, "--list", str(spec_list)], out_stream=out, err_stream=err, previews_dir=previews)
        assert code == pc.EXIT_OK, err.getvalue() + out.getvalue()
        return out.getvalue()

    assert "cropped 1 preview clips" in run("--crop")
    for name in ("sample.mp4", "sample.jpg"):
        at = _pixels(previews / name, 1008, 576)
        assert at(24, 24) > 220 and at(296, 296) > 220, (name, at(24, 24), at(296, 296))
        assert at(8, 24) < 40 and at(24, 8) < 40 and at(40, 24) < 40, name
        assert at(104, 104) > 200 and at(105, 104) < 60, (name, "the lines are grey", at(104, 104), at(105, 104))

    cropped = clip.read_bytes()
    assert "cropped 0 preview clips" in run("--crop")
    assert clip.read_bytes() == cropped

    run("--recover", covers=[{"kind": "plate", "box": [1192, 392, 32, 32], "fill": "#000000"}])
    for name in ("sample.mp4", "sample.jpg"):
        at = _pixels(previews / name, 1008, 576)
        assert at(24, 24) > 220 and at(296, 296) < 40, (name, "the cover left its place", at(24, 24), at(296, 296))


@pytest.mark.slow
def test_source_with_real_ffmpeg_refuses_a_recording_that_is_not_as_high_as_the_stage(tmp_path: Path):
    """Bug: a 1920 x 1200 recording with 60 px above the game moves each name 60 px down, off its cover ("Preserve
    every ... name mask"), and the cropped files have the right size. --source refuses a recording that is higher or
    lower than the stage and keeps the files that are there. The same name in a 1920 x 1080 recording is covered."""
    ffmpeg_bin = pc.shutil.which("ffmpeg")
    assert ffmpeg_bin, "ffmpeg is required to cut preview clips"
    previews = tmp_path / "previews"
    spec_list = tmp_path / "clips.json"
    cover = {"kind": "plate", "box": [912, 464, 96, 32], "fill": "#000000"}
    entry = _valid_entry(name="lineup", start=0, length=2.0, crop=[880, 112, 1040, 592], covers=[cover])
    spec_list.write_text(json.dumps([entry]), encoding="utf-8")

    def cut(height: int, name_y: int) -> tuple[int, str]:
        source = tmp_path / "recordings" / f"game-{height}.mp4"
        source.parent.mkdir(exist_ok=True)
        subprocess.run(
            [ffmpeg_bin, "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s=1920x{height}:r=30:d=2.0",
             "-vf", f"drawbox=x=928:y={name_y}:w=64:h=16:color=white:t=fill", "-c:v", "libx264", "-pix_fmt", "yuv420p",
             "-preset", "ultrafast", str(source)],
            check=True,
        )
        out, err = io.StringIO(), io.StringIO()
        code = pc.main(
            ["--source", str(source), "--list", str(spec_list)], out_stream=out, err_stream=err, previews_dir=previews
        )
        return code, err.getvalue() + out.getvalue()

    code, said = cut(1080, 472)
    assert code == pc.EXIT_OK, said
    assert _pixels(previews / "lineup.mp4", 1040, 592)(80, 368) < 40, "the cover missed the name"

    before = {path.name: path.read_bytes() for path in previews.iterdir()}
    for height, name_y in ((1200, 532), (960, 412)):
        code, said = cut(height, name_y)
        assert code == pc.EXIT_FAULTS and "failed cutting lineup" in said, (height, said)
        assert {path.name: path.read_bytes() for path in previews.iterdir()} == before, height


# ------------------------------------------------------------------------------------------------ real folder check


def test_real_previews_folder_matches_list():
    """Checks the committed backpost/static/previews/ folder against tools/preview_clips.json."""
    clips = pc.load_clips(pc.DEFAULT_LIST)
    faults = pc.check_previews(clips, pc.PREVIEWS_DIR)
    assert faults == [], "\n".join(faults)
