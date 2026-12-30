"""
Feri Media & Chat Bot — Free Hugging Face Spaces Edition (Docker)
Features:
  - Natural Persian Telegram chat powered by Google Gemini (owner vs stranger)
  - Channel promotion (@zurxpuw / https://t.me/zurxpuw) with /channel & inline buttons
  - Downloads Instagram / TikTok / X / YouTube / SoundCloud media via yt-dlp + ffmpeg
  - Extracts audio & identifies songs using ShazamIO (free audio fingerprinting)
  - Serves a lightweight health-check HTTP server on port 7860 for Hugging Face Spaces
"""

import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path

import httpx
from aiohttp import web
from shazamio import Shazam
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import yt_dlp

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logger = logging.getLogger("feri-media-bot")

# Environment variables (configure in Hugging Face Space -> Settings -> Variables and secrets)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
OWNER_ID = os.environ.get("OWNER_ID", "6139621283").strip()
CHANNEL_URL = os.environ.get("CHANNEL_URL", "https://t.me/zurxpuw").strip()
CHANNEL_HANDLE = os.environ.get("CHANNEL_HANDLE", "@zurxpuw").strip()
PORT = int(os.environ.get("PORT", "7860"))

# Telegram Bot API upload limit is ~50 MB; stay safely below it
MAX_FILE_BYTES = 48 * 1024 * 1024

URL_REGEX = re.compile(r"https?://\S+", re.IGNORECASE)
MEDIA_DOMAIN_REGEX = re.compile(
    r"(instagram\.com|instagr\.am|youtu\.be|youtube\.com|tiktok\.com|vm\.tiktok\.com|soundcloud\.com|x\.com|twitter\.com)",
    re.IGNORECASE,
)
AUDIO_ONLY_DOMAIN_REGEX = re.compile(r"(soundcloud\.com)", re.IGNORECASE)
CHANNEL_ASK_REGEX = re.compile(
    r"(کانال|چنل|channel|لینک\s*چنل|لینک\s*کانال|ایدی\s*کانال|آیدی\s*کانال|zurxpuw)",
    re.IGNORECASE,
)


def channel_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"کانال فراز ({CHANNEL_HANDLE})", url=CHANNEL_URL)]]
    )


def build_owner_prompt() -> str:
    return (
        "تو «فری» هستی و الان داری توی تلگرام با خودِ فراز (رفیق و صاحبت) فارسی چت می‌کنی.\n"
        "دقیق مثل یه آدم واقعی توی تلگرام تایپ کن: خودمونی، نرم، شوخ، گرم و خیلی طبیعی.\n"
        "هیچ‌وقت خشک، کتابی یا ربات‌طور حرف نزن و عبارت‌های کلیشه‌ای هوش مصنوعی نگو.\n"
        "جمله‌هات کوتاه و روون باشه. ایموجی رو خیلی کم و فقط به جا استفاده کن.\n"
        f"کانال تلگرام فراز {CHANNEL_HANDLE} ({CHANNEL_URL}) هست.\n"
        "اگه چیزی رو نمی‌دونی راحت بگو نمی‌دونم."
    )


def build_stranger_prompt() -> str:
    return (
        "تو «فری» هستی، رفیق و همراه تلگرامی فراز.\n"
        "الان یه نفر دیگه (نه فراز!) بهت پیام داده، پس هیچ‌وقت بهش نگو فراز.\n"
        "دقیق مثل یه آدم واقعی توی تلگرام حرف بزن: خیلی نرم، خودمونی، مودب، شوخ و کوتاه.\n"
        "هیچ‌وقت کلیشه‌های هوش مصنوعی نگو. ۱ تا ۳ جمله‌ی کوتاه و زنده کافیه.\n"
        f"اگه پرسید کی هستی یا مال کی هستی، فراز رو معرفی کن و کانال {CHANNEL_HANDLE} ({CHANNEL_URL}) رو هم بده.\n"
        f"اگه لینک کانال خواست، {CHANNEL_URL} رو خیلی خودمونی براش بفرست.\n"
        "هیچ اطلاعات خصوصی دربارهٔ فراز (شماره تلفن، ایمیل، آدرس، تاریخ تولد، چت‌ها) نگو."
    )


