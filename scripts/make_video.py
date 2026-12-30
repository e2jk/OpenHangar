#!/usr/bin/env python3
"""
Make the presentation video of OpenHangar in one language.

Reads docs/video/manifest.yml (the scenes) and docs/video/narration/<lang>.toml
(the words), then:

  1. turns each sentence into sound with the chosen voice;
  2. films each scene in a headless browser for as long as its sentences last;
  3. joins everything into docs/video/out/<lang>/openhangar-<lang>.mp4, with
     subtitles (.srt) and the text to paste on YouTube (.txt) next to it.

The pages come from a throwaway server this script starts itself, in a
temporary folder, with the seeded demo data. There is deliberately no option to
film another instance: a development server may hold a copy of real data.

Requirements: requirements/dev.txt, `playwright install chromium`, ffmpeg.
Guide: docs/video/README.md

Usage:
    python scripts/make_video.py --lang en                  # silent draft
    python scripts/make_video.py --lang en --voice espeak
    python scripts/make_video.py --lang en --plan           # only the timing
    python scripts/make_video.py --check                    # do the pages still work?
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
VIDEO_DIR = REPO_ROOT / "docs" / "video"
SCREENSHOTS_MANIFEST = REPO_ROOT / "docs" / "screenshots" / "manifest.yml"
SEED_TRACKS = REPO_ROOT / "app" / "data" / "seed_tracks.json"
LOGO = REPO_ROOT / "app" / "static" / "icons" / "icon.svg"
ICONS = REPO_ROOT / "app" / "static" / "vendor" / "bootstrap-icons" / "font"
DEMO_URL = "https://openhangar-demo.devolenvol.eu/"
OPENAIP_KEY = "OPENHANGAR_OPENAIP_API_KEY"
SOURCE_URL = "https://github.com/e2jk/OpenHangar"

FPS = 25
SAMPLE_RATE = 48000
# As loud as other videos: YouTube turns loud sound down, but not quiet sound up.
LOUDNESS = "loudnorm=I=-15:TP=-1.5:LRA=11"
# "--voice published": the voice the manifest chose for that language.
PUBLISHED = "published"

# How fast a voice speaks, to plan a video before there is one.
CHARACTERS_PER_SECOND = 15.0
SUBTITLE_LINE = 42
SCROLL_MS = 1200
FFMPEG_TIMEOUT = 180  # seconds; each step normally takes a few


# ── The plan: what is said and shown, and when ────────────────────────────────


@dataclass
class Cue:
    """A sentence, placed on the video's clock (seconds)."""

    text: str
    start: float
    length: float


@dataclass
class Scene:
    id: str
    start: float
    length: float
    spec: dict[str, Any]
    words: dict[str, Any]
    cues: list[Cue] = field(default_factory=list)


def load_manifest(path: Path = VIDEO_DIR / "manifest.yml") -> dict[str, Any]:
    manifest: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return manifest


def load_narration(lang: str, folder: Path = VIDEO_DIR / "narration") -> dict[str, Any]:
    return tomllib.loads((folder / f"{lang}.toml").read_text(encoding="utf-8"))


def estimated_seconds(sentence: str) -> float:
    return max(1.0, len(sentence) / CHARACTERS_PER_SECOND)


def plan(
    manifest: dict[str, Any],
    narration: dict[str, Any],
    seconds_of: Callable[[str], float] = estimated_seconds,
) -> list[Scene]:
    """Place every scene and sentence, each scene lasting as long as its words.

    Scenes last a whole number of frames, so that sound and picture stay
    together however many scenes there are.
    """
    pause = manifest["pause"]
    scenes: list[Scene] = []
    clock = 0.0
    for spec in manifest["scenes"]:
        words = narration["scenes"][spec["id"]]
        cues: list[Cue] = []
        at = clock + pause["before"]
        for sentence in words["say"]:
            length = seconds_of(sentence)
            cues.append(Cue(sentence, at, length))
            at += length + pause["between"]
        end = at - pause["between"] + pause["after"]
        length = max(end - clock, spec.get("at_least", 0))
        frames = round(length * FPS)
        scenes.append(Scene(spec["id"], clock, frames / FPS, spec, words, cues))
        clock += frames / FPS
    return scenes


