import os
import re
import time
import asyncio
import subprocess

from pyrogram import Client, filters
from pyrogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery
)

from Func.simples import (
    mention_user,
    generate_thumbnail,
    get_tg_filename,
    get_media_duration
)

from Func.m3u8 import download_and_convert_video
from globals import getThumb


# =========================================================
# CONFIGURATION
# =========================================================

DOWNLOAD_DIR = "./downloads"

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

ENCODE_SEMAPHORE = asyncio.Semaphore(1)

ACTIVE_JOBS = set()

VIDEO_EXTENSIONS = {
    "mp4", "webm", "mkv", "mov", "avi", "flv", "wmv",
    "hevc", "av1", "prores", "mxf", "braw",
    "ogv", "3gp", "mts", "ts", "m4v"
}


# =========================================================
# BASIC FUNCTIONS
# =========================================================

def human_readable_size(size):

    for unit in ["B", "KB", "MB", "GB"]:

        if size < 1024:
            return f"{size:.2f} {unit}"

        size /= 1024

    return f"{size:.2f} TB"


def safe_filename(filename):

    filename = os.path.basename(filename or "video.mp4")

    filename = re.sub(
        r'[^\w.\- ]',
        '_',
        filename
    )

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

    if not filename:
        return False

    if "." not in filename:
        return False

    ext = filename.lower().rsplit(".", 1)[-1]

    return ext in VIDEO_EXTENSIONS


def is_subtitle_file(message):

    document = getattr(message, "document", None)

    if not document:
        return False

    filename = getattr(document, "file_name", "") or ""

    ext = filename.lower().rsplit(".", 1)[-1]

    return ext in ["srt", "ass"]


def is_video_message(message):

    video = getattr(message, "video", None)

    if video:
        return True

    document = getattr(message, "document", None)

    if document:

        mime = getattr(document, "mime_type", "") or ""

        filename = getattr(document, "file_name", "") or ""

        return (
            mime.startswith("video/")
            or is_video_file(filename)
        )

    return False


def get_original_filename(message):

    document = getattr(message, "document", None)

    if document:

        filename = getattr(document, "file_name", None)

        if filename:
            return filename

    video = getattr(message, "video", None)

    if video:

        filename = getattr(video, "file_name", None)

        if filename:
            return filename

    return "video.mp4"


# =========================================================
# VIDEO DIMENSIONS
# =========================================================

def get_message_dimensions(message):
    """
    Read dimensions from Telegram video metadata.

    Important:
    Pyrogram Document objects may not expose attributes.
    Therefore, document dimensions are detected using FFprobe
    after downloading the document.
    """

    video = getattr(message, "video", None)

    if video:

        width = getattr(video, "width", 0) or 0

        height = getattr(video, "height", 0) or 0

        if width and height:
            return width, height

    # Do not access message.document.attributes directly.
    # It does not exist in some Pyrogram versions.

    return None, None


def get_video_dimensions(filepath):

    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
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
        raise Exception(
            "Unable to detect video resolution. "
            "The file may not contain a supported video stream."
        )

    values = result.stdout.strip().split("x")

    if len(values) != 2:
        raise Exception("Invalid video dimensions.")

    width = int(values[0])
    height = int(values[1])

    if width <= 0 or height <= 0:
        raise Exception("Invalid video dimensions.")

    return width, height


# =========================================================
# RESOLUTION BUTTONS
# =========================================================

