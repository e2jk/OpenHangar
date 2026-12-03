"""Read a GIF's block layout and append frames to it without decoding.

Extending a kept tracks GIF (services.tracks_gif_cache) needs no pixels:
a GIF is a header, a logical screen descriptor and its global colour table,
then a sequence of blocks — extensions (the NETSCAPE2.0 loop, a Graphics
Control Extension holding a frame's delay, comments) and images (a
descriptor, an optional local colour table and LZW data in sub-blocks) —
ended by a trailer. ``layout`` finds where each frame's blocks are;
``replace_last_frame`` drops the kept GIF's last frame and appends the
frames of another GIF of the same size, copied byte for byte.
"""

from __future__ import annotations

import struct
from typing import NamedTuple

_EXTENSION = 0x21
_IMAGE = 0x2C
_TRAILER = 0x3B
_GCE_LABEL = 0xF9
_COLOUR_TABLE_FLAG = 0x80
_INTERLACE_FLAG = 0x40


class GifFormatError(ValueError):
    """Not a GIF this module can splice."""


class Frame(NamedTuple):
    start: int  # its Graphics Control Extension, else its image descriptor
    gce: int | None  # offset of its Graphics Control Extension, if any
    image: int  # offset of its image descriptor
    end: int  # just after its image data


class Layout(NamedTuple):
    size: tuple[int, int]
    colour_table: bytes | None  # the global colour table
    colour_bits: int  # its size field: 2 ** (bits + 1) entries
    frames: list[Frame]


def _sub_blocks(data: bytes, pos: int) -> int:
    """Offset just after the data sub-blocks starting at *pos*."""
    while True:
        if pos >= len(data):
            raise GifFormatError("Truncated data sub-blocks")
        size = data[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size


def _table_length(packed: int) -> int:
    return 3 * 2 ** ((packed & 0x07) + 1) if packed & _COLOUR_TABLE_FLAG else 0


def layout(data: bytes) -> Layout:
    """Where the frames of the GIF *data* are."""
    if data[:6] not in (b"GIF87a", b"GIF89a") or len(data) < 13:
        raise GifFormatError("Not a GIF")
    width, height, packed = struct.unpack_from("<HHB", data, 6)
    pos = 13 + _table_length(packed)
    colour_table = data[13:pos] if packed & _COLOUR_TABLE_FLAG else None
    frames: list[Frame] = []
    gce: int | None = None
    while True:
        if pos >= len(data):
            raise GifFormatError("No trailer")
        kind = data[pos]
        if kind == _TRAILER:
            break
        if kind == _EXTENSION:
            if pos + 1 >= len(data):
                raise GifFormatError("Truncated extension")
            if data[pos + 1] == _GCE_LABEL:
                gce = pos
            pos = _sub_blocks(data, pos + 2)
        elif kind == _IMAGE:
            if pos + 11 > len(data):
                raise GifFormatError("Truncated image descriptor")
            image = pos
            pos += 10 + _table_length(data[pos + 9])
            pos = _sub_blocks(data, pos + 1)  # after the LZW minimum code size
            frames.append(Frame(image if gce is None else gce, gce, image, pos))
            gce = None
        else:
            raise GifFormatError(f"Unknown block 0x{kind:02x} at {pos}")
    return Layout((width, height), colour_table, packed & 0x07, frames)


def replace_last_frame(
    kept: bytes, tail: bytes, *, previous_delay_ms: int | None = None
) -> bytes:
    """*kept* without its last frame, followed by every frame of *tail*.

    *tail*'s first frame must cover the whole canvas, as a GIF's first frame
    does: the frames after it are drawn on top of it as they are in *tail*.
    When *tail* has another global colour table, its frames that use it get
    it as their local one. *previous_delay_ms*, when given, becomes the
    delay of the frame now before *tail*'s first one."""
    old = layout(kept)
    new = layout(tail)
    if old.size != new.size:
        raise GifFormatError("The GIFs differ in size")
    if len(old.frames) < 2 or not new.frames:
        raise GifFormatError("Nothing to replace or to append")
    first = new.frames[0]
    if struct.unpack_from("<HHHH", tail, first.image + 1) != (0, 0, *new.size):
        raise GifFormatError("The appended frames don't start with a full frame")
    out = bytearray(kept[: old.frames[-1].start])
    if previous_delay_ms is not None:
        gce = old.frames[-2].gce
        if gce is None:
            raise GifFormatError("The previous frame has no delay to change")
        struct.pack_into("<H", out, gce + 4, previous_delay_ms // 10)
    for frame in new.frames:
        if frame.gce is None:
            raise GifFormatError("An appended frame has no delay")
        blocks = bytearray(tail[frame.start : frame.end])
        packed = tail[frame.image + 9]
        if not packed & _COLOUR_TABLE_FLAG and new.colour_table != old.colour_table:
            if new.colour_table is None:
                raise GifFormatError("An appended frame has no colour table")
            at = frame.image - frame.start + 9
            blocks[at] = (
                (packed & _INTERLACE_FLAG) | _COLOUR_TABLE_FLAG | new.colour_bits
            )
            blocks[at + 1 : at + 1] = new.colour_table
        out += blocks
    out.append(_TRAILER)
    return bytes(out)
