"""Extending a kept tracks GIF with new flights (#646).

- services.gif_blocks reads a GIF's frames and appends another GIF's frames
  in place of the last one, without decoding;
- a GIF extended with flights added after its own plays exactly as one
  drawn from scratch in the same palette: same frames, same durations, the
  regional pause before a new excursion included;
- anything else — a backfilled, removed or changed track, another key, a
  refresh, more frames than kept, a changed camera view, a missing or
  broken kept file — draws it all again, never an error.
"""

import io
import json
import os
import struct

import pytest
from PIL import Image, ImageDraw
from services import gif_blocks, tracks_gif_cache  # pyright: ignore[reportMissingImports]
from services.gif_blocks import GifFormatError  # pyright: ignore[reportMissingImports]
from services.upload_layout import (  # pyright: ignore[reportMissingImports]
    TRACKS_GIF_CACHE_DIRNAME,
)

# ── GIF blocks ────────────────────────────────────────────────────────────────


def _gif(colours: list[tuple[int, int, int]], size=(40, 30), **kwargs) -> bytes:
    """A GIF with one frame per colour, a square of it on grey."""
    frames = []
    for i, colour in enumerate(colours):
        img = Image.new("RGB", size, (120, 120, 120))
        ImageDraw.Draw(img).rectangle([i * 3, 2, i * 3 + 8, 12], fill=colour)
        frames.append(img.quantize(colors=16))
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        loop=0,
        duration=[100 * (i + 1) for i in range(len(frames))],
        optimize=True,
        **kwargs,
    )
    return buf.getvalue()


def _played(data: bytes) -> list[tuple[bytes, int]]:
    """Each frame as shown (RGB) with its duration."""
    with Image.open(io.BytesIO(data)) as img:
        frames = []
        for i in range(img.n_frames):
            img.seek(i)
            frames.append((img.convert("RGB").tobytes(), img.info["duration"]))
    return frames


def test_the_layout_finds_every_frame() -> None:
    data = _gif([(255, 0, 0), (0, 255, 0), (0, 0, 255)], comment=b"hello")
    found = gif_blocks.layout(data)
    assert found.size == (40, 30) and found.colour_table is not None
    assert len(found.frames) == 3 and all(f.gce is not None for f in found.frames)
    # The frames' blocks, in order, are the whole file after the header.
    first = found.frames[0].start
    rebuilt = data[:first] + b"".join(data[f.start : f.end] for f in found.frames)
    assert rebuilt + b";" == data


@pytest.mark.parametrize("same_palette", [True, False])
def test_the_last_frame_is_replaced(same_palette) -> None:
    kept = _gif([(255, 0, 0), (0, 255, 0), (9, 9, 9)])
    colours = [(0, 0, 255), (255, 255, 0)]
    tail = _gif(colours) if not same_palette else kept
    combined = gif_blocks.replace_last_frame(kept, tail, previous_delay_ms=1200)
    assert (
        gif_blocks.layout(combined).colour_table == gif_blocks.layout(kept).colour_table
    )
    played = _played(combined)
    expected = _played(kept)[:2] + _played(tail)
    assert [frame for frame, _ in played] == [frame for frame, _ in expected]
    assert [ms for _, ms in played] == [100, 1200] + [ms for _, ms in _played(tail)]


def test_a_tail_frame_without_its_own_table_gets_one() -> None:
    kept = _gif([(255, 0, 0), (0, 255, 0)])
    tail = _gif([(0, 0, 255), (255, 255, 0)])
    assert gif_blocks.layout(kept).colour_table != gif_blocks.layout(tail).colour_table
    combined = gif_blocks.replace_last_frame(kept, tail)
    first = gif_blocks.layout(combined).frames[1]
    assert combined[first.image + 9] & 0x80  # a local colour table now
    assert _played(combined)[1:] == _played(tail)


