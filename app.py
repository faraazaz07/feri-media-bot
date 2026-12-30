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
MAX_CACHE_ITEMS = 600

# Supported languages
LANGUAGES = {
    "fa": {
        "button": "🇮🇷 فارسی",
        "welcome": "اینجا میتونی اهنگی رو که میخوای پیدا کنی فقط کافیه یه تیکشو یا اسمشو بفرستی.",
        "processing": "⏳ دارم بررسی می‌کنم، یه لحظه صبر کن...",
        "downloading": "⏳ دارم ویدیو رو دانلود می‌کنم و آهنگشو پیدا می‌کنم...",
        "searching": "🔎 دارم آهنگشو پیدا می‌کنم...",
        "found_header": "🎵 آهنگ پیدا شد",
        "not_found": "نتونستم آهنگ دقیقشو پیدا کنم 😅 یه تیکه واضح‌تر یا اسمشو بفرست!",
        "lyrics_btn": "📝 متن آهنگ",
        "similar_btn": "🎧 آهنگ‌های مشابه",
        "lyrics_loading": "📝 دارم متن آهنگ رو پیدا می‌کنم...",
        "lyrics_not_found": "متن این آهنگ رو نتونستم پیدا کنم 😅",
        "similar_loading": "🎧 دارم آهنگ‌های مشابه رو پیدا می‌کنم...",
        "similar_header": "🎧 آهنگ مشابه با",
        "similar_not_found": "فعلاً آهنگ مشابهی براش پیدا نشد 😅",
        "sim_dl_btn": "⬇️ دانلود",
        "sim_next_btn": "⏭ بعدی",
        "sim_loading_dl": "⬇️ دارم فایل کامل این آهنگ رو دانلود می‌کنم...",
        "sim_loading_preview": "🎧 دارم یه تیکه از آهنگ مشابه بعدی رو آماده می‌کنم...",
        "sim_end": "به آخر لیست آهنگ‌های مشابه رسیدی! 🎧",
        "translate_btn": "🌐 ترجمه به فارسی",
        "translate_loading": "🌐 دارم متن آهنگ رو ترجمه می‌کنم...",
        "translate_failed": "الان نتونستم ترجمه‌اش کنم 😅 دوباره امتحان کن!",
        "too_big": "فایلش از ۵۰ مگ بزرگ‌تره و تلگرام اجازه نمی‌ده بات بفرسته 😅",
        "dl_failed": "نتونستم این لینک رو دانلود کنم—یا پیج پرایوته یا سایت موقتاً اجازه نداده. یه لینک دیگه تست کن!",
        "video_no_song": "ویدیو رو برات فرستادم، ولی اسم آهنگشو نتونستم تشخیص بدم—اینم صداش 👇",
        "error": "یه لحظه هنگ کردم، دوباره بفرست!",
    },
    "en": {
        "button": "🇬🇧 English",
        "welcome": "Here you can find any song you want — just send a clip, a link, or its name.",
        "processing": "⏳ Checking it out, hang on...",
        "downloading": "⏳ Downloading the clip and identifying the song...",
        "searching": "🔎 Looking up the track...",
        "found_header": "🎵 Track Found",
        "not_found": "Couldn't recognize that track 😅 Try a clearer clip or send the song name!",
        "lyrics_btn": "📝 Lyrics",
        "similar_btn": "🎧 Similar Music",
        "lyrics_loading": "📝 Fetching lyrics...",
        "lyrics_not_found": "Couldn't find lyrics for this track 😅",
        "similar_loading": "🎧 Finding similar tracks...",
        "similar_header": "🎧 Similar to",
        "similar_not_found": "No similar tracks found right now 😅",
        "sim_dl_btn": "⬇️ Download",
        "sim_next_btn": "⏭ Next",
        "sim_loading_dl": "⬇️ Downloading the full track...",
        "sim_loading_preview": "🎧 Preparing the next preview...",
        "sim_end": "You've reached the end of similar tracks! 🎧",
        "translate_btn": "🌐 Translate to English",
        "translate_loading": "🌐 Translating lyrics...",
        "translate_failed": "Couldn't translate right now 😅 Try again!",
        "too_big": "This file is over 50 MB, which is Telegram's bot upload limit 😅",
        "dl_failed": "Couldn't download that link — it may be private or temporarily blocked. Try another link!",
        "video_no_song": "Sent the video! Couldn't match the song name, so here's the audio clip 👇",
        "error": "Something glitched for a sec — try sending it again!",
    },
    "ru": {
        "button": "🇷🇺 Русский",
        "welcome": "Здесь можно найти любую песню — просто отправь отрывок, ссылку или название.",
        "processing": "⏳ Проверяю, секундочку...",
        "downloading": "⏳ Скачиваю видео и ищу песню...",
        "searching": "🔎 Ищу трек...",
        "found_header": "🎵 Трек найден",
        "not_found": "Не удалось распознать трек 😅 Отправь более чёткий отрывок или название!",
        "lyrics_btn": "📝 Текст песни",
        "similar_btn": "🎧 Похожая музыка",
        "lyrics_loading": "📝 Ищу текст песни...",
        "lyrics_not_found": "Текст для этого трека не найден 😅",
        "similar_loading": "🎧 Подбираю похожие треки...",
        "similar_header": "🎧 Похожее на",
        "similar_not_found": "Пока не нашлось похожих треков 😅",
        "sim_dl_btn": "⬇️ Скачать",
        "sim_next_btn": "⏭ Далее",
        "sim_loading_dl": "⬇️ Скачиваю полную версию трека...",
        "sim_loading_preview": "🎧 Готовлю следующий отрывок...",
        "sim_end": "Это был последний похожий трек! 🎧",
        "translate_btn": "🌐 Перевести на русский",
        "translate_loading": "🌐 Перевожу текст...",
        "translate_failed": "Не удалось перевести 😅 Попробуй ещё раз!",
        "too_big": "Файл больше 50 МБ — ограничение Telegram для ботов 😅",
        "dl_failed": "Не удалось скачать по этой ссылке — возможно, профиль закрыт или сайт временно блокирует.",
        "video_no_song": "Видео готово! Песню распознать не вышло, но вот аудио 👇",
        "error": "Что-то пошло не так, попробуй ещё раз!",
    },
    "tr": {
        "button": "🇹🇷 Türkçe",
        "welcome": "Burada istediğin her şarkıyı bulabilirsin — bir kesit, link veya şarkının adını göndermen yeterli.",
        "processing": "⏳ Kontrol ediyorum, bir saniye...",
        "downloading": "⏳ Videoyu indirip şarkıyı buluyorum...",
        "searching": "🔎 Şarkıyı arıyorum...",
        "found_header": "🎵 Şarkı Bulundu",
        "not_found": "Şarkıyı tanıyamadım 😅 Daha net bir kesit veya adını gönder!",
        "lyrics_btn": "📝 Şarkı Sözleri",
        "similar_btn": "🎧 Benzer Müzikler",
        "lyrics_loading": "📝 Şarkı sözlerini arıyorum...",
        "lyrics_not_found": "Bu şarkının sözleri bulunamadı 😅",
        "similar_loading": "🎧 Benzer şarkılar aranıyor...",
        "similar_header": "🎧 Şuna benzer:",
        "similar_not_found": "Şu an benzer şarkı bulunamadı 😅",
        "sim_dl_btn": "⬇️ İndir",
        "sim_next_btn": "⏭ Sonraki",
        "sim_loading_dl": "⬇️ Tam sürüm indiriliyor...",
        "sim_loading_preview": "🎧 Sıradaki önizleme hazırlanıyor...",
        "sim_end": "Benzer şarkı listesinin sonuna geldin! 🎧",
        "translate_btn": "🌐 Türkçeye çevir",
        "translate_loading": "🌐 Sözler çevriliyor...",
        "translate_failed": "Şu an çeviremedim 😅 Tekrar dene!",
        "too_big": "Dosya 50 MB'tan büyük, Telegram bot sınırını aşıyor 😅",
        "dl_failed": "Bu link indirilemedi — hesap gizli olabilir veya geçici engel olabilir.",
        "video_no_song": "Videoyu gönderdim! Şarkı adı bulunamadı, işte sesi 👇",
        "error": "Küçük bir sorun oldu, tekrar dener misin?",
    },
    "ar": {
        "button": "🇸🇦 العربية",
        "welcome": "هنا تقدر تلاقي أي أغنية تبغاها — فقط أرسل مقطعاً أو رابطاً أو اسمها.",
        "processing": "⏳ جاري الفحص، لحظة...",
        "downloading": "⏳ جاري تحميل الفيديو والتعرف على الأغنية...",
        "searching": "🔎 جاري البحث عن الأغنية...",
        "found_header": "🎵 تم العثور على الأغنية",
        "not_found": "ما قدرت أتعرف على الأغنية 😅 جرب مقطع أوضح أو أرسل اسمها!",
        "lyrics_btn": "📝 كلمات الأغنية",
        "similar_btn": "🎧 أغاني مشابهة",
        "lyrics_loading": "⏳ جاري جلب كلمات الأغنية...",
        "lyrics_not_found": "ما لقيت كلمات لهذه الأغنية 😅",
        "similar_loading": "🎧 جاري البحث عن أغاني مشابهة...",
        "similar_header": "🎧 أغنية مشابهة لـ",
        "similar_not_found": "ما لقيت أغاني مشابهة حالياً 😅",
        "sim_dl_btn": "⬇️ تحميل",
        "sim_next_btn": "⏭ التالي",
        "sim_loading_dl": "⬇️ جاري تحميل الأغنية الكاملة...",
        "sim_loading_preview": "🎧 جاري تجهيز المقطع التالي...",
        "sim_end": "وصلت لنهاية قائمة الأغاني المشابهة! 🎧",
        "translate_btn": "🌐 ترجمة للعربية",
        "translate_loading": "🌐 جاري ترجمة الكلمات...",
        "translate_failed": "ما قدرت أترجم حالياً 😅 جرب مرة ثانية!",
        "too_big": "حجم الملف أكبر من 50 ميجابايت (حد تلجرام للبوتات) 😅",
        "dl_failed": "ما قدرت أحمل هذا الرابط — ممكن الحساب خاص أو محظور مؤقتاً.",
        "video_no_song": "أرسلت لك الفيديو! ما تعرفت على الأغنية لكن هذا الصوت 👇",
        "error": "صار خطأ بسيط، جرب ترسلها مرة ثانية!",
    },
    "de": {
        "button": "🇩🇪 Deutsch",
        "welcome": "Hier findest du jeden Song, den du suchst — schick einfach einen Clip, einen Link oder den Namen.",
        "processing": "⏳ Ich schau kurz nach...",
        "downloading": "⏳ Lade das Video herunter und erkenne den Song...",
        "searching": "🔎 Suche den Song...",
        "found_header": "🎵 Song gefunden",
        "not_found": "Konnte den Song nicht erkennen 😅 Schick einen klareren Clip oder den Namen!",
        "lyrics_btn": "📝 Songtext",
        "similar_btn": "🎧 Ähnliche Musik",
        "lyrics_loading": "📝 Suche den Songtext...",
        "lyrics_not_found": "Kein Songtext für diesen Track gefunden 😅",
        "similar_loading": "🎧 Suche ähnliche Songs...",
        "similar_header": "🎧 Ähnlich wie",
        "similar_not_found": "Momentan keine ähnlichen Songs gefunden 😅",
        "sim_dl_btn": "⬇️ Herunterladen",
        "sim_next_btn": "⏭ Weiter",
        "sim_loading_dl": "⬇️ Lade den kompletten Song herunter...",
        "sim_loading_preview": "🎧 Bereite die nächste Hörprobe vor...",
        "sim_end": "Ende der ähnlichen Songs erreicht! 🎧",
        "translate_btn": "🌐 Auf Deutsch übersetzen",
        "translate_loading": "🌐 Übersetze den Songtext...",
        "translate_failed": "Übersetzung hat gerade nicht geklappt 😅",
        "too_big": "Die Datei ist größer als 50 MB (Telegram-Limit) 😅",
        "dl_failed": "Konnte diesen Link nicht laden — evtl. privat oder vorübergehend blockiert.",
        "video_no_song": "Video geschickt! Song nicht erkannt, hier ist das Audio 👇",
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


def song_buttons(track_id: str, user_id: int | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t(user_id, "lyrics_btn"), callback_data=f"lyr:{track_id}"),
                InlineKeyboardButton(t(user_id, "similar_btn"), callback_data=f"sim:{track_id}"),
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


async def extract_audio_clip(media_path: str, out_dir: str, duration: int = 18) -> str | None:
    """Extract a clean audio clip for Shazam fingerprinting."""
    clip_path = os.path.join(out_dir, "shazam_clip.mp3")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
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
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if os.path.exists(clip_path) and os.path.getsize(clip_path) > 1000:
        return clip_path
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
    target_msg, user_id: int | None, sid: str, idx: int
) -> None:
    """Send ONE similar track as a voice preview with Download & Next buttons."""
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
    status = await target_msg.reply_text(t(user_id, "sim_loading_preview"))
    markup = similar_preview_buttons(sid, idx, total, user_id)

    caption_lines = [
        f"<b>{t(user_id, 'similar_header')} {session['base_title']}</b> ({idx + 1}/{total})",
        f"🎶 <b>{track['title']}</b>",
    ]
    if track.get("artist"):
        caption_lines.append(f"👤 {track['artist']}")
    caption = "\n".join(caption_lines)

    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            voice_path = await build_voice_preview(track, tmpdir, duration=20)
            if voice_path and os.path.exists(voice_path):
                with open(voice_path, "rb") as f:
                    sent = await target_msg.reply_voice(
                        voice=f,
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
                    {
                        "type": "similar_preview",
                        "title": track["title"],
                        "artist": track.get("artist", ""),
                    },
                )
            await status.delete()
        except Exception as exc:
            logger.exception("Failed sending similar preview: %s", exc)
            await status.edit_text(t(user_id, "error"))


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
    await update.message.reply_text(
        f"🎧 <b>{BOT_DISPLAY_NAME}</b>\n\n"
        "زبان خود را انتخاب کنید / Choose your language / Выберите язык:",
        parse_mode=ParseMode.HTML,
        reply_markup=language_markup(),
    )


async def cmd_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    data = query.data
    user_id = query.from_user.id if query.from_user else None

    if data.startswith("lang:"):
        code = data.split(":", 1)[1]
        if code in LANGUAGES and user_id:
            USER_LANG[user_id] = code
        await query.edit_message_text(
            f"🎧 <b>{BOT_DISPLAY_NAME}</b>\n\n{t(user_id, 'welcome')}",
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("lyr:"):
        tid = data.split(":", 1)[1]
        track = TRACK_CACHE.get(tid)
        if not track:
            await query.message.reply_text(t(user_id, "lyrics_not_found"))
            return
        status = await query.message.reply_text(t(user_id, "lyrics_loading"))
        lyrics = LYRICS_CACHE.get(tid)
        if not lyrics:
            lyrics = await fetch_lyrics(track["title"], track.get("artist", ""), get_lang(user_id))
            if lyrics:
                if len(LYRICS_CACHE) > MAX_CACHE_ITEMS:
                    LYRICS_CACHE.pop(next(iter(LYRICS_CACHE)), None)
                LYRICS_CACHE[tid] = lyrics
        if not lyrics:
            await status.edit_text(t(user_id, "lyrics_not_found"))
            return
        header = f"📝 <b>{track['title']}</b>"
        if track.get("artist"):
            header += f" — {track['artist']}"
        full_text = f"{header}\n\n{lyrics}"
        chunks = [full_text[i : i + 3900] for i in range(0, len(full_text), 3900)]
        tr_markup = lyrics_translate_button(tid, user_id)
        if len(chunks) == 1:
            await status.edit_text(
                chunks[0], parse_mode=ParseMode.HTML, reply_markup=tr_markup
            )
        else:
            await status.edit_text(chunks[0], parse_mode=ParseMode.HTML)
            for chunk in chunks[1:-1]:
                await query.message.reply_text(chunk)
            await query.message.reply_text(chunks[-1], reply_markup=tr_markup)
        return

    if data.startswith("tr:"):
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
        status = await query.message.reply_text(t(user_id, "translate_loading"))
        translated = await translate_lyrics(lyrics, get_lang(user_id))
        if not translated:
            await status.edit_text(t(user_id, "translate_failed"))
            return
        title_str = track["title"] if track else ""
        header = f"🌐 <b>{title_str}</b>" if title_str else "🌐"
        full_text = f"{header}\n\n{translated}"
        chunks = [full_text[i : i + 3900] for i in range(0, len(full_text), 3900)]
        await status.edit_text(chunks[0], parse_mode=ParseMode.HTML)
        for chunk in chunks[1:]:
            await query.message.reply_text(chunk)
        return

    if data.startswith("sim:"):
        tid = data.split(":", 1)[1]
        track = TRACK_CACHE.get(tid)
        if not track:
            await query.message.reply_text(t(user_id, "similar_not_found"))
            return
        status = await query.message.reply_text(t(user_id, "similar_loading"))
        tracks = await fetch_similar_tracks(
            track["title"],
            track.get("artist", ""),
            track.get("shazam_key", ""),
            get_lang(user_id),
        )
        if not tracks:
            await status.edit_text(t(user_id, "similar_not_found"))
            return
        sid = cache_sim_session(track["title"], tracks)
        await status.delete()
        await send_similar_preview(query.message, user_id, sid, 0)
        return

    if data.startswith("smn:"):
        parts = data.split(":")
        if len(parts) != 3:
            return
        sid, idx_str = parts[1], parts[2]
        await send_similar_preview(query.message, user_id, sid, int(idx_str))
        return

    if data.startswith("smd:"):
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
        status = await query.message.reply_text(t(user_id, "sim_loading_dl"))
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                loop = asyncio.get_running_loop()
                q_str = f"{track.get('artist', '')} {track['title']}".strip()
                dl_song = await loop.run_in_executor(
                    None, download_audio_by_query_sync, q_str, tmpdir
                )
                audio_path = (
                    dl_song["path"]
                    if (dl_song and os.path.exists(dl_song["path"]))
                    else None
                )
                await send_song_package(query.message, user_id, track, audio_path)
                await status.delete()
            except Exception as exc:
                logger.exception("Similar song full download failed: %s", exc)
                await status.edit_text(t(user_id, "dl_failed"))
        return


async def handle_media_link(update: Update, url: str) -> None:
    msg = update.message
    if not msg:
        return
    user_id = update.effective_user.id if update.effective_user else None

    status = await msg.reply_text(t(user_id, "downloading"))
    audio_only = bool(AUDIO_ONLY_DOMAIN_REGEX.search(url))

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
                await status.edit_text(t(user_id, "too_big"))
                return

            # Identify song from audio clip via ShazamIO
            track = None
            clip_path = await extract_audio_clip(media_path, tmpdir)
            if clip_path:
                track = await identify_song_full(clip_path)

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

            # 2) Send the identified song audio + Lyrics/Similar buttons + Powered by @txpuw
            if track:
                full_audio_path = media_path if audio_only else None
                if not full_audio_path:
                    query_str = f"{track.get('artist', '')} {track['title']}".strip()
                    dl_song = await loop.run_in_executor(
                        None, download_audio_by_query_sync, query_str, tmpdir
                    )
                    if dl_song and os.path.exists(dl_song["path"]):
                        full_audio_path = dl_song["path"]
                    else:
                        full_audio_path = await extract_full_mp3(media_path, tmpdir)
                await send_song_package(msg, user_id, track, full_audio_path)
            else:
                if audio_only:
                    fallback_track = {
                        "title": info["title"][:64],
                        "artist": info["uploader"][:64],
                        "shazam_key": "",
                        "album": "",
                    }
                    await send_song_package(msg, user_id, fallback_track, media_path)
                else:
                    # Still send extracted clip audio with buttons if user wants to ask about it
                    clip_mp3 = await extract_full_mp3(media_path, tmpdir)
                    if clip_mp3 and os.path.exists(clip_mp3):
                        with open(clip_mp3, "rb") as f:
                            await msg.reply_audio(
                                audio=f,
                                title=(info["title"] or "Audio")[:64],
                                performer=BOT_DISPLAY_NAME,
                                caption=t(user_id, "video_no_song"),
                            )
                        await send_powered_by(msg)

            await status.delete()
        except Exception as exc:
            logger.exception("Media download failed for %s: %s", url, exc)
            await status.edit_text(t(user_id, "dl_failed"))


async def handle_uploaded_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Identify a song from a voice note, audio file, or video sent directly."""
    msg = update.message
    if not msg:
        return
    user_id = update.effective_user.id if update.effective_user else None

    tg_obj = msg.audio or msg.voice or msg.video or msg.video_note
    if not tg_obj:
        return

    status = await msg.reply_text(t(user_id, "searching"))
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            tg_file = await context.bot.get_file(tg_obj.file_id)
            raw_path = os.path.join(tmpdir, "incoming_media")
            await tg_file.download_to_drive(raw_path)

            clip_path = await extract_audio_clip(raw_path, tmpdir)
            if not clip_path:
                await status.edit_text(t(user_id, "not_found"))
                return

            track = await identify_song_full(clip_path)
            if not track:
                await status.edit_text(t(user_id, "not_found"))
                return

            loop = asyncio.get_running_loop()
            query_str = f"{track.get('artist', '')} {track['title']}".strip()
            dl_song = await loop.run_in_executor(
                None, download_audio_by_query_sync, query_str, tmpdir
            )
            audio_path = dl_song["path"] if (dl_song and os.path.exists(dl_song["path"])) else clip_path
            await send_song_package(msg, user_id, track, audio_path)
            await status.delete()
        except Exception as exc:
            logger.exception("Uploaded media recognition failed: %s", exc)
            await status.edit_text(t(user_id, "error"))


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
        await handle_media_link(update, media_urls[0])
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
            # Download replied media & run Shazam
            tg_obj = rep.audio or rep.voice or rep.video
            status = await msg.reply_text(t(user_id, "searching"))
            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    tg_file = await context.bot.get_file(tg_obj.file_id)
                    raw_path = os.path.join(tmpdir, "replied_media")
                    await tg_file.download_to_drive(raw_path)
                    clip_path = await extract_audio_clip(raw_path, tmpdir)
                    track = await identify_song_full(clip_path) if clip_path else None
                    if track:
                        loop = asyncio.get_running_loop()
                        dl_song = await loop.run_in_executor(
                            None,
                            download_audio_by_query_sync,
                            f"{track.get('artist', '')} {track['title']}".strip(),
                            tmpdir,
                        )
                        audio_path = dl_song["path"] if (dl_song and os.path.exists(dl_song["path"])) else clip_path
                        await send_song_package(msg, user_id, track, audio_path)
                        await status.delete()
                        return
                except Exception as exc:
                    logger.warning("Replied media recognition failed: %s", exc)
            await status.edit_text(t(user_id, "not_found"))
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
