"""Tests for scripts/make_video.py and what it reads: the presentation video's
scenes and its narration in every language."""

import importlib.util
import json
import re
import sys
import wave
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "make_video", _ROOT / "scripts" / "make_video.py"
)
mv = importlib.util.module_from_spec(_spec)
sys.modules["make_video"] = mv  # its dataclasses look their module up
_spec.loader.exec_module(mv)

from init import SUPPORTED_LOCALES

MANIFEST = mv.load_manifest()
SCENES = [scene["id"] for scene in MANIFEST["scenes"]]


def _texts(value):
    """Every text of a narration file, however deep."""
    if isinstance(value, str):
        return [value]
    children = value.values() if isinstance(value, dict) else value
    return [text for child in children for text in _texts(child)]


class TestNarration:
    def test_every_language_of_the_application_has_one(self):
        files = {p.stem for p in (mv.VIDEO_DIR / "narration").glob("*.toml")}
        assert files == set(SUPPORTED_LOCALES)

    @pytest.mark.parametrize("lang", SUPPORTED_LOCALES)
    def test_says_as_much_as_the_english_one(self, lang):
        english, words = mv.load_narration("en"), mv.load_narration(lang)
        assert list(words["scenes"]) == SCENES
        assert words["labels"].keys() == english["labels"].keys()
        for name, scene in english["scenes"].items():
            assert words["scenes"][name].keys() == scene.keys()
            assert len(words["scenes"][name]["say"]) == len(scene["say"]), name
        assert all(text.strip() for text in _texts(words))

    @pytest.mark.parametrize("lang", SUPPORTED_LOCALES)
    def test_stays_short(self, lang):
        """About 90 seconds, two minutes at the very most (#949)."""
        seconds = mv.total_seconds(mv.plan(MANIFEST, mv.load_narration(lang)))
        assert 60 < seconds < 120

    @pytest.mark.parametrize("lang", SUPPORTED_LOCALES)
    def test_fits_youtube(self, lang):
        words = mv.load_narration(lang)
        assert len(words["title"]) <= 100
        assert len(mv.youtube_text(words).encode()) <= 5000

    def test_french_uses_narrow_no_break_spaces(self):
        for text in _texts(mv.load_narration("fr")):
            assert not re.search(r"(?<!\u202f)[:;!?»]|«(?!\u202f)|'", text), text


class TestManifest:
    def test_cards_have_a_headline_and_pages_an_address(self):
        english = mv.load_narration("en")["scenes"]
        for scene in MANIFEST["scenes"]:
            if scene.get("card"):
                assert english[scene["id"]].keys() == {"headline", "tagline", "say"}
            else:
                assert scene.get("url", scene.get("url_template")).startswith("/")

    def test_actions_come_in_order_within_their_scene(self):
        for scene in MANIFEST["scenes"]:
            times = [action["at"] for action in scene.get("actions", [])]
            assert times == sorted(times)
            assert all(0 <= at < 1 for at in times)

    def test_the_browser_has_every_language(self):
        assert set(MANIFEST["locales"]) == set(SUPPORTED_LOCALES)

    def test_every_language_has_a_published_voice(self):
        assert set(MANIFEST["published"]) == set(SUPPORTED_LOCALES)
        for lang in SUPPORTED_LOCALES:
            assert mv.choose_voice(MANIFEST, "published", lang)

    def test_every_voice_has_a_command(self):
        for voice in MANIFEST["voices"].values():
            assert set(voice["languages"]) <= set(SUPPORTED_LOCALES)
            assert "{out}" in voice["command"]
            assert {"{text}", "{words}"} & set(voice["command"])


def _manifest(*scenes):
    return {
        "pause": {"before": 0.5, "between": 0.25, "after": 0.75},
        "scenes": list(scenes),
    }


def _narration(**said):
    return {"scenes": {name: {"say": list(say)} for name, say in said.items()}}