def total_seconds(scenes: list[Scene]) -> float:
    return scenes[-1].start + scenes[-1].length


# ── Subtitles and the text for YouTube ────────────────────────────────────────


def _timestamp(seconds: float) -> str:
    ms = round(seconds * 1000)
    return (
        f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    )


def _break_cost(before: str, after: str) -> float:
    """How badly a text reads when broken between these two pieces: best after
    a punctuation mark, worst after a short word ("and", "de"), and better
    when both pieces are about as long."""
    last = before.rsplit(" ", 1)[-1]
    if last[-1] in ".:;?!":
        cost = 0
    elif last[-1] == ",":
        cost = 14
    else:
        cost = 45 if len(last) <= 3 else 30
    return cost + abs(len(before) - len(after)) / 2


def _best_break(text: str, fits: Callable[[str], bool]) -> tuple[str, str] | None:
    """The best place to break a text in two pieces that both fit, if any.
    Only at plain spaces: French puts a no-break one before ":" or "?"."""
    words = text.split(" ")
    pairs = [(" ".join(words[:i]), " ".join(words[i:])) for i in range(1, len(words))]
    pairs = [pair for pair in pairs if fits(pair[0]) and fits(pair[1])]
    return min(pairs, key=lambda pair: _break_cost(*pair)) if pairs else None


def subtitle_lines(text: str) -> list[str] | None:
    """The text on one or two lines, or None if it needs more."""
    if len(text) <= SUBTITLE_LINE:
        return [text]
    pair = _best_break(text, lambda piece: len(piece) <= SUBTITLE_LINE)
    return list(pair) if pair else None


def subtitle_parts(text: str) -> list[list[str]]:
    """A text as few subtitles of at most two lines, but never with a sentence
    ending in the middle of a line when it can have a subtitle of its own.

    A text can say itself where to break: " / " for a new line, " // " for a
    new subtitle. Then nothing else is broken."""
    if " / " in text or " // " in text:
        parts = [part.split(" / ") for part in text.split(" // ")]
        if any(len(p) > 2 or max(map(len, p)) > SUBTITLE_LINE for p in parts):
            raise ValueError(f"A subtitle is too long: {text!r}")
        return parts
    lines = subtitle_lines(text)
    if lines:
        ends = [end.start() for end in re.finditer(r"(?<=[.:;?!]) ", text)]
        ends = [i for i in ends if min(i, len(text) - i) >= 20 and i != len(lines[0])]
        if len(lines) == 1 or not ends:
            return [lines]
        return subtitle_parts(text[: ends[0]]) + subtitle_parts(text[ends[0] + 1 :])
    pair = _best_break(text, lambda piece: subtitle_lines(piece) is not None)
    if pair is None:  # more than two subtitles: halve it, then look again
        pair = _best_break(text, lambda piece: len(piece) < len(text) * 0.7)
    if pair is None:
        raise ValueError(f"No place to break this subtitle: {text!r}")
    return subtitle_parts(pair[0]) + subtitle_parts(pair[1])


def subtitles(scenes: list[Scene]) -> str:
    """SubRip text: at most two lines at a time, a long sentence shared out
    over several subtitles in proportion to their length."""
    blocks: list[str] = []
    for cue in (cue for scene in scenes for cue in scene.cues):
        parts = subtitle_parts(cue.text)
        sizes = [sum(map(len, part)) for part in parts]
        start = cue.start
        for part, size in zip(parts, sizes, strict=True):
            end = start + cue.length * size / sum(sizes)
            blocks.append(
                f"{len(blocks) + 1}\n{_timestamp(start)} --> {_timestamp(end)}\n"
                + "\n".join(part)
                + "\n"
            )
            start = end
    return "\n".join(blocks)


