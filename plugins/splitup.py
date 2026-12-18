import os
import math
import asyncio
import subprocess
import aiohttp
import logging
import uuid

from pyrogram import Client, filters
from plugins.live_rec2 import upload_and_start_new_file


# ==========================================
# CONFIGURATION
# ==========================================

DOWNLOAD_DIR = "./downloads/splitup"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

MAX_PART_SIZE = 1_800_000_000  # 1.8 GB

DOWNLOAD_CHUNK = 1024 * 1024

logging.basicConfig(level=logging.INFO)
LOGGER = logging.getLogger(__name__)


# ==========================================
# VIDEO INFORMATION
# ==========================================

def get_duration(path):

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokeyvalue=1",
                path
            ],
            capture_output=True,
            text=True,
            check=True
        )

        return float(result.stdout.strip())

    except Exception:
        return 0


def get_size(path):
    return os.path.getsize(path)


# ==========================================
# DOWNLOAD VIDEO
# ==========================================

async def download_video(url, output):

    # Try yt-dlp first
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
            if os.path.exists(output) and get_size(output) > 0:
                return output

        LOGGER.warning(
            "yt-dlp failed: %s",
            stderr.decode(errors="ignore")[-1000:]
        )

    except Exception as e:
        LOGGER.warning("yt-dlp error: %s", e)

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

                with open(output, "wb") as file:

                    async for chunk in response.content.iter_chunked(
                        DOWNLOAD_CHUNK
                    ):
                        file.write(chunk)

        if os.path.exists(output) and get_size(output) > 0:
            return output

    except Exception as e:

        LOGGER.error("HTTP download failed: %s", e)

    return None


# ==========================================
# SMART VIDEO SPLITTER
# ==========================================

def split_video(source, output_dir):

    original_duration = get_duration(source)

    if original_duration <= 0:
        raise ValueError("Cannot detect video duration.")

    original_size = get_size(source)

    if original_size <= MAX_PART_SIZE:
        return [source]

    parts = []
    counter = 0

    def recursive_split(input_file, start, duration, depth=0):

        nonlocal counter

        if depth > 12:
            raise ValueError("Maximum splitting depth reached.")

        file_size = get_size(input_file)

        # Already within upload limit
        if file_size <= MAX_PART_SIZE:
            parts.append(input_file)
            return

        if duration <= 2:
            raise ValueError("Cannot split this video further.")

        half = duration / 2

        segments = [
            (start, half),
            (start + half, duration - half)
        ]

        for segment_start, segment_duration in segments:

            counter += 1

            output = os.path.join(
                output_dir,
                f"part_{counter:03d}.mkv"
            )

            subprocess.run(
                [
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
                ],
                check=True
            )

            if not os.path.exists(output):
                raise RuntimeError("FFmpeg failed to create a part.")

            if get_size(output) == 0:
                raise RuntimeError("Generated part is empty.")

            # Check actual size
            if get_size(output) > MAX_PART_SIZE:

                recursive_split(
                    output,
                    0,
                    get_duration(output),
                    depth + 1
                )

                os.remove(output)

            else:

                parts.append(output)

    recursive_split(
        source,
        0,
        original_duration
    )

    # Final safety verification
    for part in parts:

        if get_size(part) > MAX_PART_SIZE:

            raise ValueError(
                f"Upload limit exceeded: {part}"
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

    user_id = message.from_user.id if message.from_user else 0

    url = message.command[1]

    job_id = uuid.uuid4().hex[:10]

    job_dir = os.path.abspath(
        os.path.join(DOWNLOAD_DIR, f"{user_id}_{job_id}")
    )

    os.makedirs(job_dir, exist_ok=True)

    input_path = os.path.join(
        job_dir,
        "original.mkv"
    )

    msg = await message.reply_text(
        "⏳ **Starting video download...**"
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

            return await msg.edit_text(
                "❌ Failed to download video."
            )

        original_size = get_size(input_path)
        duration = get_duration(input_path)

        if duration <= 0:

            raise ValueError(
                "Cannot detect video duration."
            )

        size_gb = original_size / (1024 ** 3)

        await msg.edit_text(
            "✅ **Download completed!**\n\n"
            f"📦 Size: `{size_gb:.2f} GB`\n"
            f"⏱ Duration: `{duration / 60:.2f} minutes`\n\n"
            "✂️ Preparing video parts..."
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
            raise ValueError("No video parts generated.")

        total = len(parts)

        total_size = sum(
            get_size(part) for part in parts
        )

        await msg.edit_text(
            "✅ **Splitting completed!**\n\n"
            f"📦 Original: `{size_gb:.2f} GB`\n"
            f"🎞 Parts: `{total}`\n"
            f"📁 Total: `{total_size / (1024**3):.2f} GB`\n\n"
            "🚀 Starting uploads..."
        )

        # ==================================
        # UPLOAD
        # ==================================

        for index, part in enumerate(parts, 1):

            part_size = get_size(part)

            size_mb = part_size / (1024 * 1024)

            if part_size > MAX_PART_SIZE:

                raise ValueError(
                    f"Part {index} exceeds upload limit."
                )

            await msg.edit_text(
                "🚀 **Uploading video parts**\n\n"
                f"📤 Part: `{index}/{total}`\n"
                f"📦 Size: `{size_mb:.2f} MB`\n"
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

        LOGGER.exception("Splitup failed")

        try:

            await msg.edit_text(
                "❌ **Splitup Failed**\n\n"
                f"`{str(e)[:2500]}`"
            )

        except Exception:
            pass

    finally:

        # ==================================
        # CLEANUP
        # ==================================

        try:

            import shutil

            shutil.rmtree(
                job_dir,
                ignore_errors=True
            )

        except Exception:
            pass