class TestPlan:
    def test_a_scene_lasts_as_long_as_its_sentences_and_pauses(self):
        scenes = mv.plan(
            _manifest({"id": "a"}, {"id": "b"}),
            _narration(a=["one", "two"], b=["three"]),
            lambda sentence: 2.0,
        )
        assert [(s.start, s.length) for s in scenes] == [(0, 5.52), (5.52, 3.24)]
        assert [c.start for c in scenes[0].cues] == [0.5, 2.75]
        assert scenes[1].cues[0].start == pytest.approx(6.02)
        assert mv.total_seconds(scenes) == pytest.approx(8.76)

    def test_a_scene_can_last_longer_than_its_words(self):
        scenes = mv.plan(
            _manifest({"id": "a", "at_least": 8}), _narration(a=["one"]), lambda s: 1.0
        )
        assert scenes[0].length == 8


class TestSubtitles:
    @pytest.mark.parametrize(
        ("sentence", "parts"),
        [
            ("Short enough.", [["Short enough."]]),
            (
                "Flying is the fun part. The paperwork is not.",
                [["Flying is the fun part.", "The paperwork is not."]],
            ),
            (
                (
                    "Logbooks, spreadsheets, maintenance reminders, invoices: "
                    "OpenHangar brings them together."
                ),
                [
                    ["Logbooks, spreadsheets,", "maintenance reminders, invoices:"],
                    ["OpenHangar brings them together."],
                ],
            ),
        ],
    )
    def test_breaks_where_a_reader_would_pause(self, sentence, parts):
        assert mv.subtitle_parts(sentence) == parts

    @pytest.mark.parametrize("lang", SUPPORTED_LOCALES)
    def test_no_subtitle_is_a_leftover_word_or_two(self, lang):
        for scene in mv.load_narration(lang)["scenes"].values():
            for sentence in scene["say"]:
                parts = mv.subtitle_parts(sentence)
                lines = [line for part in parts for line in part]
                assert " ".join(lines) == re.sub(r" //? ", " ", sentence)
                assert max(map(len, lines)) <= mv.SUBTITLE_LINE
                texts = [" ".join(part) for part in parts]
                for before, after in pairwise(texts):
                    # Short is fine for a whole question, not for a few words
                    # cut off from the rest.
                    whole = before[-1] in ".:;?!"
                    assert whole or min(len(before), len(after)) >= 20, parts

    def test_a_text_without_a_place_to_break_is_refused(self):
        with pytest.raises(ValueError, match="No place to break"):
            mv.subtitle_parts("x" * 50)

    def test_a_long_sentence_is_shared_out_two_lines_at_a_time(self):
        sentence = " ".join(["mot"] * 40)  # 159 characters: four lines
        cue = mv.Cue(sentence, 3661.5, 8.0)
        text = mv.subtitles([mv.Scene("a", 0, 10, {}, {}, [cue])])
        blocks = text.strip().split("\n\n")
        assert len(blocks) == 2
        assert blocks[0].startswith("1\n01:01:01,500 --> 01:01:05,")
        assert blocks[1].split("\n")[1].endswith("--> 01:01:09,500")
        lines = [line for block in blocks for line in block.split("\n")[2:]]
        assert " ".join(lines) == sentence
        assert max(map(len, lines)) <= mv.SUBTITLE_LINE

    def test_a_sentence_can_say_where_to_break(self):
        parts = mv.subtitle_parts("Check, save: // the logbook / is up to date.")
        assert parts == [["Check, save:"], ["the logbook", "is up to date."]]
        with pytest.raises(ValueError, match="too long"):
            mv.subtitle_parts("One / two / three")


