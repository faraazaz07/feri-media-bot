"""
TyLer mUsiC — Telegram Music Finder, Media Downloader & Chat Bot
Powered by @txpuw
Features:
  - /start language selector (Persian, English, Russian, Turkish, Arabic, German)
  - Exact localized welcome & clean modern UI
  - Instagram / YouTube / TikTok / X / SoundCloud video download + song identification (ShazamIO)
  - Sends BOTH video and identified song audio/track card + "Powered by @txpuw" footer message
  - Voice / Audio / Video clip recognition directly in Telegram
  - Song finder by name or lyric snippet
  - Full reply-to-message context (knows which video/song/message you replied to!)
  - Two inline buttons under every song:
      1) Lyrics (lrclib.net -> lyrics.ovh -> Gemini fallback)
      2) Similar Music (ShazamIO related tracks -> Gemini fallback)
  - Natural conversational AI chat via Google Gemini (zero owner name leaks)
  - Lightweight HTTP health endpoint on $PORT for Render Free
"""

import asyncio
import logging
import os
import re
import tempfile
import uuid
from pathlib import Path

import httpx
from aiohttp import web
from shazamio import Shazam
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import yt_dlp

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("tyler-music")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
PORT = int(os.environ.get("PORT", "7860"))
BOT_DISPLAY_NAME = "TyLer mUsiC"
POWERED_BY_TEXT = "Powered by @txpuw"

MAX_FILE_BYTES = 48 * 1024 * 1024
URL_REGEX = re.compile(r"https?://\S+", re.IGNORECASE)
MEDIA_DOMAIN_REGEX = re.compile(
    r"(instagram\.com|instagr\.am|youtu\.be|youtube\.com|tiktok\.com|vm\.tiktok\.com|soundcloud\.com|x\.com|twitter\.com|spotify\.com)",
    re.IGNORECASE,
)
AUDIO_ONLY_DOMAIN_REGEX = re.compile(r"(soundcloud\.com)", re.IGNORECASE)
SONG_INTENT_REGEX = re.compile(
    r"(اسم\s*آهنگ|اسم\s*اهنگ|آهنگش|اهنگش|موزیکش|این\s*آهنگ|این\s*اهنگ|شازم|shazam|what\s*song|song\s*name|track\s*name|find\s*song|find\s*music)",
    re.IGNORECASE,
)

# In-memory state (fast, lightweight, zero DB required)
USER_LANG: dict[int, str] = {}
TRACK_CACHE: dict[str, dict] = {}
LYRICS_CACHE: dict[str, str] = {}
SIM_SESSIONS: dict[str, dict] = {}
MSG_META: dict[tuple[int, int], dict] = {}  # (chat_id, message_id) -> metadata
LIKED_TRACKS: dict[int, list[dict]] = {}  # user_id -> list of liked track dicts
MAX_CACHE_ITEMS = 600

