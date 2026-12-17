# karaoke-captions

Word-by-word highlight captions (the CapCut / Cutback "karaoke" look) for a finished video, rendered as a
**separate transparent overlay** (`captions.mov`, ProRes 4444 with alpha). Drop it on the track above your
edit in DaVinci Resolve, Premiere or ffmpeg. Change the look by re-running with another preset; your edit
is never touched.

It comes with a Claude skill (`skill/SKILL.md`), so you can just ask Claude Code to "caption this cut".

## Why it exists

Speech-to-text word times drift up to about half a second on a finished mix, worst around edit points, and
a highlight that's half a second off looks broken. This tool times every phrase start from the audio itself
(real breaths in the waveform), so the highlight lands on the word. On the real ad mixes it was built for,
phrase starts landed within about 1 frame, against up to 0.58 s from the transcript alone.

## What you need

- Python 3 (standard library only, nothing to pip install)
- `ffmpeg` and `ffprobe`
- `whisper-cli` (whisper.cpp) and an English model, for example `ggml-small.en.bin`
- `chrome-headless-shell` (draws the caption boxes): `npx @puppeteer/browsers install chrome-headless-shell`
- the preset's font installed (the default preset uses Avenir Next, which every Mac has)

If the model or Chrome live somewhere else:

```bash
export KARAOKE_WHISPER_MODEL=/path/to/ggml-small.en.bin
export KARAOKE_CHROME=/path/to/chrome-headless-shell
```

## Run it

```bash
python3 karaoke_captions.py /full/path/my-cut.mp4 --script /full/path/script.txt --out /full/path/captions/my-cut
```

- `--script`: a text file with the exact words as spoken. Spelling, capitals and punctuation come from it;
  timing comes from the audio. Recommended for anything with brand names.
- `--preset <name or file.json>`: the look (default: `presets/default.json`).
- `--audio <dialogue.wav>`: a cleaner dialogue-only stem on the same timeline, for better timing.
- `--replace "Wrong=Right"`: fix a word the transcriber gets wrong (repeatable).
- `--words <out>/words.json`: re-render after you hand-edit text, times or line breaks. Skips transcription.
- `--box-top <px>`: move the box (measured on a 1920-tall frame).
- Use **absolute paths** for `--out`.

Output folder: `captions.mov` (the overlay), `preview.mp4` (burned in, for checking only), `words.json`
(every word, its time and the caption list, editable), `captions.srt`, `states/` (one PNG per caption state).

## Check before you use it

- Read the caption list in `words.json`: do the breaks read naturally, are names right?
- Scrub `preview.mp4` over the busiest and darkest shots and over any cut between two speakers.
- Fix by editing `words.json` (`start`, `text`, or `"break_after": true` on a word), then re-run with `--words`.
- Any re-edit of the cut means a re-run: captions are tied to that exact cut.

## Make your own look

Copy `presets/default.json` and change the font, the three word colours (upcoming, active, spoken), the box
colour, radius, padding, position and maximum width. Long captions shrink to fit with the box centre fixed.
The tool checks the font is really installed and refuses to render with a silent fallback font.

## Status

Built and used on real ad work in 2026. This public version swaps the original brand preset for a neutral
starter preset and makes the model and Chrome paths configurable. It ships without that work's timing test
(its ground truth came from a private edit), and this exact public copy has not been re-run since those
changes. If something breaks on your machine, open an issue.

MIT licence. Made with Claude Code.
