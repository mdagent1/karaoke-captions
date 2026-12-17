---
name: karaoke-captions
description: Word-highlight caption boxes (the CapCut / Cutback karaoke look) as a transparent ProRes 4444 overlay for Resolve, Premiere or ffmpeg. Use when the user wants captions, subtitles, word-by-word or karaoke-style captions on a finished cut, or a brand caption preset. Not for SRT-only subtitles.
---

# Karaoke captions

The tool is `karaoke_captions.py` in this repo, with looks in `presets/*.json`. Install: put this folder in
`~/.claude/skills/karaoke-captions/` and keep the repo somewhere stable; set `KARAOKE_TOOL` in your notes to
the full path of `karaoke_captions.py` (or edit the path below). Requirements are in the repo README.

## How it works (read before changing anything)

- **Captions are a separate transparent video, not burned in.** One `captions.mov` sits on the track above the
  edit. A new look is a re-run with another preset; the edit is untouched.
- **Timing comes from the audio.** Whisper's word times drift up to about 0.6 s both ways around edit points
  on a finished mix. The tool anchors each phrase start on a real breath in the waveform, spreads the words in
  between by Whisper's relative spacing, and walks each onset back to catch soft starts ("th", "f").
- **Text comes from the script when there is one.** `--script` takes spelling, punctuation and case from the
  script and timing from the audio. Punctuation also drives line breaks, so pass the script when you have it.
- **Line breaks are chosen, not chunked:** about 3 to 4 words, never ending on "a / the / and" or a bare
  number, preferring commas, breaths and phrase-start words.
- **The font is verified.** The tool refuses to render if the preset's font isn't really installed.

## Run it

1. The cut must be picture-locked for this version. Any re-edit means a re-run.
2. Put the exact spoken words, with punctuation, in a text file.
3. Run, with absolute paths:

```bash
python3 "$KARAOKE_TOOL" "<cut>.mp4" --preset default --script "<script>.txt" --out "<absolute output folder>"
```

Options: `--audio <dialogue stem>`, `--replace "Wrong=Right"`, `--box-top <px>`, `--words <out>/words.json`,
`--no-preview`.

4. **Check before placing:** read the caption list in `words.json`; read the log line "N phrase anchors on real
   breaths" (few anchors on a long piece means spot-check timing by eye); pull frames from `preview.mp4` over the
   busiest and darkest shots (captions must not cover a face or a product label); look closely at any join
   between two speakers or takes with no breath between them.
5. **Fix by editing, not re-transcribing:** change `text` or `start` in `words.json`, add `"break_after": true`
   to force a break, then re-run with `--words`. Edited starts are used exactly as written.
6. **Place it.** In Resolve, import `captions.mov` (alpha reads as Straight), set its Input Color Space to
   Rec.709 Gamma 2.4 (the auto tag renders dark text about 10 code values too light), and put it on V2 for the
   full length of the timeline. Work on a duplicated timeline.

## Gotchas

- Use an absolute `--out`; a relative one breaks the font check.
- Non-9:16 frames: `--box-top` is still measured on a 1920-tall frame.
- Platform safe zones: the default box sits at y=215 of 1920, inside a 10% title-safe line. If a platform
  overlays the top of the frame, try `--box-top 280`.
- Whisper can't be trusted for brand spellings: put them in the preset's `replace` or pass `--script`.
- Speed: roughly 25 s to render a 24 s cut at 1080x1920.
