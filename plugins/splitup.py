import os
import math
import asyncio
import subprocess
import aiohttp
import logging
import uuid
import shutil

from pyrogram import Client, filters
from plugins.live_rec2 import upload_and_start_new_file


# ==========================================
# CONFIGURATION
# ==========================================

DOWNLOAD_DIR = "./downloads/splitup"

MAX_PART_SIZE = 1_800_000_000  # 1.8 GB

DOWNLOAD_CHUNK = 1024 * 1024

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

logging.basicConfig(level=logging.INFO)
LOGGER = logging.getLogger(__name__)


# ==========================================
# FFPROBE HELPERS
# ==========================================

def run_command(command, timeout=None):

    return subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout
    )


def get_duration(path):
    """
    Detect duration using:
    1. Container duration
    2. Video stream duration
    3. Audio stream duration
    4. Packet timestamps as fallback
    """

    try:

        result = run_command([
            "ffprobe",
            "-v", "error",
            "-show_entries",
            "format=duration:stream=duration,duration_ts,time_base",
            "-of", "json",
            path
        ], timeout=120)

        if result.returncode == 0:

            import json

            data = json.loads(result.stdout)

            durations = []

            format_duration = data.get(
                "format", {}
            ).get("duration")

            if format_duration:
                try:
                    value = float(format_duration)

                    if math.isfinite(value) and value > 0:
                        durations.append(value)

                except Exception:
                    pass

            for stream in data.get("streams", []):

                try:

                    duration = stream.get("duration")

                    if duration:
                        value = float(duration)

                        if math.isfinite(value) and value > 0:
                            durations.append(value)
                            continue

                    duration_ts = stream.get("duration_ts")
                    time_base = stream.get("time_base")

                    if duration_ts and time_base:

                        numerator, denominator = map(
                            int,
                            time_base.split("/")
                        )

                        value = (
                            int(duration_ts)
                            * numerator
                            / denominator
                        )

                        if value > 0 and math.isfinite(value):
                            durations.append(value)

                except Exception:
                    continue

            if durations:
                return max(durations)

    except Exception as e:

        LOGGER.warning("Duration detection error: %s", e)

    # Last fallback: packet timestamps
    try:

        result = run_command([
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,duration_time",
            "-of", "csv=p=0",
            path
        ], timeout=300)

        if result.returncode == 0:

            timestamps = []

            for line in result.stdout.splitlines():

                try:

                    values = line.split(",")

                    pts = float(values[0])

                    if math.isfinite(pts):
                        timestamps.append(pts)

                except Exception:
                    continue

            if len(timestamps) >= 2:

                duration = max(timestamps) - min(timestamps)

                if duration > 0:
                    return duration

    except Exception as e:

        LOGGER.warning("Packet duration error: %s", e)

    return 0.0


def is_valid_video(path):

    try:

        result = run_command([
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0",
            path
        ], timeout=60)

        return (
            result.returncode == 0
            and "video" in result.stdout.lower()
        )

    except Exception:
        return False


def get_size(path):
    return os.path.getsize(path)


# ==========================================
# DOWNLOAD
# ==========================================

async def download_video(url, output):

    # Try yt-dlp
    try:

        process = await asyncio.create_subprocess_exec(

            "yt-dlp",

            "--no-playlist",
            "--no-warnings",

            "-f", "bestvideo+bestaudio/best",

            "--merge-output-format", "mkv",

            "-o", output,

            url,

            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE

        )

        stdout, stderr = await process.communicate()

        if process.returncode == 0:

            if (
                os.path.exists(output)
                and get_size(output) > 0
                and is_valid_video(output)
            ):
                return output

        LOGGER.warning(
            "yt-dlp failed: %s",
            stderr.decode(errors="ignore")[-2000:]
        )

    except Exception as e:

        LOGGER.warning("yt-dlp error: %s", e)

    # Remove invalid download
    try:
        if os.path.exists(output):
            os.remove(output)
    except Exception:
        pass

    # Direct HTTP fallback
    try:

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None)
        ) as session:

            async with session.get(
                url,
                allow_redirects=True
            ) as response:

                response.raise_for_status()

                content_type = response.headers.get(
                    "Content-Type", ""
                ).lower()

                if (
                    "text/html" in content_type
                    or "application/json" in content_type
                ):
                    raise ValueError(
                        f"URL returned {content_type}, not a video."
                    )

                with open(output, "wb") as file:

                    async for chunk in response.content.iter_chunked(
                        DOWNLOAD_CHUNK
                    ):

                        file.write(chunk)

        if is_valid_video(output):
            return output

    except Exception as e:

        LOGGER.error("HTTP download failed: %s", e)

    return None


# ==========================================
# SPLITTER
# ==========================================