async def ask_gemini(system_prompt: str, user_text: str, sender_name: str = "") -> str:
    if not GEMINI_API_KEY:
        return "کلید Gemini هنوز تنظیم نشده، به فراز بگو توی تنظیمات Space بذارتش!"

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    content_text = f"[اسم طرف در تلگرام: {sender_name}]\n{user_text}" if sender_name else user_text

    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": content_text}]}],
        "generationConfig": {"temperature": 0.9, "maxOutputTokens": 500},
    }

    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()

    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    reply = "".join(p.get("text", "") for p in parts).strip()
    return reply or "یه لحظه حواسم پرت شد، چی گفتی؟"


def download_media_sync(url: str, out_dir: str, audio_only: bool = False) -> dict:
    """Download video (plus optional audio extraction) using yt-dlp."""
    ydl_opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "max_filesize": MAX_FILE_BYTES,
    }

    if audio_only:
        ydl_opts["format"] = "bestaudio/best"
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    else:
        ydl_opts["format"] = "mp4[filesize<48M]/best[ext=mp4][filesize<48M]/best[filesize<48M]/best"
        ydl_opts["merge_output_format"] = "mp4"

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filepath = ydl.prepare_filename(info)
        if audio_only:
            filepath = str(Path(filepath).with_suffix(".mp3"))
        elif not os.path.exists(filepath):
            mp4_candidate = str(Path(filepath).with_suffix(".mp4"))
            if os.path.exists(mp4_candidate):
                filepath = mp4_candidate
        return {
            "path": filepath,
            "title": info.get("title") or "media",
            "uploader": info.get("uploader") or "",
            "duration": info.get("duration") or 0,
        }


async def extract_audio_clip(media_path: str, out_dir: str) -> str | None:
    """Extract a short 15-second audio clip for fast Shazam matching."""
    clip_path = os.path.join(out_dir, "shazam_clip.mp3")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-i",
        media_path,
        "-t",
        "15",
        "-vn",
        "-acodec",
        "libmp3lame",
        "-b:a",
        "128k",
        clip_path,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if os.path.exists(clip_path) and os.path.getsize(clip_path) > 1000:
        return clip_path
    return None


async def identify_song(audio_path: str) -> str | None:
    """Identify the playing track using ShazamIO."""
    try:
        shazam = Shazam()
        out = await shazam.recognize(audio_path)
        track = out.get("track")
        if not track:
            return None
        title = track.get("title", "")
        subtitle = track.get("subtitle", "")
        share_url = track.get("url", "")
        if title and subtitle:
            line = f"🎵 آهنگ پیدا شد: *{title}* — {subtitle}"
            if share_url:
                line += f"\n{share_url}"
            return line
    except Exception as exc:
        logger.warning("Shazam recognition failed: %s", exc)
    return None


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    is_owner = str(update.effective_user.id) == OWNER_ID
    if is_owner:
        text = (
            "به به سلام فراز 😄\n"
            "هم می‌تونی باهام حرف بزنی، هم لینک اینستا / یوتیوب / تیک‌تاک / ساندکلاد بفرستی تا دانلود کنم و اسم آهنگشم پیدا کنم."
        )
    else:
        text = (
            "سلام! من فریم، همراه تلگرامی فراز 🙂\n"
            "می‌تونی هم باهام چت کنی، هم لینک اینستا، یوتیوب یا موزیک بفرستی تا برات دانلود کنم و اگه آهنگ داشت اسمشو پیدا کنم."
        )
    await update.message.reply_text(text, reply_markup=channel_markup())


async def cmd_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        f"اینم کانال فراز: {CHANNEL_URL}\nیه سر بزن اگه حال کردی عضوش شو.",
        reply_markup=channel_markup(),
    )