def _without_gce(data: bytes, index: int) -> bytes:
    frame = gif_blocks.layout(data).frames[index]
    assert frame.gce is not None
    return data[: frame.gce] + data[frame.gce + 8 :]


def test_broken_gifs_are_refused() -> None:
    good = _gif([(255, 0, 0), (0, 255, 0)])
    one_frame = _gif([(255, 0, 0)])
    lsd = good[:10] + bytes([good[10] & 0x7F]) + good[11:13]  # no colour table
    for broken in (
        b"PNG",
        good[:-1],  # no trailer
        lsd + b"\x21",  # an extension cut short
        lsd + b"\x21\xfe\x05ab",  # sub-blocks cut short
        lsd + b"\x2c\x00\x00",  # an image descriptor cut short
        lsd + b"\x99",  # not a block
    ):
        with pytest.raises(GifFormatError):
            gif_blocks.layout(broken)

    other_size = _gif([(255, 0, 0), (0, 255, 0)], size=(30, 40))
    partial = bytearray(good)
    first = gif_blocks.layout(good).frames[0]
    struct.pack_into("<H", partial, first.image + 1, 1)  # starts at x=1
    no_table = bytearray(_gif([(255, 0, 0), (0, 255, 0)]))
    no_table[10] &= 0x7F  # the global colour table flag
    no_table[13 : 13 + len(gif_blocks.layout(good).colour_table or b"")] = b""
    for kept, tail, delay in (
        (good, other_size, None),  # another size
        (one_frame, good, None),  # nothing to replace
        (good, bytes(partial), None),  # a tail starting with part of a frame
        (_without_gce(good, 0), good, 600),  # no delay to change
        (good, _without_gce(good, 1), None),  # an appended frame without delay
        (good, bytes(no_table), None),  # no colour table to give
    ):
        with pytest.raises(GifFormatError):
            gif_blocks.replace_last_frame(kept, tail, previous_delay_ms=delay)


# ── Extending the tracks GIF ──────────────────────────────────────────────────

_PLACES = [
    (4.0, 51.0),
    (4.3, 51.2),
    (4.1, 50.9),
    (4.4, 51.0),
    (1.0, 47.5),  # an excursion, far from the others
    (1.2, 47.6),
    (4.2, 51.1),
    (4.5, 51.3),
]


def _rows(count: int) -> list[dict]:
    rows = []
    for i, (lon, lat) in enumerate(_PLACES[:count]):
        rows.append(
            {
                "date": f"2024-0{i + 1}-01",
                "dep": "EBAW",
                "arr": "EBNM",
                "geojson": {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [
                            [lon, lat],
                            [lon + 0.2, lat + 0.1],
                            [lon + 0.1, lat - 0.15],
                        ],
                    },
                    "properties": {},
                },
            }
        )
    return rows


@pytest.fixture
def tiles(monkeypatch):
    """Map tiles that differ by place, without any download."""

    def tile(_source, z, x, y, _url, _cache_dir) -> bytes:
        img = Image.new("RGB", (256, 256), (200 + x % 50, 210 + y % 40, 190 + z))
        ImageDraw.Draw(img).rectangle([20, 40, 160, 90], fill=(170, 190 + x % 60, 220))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    monkeypatch.setattr("utils._fetch_tile_bytes", tile)


class Renders:
    """utils.render_tracks_gif for some rows, recording how it was called."""

    def __init__(self) -> None:
        self.resumed: list[dict | None] = []

    def __call__(self, rows: list[dict], high_res: bool = False):
        from utils import render_tracks_gif  # pyright: ignore[reportMissingImports]

        def render(resume):
            self.resumed.append(resume)
            return render_tracks_gif(rows, high_res=high_res, resume=resume)

        return render


def _get(folder, rows, renders, settings=None, **kwargs) -> bytes:
    return tracks_gif_cache.cached_gif(
        folder,
        "aircraft-1",
        "landscape-std",
        rows,
        settings or {"openaip_key": None},
        render=renders(rows),
        **kwargs,
    )