# Supported languages
LANGUAGES = {
    "fa": {
        "button": "🇮🇷 فارسی",
        "welcome": "اینجا میتونی اهنگی رو که میخوای پیدا کنی فقط کافیه یه تیکشو یا اسمشو بفرستی.",
        "found_header": "🎵 آهنگ پیدا شد",
        "not_found": "نتونستم آهنگشو تشخیص بدم 😅 یه تیکه واضح‌تر یا اسمشو بفرست!",
        "lyrics_btn": "📝 متن آهنگ",
        "similar_btn": "🎧 آهنگ‌های مشابه",
        "lyrics_not_found": "متن این آهنگ رو نتونستم پیدا کنم 😅",
        "similar_not_found": "فعلاً آهنگ مشابهی براش پیدا نشد 😅",
        "sim_dl_btn": "⬇️ دانلود",
        "sim_next_btn": "⏭ بعدی",
        "sim_end": "به آخر لیست رسیدی 🎧",
        "translate_btn": "🌐 ترجمه به فارسی",
        "orig_btn": "📄 متن اصلی",
        "translate_failed": "الان نتونستم ترجمه‌اش کنم 😅",
        "liked_empty": "هنوز آهنگی رو لایک نکردی 🤍 زیر هر آهنگ روی قلب بزن تا اینجا ذخیره بشه!",
        "liked_header": "❤️ آهنگ‌های من",
        "liked_added": "به آهنگ‌های من اضافه شد ❤️",
        "liked_removed": "از آهنگ‌های من حذف شد 🤍",
        "too_big": "فایلش از ۵۰ مگ بزرگ‌تره و تلگرام اجازه نمی‌ده بات بفرسته 😅",
        "dl_failed": "نتونستم این لینک رو دانلود کنم—یا پیج پرایوته یا سایت اجازه نداده.",
        "video_no_song": "آهنگی توی این ویدیو شناسایی نشد.",
        "song_dl_failed": "آهنگش رو شناختم ولی الان نتونستم نسخه کاملش رو بگیرم 😅",
        "error": "یه لحظه هنگ کردم، دوباره بفرست!",
    },
    "en": {
        "button": "🇬🇧 English",
        "welcome": "Here you can find any song you want — just send a clip, a link, or its name.",
        "found_header": "🎵 Track Found",
        "not_found": "Couldn't recognize that track 😅 Try a clearer clip or send the song name!",
        "lyrics_btn": "📝 Lyrics",
        "similar_btn": "🎧 Similar Music",
        "lyrics_not_found": "Couldn't find lyrics for this track 😅",
        "similar_not_found": "No similar tracks found right now 😅",
        "sim_dl_btn": "⬇️ Download",
        "sim_next_btn": "⏭ Next",
        "sim_end": "You've reached the end 🎧",
        "translate_btn": "🌐 Translate to English",
        "orig_btn": "📄 Original",
        "translate_failed": "Couldn't translate right now 😅",
        "liked_empty": "No liked songs yet 🤍 Tap the heart under any song to save it here!",
        "liked_header": "❤️ My Songs",
        "liked_added": "Saved to My Songs ❤️",
        "liked_removed": "Removed from My Songs 🤍",
        "too_big": "This file is over 50 MB, which is Telegram's bot upload limit 😅",
        "dl_failed": "Couldn't download that link — it may be private or blocked.",
        "video_no_song": "No song was detected in this video.",
        "song_dl_failed": "Matched the song, but couldn't grab the full track right now 😅",
        "error": "Something glitched for a sec — try sending it again!",
    },
    "ru": {
        "button": "🇷🇺 Русский",
        "welcome": "Здесь можно найти любую песню — просто отправь отрывок, ссылку или название.",
        "found_header": "🎵 Трек найден",
        "not_found": "Не удалось распознать трек 😅 Отправь более чёткий отрывок или название!",
        "lyrics_btn": "📝 Текст песни",
        "similar_btn": "🎧 Похожая музыка",
        "lyrics_not_found": "Текст для этого трека не найден 😅",
        "similar_not_found": "Пока не нашлось похожих треков 😅",
        "sim_dl_btn": "⬇️ Скачать",
        "sim_next_btn": "⏭ Далее",
        "sim_end": "Это был последний трек 🎧",
        "translate_btn": "🌐 Перевести на русский",
        "orig_btn": "📄 Оригинал",
        "translate_failed": "Не удалось перевести 😅",
        "liked_empty": "Пока нет лайкнутых треков 🤍 Нажми на сердце под песней!",
        "liked_header": "❤️ Мои треки",
        "liked_added": "Добавлено в Мои треки ❤️",
        "liked_removed": "Удалено из Моих треков 🤍",
        "too_big": "Файл больше 50 МБ — ограничение Telegram для ботов 😅",
        "dl_failed": "Не удалось скачать по этой ссылке.",
        "video_no_song": "В этом видео не удалось определить песню.",
        "song_dl_failed": "Песню нашёл, но полную версию сейчас не вышло скачать 😅",
        "error": "Что-то пошло не так, попробуй ещё раз!",
    },
    "tr": {
        "button": "🇹🇷 Türkçe",
        "welcome": "Burada istediğin her şarkıyı bulabilirsin — bir kesit, link veya şarkının adını göndermen yeterli.",
        "found_header": "🎵 Şarkı Bulundu",
        "not_found": "Şarkıyı tanıyamadım 😅 Daha net bir kesit veya adını gönder!",
        "lyrics_btn": "📝 Şarkı Sözleri",
        "similar_btn": "🎧 Benzer Müzikler",
        "lyrics_not_found": "Bu şarkının sözleri bulunamadı 😅",
        "similar_not_found": "Şu an benzer şarkı bulunamadı 😅",
        "sim_dl_btn": "⬇️ İndir",
        "sim_next_btn": "⏭ Sonraki",
        "sim_end": "Listenin sonuna geldin 🎧",
        "translate_btn": "🌐 Türkçeye çevir",
        "orig_btn": "📄 Orijinal",
        "translate_failed": "Şu an çeviremedim 😅",
        "liked_empty": "Henüz beğendiğin şarkı yok 🤍 Kalbe basıp buraya kaydedebilirsin!",
        "liked_header": "❤️ Şarkılarım",
        "liked_added": "Şarkılarıma eklendi ❤️",
        "liked_removed": "Şarkılarımdan çıkarıldı 🤍",
        "too_big": "Dosya 50 MB'tan büyük, Telegram bot sınırını aşıyor 😅",
        "dl_failed": "Bu link indirilemedi.",
        "video_no_song": "Bu videoda bir şarkı tespit edilemedi.",
        "song_dl_failed": "Şarkıyı buldum ama tam dosyayı şu an indiremedim 😅",
        "error": "Küçük bir sorun oldu, tekrar dener misin?",
    },
    "ar": {
        "button": "🇸🇦 العربية",
        "welcome": "هنا تقدر تلاقي أي أغنية تبغاها — فقط أرسل مقطعاً أو رابطاً أو اسمها.",
        "found_header": "🎵 تم العثور على الأغنية",
        "not_found": "ما قدرت أتعرف على الأغنية 😅 جرب مقطع أوضح أو أرسل اسمها!",
        "lyrics_btn": "📝 كلمات الأغنية",
        "similar_btn": "🎧 أغاني مشابهة",
        "lyrics_not_found": "ما لقيت كلمات لهذه الأغنية 😅",
        "similar_not_found": "ما لقيت أغاني مشابهة حالياً 😅",
        "sim_dl_btn": "⬇️ تحميل",
        "sim_next_btn": "⏭ التالي",
        "sim_end": "وصلت لنهاية القائمة 🎧",
        "translate_btn": "🌐 ترجمة للعربية",
        "orig_btn": "📄 الأصل",
        "translate_failed": "ما قدرت أترجم حالياً 😅",
        "liked_empty": "ما عندك أغاني مفضلة بعد 🤍 اضغط القلب تحت أي أغنية لحفظها هنا!",
        "liked_header": "❤️ أغانيّ",
        "liked_added": "تمت الإضافة إلى أغانيّ ❤️",
        "liked_removed": "تمت الإزالة من أغانيّ 🤍",
        "too_big": "حجم الملف أكبر من 50 ميجابايت (حد تلجرام للبوتات) 😅",
        "dl_failed": "ما قدرت أحمل هذا الرابط.",
        "video_no_song": "ما تم التعرف على أغنية في هذا الفيديو.",
        "song_dl_failed": "تعرفت على الأغنية بس ما قدرت أحمل النسخة الكاملة حالياً 😅",
        "error": "صار خطأ بسيط، جرب ترسلها مرة ثانية!",
    },
    "de": {
        "button": "🇩🇪 Deutsch",
        "welcome": "Hier findest du jeden Song, den du suchst — schick einfach einen Clip, einen Link oder den Namen.",
        "found_header": "🎵 Song gefunden",
        "not_found": "Konnte den Song nicht erkennen 😅 Schick einen klareren Clip oder den Namen!",
        "lyrics_btn": "📝 Songtext",
        "similar_btn": "🎧 Ähnliche Musik",
        "lyrics_not_found": "Kein Songtext für diesen Track gefunden 😅",
        "similar_not_found": "Momentan keine ähnlichen Songs gefunden 😅",
        "sim_dl_btn": "⬇️ Herunterladen",
        "sim_next_btn": "⏭ Weiter",
        "sim_end": "Ende der Liste erreicht 🎧",
        "translate_btn": "🌐 Auf Deutsch übersetzen",
        "orig_btn": "📄 Original",
        "translate_failed": "Übersetzung hat gerade nicht geklappt 😅",
        "liked_empty": "Noch keine Favoriten 🤍 Tippe auf das Herz unter einem Song!",
        "liked_header": "❤️ Meine Songs",
        "liked_added": "Zu Meine Songs hinzugefügt ❤️",
        "liked_removed": "Aus Meine Songs entfernt 🤍",
        "too_big": "Die Datei ist größer als 50 MB (Telegram-Limit) 😅",
        "dl_failed": "Konnte diesen Link nicht laden.",
        "video_no_song": "In diesem Video wurde kein Song erkannt.",
        "song_dl_failed": "Song erkannt, aber die volle Datei konnte gerade nicht geladen werden 😅",
        "error": "Kurzer Hänger — schick es bitte nochmal!",
    },
}

