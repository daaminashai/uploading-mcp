"""Check a video file with ffprobe before uploading it as a YouTube Short or an Instagram Reel.

YouTube's API has no "this is a Short" flag. YouTube files an upload under Shorts by itself when the video is
square or vertical and at most 3 minutes long (the limit went from 60 s to 3 min in October 2024).
Instagram's Graph API has hard limits for Reels instead (see `reel_check`).
"""
from __future__ import annotations

import json
import mimetypes
import shutil
import struct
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
    if a and a.get("sample_rate"):
        info["audio_sample_rate"] = int(a["sample_rate"])
    if fmt.get("bit_rate"):
        info["bit_rate"] = int(fmt["bit_rate"])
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


# Instagram's limits for Reels published through the Graph API (developers.facebook.com, Dec 2026).
REEL_MIN_S, REEL_MAX_S = 3, 15 * 60
REEL_MAX_BYTES = 300 * 1024 * 1024
REEL_MAX_WIDTH = 1920


def reel_check(info: dict) -> tuple[list[str], list[str]]:
    """(problems, warnings). Problems are things Instagram's API rejects."""
    problems, warnings = [], []
    if info.get("probe_skipped"):
        warnings.append(info["probe_skipped"])
    elif info.get("probe_error"):
        problems.append(f"ffprobe can't read this as a video: {info['probe_error']}")
    elif not info.get("width"):
        problems.append("No video stream found in the file.")
    if problems or info.get("probe_skipped"):
        return problems, warnings
    if info["size_bytes"] > REEL_MAX_BYTES:
        problems.append(f"The file is {info['size_bytes'] / 1048576:.0f} MB; Instagram allows 300 MB.")
    fmt = info.get("container") or ""
    if not any(k in fmt for k in ("mp4", "mov")):
        problems.append(f"Container {fmt!r}: Instagram needs MP4 or MOV.")
    if info.get("video_codec") not in ("h264", "hevc"):
        problems.append(f"Video codec {info.get('video_codec')!r}: Instagram needs H.264 or HEVC.")
    fps = info.get("fps")
    if fps and not 23 <= fps <= 60:
        problems.append(f"Frame rate {fps:g} fps: Instagram needs 23-60 fps.")
    w, h, d = info["width"], info["height"], info.get("duration_s")
    if w > REEL_MAX_WIDTH:
        problems.append(f"Width {w}px: Instagram allows at most {REEL_MAX_WIDTH}px across.")
    if d is None:
        warnings.append("Could not read the duration.")
    elif not REEL_MIN_S <= d <= REEL_MAX_S:
        problems.append(f"The video is {d:.1f}s long; Reels must be 3 s to 15 min.")
    if info.get("audio_codec") is None:
        warnings.append("The video has no audio track.")
    else:
        if info["audio_codec"] != "aac":
            problems.append(f"Audio codec {info['audio_codec']!r}: Instagram needs AAC.")
        if info.get("audio_sample_rate", 0) > 48000:
            problems.append(f"Audio sample rate {info['audio_sample_rate']} Hz: Instagram allows 48 kHz at most.")
    if w != h and abs(w / h - 9 / 16) > 0.02:
        warnings.append(f"{w}x{h} isn't 9:16; Instagram will crop or letterbox it in the Reels tab.")
    if info.get("bit_rate", 0) > 25_000_000:
        warnings.append(f"Bitrate {info['bit_rate'] / 1e6:.0f} Mbps is over Instagram's 25 Mbps; it may be rejected.")
    return problems, warnings


def top_level_boxes(path: str | Path, limit: int = 64) -> list[str]:
    """The top-level MP4/MOV box types in file order (ftyp, moov, mdat, ...)."""
    out: list[str] = []
    with open(path, "rb") as f:
        while len(out) < limit:
            head = f.read(8)
            if len(head) < 8:
                break
            size, kind = struct.unpack(">I4s", head)
            hdr = 8
            if size == 1:
                size, hdr = struct.unpack(">Q", f.read(8))[0], 16
            out.append(kind.decode("latin-1"))
            if size == 0 or size < hdr:
                break
            f.seek(size - hdr, 1)
    return out


def needs_faststart(path: str | Path) -> bool:
    """True if the index (moov) comes after the media data (mdat), which Meta asks you not to send."""
    try:
        boxes = top_level_boxes(path)
    except OSError:
        return False
    return "moov" in boxes and "mdat" in boxes and boxes.index("mdat") < boxes.index("moov")


def faststart_copy(path: str | Path, out_dir: Path) -> Path:
    """Remux with the index at the front. Streams are copied bit for bit (no re-encode, no quality change)."""
    src = Path(path)
    out = out_dir / src.name
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0", "-c", "copy",
                        "-movflags", "+faststart", str(out)], capture_output=True, text=True, timeout=600,
                       check=False)
    if r.returncode != 0 or not out.exists():
        raise ValueError(f"ffmpeg couldn't remux {src.name}: {r.stderr.strip()[:300]}")
    return out
