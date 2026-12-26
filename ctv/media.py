"""ffmpeg/ffprobe helpers: probe, remux, screenshot, animated preview."""
from __future__ import annotations

import asyncio
import logging
import json
import re
from fractions import Fraction
from pathlib import Path

log = logging.getLogger(__name__)

TMP_SUFFIX = ".tmp.mp4"   # remux() writes here first; left over only by a crash


async def run(*cmd: str, timeout: float = 600) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "timeout"
    except BaseException:   # cancelled: don't leave ffmpeg running (and writing files) on its own
        if proc.returncode is None:
            proc.kill()
        raise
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
    tmp = dst.with_suffix(TMP_SUFFIX)
    try:
        rc, _, err = await run("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                               "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart",
                               "-f", "mp4", str(tmp))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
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


async def fetch_image(url: str, dst: Path) -> bool:
    """A picture from the web (a source's thumbnail), scaled like a screenshot."""
    if not url.startswith(("http://", "https://")):
        return False
    rc, _, _ = await run("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-rw_timeout", "20000000",
                         "-protocol_whitelist", "http,https,tcp,tls", "-i", url,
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


# -- smart cut ---------------------------------------------------------------------
# Re-encode only the frames from the start point to the next keyframe; copy everything after it unchanged.
_HEAD_ENC = {
    "h264": ["-c:v", "libx264", "-preset", "medium", "-crf", "16"],
    "vp9": ["-c:v", "libvpx-vp9", "-crf", "20", "-b:v", "0", "-deadline", "good", "-cpu-used", "4"],
    "av1": ["-c:v", "libsvtav1", "-crf", "24", "-preset", "8"],
}
_H264_PROFILES = {"High": "high", "Main": "main", "Constrained Baseline": "baseline", "Baseline": "baseline"}
_AUDIO_MSG = re.compile(r"^\[(opus|aac|mp3|mp3float|vorbis|ac3|eac3|flac|libopus)\b")
_FF = ("ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y")


class CutError(Exception):
    """A cut step failed (user-facing message)."""


async def _ff(*args: str, timeout: float = 3600) -> str:
    rc, out, err = await run(*args, timeout=timeout)
    if rc != 0:
        raise CutError(f"{args[0]}: {(err.strip().splitlines() or ['failed'])[-1][:300]}")
    return out


async def _streams(src: Path) -> tuple[dict, dict | None]:
    data = json.loads(await _ff("ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(src)) or "{}")
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        raise CutError("The file has no video stream")
    return v, next((s for s in streams if s.get("codec_type") == "audio"), None)


async def _packets(src: Path, a: float, b: float) -> list[tuple[float, bool, float]]:
    """Video packets between a and b seconds: (pts, keyframe, dts), sorted by pts. Packet flags work for
    every codec (ffprobe's -skip_frame nokey lists all VP9 frames)."""
    out = await _ff("ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{max(0.0, a):.3f}%{b:.3f}",
                    "-show_entries", "packet=pts_time,dts_time,flags", "-of", "csv=p=0", str(src))
    rows = []
    for line in out.splitlines():
        p = line.split(",")
        if len(p) >= 3 and p[0] not in ("", "N/A"):
            pts = float(p[0])
            rows.append((pts, "K" in p[2], float(p[1]) if p[1] not in ("", "N/A") else pts))
    return sorted(rows)


def _color_args(v: dict) -> list[str]:
    out = []
    for key, opt in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                     ("color_space", "-colorspace"), ("color_range", "-color_range")):
        if v.get(key) and v[key] != "unknown":
            out += [opt, v[key]]
    return out


async def _check(path: Path, want: float, head: float) -> float:
    """The cut's duration (must be close to `want`); decodes its start and end to catch broken joins."""
    info = await probe(path)
    dur = info.get("duration") or 0
    if abs(dur - want) > 0.5:
        raise CutError(f"the cut is {dur:.1f} s long instead of {want:.1f} s")
    for args in (["-t", f"{head + 5:.3f}", "-i", str(path)], ["-sseof", "-5", "-i", str(path)]):
        rc, _, err = await run(*_FF, *args, "-map", "0:v:0", "-f", "null", "-")
        # ffmpeg also probes the audio while opening the file: its complaints are not about the join
        errs = [l for l in err.strip().splitlines() if l.strip() and not _AUDIO_MSG.match(l)]
        if rc != 0 or errs:
            raise CutError(f"the cut does not decode cleanly: {(errs or ['?'])[-1][:200]}")
    return dur


async def _exact_cut(src: Path, dst: Path, work: Path, start: float, end: float) -> dict:
    v, a = await _streams(src)
    codec = v.get("codec_name", "")
    if codec not in _HEAD_ENC:
        raise CutError(f"no encoder for {codec or 'this codec'}")
    pk = await _packets(src, start - 1, end + 1)
    s0 = next((t for t, _, _ in pk if t >= start - 1e-3), None)              # first frame at/after the start point
    key = next(((t, d) for t, k, d in pk if k and s0 is not None and t >= s0 - 1e-3), None)
    if s0 is None or key is None or key[0] >= end:
        raise CutError("no keyframe between the start and end points")
    kpts, kdts = key
    ext = "ts" if codec == "h264" else "mkv"
    parts = []
    n_head = sum(1 for t, _, _ in pk if s0 - 1e-3 <= t < kpts - 1e-3)
    if n_head:
        head = work / f"head.{ext}"
        extra = ["-pix_fmt", v.get("pix_fmt") or "yuv420p", *_color_args(v)]
        if codec == "h264":
            extra += ["-profile:v", _H264_PROFILES.get(v.get("profile", ""), "high")]
        await _ff(*_FF, "-ss", f"{s0:.6f}", "-i", str(src), "-map", "0:v:0", "-an", "-sn", "-frames:v", str(n_head),
                  *_HEAD_ENC[codec], *extra, "-force_key_frames", "expr:eq(n,0)", str(head))
        parts.append(head)
    tail = work / f"tail.{ext}"
    # Output-side -ss drops packets by timestamp (exact, independent of the seek index); the DTS of the keyframe
    # keeps the B-frames that are shown after it but stored before.
    ss = ["-ss", f"{kdts - 0.0005:.6f}"] if kdts > 0.001 else []
    bsf = ["-bsf:v", "h264_mp4toannexb,dump_extra"] if codec == "h264" else []
    await _ff(*_FF, "-i", str(src), "-map", "0:v:0", "-an", "-sn", "-c", "copy", *bsf, *ss, "-to", f"{end:.6f}", str(tail))
    parts.append(tail)
    (work / "parts.txt").write_text("".join(f"file '{p.name}'\n" for p in parts))
    video = work / f"video.{ext}"
    await _ff(*_FF, "-f", "concat", "-safe", "0", "-i", str(work / "parts.txt"), "-c", "copy", str(video))
    inputs, maps = ["-i", str(video)], ["-map", "0:v:0"]
    if a:
        audio = work / "audio.mka"
        await _ff(*_FF, "-i", str(src), "-map", "0:a:0", "-vn", "-sn", "-ss", f"{s0:.6f}", "-t", f"{end - s0:.6f}",
                  "-c", "copy", str(audio))
        inputs += ["-i", str(audio)]
        maps += ["-map", "1:a:0"]
    fmt = ["-movflags", "+faststart"] if dst.suffix.lower() in (".mp4", ".m4v", ".mov") else []
    await _ff(*_FF, *inputs, *maps, "-c", "copy", *fmt, str(dst))
    dur = await _check(dst, end - s0, kpts - s0)
    return {"exact": True, "offset": s0, "lead_in": 0.0, "duration": dur, "reencoded": round(kpts - s0, 3)}


async def _keyframe_cut(src: Path, dst: Path, start: float, end: float) -> dict:
    """Fallback: copy from the keyframe before the start point; the caller makes playback skip the lead-in."""
    pk = await _packets(src, start - 120, start + 0.5)
    key = max(((t, d) for t, k, d in pk if k and t <= start + 1e-3), default=(0.0, 0.0))
    kpts, kdts = key
    ss = ["-ss", f"{kdts - 0.0005:.6f}"] if kdts > 0.001 else []
    fmt = ["-movflags", "+faststart"] if dst.suffix.lower() in (".mp4", ".m4v", ".mov") else []
    await _ff(*_FF, "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-c", "copy", *ss, "-to", f"{end:.6f}",
              *fmt, str(dst))
    dur = await _check(dst, end - kpts, 0)
    return {"exact": False, "offset": kpts, "lead_in": round(max(0.0, start - kpts), 3), "duration": dur, "reencoded": 0.0}


async def smart_cut(src: Path, dst: Path, start: float, end: float, work: Path) -> dict:
    """Write the part of `src` between start and end (seconds) to `dst` (same container).
    Returns {exact, offset (where the cut begins in src), lead_in (seconds before the start point that are still in
    the file: only for the keyframe fallback), duration, reencoded (seconds re-encoded)}. `work` is a scratch folder."""
    try:
        return await _exact_cut(src, dst, work, start, end)
    except CutError as e:
        log.warning("Exact cut of %s failed (%s): cutting at the keyframe before the start point", src.name, e)
        dst.unlink(missing_ok=True)
        return await _keyframe_cut(src, dst, start, end)