LANG_DISPLAY = {
    "fa": "Persian",
    "en": "English",
    "ru": "Russian",
    "tr": "Turkish",
    "ar": "Arabic",
    "de": "German",
}


def get_lang(user_id: int | None) -> str:
    if user_id and user_id in USER_LANG:
        return USER_LANG[user_id]
    return "fa"


def t(user_id: int | None, key: str) -> str:
    lang = get_lang(user_id)
    return LANGUAGES.get(lang, LANGUAGES["fa"]).get(key, LANGUAGES["fa"][key])


def language_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(LANGUAGES["fa"]["button"], callback_data="lang:fa"),
                InlineKeyboardButton(LANGUAGES["en"]["button"], callback_data="lang:en"),
            ],
            [
                InlineKeyboardButton(LANGUAGES["ru"]["button"], callback_data="lang:ru"),
                InlineKeyboardButton(LANGUAGES["tr"]["button"], callback_data="lang:tr"),
            ],
            [
                InlineKeyboardButton(LANGUAGES["ar"]["button"], callback_data="lang:ar"),
                InlineKeyboardButton(LANGUAGES["de"]["button"], callback_data="lang:de"),
            ],
        ]
    )


def _track_key(track: dict) -> str:
    return f"{(track.get('title') or '').strip().lower()}|{(track.get('artist') or '').strip().lower()}"


def is_track_liked(user_id: int | None, track: dict) -> bool:
    if not user_id:
        return False
    tk = _track_key(track)
    return any(_track_key(x) == tk for x in LIKED_TRACKS.get(user_id, []))


def song_buttons(track_id: str, user_id: int | None) -> InlineKeyboardMarkup:
    track = TRACK_CACHE.get(track_id) or {}
    heart = "❤️" if is_track_liked(user_id, track) else "🤍"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t(user_id, "lyrics_btn"), callback_data=f"lyr:{track_id}"),
                InlineKeyboardButton(t(user_id, "similar_btn"), callback_data=f"sim:{track_id}"),
                InlineKeyboardButton(heart, callback_data=f"lik:{track_id}"),
            ]
        ]
    )


def lyrics_translate_button(track_id: str, user_id: int | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(user_id, "translate_btn"), callback_data=f"tr:{track_id}"
                )
            ]
        ]
    )


def lyrics_orig_button(track_id: str, user_id: int | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(user_id, "orig_btn"), callback_data=f"orig:{track_id}"
                )
            ]
        ]
    )


def similar_preview_buttons(
    sid: str, idx: int, total: int, user_id: int | None
) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(t(user_id, "sim_dl_btn"), callback_data=f"smd:{sid}:{idx}"),
    ]
    if idx + 1 < total:
        row.append(
            InlineKeyboardButton(
                t(user_id, "sim_next_btn"), callback_data=f"smn:{sid}:{idx + 1}"
            )
        )
    return InlineKeyboardMarkup([row])


def cache_sim_session(base_title: str, tracks: list[dict]) -> str:
    if len(SIM_SESSIONS) > MAX_CACHE_ITEMS:
        oldest_key = next(iter(SIM_SESSIONS))
        SIM_SESSIONS.pop(oldest_key, None)
    sid = uuid.uuid4().hex[:8]
    SIM_SESSIONS[sid] = {"base_title": base_title, "tracks": tracks}
    return sid


def cache_track(info: dict) -> str:
    if len(TRACK_CACHE) > MAX_CACHE_ITEMS:
        oldest_key = next(iter(TRACK_CACHE))
        TRACK_CACHE.pop(oldest_key, None)
    tid = uuid.uuid4().hex[:10]
    TRACK_CACHE[tid] = info
    return tid


def remember_msg(chat_id: int, message_id: int, meta: dict) -> None:
    if len(MSG_META) > MAX_CACHE_ITEMS:
        oldest_key = next(iter(MSG_META))
        MSG_META.pop(oldest_key, None)
    MSG_META[(chat_id, message_id)] = meta


def build_system_prompt(lang_code: str) -> str:
    lang_name = LANG_DISPLAY.get(lang_code, "Persian")
    return (
        f"You are {BOT_DISPLAY_NAME}, a sleek, friendly, human-feeling music assistant bot on Telegram.\n"
        f"Reply naturally in {lang_name} (match the user's language if they clearly write in another language).\n"
        "Sound like a real music-loving friend texting on Telegram: short, warm, natural, witty, zero robotic filler.\n"
        "Never mention any owner's personal name, never say who built you using a personal name, and never add extra links.\n"
        "If the user replies to a video, audio, or track message, the replied message context is provided directly in your input — "
        "always refer to THAT exact video/song directly and NEVER ask 'which video?'.\n"
        "Keep answers concise (1-3 short sentences unless lyrics or a song list is requested)."
    )


async def ask_gemini(system_prompt: str, user_text: str, sender_name: str = "") -> str:
    if not GEMINI_API_KEY:
        return "AI key is not configured yet."

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    content_text = f"[User: {sender_name}]\n{user_text}" if sender_name else user_text

    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": content_text}]}],
        "generationConfig": {"temperature": 0.85, "maxOutputTokens": 700},
    }

    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()

    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    reply = "".join(p.get("text", "") for p in parts).strip()
    return reply or "..."


async def send_powered_by(msg) -> None:
    try:
        await msg.reply_text(POWERED_BY_TEXT)
    except Exception as exc:
        logger.warning("Failed sending Powered by message: %s", exc)


def download_media_sync(url: str, out_dir: str, audio_only: bool = False) -> dict:
    """Download video or audio using yt-dlp."""
    ydl_opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "max_filesize": MAX_FILE_BYTES,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        },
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
        ydl_opts["format"] = (
            "mp4[filesize<48M]/best[ext=mp4][filesize<48M]/best[filesize<48M]/best"
        )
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