def youtube_text(narration: dict[str, Any]) -> str:
    labels = narration["labels"]
    return (
        f"{narration['title']}\n\n{narration['description']}\n\n"
        f"{labels['demo']}: {DEMO_URL}\n{labels['source']}: {SOURCE_URL}\n\n"
        f"{labels['note']}\n© OpenStreetMap contributors, © OpenAIP\n"
    )


# ── Sound ─────────────────────────────────────────────────────────────────────


def voice_command(
    voice: dict[str, Any], lang: str, text_file: Path, out: Path
) -> list[str]:
    values = {
        "{voice}": voice["languages"][lang],
        "{lang}": lang,
        "{words}": text_file.read_text(encoding="utf-8"),
        "{text}": str(text_file),
        "{out}": str(out),
    }
    # In one pass: the words themselves are never searched for a placeholder.
    names = re.compile("|".join(map(re.escape, values)))
    return [
        names.sub(lambda m: values[m[0]], os.path.expandvars(part))
        for part in voice["command"]
    ]


def choose_voice(
    manifest: dict[str, Any], name: str | None, lang: str
) -> dict[str, Any] | None:
    """The voice asked for; "published" is the one chosen for that language."""
    if name is None:
        return None
    if name == PUBLISHED:
        name = manifest["published"][lang]
    voice: dict[str, Any] = manifest["voices"][name]
    if lang not in voice["languages"]:
        raise ValueError(f"the voice {name} has no entry for {lang} in the manifest")
    return voice


def missing_for(voice: dict[str, Any]) -> list[str]:
    """What the voice's command needs and this computer doesn't have."""
    program, *arguments = voice["command"]
    missing = [] if shutil.which(program) else [program]
    names = re.findall(r"\$(\w+)", " ".join(arguments))
    return missing + [f"${n}" for n in dict.fromkeys(names) if n not in os.environ]


def _ffmpeg(*args: str | Path) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
        check=True,
        timeout=FFMPEG_TIMEOUT,
    )


def words_to_speak(sentence: str, say_as: dict[str, str]) -> str:
    """A sentence as the voice gets it: without the subtitle breaks, and with the
    spoken form of abbreviations. The subtitles keep the written form."""
    sentence = re.sub(r" //? ", " ", sentence)
    for written, spoken in say_as.items():
        # A spoken form ending in a full stop also ends the sentence.
        end = r"\.?" if spoken.endswith(".") else ""
        sentence = re.sub(rf"\b{re.escape(written)}\b{end}", spoken, sentence)
    # The narrow space French puts before ":" or "?" is for the eye.
    return sentence.replace("\u202f", " ")


class Speaker:
    """Speaks sentences into sound files, all brought to the same format."""

    def __init__(
        self, voice: dict[str, Any], lang: str, say_as: dict[str, str], folder: Path
    ) -> None:
        self.voice, self.lang, self.folder = voice, lang, folder
        self.say_as = say_as
        self.files: dict[str, Path] = {}

    def seconds_of(self, sentence: str) -> float:
        if sentence not in self.files:
            stem = self.folder / f"say-{len(self.files):03}"
            text_file, raw = stem.with_suffix(".txt"), stem.with_suffix(".raw.wav")
            words = words_to_speak(sentence, self.say_as)
            text_file.write_text(words, encoding="utf-8")
            subprocess.run(
                voice_command(self.voice, self.lang, text_file, raw), check=True
            )
            wav = stem.with_suffix(".wav")
            _ffmpeg("-i", raw, "-ac", "1", "-ar", str(SAMPLE_RATE), wav)
            self.files[sentence] = wav
        with wave.open(str(self.files[sentence])) as sound:
            return sound.getnframes() / SAMPLE_RATE


def write_soundtrack(scenes: list[Scene], files: dict[str, Path], out: Path) -> None:
    """One sound file as long as the video, each sentence at its time; silent
    where `files` has no sound for it."""
    samples = bytearray(2 * round(total_seconds(scenes) * SAMPLE_RATE))
    for cue in (cue for scene in scenes for cue in scene.cues):
        if cue.text in files:
            with wave.open(str(files[cue.text])) as sound:
                data = sound.readframes(sound.getnframes())
            first = 2 * round(cue.start * SAMPLE_RATE)
            samples[first : first + len(data)] = data
    with wave.open(str(out), "wb") as track:
        track.setnchannels(1)
        track.setsampwidth(2)
        track.setframerate(SAMPLE_RATE)
        track.writeframes(bytes(samples))


