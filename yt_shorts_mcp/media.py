"""Check a video file with ffprobe before uploading it as a Short.

YouTube's API has no "this is a Short" flag. YouTube files an upload under Shorts by itself when the video is
square or vertical and at most 3 minutes long (the limit went from 60 s to 3 min in October 2024).
"""
from __future__ import annotations

import json
import mimetypes
import shutil
import subprocess
from pathlib import Path

MAX_SHORT_SECONDS = 180


def probe(path: str | Path) -> dict:
    path = Path(path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"No such file: {path}")
    ffprobe = shutil.which("ffprobe")
    info: dict = {"path": str(path.resolve()), "size_bytes": path.stat().st_size,
                  "mime_type": mimetypes.guess_type(path.name)[0] or "video/*"}
    if not info["mime_type"].startswith("video/"):
        info["mime_type"] = "video/*"
    if not ffprobe:
        info["probe_skipped"] = "ffprobe is not installed, so the file could not be checked"
        return info
    r = subprocess.run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=60, check=False)
    if r.returncode != 0:
        info["probe_error"] = (r.stderr.strip() or "ffprobe failed")[:300]
        return info
    j = json.loads(r.stdout or "{}")
    streams = j.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = j.get("format", {})
    info["container"] = fmt.get("format_name")
    dur = fmt.get("duration") or (v or {}).get("duration")
    info["duration_s"] = round(float(dur), 2) if dur not in (None, "N/A") else None
    info["audio_codec"] = a.get("codec_name") if a else None
    if v:
        w, h = int(v.get("width", 0)), int(v.get("height", 0))
        rot = _rotation(v)
        if rot % 180 == 90:
            w, h = h, w
        info.update(video_codec=v.get("codec_name"), width=w, height=h, rotation=rot,
                    fps=_fps(v.get("avg_frame_rate") or v.get("r_frame_rate")))
    return info


def _rotation(stream: dict) -> int:
    for sd in stream.get("side_data_list", []) or []:
        if "rotation" in sd:
            try:
                return int(float(sd["rotation"])) % 360
            except (TypeError, ValueError):
                pass
    try:
        return int(stream.get("tags", {}).get("rotate", 0)) % 360
    except (TypeError, ValueError):
        return 0


def _fps(rate: str | None) -> float | None:
    try:
        n, d = (rate or "").split("/")
        return round(int(n) / int(d), 3) if int(d) else None
    except ValueError:
        return None


def shorts_check(info: dict) -> tuple[list[str], list[str]]:
    """(problems, warnings). Problems mean YouTube would not treat the upload as a Short."""
    problems, warnings = [], []
    if info.get("probe_skipped"):
        warnings.append(info["probe_skipped"])
        return problems, warnings
    if info.get("probe_error"):
        problems.append(f"ffprobe can't read this as a video: {info['probe_error']}")
        return problems, warnings
    if not info.get("width"):
        problems.append("No video stream found in the file.")
        return problems, warnings
    w, h, d = info["width"], info["height"], info.get("duration_s")
    if w > h:
        problems.append(f"The video is landscape ({w}x{h}); Shorts must be vertical or square.")
    elif w != h and abs(w / h - 9 / 16) > 0.02:
        warnings.append(f"Aspect ratio {w}x{h} is vertical but not 9:16; it will show with bars or cropping.")
    if d is None:
        warnings.append("Could not read the duration.")
    elif d > MAX_SHORT_SECONDS:
        problems.append(f"The video is {d:.1f}s long; Shorts can be at most {MAX_SHORT_SECONDS}s.")
    if h < 1280 and w < 1280:
        warnings.append(f"Resolution {w}x{h} is low; 1080x1920 is the usual Shorts size.")
    if not info.get("audio_codec"):
        warnings.append("The video has no audio track.")
    return problems, warnings
