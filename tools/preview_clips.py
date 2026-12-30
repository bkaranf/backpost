"""Cut and check the short looping preview clips for the Settings page.

    python tools/preview_clips.py --source <folder>   cut every clip and still into backpost/static/previews/
    python tools/preview_clips.py --source <file>     the same, reading that one recording for every source in the list
    python tools/preview_clips.py --stills            re-extract stills from existing clips in previews/
    python tools/preview_clips.py --recover           apply covers to existing clips in place and re-extract stills
    python tools/preview_clips.py --crop              cut existing whole-stage clips and their stills down to their crop
    python tools/preview_clips.py --check             check backpost/static/previews/ against the list and caps

Reads tools/preview_clips.json. The list names its source by a neutral file name; a recording kept under its own
name is passed as the --source file. Source recordings are opened read-only; the tool never writes, moves or deletes
anything outside backpost/static/previews/. Stale files inside that folder are removed only when the list no longer
names them.

Every place in the list (covers, tracks, crop) is on the 1920 x 1080 stage. A clip's `crop` is the part of the stage
its files hold, at the stage's own pixel scale; CLIP_BOXES in ui/src/parts/SettingPreview.tsx puts it back there.
A picture whose place on the stage is not known is refused before any file is replaced: a recording that is not 16:9,
or a clip that holds neither the whole stage nor its crop. --stills, and --recover for a clip with no covers, also
refuse a whole-stage clip that has a crop: run --crop first.

Exit codes: 0 ok; 1 check faults; 2 missing ffmpeg, missing source file, refused clip, bad arguments or invalid list.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIST = Path(__file__).resolve().with_suffix(".json")
PREVIEWS_DIR = ROOT / "backpost" / "static" / "previews"

WIDTH = 1920
HEIGHT = 1080
STAGE = (0, 0, WIDTH, HEIGHT)
# A crop lies on the stage's 16 px grid: H.264 and 4:2:0 JPEG code 16 px blocks, so a clip cut from a cut clip keeps
# its block edges, and the smaller copies a browser draws a still from average the same pixels as before the crop.
CROP_GRID = 16
FPS = 30
MIN_LENGTH = 2.0
MAX_LENGTH = 4.0

VIDEO_CRF = 20
VIDEO_PRESET = "slow"
# A rate cap keeps the busiest clip (grass and goal net) inside its size limit; calm clips stay under it.
VIDEO_MAXRATE = "7M"
VIDEO_BUFSIZE = "14M"
STILL_QUALITY = 3

MAX_CLIP_BYTES = 4_000_000
MAX_STILL_BYTES = 500_000
MAX_TOTAL_BYTES = 16_000_000

REQUIRED_KEYS = frozenset({"name", "source", "start", "length", "shows"})
OPTIONAL_KEYS = frozenset({"still_at", "covers", "crop"})
ALLOWED_KEYS = REQUIRED_KEYS | OPTIONAL_KEYS
# The blur hides as much as a radius of 10 did on a 480 wide picture.
COVER_BLUR_MAX_RADIUS = 40
COVER_BLUR_POWER = 3
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# Covers: "blur" softens the spot, "plate" paints it one flat colour, "name" paints a game-style name plate with a
# made-up name on it. The made-up names are the ones the Settings lobby card draws.
COVER_KINDS = ("blur", "plate", "name")
MADE_UP_NAMES = ("kestrel", "mossridge", "fernwick", "lanternfish", "Okapi Rush", "Tidal Mule")
PLATE_SHAPES = ("rect", "pill", "tag")
TEXT_ALIGNS = ("left", "center")
# A plate's border is one pixel for every 30 pixels of plate height, at least one.
PLATE_BORDER_SHARE = 30
# Fonts that ship with Windows: file name and cap height as a share of the font size.
FONT_DIR = r"C:\Windows\Fonts"
FONTS = {
    "narrow-bold": ("ARIALNB.TTF", 0.716),
    "regular": ("bahnschrift.ttf", 0.7),
}
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
COVER_KEYS = {
    "blur": (frozenset({"kind", "box"}), frozenset()),
    "plate": (frozenset({"kind", "box", "fill"}), frozenset()),
    "name": (
        frozenset({"kind", "box", "name", "fill", "shape", "font", "size", "color"}),
        frozenset({"border", "align", "upper", "pad", "fade", "track", "from"}),
    ),
}
WIN_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)

EXIT_OK = 0
EXIT_FAULTS = 1
EXIT_REFUSED = 2


@dataclass(frozen=True)
class Cover:
    """One covered spot of the picture. `box` is where it sits at the clip's start; `track` moves a name plate."""

    kind: str
    box: tuple[int, int, int, int]
    fill: tuple[str, str] = ("", "")
    name: str = ""
    shape: str = "rect"
    border: str = ""
    font: str = ""
    size: int = 0
    color: str = ""
    align: str = "center"
    upper: bool = False
    pad: int = 0
    fade: int = 0
    track: tuple[tuple[float, int, int], ...] = ()
    start: float = 0.0


@dataclass(frozen=True)
class ClipSpec:
    name: str
    source: str
    start: float
    length: float
    shows: str
    still_at: float = 0.0
    covers: tuple = ()
    crop: tuple[int, int, int, int] = STAGE


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_rect(rect: object, where: str) -> tuple[int, int, int, int]:
    if not isinstance(rect, (list, tuple)) or len(rect) != 4 or not all(_is_int(v) for v in rect):
        raise ValueError(f"{where} must be four integers [x, y, w, h]")
    x, y, w, h = rect
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > WIDTH or y + h > HEIGHT:
        raise ValueError(
            f"{where} {list(rect)!r} out of bounds (x>=0, y>=0, w>0, h>0, x+w<={WIDTH}, y+h<={HEIGHT})"
        )
    return (x, y, w, h)


def _check_crop(value: object, where: str) -> tuple[int, int, int, int]:
    crop = _check_rect(value, where)
    if any(v % CROP_GRID for v in crop):
        raise ValueError(f"{where} {list(crop)!r} must be multiples of {CROP_GRID}")
    return crop


def _check_color(value: object, where: str) -> str:
    if not isinstance(value, str) or not COLOR_RE.fullmatch(value):
        raise ValueError(f"{where} must be a colour #rrggbb")
    return value.lower()


def _check_fill(value: object, where: str) -> tuple[str, str]:
    if isinstance(value, str):
        color = _check_color(value, where)
        return (color, color)
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return (_check_color(value[0], where), _check_color(value[1], where))
    raise ValueError(f"{where} must be a colour #rrggbb or a [top, bottom] pair")