# ── Things to film ────────────────────────────────────────────────────────────


def gpx_of_seed_track(track: dict[str, Any], takeoff: datetime) -> str:
    """A seeded flight as the GPX file a GPS would have recorded."""
    points = track["coordinates"]
    step = track["flight_time_h"] * 3600 / (len(points) - 1)
    rows = []
    for i, (lon, lat, *rest) in enumerate(points):
        when = (takeoff + timedelta(seconds=round(i * step))).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        ele = f"<ele>{rest[0]}</ele>" if rest else ""
        rows.append(f'<trkpt lat="{lat}" lon="{lon}">{ele}<time>{when}</time></trkpt>')
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="OpenHangar" '
        'xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>\n'
        + "\n".join(rows)
        + "\n</trkseg></trk></gpx>\n"
    )


# The route the aeroplane follows on a card, above and beside the words.
_ROUTE = "M -120 960 C 260 900 220 180 700 130 S 1560 60 2040 330"


def _icon_style(icons: list[str]) -> str:
    """The icon font, and only the icons used, inside the page itself."""
    css = (ICONS / "bootstrap-icons.min.css").read_text(encoding="utf-8")
    rules = []
    for icon in icons:
        found = re.search(rf"\.bi-{re.escape(icon)}::before\{{[^}}]*\}}", css)
        if not found:
            raise ValueError(f"No such icon: {icon}")
        rules.append(found.group())
    font = base64.b64encode((ICONS / "fonts" / "bootstrap-icons.woff2").read_bytes())
    return (
        "@font-face { font-family: icons; "
        f"src: url(data:font/woff2;base64,{font.decode()}); }}"
        ".bi::before { font-family: icons; font-style: normal; line-height: 1; }"
        + "".join(rules)
    )


