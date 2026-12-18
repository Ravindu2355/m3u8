import os
import math
import json
import uuid
import asyncio
import logging
import shutil
import subprocess
import aiohttp
import time

from pyrogram import Client, filters
from plugins.converter import progress_callback
from Func.simples import generate_thumbnail


# ==========================================
# CONFIGURATION
# ==========================================

DOWNLOAD_DIR = "./downloads/splitup"

MAX_PART_SIZE = 1_800_000_000

CHUNK_SIZE = 1024 * 1024

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

LOGGER = logging.getLogger(__name__)


# ==========================================
# FFPROBE
# ==========================================

def probe(path):

    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries",
            "format=duration:stream=duration,duration_ts,time_base",
            "-of", "json",
            path
        ],
        capture_output=True,
        text=True,
        timeout=180
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr[-1000:])

    return json.loads(result.stdout)


def get_duration(path):

    try:

        data = probe(path)

        durations = []

        fmt = data.get("format", {}).get("duration")

        if fmt:
            try:
                value = float(fmt)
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

                elif stream.get("duration_ts") and stream.get("time_base"):

                    numerator, denominator = map(
                        int,
                        stream["time_base"].split("/")
                    )

                    value = (
                        int(stream["duration_ts"])
                        * numerator / denominator
                    )

                    if value > 0:
                        durations.append(value)

            except Exception:
                continue

        if durations:
            return max(durations)

    except Exception as e:
        LOGGER.warning("FFprobe error: %s", e)

    # Fallback: scan packet timestamps
    try:

        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "packet=pts_time",
                "-of", "csv=p=0",
                path
            ],
            capture_output=True,
            text=True,
            timeout=600
        )

        timestamps = []

        for line in result.stdout.splitlines():

            try:
                value = float(line.strip())

                if math.isfinite(value):
                    timestamps.append(value)

            except Exception:
                continue

        if len(timestamps) >= 2:

            duration = max(timestamps) - min(timestamps)

            if duration > 0:
                return duration

    except Exception as e:
        LOGGER.warning("Packet scan failed: %s", e)

    return 0.0


def is_valid_video(path):

    try:

        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=codec_type",
                "-of", "csv=p=0",
                path
            ],
            capture_output=True,
            text=True,
            timeout=60
        )

        return (
            result.returncode == 0
            and "video" in result.stdout.lower()
        )

    except Exception:
        return False


# ==========================================
# DOWNLOAD
# ==========================================

async def download_video(url, output):

    await_status = None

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

        if (
            process.returncode == 0
            and os.path.exists(output)
            and os.path.getsize(output) > 0
            and is_valid_video(output)
        ):
            return output

        LOGGER.warning(
            "yt-dlp failed: %s",
            stderr.decode(errors="ignore")[-1500:]
        )

    except Exception as e:
        LOGGER.warning("yt-dlp error: %s", e)

    # Remove invalid output
    if os.path.exists(output):
        os.remove(output)

    # Direct HTTP fallback
    try:

        timeout = aiohttp.ClientTimeout(total=None)

        async with aiohttp.ClientSession(timeout=timeout) as session:

            async with session.get(
                url,
                allow_redirects=True
            ) as response:

                response.raise_for_status()

                content_type = response.headers.get(
                    "Content-Type", ""
                ).lower()

                if "text/html" in content_type:
                    raise ValueError("URL returned HTML, not video.")

                if "application/json" in content_type:
                    raise ValueError("URL returned JSON, not video.")

                with open(output, "wb") as f:

                    async for chunk in response.content.iter_chunked(
                        CHUNK_SIZE
                    ):
                        f.write(chunk)

        if is_valid_video(output):
            return output

    except Exception as e:

        LOGGER.error("HTTP download error: %s", e)

    return None


# ==========================================
# VIDEO SPLITTER
# ==========================================

def split_video(source, directory):

    duration = get_duration(source)

    if duration <= 0:
        raise ValueError(
            "Cannot detect video duration. "
            "Downloaded file may be incomplete."
        )

    if os.path.getsize(source) <= MAX_PART_SIZE:
        return [source]

    parts = []
    counter = 0

    def recursive_split(input_file, length, depth=0):

        nonlocal counter

        if depth > 12:
            raise ValueError("Maximum split depth reached.")

        size = os.path.getsize(input_file)

        if size <= MAX_PART_SIZE:
            parts.append(input_file)
            return

        if length <= 2:
            raise ValueError("Cannot split this file further.")

        half = length / 2

        for start, segment_duration in [
            (0, half),
            (half, length - half)
        ]:

            counter += 1

            output = os.path.join(
                directory,
                f"split_{counter:04d}.mkv"
            )

            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-y",
                    "-ss", str(start),
                    "-i", input_file,
                    "-t", str(segment_duration),
                    "-map", "0:v?",
                    "-map", "0:a?",
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                    output
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )

            if not os.path.exists(output):
                raise RuntimeError("FFmpeg failed to create part.")

            if os.path.getsize(output) == 0:
                raise RuntimeError("Empty part generated.")

            actual_size = os.path.getsize(output)

            if actual_size > MAX_PART_SIZE:

                part_duration = get_duration(output)

                if part_duration <= 0:
                    raise ValueError(
                        "Cannot detect generated part duration."
                    )

                recursive_split(
                    output,
                    part_duration,
                    depth + 1
                )

                os.remove(output)

            else:
                parts.append(output)

    recursive_split(source, duration)

    # Verify every part
    for part in parts:

        if os.path.getsize(part) > MAX_PART_SIZE:
            raise ValueError("Part exceeds upload limit.")

    return parts


