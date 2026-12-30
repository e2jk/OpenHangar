# Presentation video

A short video (about two minutes at most) showing what OpenHangar is and does, made
by a script so that it can be made again when the interface changes or a
language is added. The videos themselves aren't kept here: they are uploaded to
YouTube by hand.

| File | What it holds |
|---|---|
| `manifest.yml` | The scenes: which page, what happens on it, the voices to choose from |
| `narration/<lang>.toml` | The words, the title and the description, one file per language |
| `out/<lang>/` | The result (ignored by git): the video, its subtitles, the text for YouTube |

## Making it

You need the development tools (`requirements/dev.txt`, `playwright install
chromium`), the vendor assets (`scripts/install_vendor_assets.py`), `ffmpeg`, and
an internet connection for the map.

```bash
.venv/bin/python scripts/make_video.py --lang en --plan           # how long each scene lasts
.venv/bin/python scripts/make_video.py --check                    # do all pages and buttons still work? (20 s)
.venv/bin/python scripts/make_video.py --lang en                  # silent draft
.venv/bin/python scripts/make_video.py --lang en --voice supertonic   # with the voice
```

Filming takes as long as the video lasts, plus about a minute.

For the aeronautical layer of the flight map (airspaces, airfields), give an
[OpenAIP](https://www.openaip.net/) key in the environment of the command, as
`OPENHANGAR_OPENAIP_API_KEY`. Without it, the map is the plain one. The key isn't
visible in the video.

The script starts its own throwaway server with the seeded demo data, and can't
film anything else. That is on purpose: a development server may hold a copy of
real data.

## Voices

`supertonic` ([Supertonic 3](https://huggingface.co/Supertone/supertonic-3)), with
its voice M2 in every language, is the voice of the published videos. It runs
locally, without an account. Install it in an environment of its own, as it isn't
one of the project's dependencies, and put it on the `PATH` for the command:

```bash
python3 -m venv <folder> && <folder>/bin/pip install supertonic==1.3.1
PATH="<folder>/bin:$PATH" .venv/bin/python scripts/make_video.py --lang en --voice supertonic
```

The first use downloads the model (about 400 MB). Its makers stopped maintaining it
in September 2026, so keep a copy. Its licence (OpenRAIL-M) claims no rights in the
sound it makes, but asks to say that it is machine-generated: leave that sentence in
the description on YouTube.

`espeak` ([eSpeak NG](https://github.com/espeak-ng/espeak-ng)) is robotic. It is
there to check the timing, not to publish.

Any program that turns text into a sound file can be added under `voices`
in `manifest.yml`: its command, and the name of its voice in each language. For a
paid service, use a small script that reads its key from the environment, and
never write the key in the manifest. Then listen to the same text in each:

```bash
.venv/bin/python scripts/make_video.py --lang en --voice <name>
```

Before publishing, check that the voice's licence allows it. The candidates that were
compared are in
[#949](https://github.com/e2jk/OpenHangar/issues/949).

## Changing the words

- An abbreviation that the voice reads as a word goes in `say_as` in `manifest.yml`.
- One entry of `say` is one sentence: spoken on its own, and subtitled at that time.
- Subtitles are broken by themselves, best at punctuation. Where that separates words
  that belong together, write the breaks for the whole sentence: ` / ` for a new line
  (42 characters at most), ` // ` for a new subtitle. They aren't spoken.
- A scene lasts as long as its sentences, so a longer translation needs no other change.
- Say only what the screen shows, and only what the application really does.
- Use the words of `docs/translation-glossary.toml`. `narration/en.toml` is the
  original; change the other languages with it.

## A new language

Copy `narration/en.toml` to `narration/<lang>.toml` and translate it, then add the
language to `locales` and to each voice in `manifest.yml`. The tests fail until this
is done for every language the application offers.

## Publishing

1. Watch the whole video, with sound and subtitles, ideally with a native speaker.
2. Upload `openhangar-<lang>.mp4` to YouTube. The `.txt` file has the title (first
   line) and the description, the `.srt` file the subtitles.
3. Set the video's language, and answer YouTube's question about AI-generated content.
4. Link it from the documentation. GitHub can't play a YouTube video in a README:
   use a picture that links to it.

The aircraft photos of the demo data are hidden on purpose: some of their
licences require crediting the author, or forbid commercial use.
