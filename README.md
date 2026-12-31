# Nishizumi Translations

Turns Japanese audio and video into subtitles. Drop a file in and get `srt`, `vtt` or `ass` out, in Japanese and, if you like, in romaji and thirty other languages. Then put the result next to your video, inside it, or into the picture.

- **Runs on your own computer.** Speech recognition and translation both work offline, on AMD, NVIDIA and Intel graphics cards or on the processor.
- **Nothing to install by hand.** The app downloads the models, FFmpeg and the engine itself, checks every file, and puts them on the drive you choose.
- **Timed to the voice.** Subtitles appear when somebody speaks, break where a phrase ends, and stay long enough to read.

> The Python package and the command line tool are called `jp2subs`.

## Install

### Windows

Download `Nishizumi-Translations-Setup-<version>.exe` from the [latest release](https://github.com/nishizumi-maho/Nishizumi-Translations/releases/latest) and run it. Windows 10 and 11, 64-bit.

- It installs for your user only, so there is no admin prompt.
- Setup asks for two folders: one for the program, one for the models. Point the second at a drive with room.
- The first start offers what your computer needs: about 700 MB with a graphics card, 1.6 GB without one.
- New versions are found on startup and installed from the **About** page.

### From source, on any system

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or later.

```bash
git clone https://github.com/nishizumi-maho/Nishizumi-Translations.git
cd Nishizumi-Translations
uv sync --all-extras
uv run jp2subs setup
uv run jp2subs ui
```

With pip instead: `pip install -e ".[gui,asr]"`.

The graphics card engine and the offline translator are Windows only for now. On Linux and macOS, speech runs on faster-whisper, and translation through DeepL, an AI service, or a program such as Ollama.

## Using the app

### Transcribe

1. Drop files or whole folders onto the panel.
2. Pick a **model**. The one installed at first start is a good choice; you can also use a model of your own from disk.
3. Choose the subtitle format. Tick **Romaji** for a track in Latin letters.
4. Tick **Translate after transcribing** and choose languages, if you want them.
5. Click **Start transcription**.

Each file gets a folder of its own, `_jobs/<file name>` next to it unless you choose another place. The Japanese subtitles are written before anything is translated, so a translation service that fails costs nothing; start again and it continues where it stopped. Running the same file again, for another language or a different line length, does only what is new. To start over, tick **Listen again** or **Translate again** in the advanced settings, or use `--again`. Subtitles you have corrected by hand in the meantime are put aside as `.bak`.

Under the results you find **lines worth checking**: hard to hear, not translated, or heard where no voice was detected.

**Names and context** takes a list such as `西住みほ = Miho Nishizumi`, one name per line, and a sentence about what the video is. Translators and romaji both use the names.

### Finalize

Takes a video and one or more subtitle files, and puts them

- **next to the video**, named so players load them on their own (`Movie.pt-BR.srt`);
- **inside the video**, as tracks that can be switched on and off. Picture, sound and existing tracks stay as they are;
- **into the picture**. The video is encoded again, on the graphics card when it has an encoder that works. **Preview** shows one subtitle on its frame before you start.

### Components

Everything the app can download, with its size and state. Downloads can be paused and continued, and every file is compared with a checksum. A damaged one is offered for repair.

| Speech model | On any graphics card | For faster-whisper | Good for |
| --- | --- | --- | --- |
| **Whisper Large v3 Turbo** | 547 MB | 1.5 GB | Nearly everything. Start here. |
| Whisper Large v3 | 1.0 GB | 2.9 GB | Emotional speech, when Turbo repeats itself |
| Whisper Japanese 760M | | 1.4 GB | Clear speech on a processor |
| Anime Whisper | 513 MB | 1.4 GB | Acted lines, cries and whispers |
| Whisper Small | 252 MB | 464 MB | A quick draft on a weak computer |

The app suggests the first column when it finds a graphics card, and the second one otherwise. Seven minutes of speech took Turbo 25 seconds on a Radeon RX 6900 XT and two and a half minutes on a Ryzen 9 5900X.

**Find another model** searches Hugging Face for anything in ggml or CTranslate2 format, including models published after this version of the app.

Models can live on any drive: **Change location** moves what is already there along. The folder has to be empty or its own, so that removing models never touches other files.

## Translation

| Translator | Needs | Your lines go to |
| --- | --- | --- |
| **AI translator on this computer** | 4.8 GB, or 1.8 GB for the light one | nobody |
| **AI service** | A key for OpenAI, Google Gemini, OpenRouter or another service with the same API | that service |
| **Ollama or LM Studio** | One of them running, with a model | nobody |
| **DeepL** | A DeepL key; the free plan works | DeepL |

All of them see the dialogue around a line, because Japanese often leaves out who does what. Lines are matched by number, so a model that skips one leaves a gap that is reported and never shifts the rest.

The translator on this computer is [Tencent Hy-MT3](https://huggingface.co/tencent/Hy-MT3-7B-GGUF). The 7B version wants a graphics card with 8 GB of memory; a Radeon RX 6900 XT needs 0.7 seconds per line.

Set services up in **Settings → Translation**, where you can also test them. Keys are kept out of the settings file. On Windows they are encrypted for your account; elsewhere they are in a file only you can read. `DEEPL_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` and `OPENROUTER_API_KEY` are used when they are set.

## Command line

```bash
jp2subs run episode.mkv --to en,pt-BR --romaji      # the whole job
jp2subs run episode.mkv --engine deepl --to de --next-to-video
jp2subs batch D:\Shows --to en                      # every file in a folder
jp2subs wizard                                      # one file, with questions
```

Files are processed with your settings from the app; options win over them. The exit code is 1 when something you asked for is missing.

**Single steps**

```bash
jp2subs transcribe input.mkv --workdir work
jp2subs romanize   work/master.json
jp2subs translate  work/master.json --to es --engine openai --bilingual
jp2subs export     work/master.json --fmt ass --lang ja --above es
jp2subs languages                                   # the codes for --to
```

**Videos**

```bash
jp2subs sidecar  input.mkv work/subs_es.srt --same-name
jp2subs softcode input.mkv work/subs_es.srt work/subs_ja.srt --same-name
jp2subs hardcode input.mkv work/subs_es.srt --same-name --codec gpu
jp2subs finalize                                    # with questions
```

**Models, tools and keys**

```bash
jp2subs setup --translator                          # what a first run needs
jp2subs components list
jp2subs components install large-v3                 # or engine, translator, owner/model ...
jp2subs components verify                           # read everything again and compare
jp2subs components location D:\jp2subs              # move it all to another drive
jp2subs keys set deepl
jp2subs doctor                                      # what works and what is missing
jp2subs update --install
```

`jp2subs <command> --help` lists every option.

## Where things are kept

| | Windows | Linux | macOS |
| --- | --- | --- | --- |
| Models and tools | `%LOCALAPPDATA%\jp2subs`, or the folder you chose | `~/.local/share/jp2subs` | `~/Library/Application Support/jp2subs` |
| Settings and keys | `%APPDATA%\jp2subs` | `~/.config/jp2subs` | `~/.config/jp2subs` |

`JP2SUBS_DATA_DIR` overrides the first one, which is handy for a USB stick.

The app connects to GitHub for updates, FFmpeg and the engine (evermeet.cx for FFmpeg on macOS), to Hugging Face for models, to PyPI for the NVIDIA libraries, and to a translation service if you set one up. Nothing else, and nothing about you or your files.

## When something does not work

- `jp2subs doctor`, or **About → Copy a report for bug reports**, tells what is there and what is missing. The report leaves out names, keys and file names.
- **It runs on the processor although there is a graphics card.** Update the graphics driver, then look at the log of the run: it says why the card was not used.
- **Text appears where nobody speaks.** Keep **Skip long stretches without speech** on, and look at the lines worth checking.
- **Names come out wrong.** Add them under **Names and context** and run the file again; only the translation is repeated. DeepL is not told names, the AI translators are.

## Building

```powershell
uv sync --locked --extra gui --extra asr --group build
uv run --no-sync python build_executable.py --clean --self-test
iscc /DMyAppVersion=3.0.0 installer\jp2subs.iss
```

The first two commands produce `dist/NishizumiTranslations/` and check that it is complete. The installer needs [Inno Setup](https://jrsoftware.org/isinfo.php) 6.6 or later.

Pushing a `v*` tag runs [the release workflow](.github/workflows/release.yml): tests, bundle, installer, checksum, attestation, GitHub release. It can also be started from the **Actions** tab with a tag that does not exist yet. The tag has to match `jp2subs.__version__`. Anyone can check where an installer was built:

```bash
gh attestation verify Nishizumi-Translations-Setup-3.0.0.exe --repo nishizumi-maho/Nishizumi-Translations
```

## Developing

```bash
uv sync --all-extras
uv run pytest
uv run ruff check .
```

The tests use no network, no model and no graphics card. A few run FFmpeg on one-second clips; they are skipped when it is not on `PATH` or in `JP2SUBS_TEST_FFMPEG`.

- `src/jp2subs/pipeline.py`: the whole job, step by step
- `src/jp2subs/asr/`: the two speech engines, voice detection, clean-up
- `src/jp2subs/cues.py`, `linebreak.py`, `subtitles.py`: from words to subtitle files
- `src/jp2subs/translation/`: languages, translators, services
- `src/jp2subs/runtime/`: catalog, downloads, components, updates
- `src/jp2subs/gui/`: theme, shared widgets, one module per page
- `installer/`, `build_executable.py`: packaging

Each run leaves a `master.json` with every line, its times, romaji and finished translations. See [the example](examples/master.sample.json). `transcript.json` and `translations.json` next to it are what the next run of the same file starts from. A translation you correct in `master.json` stays corrected, until you choose **Translate again**.

## License

MIT, see [LICENSE](LICENSE). What the app is built on and downloads is listed in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).
