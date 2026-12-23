import os
import re
import time
import asyncio
import subprocess
import traceback

from pyrogram import Client, filters
from pyrogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery
)

from Func.simples import (
    generate_thumbnail,
    get_tg_filename,
    get_media_duration
)

from Func.m3u8 import download_and_convert_video
from globals import getThumb


DOWNLOAD_DIR = "./downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

ENCODE_SEMAPHORE = asyncio.Semaphore(1)
ACTIVE_JOBS = set()

VIDEO_EXTENSIONS = {
    "mp4", "webm", "mkv", "mov", "avi", "flv", "wmv",
    "hevc", "av1", "prores", "mxf", "braw", "ogv",
    "3gp", "mts", "ts", "m4v"
}


# =========================================================
# BASIC HELPERS
# =========================================================

def human_readable_size(size):
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def safe_filename(filename):
    filename = os.path.basename(filename or "video.mp4")
    filename = re.sub(r'[^\w.\- ]', '_', filename)
    return filename or "video.mp4"


def has_valid_extension(filename):
    if not filename:
        return False
    parts = filename.rsplit(".", 1)
    return len(parts) == 2 and len(parts[1]) <= 10


def changeFileExt(filename, new_extension):
    if not new_extension.startswith("."):
        new_extension = "." + new_extension
    name, _ = os.path.splitext(filename)
    return name + new_extension


def is_video_file(filename):
    if not filename or "." not in filename:
        return False
    return filename.lower().rsplit(".", 1)[-1] in VIDEO_EXTENSIONS


def is_subtitle_file(message):
    document = getattr(message, "document", None)
    if not document:
        return False

    filename = getattr(document, "file_name", "") or ""
    return filename.lower().rsplit(".", 1)[-1] in ["srt", "ass"]


def is_video_message(message):
    if getattr(message, "video", None):
        return True

    document = getattr(message, "document", None)
    if not document:
        return False

    mime = getattr(document, "mime_type", "") or ""
    filename = getattr(document, "file_name", "") or ""

    return mime.startswith("video/") or is_video_file(filename)


def get_original_filename(message):
    document = getattr(message, "document", None)

    if document and getattr(document, "file_name", None):
        return document.file_name

    video = getattr(message, "video", None)

    if video and getattr(video, "file_name", None):
        return video.file_name

    return "video.mp4"


# =========================================================
# VIDEO DIMENSIONS
# =========================================================

def get_message_dimensions(message):
    video = getattr(message, "video", None)

    if video:
        width = getattr(video, "width", 0) or 0
        height = getattr(video, "height", 0) or 0

        if width and height:
            return width, height

    return None, None


def get_video_dimensions(filepath):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            filepath
        ],
        capture_output=True,
        text=True,
        timeout=60
    )

    if result.returncode != 0:
        raise Exception("Unable to detect video resolution.")

    values = result.stdout.strip().split("x")

    if len(values) != 2:
        raise Exception("Invalid video dimensions.")

    width, height = map(int, values)

    if width <= 0 or height <= 0:
        raise Exception("Invalid video dimensions.")

    return width, height


# =========================================================
# RESOLUTION BUTTONS
# =========================================================

def get_resolution_buttons(width, height):
    current = min(width, height)

    resolutions = [
        r for r in [1080, 720, 480, 360, 240]
        if r < current
    ]

    buttons = [
        [InlineKeyboardButton(
            f"🎬 {r}p",
            callback_data=f"resizeTo_{r}"
        )]
        for r in resolutions
    ]

    buttons.append([
        InlineKeyboardButton("❌ Cancel", callback_data="cancel")
    ])

    return InlineKeyboardMarkup(buttons)


# =========================================================
# PROGRESS CALLBACK
# =========================================================