def download_audio_by_query_sync(query: str, out_dir: str) -> dict | None:
    """Search YouTube for a track name/artist and download MP3 audio."""
    ydl_opts = {
        "outtmpl": os.path.join(out_dir, "song_%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch1",
        "format": "bestaudio/best",
        "max_filesize": MAX_FILE_BYTES,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ],
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            result = ydl.extract_info(f"ytsearch1:{query}", download=True)
            entries = result.get("entries") if result else None
            info = entries[0] if entries else result
            if not info:
                return None
            filepath = str(Path(ydl.prepare_filename(info)).with_suffix(".mp3"))
            if not os.path.exists(filepath):
                return None
            return {
                "path": filepath,
                "title": info.get("title") or query,
                "uploader": info.get("uploader") or "",
                "duration": info.get("duration") or 0,
            }
    except Exception as exc:
        logger.warning("Audio search download failed for '%s': %s", query, exc)
        return None


async def extract_audio_clip(
    media_path: str, out_dir: str, start_sec: int = 0, duration: int = 18
) -> str | None:
    """Extract a clean audio clip window for Shazam fingerprinting."""
    clip_path = os.path.join(out_dir, f"shazam_clip_{start_sec}.mp3")
    cmd = ["ffmpeg", "-y"]
    if start_sec > 0:
        cmd += ["-ss", str(start_sec)]
    cmd += [
        "-i",
        media_path,
        "-t",
        str(duration),
        "-vn",
        "-acodec",
        "libmp3lame",
        "-b:a",
        "128k",
        clip_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if os.path.exists(clip_path) and os.path.getsize(clip_path) > 1000:
        return clip_path
    return None


async def identify_song_multi_window(media_path: str, out_dir: str) -> dict | None:
    """Try multiple audio windows (0s, 12s, 25s) so reels with talking intros still match."""
    for start in (0, 12, 25):
        clip = await extract_audio_clip(media_path, out_dir, start_sec=start, duration=18)
        if not clip:
            continue
        track = await identify_song_full(clip)
        if track:
            return track
    return None


async def extract_full_mp3(media_path: str, out_dir: str) -> str | None:
    """Extract the full audio track of a video as MP3."""
    mp3_path = os.path.join(out_dir, "clip_audio.mp3")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-i",
        media_path,
        "-vn",
        "-acodec",
        "libmp3lame",
        "-b:a",
        "192k",
        mp3_path,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
        return mp3_path
    return None


async def identify_song_full(audio_path: str) -> dict | None:
    """Return structured track info from ShazamIO."""
    try:
        shazam = Shazam()
        out = await shazam.recognize(audio_path)
        track = out.get("track")
        if not track:
            return None
        title = (track.get("title") or "").strip()
        artist = (track.get("subtitle") or "").strip()
        if not title:
            return None
        return {
            "title": title,
            "artist": artist,
            "shazam_key": str(track.get("key") or ""),
            "album": _extract_album(track),
        }
    except Exception as exc:
        logger.warning("Shazam recognition failed: %s", exc)
        return None


def _extract_album(track: dict) -> str:
    for sec in track.get("sections", []):
        for meta in sec.get("metadata", []):
            if str(meta.get("title", "")).lower() == "album":
                return str(meta.get("text", "")).strip()
    return ""


async def fetch_lyrics(title: str, artist: str, lang_code: str) -> str | None:
    """Fetch lyrics via lrclib.net -> lyrics.ovh -> Gemini fallback."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        # 1) lrclib.net exact match
        try:
            r = await client.get(
                "https://lrclib.net/api/get",
                params={"track_name": title, "artist_name": artist},
            )
            if r.status_code == 200:
                data = r.json()
                lyrics = (data.get("plainLyrics") or "").strip()
                if lyrics:
                    return lyrics
        except Exception as exc:
            logger.debug("lrclib get failed: %s", exc)

        # 2) lrclib.net search fallback
        try:
            r = await client.get(
                "https://lrclib.net/api/search",
                params={"q": f"{artist} {title}".strip()},
            )
            if r.status_code == 200:
                items = r.json()
                if isinstance(items, list):
                    for item in items:
                        lyrics = (item.get("plainLyrics") or "").strip()
                        if lyrics:
                            return lyrics
        except Exception as exc:
            logger.debug("lrclib search failed: %s", exc)

        # 3) lyrics.ovh fallback
        if artist and title:
            try:
                r = await client.get(
                    f"https://api.lyrics.ovh/v1/{artist}/{title}"
                )
                if r.status_code == 200:
                    lyrics = (r.json().get("lyrics") or "").strip()
                    if lyrics:
                        return lyrics
            except Exception as exc:
                logger.debug("lyrics.ovh failed: %s", exc)

    # 4) Gemini fallback for songs in Persian/Arabic/less-indexed catalogs
    if GEMINI_API_KEY:
        try:
            prompt = (
                f"Provide the lyrics for the song '{title}' by '{artist}'. "
                "Output ONLY the lyrics cleanly with line breaks — no intro, no outro, no links. "
                "If you genuinely don't know the exact lyrics, reply with exactly: NOT_FOUND"
            )
            ans = await ask_gemini(
                f"You are a lyrics lookup assistant for {BOT_DISPLAY_NAME}. Never invent fake lyrics.",
                prompt,
            )
            if ans and "NOT_FOUND" not in ans.upper() and len(ans) > 30:
                return ans.strip()
        except Exception as exc:
            logger.debug("Gemini lyrics fallback failed: %s", exc)

    return None


def _extract_preview_url(track: dict) -> str:
    """Extract official short audio preview URL (.m4a) from Shazam track hub."""
    hub = track.get("hub") or {}
    for action in hub.get("actions") or []:
        if str(action.get("type", "")).lower() == "uri":
            uri = str(action.get("uri") or "").strip()
            if uri.startswith("http") and (".m4a" in uri or "audio-ssl.itunes.apple.com" in uri):
                return uri
    for opt in hub.get("options") or []:
        for action in opt.get("actions") or []:
            uri = str(action.get("uri") or "").strip()
            if uri.startswith("http") and (".m4a" in uri or "audio-ssl.itunes.apple.com" in uri):
                return uri
    return ""


async def build_voice_preview(track: dict, out_dir: str, duration: int = 20) -> str | None:
    """Create a Telegram-ready OGG/Opus voice preview clip for a similar track."""
    ogg_path = os.path.join(out_dir, f"preview_{uuid.uuid4().hex[:6]}.ogg")
    raw_path = os.path.join(out_dir, f"raw_{uuid.uuid4().hex[:6]}.m4a")

    # 1) Fast path: official Shazam/Apple preview URL
    preview_url = (track.get("preview_url") or "").strip()
    if preview_url:
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                r = await client.get(preview_url)
                if r.status_code == 200 and len(r.content) > 5000:
                    with open(raw_path, "wb") as f:
                        f.write(r.content)
                    proc = await asyncio.create_subprocess_exec(
                        "ffmpeg",
                        "-y",
                        "-i",
                        raw_path,
                        "-t",
                        str(duration),
                        "-vn",
                        "-c:a",
                        "libopus",
                        "-b:a",
                        "48k",
                        ogg_path,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await proc.wait()
                    if os.path.exists(ogg_path) and os.path.getsize(ogg_path) > 1000:
                        return ogg_path
        except Exception as exc:
            logger.debug("Official preview download failed for '%s': %s", track.get("title"), exc)

    # 2) Fallback: search YouTube & cut a 20s preview from around 0:25
    query = f"{track.get('artist', '')} {track.get('title', '')}".strip()
    if not query:
        return None
    loop = asyncio.get_running_loop()
    dl = await loop.run_in_executor(None, download_audio_by_query_sync, query, out_dir)
    if not dl or not os.path.exists(dl["path"]):
        return None

    start_sec = "25" if (dl.get("duration") or 0) > 60 else "0"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-ss",
        start_sec,
        "-i",
        dl["path"],
        "-t",
        str(duration),
        "-vn",
        "-c:a",
        "libopus",
        "-b:a",
        "48k",
        ogg_path,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if os.path.exists(ogg_path) and os.path.getsize(ogg_path) > 1000:
        return ogg_path
    return None


async def fetch_similar_tracks(
    title: str, artist: str, shazam_key: str, lang_code: str
) -> list[dict]:
    """Return structured similar tracks (up to 8) via ShazamIO -> Gemini fallback."""
    results: list[dict] = []
    if shazam_key:
        try:
            shazam = Shazam()
            related = await shazam.related_tracks(
                track_id=int(shazam_key), limit=8, offset=0
            )
            for item in (related.get("tracks") or [])[:8]:
                rt = (item.get("title") or "").strip()
                ra = (item.get("subtitle") or "").strip()
                if not rt:
                    continue
                results.append(
                    {
                        "title": rt,
                        "artist": ra,
                        "shazam_key": str(item.get("key") or ""),
                        "album": _extract_album(item),
                        "preview_url": _extract_preview_url(item),
                    }
                )
        except Exception as exc:
            logger.debug("Shazam related_tracks failed: %s", exc)

    if results:
        return results

    # Gemini fallback
    if GEMINI_API_KEY:
        try:
            prompt = (
                f"List 6 real, well-known songs similar in vibe/genre to '{title}' by '{artist}'. "
                "Output STRICTLY one song per line in the format: Song Title ||| Artist Name\n"
                "No bullets, no numbering, no intro, no extra text, no links."
            )
            ans = await ask_gemini(
                f"You are a music recommendation engine for {BOT_DISPLAY_NAME}.",
                prompt,
            )
            for line in (ans or "").splitlines():
                line = line.strip().lstrip("•-*0123456789. ").strip()
                if "|||" in line:
                    t_part, a_part = line.split("|||", 1)
                    rt, ra = t_part.strip(), a_part.strip()
                    if rt:
                        results.append(
                            {
                                "title": rt,
                                "artist": ra,
                                "shazam_key": "",
                                "album": "",
                                "preview_url": "",
                            }
                        )
                elif "—" in line:
                    t_part, a_part = line.split("—", 1)
                    rt, ra = t_part.strip(), a_part.strip()
                    if rt:
                        results.append(
                            {
                                "title": rt,
                                "artist": ra,
                                "shazam_key": "",
                                "album": "",
                                "preview_url": "",
                            }
                        )
        except Exception as exc:
            logger.debug("Gemini similar fallback failed: %s", exc)

    return results[:8]


async def translate_lyrics(lyrics: str, lang_code: str) -> str | None:
    """Translate lyrics naturally into the user's selected language via Gemini."""
    if not GEMINI_API_KEY or not lyrics.strip():
        return None
    target_lang = LANG_DISPLAY.get(lang_code, "Persian")
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    prompt = (
        f"Translate the following song lyrics naturally and poetically into {target_lang}. "
        "Keep the exact line breaks and verse structure. Output ONLY the translated lyrics — "
        "no intro, no explanation, no notes, no links.\n\n"
        f"{lyrics[:3500]}"
    )
    payload = {
        "systemInstruction": {
            "parts": [
                {
                    "text": f"You are a poetic lyrics translator for {BOT_DISPLAY_NAME}. Preserve emotion and verse breaks."
                }
            ]
        },
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 2048},
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        translated = "".join(p.get("text", "") for p in parts).strip()
        return translated or None
    except Exception as exc:
        logger.warning("Gemini lyrics translation failed: %s", exc)
        return None


async def send_similar_preview(
    bot, target_msg, user_id: int | None, sid: str, idx: int
) -> None:
    """Send ONE blind similar track voice preview (no name spoiler!) with Download & Next buttons."""
    session = SIM_SESSIONS.get(sid)
    if not session:
        await target_msg.reply_text(t(user_id, "similar_not_found"))
        return
    tracks = session["tracks"]
    if idx < 0 or idx >= len(tracks):
        await target_msg.reply_text(t(user_id, "sim_end"))
        return

    track = tracks[idx]
    total = len(tracks)
    markup = similar_preview_buttons(sid, idx, total, user_id)
    caption = f"🎧 {idx + 1}/{total}"

    await bot.send_chat_action(chat_id=target_msg.chat_id, action=ChatAction.RECORD_VOICE)
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            voice_path = await build_voice_preview(track, tmpdir, duration=20)
            if voice_path and os.path.exists(voice_path):
                with open(voice_path, "rb") as f:
                    await target_msg.reply_voice(
                        voice=f,
                        caption=caption,
                        reply_markup=markup,
                    )
            else:
                # If preview unavailable, skip silently to the next one
                if idx + 1 < total:
                    await send_similar_preview(bot, target_msg, user_id, sid, idx + 1)
                else:
                    await target_msg.reply_text(t(user_id, "sim_end"))
        except Exception as exc:
            logger.exception("Failed sending similar preview: %s", exc)
            await target_msg.reply_text(t(user_id, "error"))


async def send_song_package(
    target_msg,
    user_id: int | None,
    track: dict,
    audio_path: str | None = None,
) -> None:
    """Send song audio + sleek card with Lyrics & Similar buttons + Powered by @txpuw."""
    title = track.get("title") or "Unknown"
    artist = track.get("artist") or ""
    tid = cache_track(track)
    markup = song_buttons(tid, user_id)

    caption_lines = [f"<b>{t(user_id, 'found_header')}</b>"]
    caption_lines.append(f"🎶 <b>{title}</b>")
    if artist:
        caption_lines.append(f"👤 {artist}")
    if track.get("album"):
        caption_lines.append(f"💿 {track['album']}")
    caption = "\n".join(caption_lines)

    sent = None
    if audio_path and os.path.exists(audio_path) and os.path.getsize(audio_path) <= MAX_FILE_BYTES:
        with open(audio_path, "rb") as f:
            sent = await target_msg.reply_audio(
                audio=f,
                title=title[:64],
                performer=artist[:64] or BOT_DISPLAY_NAME,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
    else:
        sent = await target_msg.reply_text(
            caption,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )

    if sent:
        remember_msg(
            sent.chat_id,
            sent.message_id,
            {"type": "song", "title": title, "artist": artist, "track_id": tid},
        )
    await send_powered_by(target_msg)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    user_id = update.effective_user.id if update.effective_user else None
    if user_id and user_id in USER_LANG:
        await update.message.reply_text(
            f"🎧 <b>{BOT_DISPLAY_NAME}</b>\n\n{t(user_id, 'welcome')}",
            parse_mode=ParseMode.HTML,
        )
        return
    await update.message.reply_text(
        f"🎧 <b>{BOT_DISPLAY_NAME}</b>\n\n"
        "زبان خود را انتخاب کنید / Choose your language / Выберите язык:",
        parse_mode=ParseMode.HTML,
        reply_markup=language_markup(),
    )


async def cmd_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        f"🎧 <b>{BOT_DISPLAY_NAME}</b>\n\n"
        "زبان خود را انتخاب کنید / Choose your language / Выберите язык:",
        parse_mode=ParseMode.HTML,
        reply_markup=language_markup(),
    )


async def cmd_liked(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    user_id = update.effective_user.id if update.effective_user else None
    items = LIKED_TRACKS.get(user_id or 0, [])
    if not items:
        await update.message.reply_text(t(user_id, "liked_empty"))
        return

    rows = []
    for idx, tr in enumerate(items[:25]):
        label = f"🎵 {tr['title']}"
        if tr.get("artist"):
            label += f" — {tr['artist']}"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"lp:{idx}")])

    await update.message.reply_text(
        f"<b>{t(user_id, 'liked_header')}</b> ({len(items)})",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data
    user_id = query.from_user.id if query.from_user else None

    if data.startswith("lang:"):
        await query.answer()
        code = data.split(":", 1)[1]
        if code in LANGUAGES and user_id:
            USER_LANG[user_id] = code
        await query.edit_message_text(
            f"🎧 <b>{BOT_DISPLAY_NAME}</b>\n\n{t(user_id, 'welcome')}",
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("lik:"):
        tid = data.split(":", 1)[1]
        track = TRACK_CACHE.get(tid)
        if not track or not user_id:
            await query.answer()
            return
        user_likes = LIKED_TRACKS.setdefault(user_id, [])
        tk = _track_key(track)
        existing_idx = next(
            (i for i, x in enumerate(user_likes) if _track_key(x) == tk), None
        )
        if existing_idx is not None:
            user_likes.pop(existing_idx)
            await query.answer(t(user_id, "liked_removed"))
        else:
            user_likes.insert(0, dict(track))
            await query.answer(t(user_id, "liked_added"))
        try:
            await query.edit_message_reply_markup(reply_markup=song_buttons(tid, user_id))
        except Exception as exc:
            logger.debug("edit_message_reply_markup failed: %s", exc)
        return

    if data.startswith("lp:"):
        await query.answer()
        idx = int(data.split(":", 1)[1])
        items = LIKED_TRACKS.get(user_id or 0, [])
        if idx < 0 or idx >= len(items):
            return
        track = items[idx]
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.UPLOAD_AUDIO
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                loop = asyncio.get_running_loop()
                q_str = f"{track.get('artist', '')} {track['title']}".strip()
                dl_song = await loop.run_in_executor(
                    None, download_audio_by_query_sync, f"{q_str} official audio", tmpdir
                )
                if not dl_song:
                    dl_song = await loop.run_in_executor(
                        None, download_audio_by_query_sync, q_str, tmpdir
                    )
                audio_path = (
                    dl_song["path"]
                    if (dl_song and os.path.exists(dl_song["path"]))
                    else None
                )
                await send_song_package(query.message, user_id, track, audio_path)
            except Exception as exc:
                logger.exception("Liked track download failed: %s", exc)
                await query.message.reply_text(t(user_id, "song_dl_failed"))
        return

    if data.startswith("lyr:"):
        await query.answer()
        tid = data.split(":", 1)[1]
        track = TRACK_CACHE.get(tid)
        if not track:
            await query.message.reply_text(t(user_id, "lyrics_not_found"))
            return
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.TYPING
        )
        lyrics = LYRICS_CACHE.get(tid)
        if not lyrics:
            lyrics = await fetch_lyrics(track["title"], track.get("artist", ""), get_lang(user_id))
            if lyrics:
                if len(LYRICS_CACHE) > MAX_CACHE_ITEMS:
                    LYRICS_CACHE.pop(next(iter(LYRICS_CACHE)), None)
                LYRICS_CACHE[tid] = lyrics
        if not lyrics:
            await query.message.reply_text(t(user_id, "lyrics_not_found"))
            return
        header = f"📝 <b>{track['title']}</b>"
        if track.get("artist"):
            header += f" — {track['artist']}"
        full_text = f"{header}\n\n{lyrics}"
        if len(full_text) > 3950:
            full_text = full_text[:3950] + "\n..."
        await query.message.reply_text(
            full_text,
            parse_mode=ParseMode.HTML,
            reply_markup=lyrics_translate_button(tid, user_id),
        )
        return

    if data.startswith("tr:"):
        await query.answer()
        tid = data.split(":", 1)[1]
        track = TRACK_CACHE.get(tid)
        lyrics = LYRICS_CACHE.get(tid)
        if not lyrics and track:
            lyrics = await fetch_lyrics(track["title"], track.get("artist", ""), get_lang(user_id))
            if lyrics:
                LYRICS_CACHE[tid] = lyrics
        if not lyrics:
            await query.message.reply_text(t(user_id, "lyrics_not_found"))
            return
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.TYPING
        )
        translated = await translate_lyrics(lyrics, get_lang(user_id))
        if not translated:
            await query.message.reply_text(t(user_id, "translate_failed"))
            return
        header = f"🌐 <b>{track['title']}</b>" if track else "🌐"
        if track and track.get("artist"):
            header += f" — {track['artist']}"
        full_text = f"{header}\n\n{translated}"
        if len(full_text) > 3950:
            full_text = full_text[:3950] + "\n..."
        # Edit the exact same lyrics message in-place!
        await query.edit_message_text(
            full_text,
            parse_mode=ParseMode.HTML,
            reply_markup=lyrics_orig_button(tid, user_id),
        )
        return

    if data.startswith("orig:"):
        await query.answer()
        tid = data.split(":", 1)[1]
        track = TRACK_CACHE.get(tid)
        lyrics = LYRICS_CACHE.get(tid)
        if not lyrics:
            return
        header = f"📝 <b>{track['title']}</b>" if track else "📝"
        if track and track.get("artist"):
            header += f" — {track['artist']}"
        full_text = f"{header}\n\n{lyrics}"
        if len(full_text) > 3950:
            full_text = full_text[:3950] + "\n..."
        await query.edit_message_text(
            full_text,
            parse_mode=ParseMode.HTML,
            reply_markup=lyrics_translate_button(tid, user_id),
        )
        return

    if data.startswith("sim:"):
        await query.answer()
        tid = data.split(":", 1)[1]
        track = TRACK_CACHE.get(tid)
        if not track:
            await query.message.reply_text(t(user_id, "similar_not_found"))
            return
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.RECORD_VOICE
        )
        tracks = await fetch_similar_tracks(
            track["title"],
            track.get("artist", ""),
            track.get("shazam_key", ""),
            get_lang(user_id),
        )
        if not tracks:
            await query.message.reply_text(t(user_id, "similar_not_found"))
            return
        sid = cache_sim_session(track["title"], tracks)
        await send_similar_preview(context.bot, query.message, user_id, sid, 0)
        return

    if data.startswith("smn:"):
        await query.answer()
        parts = data.split(":")
        if len(parts) != 3:
            return
        sid, idx_str = parts[1], parts[2]
        await send_similar_preview(context.bot, query.message, user_id, sid, int(idx_str))
        return

    if data.startswith("smd:"):
        await query.answer()
        parts = data.split(":")
        if len(parts) != 3:
            return
        sid, idx_str = parts[1], parts[2]
        session = SIM_SESSIONS.get(sid)
        if not session:
            await query.message.reply_text(t(user_id, "similar_not_found"))
            return
        idx = int(idx_str)
        if idx < 0 or idx >= len(session["tracks"]):
            return
        track = session["tracks"][idx]
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.UPLOAD_AUDIO
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                loop = asyncio.get_running_loop()
                q_str = f"{track.get('artist', '')} {track['title']}".strip()
                dl_song = await loop.run_in_executor(
                    None, download_audio_by_query_sync, f"{q_str} official audio", tmpdir
                )
                if not dl_song:
                    dl_song = await loop.run_in_executor(
                        None, download_audio_by_query_sync, q_str, tmpdir
                    )
                audio_path = (
                    dl_song["path"]
                    if (dl_song and os.path.exists(dl_song["path"]))
                    else None
                )
                if not audio_path:
                    await query.message.reply_text(t(user_id, "song_dl_failed"))
                    return
                await send_song_package(query.message, user_id, track, audio_path)
            except Exception as exc:
                logger.exception("Similar song full download failed: %s", exc)
                await query.message.reply_text(t(user_id, "song_dl_failed"))
        return


