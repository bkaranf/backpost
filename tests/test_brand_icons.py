"""The product icons are the N3 logo exports.

The tests open the files the app loads (backpost.app.ICONS): the window and tray icon ICO.
"""
import hashlib
import io
import struct
from pathlib import Path

import pytest
from PIL import Image

from backpost import app as app_mod

# sha256 of the N3 logo export backpost.ico (docs/brand/logo/n3/export, read once: no test opens
# docs/). A new logo export changes this value in the same commit as the shipped icon.
# Spaces avoid the 64-hex secret-scan regex (same convention as tests/test_licence_wording.py).
N3_ICO_SHA256 = bytes.fromhex(
    "8720a7ee 7917b2c9 e0c41844 6d9c0dcd e05d5abe 74fbf0c8 612464e3 975df348"
).hex()


def _ico_frames(data: bytes) -> list[tuple[int, int, bytes]]:
    """(width, height, image bytes) for each ICONDIRENTRY; a 0 size byte means 256."""
    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    assert (reserved, kind) == (0, 1), "not an icon file"
    frames = []
    for i in range(count):
        w, h, _c, _r, _planes, _bpp, size, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
        assert offset + size <= len(data), f"frame {i} runs past the end of the file"
        frames.append((w or 256, h or 256, data[offset:offset + size]))
    return frames


def test_brand_ico_is_the_n3_logo_export():
    assert hashlib.sha256((app_mod.ICONS / "backpost.ico").read_bytes()).hexdigest() == N3_ICO_SHA256


def test_brand_ico_holds_small_and_large_frames_that_decode():
    data = (app_mod.ICONS / "backpost.ico").read_bytes()
    frames = _ico_frames(data)
    sizes = {w for w, _h, _b in frames}
    assert {16, 256} <= sizes, sizes  # the title bar's small frame and the taskbar/Alt-Tab large one
    for w, h, blob in frames:
        assert w == h, (w, h)
        if blob.startswith(b"\x89PNG"):
            with Image.open(io.BytesIO(blob)) as im:
                im.load()
                assert im.size == (w, h), (im.size, w, h)
        else:  # a BMP frame: header width and doubled height (image plus mask)
            hdr_w, hdr_h = struct.unpack_from("<ii", blob, 4)
            assert (hdr_w, hdr_h) == (w, 2 * h), (hdr_w, hdr_h, w, h)
    with Image.open(app_mod.ICONS / "backpost.ico") as im:  # PIL reads the whole icon as well
        im.load()


def test_tray_icon_hands_pystray_the_shipped_ico(monkeypatch):
    """The tray icon needs no Pillow. pystray's Windows backend writes the icon through serialized_image
    (image.save(file, format="ICO")) and loads that file; the file is the shipped logo .ico, byte for byte."""
    from pystray._util import serialized_image

    warned = []
    monkeypatch.setattr(app_mod, "warn", lambda *a, **k: warned.append(a))
    shipped = (app_mod.ICONS / "backpost.ico").read_bytes()
    tray = app_mod._tray_icon()
    with serialized_image(tray, "ICO") as path:
        written = Path(path).read_bytes()
    assert written == shipped and not warned, warned
    assert {16, 32} <= {w for w, _h, _b in _ico_frames(written)}  # the tray's small sizes are in the file
    with Image.open(io.BytesIO(written)) as im:
        im.load()
    with pytest.raises(ValueError):
        tray.save(io.BytesIO(), format="PNG")


@pytest.mark.parametrize("content", [None, b"not an icon"])
def test_tray_icon_falls_back_to_a_valid_placeholder(tmp_path, monkeypatch, content):
    """A missing or broken .ico logs one warning and gives a drawn 32 px icon; the app still gets a tray icon."""
    from pystray._util import serialized_image

    path = tmp_path / "backpost.ico"
    if content is not None:
        path.write_bytes(content)
    warned = []
    monkeypatch.setattr(app_mod, "warn", lambda *a, **k: warned.append(a))
    tray = app_mod._tray_icon(path)
    assert len(warned) == 1 and warned[0][2] == "tray icon", warned
    with serialized_image(tray, "ICO") as written:
        data = Path(written).read_bytes()
    frames = _ico_frames(data)
    assert [(w, h) for w, h, _b in frames] == [(32, 32)], frames
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        rgba = im.convert("RGBA")
    assert rgba.getpixel((0, 0)) == (255, 255, 255, 255)  # the white border
    assert rgba.getpixel((16, 16)) == (0x0D, 0x11, 0x17, 255)  # the dark square