async def progress_callback(
    current,
    total,
    message,
    title,
    start_time,
    last_update
):
    if not total:
        return

    now = time.time()
    elapsed = max(now - start_time, 0.1)

    speed = current / elapsed / 1024
    percentage = current / total * 100

    eta = (
        (total - current) / (speed * 1024)
        if speed > 0 else 0
    )

    progress_msg = (
        f"**{title}**\n\n"
        f"**Progress:** {percentage:.2f}%\n"
        f"**Done:** {human_readable_size(current)} / "
        f"{human_readable_size(total)}\n"
        f"**Speed:** {speed:.2f} KB/s\n"
        f"**ETA:** {int(eta)}s"
    )

    if now - last_update["time"] >= 10:
        try:
            await message.edit_text(progress_msg)
            last_update["time"] = now
        except Exception:
            pass


# =========================================================
# DOWNLOAD
# =========================================================

async def download_video(original_msg, status_msg):
    filename = safe_filename(
        await get_tg_filename(original_msg)
    )

    input_file = os.path.join(
        DOWNLOAD_DIR,
        f"{int(time.time() * 1000)}_{filename}"
    )

    await status_msg.edit_text("📥 **Downloading video...**")

    downloaded = await original_msg.download(
        file_name=input_file
    )

    if not downloaded or not os.path.exists(downloaded):
        raise Exception("Video download failed.")

    return downloaded


# =========================================================
# FFMPEG ENCODER
# =========================================================