def _check_track(value: object, box: tuple[int, int, int, int], where: str) -> tuple[tuple[float, int, int], ...]:
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise ValueError(f"{where} must be a list of at least two [t, dx, dy] points")
    points: list[tuple[float, int, int]] = []
    for p_idx, point in enumerate(value):
        if (
            not isinstance(point, (list, tuple))
            or len(point) != 3
            or not _is_number(point[0])
            or point[0] < 0
            or not _is_int(point[1])
            or not _is_int(point[2])
        ):
            raise ValueError(f"{where}[{p_idx}] must be [t, dx, dy] with t >= 0 and whole pixel moves")
        if points and point[0] <= points[-1][0]:
            raise ValueError(f"{where}[{p_idx}] times must rise")
        x, y, w, h = box
        _check_rect([x + point[1], y + point[2], w, h], f"{where}[{p_idx}] moved box")
        points.append((float(point[0]), point[1], point[2]))
    return tuple(points)


def _parse_cover(raw: object, where: str) -> Cover:
    if isinstance(raw, Cover):
        raw = _cover_to_raw(raw)
    if isinstance(raw, (list, tuple)):
        return Cover(kind="blur", box=_check_rect(raw, where))
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be four integers [x, y, w, h] or a cover object")
    kind = raw.get("kind")
    if kind not in COVER_KINDS:
        raise ValueError(f"{where} kind {kind!r} must be one of {', '.join(COVER_KINDS)}")
    required, optional = COVER_KEYS[kind]
    unknown = sorted(set(raw) - required - optional)
    if unknown:
        raise ValueError(f"{where} unknown key(s): {', '.join(unknown)}")
    missing = sorted(required - set(raw))
    if missing:
        raise ValueError(f"{where} missing key(s): {', '.join(missing)}")
    box = _check_rect(raw["box"], f"{where} box")
    if kind == "blur":
        return Cover(kind="blur", box=box)
    if kind == "plate":
        color = _check_color(raw["fill"], f"{where} fill")
        return Cover(kind="plate", box=box, fill=(color, color))
    fill = _check_fill(raw["fill"], f"{where} fill")

    name = raw["name"]
    if name not in MADE_UP_NAMES:
        raise ValueError(f"{where} name {name!r} must be one of the made-up names: {', '.join(MADE_UP_NAMES)}")
    shape = raw["shape"]
    if shape not in PLATE_SHAPES:
        raise ValueError(f"{where} shape {shape!r} must be one of {', '.join(PLATE_SHAPES)}")
    font = raw["font"]
    if font not in FONTS:
        raise ValueError(f"{where} font {font!r} must be one of {', '.join(FONTS)}")
    size = raw["size"]
    if not _is_int(size) or not (6 <= size <= box[3]):
        raise ValueError(f"{where} size {size!r} must be a whole number from 6 to the box height")
    color = _check_color(raw["color"], f"{where} color")
    border = _check_color(raw["border"], f"{where} border") if "border" in raw else ""
    align = raw.get("align", "center")
    if align not in TEXT_ALIGNS:
        raise ValueError(f"{where} align {align!r} must be one of {', '.join(TEXT_ALIGNS)}")
    upper = raw.get("upper", False)
    if not isinstance(upper, bool):
        raise ValueError(f"{where} upper must be true or false")
    pad = raw.get("pad", 0)
    if not _is_int(pad) or not (0 <= pad < box[2]):
        raise ValueError(f"{where} pad {pad!r} must be a whole number inside the box")
    fade = raw.get("fade", 0)
    if not _is_int(fade) or not (0 <= fade < box[2]) or (fade and shape != "rect"):
        raise ValueError(f"{where} fade {fade!r} must be a whole number inside a rect box")
    track = _check_track(raw["track"], box, f"{where} track") if "track" in raw else ()
    start = raw.get("from", 0)
    if not _is_number(start) or start < 0:
        raise ValueError(f"{where} from {start!r} must be a non-negative number of seconds")
    return Cover(
        kind="name",
        box=box,
        fill=fill,
        name=name,
        shape=shape,
        border=border,
        font=font,
        size=size,
        color=color,
        align=align,
        upper=upper,
        pad=pad,
        fade=fade,
        track=track,
        start=float(start),
    )


def _cover_to_raw(cover: Cover) -> dict:
    raw: dict = {"kind": cover.kind, "box": list(cover.box)}
    if cover.kind == "blur":
        return raw
    if cover.kind == "plate":
        raw["fill"] = cover.fill[0]
        return raw
    raw["fill"] = list(cover.fill)
    raw.update(
        name=cover.name,
        shape=cover.shape,
        font=cover.font,
        size=cover.size,
        color=cover.color,
        align=cover.align,
        upper=cover.upper,
        pad=cover.pad,
        fade=cover.fade,
    )
    if cover.border:
        raw["border"] = cover.border
    if cover.track:
        raw["track"] = [list(p) for p in cover.track]
    if cover.start:
        raw["from"] = cover.start
    return raw


def _validate_covers(covers: object, prefix: str = "") -> tuple[Cover, ...]:
    if not isinstance(covers, (list, tuple)):
        raise ValueError(f"{prefix}covers must be a list of [x, y, w, h] rectangles or cover objects")
    return tuple(_parse_cover(raw, f"{prefix}covers[{c_idx}]") for c_idx, raw in enumerate(covers))