def _manifest(folder) -> tuple[str, dict]:
    owner = os.path.join(folder, TRACKS_GIF_CACHE_DIRNAME, "aircraft-1")
    (name,) = [n for n in os.listdir(owner) if n.endswith(".json")]
    path = os.path.join(owner, name)
    with open(path, encoding="utf-8") as fh:
        return path, json.load(fh)


def _drawn_whole(rows, palette, high_res=False) -> bytes:
    from utils import render_tracks_gif  # pyright: ignore[reportMissingImports]

    resume = {"tracks": 0, "palette": palette, "frames": [], "views": []}
    rendered = render_tracks_gif(rows, high_res=high_res, resume=resume)
    assert rendered is not None
    return rendered.data


@pytest.mark.parametrize("high_res", [False, True])
def test_an_extended_gif_plays_as_one_drawn_whole(app, tmp_path, tiles, high_res):
    folder = str(tmp_path)
    renders = Renders()
    with app.app_context():
        first = tracks_gif_cache.cached_gif(
            folder,
            "aircraft-1",
            "landscape-std",
            _rows(4),
            {},
            render=renders(_rows(4), high_res),
        )
        _path, kept = _manifest(folder)
        palette = kept["state"]["palette"]
        # Drawing it whole in its own palette gives the same GIF.
        assert _drawn_whole(_rows(4), palette, high_res) == first

        for count in (6, 8):  # an excursion first, then back home
            extended = tracks_gif_cache.cached_gif(
                folder,
                "aircraft-1",
                "landscape-std",
                _rows(count),
                {},
                render=renders(_rows(count), high_res),
            )
            whole = _drawn_whole(_rows(count), palette, high_res)
            assert _played(extended) == _played(whole)
            assert len(_played(extended)) == count + 1
    assert [resume and resume["tracks"] for resume in renders.resumed] == [None, 4, 6]
    durations = [ms for _, ms in _played(extended)]
    assert durations == [600, 600, 600, 1800, 600, 1800, 600, 600, 3000]
    with Image.open(io.BytesIO(extended)) as img:
        assert img.info["loop"] == 0
    # Kept for next time, with the time it was first drawn.
    _path, manifest = _manifest(folder)
    assert manifest["drawn"] == kept["drawn"] and len(manifest["tracks"]) == 8


