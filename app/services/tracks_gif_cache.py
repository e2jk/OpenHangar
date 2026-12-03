"""Keep a rendered tracks GIF instead of rendering it on every download.

An aircraft's or a pilot's tracks GIF (utils.render_tracks_gif) takes
seconds to draw — ~4 s for 87 tracks with the map tiles cached, ~25 s
without. It is kept under upload_layout.TRACKS_GIF_CACHE_DIRNAME, one file
per owner ("aircraft-12", "pilot-3") and variant (orientation and quality),
named after a hash of everything it was drawn from: the tracks with their
dates and airfields, the settings (the OpenAIP key adds the aeronautical
layer) and RENDER_VERSION. Another name — a new, changed or removed track,
or a changed key — means that GIF is drawn again and the old files for that
variant are deleted.

Mostly, though, a new flight only comes after the others. A manifest next
to the kept GIF (same name, .json) lists what it was drawn from, track by
track, and what the renderer needs to go on (its palette, frames and
camera views). When the tracks are the kept ones followed by new ones, the
renderer draws only the new frames and the final "all tracks" one, and
they replace the kept GIF's final frame (services.gif_blocks) — unless the
renderer says it can't (render returns None), and it is all drawn again.

A GIF first drawn more than MAX_AGE_DAYS ago is drawn again, to pick up map
updates (an extended GIF keeps its first drawing's time), and the daily job
deletes old files (cleanup_stale_gifs). Never backed up: it can always be
drawn again.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from services.gif_blocks import (  # pyright: ignore[reportMissingImports]
    replace_last_frame,
)
from services.upload_layout import (  # pyright: ignore[reportMissingImports]
    TRACKS_GIF_CACHE_DIRNAME,
)

log = logging.getLogger(__name__)

# Bump when render_tracks_gif draws differently, so kept GIFs are redrawn.
RENDER_VERSION = 9
MAX_AGE_DAYS = 30


class RenderedGif(NamedTuple):
    """What render() gives: the GIF — or, when extending, only its new
    frames, the final one last — and what to keep for the next extension
    (None: it is never extended). *previous_delay_ms*, when extending, is
    the new delay of the kept GIF's last frame before them."""

    data: bytes
    state: dict[str, Any] | None = None
    previous_delay_ms: int | None = None


# Given None, draw the whole GIF. Given the kept state plus "tracks" (how
# many tracks it was drawn from), draw only what comes after them — or
# return None when that can't be done.
Render = Callable[[dict[str, Any] | None], RenderedGif | None]


def _hash(value: Any) -> str:
    blob = json.dumps([RENDER_VERSION, value], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def _write(path: str, data: bytes, drawn: float) -> None:
    tmp = f"{path}.{os.getpid()}.part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.utime(tmp, (drawn, drawn))
    os.replace(tmp, path)


def _kept_files(folder: str, variant: str, extension: str) -> list[str]:
    return glob.glob(os.path.join(glob.escape(folder), f"{variant}-*.{extension}"))


def _extended(
    folder: str, variant: str, tracks: list[str], settings: str, render: Render
) -> tuple[bytes, dict[str, Any]] | None:
    """The kept GIF followed by frames for the tracks added after its own,
    when it can be extended."""
    for manifest_path in _kept_files(folder, variant, "json"):
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        kept_tracks = manifest["tracks"]
        if (
            manifest["version"] != RENDER_VERSION
            or manifest["settings"] != settings
            or time.time() - manifest["drawn"] >= MAX_AGE_DAYS * 86400
            or not 0 < len(kept_tracks) < len(tracks)
            or tracks[: len(kept_tracks)] != kept_tracks
        ):
            continue
        rendered = render({**manifest["state"], "tracks": len(kept_tracks)})
        if rendered is None:
            continue
        with open(manifest_path.removesuffix(".json") + ".gif", "rb") as fh:
            kept = fh.read()
        data = replace_last_frame(
            kept, rendered.data, previous_delay_ms=rendered.previous_delay_ms
        )
        return data, {**manifest, "tracks": tracks, "state": rendered.state}
    return None


def cached_gif(
    upload_folder: str,
    owner: str,
    variant: str,
    tracks: Sequence[Any],
    settings: Any,
    *,
    render: Render,
    refresh: bool = False,
) -> bytes:
    """The GIF drawn from *tracks* (oldest first) with *settings* for
    *owner*'s *variant*: the kept one when it is there and recent, else the
    kept one extended with the new tracks, else ``render(None)``'s — kept
    for next time. *refresh* always draws it all again."""
    folder = os.path.join(upload_folder, TRACKS_GIF_CACHE_DIRNAME, owner)
    track_hashes = [_hash(track)[:16] for track in tracks]
    settings_hash = _hash(settings)
    name = f"{variant}-{_hash([settings_hash, track_hashes])}"
    path = os.path.join(folder, f"{name}.gif")
    try:
        if not refresh and time.time() - os.path.getmtime(path) < MAX_AGE_DAYS * 86400:
            with open(path, "rb") as fh:
                return fh.read()
    except OSError:
        pass  # not kept yet (or unreadable): draw it

    found = None
    if not refresh:
        try:
            found = _extended(folder, variant, track_hashes, settings_hash, render)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # A missing, unreadable or unexpected kept file: draw it all.
            log.info("Could not extend the tracks GIF %s: %s", name, exc)
    if found is not None:
        data, manifest = found
    else:
        rendered = render(None)
        assert rendered is not None  # render(None) always draws the GIF
        data = rendered.data
        manifest = {
            "version": RENDER_VERSION,
            "settings": settings_hash,
            "tracks": track_hashes,
            "drawn": time.time(),
            "state": rendered.state,
        }
    try:
        os.makedirs(folder, exist_ok=True)
        _write(path, data, manifest["drawn"])
        if manifest["state"] is not None:
            _write(
                os.path.join(folder, f"{name}.json"),
                json.dumps(manifest, separators=(",", ":")).encode(),
                manifest["drawn"],
            )
        for old in _kept_files(folder, variant, "gif") + _kept_files(
            folder, variant, "json"
        ):
            if os.path.splitext(os.path.basename(old))[0] != name:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(old)
    except OSError as exc:  # a full or read-only disk: just don't keep it
        log.debug("Could not keep the tracks GIF %s: %s", path, exc)
    return data


def cleanup_stale_gifs(upload_folder: str) -> int:
    """Delete kept GIFs (and their manifests) first drawn more than
    MAX_AGE_DAYS ago (the daily job): ones nobody downloaded again since, an
    aircraft's long deleted included. Returns how many files were deleted."""
    cutoff = time.time() - MAX_AGE_DAYS * 86400
    root = os.path.join(upload_folder, TRACKS_GIF_CACHE_DIRNAME)
    removed = 0
    for path in glob.glob(os.path.join(glob.escape(root), "*", "*")):
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except FileNotFoundError:
            continue  # replaced meanwhile by a fresh render
    for folder in glob.glob(os.path.join(glob.escape(root), "*")):
        with contextlib.suppress(OSError):
            os.rmdir(folder)  # only when empty
    if removed:
        log.info("Removed %d stale tracks GIF(s)", removed)
    return removed