async def handle_media_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    msg = update.message
    if not msg:
        return
    user_id = update.effective_user.id if update.effective_user else None

    audio_only = bool(AUDIO_ONLY_DOMAIN_REGEX.search(url))
    await context.bot.send_chat_action(
        chat_id=msg.chat_id,
        action=ChatAction.UPLOAD_AUDIO if audio_only else ChatAction.UPLOAD_VIDEO,
    )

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
                await msg.reply_text(t(user_id, "too_big"))
                return

            # Identify the REAL song used in the video across multiple time windows
            track = await identify_song_multi_window(media_path, tmpdir)

            # 1) Send video (unless audio-only source)
            if not audio_only:
                vid_caption = (info["title"][:160]) if info["title"] and info["title"] != "media" else None
                with open(media_path, "rb") as f:
                    sent_vid = await msg.reply_video(
                        video=f,
                        caption=vid_caption,
                        supports_streaming=True,
                    )
                remember_msg(
                    sent_vid.chat_id,
                    sent_vid.message_id,
                    {
                        "type": "video",
                        "title": info["title"],
                        "url": url,
                        "song_title": track["title"] if track else "",
                        "song_artist": track["artist"] if track else "",
                    },
                )

            # 2) Send the ACTUAL identified song MP3 (never raw ripped video audio!)
            if track:
                full_audio_path = media_path if audio_only else None
                if not full_audio_path:
                    await context.bot.send_chat_action(
                        chat_id=msg.chat_id, action=ChatAction.UPLOAD_AUDIO
                    )
                    q_str = f"{track.get('artist', '')} {track['title']}".strip()
                    dl_song = await loop.run_in_executor(
                        None, download_audio_by_query_sync, f"{q_str} official audio", tmpdir
                    )
                    if not dl_song:
                        dl_song = await loop.run_in_executor(
                            None, download_audio_by_query_sync, q_str, tmpdir
                        )
                    if dl_song and os.path.exists(dl_song["path"]):
                        full_audio_path = dl_song["path"]
                await send_song_package(msg, user_id, track, full_audio_path)
            elif audio_only:
                fallback_track = {
                    "title": info["title"][:64],
                    "artist": info["uploader"][:64],
                    "shazam_key": "",
                    "album": "",
                }
                await send_song_package(msg, user_id, fallback_track, media_path)
            else:
                await msg.reply_text(t(user_id, "video_no_song"))
        except Exception as exc:
            logger.exception("Media download failed for %s: %s", url, exc)
            await msg.reply_text(t(user_id, "dl_failed"))