def card_html(
    words: dict[str, Any], lang: str, scene: dict[str, Any], length: float
) -> str:
    """A title card. The scene's icons drift around the logo, then fly into it
    at `gather_at` (a share of the scene); without icons, an aeroplane crosses
    the card along a dashed route."""
    # The aeroplane alone, without the logo's dark square.
    drawing = re.sub(r"<rect[^>]*/>", "", LOGO.read_text(encoding="utf-8"))
    logo = base64.b64encode(drawing.encode()).decode()
    icons = scene.get("icons", [])
    gather = scene.get("gather_at", 0) * length
    moving = []
    for i, icon in enumerate(icons):
        angle = math.tau * (i + 0.5) / len(icons)
        moving.append(
            f'<div class="item" style="--x: {round(790 * math.cos(angle))}px; '
            f"--y: {round(410 * math.sin(angle))}px; "
            f'animation-delay: {0.3 + i * 0.12:.2f}s, {gather + i * 0.07:.2f}s">'
            f'<i class="bi bi-{icon}" style="animation-delay: -{i * 0.7:.1f}s"></i></div>'
        )
    if icons:
        style = _icon_style(icons)
        pulse = gather + 0.7
    else:
        style, pulse = "", 1.2
        moving.append(
            '<svg viewBox="0 0 1920 1080"><defs><mask id="flown"><path class="flown" '
            f'pathLength="1" d="{_ROUTE}"/></mask></defs>'
            f'<path class="route" mask="url(#flown)" d="{_ROUTE}"/></svg>'
            f'<img class="plane" alt="" src="data:image/svg+xml;base64,{logo}">'
        )
    return f"""<!DOCTYPE html><html lang="{lang}"><style>
      {style}
      body {{ margin: 0; height: 100vh; display: flex; flex-direction: column;
        align-items: center; justify-content: center; gap: 36px; color: #fff;
        background: radial-gradient(circle at 50% 38%, #213a60, #14233a 62%);
        font-family: "Liberation Sans", Arial, sans-serif; overflow: hidden; }}
      .logo {{ position: relative; width: 300px; height: 300px;
        border-radius: 50%; background: #14233a;
        animation: rise .9s ease-out both, pulse .7s ease-out {pulse:.2f}s; }}
      .logo img {{ width: 72%; margin: 14%; position: relative; }}
      .logo::before {{ content: ""; position: absolute; inset: 0; opacity: 0;
        border: 6px solid #ff6b35; border-radius: 50%;
        animation: ring 1.3s ease-out {pulse:.2f}s; }}
      h1 {{ font-size: 104px; margin: 0; animation: rise .9s ease-out .15s both; }}
      p {{ font-size: 46px; margin: 0; color: #ffb59a;
        animation: rise .9s ease-out .3s both; }}
      .item {{ position: absolute; left: 50%; top: 50%; width: 130px; height: 130px;
        margin: -65px; animation: appear .6s ease-out both,
        gather .8s cubic-bezier(.6, -.2, .8, .6) forwards; }}
      .item i {{ display: grid; place-items: center; width: 130px; height: 130px;
        border-radius: 28px; background: #2b4a78; color: #fff; font-size: 66px;
        animation: drift 5s ease-in-out infinite alternate; }}
      svg {{ position: absolute; inset: 0; }}
      path {{ fill: none; stroke: #ffb59a; stroke-width: 5; }}
      .route {{ stroke-dasharray: 18 16; opacity: .55; }}
      .flown {{ stroke: #fff; stroke-width: 20; stroke-dasharray: 1;
        animation: fly {length:.2f}s ease-in-out both; }}
      .plane {{ position: absolute; left: 0; top: 0; width: 110px;
        offset-path: path("{_ROUTE}");
        offset-rotate: auto 90deg; animation: along {length:.2f}s ease-in-out both; }}
      @keyframes rise {{ from {{ opacity: 0; transform: translateY(24px); }} }}
      @keyframes pulse {{ 40% {{ transform: scale(1.18); }} }}
      @keyframes ring {{ from {{ opacity: .9; }} to {{ opacity: 0; transform: scale(2.6); }} }}
      @keyframes appear {{
        from {{ opacity: 0; transform: translate(var(--x), var(--y)) scale(.4); }}
        to {{ opacity: 1; transform: translate(var(--x), var(--y)); }} }}
      @keyframes gather {{
        to {{ opacity: 0; transform: translate(0, -150px) scale(.15) rotate(50deg); }} }}
      @keyframes drift {{ from {{ transform: translate(-16px, 14px) rotate(-7deg); }}
        to {{ transform: translate(16px, -14px) rotate(7deg); }} }}
      @keyframes fly {{ from {{ stroke-dashoffset: 1; }} to {{ stroke-dashoffset: 0; }} }}
      @keyframes along {{ from {{ offset-distance: 0%; }} to {{ offset-distance: 100%; }} }}
      </style><body>{"".join(moving)}
      <div class="logo"><img alt="" src="data:image/svg+xml;base64,{logo}"></div>
      <h1>{html.escape(words["headline"])}</h1>
      <p>{html.escape(words["tagline"])}</p></body></html>"""