# ==========================================
# NEW TELEGRAM UPLOADER
# DOES NOT DELETE PROGRESS MESSAGE
# ==========================================

async def upload_split_part(bot, chat_id, status, file_path, index, total):

    thumb_path = file_path + ".jpg"

    last_update = {
        "time": 0,
        "msg": ""
    }

    try:

        # Generate thumbnail
        duration = generate_thumbnail(
            file_path,
            thumb_path
        )

        if not os.path.exists(thumb_path):
            raise RuntimeError("Thumbnail generation failed.")

        duration = int(duration or get_duration(file_path))

        file_size = os.path.getsize(file_path)

        if file_size > MAX_PART_SIZE:
            raise ValueError("File exceeds 1.8 GB upload limit.")

        caption = (
            f"🎬 **Video Part {index}/{total}**\n\n"
            f"📦 Size: {file_size / (1024**2):.2f} MB\n"
            f"⏱ Duration: {duration} seconds\n\n"
            f"📁 {os.path.basename(file_path)}"
        )

        upload_start = time.time()

        with open(file_path, "rb") as video, open(thumb_path, "rb") as thumb:

            await bot.send_video(
                chat_id=chat_id,
                video=video,
                duration=duration,
                thumb=thumb,
                caption=caption,
                supports_streaming=True,
                progress=progress_callback,
                progress_args=(
                    status,
                    f"📤 Uploading Part {index}/{total}",
                    upload_start,
                    last_update
                )
            )

        # Delete ONLY after successful upload
        os.remove(file_path)

        return True

    finally:

        # Thumbnail cleanup
        if os.path.exists(thumb_path):
            os.remove(thumb_path)


# ==========================================
# /SPLITUP COMMAND
# ==========================================

@Client.on_message(filters.command("splitup"))
async def splitup_command(bot, message):

    if len(message.command) < 2:

        return await message.reply_text(
            "❌ **Usage:**\n\n"
            "`/splitup VIDEO_URL`\n\n"
            "Automatically splits and uploads all parts."
        )

    url = message.command[1]

    user_id = message.from_user.id if message.from_user else 0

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

    status = await message.reply_text(
        "⏳ **Preparing download...**"
    )

    uploaded = 0
    failed = 0

    try:

        # ==================================
        # DOWNLOAD
        # ==================================

        await status.edit_text(
            "⬇️ **Downloading video...**"
        )

        downloaded = await download_video(
            url,
            input_path
        )

        if not downloaded:
            raise RuntimeError("Video download failed.")

        original_size = os.path.getsize(input_path)

        duration = get_duration(input_path)

        if duration <= 0:
            raise RuntimeError("Cannot detect video duration.")

        await status.edit_text(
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
            raise RuntimeError("No parts generated.")

        total = len(parts)

        total_size = sum(
            os.path.getsize(part)
            for part in parts
        )

        await status.edit_text(
            "✅ **Splitting completed!**\n\n"
            f"🎞 Total Parts: `{total}`\n"
            f"📦 Total Size: `{total_size / (1024**3):.2f} GB`\n\n"
            "🚀 Starting Telegram uploads..."
        )

        # ==================================
        # UPLOAD ALL PARTS
        # ==================================

        for index, part in enumerate(parts, 1):

            part_size = os.path.getsize(part)

            await status.edit_text(
                "🚀 **Uploading Video Parts**\n\n"
                f"📤 Current Part: `{index}/{total}`\n"
                f"📦 Part Size: `{part_size / (1024**2):.2f} MB`\n"
                f"✅ Uploaded: `{uploaded}`\n"
                f"❌ Failed: `{failed}`"
            )

            try:

                success = await upload_split_part(
                    bot,
                    message.chat.id,
                    status,
                    part,
                    index,
                    total
                )

                if success:
                    uploaded += 1

            except Exception as e:

                failed += 1

                LOGGER.exception(
                    "Upload failed for part %s",
                    index
                )

                await status.edit_text(
                    "⚠️ **Part Upload Failed**\n\n"
                    f"Part: `{index}/{total}`\n"
                    f"Error: `{str(e)[:1500]}`\n\n"
                    f"✅ Uploaded: `{uploaded}`\n"
                    f"❌ Failed: `{failed}`\n\n"
                    "⏭ Continuing with next part..."
                )

                await asyncio.sleep(2)

        # ==================================
        # FINAL REPORT
        # ==================================

        await status.edit_text(
            "🏁 **SPLITUP FINISHED**\n\n"
            f"🎞 Total Parts: `{total}`\n"
            f"✅ Uploaded: `{uploaded}`\n"
            f"❌ Failed: `{failed}`\n"
            f"📦 Original Size: `{original_size / (1024**3):.2f} GB`\n\n"
            + (
                "✅ All parts uploaded successfully!"
                if failed == 0
                else "⚠️ Some parts could not be uploaded."
            )
        )

    except Exception as e:

        LOGGER.exception("Splitup processing failed")

        try:

            await status.edit_text(
                "❌ **SPLITUP ERROR**\n\n"
                f"`{str(e)[:2500]}`\n\n"
                f"✅ Uploaded: `{uploaded}`\n"
                f"❌ Failed: `{failed}`"
            )

        except Exception:
            pass

    finally:

        # Remove remaining temporary files
        shutil.rmtree(
            job_dir,
            ignore_errors=True
                )