class TestSound:
    def test_the_command_gets_the_voice_the_words_and_the_files(self, tmp_path):
        text = tmp_path / "in.txt"
        text.write_text("Hej, {out}!", encoding="utf-8")
        voice = {
            "command": ["say", "--as={voice}-{lang}", "{words}", "{text}", "{out}"],
            "languages": {"sv": "alma"},
        }
        command = mv.voice_command(voice, "sv", text, Path("out.wav"))
        assert command == ["say", "--as=alma-sv", "Hej, {out}!", str(text), "out.wav"]

    def test_the_command_reads_the_environment_but_the_words_do_not(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("VOICE_HOME", "/voices")
        text = tmp_path / "in.txt"
        text.write_text("$VOICE_HOME", encoding="utf-8")
        voice = {
            "command": ["say", "$VOICE_HOME/{voice}", "{words}"],
            "languages": {"sv": "alma"},
        }
        command = mv.voice_command(voice, "sv", text, Path("out.wav"))
        assert command == ["say", "/voices/alma", "$VOICE_HOME"]

    def test_the_voice_does_not_get_the_subtitle_breaks(self):
        assert mv.words_to_speak("One, / two, // three.", {}) == "One, two, three."

    @pytest.mark.parametrize(
        ("written", "spoken"),
        [
            ("What EASA publishes.", "What E.A.S.A. publishes."),
            ("Die EASA-Liste.", "Die E.A.S.A.-Liste."),
            ("Publica la EASA.", "Publica la E.A.S.A."),
            ("EASAX\u202f?", "EASAX ?"),
        ],
    )
    def test_easa_is_spelled_out_for_the_voice(self, written, spoken):
        assert mv.words_to_speak(written, MANIFEST["say_as"]) == spoken

    def test_each_sentence_lands_at_its_time_in_the_soundtrack(self, tmp_path):
        spoken = tmp_path / "spoken.wav"
        with wave.open(str(spoken), "wb") as sound:
            sound.setparams((1, 2, mv.SAMPLE_RATE, 0, "NONE", ""))
            sound.writeframes(b"\x01\x02" * mv.SAMPLE_RATE)
        cues = [mv.Cue("spoken", 1.0, 1.0), mv.Cue("no sound for it", 2.5, 1.0)]
        track = tmp_path / "track.wav"
        mv.write_soundtrack(
            [mv.Scene("a", 0, 4.0, {}, {}, cues)], {"spoken": spoken}, track
        )
        with wave.open(str(track)) as sound:
            assert sound.getnframes() == 4 * mv.SAMPLE_RATE
            data = sound.readframes(sound.getnframes())
        second = 2 * mv.SAMPLE_RATE
        assert set(data[:second]) == {0}
        assert data[second : 2 * second] == b"\x01\x02" * mv.SAMPLE_RATE
        assert set(data[2 * second :]) == {0}


class TestFilming:
    def test_the_filmed_flight_is_read_like_a_real_gps_file(self):
        from aircraft.gps_import import detect_segments, parse_gps_file

        track = json.loads(mv.SEED_TRACKS.read_text())[MANIFEST["flight"]["track"]]
        gpx = mv.gpx_of_seed_track(track, datetime(2026, 5, 4, 9, 12, tzinfo=UTC))
        assert gpx.count("<trkpt ") == len(track["coordinates"])
        points = parse_gps_file(gpx.encode(), "flight.gpx").trackpoints
        (flight,) = detect_segments(points)
        assert flight.departure_icao == track["dep"]
        assert flight.arrival_icao == track["arr"]

    def test_a_card_escapes_its_words(self):
        page = mv.card_html({"headline": "A & B", "tagline": "<x>"}, "fr", {}, 9.0)
        assert '<html lang="fr">' in page
        assert "A &amp; B" in page and "&lt;x&gt;" in page

    def test_an_unknown_action_is_refused(self):
        with pytest.raises(ValueError, match="Unknown action"):
            mv._act(None, {"at": 0, "dance": "yes"}, Path("flight.gpx"))


class TestCommandLine:
    def test_plan_prints_the_timing_only(self, capsys):
        assert mv.main(["--lang", "nl", "--plan"]) == 0
        printed = capsys.readouterr().out
        assert all(name in printed for name in SCENES)
        assert "in total" in printed

    def test_says_which_setting_a_voice_misses(self, capsys, monkeypatch):
        monkeypatch.setattr(mv.shutil, "which", lambda name: name)
        monkeypatch.delenv("ZONOS3_HOME", raising=False)
        assert mv.main(["--lang", "en", "--voice", "published"]) == 1
        assert "Not installed: $ZONOS3_HOME" in capsys.readouterr().err

    def test_refuses_a_voice_that_does_not_speak_the_language(self, capsys):
        with pytest.raises(SystemExit):
            mv.main(["--lang", "sv", "--voice", "zonos"])
        assert "zonos has no entry for sv" in capsys.readouterr().err

    def test_says_what_is_not_installed(self, capsys, monkeypatch):
        monkeypatch.setattr(mv.shutil, "which", lambda name: None)
        assert mv.main(["--voice", "espeak"]) == 1
        assert "ffmpeg, espeak-ng" in capsys.readouterr().err
