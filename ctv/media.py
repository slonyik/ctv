"""ffmpeg/ffprobe helpers: probe, remux, screenshot, animated preview."""
from __future__ import annotations

import asyncio
import json
from fractions import Fraction
from pathlib import Path


async def run(*cmd: str, timeout: float = 600) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "timeout"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


async def probe(path: Path, with_tags: bool = False) -> dict:
    rc, out, _ = await run("ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path))
    if rc != 0:
        return {}
    data = json.loads(out or "{}")
    fmt = data.get("format", {})
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    fps = None
    try:
        fps = round(float(Fraction(v.get("avg_frame_rate") or "0/1")), 2) or None
    except (ValueError, ZeroDivisionError):
        pass
    out = {
        "duration": float(fmt["duration"]) if fmt.get("duration") else None,
        "width": v.get("width"), "height": v.get("height"),
        "vcodec": v.get("codec_name", ""), "acodec": a.get("codec_name", ""),
        "fps": fps,
        "bitrate": int(fmt["bit_rate"]) if fmt.get("bit_rate") else None,
        "filesize": path.stat().st_size,
    }
    if with_tags:
        out["_tags"] = {k.lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    return out


async def remux(src: Path, dst: Path) -> bool:
    """Stream-copy into MP4 (faststart) so the library file is seekable everywhere, browsers included."""
    tmp = dst.with_suffix(".tmp.mp4")
    rc, _, err = await run("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                           "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart",
                           "-f", "mp4", str(tmp))
    if rc != 0:
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(dst)
    return True


async def screenshot(src: Path, dst: Path, duration: float | None) -> bool:
    at = max(0.0, (duration or 10) * 0.10)
    rc, _, _ = await run("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{at:.2f}", "-i", str(src),
                         "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", str(dst))
    return rc == 0 and dst.exists()


async def preview(src: Path, dst: Path, duration: float | None, seconds: int = 5, fmt: str = "webp") -> bool:
    """Short looping clip taken from ~30% into the video (skips intros)."""
    dur = duration or 0
    at = dur * 0.30 if dur > seconds * 2 else 0
    base = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{at:.2f}", "-t", str(seconds), "-i", str(src), "-an"]
    if fmt == "gif":
        vf = "fps=10,scale=320:-2:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];[b][p]paletteuse=dither=bayer"
        cmd = [*base, "-vf", vf, "-loop", "0", str(dst)]
    else:
        cmd = [*base, "-vf", "fps=10,scale=320:-2", "-c:v", "libwebp_anim", "-quality", "60", "-loop", "0", str(dst)]
    rc, _, _ = await run(*cmd)
    return rc == 0 and dst.exists()
