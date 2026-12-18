"""Prepare local videos WhatsApp cannot take as they are for its inline media path."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlparse

from astrbot import logger

# The Gateway rejects inline media above 100 MiB (shrink-only limit). The
# transcode budget leaves room for audio and MP4 overhead under that limit.
INLINE_VIDEO_SIZE_LIMIT = 100 * 1024**2
INLINE_VIDEO_BITRATE_BUDGET = 94 * 1024**2
MINIMUM_VIDEO_BITRATE = 100000
# WhatsApp only plays H.264 video with AAC audio. It accepts an upload in any
# codec, but the phone then reports that the file is no longer available.
PLAYABLE_PIXEL_FORMATS = {"yuv420p", "yuvj420p"}


def _local_path(source: str, parsed) -> Path | None:
    """Resolve a local/file-URI source to a filesystem path.

    ``file:///C:/...`` URIs carry a leading slash before the drive letter,
    which Windows reads as a root path on the current drive; strip it so the
    drive form stays valid. Remote URLs yield ``None``.
    """
    if parsed.scheme in {"http", "https"}:
        return None
    if parsed.scheme == "file":
        raw = unquote(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raw = f"//{parsed.netloc}{raw}"
        elif re.fullmatch(r"/[A-Za-z]:/.+", raw):
            raw = raw[1:]
        return Path(raw)
    return Path(source)


def _temp_root() -> str | None:
    """Return AstrBot's temp directory, which the Gateway always accepts media from.

    The Gateway refuses files elsewhere, so the system temp directory is only a
    fallback for AstrBot versions without this helper.
    """
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
    except ImportError:
        return None
    root = Path(get_astrbot_temp_path())
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


async def _probe(path: Path) -> dict:
    """Read the duration and the streams of a local video."""
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=index,codec_type,codec_name,pix_fmt"
            ":stream_disposition=attached_pic",
            "-of",
            "json",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        raw, _ = await asyncio.wait_for(process.communicate(), 30)
    finally:
        await _reap(process)
    if process.returncode:
        raise ValueError("video probe failed")
    return json.loads(raw)


def _video_streams(streams: list[dict]) -> list[dict]:
    """Return the moving-picture streams, leaving out embedded cover art."""
    videos = [
        item
        for item in streams
        if item.get("codec_type") == "video"
        and not (item.get("disposition") or {}).get("attached_pic")
    ]
    if not videos:
        raise ValueError("no video stream")
    return videos


def _playable(streams: list[dict]) -> bool:
    """Tell whether WhatsApp phones can play every probed stream unchanged."""
    return all(
        item.get("codec_name") == "h264" and item.get("pix_fmt") in PLAYABLE_PIXEL_FORMATS
        for item in _video_streams(streams)
    ) and all(
        item.get("codec_name") == "aac"
        for item in streams
        if item.get("codec_type") == "audio"
    )


async def _reap(process) -> None:
    """Stop a helper process that is still running."""
    if process is not None and process.returncode is None:
        process.kill()
        await process.wait()


async def _encode(path: Path, output: Path, probed: dict, oversized: bool) -> None:
    """Write an H.264/AAC copy of ``path`` that fits the inline limit."""
    stream = _video_streams(probed["streams"])[0]["index"]
    duration = float(probed["format"]["duration"])
    if duration <= 0:
        raise ValueError("invalid video duration")
    # Capped bitrate avoids an extra analysis pass.
    bitrate = int(INLINE_VIDEO_BITRATE_BUDGET * 8 / duration) - 128000
    if bitrate < MINIMUM_VIDEO_BITRATE:
        if oversized:
            raise ValueError("video too long for an inline copy")
        bitrate = MINIMUM_VIDEO_BITRATE
    # Only an oversized source should fill the size budget. A small one keeps
    # its quality instead, at up to 720p like WhatsApp's own HD setting, so that
    # changing the codec neither inflates it nor holds the reply up.
    if oversized:
        rate = ["-b:v", str(bitrate)]
        scale = "scale='trunc(min(1280,iw)/2)*2':-2"
    else:
        rate = ["-crf", "23"]
        ratio = "min(1,720/min(iw,ih))"
        scale = f"scale='trunc(iw*{ratio}/2)*2':'trunc(ih*{ratio}/2)*2'"
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        f"0:{stream}",
        "-vf",
        f"{scale},format=yuv420p",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-threads",
        "4",
        *rate,
        "-maxrate",
        str(bitrate),
        "-bufsize",
        str(bitrate * 2),
        "-map",
        "0:a:0?",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(output),
    ]
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(process.wait(), 900)
    finally:
        await _reap(process)
    if process.returncode:
        raise ValueError("video encoding failed")
    if not 0 < output.stat().st_size <= INLINE_VIDEO_SIZE_LIMIT:
        raise ValueError("encoded video exceeds inline limit")


@asynccontextmanager
async def inline_video(source: str):
    """Yield an H.264/AAC copy of an oversized or unplayable local video.

    The copy is removed afterwards.

    Args:
        source: Local file, file URI, or remote URL from a Video component.

    Yields:
        A compatible local copy, or the original source if preparation fails.
    """
    parsed = urlparse(source)
    path = _local_path(source, parsed)
    if (
        parsed.scheme in {"http", "https"}
        or path is None
        or not path.is_file()
    ):
        yield source
        return
    prepared = source
    temporary = None
    # ffmpeg is optional, so a missing ffprobe must not warn about every
    # ordinary video. Warn once it is known that the video needs a copy.
    needed = False
    try:
        try:
            oversized = needed = path.stat().st_size > INLINE_VIDEO_SIZE_LIMIT
            probed = await _probe(path)
            needed = oversized or not _playable(probed["streams"])
            if needed:
                temporary = tempfile.TemporaryDirectory(
                    prefix="astrbot-wa-video-", dir=_temp_root(), ignore_cleanup_errors=True
                )
                output = Path(temporary.name) / "video.mp4"
                await _encode(path, output, probed, oversized)
                prepared = str(output)
        except (OSError, ValueError, KeyError, asyncio.TimeoutError) as exc:
            if needed or not isinstance(exc, FileNotFoundError):
                logger.warning(
                    "WhatsApp inline video preparation failed: %s", type(exc).__name__
                )
        yield prepared
    finally:
        if temporary is not None:
            temporary.cleanup()


async def send_inline_video(client, target, source, caption, **kwargs):
    """Keep the prepared copy alive until the Gateway consumes it."""
    async with inline_video(source) as prepared:
        return await client.send_media(target, "video", prepared, caption, **kwargs)