def test_the_counter_shows_no_total(app, tmp_path, tiles, monkeypatch):
    import utils  # pyright: ignore[reportMissingImports]

    texts: list[str] = []
    real = ImageDraw.ImageDraw.text

    def text(self, xy, content, *args, **kwargs):
        texts.append(content)
        return real(self, xy, content, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", text)
    with app.app_context():
        utils.generate_tracks_gif(_rows(3))
    assert "1" in texts and "3" in texts
    assert not any(" / " in content for content in texts)


def test_new_tracks_without_a_route_only_change_the_final_frame(
    app, tmp_path, tiles
) -> None:
    rows = _rows(3)
    no_route = {**rows[0], "date": "2024-12-01", "geojson": None}
    renders = Renders()
    with app.app_context():
        _get(str(tmp_path), rows, renders)
        extended = _get(str(tmp_path), [*rows, no_route], renders)
        palette = _manifest(str(tmp_path))[1]["state"]["palette"]
        whole = _drawn_whole([*rows, no_route], palette)
    assert renders.resumed[-1] is not None
    assert _played(extended) == _played(whole) and len(_played(whole)) == 4


def _draws_whole(renders: Renders) -> bool:
    return renders.resumed[-1] is None


@pytest.mark.parametrize(
    "change",
    ["backfill", "removed", "changed", "settings", "refresh", "unchanged"],
)
def test_other_changes_draw_it_all_again(app, tmp_path, tiles, change) -> None:
    folder = str(tmp_path)
    renders = Renders()
    rows = _rows(4)
    with app.app_context():
        _get(folder, rows, renders)
        settings = None
        kwargs = {}
        if change == "backfill":
            rows = [{**rows[0], "date": "2023-01-01"}, *rows]
        elif change == "removed":
            rows = rows[:3]
        elif change == "changed":
            rows = [*rows[:2], {**rows[2], "arr": "ELLX"}, *rows[3:], *_rows(5)[4:]]
        elif change == "settings":
            rows = _rows(5)
            settings = {"openaip_key": "another"}
        elif change == "refresh":
            rows = _rows(5)
            kwargs = {"refresh": True}
        data = _get(folder, rows, renders, settings, **kwargs)
    assert data[:3] == b"GIF"
    if change == "unchanged":
        assert len(renders.resumed) == 1  # the kept one, as it was
    else:
        assert _draws_whole(renders) and len(renders.resumed) == 2
    assert len(_manifest(folder)[1]["tracks"]) == len(rows)


def test_more_frames_than_kept_draws_it_all_again(app, tmp_path, tiles, monkeypatch):
    monkeypatch.setattr("utils._GIF_MAX_FRAMES", 5)
    folder = str(tmp_path)
    renders = Renders()
    with app.app_context():
        _get(folder, _rows(4), renders)
        _get(folder, _rows(6), renders)
        # The extension was asked for, refused, and the GIF drawn whole —
        # with no state kept, since it samples its frames.
        assert renders.resumed[1] is not None and renders.resumed[2] is None
        owner = os.path.join(folder, TRACKS_GIF_CACHE_DIRNAME, "aircraft-1")
        assert [n for n in os.listdir(owner) if n.endswith(".json")] == []
        _get(folder, _rows(7), renders)
    assert renders.resumed[3] is None


def _break(folder: str, how: str) -> None:
    path, manifest = _manifest(folder)
    if how == "manifest":
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
    elif how == "gif-missing":
        os.remove(path.removesuffix(".json") + ".gif")
    elif how == "gif-broken":
        with open(path.removesuffix(".json") + ".gif", "wb") as fh:
            fh.write(b"GIF89a broken")
    else:
        if how == "old":
            manifest["drawn"] -= 31 * 86400
        elif how == "views":
            manifest["state"]["views"][1] = [0, 0, 1, 1]
        elif how == "frames":
            manifest["state"]["frames"] = [0]
        elif how == "version":
            manifest["version"] -= 1
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)


@pytest.mark.parametrize(
    "how",
    ["manifest", "gif-missing", "gif-broken", "old", "views", "frames", "version"],
)
def test_a_kept_gif_that_cannot_be_extended_is_drawn_again(
    app, tmp_path, tiles, how
) -> None:
    folder = str(tmp_path)
    renders = Renders()
    with app.app_context():
        _get(folder, _rows(4), renders)
        _break(folder, how)
        data = _get(folder, _rows(5), renders)
    assert data[:3] == b"GIF" and _draws_whole(renders)
    assert len(_played(data)) == 6
    assert len(_manifest(folder)[1]["tracks"]) == 5


def test_no_route_at_all_is_never_extended(app) -> None:
    from utils import render_tracks_gif  # pyright: ignore[reportMissingImports]

    with app.app_context():
        assert render_tracks_gif([], resume={"tracks": 1}) is None
        assert render_tracks_gif([]).state is None  # type: ignore[union-attr]


def test_only_the_new_frames_are_drawn(app, tmp_path, tiles, monkeypatch) -> None:
    import utils  # pyright: ignore[reportMissingImports]

    drawn: list[int] = []
    real = utils._build_gif_projection

    def counting(*args, **kwargs):
        drawn.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(utils, "_build_gif_projection", counting)
    renders = Renders()
    with app.app_context():
        _get(str(tmp_path), _rows(7), renders)
        assert len(drawn) == 8  # seven frames and the final one
        _get(str(tmp_path), _rows(8), renders)
    assert len(drawn) == 10  # the new frame and the final one