def _num(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _track_expr(start: int, points: tuple[tuple[float, int, int], ...], axis: int) -> str:
    """Piecewise straight path through the track points; holds the first and last place outside them."""
    expr = str(start + points[-1][axis])
    for (t0, *d0), (t1, *d1) in reversed(list(zip(points, points[1:]))):
        a, b = start + d0[axis - 1], start + d1[axis - 1]
        expr = f"if(lt(t,{_num(t1)}),{a}+({b - a})*(t-{_num(t0)})/{_num(t1 - t0)},{expr})"
    return f"if(lt(t,{_num(points[0][0])}),{start + points[0][axis]},{expr})"


def _plate_source(cover: Cover, idx: int) -> str:
    """Filter chain that draws one name plate (shape, fill, border, made-up name) once and repeats it."""
    w, h = cover.box[2], cover.box[3]
    bw = max(1, round(h / PLATE_BORDER_SHARE))
    if cover.shape == "pill":
        r = h / 2
        dist = f"hypot(max(0,max({_num(r)}-(X+0.5),(X+0.5)-{_num(w - r)})),(Y+0.5)-{_num(r)})"
        alpha = f"255*clip({_num(r)}-{dist}+0.5,0,1)"
        edge = f"gt({dist},{_num(r - bw)})"
    elif cover.shape == "tag":
        point = round(h * 0.3)
        slope = f"{_num(point)}*abs(Y+0.5-{_num(h / 2)})/{_num(h / 2)}"
        inner = f"min((X+0.5)-{slope},{_num(w)}-(X+0.5)-{slope})"
        alpha = f"255*clip({inner},0,1)"
        edge = f"lt({inner},{_num(bw * 1.3)})+lt(Y,{bw})+gte(Y,{h - bw})"
    else:
        alpha = "255"
        if cover.fade:
            alpha = f"255*if(lt(X,{w - cover.fade}),1,({w}-X)/{cover.fade})"
        edge = f"lt(X,{bw})+lt(Y,{bw})+gte(X,{w - bw})+gte(Y,{h - bw})"
    top, bottom = _rgb(cover.fill[0]), _rgb(cover.fill[1])
    border = _rgb(cover.border) if cover.border else None
    channels = []
    for ch, key in enumerate("rgb"):
        body = str(top[ch]) if top[ch] == bottom[ch] else f"{top[ch]}+({bottom[ch] - top[ch]})*Y/{max(1, h - 1)}"
        if border is not None:
            body = f"if({edge},{border[ch]},{body})"
        channels.append(f"{key}='{body}'")
    channels.append(f"a='{alpha}'")
    font_file, cap = FONTS[cover.font]
    font_path = (FONT_DIR + "\\" + font_file).replace("\\", "/").replace(":", "\\:")
    text = cover.name.upper() if cover.upper else cover.name
    text_x = "(w-text_w)/2" if cover.align == "center" else str(cover.pad)
    baseline = round(h / 2 + cover.size * cap / 2)
    return (
        f"color=c=black@0:s={w}x{h}:r={FPS}:d=1,format=rgba,geq={':'.join(channels)},"
        f"drawtext=fontfile='{font_path}':text='{text}':fontsize={cover.size}:fontcolor=0x{cover.color[1:]}:"
        f"x={text_x}:y={baseline}:y_align=baseline,"
        f"loop=loop=-1:size=1:start=0[n{idx}]"
    )


def _crop_filter(crop: tuple[int, int, int, int]) -> str:
    x, y, w, h = crop
    return f"crop={w}:{h}:{x}:{y}"


def _build_vf(covers: tuple[Cover, ...], crop: tuple[int, int, int, int] = STAGE, *, cropped: bool = False) -> str:
    """Filter chain that draws the covers on the whole stage, then keeps `crop` of it. With `cropped` the input
    already holds only that crop, and goes back to its place on the stage first."""
    if cropped:
        parts = [f"pad={WIDTH}:{HEIGHT}:{crop[0]}:{crop[1]}"]
    else:
        # The pad changes nothing at the stage's height and makes ffmpeg fail at any other: the covers would miss the
        # names, and after the crop the picture size no longer shows it.
        parts = [f"scale={WIDTH}:-2:flags=lanczos", f"pad={WIDTH}:'if(eq(ih,{HEIGHT}),{HEIGHT},1)'"]
    for idx, cover in enumerate(_validate_covers(covers)):
        x, y, w, h = cover.box
        if cover.kind == "blur":
            radius = min(COVER_BLUR_MAX_RADIUS, (min(w, h) - 1) // 2)
            parts.append(
                f"split[b{idx}][c{idx}];"
                f"[c{idx}]crop={w}:{h}:{x}:{y},format=yuv444p,"
                f"boxblur=lr={radius}:lp={COVER_BLUR_POWER}[bl{idx}];"
                f"[b{idx}][bl{idx}]overlay={x}:{y}"
            )
        elif cover.kind == "plate":
            parts.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color=0x{cover.fill[0][1:]}:t=fill")
        else:
            if cover.track:
                place = f"x='{_track_expr(x, cover.track, 1)}':y='{_track_expr(y, cover.track, 2)}':eval=frame"
            else:
                place = f"x={x}:y={y}"
            if cover.start:
                place += f":enable='gte(t,{_num(cover.start)})'"
            parts.append(
                f"null[m{idx}];{_plate_source(cover, idx)};[m{idx}][n{idx}]overlay={place}:shortest=1"
            )
    if crop != STAGE:
        parts.append(_crop_filter(crop))
    return ",".join(parts)


def _validate_clip_name(name: object, idx: int | None = None) -> str:
    prefix = f"entry {idx}: " if idx is not None else ""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError(f"{prefix}name {name!r} must be lowercase letters, digits and hyphens")
    if name in WIN_RESERVED:
        raise ValueError(f"{prefix}name {name!r} is a reserved Windows device name")
    return name


def _validate_source_name(source: object, idx: int | None = None) -> str:
    prefix = f"entry {idx}: " if idx is not None else ""
    if not isinstance(source, str) or not source.strip():
        raise ValueError(f"{prefix}source must be a non-empty file name")
    if "/" in source or "\\" in source or ".." in source or ":" in source:
        raise ValueError(f"{prefix}source {source!r} must be a bare file name, never a path")
    if any(ord(c) < 32 for c in source) or source != source.rstrip(". "):
        raise ValueError(f"{prefix}source {source!r} must be a bare file name")
    if source in (".", "..") or Path(source).name != source:
        raise ValueError(f"{prefix}source {source!r} must be a bare file name")
    if source.split(".")[0].lower() in WIN_RESERVED:
        raise ValueError(f"{prefix}source {source!r} is a reserved Windows device name")
    return source


def parse_clips(raw: object) -> list[ClipSpec]:
    """Validate and return the list of ClipSpec entries from parsed JSON."""
    if not isinstance(raw, list):
        raise ValueError("preview clip list must be a JSON array")
    clips: list[ClipSpec] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"entry {idx}: must be a JSON object")
        keys = set(item)
        unknown = sorted(keys - ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"entry {idx}: unknown key(s): {', '.join(unknown)}")
        missing = sorted(REQUIRED_KEYS - keys)
        if missing:
            raise ValueError(f"entry {idx}: missing key(s): {', '.join(missing)}")

        name = _validate_clip_name(item["name"], idx)
        if name in seen_names:
            raise ValueError(f"entry {idx}: duplicate name {name!r}")
        seen_names.add(name)

        source = _validate_source_name(item["source"], idx)

        start = item["start"]
        if not _is_number(start) or start < 0:
            raise ValueError(f"entry {idx} ({name}): start {start!r} must be a non-negative number")

        length = item["length"]
        if not _is_number(length) or not (MIN_LENGTH <= length <= MAX_LENGTH):
            raise ValueError(
                f"entry {idx} ({name}): length {length!r} must be between {MIN_LENGTH} and {MAX_LENGTH} seconds"
            )

        shows = item["shows"]
        if not isinstance(shows, str) or not shows.strip():
            raise ValueError(f"entry {idx} ({name}): shows must be a non-empty sentence")

        still_at = item.get("still_at", 0.0)
        if not _is_number(still_at) or still_at < 0 or still_at >= length:
            raise ValueError(
                f"entry {idx} ({name}): still_at {still_at!r} must be a number in [0, {length})"
            )

        covers = _validate_covers(item["covers"], f"entry {idx} ({name}): ") if "covers" in item else ()
        crop = _check_crop(item["crop"], f"entry {idx} ({name}): crop") if "crop" in item else STAGE

        clips.append(
            ClipSpec(
                name=name,
                source=source,
                start=float(start),
                length=float(length),
                shows=shows.strip(),
                still_at=float(still_at),
                covers=covers,
                crop=crop,
            )
        )
    return clips


def load_clips(path: Path = DEFAULT_LIST) -> list[ClipSpec]:
    """Read and validate the preview clips JSON file."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read clip list {path}: {exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    return parse_clips(raw)


def _fmt_seconds(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _safe_child(folder: Path, filename: str) -> Path:
    if (
        not isinstance(filename, str)
        or not filename
        or "/" in filename
        or "\\" in filename
        or ":" in filename
        or filename in (".", "..")
        or any(ord(c) < 32 for c in filename)
        or filename != filename.rstrip(". ")
        or filename.split(".")[0].lower() in WIN_RESERVED
        or Path(filename).name != filename
    ):
        raise ValueError(f"refuse unsafe file name {filename!r}")
    base = Path(os.path.abspath(str(folder)))
    dest = Path(os.path.abspath(str(base / filename)))
    if os.path.normcase(str(dest.parent)) != os.path.normcase(str(base)):
        raise ValueError(f"refuse path {dest} outside {base}")
    return dest


def _is_owned_preview_file(filename: str) -> bool:
    """True only for regular preview outputs this tool creates: <valid-clip-name>.mp4 or .jpg."""
    if not (filename.endswith(".mp4") or filename.endswith(".jpg")):
        return False
    stem = filename[:-4]
    return bool(NAME_RE.fullmatch(stem)) and stem not in WIN_RESERVED


def _paths_overlap(a: Path, b: Path) -> bool:
    ra = os.path.normcase(os.path.realpath(os.path.abspath(str(a)))).rstrip("\\/")
    rb = os.path.normcase(os.path.realpath(os.path.abspath(str(b)))).rstrip("\\/")
    return ra == rb or ra.startswith(rb + os.sep) or rb.startswith(ra + os.sep)


def clip_ffmpeg_args(
    clip: ClipSpec,
    source_dir: Path,
    out_dir: Path = PREVIEWS_DIR,
    *,
    ffmpeg: str = "ffmpeg",
    output_name: str | None = None,
) -> list[str]:
    """Pure function: deterministic ffmpeg command line to cut one looping preview MP4."""
    _validate_clip_name(clip.name)
    _validate_source_name(clip.source)
    covers = _validate_covers(clip.covers)
    src = _safe_child(source_dir, clip.source)
    dest = _safe_child(out_dir, output_name or f"{clip.name}.mp4")
    return [
        ffmpeg,
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        _fmt_seconds(clip.start),
        "-i",
        str(src),
        "-t",
        _fmt_seconds(clip.length),
        "-map",
        "0:v:0",
        "-an",
        "-map_metadata",
        "-1",
        "-vf",
        _build_vf(covers, clip.crop),
        "-r",
        str(FPS),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        VIDEO_PRESET,
        "-crf",
        str(VIDEO_CRF),
        "-maxrate",
        VIDEO_MAXRATE,
        "-bufsize",
        VIDEO_BUFSIZE,
        "-movflags",
        "+faststart",
        str(dest),
    ]


def recover_ffmpeg_args(
    clip: ClipSpec,
    out_dir: Path = PREVIEWS_DIR,
    *,
    ffmpeg: str = "ffmpeg",
    input_name: str | None = None,
    output_name: str | None = None,
    cropped: bool = False,
) -> list[str]:
    """Pure function: deterministic ffmpeg command line to apply covers to an existing preview MP4 and keep its crop.
    `cropped` says that the MP4 already holds only the crop."""
    _validate_clip_name(clip.name)
    covers = _validate_covers(clip.covers)
    src_clip = _safe_child(out_dir, input_name or f"{clip.name}.mp4")
    dest = _safe_child(out_dir, output_name or f"{clip.name}.mp4")
    return [
        ffmpeg,
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src_clip),
        "-map",
        "0:v:0",
        "-an",
        "-map_metadata",
        "-1",
        "-vf",
        _build_vf(covers, clip.crop, cropped=cropped),
        "-r",
        str(FPS),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        VIDEO_PRESET,
        "-crf",
        str(VIDEO_CRF),
        "-maxrate",
        VIDEO_MAXRATE,
        "-bufsize",
        VIDEO_BUFSIZE,
        "-movflags",
        "+faststart",
        str(dest),
    ]


def still_ffmpeg_args(
    clip: ClipSpec,
    out_dir: Path = PREVIEWS_DIR,
    *,
    ffmpeg: str = "ffmpeg",
    input_name: str | None = None,
    output_name: str | None = None,
    whole_stage: bool = False,
) -> list[str]:
    """Pure function: deterministic ffmpeg command line to extract a clip's still frame at the clip's own size.

    The still comes from the cut clip, which already carries the covers, so no cover is drawn twice. `whole_stage`
    says that the clip still holds the whole stage: the still then keeps its crop."""
    _validate_clip_name(clip.name)
    if not _is_number(clip.still_at) or clip.still_at < 0 or clip.still_at >= clip.length:
        raise ValueError(f"still_at {clip.still_at!r} must be a number in [0, {clip.length})")
    _validate_covers(clip.covers)
    src_clip = _safe_child(out_dir, input_name or f"{clip.name}.mp4")
    dest = _safe_child(out_dir, output_name or f"{clip.name}.jpg")
    args = [
        ffmpeg,
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
    ]
    if clip.still_at > 0:
        args.extend(["-ss", _fmt_seconds(clip.still_at)])
    args.extend([
        "-i",
        str(src_clip),
        "-frames:v",
        "1",
        "-map_metadata",
        "-1",
        *(["-vf", _crop_filter(clip.crop)] if whole_stage and clip.crop != STAGE else []),
        "-q:v",
        str(STILL_QUALITY),
        str(dest),
    ])
    return args


def _iter_mp4_boxes(data: bytes, start: int, end: int) -> list[tuple[bytes, int, int]]:
    """Parse ISO BMFF boxes covering data[start:end] exactly; raise ValueError on any corruption."""
    boxes: list[tuple[bytes, int, int]] = []
    pos = start
    while pos < end:
        if pos + 8 > end:
            raise ValueError(f"truncated box header at byte {pos}")
        size, box_type = struct.unpack_from(">I4s", data, pos)
        if size == 1:
            if pos + 16 > end:
                raise ValueError(f"truncated 64-bit box header at byte {pos}")
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
            header = 8
        else:
            header = 8
        if box_type == b"uuid":
            header += 16
        if size < header or pos + size > end:
            raise ValueError(f"invalid box size {size} at byte {pos}")
        boxes.append((box_type, pos + header, pos + size))
        pos += size
    return boxes


def mp4_has_audio(data: bytes) -> bool:
    """Return True if the MP4 bytes contain a track with a `soun` media handler.
    Raises ValueError on empty, truncated, or structurally invalid MP4 data (fail closed)."""
    if len(data) < 8:
        raise ValueError("empty or truncated MP4")
    top_boxes = _iter_mp4_boxes(data, 0, len(data))
    has_ftyp = False
    moov_ranges: list[tuple[int, int]] = []
    for box_type, payload_start, box_end in top_boxes:
        if box_type == b"ftyp":
            has_ftyp = True
        elif box_type == b"moov":
            moov_ranges.append((payload_start, box_end))
    if not has_ftyp:
        raise ValueError("missing ftyp box")
    if not moov_ranges:
        raise ValueError("missing moov box")

    trak_count = 0
    has_audio = False
    for moov_start, moov_end in moov_ranges:
        for box_type, trak_start, trak_end in _iter_mp4_boxes(data, moov_start, moov_end):
            if box_type != b"trak":
                continue
            trak_count += 1
            mdia_ranges = [
                (p_start, p_end)
                for b_type, p_start, p_end in _iter_mp4_boxes(data, trak_start, trak_end)
                if b_type == b"mdia"
            ]
            if not mdia_ranges:
                raise ValueError(f"trak {trak_count} missing mdia box")
            for mdia_start, mdia_end in mdia_ranges:
                hdlr_found = False
                for b_type, h_start, h_end in _iter_mp4_boxes(data, mdia_start, mdia_end):
                    if b_type != b"hdlr":
                        continue
                    if h_start + 12 > h_end:
                        raise ValueError(f"trak {trak_count} truncated hdlr box")
                    hdlr_found = True
                    if data[h_start + 8 : h_start + 12] == b"soun":
                        has_audio = True
                if not hdlr_found:
                    raise ValueError(f"trak {trak_count} missing hdlr box")
    if trak_count == 0:
        raise ValueError("moov contains no trak box")
    return has_audio


def mp4_picture_size(data: bytes) -> tuple[int, int]:
    """Width and height of the first video track, read from its track header. Raises ValueError when absent."""
    for box_type, moov_start, moov_end in _iter_mp4_boxes(data, 0, len(data)):
        if box_type != b"moov":
            continue
        for t_type, trak_start, trak_end in _iter_mp4_boxes(data, moov_start, moov_end):
            if t_type != b"trak":
                continue
            children = _iter_mp4_boxes(data, trak_start, trak_end)
            is_video = False
            for m_type, m_start, m_end in children:
                if m_type != b"mdia":
                    continue
                for h_type, h_start, h_end in _iter_mp4_boxes(data, m_start, m_end):
                    if h_type != b"hdlr":
                        continue
                    if h_start + 12 > h_end:
                        raise ValueError("truncated hdlr box")
                    if data[h_start + 8 : h_start + 12] == b"vide":
                        is_video = True
            if not is_video:
                continue
            for k_type, k_start, k_end in children:
                if k_type == b"tkhd":
                    if k_end - k_start < 1:
                        raise ValueError("truncated tkhd box")
                    version = data[k_start]
                    if version not in (0, 1):
                        raise ValueError(f"unsupported tkhd version {version}")
                    offset = 88 if version == 1 else 76
                    if k_end - k_start < offset + 8:
                        raise ValueError("truncated tkhd box")
                    width, height = struct.unpack_from(">II", data, k_start + offset)
                    return width >> 16, height >> 16
            raise ValueError("video track has no tkhd box")
    raise ValueError("no video track")


def jpeg_picture_size(data: bytes) -> tuple[int, int]:
    """Width and height from a JPEG's start-of-frame segment. Raises ValueError when absent."""
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            raise ValueError(f"bad JPEG marker at byte {pos}")
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker == 0xD9:
            break
        if marker == 0xD8 or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        length = struct.unpack_from(">H", data, pos + 2)[0]
        if length < 2:
            raise ValueError(f"bad JPEG segment length {length} at byte {pos}")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if pos + 9 > len(data):
                break
            height, width = struct.unpack_from(">HH", data, pos + 5)
            return width, height
        pos += 2 + length
    raise ValueError("JPEG has no start-of-frame segment")


def check_previews(
    clips: list[ClipSpec],
    previews_dir: Path = PREVIEWS_DIR,
    *,
    max_clip_bytes: int = MAX_CLIP_BYTES,
    max_still_bytes: int = MAX_STILL_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> list[str]:
    """Return one fault line per problem in previews_dir ([] when clean)."""
    previews_dir = Path(previews_dir)
    faults: list[str] = []
    expected: set[str] = set()
    for clip in clips:
        expected.add(f"{clip.name}.mp4")
        expected.add(f"{clip.name}.jpg")

    if not previews_dir.is_dir():
        for clip in clips:
            faults.append(f"{clip.name}.mp4: missing")
            faults.append(f"{clip.name}.jpg: missing")
        return faults

    for clip in clips:
        size = clip.crop[2:]
        mp4_name = f"{clip.name}.mp4"
        mp4_path = previews_dir / mp4_name
        if not mp4_path.is_file():
            faults.append(f"{mp4_name}: missing")
        else:
            try:
                raw = mp4_path.read_bytes()
            except OSError as exc:
                faults.append(f"{mp4_name}: unreadable ({exc})")
            else:
                if len(raw) == 0:
                    faults.append(f"{mp4_name}: empty file")
                else:
                    if len(raw) > max_clip_bytes:
                        faults.append(f"{mp4_name}: {len(raw)} bytes exceeds cap {max_clip_bytes}")
                    try:
                        has_audio = mp4_has_audio(raw)
                    except ValueError as exc:
                        faults.append(f"{mp4_name}: unparseable MP4 ({exc})")
                    else:
                        if has_audio:
                            faults.append(f"{mp4_name}: contains an audio track")
                        try:
                            picture = mp4_picture_size(raw)
                        except ValueError as exc:
                            faults.append(f"{mp4_name}: picture size unreadable ({exc})")
                        else:
                            if picture != size:
                                faults.append(
                                    f"{mp4_name}: picture {picture[0]}x{picture[1]}, expected {size[0]}x{size[1]}"
                                )

        jpg_name = f"{clip.name}.jpg"
        jpg_path = previews_dir / jpg_name
        if not jpg_path.is_file():
            faults.append(f"{jpg_name}: missing")
        else:
            try:
                still_bytes = jpg_path.stat().st_size
            except OSError as exc:
                faults.append(f"{jpg_name}: unreadable ({exc})")
            else:
                if still_bytes == 0:
                    faults.append(f"{jpg_name}: empty file")
                else:
                    if still_bytes > max_still_bytes:
                        faults.append(f"{jpg_name}: {still_bytes} bytes exceeds cap {max_still_bytes}")
                    try:
                        picture = jpeg_picture_size(jpg_path.read_bytes())
                    except (OSError, ValueError) as exc:
                        faults.append(f"{jpg_name}: picture size unreadable ({exc})")
                    else:
                        if picture != size:
                            faults.append(
                                f"{jpg_name}: picture {picture[0]}x{picture[1]}, expected {size[0]}x{size[1]}"
                            )

    total_bytes = 0
    for entry in sorted(previews_dir.iterdir(), key=lambda p: p.name):
        if entry.name not in expected:
            faults.append(f"{entry.name}: not in preview_clips.json")
        if entry.is_file():
            try:
                total_bytes += entry.stat().st_size
            except OSError as exc:
                faults.append(f"{entry.name}: unreadable ({exc})")

    if total_bytes > max_total_bytes:
        faults.append(f"total size {total_bytes} bytes exceeds cap {max_total_bytes}")

    return faults


def _run_ffmpeg(cmd: list[str], runner: Callable[..., subprocess.CompletedProcess]) -> None:
    res = runner(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        msg = f"ffmpeg failed (exit {res.returncode}): {detail}" if detail else f"ffmpeg exit {res.returncode}"
        raise RuntimeError(msg)


def cut_previews(
    clips: list[ClipSpec],
    source_dir: Path,
    previews_dir: Path = PREVIEWS_DIR,
    *,
    ffmpeg: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    err_stream=None,
    out_stream=None,
) -> int:
    """Cut all clips and stills into previews_dir, remove stale files there, and verify caps."""
    err_stream = err_stream or sys.stderr
    out_stream = out_stream or sys.stdout

    for clip in clips:
        _validate_clip_name(clip.name)
        _validate_source_name(clip.source)
        _validate_covers(clip.covers)

    ffmpeg_bin = ffmpeg if ffmpeg is not None else shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("error: ffmpeg not found on PATH", file=err_stream, flush=True)
        return EXIT_REFUSED

    source_dir = Path(source_dir)
    if not source_dir.is_dir():
        print(f"error: source folder does not exist: {source_dir}", file=err_stream, flush=True)
        return EXIT_REFUSED

    previews_dir = Path(previews_dir)
    if _paths_overlap(source_dir, previews_dir):
        print(f"error: previews folder {previews_dir} overlaps source folder {source_dir}", file=err_stream, flush=True)
        return EXIT_REFUSED

    missing_sources = sorted({clip.source for clip in clips if not _safe_child(source_dir, clip.source).is_file()})
    if missing_sources:
        if len(missing_sources) == 1:
            print(
                f"error: missing source file: {source_dir / missing_sources[0]}; "
                "a recording kept under its own name is passed as --source <file>",
                file=err_stream,
                flush=True,
            )
        else:
            names = ", ".join(missing_sources)
            print(f"error: missing source files in {source_dir}: {names}", file=err_stream, flush=True)
        return EXIT_REFUSED

    created_dir = not previews_dir.exists()
    previews_dir.mkdir(parents=True, exist_ok=True)
    previews_real = os.path.normcase(os.path.realpath(str(previews_dir)))

    pid = os.getpid()
    staged: list[tuple[Path, Path, Path, Path]] = []
    try:
        for clip in clips:
            tmp_mp4_name = f".tmp-{clip.name}-{pid}.mp4"
            tmp_jpg_name = f".tmp-{clip.name}-{pid}.jpg"
            tmp_mp4 = _safe_child(previews_dir, tmp_mp4_name)
            tmp_jpg = _safe_child(previews_dir, tmp_jpg_name)
            final_mp4 = _safe_child(previews_dir, f"{clip.name}.mp4")
            final_jpg = _safe_child(previews_dir, f"{clip.name}.jpg")
            staged.append((tmp_mp4, tmp_jpg, final_mp4, final_jpg))
            try:
                _run_ffmpeg(
                    clip_ffmpeg_args(clip, source_dir, previews_dir, ffmpeg=ffmpeg_bin, output_name=tmp_mp4_name),
                    runner,
                )
                _run_ffmpeg(
                    still_ffmpeg_args(
                        clip, previews_dir, ffmpeg=ffmpeg_bin, input_name=tmp_mp4_name, output_name=tmp_jpg_name
                    ),
                    runner,
                )
            except FileNotFoundError as exc:
                print(f"error: ffmpeg not found: {exc}", file=err_stream, flush=True)
                return EXIT_REFUSED
            except (OSError, RuntimeError) as exc:
                print(f"error: failed cutting {clip.name}: {exc}", file=err_stream, flush=True)
                return EXIT_FAULTS

        for tmp_mp4, tmp_jpg, final_mp4, final_jpg in staged:
            try:
                os.replace(tmp_mp4, final_mp4)
                os.replace(tmp_jpg, final_jpg)
            except OSError as exc:
                print(f"error: failed placing {final_mp4.name}: {exc}", file=err_stream, flush=True)
                return EXIT_FAULTS
    finally:
        for tmp_mp4, tmp_jpg, _final_mp4, _final_jpg in staged:
            for tmp in (tmp_mp4, tmp_jpg):
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError as exc:
                        print(f"warning: could not remove temp file {tmp.name}: {exc}", file=err_stream, flush=True)
        if created_dir and previews_dir.is_dir():
            try:
                if not any(previews_dir.iterdir()):
                    previews_dir.rmdir()
            except OSError as exc:
                print(f"warning: could not remove empty folder {previews_dir}: {exc}", file=err_stream, flush=True)

    expected = {f"{clip.name}.mp4" for clip in clips} | {f"{clip.name}.jpg" for clip in clips}
    for entry in sorted(previews_dir.iterdir(), key=lambda p: p.name):
        if entry.name in expected or entry.is_symlink() or not entry.is_file():
            continue
        if not _is_owned_preview_file(entry.name):
            continue
        if os.path.normcase(str(Path(os.path.realpath(str(entry))).parent)) != previews_real:
            continue
        entry.unlink()

    faults = check_previews(clips, previews_dir)
    if faults:
        for line in faults:
            print(line, file=out_stream, flush=True)
        return EXIT_FAULTS

    print(f"ok: cut {len(clips)} preview clips into {previews_dir}", file=out_stream, flush=True)
    return EXIT_OK


def cut_stills(
    clips: list[ClipSpec],
    previews_dir: Path = PREVIEWS_DIR,
    *,
    ffmpeg: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    err_stream=None,
    out_stream=None,
) -> int:
    """Re-extract stills from existing .mp4 clips in previews_dir without touching any .mp4."""
    err_stream = err_stream or sys.stderr
    out_stream = out_stream or sys.stdout

    for clip in clips:
        _validate_clip_name(clip.name)
        if not _is_number(clip.still_at) or clip.still_at < 0 or clip.still_at >= clip.length:
            raise ValueError(f"still_at {clip.still_at!r} must be a number in [0, {clip.length})")
        _validate_covers(clip.covers)

    ffmpeg_bin = ffmpeg if ffmpeg is not None else shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("error: ffmpeg not found on PATH", file=err_stream, flush=True)
        return EXIT_REFUSED

    previews_dir = Path(previews_dir)
    if not previews_dir.is_dir():
        print(f"error: previews folder does not exist: {previews_dir}", file=err_stream, flush=True)
        return EXIT_REFUSED

    missing_clips = sorted(
        f"{clip.name}.mp4" for clip in clips if not _safe_child(previews_dir, f"{clip.name}.mp4").is_file()
    )
    if missing_clips:
        names = ", ".join(missing_clips)
        print(f"error: missing preview clip(s) in {previews_dir}: {names}", file=err_stream, flush=True)
        return EXIT_REFUSED

    try:
        for clip in clips:
            _holds_whole_stage(clip, previews_dir, stays=True)
    except ValueError as exc:
        print(f"error: {exc}", file=err_stream, flush=True)
        return EXIT_REFUSED

    pid = os.getpid()
    staged: list[tuple[Path, Path]] = []
    try:
        for clip in clips:
            tmp_jpg_name = f".tmp-{clip.name}-{pid}.jpg"
            tmp_jpg = _safe_child(previews_dir, tmp_jpg_name)
            final_jpg = _safe_child(previews_dir, f"{clip.name}.jpg")
            staged.append((tmp_jpg, final_jpg))
            try:
                _run_ffmpeg(
                    still_ffmpeg_args(clip, previews_dir, ffmpeg=ffmpeg_bin, output_name=tmp_jpg_name),
                    runner,
                )
            except FileNotFoundError as exc:
                print(f"error: ffmpeg not found: {exc}", file=err_stream, flush=True)
                return EXIT_REFUSED
            except (OSError, RuntimeError) as exc:
                print(f"error: failed extracting still for {clip.name}: {exc}", file=err_stream, flush=True)
                return EXIT_FAULTS

        for tmp_jpg, final_jpg in staged:
            try:
                os.replace(tmp_jpg, final_jpg)
            except OSError as exc:
                print(f"error: failed placing {final_jpg.name}: {exc}", file=err_stream, flush=True)
                return EXIT_FAULTS
    finally:
        for tmp_jpg, _final_jpg in staged:
            if tmp_jpg.exists():
                try:
                    tmp_jpg.unlink()
                except OSError as exc:
                    print(f"warning: could not remove temp file {tmp_jpg.name}: {exc}", file=err_stream, flush=True)

    faults = check_previews(clips, previews_dir)
    if faults:
        for line in faults:
            print(line, file=out_stream, flush=True)
        return EXIT_FAULTS

    print(f"ok: wrote {len(clips)} preview stills in {previews_dir}", file=out_stream, flush=True)
    return EXIT_OK


def _holds_whole_stage(clip: ClipSpec, previews_dir: Path, *, stays: bool) -> bool:
    """True when the clip's MP4 holds the whole stage, False when it holds only the clip's crop. Raises ValueError for
    any other picture: its place on the stage is not known. An MP4 that `stays` as it is must hold its crop."""
    name = f"{clip.name}.mp4"
    try:
        picture = mp4_picture_size(_safe_child(previews_dir, name).read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"{name}: picture size unreadable ({exc})") from exc
    if picture == clip.crop[2:]:
        return clip.crop == STAGE
    if picture != STAGE[2:]:
        raise ValueError(f"{name}: picture {picture[0]}x{picture[1]} is neither the whole stage nor the clip's crop")
    if stays:
        raise ValueError(f"{name}: holds the whole stage, not the clip's crop; run --crop first")
    return True


def recover_previews(
    clips: list[ClipSpec],
    previews_dir: Path = PREVIEWS_DIR,
    *,
    ffmpeg: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    err_stream=None,
    out_stream=None,
    crop_only: bool = False,
) -> int:
    """Apply covers to existing .mp4 clips in place and re-extract all stills.

    With `crop_only` no cover is drawn: each clip that still holds the whole stage is cut down to its crop, its still
    comes from the same frame of the whole-stage clip, and every other file stays as it is."""
    err_stream = err_stream or sys.stderr
    out_stream = out_stream or sys.stdout

    for clip in clips:
        _validate_clip_name(clip.name)
        if not _is_number(clip.still_at) or clip.still_at < 0 or clip.still_at >= clip.length:
            raise ValueError(f"still_at {clip.still_at!r} must be a number in [0, {clip.length})")
        _validate_covers(clip.covers)

    ffmpeg_bin = ffmpeg if ffmpeg is not None else shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("error: ffmpeg not found on PATH", file=err_stream, flush=True)
        return EXIT_REFUSED

    previews_dir = Path(previews_dir)
    if not previews_dir.is_dir():
        print(f"error: previews folder does not exist: {previews_dir}", file=err_stream, flush=True)
        return EXIT_REFUSED

    missing_clips = sorted(
        f"{clip.name}.mp4" for clip in clips if not _safe_child(previews_dir, f"{clip.name}.mp4").is_file()
    )
    if missing_clips:
        names = ", ".join(missing_clips)
        print(f"error: missing preview clip(s) in {previews_dir}: {names}", file=err_stream, flush=True)
        return EXIT_REFUSED

    try:
        whole = {
            clip.name: _holds_whole_stage(clip, previews_dir, stays=not (crop_only or clip.covers))
            for clip in clips
        }
    except ValueError as exc:
        print(f"error: {exc}", file=err_stream, flush=True)
        return EXIT_REFUSED
    rewrite = [clip for clip in clips if whole[clip.name] and clip.crop != STAGE] if crop_only else clips

    pid = os.getpid()
    staged: list[tuple[Path | None, Path, Path, Path]] = []
    rewritten = 0
    try:
        for clip in rewrite:
            tmp_jpg_name = f".tmp-{clip.name}-{pid}.jpg"
            tmp_jpg = _safe_child(previews_dir, tmp_jpg_name)
            final_mp4 = _safe_child(previews_dir, f"{clip.name}.mp4")
            final_jpg = _safe_child(previews_dir, f"{clip.name}.jpg")
            tmp_mp4: Path | None = None
            still_input: str | None = None
            if crop_only or clip.covers:
                rewritten += 1
                tmp_mp4_name = f".tmp-{clip.name}-{pid}.mp4"
                tmp_mp4 = _safe_child(previews_dir, tmp_mp4_name)
                if not crop_only:
                    still_input = tmp_mp4_name
            staged.append((tmp_mp4, tmp_jpg, final_mp4, final_jpg))
            try:
                if tmp_mp4 is not None:
                    _run_ffmpeg(
                        recover_ffmpeg_args(
                            replace(clip, covers=()) if crop_only else clip,
                            previews_dir,
                            ffmpeg=ffmpeg_bin,
                            output_name=tmp_mp4.name,
                            cropped=not whole[clip.name],
                        ),
                        runner,
                    )
                _run_ffmpeg(
                    still_ffmpeg_args(
                        clip,
                        previews_dir,
                        ffmpeg=ffmpeg_bin,
                        input_name=still_input,
                        output_name=tmp_jpg_name,
                        whole_stage=crop_only,
                    ),
                    runner,
                )
            except FileNotFoundError as exc:
                print(f"error: ffmpeg not found: {exc}", file=err_stream, flush=True)
                return EXIT_REFUSED
            except (OSError, RuntimeError) as exc:
                print(f"error: failed recovering {clip.name}: {exc}", file=err_stream, flush=True)
                return EXIT_FAULTS

        for tmp_mp4, tmp_jpg, final_mp4, final_jpg in staged:
            target = final_mp4 if tmp_mp4 is not None else final_jpg
            try:
                if tmp_mp4 is not None:
                    os.replace(tmp_mp4, final_mp4)
                target = final_jpg
                os.replace(tmp_jpg, final_jpg)
            except OSError as exc:
                print(f"error: failed placing {target.name}: {exc}", file=err_stream, flush=True)
                return EXIT_FAULTS
    finally:
        for tmp_mp4, tmp_jpg, _final_mp4, _final_jpg in staged:
            for tmp in (tmp_mp4, tmp_jpg):
                if tmp is not None and tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError as exc:
                        print(f"warning: could not remove temp file {tmp.name}: {exc}", file=err_stream, flush=True)

    faults = check_previews(clips, previews_dir)
    if faults:
        for line in faults:
            print(line, file=out_stream, flush=True)
        return EXIT_FAULTS

    verb = "cropped" if crop_only else "recovered"
    print(
        f"ok: {verb} {rewritten} preview clips and wrote {len(rewrite)} stills in {previews_dir}",
        file=out_stream,
        flush=True,
    )
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    out_stream=None,
    err_stream=None,
    previews_dir: Path = PREVIEWS_DIR,
) -> int:
    out_stream = out_stream or sys.stdout
    err_stream = err_stream or sys.stderr

    parser = argparse.ArgumentParser(description="Cut and check Settings preview clips.")
    parser.add_argument(
        "--source",
        help="folder containing the source game recordings, or the one recording file itself (read-only)",
    )
    parser.add_argument("--stills", action="store_true", help="re-extract stills from existing clips in previews/")
    parser.add_argument(
        "--recover", action="store_true", help="apply covers to existing clips in place and re-extract stills"
    )
    parser.add_argument(
        "--crop", action="store_true", help="cut existing whole-stage clips and their stills down to their crop"
    )
    parser.add_argument("--check", action="store_true", help="check existing preview files without cutting")
    parser.add_argument("--list", dest="list_path", default=str(DEFAULT_LIST), help="path to preview_clips.json")
    args = parser.parse_args(argv)

    modes = sum(map(bool, (args.source, args.stills, args.recover, args.crop, args.check)))
    if modes != 1:
        print(
            "error: pass exactly one of --source <folder or file>, --stills, --recover, --crop or --check",
            file=err_stream,
            flush=True,
        )
        return EXIT_REFUSED

    try:
        clips = load_clips(Path(args.list_path))
    except ValueError as exc:
        print(f"error: {exc}", file=err_stream, flush=True)
        return EXIT_REFUSED

    if args.check:
        faults = check_previews(clips, Path(previews_dir))
        if faults:
            for line in faults:
                print(line, file=out_stream, flush=True)
            return EXIT_FAULTS
        print(f"ok: {len(clips)} preview clips verified in {previews_dir}", file=out_stream, flush=True)
        return EXIT_OK

    if args.stills:
        return cut_stills(clips, Path(previews_dir), out_stream=out_stream, err_stream=err_stream)

    if args.recover or args.crop:
        return recover_previews(
            clips, Path(previews_dir), out_stream=out_stream, err_stream=err_stream, crop_only=args.crop
        )

    source = Path(args.source)
    if not source.exists():
        print(f"error: source file or folder does not exist: {source}", file=err_stream, flush=True)
        return EXIT_REFUSED
    if source.is_file():
        names = sorted({clip.source for clip in clips})
        if len(names) != 1:
            print(
                f"error: the list names {len(names)} source files; pass the folder that holds them",
                file=err_stream,
                flush=True,
            )
            return EXIT_REFUSED
        try:
            real_name = _validate_source_name(source.name)
        except ValueError as exc:
            print(f"error: {exc}", file=err_stream, flush=True)
            return EXIT_REFUSED
        clips = [replace(clip, source=real_name) for clip in clips]
        source = source.parent
    return cut_previews(clips, source, Path(previews_dir), out_stream=out_stream, err_stream=err_stream)


if __name__ == "__main__":
    sys.exit(main())