@contextlib.contextmanager
def seeded_server(folder: Path) -> Iterator[str]:
    """A server of its own, on a new database holding only the seeded data.

    The one setting it takes from outside is the optional OpenAIP key, for the
    aeronautical layer of the maps.
    """
    openaip_key = os.environ.get(OPENAIP_KEY, "")
    for name in [n for n in os.environ if n.startswith("OPENHANGAR_")]:
        del os.environ[name]
    os.environ.update(
        OPENHANGAR_ENV="development",
        OPENHANGAR_SECRET_KEY="presentation-video-throwaway-server-only",
        OPENHANGAR_DATABASE_URL=f"sqlite:///{folder / 'video.db'}",
        OPENHANGAR_UPLOAD_FOLDER=str(folder / "uploads"),
        OPENHANGAR_BACKUP_FOLDER=str(folder / "backups"),
        OPENHANGAR_SKIP_BACKGROUND_THREADS="1",
        OPENHANGAR_RATELIMIT_ENABLED="false",
    )
    sys.path.insert(0, str(REPO_ROOT / "app"))
    from dev_seed import seed  # pyright: ignore[reportMissingImports]
    from init import create_app  # pyright: ignore[reportMissingImports]
    from models import AppSetting, db  # pyright: ignore[reportMissingImports]
    from werkzeug.serving import WSGIRequestHandler, make_server

    class QuietHandler(WSGIRequestHandler):
        def log_request(self, code: Any = "-", size: Any = "-") -> None:
            """Say nothing about each request."""

    (folder / "uploads").mkdir()
    app = create_app()
    app.config.update(SESSION_COOKIE_SECURE=False)
    with app.app_context():
        db.create_all()
        with contextlib.redirect_stdout(None):
            seed()
        if openaip_key:
            db.session.merge(AppSetting(key="openaip_api_key", value=openaip_key))
            db.session.commit()

    # SQLite takes one writer at a time: answer one request after the other.
    lock, answer = threading.Lock(), app.wsgi_app

    def one_at_a_time(environ: Any, start_response: Any) -> Any:
        with lock:
            return answer(environ, start_response)

    app.wsgi_app = one_at_a_time
    server = make_server(
        "127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()


# ── Filming ───────────────────────────────────────────────────────────────────

_SCROLL_JS = """([target, ms]) => {
  const zoom = parseFloat(getComputedStyle(document.documentElement).zoom) || 1;
  const bar = document.querySelector('nav')?.getBoundingClientRect().height || 0;
  const from = window.scrollY;
  const top = target.getBoundingClientRect().top - bar * zoom - 40;
  const start = performance.now();
  const step = now => {
    const t = Math.min(1, (now - start) / ms);
    const eased = t < .5 ? 2 * t * t : 1 - (2 - 2 * t) ** 2 / 2;
    window.scrollTo({ top: from + top * eased, behavior: 'instant' });
    if (t < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}"""


def _act(page: Any, action: dict[str, Any], gpx: Path) -> None:
    if "scroll_to" in action:
        target = page.locator(action["scroll_to"]).first.element_handle()
        page.evaluate(_SCROLL_JS, [target, SCROLL_MS])
    elif "click" in action:
        page.locator(action["click"]).first.click()
    elif "select" in action:
        box = page.locator(action["select"])
        option = box.locator("option", has_text=action["option"]).first
        box.select_option(value=option.get_attribute("value"))
    elif "upload_track" in action:
        page.locator(action["upload_track"]).set_input_files(gpx)
    elif "wait_for" in action:
        page.locator(action["wait_for"]).first.wait_for()
    else:
        raise ValueError(f"Unknown action: {action}")


def film(
    scenes: list[Scene],
    manifest: dict[str, Any],
    lang: str,
    folder: Path,
    only_check: bool = False,
) -> list[Path]:
    """Film every scene into a clip of its own, a little longer than needed.

    With `only_check`, open every page and do every action without waiting or
    filming: quick, and enough to find a page or a button that changed.
    """
    import take_screenshots
    from playwright.sync_api import sync_playwright

    flight = manifest["flight"]
    hour, minute = map(int, flight["takeoff"].split(":"))
    yesterday = date.today() - timedelta(days=1)
    takeoff = datetime(
        yesterday.year, yesterday.month, yesterday.day, hour, minute, tzinfo=UTC
    )
    gpx = folder / "flight.gpx"
    gpx.write_text(
        gpx_of_seed_track(
            json.loads(SEED_TRACKS.read_text(encoding="utf-8"))[flight["track"]],
            takeoff,
        ),
        encoding="utf-8",
    )
    sign_in = yaml.safe_load(SCREENSHOTS_MANIFEST.read_text(encoding="utf-8"))["auth"]
    width, height = manifest["size"]
    # Map tiles without their fade-in: on film it looks like a flicker.
    style = (
        f"html {{ zoom: {manifest['zoom']}; }} "
        f"{', '.join(manifest['hide'])} {{ display: none !important; }} "
        ".leaflet-tile-loaded { opacity: 1 !important; }"
    )

    clips: list[Path] = []
    with seeded_server(folder) as base_url, sync_playwright() as playwright:
        # Date fields and the file button follow the browser's own language,
        # which only the full browser takes, and only from its environment.
        spoken = manifest["locales"][lang]
        browser = playwright.chromium.launch(
            channel="chromium",
            env={**os.environ, "LANGUAGE": spoken, "LC_ALL": f"{spoken}.UTF-8"},
        )
        context = browser.new_context(
            viewport={"width": width, "height": height},
            locale=spoken.replace("_", "-"),
            service_workers="block",
            bypass_csp=True,  # to enlarge the pages with a style of our own
        )
        page = context.new_page()
        page.set_default_timeout(15000)
        take_screenshots._login(page, base_url, sign_in[manifest["sign_in"]])
        page.goto(f"{base_url}/set-language/{lang}?next=/")
        shown = page.locator("html").get_attribute("lang")
        if shown != lang:
            raise RuntimeError(f"The application is in {shown!r}, not {lang!r}")

        found: dict[str, str] = {}

        def open_page(spec: dict[str, Any]) -> None:
            page.goto(take_screenshots._page_url(page, base_url, spec, found))
            page.add_style_tag(content=style + spec.get("style", ""))
            # Maps and charts measure themselves again at the new size.
            page.evaluate("window.dispatchEvent(new Event('resize'))")
            page.wait_for_load_state("networkidle")
            if "wait_for" in spec:
                page.locator(spec["wait_for"]).first.wait_for()

        for scene in scenes:
            if scene.spec.get("card"):
                page.goto("about:blank")
            else:
                open_page(scene.spec)
                if scene.spec.get("rehearse") and not only_check:
                    for action in scene.spec["before_filming"]:
                        _act(page, action, gpx)
                    page.wait_for_timeout(scene.length * 1000)
                    page.wait_for_load_state("networkidle")
                    open_page(scene.spec)
            for action in scene.spec.get("before_filming", []):
                _act(page, action, gpx)
            if "before_filming" in scene.spec:
                page.wait_for_timeout(500)  # let the page show the result
            if only_check:
                for action in scene.spec.get("actions", []):
                    _act(page, action, gpx)
                continue
            clip = folder / f"scene-{len(clips):02}.webm"
            page.screencast.start(
                path=clip, size={"width": width, "height": height}, quality=100
            )
            started = time.monotonic()
            if scene.spec.get("card"):
                page.set_content(card_html(scene.words, lang, scene.spec, scene.length))
            for action in scene.spec.get("actions", []):
                wait = action["at"] * scene.length - (time.monotonic() - started)
                page.wait_for_timeout(max(0, wait * 1000))
                _act(page, action, gpx)
            left = scene.length + 0.3 - (time.monotonic() - started)
            page.wait_for_timeout(max(0, left * 1000))
            page.screencast.stop()
            clips.append(clip)
            print(f"  filmed {scene.id} ({scene.length:.1f} s)")
        browser.close()
    return clips


def assemble(
    scenes: list[Scene],
    clips: list[Path],
    soundtrack: Path,
    transition: dict[str, Any],
    out: Path,
) -> None:
    """Cut each clip to its scene's length, then join them with the sound.

    One clip at a time, to need little memory. A transition runs over the
    beginning of a scene, from the last picture of the one before, so that no
    scene gets shorter and the sound stays in place.

    The sound is made stereo: with a single channel at this rate, ffmpeg 9.1's
    AAC encoder can loop forever.
    """
    folder = soundtrack.parent
    seconds = transition["seconds"]
    parts: list[str] = []
    last_picture: Path | None = None
    for scene, clip in zip(scenes, clips, strict=True):
        part = clip.with_suffix(".mp4")
        frames = round(scene.length * FPS)
        # The last picture is held should a clip be too short.
        steady = f"fps={FPS},setsar=1,format=yuv420p,settb=1/{FPS}"
        held = f"[0:v]{steady},tpad=stop_mode=clone:stop=-1"
        if last_picture is None:
            source: list[str | Path] = ["-i", clip]
            graph = f"{held}[v]"
        else:
            source = ["-i", clip, "-loop", "1", "-framerate", str(FPS)]
            source += ["-t", str(seconds), "-i", last_picture]
            graph = (
                f"{held}[new];[1:v]{steady}[old];[old][new]xfade="
                f"transition={transition['style']}:duration={seconds}:offset=0[v]"
            )
        _ffmpeg(
            *source,
            *("-filter_complex", graph, "-map", "[v]", "-frames:v", str(frames)),
            *("-c:v", "libx264", "-crf", "18", "-preset", "medium"),
            *("-pix_fmt", "yuv420p", part),
        )
        last_picture = clip.with_suffix(".png")
        last = f"select=eq(n\\,{frames - 1})"
        _ffmpeg("-i", part, "-vf", last, "-frames:v", "1", last_picture)
        parts.append(f"file '{part}'\n")
    listing = folder / "scenes.txt"
    listing.write_text("".join(parts), encoding="utf-8")
    _ffmpeg(
        *("-f", "concat", "-safe", "0", "-i", listing, "-i", soundtrack),
        *("-map", "0:v", "-map", "1:a", "-c:v", "copy"),
        *("-af", LOUDNESS, "-ar", str(SAMPLE_RATE), "-ac", "2"),
        *("-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out),
    )


# ── Main ──────────────────────────────────────────────────────────────────────


def print_plan(scenes: list[Scene]) -> None:
    for scene in scenes:
        print(f"  {scene.start:6.1f} s  {scene.length:5.1f} s  {scene.id}")
    print(f"  {total_seconds(scenes):6.1f} s  in total")


def main(argv: list[str] | None = None) -> int:
    manifest = load_manifest()
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    languages = sorted(p.stem for p in (VIDEO_DIR / "narration").glob("*.toml"))
    parser.add_argument("--lang", default="en", choices=languages)
    parser.add_argument(
        "--voice",
        choices=[PUBLISHED, *sorted(manifest["voices"])],
        help="a voice of the manifest, or the one published in that language "
        "(default: silent, with estimated timing)",
    )
    parser.add_argument(
        "--plan", action="store_true", help="only show how long each scene lasts"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="only check that every page and action still works",
    )
    args = parser.parse_args(argv)

    try:
        voice = choose_voice(manifest, args.voice, args.lang)
    except ValueError as exc:
        print(f"Can't use this voice: {exc}", file=sys.stderr)
        return 1
    needed = [] if (args.plan or args.check) and not voice else ["ffmpeg"]
    missing = [name for name in needed if not shutil.which(name)]
    if voice:
        missing += missing_for(voice)
    if missing:
        print(f"Not installed: {', '.join(missing)}", file=sys.stderr)
        return 1

    narration = load_narration(args.lang)
    with tempfile.TemporaryDirectory(prefix="openhangar-video-") as name:
        folder = Path(name)
        speaker = (
            Speaker(voice, args.lang, manifest["say_as"], folder) if voice else None
        )
        scenes = plan(
            manifest, narration, speaker.seconds_of if speaker else estimated_seconds
        )
        print_plan(scenes)
        if args.plan:
            return 0
        if args.check:
            film(scenes, manifest, args.lang, folder, only_check=True)
            print("Every page and action works.")
            return 0
        soundtrack = folder / "soundtrack.wav"
        write_soundtrack(scenes, speaker.files if speaker else {}, soundtrack)
        clips = film(scenes, manifest, args.lang, folder)
        target = VIDEO_DIR / "out" / args.lang
        target.mkdir(parents=True, exist_ok=True)
        video = target / f"openhangar-{args.lang}.mp4"
        # Finished before it takes the place of an earlier one.
        finished = folder / video.name
        assemble(scenes, clips, soundtrack, manifest["transition"], finished)
        shutil.move(finished, video)
        video.with_suffix(".srt").write_text(subtitles(scenes), encoding="utf-8")
        video.with_suffix(".txt").write_text(youtube_text(narration), encoding="utf-8")
    print(f"Done: {video.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