async def encode_video(
    message,
    input_file,
    output_file,
    target_resolution
):
    width, height = await asyncio.to_thread(
        get_video_dimensions,
        input_file
    )

    current = min(width, height)

    if target_resolution >= current:
        raise Exception(
            "Selected resolution must be smaller than original."
        )

    scale = target_resolution / current

    new_width = max(2, int(width * scale) // 2 * 2)
    new_height = max(2, int(height * scale) // 2 * 2)

    duration = float(get_media_duration(input_file) or 0)

    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", input_file,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-vf", f"scale={new_width}:{new_height}:flags=fast_bilinear",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "27",
        "-pix_fmt", "yuv420p",
        "-threads", "2",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ac", "2",
        "-max_muxing_queue_size", "1024",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        output_file
    ]

    await message.edit_text(
        f"🎬 **Starting {target_resolution}p Encoding**\n\n"
        f"**Original:** {width}x{height}\n"
        f"**Output:** {new_width}x{new_height}\n"
        f"**Video:** H.264\n"
        f"**Preset:** Very Fast\n"
        f"**CRF:** 27\n"
        f"**Audio:** AAC 128kbps"
    )

    start_time = time.time()
    last_update = 0

    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        while True:
            line = await process.stdout.readline()

            if not line:
                break

            line = line.decode(errors="ignore").strip()

            if line.startswith("out_time_ms=") and duration > 0:
                try:
                    current_time = int(
                        line.split("=")[1]
                    ) / 1000000

                    percentage = min(
                        100,
                        current_time / duration * 100
                    )

                    if time.time() - last_update >= 10:
                        elapsed = int(time.time() - start_time)

                        try:
                            await message.edit_text(
                                f"🎬 **Encoding {target_resolution}p**\n\n"
                                f"**Progress:** {percentage:.1f}%\n"
                                f"**Elapsed:** {elapsed}s\n"
                                f"**Resolution:** {new_width}x{new_height}\n"
                                f"**Encoder:** H.264"
                            )
                        except Exception:
                            pass

                        last_update = time.time()

                except Exception:
                    pass

        await process.wait()

        if process.returncode != 0:
            error = await process.stderr.read()

            raise Exception(
                f"FFmpeg failed: "
                f"{error.decode(errors='ignore')[-1500:]}"
            )

        if (
            not os.path.exists(output_file)
            or os.path.getsize(output_file) == 0
        ):
            raise Exception(
                "Output video was not created or is empty."
            )

    except Exception:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise

    return duration


# =========================================================
# THUMBNAIL
# IMPORTANT: This MUST be a normal def, not async def.
# =========================================================

def create_video_thumbnail(output_file):
    custom = getThumb()

    if custom and os.path.isfile(custom):
        if os.path.getsize(custom) < 200 * 1024:
            return custom, False

    thumb = os.path.join(
        DOWNLOAD_DIR,
        f"thumb_{int(time.time() * 1000)}.jpg"
    )

    generate_thumbnail(output_file, thumb)

    if (
        os.path.isfile(thumb)
        and os.path.getsize(thumb) > 0
        and os.path.getsize(thumb) < 200 * 1024
    ):
        return thumb, True

    if os.path.exists(thumb):
        os.remove(thumb)

    return None, False


# =========================================================
# UPLOAD VIDEO
# Uses the previously working Pyrogram file-object method.
# =========================================================

async def upload_video(
    client,
    original_msg,
    status_msg,
    output_file,
    duration,
    caption
):
    thumb_file = None
    generated_thumb = False

    try:
        if not os.path.isfile(output_file):
            raise Exception("Output video file not found.")

        if os.path.getsize(output_file) == 0:
            raise Exception("Output video is empty.")

        await status_msg.edit_text(
            "🖼 **Generating thumbnail...**"
        )

        thumb_file, generated_thumb = await asyncio.to_thread(
            create_video_thumbnail,
            output_file
        )

        if not thumb_file or not os.path.isfile(thumb_file):
            raise Exception("Thumbnail generation failed.")

        await status_msg.edit_text(
            "📤 **Uploading video...**"
        )

        upload_start = time.time()

        last_update = {
            "time": 0,
            "msg": ""
        }

        with open(output_file, "rb") as video, open(
            thumb_file, "rb"
        ) as thumb:

            sent = await client.send_video(
                chat_id=original_msg.chat.id,
                video=video,
                duration=int(duration or 0),
                thumb=thumb,
                caption=caption,
                supports_streaming=True,
                progress=progress_callback,
                progress_args=(
                    status_msg,
                    "Uploading...",
                    upload_start,
                    last_update
                )
            )

        if not sent:
            raise Exception(
                "Telegram upload was stopped or did not complete."
            )

        return sent

    finally:
        if (
            generated_thumb
            and thumb_file
            and os.path.exists(thumb_file)
        ):
            try:
                os.remove(thumb_file)
            except Exception:
                pass


# =========================================================
# VIDEO RECEIVER
# =========================================================

@Client.on_message(filters.video | filters.document)
async def handle_forwarded_file(client, message: Message):

    if message.document and is_subtitle_file(message):

        if not message.reply_to_message:
            return await message.reply_text(
                "Please send a **video first**, then reply with the subtitle file."
            )

        if not is_video_message(message.reply_to_message):
            return await message.reply_text(
                "Please reply to a video with your subtitle file."
            )

        await message.reply(
            "**Subtitle Merger**\n\n"
            "**Select the subtitle method:**\n\n"
            "**Burn-in:** Best method. Subtitles become permanent.\n\n"
            "**Move_text:** Soft subtitles. Some devices may not support them.",
            reply_to_message_id=message.id,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "🔥 Burn-in (Hardcoded/Slow)",
                    callback_data="burn"
                )],
                [InlineKeyboardButton(
                    "🔥 Burn-in H264-crf23",
                    callback_data="l264crf23"
                )],
                [InlineKeyboardButton(
                    "🔥 Burn-in H264-crf28",
                    callback_data="l264crf28"
                )],
                [InlineKeyboardButton(
                    "📝 Move Text (Softcoded/Fast)",
                    callback_data="mov_text"
                )],
                [InlineKeyboardButton(
                    "📃 MKV Mux (Softcoded/Fast)",
                    callback_data="mkv_mux"
                )],
                [InlineKeyboardButton(
                    "❌ Cancel",
                    callback_data="cancel"
                )]
            ])
        )
        return

    if not is_video_message(message):
        return

    width, height = get_message_dimensions(message)

    resolution_text = (
        f"\n**Original Resolution:** {width}x{height}"
        if width and height
        else "\n**Original Resolution:** Will be detected automatically"
    )

    await client.send_message(
        chat_id=message.chat.id,
        text=(
            "🎥 **What would you like to do with this video?**"
            + resolution_text
        ),
        reply_to_message_id=message.id,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "🎥 MP4",
                    callback_data="convertTo_mp4"
                ),
                InlineKeyboardButton(
                    "🎥 MKV",
                    callback_data="convertTo_mkv"
                )
            ],
            [
                InlineKeyboardButton(
                    "🎬 Resize / Encode Video",
                    callback_data="open_resize"
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ Cancel",
                    callback_data="cancel"
                )
            ]
        ])
    )


