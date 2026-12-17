#!/usr/bin/env python3
"""
karaoke_captions.py: Cutback-style word-highlight caption boxes, rendered as a
transparent ProRes 4444 overlay that drops on V2 in Resolve / Premiere / anything.

Made with Claude (claude-opus-5-5), 2026. MIT licence. Looks live in presets/*.json.

Pipeline (each stage writes a file into --out so it can be inspected or edited):
  1. audio     ffmpeg -> 16 kHz mono wav (from --audio if given, else the video)
  2. words     whisper-cli per-word JSON -> words.json      (skipped with --words)
  3. snap      move each word start onto the real audio onset (whisper runs 0-0.35s late)
  4. fix       preset/CLI replacements ("Brand Name" -> "BrandName")
  5. group     2-4 word captions, measured in real pixels of the real font
  6. render    one transparent PNG per (caption, active word) via headless Chrome
  7. encode    frame-exact image sequence -> captions.mov (ProRes 4444, alpha)
  8. preview   captions burned over the video -> preview.mp4 (for review only)

Edit words.json (text, start times, "break_after": true) and re-run with
--words <out>/words.json to re-render without re-transcribing.

Stdlib only. Needs: ffmpeg/ffprobe, whisper-cli + ggml model, chrome-headless-shell.
Set KARAOKE_WHISPER_MODEL and KARAOKE_CHROME if yours are not in the default places.
"""
import argparse, glob, html, json, math, os, re, shutil, statistics, subprocess, sys, wave, array
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
WHISPER_MODEL = os.path.expanduser(os.environ.get("KARAOKE_WHISPER_MODEL",
    "~/.cache/whisper/ggml-small.en.bin"))
HOP = 0.01  # envelope hop, seconds


def log(*a):
    print("[karaoke]", *a, flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def find_chrome():
    if os.environ.get("KARAOKE_CHROME"):
        return os.environ["KARAOKE_CHROME"]
    c = sorted(glob.glob(os.path.expanduser(
        "~/.cache/puppeteer/chrome-headless-shell/*/chrome-headless-shell-*/chrome-headless-shell")))
    if not c:
        sys.exit("chrome-headless-shell not found under ~/.cache/puppeteer (set KARAOKE_CHROME to its path)")
    return c[-1]


def probe(path):
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height,r_frame_rate,duration:format=duration", "-of", "json", path],
              capture_output=True, text=True).stdout
    j = json.loads(out)
    s = j["streams"][0]
    # VIDEO stream duration, not the container's: audio can run a few frames longer (measured 2 frames)
    dur = float(s.get("duration") or j["format"]["duration"])
    return int(s["width"]), int(s["height"]), Fraction(s["r_frame_rate"]), dur


# ---------------------------------------------------------------- audio / words
def extract_audio(src, dst, highpass=True):
    af = ["-af", "highpass=f=100"] if highpass else []
    run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000", *af, dst])