async def handle_uploaded_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Identify a song from a voice note, audio file, or video sent directly."""
    msg = update.message
    if not msg:
        return
    user_id = update.effective_user.id if update.effective_user else None

    tg_obj = msg.audio or msg.voice or msg.video or msg.video_note
    if not tg_obj:
        return

    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.UPLOAD_AUDIO)
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            tg_file = await context.bot.get_file(tg_obj.file_id)
            raw_path = os.path.join(tmpdir, "incoming_media")
            await tg_file.download_to_drive(raw_path)

            track = await identify_song_multi_window(raw_path, tmpdir)
            if not track:
                await msg.reply_text(t(user_id, "not_found"))
                return

            loop = asyncio.get_running_loop()
            q_str = f"{track.get('artist', '')} {track['title']}".strip()
            dl_song = await loop.run_in_executor(
                None, download_audio_by_query_sync, f"{q_str} official audio", tmpdir
            )
            if not dl_song:
                dl_song = await loop.run_in_executor(
                    None, download_audio_by_query_sync, q_str, tmpdir
                )
            audio_path = (
                dl_song["path"]
                if (dl_song and os.path.exists(dl_song["path"]))
                else None
            )
            await send_song_package(msg, user_id, track, audio_path)
        except Exception as exc:
            logger.exception("Uploaded media recognition failed: %s", exc)
            await msg.reply_text(t(user_id, "error"))


def build_reply_context(msg) -> str:
    """Extract rich context from the message being replied to."""
    rep = msg.reply_to_message
    if not rep:
        return ""
    parts = []
    meta = MSG_META.get((rep.chat_id, rep.message_id))
    if meta:
        parts.append(f"[Replied item metadata: {meta}]")
    if rep.text:
        parts.append(f"[Replied text: {rep.text[:500]}]")
    if rep.caption:
        parts.append(f"[Replied caption: {rep.caption[:500]}]")
    if rep.video:
        parts.append("[The replied message contains a VIDEO clip.]")
    if rep.audio:
        parts.append(f"[The replied message contains an AUDIO track: {rep.audio.title or ''} - {rep.audio.performer or ''}]")
    if rep.voice:
        parts.append("[The replied message contains a VOICE note.]")
    return "\n".join(parts)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.text:
        return
    user_id = update.effective_user.id if update.effective_user else None

    text = msg.text.strip()
    urls = URL_REGEX.findall(text)
    media_urls = [u for u in urls if MEDIA_DOMAIN_REGEX.search(u)]

    if media_urls:
        await handle_media_link(update, context, media_urls[0])
        return

    # If user replied to a video/audio asking what song it is, directly recognize that media!
    if msg.reply_to_message and SONG_INTENT_REGEX.search(text):
        rep = msg.reply_to_message
        meta = MSG_META.get((rep.chat_id, rep.message_id))
        if meta and meta.get("song_title"):
            track = {
                "title": meta["song_title"],
                "artist": meta.get("song_artist", ""),
                "shazam_key": "",
                "album": "",
            }
            await send_song_package(msg, user_id, track, None)
            return
        if meta and meta.get("type") == "song":
            await send_song_package(msg, user_id, TRACK_CACHE.get(meta.get("track_id", ""), meta), None)
            return
        if rep.video or rep.audio or rep.voice:
            # Download replied media & run multi-window Shazam
            tg_obj = rep.audio or rep.voice or rep.video
            await context.bot.send_chat_action(
                chat_id=msg.chat_id, action=ChatAction.UPLOAD_AUDIO
            )
            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    tg_file = await context.bot.get_file(tg_obj.file_id)
                    raw_path = os.path.join(tmpdir, "replied_media")
                    await tg_file.download_to_drive(raw_path)
                    track = await identify_song_multi_window(raw_path, tmpdir)
                    if track:
                        loop = asyncio.get_running_loop()
                        q_str = f"{track.get('artist', '')} {track['title']}".strip()
                        dl_song = await loop.run_in_executor(
                            None, download_audio_by_query_sync, f"{q_str} official audio", tmpdir
                        )
                        if not dl_song:
                            dl_song = await loop.run_in_executor(
                                None, download_audio_by_query_sync, q_str, tmpdir
                            )
                        audio_path = dl_song["path"] if (dl_song and os.path.exists(dl_song["path"])) else None
                        await send_song_package(msg, user_id, track, audio_path)
                        return
                except Exception as exc:
                    logger.warning("Replied media recognition failed: %s", exc)
            await msg.reply_text(t(user_id, "not_found"))
            return

    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)
    reply_ctx = build_reply_context(msg)
    prompt_input = f"{reply_ctx}\nUser message: {text}" if reply_ctx else text

    try:
        reply = await ask_gemini(
            build_system_prompt(get_lang(user_id)),
            prompt_input,
            sender_name=update.effective_user.first_name or "",
        )
        sent = await msg.reply_text(reply)
        if sent:
            remember_msg(sent.chat_id, sent.message_id, {"type": "text", "text": reply[:200]})
    except Exception as exc:
        logger.exception("Gemini chat failed: %s", exc)
        await msg.reply_text(t(user_id, "error"))


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text=f"{BOT_DISPLAY_NAME} is running.")


async def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

    web_app = web.Application()
    web_app.router.add_get("/", health_handler)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health server listening on port %d", PORT)

    bot_app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", cmd_start))
    bot_app.add_handler(CommandHandler("lang", cmd_lang))
    bot_app.add_handler(CommandHandler("liked", cmd_liked))
    bot_app.add_handler(CallbackQueryHandler(on_callback))
    bot_app.add_handler(
        MessageHandler(
            (filters.AUDIO | filters.VOICE | filters.VIDEO | filters.VIDEO_NOTE),
            handle_uploaded_media,
        )
    )
    bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    await bot_app.initialize()
    await bot_app.bot.delete_webhook(drop_pending_updates=False)
    await bot_app.start()
    await bot_app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    logger.info("%s polling started.", BOT_DISPLAY_NAME)

    try:
        await asyncio.Event().wait()
    finally:
        await bot_app.updater.stop()
        await bot_app.stop()
        await bot_app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
