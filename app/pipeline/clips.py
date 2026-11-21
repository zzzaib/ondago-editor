"""Smart clip finder: a long video or a game stream in, the moments worth posting out.

1. Signals, second by second, over the whole video:
   * audio: how much LOUDER it gets than the surrounding minute (shouting, explosions, the crowd going wild)
   * action: how much the picture changes (fights, chases, crashes), read from keyframes so a 3-hour stream is fast
   * speech: reactions ("no way", "let's go", "oh my god", "bhai kya"...) and fast talking
2. The strongest peaks become candidate clips: the build-up before the peak, the reaction after it, snapped to
   sentence boundaries so nothing starts or ends mid-word.
3. The local editor model reads every candidate and rates it 0-10 "worth a Reel?", with a title and a hook.
4. The best non-overlapping clips above the bar are cut in the SAME resolution and frame rate as the source, plus
   an optional 9:16 Reel version (blurred background or centre crop) with captions and the hook on top."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import wave
from pathlib import Path
from typing import Callable

import numpy as np

from ..core import ffmpeg
from ..core.job import Job
from .cuts import flatten_words, norm

Log = Callable[[str], None]
Prog = Callable[[float, str], None]

HYPE = ["no way", "let's go", "lets go", "oh my god", "oh my gosh", "what the", "holy", "insane", "crazy", "clutch",
        "yes", "wow", "bro", "dude", "run", "go go", "oh no", "omg", "wtf", "unbelievable", "did you see", "look at",
        "hahaha", "haha", "noo", "nooo", "come on", "get out", "watch this", "wait what", "what", "oh",
        # Hinglish / Urdu
        "bhai", "kya", "arey", "arre", "abe", "oye", "bas", "chal", "bhago", "maar", "gaya", "yaar", "wah"]
_HYPE_N = [norm(h) for h in HYPE]

CLIP_SCHEMA = {
    "type": "object",
    "properties": {"clips": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "score": {"type": "integer"}, "title": {"type": "string"},
                       "hook": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["id", "score", "title", "hook", "reason"]}}},
    "required": ["clips"],
}
CLIP_SYSTEM = ("You are a social media editor who cuts viral Reels, Shorts and TikToks from long videos and game "
               "streams. You judge candidate moments honestly: most moments are NOT worth posting. "
               "Answer ONLY with JSON matching the schema.")


# ------------------------------------------------------------------ signals
def loudness(wav: Path) -> np.ndarray:
    """Loudness per second in dB (max of two half-second windows), read in blocks so a 3-hour file is fine."""
    with wave.open(str(wav), "rb") as w:
        sr, n = w.getframerate(), w.getnframes()
        half = sr // 2
        out = []
        while True:
            buf = w.readframes(half * 120)
            if not buf:
                break
            a = np.frombuffer(buf, np.int16).astype(np.float32) / 32768.0
            k = len(a) // half
            if k:
                rms = np.sqrt(np.mean(a[:k * half].reshape(k, half) ** 2, axis=1) + 1e-10)
                out.extend(20 * np.log10(rms))
    db = np.array(out or [-90.0], np.float32)
    if len(db) % 2:
        db = np.append(db, db[-1])
    return np.maximum(db.reshape(-1, 2).max(axis=1), -90.0)[: int(np.ceil(n / sr))]


def motion(src: Path, seconds: int, rotate: int = 0) -> np.ndarray:
    """How much the picture changes, per second. Keyframes only (a stream has one every 1-4 s), so decoding
    is ~50x faster than reading every frame."""
    w, h = 64, 36
    out = np.zeros(seconds, np.float32)

    def read(extra: list[str]) -> int:
        args = [ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", *extra, "-i", str(src), "-an",
                "-vf", f"{ffmpeg.rot_prefix(rotate)}fps=1,scale={w}:{h},format=gray", "-f", "rawvideo", "pipe:1"]
        p = ffmpeg._popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        prev, i = None, 0
        try:
            while i < seconds:
                buf = p.stdout.read(w * h)
                if len(buf) < w * h:
                    break
                f = np.frombuffer(buf, np.uint8).astype(np.float32)
                if prev is not None:
                    out[i] = float(np.mean(np.abs(f - prev)))
                prev, i = f, i + 1
        finally:
            p.stdout.close()
            p.kill()
            p.wait()
        return i

    if read(["-skip_frame", "nokey"]) < seconds * 0.5:  # odd file: read every frame instead
        out[:] = 0
        read([])
    return out


def _smooth(x: np.ndarray, k: int) -> np.ndarray:
    if len(x) < k or k < 2:
        return x.copy()
    return np.convolve(x, np.ones(k, np.float32) / k, mode="same")


def _baseline(db: np.ndarray, block: int = 30) -> np.ndarray:
    """Typical loudness of the surrounding minute (median of 30 s blocks, interpolated)."""
    n = len(db)
    centres, meds = [], []
    for a in range(0, n, block):
        seg = db[a:a + block]
        seg = seg[seg > -70]
        centres.append(a + block / 2)
        meds.append(float(np.median(seg)) if len(seg) else -60.0)
    base = np.interp(np.arange(n), centres, meds)
    return _smooth(base, 61) if n > 61 else base


def speech_signals(tr: dict, seconds: int) -> tuple[np.ndarray, np.ndarray]:
    hype = np.zeros(seconds, np.float32)
    rate = np.zeros(seconds, np.float32)
    words = flatten_words(tr)
    for w in words:
        t = int(w["s"])
        if 0 <= t < seconds:
            rate[t] += 1
    nw = [norm(w["w"]) for w in words]
    for i, w in enumerate(words):
        t = int(w["s"])
        if not 0 <= t < seconds:
            continue
        one, two = nw[i], " ".join(nw[i:i + 2])
        three = " ".join(nw[i:i + 3])
        if one in _HYPE_N or two in _HYPE_N or three in _HYPE_N:
            hype[t] += 1.0
        if w["w"].strip().endswith("!"):
            hype[t] += 0.5
    return hype, rate


def score_track(db: np.ndarray, mo: np.ndarray, hype: np.ndarray, rate: np.ndarray) -> np.ndarray:
    n = min(len(db), len(mo), len(hype))
    db, mo, hype, rate = db[:n], mo[:n], hype[:n], rate[:n]
    loud = np.clip((db - _baseline(db) - 2.0) / 8.0, 0, 1.5)                        # louder than the surroundings
    act = np.clip(mo / (np.percentile(mo, 90) + 1e-3), 0, 1.5) if mo.any() else np.zeros(n, np.float32)
    talk = np.clip(_smooth(rate, 3) / (np.percentile(rate[rate > 0], 75) + 1e-3), 0, 1.5) if rate.any() else 0 * act
    hyp = np.clip(_smooth(hype, 5) * 3.0, 0, 1.5)
    has_speech = rate.sum() > n * 0.05
    raw = (0.42 * loud + 0.23 * act + 0.25 * hyp + 0.10 * talk) if has_speech else (0.62 * loud + 0.38 * act)
    return _smooth(raw.astype(np.float32), 6)


# ------------------------------------------------------------------ candidates
def candidates(sc: np.ndarray, db: np.ndarray, tr: dict, n_want: int, min_s: float, max_s: float) -> list[dict]:
    n = len(sc)
    if n < min_s:
        return [{"s": 0.0, "e": float(n), "peak": float(np.argmax(sc)) if n else 0.0, "heur": float(sc.mean()) if n else 0}]
    loud = np.clip((db[:n] - _baseline(db[:n]) - 2.0) / 8.0, 0, 1.5)
    order = np.argsort(-sc)
    peaks: list[int] = []
    gap = max(25.0, min_s)
    for t in order:
        if sc[t] <= 0.02 or len(peaks) >= n_want:
            break
        if all(abs(int(t) - p) >= gap for p in peaks):
            peaks.append(int(t))
    segs = tr.get("segments", [])
    words = flatten_words(tr)
    out = []
    for tp in peaks:
        s = max(0.0, tp - min(18.0, max_s * 0.45))   # the build-up
        e = min(float(n), tp + 8.0)                    # the reaction
        while e < min(n, tp + max_s * 0.6) and loud[int(min(n - 1, e))] > 0.12:
            e += 1.0
        if e - s < min_s:
            e = min(float(n), s + min_s)
            s = max(0.0, e - min_s)
        if e - s > max_s:
            s = max(0.0, e - max_s)
        s, e = _snap(s, e, tp, segs, words, n, min_s, max_s)
        out.append({"s": round(s, 2), "e": round(e, 2), "peak": float(tp),
                    "heur": float(sc[int(s):int(e) + 1].mean() * 0.5 + sc[tp] * 0.5)})
    return out


def _snap(s: float, e: float, tp: float, segs: list[dict], words: list[dict], n: int, min_s: float,
          max_s: float) -> tuple[float, float]:
    """Start on a sentence start and end on a sentence end when one is close, and never inside a word."""
    starts = [g["s"] for g in segs if s - 6 <= g["s"] <= min(s + 3, tp - 2)]
    if starts:
        s = min(starts, key=lambda x: abs(x - s)) - 0.25
    ends = [g["e"] for g in segs if max(e - 3, tp + 2) <= g["e"] <= e + 6]
    if ends:
        e = min(ends, key=lambda x: abs(x - e)) + 0.4
    for w in words:  # a word crossing a boundary: move the boundary outside it
        if w["s"] < s < w["e"]:
            s = w["s"] - 0.1
        if w["s"] < e < w["e"]:
            e = w["e"] + 0.1
    s, e = max(0.0, s), min(float(n), e)
    if e - s > max_s + 4:
        e = s + max_s
    if e - s < min_s:
        e = min(float(n), s + min_s)
    return round(s, 2), round(e, 2)


def _fmt(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def _text(tr: dict, s: float, e: float, limit: int = 900) -> str:
    lines = [f"[{_fmt(max(0.0, g['s'] - s))}] {g['text'].strip()}" for g in tr.get("segments", []) if g["e"] > s and g["s"] < e]
    txt = "\n".join(lines)
    return (txt[:limit] + "...") if len(txt) > limit else (txt or "(no speech - gameplay / music only)")


def rate_with_llm(cands: list[dict], tr: dict, cfg: dict, log: Log, prog: Callable[[float], None]) -> bool:
    from .planner import Planner
    pl = Planner(cfg, log=log)
    pl.prepare()
    if not pl.ok:
        return False
    context = cfg.get("clips_context", "").strip()
    ok = False
    for b in range(0, len(cands), 5):
        batch = cands[b:b + 5]
        blocks = []
        for c in batch:
            blocks.append(f"### Candidate {c['id']}  ({c['e'] - c['s']:.0f}s, at {_fmt(c['s'])} in the video; "
                          f"audio spike {c.get('spike_db', 0):+.0f} dB over the surroundings, on-screen action "
                          f"{c.get('action', 'normal')})\n{_text(tr, c['s'], c['e'])}")
        prompt = ((f"The video: {context}\n" if context else "") +
                  "Rate each candidate moment 0-10: would it work as a stand-alone Reel / Short? 9-10 = viral "
                  "(funny, shocking, epic play, big reaction, a quotable line), 6-8 = good, 3-5 = meh, 0-2 = boring "
                  "or needs context. Give each a short catchy title (max 7 words, no hashtags), a hook line to show "
                  "on screen for the first seconds (max 8 words), and a one-sentence reason.\n\n" + "\n\n".join(blocks))
        try:
            r = pl.llm.chat_json(pl.model, CLIP_SYSTEM, prompt, schema=CLIP_SCHEMA, ctx=int(cfg.get("llm_ctx", 16384)))
        except Exception as e:  # noqa: BLE001
            log(f"Clip rating with the editor model failed: {e}")
            break
        by = {c["id"]: c for c in batch}
        for it in r.get("clips", []) if isinstance(r, dict) else []:
            c = by.get(it.get("id"))
            if c is None:
                continue
            c["llm"] = max(0, min(10, int(it.get("score", 0))))
            c["title"] = str(it.get("title", "")).strip()[:80]
            c["hook"] = str(it.get("hook", "")).strip()[:70]
            c["reason"] = str(it.get("reason", "")).strip()[:200]
            ok = True
        prog(min(1.0, (b + 5) / len(cands)))
    pl.unload()
    return ok


def _keywords_title(tr: dict, s: float, e: float) -> str:
    from .planner import STOP
    words = [norm(w["w"]) for w in flatten_words(tr) if s <= w["s"] < e]
    words = [w for w in words if w and w not in STOP and len(w) > 3]
    if not words:
        return f"Moment at {_fmt(s)}"
    from collections import Counter
    top = [w for w, _ in Counter(words).most_common(3)]
    return " ".join(top).title()


# ------------------------------------------------------------------ render
def _slug(t: str) -> str:
    return (re.sub(r"[^A-Za-z0-9]+", "_", t).strip("_")[:40] or "clip").lower()


def _codec(enc: str, width: int) -> list[str]:
    args = ffmpeg.video_codec_args(enc, "final")
    if width >= 2560:  # 1440p / 4K gameplay: don't cap the bitrate at 1080p levels
        out, skip = [], False
        for a in args:
            if skip:
                skip = False
                continue
            if a in ("-maxrate", "-bufsize"):
                skip = True
                continue
            out.append(a)
        args = out
    return args


def render_clip(job: Job, c: dict, info: dict, tr: dict, cfg: dict, log: Log, prog: Callable[[float], None]) -> None:
    src = job.source
    d = job.dir / "clips"
    d.mkdir(exist_ok=True)
    s, dur = c["s"], c["e"] - c["s"]
    base = f"clip_{c['id'] + 1:02d}_{_slug(c.get('title', ''))}"
    rot = ffmpeg.rot_prefix(info.get("rotate", 0))
    vf = f"{ffmpeg.hdr_to_sdr(info)}{rot}".rstrip(",")
    out = d / f"{base}.mp4"
    enc = cfg.get("encoder", "auto")
    ffmpeg.run(["-ss", f"{s:.3f}", "-i", str(src), "-t", f"{dur:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
                *(["-vf", vf] if vf else []), *_codec(enc, info["width"]), "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", str(out)], duration=dur, on_progress=lambda x: prog(x * 0.5), log=log)
    c["file"] = str(out)
    c["vfile"] = ""
    mode = cfg.get("clips_vertical", "blur")
    if mode != "none" and info["width"] > info["height"]:
        c["vfile"] = str(_vertical(job, out, c, dur, info, tr, cfg, mode, base, log, lambda x: prog(0.5 + x * 0.5)))
    th = d / f"{base}.jpg"
    try:
        ffmpeg.run(["-ss", f"{max(0.0, min(dur - 0.1, c['peak'] - s)):.2f}", "-i", str(out), "-frames:v", "1",
                    "-vf", "scale=480:-2", "-q:v", "3", str(th)])
        c["thumb"] = str(th)
    except ffmpeg.FFmpegError:
        c["thumb"] = ""


def _vertical(job: Job, clip: Path, c: dict, dur: float, info: dict, tr: dict, cfg: dict, mode: str, base: str,
              log: Log, prog: Callable[[float], None]) -> Path:
    from . import captions
    from ..core.paths import FONTS
    fonts = job.dir / "fonts"
    fonts.mkdir(exist_ok=True)
    if FONTS.exists():
        for f in FONTS.glob("*.ttf"):
            if not (fonts / f.name).exists():
                shutil.copy(f, fonts / f.name)
    if mode == "crop":
        g = "[0:v]scale=-2:1920,crop=1080:1920,setsar=1[v0]"
    else:  # whole picture, on a blurred copy of itself
        g = ("[0:v]split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
             "boxblur=24:2,eq=brightness=-0.08[bg];[b]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v0]")
    words = [{"w": w["w"], "s": w["s"] - c["s"], "e": w["e"] - c["s"]} for w in flatten_words(tr)
             if c["s"] <= w["s"] < c["e"]]
    ass_name = ""
    if cfg.get("clips_captions", True) and (words or c.get("hook")):
        ass = captions.write(job.dir / f"{base}.ass", captions.build_ass(
            words, [], 1080, 1920, cfg.get("caption_style", "bold_pop"), [], hook=c.get("hook", ""),
            show_captions=bool(words) and cfg.get("captions", True), duration=dur))
        ass_name = ass.name
    if ass_name:
        g += f";[v0]ass={ass_name}:fontsdir=fonts[v]"
    else:
        g = g.replace("[v0]", "[v]")
    out = job.dir / "clips" / f"{base}_reel.mp4"
    ffmpeg.run(["-i", str(clip), "-filter_complex", g, "-map", "[v]", "-map", "0:a:0?",
                *ffmpeg.video_codec_args(cfg.get("encoder", "auto"), "final"), "-c:a", "copy",
                "-movflags", "+faststart", str(out)], cwd=job.dir, duration=dur, on_progress=prog, log=log)
    return out


def export(job: Job, cfg: dict) -> Path:
    plan = job.plan
    src = job.source
    origin = Path(plan.get("origin_source") or src)
    from ..core.paths import DATA
    if cfg.get("output_dir"):
        base_dir = Path(cfg["output_dir"])
    elif (DATA / "uploads") in origin.parents:
        base_dir = Path.home() / "Videos" / "OnDaGo"
    else:
        base_dir = origin.parent
    out = base_dir / f"{src.stem}_OnDaGo_clips"
    out.mkdir(parents=True, exist_ok=True)
    lines = [f"BEST CLIPS FROM {origin.name}\n"]
    for c in plan.get("clips", []):
        if not c.get("enabled", True) or not c.get("file"):
            for k in ("file", "vfile", "thumb"):  # switched off since the last export
                if c.get(k) and (out / Path(c[k]).name).is_file():
                    (out / Path(c[k]).name).unlink()
            continue
        for k in ("file", "vfile", "thumb"):
            if c.get(k) and Path(c[k]).exists():
                shutil.copy(c[k], out / Path(c[k]).name)
        lines.append(f"#{c['id'] + 1}  {c.get('title', '')}   (score {c.get('score', 0):.1f}/10"
                     f"{', below your bar' if c.get('weak') else ''})\n"
                     f"    {_fmt(c['s'])} - {_fmt(c['e'])} in the video ({c['e'] - c['s']:.0f}s)\n"
                     f"    Hook: {c.get('hook', '')}\n    Why: {c.get('reason', '')}\n    File: {Path(c['file']).name}"
                     + (f"\n    Reel: {Path(c['vfile']).name}" if c.get("vfile") else "") + "\n")
    (out / "clips.txt").write_text("\n".join(lines), encoding="utf-8")
    (out / "clips.json").write_text(json.dumps(plan.get("clips", []), indent=2, ensure_ascii=False), encoding="utf-8")
    return out


# ------------------------------------------------------------------ main
def find(job: Job, cfg: dict, log: Log, progress: Prog) -> None:
    from .runner import Stages, join_sources
    from .transcribe import transcribe
    plan = job.plan
    st = Stages({"join": 6 if len(plan.get("sources", [])) > 1 and not plan.get("merged") else 0.01, "audio": 4,
                 "speech": 35, "action": 15, "rate": 12, "render": 28}, progress)
    join_sources(job, cfg, log, st.sub("join"))
    src = job.source
    info = ffmpeg.probe(src)
    if info["duration"] <= 0:
        raise RuntimeError("Could not read video duration.")
    info["rotate"] = int(cfg.get("rotation", 0)) % 360 if str(cfg.get("rotation", "auto")) != "auto" else 0
    if info["rotate"] % 180 == 90:
        info["width"], info["height"] = info["height"], info["width"]
    plan["media"] = info
    log(f"Clip finder: {info['width']}x{info['height']} {info['fps']:.0f} fps, {info['duration'] / 60:.1f} min")
    secs = int(np.ceil(info["duration"]))
    min_s, max_s = float(cfg.get("clips_min_seconds", 15)), float(cfg.get("clips_max_seconds", 60))
    want = int(cfg.get("clips_count", 6))

    p = st.sub("audio")
    tr: dict = {"segments": [], "language": "en"}
    if info["has_audio"]:
        p(0, "Reading the audio")
        wav = job.path("audio16k.wav")
        ffmpeg.extract_audio_wav(src, wav)
        db = loudness(wav)
        p(1, "")
        p = st.sub("speech")
        if cfg.get("clips_use_speech", True):
            p(0, "Transcribing speech (Whisper)")
            tr = transcribe(wav, cfg.get("whisper_model", "large-v3-turbo"), cfg.get("language", "auto"),
                            cfg.get("whisper_compute_type", "int8_float16"), on_progress=lambda x: p(x, "Transcribing"),
                            log=log, hinglish_asr=cfg.get("hinglish_asr", True), vocabulary=cfg.get("vocabulary", ""))
            job.save_json("transcript.json", tr)
    else:
        db = np.full(secs, -60.0, np.float32)
    p = st.sub("action")
    p(0, "Measuring on-screen action")
    mo = motion(src, secs, info.get("rotate", 0))
    p(1, "")
    if len(db) < secs:
        db = np.pad(db, (0, secs - len(db)), constant_values=-90.0)
    hype, rate = speech_signals(tr, secs)
    sc = score_track(db, mo, hype, rate)
    cands = candidates(sc, db, tr, max(want * 3, 8), min_s, max_s)
    base = _baseline(db)
    act90 = np.percentile(mo, 90) if mo.any() else 1.0
    for i, c in enumerate(cands):
        c["id"] = i
        a, b = int(c["s"]), max(int(c["s"]) + 1, int(c["e"]))
        c["spike_db"] = float(np.max(db[a:b] - base[a:b])) if b <= len(db) else 0.0
        m = float(mo[a:b].mean()) / (act90 + 1e-3) if mo.any() else 0
        c["action"] = "high" if m > 0.8 else "medium" if m > 0.4 else "low"
    log(f"Clip finder: {len(cands)} candidate moments")

    p = st.sub("rate")
    hs = [c["heur"] for c in cands] or [0.0]
    lo, hi = min(hs), max(hs)
    for c in cands:  # signal strength -> 0..10: mostly absolute (a strong peak is strong), a bit relative to the rest
        absolute = min(9.5, 1.0 + 8.5 * c["heur"] / 0.9)
        relative = 3 + 6 * ((c["heur"] - lo) / (hi - lo) if hi > lo else 0.5)
        c["heur_n"] = round(0.75 * absolute + 0.25 * relative, 1)
    rated = False
    if cands and cfg.get("clips_llm", True):
        p(0, "Asking the editor model which moments are worth a Reel")
        rated = rate_with_llm(cands, tr, cfg, log, lambda x: p(x, "Rating clips"))
    for c in cands:
        if rated and "llm" in c:
            c["score"] = round(0.65 * c["llm"] + 0.35 * c["heur_n"], 1)
        else:
            c["score"] = c["heur_n"]
        c.setdefault("title", _keywords_title(tr, c["s"], c["e"]))
        c.setdefault("hook", "")
        c.setdefault("reason", "Loud, high-action moment" if c.get("spike_db", 0) > 6 else "Strongest moment found")
    bar = float(cfg.get("clips_min_score", 6))
    chosen: list[dict] = []
    for c in sorted(cands, key=lambda c: -c["score"]):
        if len(chosen) >= want:
            break
        if any(c["s"] < o["e"] and o["s"] < c["e"] for o in chosen):
            continue
        if c["score"] >= bar:
            chosen.append(c)
    if not chosen and cands:  # nothing clears the bar: still show the two best, marked as weak
        for c in sorted(cands, key=lambda c: -c["score"]):
            if len(chosen) >= min(2, want):
                break
            if all(not (c["s"] < o["e"] and o["s"] < c["e"]) for o in chosen):
                chosen.append({**c, "weak": True})
        log(f"No moment scored {bar:g}+ - keeping the {len(chosen)} best anyway (marked as below your bar)")
    chosen.sort(key=lambda c: c["s"])
    for i, c in enumerate(chosen):
        c["id"] = i
        c["enabled"] = True
        log(f"  clip {i + 1}: {_fmt(c['s'])}-{_fmt(c['e'])} score {c['score']:.1f}  {c['title']}")
    # the runners-up stay in the list, switched off, so you can tick any of them in Review and re-cut
    taken = {(c["s"], c["e"]) for c in chosen}
    extra = [dict(c) for c in sorted(cands, key=lambda c: -c["score"]) if (c["s"], c["e"]) not in taken][:10]
    for i, c in enumerate(extra):
        c.update({"id": len(chosen) + i, "enabled": False, "extra": True, "file": "", "vfile": "", "thumb": ""})
    plan["mode"] = "clips"
    plan["clips"] = chosen + extra
    job.save()
    render_all(job, cfg, log, st.sub("render"))


def render_all(job: Job, cfg: dict, log: Log, progress: Prog) -> None:
    plan = job.plan
    info = plan["media"]
    tr = job.load_json("transcript.json", {"segments": []})
    todo = [c for c in plan.get("clips", []) if c.get("enabled", True)]
    vmode = cfg.get("clips_vertical", "blur")
    for i, c in enumerate(todo):
        if c.get("file") and Path(c["file"]).exists() and c.get("vmode") == vmode and \
                (c.get("vfile") or vmode == "none" or info["width"] <= info["height"]):
            continue  # unchanged since the last cut
        progress(i / max(1, len(todo)), f"Cutting clip {i + 1} of {len(todo)}: {c.get('title', '')}")
        render_clip(job, c, info, tr, cfg, log, lambda x, i=i: progress((i + x) / max(1, len(todo)),
                                                                       f"Cutting clip {i + 1} of {len(todo)}"))
        c["vmode"] = vmode
        job.save()
    plan["outputs"] = {}
    plan["edit_duration"] = round(sum(c["e"] - c["s"] for c in todo), 1)
    plan["export_dir"] = str(export(job, cfg))
    plan["stage"] = "rendered"
    job.save()
    progress(1.0, f"{len(todo)} clip(s) ready")
