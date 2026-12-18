import io
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Protect against image decompression bombs
Image.MAX_IMAGE_PIXELS = 40_000_000

ASPECT_RATIO_VALUES: dict[str, float] = {
    "1:1": 1.0,
    "4:5": 0.8,
    "2:3": 2.0 / 3.0,
    "16:9": 16.0 / 9.0,
    "9:16": 9.0 / 16.0,
    "1.91:1": 1.91,
}

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_INPUT_FMT_RE = re.compile(r"Input #0,\s*([^,\s]+)")
_VIDEO_STREAM_RE = re.compile(
    r"Stream #\d+:\d+.*?:\s*Video:\s*([^,\s(]+).*?,\s*(\d{2,5})x(\d{2,5})",
    re.DOTALL,
)
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:fps|tbr)")
_AUDIO_STREAM_RE = re.compile(r"Stream #\d+:\d+.*?:\s*Audio:\s*([^,\s(]+)")
_ROTATION_RE = re.compile(r"rotation of (-?\d+(?:\.\d+)?) degrees", re.IGNORECASE)


def resolve_ffmpeg_executable(settings: Settings) -> str | None:
    """Resolve an FFmpeg binary from settings, PATH, or bundled imageio-ffmpeg."""
    configured = (settings.FFMPEG_PATH or "").strip()
    if configured:
        found = shutil.which(configured)
        if found:
            return found
        if Path(configured).is_file():
            return configured

    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path

    try:
        import imageio_ffmpeg

        exe = str(imageio_ffmpeg.get_ffmpeg_exe() or "")
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        return None
    return None


def resolve_ffprobe_executable(settings: Settings) -> str | None:
    """Resolve FFprobe if installed next to FFmpeg or on PATH."""
    configured = (settings.FFPROBE_PATH or "").strip()
    if configured:
        found = shutil.which(configured)
        if found:
            return found
        if Path(configured).is_file():
            return configured

    on_path = shutil.which("ffprobe")
    if on_path:
        return on_path

    ffmpeg_exe = resolve_ffmpeg_executable(settings)
    if ffmpeg_exe:
        sibling = Path(ffmpeg_exe).with_name(
            "ffprobe.exe" if ffmpeg_exe.lower().endswith(".exe") else "ffprobe"
        )
        if sibling.is_file():
            return str(sibling)
    return None


def _parse_rate(rate_str: str | None) -> float | None:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return None
    if "/" in rate_str:
        parts = rate_str.split("/", 1)
        try:
            num = float(parts[0])
            den = float(parts[1])
            return round(num / den, 3) if den > 0 else None
        except ValueError:
            return None
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return None


def _parse_ffmpeg_stderr_metadata(stderr_text: str) -> dict[str, Any]:
    duration_seconds: float | None = None
    dur_match = _DURATION_RE.search(stderr_text)
    if dur_match:
        h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        duration_seconds = round(h * 3600 + m * 60 + s, 3)

    container_format: str | None = None
    fmt_match = _INPUT_FMT_RE.search(stderr_text)
    if fmt_match:
        container_format = fmt_match.group(1).strip().lower()

    video_codec: str | None = None
    width: int | None = None
    height: int | None = None
    frame_rate: float | None = None
    vid_match = _VIDEO_STREAM_RE.search(stderr_text)
    if vid_match:
        video_codec = vid_match.group(1).strip().lower()
        width = int(vid_match.group(2))
        height = int(vid_match.group(3))
        stream_line = stderr_text[vid_match.start() :].splitlines()[0]
        fps_match = _FPS_RE.search(stream_line)
        if fps_match:
            frame_rate = round(float(fps_match.group(1)), 3)

    rot_match = _ROTATION_RE.search(stderr_text)
    if rot_match and width and height:
        try:
            angle = abs(round(float(rot_match.group(1)))) % 360
            if angle in (90, 270):
                width, height = height, width
        except ValueError:
            pass

    audio_match = _AUDIO_STREAM_RE.search(stderr_text)
    audio_codec = audio_match.group(1).strip().lower() if audio_match else None
    aspect_ratio = round(width / height, 4) if width and height and height > 0 else None

    return {
        "parsed": width is not None or duration_seconds is not None,
        "duration_seconds": duration_seconds,
        "width": width,
        "height": height,
        "aspect_ratio": aspect_ratio,
        "frame_rate": frame_rate,
        "container_format": container_format,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "has_audio": audio_codec is not None,
    }