# =========================================================
# OPEN RESOLUTION MENU
# =========================================================

@Client.on_callback_query(filters.regex(r"^open_resize$"))
async def open_resize_menu(client, query: CallbackQuery):

    original_msg = query.message.reply_to_message

    if not original_msg:
        return await query.answer(
            "Original video not found.",
            show_alert=True
        )

    await query.answer("Checking video resolution...")

    width, height = get_message_dimensions(original_msg)

    if width and height:

        if min(width, height) <= 240:
            return await query.message.edit_text(
                "⚠️ **This video is already 240p or smaller.**"
            )

        return await query.message.edit_text(
            f"🎬 **Select Output Resolution**\n\n"
            f"**Original:** {width}x{height}\n\n"
            "Choose your desired resolution:",
            reply_markup=get_resolution_buttons(width, height)
        )

    input_file = None

    try:
        await query.message.edit_text(
            "📥 **Downloading document to detect resolution...**"
        )

        input_file = await download_video(
            original_msg,
            query.message
        )

        width, height = await asyncio.to_thread(
            get_video_dimensions,
            input_file
        )

        if min(width, height) <= 240:
            return await query.message.edit_text(
                f"⚠️ **This video is already 240p or smaller.**\n\n"
                f"Original resolution: `{width}x{height}`"
            )

        await query.message.edit_text(
            f"🎬 **Select Output Resolution**\n\n"
            f"**Original:** {width}x{height}\n\n"
            "Choose your desired resolution:",
            reply_markup=get_resolution_buttons(width, height)
        )

    except Exception as e:
        print(f"DOCUMENT RESOLUTION ERROR: {repr(e)}")
        traceback.print_exc()

        try:
            await query.message.edit_text(
                f"❌ **Unable to detect video resolution.**\n\n"
                f"`{str(e)[:2000]}`"
            )
        except Exception:
            pass

    finally:
        if input_file and os.path.exists(input_file):
            try:
                os.remove(input_file)
            except Exception:
                pass


# =========================================================
# CANCEL
# =========================================================

@Client.on_callback_query(filters.regex(r"^cancel$"))
async def cancel_operation(client, query: CallbackQuery):

    await query.answer("Cancelled.")

    try:
        await query.message.edit_text(
            "🔰 Operation cancelled."
        )
    except Exception:
        pass


# =========================================================
# RESOLUTION ENCODING
# =========================================================