def transcribe(wav, base):
    run(["whisper-cli", "-m", WHISPER_MODEL, "-f", wav, "-ml", "1", "-sow", "-oj", "-of", base, "-np"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    segs = json.load(open(base + ".json"))["transcription"]
    words = []
    for s in segs:
        raw = s["text"]
        t = raw.strip()
        a, b = s["offsets"]["from"] / 1000, s["offsets"]["to"] / 1000
        if not t or (t.startswith("[") and t.endswith("]")) or (t.startswith("(") and t.endswith(")")):
            continue  # [BLANK_AUDIO], (music) ...
        if words and (re.fullmatch(r"[^\w]+", t) or not raw.startswith(" ")):
            words[-1]["text"] += t          # stray punctuation / split token -> glue to previous word
            words[-1]["end"] = words[-1]["whisper_end"] = b
            continue
        words.append({"text": t, "start": a, "end": b, "whisper_start": a, "whisper_end": b})
    return words


def envelope(wav):
    w = wave.open(wav)
    sr, n = w.getframerate(), w.getnframes()
    x = array.array("h", w.readframes(n))
    hop = int(sr * HOP)
    db = []
    for i in range(0, len(x) - hop, hop):
        seg = x[i:i + hop]
        rms = math.sqrt(sum(v * v for v in seg) / hop) + 1e-9
        db.append(20 * math.log10(rms / 32768))
    return db


def pct(v, p):
    s = sorted(v)
    return s[min(len(s) - 1, int(len(s) * p / 100))]


def find_onsets(db, min_quiet=0.06, walk_back=0.35, above_floor=6.0):
    """Onset = envelope rises above a mid threshold (halfway between floor p15 and speech p90)
    after >= min_quiet below it; a music bed 12-14 dB under the voice still reads as quiet.
    Then walk BACK to where the sound first leaves the local silence (quiet-run floor + 6 dB),
    tolerating dips under 60 ms, so a soft start ("Th", "f", "s") isn't timed late
    (measured 2026-09-24: "This" was 0.25s late before the walk-back, 0.03s after)."""
    lo, hi = pct(db, 15), pct(db, 90)
    thr = lo + 0.5 * (hi - lo)
    q = int(min_quiet / HOP)
    ons, run_quiet = [], 0
    for i, v in enumerate(db):
        if v < thr:
            run_quiet += 1
            continue
        if run_quiet >= q:
            quiet = sorted(db[i - run_quiet:i])
            floor = quiet[len(quiet) // 5]
            j, earliest, below = i, i, 0
            while j > 0 and i - j < int(walk_back / HOP):
                j -= 1
                if db[j] >= floor + above_floor:
                    earliest, below = j, 0
                else:
                    below += 1
                    if below > 6:
                        break
            ons.append({"t": earliest * HOP, "quiet_before": run_quiet * HOP,
                        "pause_start": (i - run_quiet) * HOP})
        run_quiet = 0
    return ons, thr


def retime(words, onsets, strong=0.25, medium=0.15, win=0.8, punct_bonus=0.7, weak_win=0.12):
    """Whisper word times on a finished mix drift up to +/-0.6s, in BOTH directions, around
    edit points (measured on a real finished ad mix). So:
      1. anchors: every strong onset (>= `strong` s of quiet before it = a real breath) is
         matched to one word, preferring a word that follows punctuation (a phrase start);
      2. words between two anchors are spread by whisper's RELATIVE spacing, mapped from
         [anchor A start .. last word before B] onto [A onset .. start of the pause before B];
      3. each remaining word snaps to a weak onset within +/-weak_win if one is there."""
    def after_punct(i):
        return i == 0 or words[i - 1]["text"].rstrip('"\'”’').endswith((".", "?", "!", ",", ":", ";"))

    cand_ons = [o for o in onsets if o["quiet_before"] >= medium]
    anchors, last = {}, -1
    for o in cand_ons:
        is_strong = o["quiet_before"] >= strong
        best = None
        for i in range(last + 1, len(words)):
            d = words[i]["whisper_start"] - o["t"]
            if d < -win:
                continue
            if d > win:
                break
            if not is_strong and (not after_punct(i) or abs(d) > 0.5):
                continue        # a medium pause only anchors a phrase start right after punctuation
            score = abs(d) - (punct_bonus if after_punct(i) else 0)
            if best is None or score < best[0]:
                best = (score, i)
        if best:
            anchors[best[1]] = o
            last = best[1]
    weak_ons = [o for o in onsets if all(o is not a for a in anchors.values())]
    idxs = sorted(anchors)
    new = [None] * len(words)
    bounds = [(-1, None)] + [(i, anchors[i]) for i in idxs] + [(len(words), None)]
    for (ia, oa), (ib, ob) in zip(bounds, bounds[1:]):
        if oa is not None:
            new[ia] = oa["t"]
        span = list(range(ia + 1, ib))
        if not span:
            continue
        if oa is not None and ob is not None:
            ws0, t0 = words[ia]["whisper_start"], oa["t"]
            ws1, t1 = words[ib - 1]["whisper_end"], ob["pause_start"]
            if ws1 - ws0 > 0.05 and t1 > t0:
                f = lambda x, ws0=ws0, t0=t0, ws1=ws1, t1=t1: min(max(t0 + (x - ws0) * (t1 - t0) / (ws1 - ws0), t0), t1)
            else:
                f = lambda x, off=t0 - ws0: x + off
        elif oa is not None:
            f = lambda x, off=oa["t"] - words[ia]["whisper_start"]: x + off
        elif ob is not None:
            f = lambda x, off=ob["pause_start"] - words[ib - 1]["whisper_end"]: x + off
        else:
            f = lambda x: x
        for k in span:
            new[k] = f(words[k]["whisper_start"])
    snapped = 0
    for i, w in enumerate(words):
        w["anchor"] = i in anchors
        w["pause_before"] = round(anchors[i]["quiet_before"], 3) if i in anchors else 0.0
        w["snapped"] = w["anchor"]
        if not w["anchor"]:
            near = [o for o in weak_ons if abs(o["t"] - new[i]) <= weak_win]
            if near:
                o = min(near, key=lambda o: abs(o["t"] - new[i]))
                new[i], w["pause_before"], w["snapped"] = o["t"], round(o["quiet_before"], 3), True
                snapped += 1
    prev = -1.0
    for i, w in enumerate(words):
        s = max(new[i], prev + 0.06, 0.0)
        w["start"] = round(s, 3)
        prev = s
    for i, w in enumerate(words):
        nxt = words[i + 1]["start"] if i + 1 < len(words) else w["start"] + (w["whisper_end"] - w["whisper_start"])
        w["end"] = round(max(min(nxt, w["start"] + (w["whisper_end"] - w["whisper_start"]) + 0.1), w["start"] + 0.12), 3)
    return len(anchors), snapped


# ---------------------------------------------------------------- text fixes
def _core(t):
    return re.sub(r"[^\w']", "", t).lower()


def apply_replacements(words, repl):
    """repl: {"Brand Name": "BrandName"}. Matches across word boundaries, case-insensitive,
    keeps leading/trailing punctuation and a possessive/suffix on the last word."""
    for lhs, rhs in repl.items():
        toks = [_core(t) for t in lhs.split()]
        i = 0
        while i <= len(words) - len(toks):
            cores = [_core(words[i + j]["text"]) for j in range(len(toks))]
            if cores[:-1] == toks[:-1] and cores[-1].startswith(toks[-1]):
                first, last = words[i]["text"], words[i + len(toks) - 1]["text"]
                lead = re.match(r"^[^\w]*", first).group(0)
                m = re.search(re.escape(toks[-1]), last, re.I)
                tail = last[m.end():] if m else ""
                merged = dict(words[i])
                merged["text"] = lead + rhs + tail
                merged["end"] = words[i + len(toks) - 1]["end"]
                merged["whisper_end"] = words[i + len(toks) - 1].get("whisper_end", merged["end"])
                words[i:i + len(toks)] = [merged]
            i += 1
    return words


def align_to_script(words, script):
    """Take spelling, punctuation and capitals from the known script; keep whisper's timing.
    Word-level alignment on lower-cased cores (difflib). Unmatched stretches keep whisper text."""
    import difflib
    stoks = script.split()
    a = [_core(w["text"]) for w in words]
    b = [_core(t) for t in stoks]
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    out, fixed = [], 0
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal" or (op == "replace" and i2 - i1 == j2 - j1):
            for k in range(i2 - i1):
                w = dict(words[i1 + k])
                if w["text"] != stoks[j1 + k]:
                    fixed += 1
                w["text"] = stoks[j1 + k]
                out.append(w)
        elif op == "replace" and i2 - i1 == 1:            # "BrandName" heard as one token, script has more
            w = dict(words[i1]); w["text"] = " ".join(stoks[j1:j2]); out.append(w); fixed += 1
        elif op == "replace" and j2 - j1 == 1:            # "brand name" -> "BrandName"
            w = dict(words[i1]); w["text"] = stoks[j1]; w["end"] = words[i2 - 1]["end"]
            w["whisper_end"] = words[i2 - 1].get("whisper_end", w["end"]); out.append(w); fixed += 1
        elif op == "delete" or op == "replace":
            out.extend(words[i1:i2])
        # op == "insert": script words whisper never heard (cut out of the edit) -> skip
    return out, fixed, sm.ratio()


def display_text(t, strip):
    t = t.strip()
    while t and t[-1] in strip:
        t = t[:-1]
    return t


def caption_tokens(words, idx, strip):
    """Words as shown: inner punctuation kept ("cavities, gum disease"), trailing ,/. dropped."""
    toks = [re.sub(r"(?<=\w)'(?=\w)", "\u2019", words[j]["text"].strip()) for j in idx]
    toks[-1] = display_text(toks[-1], strip)
    return toks


# ---------------------------------------------------------------- chrome helpers
def font_css(p):
    return f'{p["font_weight"]} {p["font_size"]}px "{p["font_family"]}"'


def measure(chrome, workdir, p, texts):
    """Real pixel widths of each text in the preset font, plus a fallback-font check."""
    probe_txt = "Hamburgefonstiv 0123"
    page = os.path.join(workdir, "_measure.html")
    js_texts = json.dumps(texts)
    open(page, "w").write(f"""<!doctype html><meta charset="utf-8"><body><script>
(async () => {{
  const f = {json.dumps(font_css(p))};
  try {{ await document.fonts.load(f); }} catch(e) {{}}
  const c = document.createElement('canvas').getContext('2d');
  const out = {{}};
  c.font = f; const texts = {js_texts};
  for (const t of texts) out[t] = c.measureText(t).width;
  const probe = {json.dumps(probe_txt)};
  c.font = f + ', monospace'; const a = c.measureText(probe).width;
  c.font = '{p["font_weight"]} {p["font_size"]}px monospace'; const b = c.measureText(probe).width;
  c.font = f + ', serif'; const s = c.measureText(probe).width;
  c.font = '{p["font_weight"]} {p["font_size"]}px serif'; const s2 = c.measureText(probe).width;
  out['__font_ok__'] = (Math.abs(a-b) > 0.5 && Math.abs(s-s2) > 0.5);
  out['__space__'] = (c.font = f, c.measureText('a a').width - c.measureText('aa').width);
  document.body.innerHTML = '<pre id="r">' + JSON.stringify(out) + '</pre>';
}})();
</script></body>""")
    dom = run([chrome, "--headless", "--disable-gpu", "--virtual-time-budget=3000", "--dump-dom",
               "file://" + page], capture_output=True, text=True).stdout
    m = re.search(r'<pre id="r">(.*?)</pre>', dom, re.S)
    if not m:
        sys.exit("font measurement failed (no result from headless Chrome)")
    return json.loads(html.unescape(m.group(1)))


# ---------------------------------------------------------------- grouping
WEAK = {"a", "an", "the", "and", "or", "but", "so", "of", "to", "in", "on", "at", "for", "with", "by",
        "from", "as", "is", "are", "was", "were", "be", "i", "my", "your", "our", "their", "his", "her",
        "its", "that", "this", "these", "those", "than", "if", "very", "just", "you", "we", "they", "he",
        "she", "it", "can", "will", "would", "could",
        "i'm", "you're", "we're", "they're", "it's", "i've", "you've", "we've", "they've", "i'll", "you'll",
        "we'll", "i'd", "you'd", "there's", "that's", "he's", "she's"}


PHRASE_START = {"and", "but", "or", "so", "to", "with", "in", "on", "at", "for", "from", "using", "because",
                "which", "that", "after", "before", "when", "while", "every", "click", "just", "then", "like"}


def group(words, p, widths):
    """Split into sentences / hard pauses, then pick caption breaks per sentence with a small
    dynamic program: aim for ~target_words per caption, never end a caption on a weak word
    ("and", "the", "a"...), prefer breaks at commas and short pauses, avoid shrinking text."""
    strip = p.get("strip_trailing", "")
    b = p["box"]
    maxtext = p["max_box_width"] - 2 * b["pad_x"]
    sp = widths["__space__"]

    def width_of(idx):
        return sum(widths[t] for t in caption_tokens(words, idx, strip)) + sp * (len(idx) - 1)

    segs, cur = [], []
    for i, w in enumerate(words):
        cur.append(i)
        nxt = words[i + 1] if i + 1 < len(words) else None
        t = w["text"].rstrip('"\')”’')
        if (t.endswith((".", "?", "!")) or w.get("break_after")
                or (nxt is not None and nxt.get("pause_before", 0) >= p["pause_break"])):
            segs.append(cur)
            cur = []
    if cur:
        segs.append(cur)

    def cost(idx, last_in_seg, seg_len):
        n = len(idx)
        c = (n - p["target_words"]) ** 2
        if n == 1 and seg_len > 1:
            c += 2.5
        wdt = width_of(idx)
        if wdt > maxtext:                      # needs shrinking: allowed, but discouraged
            c += 12 * (1 - maxtext / wdt)
        if not last_in_seg:
            lw = words[idx[-1]]
            if lw["text"].rstrip('"\'').endswith(","):
                c -= 2.0
            elif _core(lw["text"]).replace("\u2019", "'") in WEAK:
                c += 4.0
            elif re.fullmatch(r"[\d.,$%]+", lw["text"].strip('"\'')):
                c += 3.0                        # "in 30 / days": a number belongs with its noun
            nw = words[idx[-1] + 1]
            if nw.get("pause_before", 0) >= p["soft_pause"]:
                c -= 2.0                        # a real breath before the next word
            if _core(nw["text"]) in PHRASE_START:
                c -= 1.5                        # next caption opens a new phrase
            if not nw.get("snapped", True):
                c += 1.0                        # no gap at all: the words run together in speech
        return c

    caps = []
    for seg in segs:
        n = len(seg)
        best = [0.0] + [math.inf] * n
        back = [0] * (n + 1)
        for j in range(1, n + 1):
            for i in range(max(0, j - p["max_words"]), j):
                idx = seg[i:j]
                if j - i > 1 and width_of(idx) * p["min_scale"] > maxtext:
                    continue
                c = best[i] + cost(idx, j == n, n)
                if c < best[j]:
                    best[j], back[j] = c, i
        cut, j = [], n
        while j > 0:
            cut.append((back[j], j))
            j = back[j]
        for i, j in reversed(cut):
            caps.append(seg[i:j])
    return caps, width_of


def windows(words, caps, p, duration, width_of):
    maxtext = p["max_box_width"] - 2 * p["box"]["pad_x"]
    out = []
    for ci, c in enumerate(caps):
        start = words[c[0]]["start"]
        last = words[c[-1]]
        natural_end = max(last["end"], last["start"] + p["min_last_word"]) + p["hold_after"]
        nxt_start = words[caps[ci + 1][0]]["start"] if ci + 1 < len(caps) else duration
        end = nxt_start if nxt_start - natural_end < p["bridge_gap"] else natural_end
        end = min(end, nxt_start, duration)
        word_times = []
        for k, wi in enumerate(c):
            ws = words[wi]["start"]
            we = words[c[k + 1]]["start"] if k + 1 < len(c) else end
            word_times.append((ws, we))
        scale = min(1.0, maxtext / width_of(c))
        out.append({"start": start, "end": end, "words": c, "word_times": word_times, "scale": round(scale, 4)})
    return out


# ---------------------------------------------------------------- render
def state_html(p, W, H, tokens, active, scale=1.0):
    b = p["box"]
    spans = []
    for k, t in enumerate(tokens):
        cls = "s" if k < active else ("a" if k == active else "u")
        spans.append(f'<span class="{cls}">{html.escape(t)}</span>')
    y = round(p["box_top"] * H / 1920) if p.get("box_top_is_1920_scale", True) else p["box_top"]
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
html,body{{margin:0;background:transparent;width:{W}px;height:{H}px;overflow:hidden}}
.box{{position:absolute;left:50%;top:{y}px;transform:translateX(-50%) scale({scale});transform-origin:50% 50%;white-space:nowrap;
background:{b["color"]};border-radius:{b["radius"]}px;padding:{b["pad_y"]}px {b["pad_x"]}px;
font:{font_css(p)};line-height:{p["line_height"]};letter-spacing:{p.get("letter_spacing", 0)}px;word-spacing:0}}
.u{{color:{p["colors"]["upcoming"]}}} .a{{color:{p["colors"]["active"]}}} .s{{color:{p["colors"]["spoken"]}}}
</style></head><body><div class="box">{" ".join(spans)}</div></body></html>"""


def shoot(chrome, W, H, html_path, png_path):
    run([chrome, "--headless", "--disable-gpu", "--hide-scrollbars", "--default-background-color=00000000",
         f"--window-size={W},{H}", f"--screenshot={png_path}", "file://" + html_path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def to_srt(words, wins, strip):
    def ts(t):
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    lines = []
    for i, w in enumerate(wins, 1):
        txt = " ".join(caption_tokens(words, w["words"], strip))
        lines += [str(i), f"{ts(w['start'])} --> {ts(w['end'])}", txt, ""]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", help="finished cut (sets size, fps, duration; audio used unless --audio)")
    ap.add_argument("--preset", default="default", help="name in presets/ or a path to a .json")
    ap.add_argument("--out", required=True, help="output folder")
    ap.add_argument("--audio", help="cleaner dialogue stem to time words from (same timeline as video)")
    ap.add_argument("--words", help="edited words.json: skip transcription + snapping")
    ap.add_argument("--replace", action="append", default=[], help='"Wrong=Right" (repeatable)')
    ap.add_argument("--script", help="text file with the exact script: supplies spelling/punctuation/case")
    ap.add_argument("--box-top", type=int, help="override preset box_top (px on a 1920-tall frame)")
    ap.add_argument("--no-preview", action="store_true")
    ap.add_argument("--jobs", type=int, default=6)
    a = ap.parse_args()

    pp = a.preset if a.preset.endswith(".json") else os.path.join(HERE, "presets", a.preset + ".json")
    p = json.load(open(pp))
    if a.box_top is not None:
        p["box_top"] = a.box_top
    os.makedirs(a.out, exist_ok=True)
    W, H, fps, dur = probe(a.video)
    chrome = find_chrome()
    log(f"video {W}x{H} @ {float(fps):.3f} fps, {dur:.2f}s; preset {p['name']}")

    if a.words:
        words = json.load(open(a.words))["words"]
        log(f"loaded {len(words)} words from {a.words} (no transcription, no snapping)")
    else:
        wav = os.path.join(a.out, "audio16k_hp.wav")
        extract_audio(a.audio or a.video, wav)
        words = transcribe(wav, os.path.join(a.out, "whisper"))
        repl = dict(p.get("replace", {}))
        for r in a.replace:
            k, v = r.split("=", 1)
            repl[k] = v
        words = apply_replacements(words, repl)
        if a.script:   # before retiming: the anchors use the script's punctuation to find phrase starts
            words, fixed, ratio = align_to_script(words, open(a.script).read())
            log(f"script alignment: {ratio:.0%} word match, {fixed} words corrected from the script")
            if ratio < 0.8:
                log("WARNING: script and audio differ a lot; check words.json before trusting the captions")
        db = envelope(wav)
        ons, thr = find_onsets(db)
        na, ns = retime(words, ons)
        log(f"{len(words)} words; {na} phrase anchors on real breaths, {ns} more snapped to onsets "
            f"(threshold {thr:.1f} dBFS)")

    strip = p.get("strip_trailing", "")
    tokens_all = sorted({t for i in range(len(words)) for t in (caption_tokens(words, [i], strip)[0],
                          re.sub(r"(?<=\w)'(?=\w)", "\u2019", words[i]["text"].strip()))})
    widths = measure(chrome, a.out, p, tokens_all)
    if not widths.pop("__font_ok__"):
        sys.exit(f'FONT MISSING: "{p["font_family"]}" {p["font_weight"]} fell back to a default font. '
                 f"Install it or change the preset; refusing to render a look that isn't the real one.")
    caps, width_of = group(words, p, widths)
    wins = windows(words, caps, p, dur, width_of)

    json.dump({"preset": p["name"], "video": os.path.abspath(a.video), "words": words,
               "captions": [{"start": w["start"], "end": w["end"], "scale": w["scale"],
                             "text": " ".join(caption_tokens(words, w["words"], strip))}
                            for w in wins]},
              open(os.path.join(a.out, "words.json"), "w"), indent=1)
    open(os.path.join(a.out, "captions.srt"), "w").write(to_srt(words, wins, strip))
    log(f"{len(wins)} captions -> words.json, captions.srt")

    # render every (caption, active word) state once
    sdir = os.path.join(a.out, "states")
    shutil.rmtree(sdir, ignore_errors=True)
    os.makedirs(sdir)
    jobs = []
    for ci, w in enumerate(wins):
        toks = caption_tokens(words, w["words"], strip)
        for k in range(len(toks)):
            base = os.path.join(sdir, f"c{ci:03d}_w{k:02d}")
            open(base + ".html", "w").write(state_html(p, W, H, toks, k, w["scale"]))
            jobs.append((base + ".html", base + ".png"))
    blank = os.path.join(sdir, "blank")
    open(blank + ".html", "w").write(f"<!doctype html><html><body style='margin:0;background:transparent'></body></html>")
    jobs.append((blank + ".html", blank + ".png"))
    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(lambda j: shoot(chrome, W, H, *j), jobs))
    log(f"rendered {len(jobs)} caption states")

    # frame-exact sequence: frame f shows the state active at t = f / fps
    seq = os.path.join(a.out, "_seq")
    shutil.rmtree(seq, ignore_errors=True)
    os.makedirs(seq)
    nframes = int(round(dur * fps))
    ci = 0
    for f in range(nframes):
        t = f / fps
        src = blank + ".png"
        while ci < len(wins) and wins[ci]["end"] <= t:
            ci += 1
        if ci < len(wins) and wins[ci]["start"] <= t < wins[ci]["end"]:
            for k, (ws, we) in enumerate(wins[ci]["word_times"]):
                if ws <= t < we or (k == len(wins[ci]["word_times"]) - 1 and t >= ws):
                    src = os.path.join(sdir, f"c{ci:03d}_w{k:02d}.png")
                    break
        os.symlink(src, os.path.join(seq, f"{f:05d}.png"))
    mov = os.path.join(a.out, "captions.mov")
    run(["ffmpeg", "-v", "error", "-y", "-framerate", str(fps), "-start_number", "0",
         "-i", os.path.join(seq, "%05d.png"), "-c:v", "prores_ks", "-profile:v", "4",
         "-pix_fmt", "yuva444p10le", "-vendor", "apl0", mov])
    shutil.rmtree(seq)
    log(f"captions.mov: {nframes} frames, ProRes 4444 with alpha")

    if not a.no_preview:
        prev = os.path.join(a.out, "preview.mp4")
        run(["ffmpeg", "-v", "error", "-y", "-i", a.video, "-i", mov, "-filter_complex",
             "[0:v][1:v]overlay=0:0:format=auto,format=yuv420p[v]", "-map", "[v]", "-map", "0:a?",
             "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-c:a", "copy", prev])
        log("preview.mp4 (captions burned in, for review)")


if __name__ == "__main__":
    main()
