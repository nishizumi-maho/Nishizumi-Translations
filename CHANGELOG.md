# Changelog

## 3.0.0 (unreleased)

A rewrite of everything between the file you drop in and the subtitles you get out.

### New

- **AMD and Intel graphics cards.** Speech recognition runs on any card through whisper.cpp and Vulkan, with a small engine the app installs itself. Before, only NVIDIA cards helped.
- **An AI translator on your own computer.** Tencent Hy-MT3 reads the dialogue around each line. Nothing is sent anywhere, and it takes the place of NLLB-200, whose licence forbids commercial use.
- **Services at a click.** OpenAI, Google Gemini, OpenRouter, Ollama and LM Studio are presets; a button tests them.
- **Names and context.** Fix how names are written, for translations and romaji, and tell the translator what the video is about.
- **Lines worth checking** are listed after a run: hard to hear, not translated, or heard where no voice was detected.
- **Nothing is done twice.** Another language or line length no longer means listening to the file again, finished lines are never sent to a translator a second time, and a translation that broke off continues where it stopped. **Listen again** and **Translate again** start over.
- **Corrections are kept.** A subtitle file that was changed since the app wrote it, or that a video already had, is put aside as `.bak` instead of being overwritten. The Finalize page asks before it replaces anything.
- Several subtitle files can be embedded at once, burned-in text can be previewed, and the graphics card encodes the video when it can.
- The Japanese audio track is found in files with several.
- A theme that follows the system, drops of whole folders, and your own models from disk.
- `jp2subs run`, `keys`, `doctor`, `languages` and `components verify` on the command line.

### Better

- Subtitles start with the voice. On clear test recordings, nine out of ten lines were within 0.2 s of it on a graphics card and within 0.5 s on the processor. Version 2 was off by up to 1.8 s on the same files.
- Lines break between phrases and never start with a comma or a small kana. Long speech is split at pauses and clauses.
- Long silences are skipped, and the text Whisper makes up over them is removed, with a note in the log of what went.
- Romaji: *watashi wa gakkou e ikimasu* instead of *watashi ha gakkou he ikimasu*, with correct counters and everyday words.
- Whisper models take a third of the space for graphics cards.
- Downloads are pinned to exact versions, checked against SHA-256, and continue where they stopped.
- The app only runs an update it has verified. Releases carry an attestation of where they were built.
- API keys are encrypted for your Windows account and no longer in `config.toml`.

### Fixed

- Text beyond two lines was cut off without a word.
- ASS files had times that players read as minutes or hours; some SRT times had four decimals; VTT files had commas in the text turned into full stops.
- A failed translation threw away the finished transcription, and one bad file stopped the whole queue.
- Files with the same name in different folders, or `Movie.mkv` and `Movie.mp4`, overwrote each other's subtitles.
- Embedding turned existing styled subtitles into plain ones and put the language on the wrong track.
- Burning in failed on file names with an apostrophe, placed text at the wrong edge, and used a font size meant for another scale.
- File names with kana could end a run with a decoding error, and ones that end in dots could not be processed.
- Subtitles ran early when the sound of a recording begins after the picture or has gaps.
- An interrupted download could pass for a complete one.
- A damaged `config.toml` kept the app from starting.
- An update could forget a model folder chosen in the app, and stopped without a word when that folder was on a drive that is not connected.
- Moving the model folder took every other file in it along, and uninstalling could delete them. Now only the app's own folders are touched, and a folder in use by something else is not accepted.
- Ticked boxes showed no tick, icons were cut off on scaled displays, and the mouse wheel changed settings in passing.
- Console windows flashed up during a run.

### Changed

- Python 3.12 or later. The dependencies are locked in `uv.lock`.
- The models Tiny, Base, Medium, Large v2, Distil Large v3 and the Kotoba models are no longer offered. Copies you have keep working, as does NLLB-200.
- `batch` writes to `_jobs` next to each file unless `--workdir` is given, reads every supported format, and makes romaji only with `--romaji`.
- `softcode` takes the language from the file name; `--lang` no longer defaults to English.
- The model for OpenAI follows a suggestion that is updated with the app, because `gpt-4o-mini` is being retired.
- `install-llama`, `install-model` and the `llm` extra are gone.
- `pykakasi`, which is GPL, was replaced by SudachiPy (Apache-2.0).

### Coming from 2.3

Install over the old version. Settings, keys and models are taken over; keys move out of `config.toml` into an encrypted file. On a computer with an AMD or Intel card, the app suggests the engine and the smaller model made for it.