def split_video(source, output_dir):

    duration = get_duration(source)

    if duration <= 0:

        raise ValueError(
            "Cannot detect video duration. "
            "The downloaded file may be incomplete or unsupported."
        )

    if get_size(source) <= MAX_PART_SIZE:
        return [source]

    parts = []

    counter = 0

    def recursive_split(input_file, start, length, depth=0):

        nonlocal counter

        if depth > 12:
            raise ValueError("Maximum splitting depth reached.")

        file_size = get_size(input_file)

        if file_size <= MAX_PART_SIZE:

            parts.append(input_file)
            return

        if length <= 2:

            raise ValueError(
                "Cannot split this video into smaller parts."
            )

        half = length / 2

        segments = [
            (start, half),
            (start + half, length - half)
        ]

        for segment_start, segment_duration in segments:

            counter += 1

            output = os.path.join(
                output_dir,
                f"part_{counter:04d}.mkv"
            )

            command = [

                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",

                "-ss", str(segment_start),

                "-i", input_file,

                "-t", str(segment_duration),

                "-map", "0:v?",
                "-map", "0:a?",

                "-c", "copy",

                "-avoid_negative_ts", "make_zero",

                output

            ]

            subprocess.run(
                command,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )

            if not os.path.exists(output):

                raise RuntimeError(
                    "FFmpeg failed to create a split."
                )

            if get_size(output) == 0:

                raise RuntimeError(
                    "Generated part is empty."
                )

            actual_size = get_size(output)

            if actual_size > MAX_PART_SIZE:

                part_duration = get_duration(output)

                if part_duration <= 0:

                    raise ValueError(
                        "Cannot determine duration of oversized part."
                    )

                recursive_split(
                    output,
                    0,
                    part_duration,
                    depth + 1
                )

                os.remove(output)

            else:

                parts.append(output)

    recursive_split(
        source,
        0,
        duration
    )

    # Final verification
    for part in parts:

        if get_size(part) > MAX_PART_SIZE:

            raise ValueError(
                "Generated part exceeds 1.8 GB."
            )

    return parts


# ==========================================
# /SPLITUP COMMAND
# ==========================================

@Client.on_message(filters.command("splitup"))
async def splitup_command(bot, message):

    if len(message.command) < 2:

        return await message.reply_text(
            "❌ **Usage:**\n\n"
            "`/splitup https://example.com/video.mp4`\n\n"
            "Automatically splits videos into 1.8 GB parts."
        )

    user_id = (
        message.from_user.id
        if message.from_user
        else 0
    )

    url = message.command[1]

    job_id = uuid.uuid4().hex[:10]

    job_dir = os.path.abspath(
        os.path.join(
            DOWNLOAD_DIR,
            f"{user_id}_{job_id}"
        )
    )

    os.makedirs(job_dir, exist_ok=True)

    input_path = os.path.join(
        job_dir,
        "original.mkv"
    )

    msg = await message.reply_text(
        "⏳ **Downloading video...**"
    )

    try:

        # ==================================
        # DOWNLOAD
        # ==================================

        downloaded = await download_video(
            url,
            input_path
        )

        if not downloaded:

            raise ValueError(
                "Download failed or URL did not return a valid video."
            )

        original_size = get_size(input_path)

        duration = get_duration(input_path)

        if duration <= 0:

            raise ValueError(
                "Video downloaded but duration could not be detected."
            )

        await msg.edit_text(

            "✅ **Download completed!**\n\n"

            f"📦 Size: `{original_size / (1024**3):.2f} GB`\n"

            f"⏱ Duration: `{duration / 60:.2f} minutes`\n\n"

            "✂️ Splitting video..."

        )

        # ==================================
        # SPLIT
        # ==================================

        parts = await asyncio.to_thread(
            split_video,
            input_path,
            job_dir
        )

        if not parts:

            raise ValueError(
                "No parts were generated."
            )

        total = len(parts)

        total_size = sum(
            get_size(part)
            for part in parts
        )

        await msg.edit_text(

            "✅ **Splitting completed!**\n\n"

            f"🎞 Parts: `{total}`\n"

            f"📦 Total: `{total_size / (1024**3):.2f} GB`\n\n"

            "🚀 Starting uploads..."

        )

        # ==================================
        # UPLOAD
        # ==================================

        for index, part in enumerate(parts, 1):

            part_size = get_size(part)

            if part_size > MAX_PART_SIZE:

                raise ValueError(
                    f"Part {index} exceeds upload limit."
                )

            await msg.edit_text(

                "🚀 **Uploading video parts**\n\n"

                f"📤 Part: `{index}/{total}`\n"

                f"📦 Size: `{part_size / (1024**2):.2f} MB`\n"

                f"📊 Progress: `{index}/{total}`"

            )

            await upload_and_start_new_file(
                bot,
                msg,
                part,
                0
            )

        await msg.edit_text(

            "✅ **All parts uploaded successfully!**\n\n"

            f"🎞 Total Parts: `{total}`\n"

            f"📦 Total Size: `{total_size / (1024**3):.2f} GB`"

        )

    except Exception as e:

        LOGGER.exception("Splitup error")

        try:

            await msg.edit_text(

                "❌ **Splitup Failed**\n\n"

                f"`{str(e)[:2500]}`"

            )

        except Exception:
            pass

    finally:

        shutil.rmtree(
            job_dir,
            ignore_errors=True
            )