@Client.on_callback_query(
    filters.regex(r"^resizeTo_(1080|720|480|360|240)$")
)
async def handle_resize_callback(client, query: CallbackQuery):

    original_msg = query.message.reply_to_message

    if not original_msg:
        return await query.answer(
            "Original video not found.",
            show_alert=True
        )

    user_id = query.from_user.id

    if user_id in ACTIVE_JOBS:
        return await query.answer(
            "You already have an active job.",
            show_alert=True
        )

    target = int(query.data.split("_")[1])

    width, height = get_message_dimensions(original_msg)

    if width and height and target >= min(width, height):
        return await query.answer(
            "Please select a lower resolution.",
            show_alert=True
        )

    await query.answer("Encoding job started!")

    ACTIVE_JOBS.add(user_id)

    input_file = None
    output_file = None

    try:
        async with ENCODE_SEMAPHORE:

            status_msg = query.message

            await status_msg.edit_text(
                "📥 **Preparing video...**"
            )

            input_file = await download_video(
                original_msg,
                status_msg
            )

            original_name = safe_filename(
                get_original_filename(original_msg)
            )

            name = os.path.splitext(original_name)[0]

            output_file = os.path.join(
                DOWNLOAD_DIR,
                f"{int(time.time() * 1000)}_{name}_{target}p.mp4"
            )

            duration = await encode_video(
                status_msg,
                input_file,
                output_file,
                target
            )

            await upload_video(
                client,
                original_msg,
                status_msg,
                output_file,
                duration,
                (
                    f"✅ **Video encoded successfully!**\n\n"
                    f"🎬 Resolution: {target}p\n"
                    f"🎞 Codec: H.264\n"
                    f"⚡ Fast Start: Enabled"
                )
            )

            await status_msg.delete()

    except Exception as e:
        print(f"RESOLUTION ENCODING ERROR: {repr(e)}")
        traceback.print_exc()

        try:
            await query.message.edit_text(
                f"❌ **Encoding / Upload Error**\n\n"
                f"`{str(e)[:3000]}`"
            )
        except Exception:
            pass

    finally:
        ACTIVE_JOBS.discard(user_id)

        for filepath in [input_file, output_file]:
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except Exception as e:
                    print(f"Cleanup error: {e}")


# =========================================================
# MP4 / MKV CONVERSION
# =========================================================

@Client.on_callback_query(
    filters.regex(r"^convertTo_(mp4|mkv)$")
)
async def handle_button_click_convert(client, query: CallbackQuery):

    original_msg = query.message.reply_to_message

    if not original_msg:
        return await query.answer(
            "Original video not found.",
            show_alert=True
        )

    user_id = query.from_user.id

    if user_id in ACTIVE_JOBS:
        return await query.answer(
            "You already have an active job.",
            show_alert=True
        )

    converting_type = query.data.split("_")[1]

    await query.answer("Conversion started!")

    ACTIVE_JOBS.add(user_id)

    input_file = None
    output_file = None

    try:
        async with ENCODE_SEMAPHORE:

            status_msg = query.message

            input_file = await download_video(
                original_msg,
                status_msg
            )

            tg_filename = safe_filename(
                get_original_filename(original_msg)
            )

            output_name = (
                changeFileExt(tg_filename, converting_type)
                if has_valid_extension(tg_filename)
                else tg_filename + "." + converting_type
            )

            output_file = os.path.join(
                DOWNLOAD_DIR,
                f"{int(time.time() * 1000)}_{output_name}"
            )

            await status_msg.edit_text(
                f"🔄 **Converting to {converting_type.upper()}...**"
            )

            duration = await download_and_convert_video(
                status_msg,
                input_file,
                output_file
            )

            if not os.path.exists(output_file):
                raise Exception(
                    "Converted output file not found."
                )

            if not duration:
                duration = get_media_duration(output_file)

            await upload_video(
                client,
                original_msg,
                status_msg,
                output_file,
                duration,
                (
                    f"✅ **Here is your converted video!**\n\n"
                    f"📁 {output_name}"
                )
            )

            await status_msg.delete()

    except Exception as e:
        print(f"CONVERSION ERROR: {repr(e)}")
        traceback.print_exc()

        try:
            await query.message.edit_text(
                f"❌ **Conversion / Upload Error:**\n\n"
                f"`{str(e)[:3000]}`"
            )
        except Exception:
            pass

    finally:
        ACTIVE_JOBS.discard(user_id)

        for filepath in [input_file, output_file]:
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except Exception as e:
                    print(f"Cleanup error: {e}")