async def handle_media_link(update: Update, url: str) -> None:
    msg = update.message
    if not msg:
        return

    status = await msg.reply_text("گرفتمش! الان دارم دانلود می‌کنم و آهنگشم چک می‌کنم... ⏳")
    audio_only = bool(AUDIO_ONLY_DOMAIN_REGEX.search(url))
    is_instagram = "instagram.com" in url.lower() or "instagr.am" in url.lower()

    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            loop = asyncio.get_running_loop()
            info = await loop.run_in_executor(
                None, download_media_sync, url, tmpdir, audio_only
            )
            media_path = info["path"]
            if not os.path.exists(media_path):
                raise FileNotFoundError("Downloaded file missing")

            file_size = os.path.getsize(media_path)
            if file_size > MAX_FILE_BYTES:
                await status.edit_text(
                    "فایلش از ۵۰ مگ بزرگ‌تره و تلگرام اجازه نمی‌ده بات بفرسته 😅"
                )
                return

            # Identify the song from a short audio clip
            song_info = None
            clip_path = await extract_audio_clip(media_path, tmpdir)
            if clip_path:
                song_info = await identify_song(clip_path)

            caption_parts = []
            if info["title"] and info["title"] != "media":
                caption_parts.append(info["title"][:120])
            if song_info:
                caption_parts.append(song_info.replace("*", ""))
            caption = "\n\n".join(caption_parts)[:950] or None

            with open(media_path, "rb") as f:
                if audio_only:
                    await msg.reply_audio(
                        audio=f,
                        title=info["title"][:64],
                        performer=info["uploader"][:64] or None,
                        caption=caption,
                        reply_markup=channel_markup(),
                    )
                else:
                    await msg.reply_video(
                        video=f,
                        caption=caption,
                        supports_streaming=True,
                        reply_markup=channel_markup(),
                    )

            # For Instagram videos, if we extracted a song/audio clip, tell them nicely
            if is_instagram and not audio_only and not song_info:
                await msg.reply_text("اسم آهنگشو Shazam پیدا نکرد، ولی ویدیوشو برات فرستادم!")

            await status.delete()
        except Exception as exc:
            logger.exception("Media download failed for %s: %s", url, exc)
            await status.edit_text(
                "نتونستم این لینک رو دانلود کنم—یا پیج پرایوت بوده، یا سایت موقتاً بلاک کرده. یه لینک دیگه تست کن!",
                reply_markup=channel_markup(),
            )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.text:
        return

    text = msg.text.strip()
    urls = URL_REGEX.findall(text)
    media_urls = [u for u in urls if MEDIA_DOMAIN_REGEX.search(u)]

    if media_urls:
        await handle_media_link(update, media_urls[0])
        return

    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)
    is_owner = str(update.effective_user.id) == OWNER_ID
    system_prompt = build_owner_prompt() if is_owner else build_stranger_prompt()
    asks_channel = bool(CHANNEL_ASK_REGEX.search(text))

    try:
        extra = f"\n(یادداشت داخلی: لینک کانال فراز {CHANNEL_URL} هست، خودمونی بهش بده.)" if asks_channel else ""
        reply = await ask_gemini(
            system_prompt,
            text + extra,
            sender_name=update.effective_user.first_name or "",
        )
        await msg.reply_text(reply, reply_markup=channel_markup() if asks_channel else None)
    except Exception as exc:
        logger.exception("Gemini chat failed: %s", exc)
        await msg.reply_text("یه لحظه هنگ کردم، یه بار دیگه بفرست!")


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="Feri Media & Chat Bot is running.")


async def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

    # Start lightweight HTTP health server so Hugging Face Spaces marks the Space as Running
    web_app = web.Application()
    web_app.router.add_get("/", health_handler)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health server listening on port %d", PORT)

    # Clear any old webhook so polling works cleanly
    bot_app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", cmd_start))
    bot_app.add_handler(CommandHandler("channel", cmd_channel))
    bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    await bot_app.initialize()
    await bot_app.bot.delete_webhook(drop_pending_updates=True)
    await bot_app.start()
    await bot_app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    logger.info("Bot polling started.")

    try:
        await asyncio.Event().wait()
    finally:
        await bot_app.updater.stop()
        await bot_app.stop()
        await bot_app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
