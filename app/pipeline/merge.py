"""Several clips -> one source video, before the edit starts.

Clips recorded on the same camera (same codec, size, frame rate, audio) are joined without re-encoding, which is
instant and lossless. Mixed clips (phone + webcam, landscape + portrait, 30 + 60 fps) are converted to the first
clip's size and frame rate - letterboxed, never stretched or cropped - and joined in a near-lossless file."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Callable

from ..core import ffmpeg


def _signature(path: str | Path) -> tuple:
    cmd = [ffmpeg.ffprobe_bin(), "-v", "error", "-print_format", "json", "-show_streams", str(path)]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                         creationflags=ffmpeg.CREATE_NO_WINDOW if ffmpeg.IS_WIN else 0)
    try:
        streams = json.loads(out.stdout).get("streams", [])
    except ValueError:
        return ("?", str(path))
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        rot = int(sd.get("rotation", rot) or rot)
    return (v.get("codec_name"), v.get("width"), v.get("height"), v.get("r_frame_rate"), v.get("pix_fmt"),
            v.get("profile"), rot, v.get("color_transfer"), a.get("codec_name"), a.get("sample_rate"),
            a.get("channels"))


def _escape(p: str) -> str:
    return p.replace("\\", "/").replace("'", "'\\''")


def join(paths: list[str], out: Path, log: Callable[[str], None] = print,
         progress: Callable[[float, str], None] | None = None, encoder: str = "auto") -> tuple[Path, list[dict]]:
    """Returns the joined file and where each clip sits in it: [{name, s, e}]."""
    prog = progress or (lambda p, m: None)
    infos = [ffmpeg.probe(p) for p in paths]
    parts, t = [], 0.0
    for p, i in zip(paths, infos):
        parts.append({"name": Path(p).name, "s": round(t, 3), "e": round(t + i["duration"], 3)})
        t += i["duration"]
    total = t
    log(f"Joining {len(paths)} clips ({total / 60:.1f} min): " + ", ".join(Path(p).name for p in paths))
    out = Path(out)
    tmp = out.with_name(out.stem + ".part" + out.suffix)

    sigs = {_signature(p) for p in paths}
    if len(sigs) == 1 and next(iter(sigs))[0] in ("h264", "hevc", "prores", "vp9", "av1"):
        lst = out.with_suffix(".txt")
        lst.write_text("".join(f"file '{_escape(str(Path(p).resolve()))}'\n" for p in paths), encoding="utf-8")
        try:
            prog(0.05, f"Joining {len(paths)} clips (same camera - no re-encode)")
            ffmpeg.run(["-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                        "-movflags", "+faststart", str(tmp)], duration=total,
                       on_progress=lambda x: prog(x, "Joining clips"), log=log)
            tmp.replace(out)
            lst.unlink(missing_ok=True)
            return out, parts
        except ffmpeg.FFmpegError as e:  # odd timestamps etc. -> safe path below
            log(f"Quick join failed ({str(e)[-200:]}); converting the clips instead")
            lst.unlink(missing_ok=True)

    W, H, fps = infos[0]["width"], infos[0]["height"], infos[0]["fps"]
    W, H = W - W % 2, H - H % 2
    args, chains = [], []
    for k, (p, i) in enumerate(zip(paths, infos)):
        args += ["-i", str(p)]
        chains.append(f"[{k}:v]{ffmpeg.hdr_to_sdr(i)}scale={W}:{H}:force_original_aspect_ratio=decrease,"
                      f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:.5f},format=yuv420p[v{k}]")
        if i["has_audio"]:
            chains.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo[a{k}]")
        else:  # silent clip: add silence so the audio stays in sync
            chains.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={i['duration']:.3f}[a{k}]")
    chains.append("".join(f"[v{k}][a{k}]" for k in range(len(paths))) + f"concat=n={len(paths)}:v=1:a=1[v][a]")
    prog(0.02, f"Joining {len(paths)} clips (matching them to {W}x{H}, {fps:.0f} fps)")
    ffmpeg.run([*args, "-filter_complex", ";".join(chains), "-map", "[v]", "-map", "[a]",
                *ffmpeg.video_codec_args(encoder, "intermediate"), "-c:a", "aac", "-b:a", "256k",
                "-movflags", "+faststart", str(tmp)], duration=total,
               on_progress=lambda x: prog(x, "Joining clips"), log=log)
    tmp.replace(out)
    return out, parts
