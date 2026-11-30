"""Audio-campaign mode (e.g. DJ Tunez): find quiet GTA moments — no one talking — and render them
as SILENT vertical clips with on-screen text. The campaign's song is attached later inside the
Instagram app, because sound campaigns count uses of their official Instagram sound."""
from __future__ import annotations

import logging
import random
import subprocess
from pathlib import Path

log = logging.getLogger("audiomode")


def speech_spans(audio, sr: int = 16000) -> list[tuple[float, float]] | None:
    """[(start_s, end_s)] where someone is talking. None if the speech detector isn't available."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
    except ImportError:
        return None
    ts = get_speech_timestamps(audio, VadOptions(threshold=0.45, min_silence_duration_ms=400,
                                                 speech_pad_ms=300))
    return [(t["start"] / sr, t["end"] / sr) for t in ts]


def quiet_window(speech: list[tuple[float, float]], total: float, min_len: float,
                 max_len: float) -> tuple[float, float] | None:
    """Longest stretch with no speech (at least min_len), trimmed to max_len around its middle."""
    edges, last = [], 0.0
    for s, e in sorted(speech):
        edges.append((last, s))
        last = max(last, e)
    edges.append((last, total))
    best = max(edges, key=lambda g: g[1] - g[0], default=None)
    if not best or best[1] - best[0] < min_len:
        return None
    a, b = best
    if b - a > max_len:
        mid = (a + b) / 2
        a, b = mid - max_len / 2, mid + max_len / 2
    return a, b


def brightness(video: Path) -> float | None:
    """Average luma 0–255 over a few frames (night scenes are dark)."""
    import numpy as np
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-vf", "fps=1,scale=64:36,format=gray",
                        "-f", "rawvideo", "-"], capture_output=True)
    if r.returncode or not r.stdout:
        return None
    return float(np.frombuffer(r.stdout, dtype=np.uint8).mean())


def _ts(t: float) -> str:
    h, rem = divmod(max(0.0, t), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def render_silent(raw: Path, out: Path, text: str, credit: str | None, duration: float,
                  font: str = "Montserrat") -> None:
    """9:16 blur layout, NO audio track, one line of on-screen text (+ optional credit)."""
    t = text.replace("{", "(").replace("}", ")")
    ass = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Text,{font},80,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,7,3,8,80,80,340,1
Style: Credit,{font},40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,-1,0,0,0,100,100,0,0,3,10,0,2,50,50,560,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 1,{_ts(0)},{_ts(duration)},Text,,0,0,0,,{{\\fad(150,0)}}{t}
"""
    if credit:
        ass += f"Dialogue: 0,{_ts(0)},{_ts(duration)},Credit,,0,0,0,,{credit}\n"
    (raw.parent / "text.ass").write_text(ass, encoding="utf-8")
    vf = ("[0:v]split=2[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
          "boxblur=24:2,eq=brightness=-0.12[bg];[b]scale=1080:-2[fg];"
          "[bg][fg]overlay=(W-w)/2:(H-h)/2,ass=text.ass[v]")
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", raw.name,
                    "-filter_complex", vf, "-map", "[v]", "-an",   # -an: original audio removed
                    "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart", str(out.resolve())], cwd=raw.parent, check=True)


class TrackRotation:
    """Spread posts evenly across the campaign's tracks."""

    def __init__(self, tracks: list[str]):
        self.tracks, self.i = list(tracks), random.randrange(max(1, len(tracks)))

    def next(self) -> str:
        t = self.tracks[self.i % len(self.tracks)]
        self.i += 1
        return t