def inspect_video_metadata_sync(settings: Settings, file_url_or_path: str) -> dict[str, Any]:
    """Extract video metadata safely via ffprobe (or ffmpeg -i fallback) without shell=True."""
    ffprobe_exe = resolve_ffprobe_executable(settings)
    ffmpeg_exe = resolve_ffmpeg_executable(settings)

    if ffprobe_exe:
        try:
            proc = subprocess.run(  # noqa: S603
                [
                    ffprobe_exe,
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    file_url_or_path,
                ],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                data = json.loads(proc.stdout)
                fmt = data.get("format") or {}
                duration = float(fmt["duration"]) if fmt.get("duration") else None
                container = (fmt.get("format_name") or "").split(",")[0].strip().lower() or None
                overall_bitrate = int(fmt["bit_rate"]) if fmt.get("bit_rate") else None
                width: int | None = None
                height: int | None = None
                fps: float | None = None
                vcodec: str | None = None
                acodec: str | None = None
                vbitrate: int | None = None
                abitrate: int | None = None
                pix_fmt: str | None = None
                rotation = 0
                for stream in data.get("streams", []):
                    stype = stream.get("codec_type")
                    if stype == "video" and width is None:
                        width = int(stream["width"]) if stream.get("width") else None
                        height = int(stream["height"]) if stream.get("height") else None
                        vcodec = (stream.get("codec_name") or "").lower() or None
                        pix_fmt = (stream.get("pix_fmt") or "").lower() or None
                        vbitrate = int(stream["bit_rate"]) if stream.get("bit_rate") else None
                        fps = _parse_rate(stream.get("avg_frame_rate") or stream.get("r_frame_rate"))
                        for side in stream.get("side_data_list", []):
                            if "rotation" in side:
                                try:
                                    rotation = abs(round(float(side["rotation"]))) % 360
                                except (TypeError, ValueError):
                                    rotation = 0
                    elif stype == "audio" and acodec is None:
                        acodec = (stream.get("codec_name") or "").lower() or None
                        abitrate = int(stream["bit_rate"]) if stream.get("bit_rate") else None
                if rotation in (90, 270) and width and height:
                    width, height = height, width
                aspect_ratio = round(width / height, 4) if width and height and height > 0 else None
                return {
                    "ffprobe_available": True,
                    "ffmpeg_available": ffmpeg_exe is not None,
                    "parsed": width is not None or duration is not None,
                    "duration_seconds": round(duration, 3) if duration is not None else None,
                    "width": width,
                    "height": height,
                    "aspect_ratio": aspect_ratio,
                    "frame_rate": fps,
                    "container_format": container,
                    "video_codec": vcodec,
                    "audio_codec": acodec,
                    "has_audio": acodec is not None,
                    "bit_rate": overall_bitrate,
                    "video_bitrate_bps": vbitrate,
                    "audio_bitrate_bps": abitrate,
                    "pix_fmt": pix_fmt,
                }
        except Exception as exc:
            logger.warning("ffprobe_inspection_failed", error=type(exc).__name__)

    if ffmpeg_exe:
        try:
            proc = subprocess.run(  # noqa: S603
                [ffmpeg_exe, "-hide_banner", "-i", file_url_or_path],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
            parsed = _parse_ffmpeg_stderr_metadata(proc.stderr or "")
            return {
                "ffprobe_available": False,
                "ffmpeg_available": True,
                **parsed,
            }
        except Exception as exc:
            logger.warning("ffmpeg_probe_failed", error=type(exc).__name__)
            return {"ffprobe_available": False, "ffmpeg_available": True, "parsed": False}

    return {"ffprobe_available": False, "ffmpeg_available": False, "parsed": False}


def extract_video_frame_jpeg_sync(
    settings: Settings,
    file_url_or_path: str,
    *,
    timestamp_seconds: float = 0.0,
    max_width: int = 1080,
) -> bytes | None:
    """Extract a single JPEG video frame at the requested timestamp using FFmpeg."""
    ffmpeg_exe = resolve_ffmpeg_executable(settings)
    if not ffmpeg_exe:
        return None
    ts = max(0.0, timestamp_seconds)
    try:
        proc = subprocess.run(  # noqa: S603
            [
                ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{ts:.3f}",
                "-i",
                file_url_or_path,
                "-frames:v",
                "1",
                "-vf",
                f"scale='min(iw,{max_width})':-2",
                "-q:v",
                "3",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return bytes(proc.stdout)
    except Exception as exc:
        logger.warning("ffmpeg_frame_extract_failed", error=type(exc).__name__)
    return None


def _composite_to_rgb(img: Image.Image) -> Image.Image:
    """Flatten transparent PNG/WEBP/GIF channels cleanly onto white RGB rather than black."""
    if img.mode == "P" and "transparency" in img.info:
        img = img.convert("RGBA")
    if img.mode in ("RGBA", "LA"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def process_initial_image_bytes(
    raw_bytes: bytes, *, generate_jpeg_derivative: bool = False, max_derivative_width: int = 4096
) -> tuple[int, int, bytes, bytes | None]:
    """Validate uploaded image, build lightweight UI thumbnail, and high-res JPEG copy only when needed."""
    with Image.open(io.BytesIO(raw_bytes)) as verify_img:
        verify_img.verify()

    with Image.open(io.BytesIO(raw_bytes)) as img:
        img_oriented = ImageOps.exif_transpose(img)
        if getattr(img_oriented, "is_animated", False):
            img_oriented.seek(0)
        width, height = img_oriented.size
        rgb = _composite_to_rgb(img_oriented)

        thumb = rgb.copy()
        thumb.thumbnail((512, 512), Image.Resampling.LANCZOS)
        thumb_buf = io.BytesIO()
        thumb.save(thumb_buf, format="JPEG", quality=82, optimize=True)

        derivative: bytes | None = None
        if generate_jpeg_derivative:
            full = rgb.copy()
            # Preserve original resolution unless exceedingly large; keep crisp 4:4:4 chroma subsampling
            if max_derivative_width and full.width > max_derivative_width:
                new_h = max(1, round(full.height * (max_derivative_width / full.width)))
                full = full.resize((max_derivative_width, new_h), Image.Resampling.LANCZOS)
            deriv_buf = io.BytesIO()
            full.save(deriv_buf, format="JPEG", quality=95, subsampling=0, optimize=True)
            # If above Instagram's 8 MiB JPEG ceiling, step down quality slightly without shrinking dimensions first
            if deriv_buf.tell() > 7_800_000:
                deriv_buf = io.BytesIO()
                full.save(deriv_buf, format="JPEG", quality=90, optimize=True)
            derivative = deriv_buf.getvalue()

        return width, height, thumb_buf.getvalue(), derivative


def _center_box_for_ratio(
    left: int, top: int, right: int, bottom: int, target_ratio: float
) -> tuple[int, int, int, int]:
    """Crop symmetrically within [left..right, top..bottom] to match target_ratio without stretching."""
    w = max(2, right - left)
    h = max(2, bottom - top)
    current = w / h
    if abs(current - target_ratio) <= 0.005:
        return left, top, right, bottom
    if current > target_ratio:
        new_w = max(2, round(h * target_ratio))
        dx = (w - new_w) // 2
        return left + dx, top, left + dx + new_w, bottom
    new_h = max(2, round(w / target_ratio))
    dy = (h - new_h) // 2
    return left, top + dy, right, top + dy + new_h


def process_image_transform_sync(
    raw_bytes: bytes,
    *,
    aspect_ratio: str = "original",
    crop_x: float = 0.0,
    crop_y: float = 0.0,
    crop_width: float = 1.0,
    crop_height: float = 1.0,
    rotation: int = 0,
    max_width: int | None = None,
    output_format: str = "JPEG",
) -> tuple[int, int, bytes, bytes]:
    """Apply real crop, rotation, and high-quality output encoding without unnecessary downscaling."""
    with Image.open(io.BytesIO(raw_bytes)) as verify_img:
        verify_img.verify()

    with Image.open(io.BytesIO(raw_bytes)) as img:
        oriented = ImageOps.exif_transpose(img)
        if getattr(oriented, "is_animated", False):
            oriented.seek(0)
        fmt_upper = output_format.upper().strip()
        working = (
            oriented.convert("RGBA")
            if fmt_upper == "PNG" and oriented.mode in ("RGBA", "LA", "P")
            else _composite_to_rgb(oriented)
        )

        norm_rot = rotation % 360
        if norm_rot == 90:
            working = working.transpose(Image.Transpose.ROTATE_270)
        elif norm_rot == 180:
            working = working.transpose(Image.Transpose.ROTATE_180)
        elif norm_rot == 270:
            working = working.transpose(Image.Transpose.ROTATE_90)

        w, h = working.size
        cx = max(0.0, min(0.99, crop_x))
        cy = max(0.0, min(0.99, crop_y))
        cw = max(0.01, min(1.0 - cx, crop_width))
        ch = max(0.01, min(1.0 - cy, crop_height))

        left = max(0, min(w - 2, round(cx * w)))
        top = max(0, min(h - 2, round(cy * h)))
        right = max(left + 2, min(w, left + round(cw * w)))
        bottom = max(top + 2, min(h, top + round(ch * h)))

        target_ratio = ASPECT_RATIO_VALUES.get(aspect_ratio)
        if target_ratio is not None:
            left, top, right, bottom = _center_box_for_ratio(left, top, right, bottom, target_ratio)

        cropped = working.crop((left, top, right, bottom))
        out_w, out_h = cropped.size
        if max_width is not None and out_w > max_width:
            scaled_h = max(2, round(out_h * (max_width / out_w)))
            cropped = cropped.resize((max_width, scaled_h), Image.Resampling.LANCZOS)
            out_w, out_h = cropped.size

        out_buf = io.BytesIO()
        if fmt_upper == "PNG":
            cropped.save(out_buf, format="PNG", optimize=True)
        else:
            rgb_out = _composite_to_rgb(cropped)
            rgb_out.save(out_buf, format="JPEG", quality=95, subsampling=0, optimize=True)
            if out_buf.tell() > 7_800_000 and max_width is not None and max_width <= 2048:
                out_buf = io.BytesIO()
                rgb_out.save(out_buf, format="JPEG", quality=92, optimize=True)

        thumb = _composite_to_rgb(cropped).copy()
        thumb.thumbnail((512, 512), Image.Resampling.LANCZOS)
        thumb_buf = io.BytesIO()
        thumb.save(thumb_buf, format="JPEG", quality=82, optimize=True)
        return out_w, out_h, out_buf.getvalue(), thumb_buf.getvalue()


def process_video_transform_with_callback_sync(
    settings: Settings,
    *,
    input_url: str,
    source_width: int | None,
    source_height: int | None,
    source_duration: float | None,
    has_audio: bool,
    aspect_ratio: str = "original",
    crop_x: float = 0.0,
    crop_y: float = 0.0,
    crop_width: float = 1.0,
    crop_height: float = 1.0,
    trim_start: float | None = None,
    trim_end: float | None = None,
    rotation: int = 0,
    preserve_audio: bool = True,
    max_width: int | None = 1920,
    source_ffprobe: dict[str, Any] | None = None,
    on_output_file: Any,
) -> dict[str, Any]:
    """Run FFmpeg video trim/crop/rotate cleanly, using lossless copy when possible and high-quality H.264/AAC otherwise."""
    ffmpeg_exe = resolve_ffmpeg_executable(settings)
    if not ffmpeg_exe:
        raise RuntimeError("FFmpeg is not installed or available in this runtime.")

    probed = dict(source_ffprobe or {})
    src_w = int(source_width or probed.get("width") or 0)
    src_h = int(source_height or probed.get("height") or 0)
    if src_w < 2 or src_h < 2 or not probed:
        probed = inspect_video_metadata_sync(settings, input_url)
        src_w = src_w or int(probed.get("width") or 1080)
        src_h = src_h or int(probed.get("height") or 1920)
        if source_duration is None:
            source_duration = probed.get("duration_seconds")
        has_audio = bool(probed.get("has_audio", has_audio))

    norm_rot = rotation % 360
    rot_filters: list[str] = []
    if norm_rot == 90:
        rot_filters.append("transpose=1")
        src_w, src_h = src_h, src_w
    elif norm_rot == 180:
        rot_filters.extend(["transpose=1", "transpose=1"])
    elif norm_rot == 270:
        rot_filters.append("transpose=2")
        src_w, src_h = src_h, src_w

    cx = max(0.0, min(0.99, crop_x))
    cy = max(0.0, min(0.99, crop_y))
    cw = max(0.02, min(1.0 - cx, crop_width))
    ch = max(0.02, min(1.0 - cy, crop_height))

    left = max(0, min(src_w - 2, round(cx * src_w)))
    top = max(0, min(src_h - 2, round(cy * src_h)))
    right = max(left + 2, min(src_w, left + round(cw * src_w)))
    bottom = max(top + 2, min(src_h, top + round(ch * src_h)))

    target_ratio = ASPECT_RATIO_VALUES.get(aspect_ratio)
    if target_ratio is not None:
        left, top, right, bottom = _center_box_for_ratio(left, top, right, bottom, target_ratio)

    crop_w = max(2, (right - left) - ((right - left) % 2))
    crop_h = max(2, (bottom - top) - ((bottom - top) % 2))
    left = max(0, min(src_w - crop_w, left - (left % 2)))
    top = max(0, min(src_h - crop_h, top - (top % 2)))

    is_uncropped = (
        abs(cx) < 1e-4
        and abs(cy) < 1e-4
        and abs(cw - 1.0) < 1e-4
        and abs(ch - 1.0) < 1e-4
        and aspect_ratio == "original"
        and norm_rot == 0
    )
    src_vcodec = str(probed.get("video_codec") or "").lower()
    src_acodec = str(probed.get("audio_codec") or "").lower()
    src_container = str(probed.get("container_format") or "").lower()
    within_cap = max_width is None or crop_w <= int(max_width)
    can_stream_copy = (
        is_uncropped
        and within_cap
        and src_vcodec == "h264"
        and ("mp4" in src_container or "mov" in src_container)
        and (not has_audio or (preserve_audio and src_acodec == "aac"))
    )

    vf_parts = [*rot_filters]
    if not is_uncropped:
        vf_parts.append(f"crop={crop_w}:{crop_h}:{left}:{top}")
    if max_width is not None and crop_w > int(max_width):
        vf_parts.append(f"scale='min(iw,{int(max_width)})':-2")
    vf_parts.extend(["setsar=1", "pad=ceil(iw/2)*2:ceil(ih/2)*2"])

    src_abitrate = int(probed.get("audio_bitrate_bps") or 0)
    target_abitrate = "256k" if src_abitrate >= 220000 else "192k"

    with tempfile.TemporaryDirectory(prefix="ss_media_") as tmpdir:
        out_path = Path(tmpdir) / "processed.mp4"
        ran_copy = False
        if can_stream_copy:
            copy_cmd: list[str] = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error"]
            if trim_start is not None and trim_start > 0:
                copy_cmd.extend(["-ss", f"{float(trim_start):.3f}"])
            copy_cmd.extend(["-i", input_url])
            if trim_end is not None:
                start_val = float(trim_start or 0.0)
                dur = max(0.5, float(trim_end) - start_val)
                copy_cmd.extend(["-t", f"{dur:.3f}"])
            copy_cmd.extend(["-c", "copy", "-movflags", "+faststart", str(out_path)])
            copy_proc = subprocess.run(  # noqa: S603
                copy_cmd, capture_output=True, text=True, timeout=120, check=False
            )
            if copy_proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                ran_copy = True

        if not ran_copy:
            cmd: list[str] = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error"]
            if trim_start is not None and trim_start > 0:
                cmd.extend(["-ss", f"{float(trim_start):.3f}"])
            cmd.extend(["-i", input_url])
            if trim_end is not None:
                start_val = float(trim_start or 0.0)
                dur = max(0.5, float(trim_end) - start_val)
                cmd.extend(["-t", f"{dur:.3f}"])
            cmd.extend(
                [
                    "-vf",
                    ",".join(vf_parts),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-crf",
                    "18",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                ]
            )
            if preserve_audio and has_audio:
                cmd.extend(["-c:a", "aac", "-b:a", target_abitrate, "-ar", "48000", "-ac", "2"])
            else:
                cmd.append("-an")
            cmd.append(str(out_path))

            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)  # noqa: S603
            if proc.returncode != 0 or not out_path.is_file():
                err_tail = (proc.stderr or "FFmpeg video processing failed.").strip()[-240:]
                raise RuntimeError(f"Video processing failed: {err_tail}")

        out_size = int(out_path.stat().st_size)
        out_meta = inspect_video_metadata_sync(settings, str(out_path))
        thumb_bytes = extract_video_frame_jpeg_sync(settings, str(out_path), timestamp_seconds=0.1)
        result_extra = on_output_file(out_path, out_size, out_meta, thumb_bytes)

        return {
            "file_size_bytes": out_size,
            "metadata": out_meta,
            "thumb_bytes": thumb_bytes,
            "stream_copied": ran_copy,
            **(result_extra if isinstance(result_extra, dict) else {}),
        }