def get_resolution_buttons(width, height):

    resolutions = [1080, 720, 480, 360, 240]

    current_resolution = min(width, height)

    resolutions = [
        resolution
        for resolution in resolutions
        if resolution < current_resolution
    ]

    buttons = []

    for resolution in resolutions:

        buttons.append([
            InlineKeyboardButton(
                f"🎬 {resolution}p",
                callback_data=f"resizeTo_{resolution}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            "❌ Cancel",
            callback_data="cancel"
        )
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

    elapsed = max(time.time() - start_time, 0.1)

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

    if time.time() - last_update["time"] >= 10:

        try:

            await message.edit_text(progress_msg)

            last_update["time"] = time.time()

            last_update["msg"] = progress_msg

        except Exception:
            pass


def safe_progress_callback(callback, *args):

    def wrapper(current, total):

        asyncio.create_task(
            callback(current, total, *args)
        )

    return wrapper


# =========================================================
# DOWNLOAD VIDEO
# =========================================================

async def download_video(original_msg, status_msg):

    tg_filename = await get_tg_filename(original_msg)

    tg_filename = safe_filename(tg_filename)

    input_file = os.path.join(
        DOWNLOAD_DIR,
        f"{int(time.time() * 1000)}_{tg_filename}"
    )

    await status_msg.edit_text(
        "📥 **Downloading video...**"
    )

    start_time = time.time()

    last_update = {
        "time": 0,
        "msg": ""
    }

    downloaded_file = await original_msg.download(

        file_name=input_file,

        progress=progress_callback,

        progress_args=(
            status_msg,
            "Downloading...",
            start_time,
            last_update
        )

    )

    if not downloaded_file or not os.path.exists(downloaded_file):

        raise Exception("Video download failed.")

    return downloaded_file


# =========================================================
# FFMPEG RESOLUTION ENCODER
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

    current_resolution = min(width, height)

    if target_resolution >= current_resolution:

        raise Exception(
            "Selected resolution must be smaller than original."
        )

    scale = target_resolution / current_resolution

    new_width = max(
        2,
        int(width * scale) // 2 * 2
    )

    new_height = max(
        2,
        int(height * scale) // 2 * 2
    )

    duration = get_media_duration(input_file)

    duration = float(duration or 0)

    command = [

        "ffmpeg",

        "-y",

        "-hide_banner",
        "-loglevel", "error",

        "-i", input_file,

        "-map", "0:v:0",
        "-map", "0:a?",

        "-vf",
        f"scale={new_width}:{new_height}:flags=fast_bilinear",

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
        f"**Output:** {new_width}x{new_height}\n\n"
        f"**Video:** H.264\n"
        f"**Preset:** Very Fast\n"
        f"**CRF:** 27\n"
        f"**Audio:** AAC 128kbps\n"
        f"**Fast Start:** Enabled"
    )

    start_time = time.time()

    last_update = 0

    process = await asyncio.create_subprocess_exec(

        *command,

        stdout=asyncio.subprocess.PIPE,

        stderr=asyncio.subprocess.DEVNULL
    )

    try:

        while True:

            line = await process.stdout.readline()

            if not line:
                break

            line = line.decode(
                errors="ignore"
            ).strip()

            if line.startswith("out_time_ms="):

                try:

                    current_time = (
                        int(line.split("=")[1]) / 1000000
                    )

                    if duration > 0:

                        percentage = min(
                            100,
                            current_time / duration * 100
                        )

                        if time.time() - last_update >= 10:

                            elapsed = int(
                                time.time() - start_time
                            )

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

            raise Exception(
                f"FFmpeg failed with exit code {process.returncode}"
            )

        if not os.path.exists(output_file):

            raise Exception("Output video was not created.")

        if os.path.getsize(output_file) == 0:

            raise Exception("Output video is empty.")

    except Exception:

        if process.returncode is None:

            process.kill()

            await process.wait()

        raise

    return duration


# =========================================================
# THUMBNAIL
# =========================================================

def create_video_thumbnail(output_file):

    custom_thumb = getThumb()

    if custom_thumb and os.path.exists(custom_thumb):

        return custom_thumb, False

    thumb_file = os.path.join(
        DOWNLOAD_DIR,
        f"thumb_{int(time.time() * 1000)}.jpg"
    )

    generate_thumbnail(
        output_file,
        thumb_file
    )

    if os.path.exists(thumb_file):

        return thumb_file, True

    return None, False


# =========================================================
# UPLOAD VIDEO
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

        await status_msg.edit_text(
            "🖼 **Generating thumbnail...**"
        )

        thumb_file, generated_thumb = await asyncio.to_thread(
            create_video_thumbnail,
            output_file
        )

        await status_msg.edit_text(
            "📤 **Uploading video...**"
        )

        upload_start = time.time()

        last_update = {
            "time": 0,
            "msg": ""
        }

        with open(output_file, "rb") as video:

            progress = safe_progress_callback(
                progress_callback,
                status_msg,
                "Uploading...",
                upload_start,
                last_update
            )

            if thumb_file and os.path.exists(thumb_file):

                with open(thumb_file, "rb") as thumb:

                    await client.send_video(

                        chat_id=original_msg.chat.id,

                        video=video,

                        duration=int(duration or 0),

                        thumb=thumb,

                        caption=caption,

                        supports_streaming=True,

                        progress=progress

                    )

            else:

                await client.send_video(

                    chat_id=original_msg.chat.id,

                    video=video,

                    duration=int(duration or 0),

                    caption=caption,

                    supports_streaming=True,

                    progress=progress

                )

    finally:

        if generated_thumb and thumb_file:

            if os.path.exists(thumb_file):

                os.remove(thumb_file)


# =========================================================
# VIDEO RECEIVER
# =========================================================

@Client.on_message(filters.video | filters.document)
async def handle_forwarded_file(client, message: Message):

    # -----------------------------------------------------
    # SUBTITLE SYSTEM
    # -----------------------------------------------------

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

            "**Burn-in:** Best method. Subtitles become a permanent part of the video.\n\n"

            "**Move_text:** Soft subtitles. Some devices may not support them.",

            reply_to_message_id=message.id,

            reply_markup=InlineKeyboardMarkup([

                [
                    InlineKeyboardButton(
                        "🔥 Burn-in (Hardcoded/Slow)",
                        callback_data="burn"
                    )
                ],

                [
                    InlineKeyboardButton(
                        "🔥 Burn-in H264-crf23",
                        callback_data="l264crf23"
                    )
                ],

                [
                    InlineKeyboardButton(
                        "🔥 Burn-in H264-crf28",
                        callback_data="l264crf28"
                    )
                ],

                [
                    InlineKeyboardButton(
                        "📝 Move Text (Softcoded/Fast)",
                        callback_data="mov_text"
                    )
                ],

                [
                    InlineKeyboardButton(
                        "📃 MKV Mux (Softcoded/Fast)",
                        callback_data="mkv_mux"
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

        return

    # -----------------------------------------------------
    # VIDEO VALIDATION
    # -----------------------------------------------------

    if not is_video_message(message):
        return

    width, height = get_message_dimensions(message)

    resolution_text = ""

    if width and height:

        resolution_text = (
            f"\n**Original Resolution:** {width}x{height}"
        )

    else:

        resolution_text = (
            "\n**Original Resolution:** Will be detected automatically"
        )

    # -----------------------------------------------------
    # MAIN MENU
    # -----------------------------------------------------

    buttons = InlineKeyboardMarkup([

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

    await client.send_message(

        chat_id=message.chat.id,

        text=(
            "🎥 **What would you like to do with this video?**"
            + resolution_text
        ),

        reply_to_message_id=message.id,

        reply_markup=buttons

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

    await query.answer(
        "Checking video resolution..."
    )

    width, height = get_message_dimensions(original_msg)

    # -----------------------------------------------------
    # NORMAL VIDEO: USE TELEGRAM DIMENSIONS
    # -----------------------------------------------------

    if width and height:

        buttons = get_resolution_buttons(width, height)

        if min(width, height) <= 240:

            return await query.answer(
                "This video is already 240p or smaller.",
                show_alert=True
            )

        return await query.message.edit_text(

            f"🎬 **Select Output Resolution**\n\n"

            f"**Original:** {width}x{height}\n\n"

            "Choose your desired resolution:",

            reply_markup=buttons

        )

    # -----------------------------------------------------
    # DOCUMENT: DOWNLOAD AND DETECT USING FFPROBE
    # -----------------------------------------------------

    input_file = None

    try:

        await query.message.edit_text(
            "📥 **Downloading document to detect resolution...**\n\n"
            "Please wait."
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

            await query.message.edit_text(
                f"⚠️ **This video is already 240p or smaller.**\n\n"
                f"Original resolution: `{width}x{height}`"
            )

            return

        buttons = get_resolution_buttons(width, height)

        await query.message.edit_text(

            f"🎬 **Select Output Resolution**\n\n"

            f"**Original:** {width}x{height}\n\n"

            "Choose your desired resolution:",

            reply_markup=buttons

        )

    except Exception as e:

        print(
            f"DOCUMENT RESOLUTION ERROR: {e}"
        )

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
# GLOBAL CANCEL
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
# RESOLUTION ENCODING CALLBACK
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

    target_resolution = int(
        query.data.split("_")[1]
    )

    width, height = get_message_dimensions(original_msg)

    if width and height:

        if target_resolution >= min(width, height):

            return await query.answer(
                "Please select a lower resolution.",
                show_alert=True
            )

    await query.answer(
        "Encoding job started!"
    )

    ACTIVE_JOBS.add(user_id)

    input_file = None
    output_file = None

    try:

        async with ENCODE_SEMAPHORE:

            status_msg = query.message

            await status_msg.edit_text(
                "📥 **Preparing video...**"
            )

            # Download video or document

            input_file = await download_video(
                original_msg,
                status_msg
            )

            # Generate unique output filename

            original_name = safe_filename(
                get_original_filename(original_msg)
            )

            name = os.path.splitext(original_name)[0]

            output_file = os.path.join(
                DOWNLOAD_DIR,
                f"{int(time.time() * 1000)}_{name}_{target_resolution}p.mp4"
            )

            # Encode

            duration = await encode_video(

                status_msg,

                input_file,

                output_file,

                target_resolution

            )

            # Upload

            await upload_video(

                client,

                original_msg,

                status_msg,

                output_file,

                duration,

                (
                    f"✅ **Video encoded successfully!**\n\n"
                    f"🎬 Resolution: {target_resolution}p\n"
                    f"🎞 Codec: H.264\n"
                    f"⚡ Fast Start: Enabled"
                )

            )

            await status_msg.delete()

    except Exception as e:

        print(
            f"RESOLUTION ENCODING ERROR: {e}"
        )

        try:

            await query.message.edit_text(
                f"❌ **Encoding Error**\n\n`{str(e)[:3000]}`"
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

                    print(
                        f"Cleanup error: {e}"
                    )


# =========================================================
# ORIGINAL MP4 / MKV CONVERSION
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

    await query.answer(
        "Conversion started!"
    )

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

            if has_valid_extension(tg_filename):

                output_name = changeFileExt(
                    tg_filename,
                    converting_type
                )

            else:

                output_name = (
                    tg_filename + "." + converting_type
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

            if not duration:

                duration = get_media_duration(
                    output_file
                )

            if not os.path.exists(output_file):

                raise Exception(
                    "Converted output file not found."
                )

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

        print(
            f"CONVERSION ERROR: {e}"
        )

        try:

            await query.message.edit_text(
                f"❌ **Error:**\n\n`{str(e)[:3000]}`"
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

                    print(
                        f"Cleanup error: {e}"
                    )
