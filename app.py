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
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from aiohttp import web
from shazamio import Shazam
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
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

# Apply Telegram Bot API 9.4 "primary" (blue) style to every inline glass button
_OrigInlineKeyboardButton = InlineKeyboardButton


def InlineKeyboardButton(*args, **kwargs):
    if "style" not in kwargs and "api_kwargs" not in kwargs:
        kwargs["api_kwargs"] = {"style": "primary"}
    return _OrigInlineKeyboardButton(*args, **kwargs)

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
OWNER_ID = int(os.environ.get("OWNER_ID", "6139621283"))
BOT_DISPLAY_NAME = "TyLer mUsiC"
BOT_USERNAME = os.environ.get("BOT_USERNAME", "faraz_media_bot").strip().lstrip("@")
BOT_TAG_HTML = f'<a href="https://t.me/{BOT_USERNAME}">{BOT_DISPLAY_NAME}</a>'
POWERED_BY_TEXT = "Powered by @txpuw"
STATE_FILE = os.environ.get("STATE_FILE", "/tmp/tyler_music_state.json")
STATE_SYNC_URL = os.environ.get("STATE_SYNC_URL", "").strip()
STATE_SYNC_KEY = os.environ.get("STATE_SYNC_KEY", "").strip()
_SYNC_LOCK = threading.Lock()
_SYNC_TIMER: threading.Timer | None = None
BOT_START_TIME = time.time()

# Instagram DM ↔ Telegram linking (persisted in Cloudflare KV)
IG_PAGE_USERNAME = os.environ.get("IG_PAGE_USERNAME", "mytyler_music").strip().lstrip("@")
IG_BUSINESS_ID = os.environ.get("IG_BUSINESS_ID", "17841440410147902").strip()
IG_PAGE_ID = os.environ.get("IG_PAGE_ID", "1555195791010835").strip()
IG_UNIFIED_TOKEN = os.environ.get("IG_UNIFIED_TOKEN", "").strip()
IG_PAGE_ACCESS_TOKEN = os.environ.get("IG_PAGE_ACCESS_TOKEN", "").strip()
IG_VERIFY_TOKEN = os.environ.get("IG_VERIFY_TOKEN", "tyler_ig_verify").strip()
IG_APP_SECRET = os.environ.get("IG_APP_SECRET", "").strip()
IG_LINKS: dict[str, int] = {}  # ig_sender_id -> tg_user_id
IG_LINK_CODES: dict[str, dict] = {}  # 6-digit code -> {"tg_id": int, "ts": int}
IG_CODE_TTL_SECONDS = 900  # 15 minutes
IG_CODE_REGEX = re.compile(r"\b(\d{6})\b")
_TG_BOT_APP = None  # set in main() so /ig-webhook can send directly to Telegram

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
WAKE_WORD_REGEX = re.compile(
    r"(?:^|[\s,:،؛!.\-])(?:تایلر+|تایار+|tyler+|@tylermusicbot)(?:$|[\s,:،؛!.\-\u200c]+)(.*)$",
    re.IGNORECASE | re.DOTALL,
)
SUGGEST_INTENT_REGEX = re.compile(
    r"(پیشنهاد|معرفی|یه\s*آهنگ\s*خوب|یه\s*اهنگ\s*خوب|suggest|recommend)",
    re.IGNORECASE,
)
WAKE_FILLER_REGEX = re.compile(
    r"(?:آهنگ|اهنگ|موزیک|موزيك|ترک|song|track|music|رو|را|برام|واسم|لطفا|لطفاً|بفرست|بده|پیدا\s*کن|پخش\s*کن|دانلود\s*کن|بذار|بیار|یه|یک|send|play|find|download)",
    re.IGNORECASE,
)

# State (persisted best-effort to STATE_FILE JSON + optional remote Cloudflare KV)
USER_LANG: dict[int, str] = {}
USERS_DB: dict[int, dict] = {}
USER_HISTORY: dict[int, list[dict]] = {}  # user_id -> recent tracks (max 30)
REC_SESSIONS: dict[int, list[dict]] = {}  # user_id -> latest recommended tracks
SEARCH_SESSIONS: dict[str, list[dict]] = {}  # sid -> search result track dicts
GROUP_SONG_LINKS: dict[str, dict] = {}  # key -> track dict (deep-linked from group videos, persisted in KV)
FILE_ID_CACHE: dict[str, str] = {}  # _track_key(track) -> Telegram audio file_id (instant 0.2s resend!)
PENDING_START_SONG: dict[int, str] = {}  # user_id -> song key waiting for force-join verification
CHAT_GREETINGS_REGEX = re.compile(
    r"^\s*(?:سلام|سل|درود|خوبی|چطوری|چخبرا|چخبر|مرسی|ممنون|دمت\s*گرم|اوکی|باشه|حله|آره|اره|نه|چشم|خدافظ|بای|hi|hello|hey|yo|ok|okay|thanks|thank\s*you|bye|привет|как\s*дела|merhaba|selam|مرحبا|hallo)\s*[!?.،؛]*\s*$",
    re.IGNORECASE,
)
BOT_CONFIG: dict = {
    "footer": POWERED_BY_TEXT,
    "ai_chat": True,
    "maintenance": False,
    "force_join_enabled": False,
    "force_join_channel": "@zurxpuw",
    "force_join_bot": "@tomcat_vpn_bot",
}
ADMIN_STATE: dict[int, str] = {}  # owner_id -> "broadcast" | "set_footer" | "set_fj"
TRACK_CACHE: dict[str, dict] = {}
LYRICS_CACHE: dict[str, str] = {}
SIM_SESSIONS: dict[str, dict] = {}
MSG_META: dict[tuple[int, int], dict] = {}  # (chat_id, message_id) -> metadata
TEMP_MSGS: dict[int, list[int]] = {}  # chat_id -> extra message_ids to auto-delete on next message
LIKED_TRACKS: dict[int, list[dict]] = {}  # user_id -> list of liked track dicts
MAX_CACHE_ITEMS = 600


def track_temp_msg(sent_msg) -> None:
    """Remember an extra/utility bot message so it gets deleted on the next user message."""
    if not sent_msg:
        return
    lst = TEMP_MSGS.setdefault(sent_msg.chat_id, [])
    if sent_msg.message_id not in lst:
        lst.append(sent_msg.message_id)
    if len(lst) > 30:
        del lst[:-30]


async def cleanup_temp_msgs(bot, chat_id: int) -> None:
    """Silently delete previous extra/utility messages in this chat (keeps songs & videos)."""
    ids = TEMP_MSGS.pop(chat_id, [])
    for mid in ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            pass


def _apply_state_dict(data: dict) -> None:
    if not isinstance(data, dict):
        return
    for k, v in data.get("user_lang", {}).items():
        USER_LANG[int(k)] = v
    for k, v in data.get("users_db", {}).items():
        USERS_DB[int(k)] = v
    for k, v in data.get("user_history", {}).items():
        USER_HISTORY[int(k)] = v[:30]
    for k, v in data.get("liked_tracks", {}).items():
        LIKED_TRACKS[int(k)] = v[:50]
    if isinstance(data.get("group_song_links"), dict):
        for k, v in list(data["group_song_links"].items())[-500:]:
            if isinstance(v, dict) and v.get("title"):
                GROUP_SONG_LINKS[str(k)] = v
    if isinstance(data.get("file_id_cache"), dict):
        for k, v in list(data["file_id_cache"].items())[-500:]:
            if isinstance(v, str) and v:
                FILE_ID_CACHE[str(k)] = v
    if isinstance(data.get("ig_links"), dict):
        for ig_id, tg_id in data["ig_links"].items():
            try:
                if ig_id and tg_id:
                    IG_LINKS[str(ig_id)] = int(tg_id)
            except Exception:
                pass
    if isinstance(data.get("config"), dict):
        BOT_CONFIG.update(data["config"])


def _push_remote_state() -> None:
    if not (STATE_SYNC_URL and STATE_SYNC_KEY):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
        with httpx.Client(timeout=10.0) as client:
            r = client.put(
                STATE_SYNC_URL,
                content=raw.encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-State-Key": STATE_SYNC_KEY,
                },
            )
            if r.status_code != 200:
                logger.warning("Remote state sync PUT HTTP %s", r.status_code)
    except Exception as exc:
        logger.warning("Remote state sync PUT failed: %s", exc)


def _schedule_remote_sync() -> None:
    global _SYNC_TIMER
    if not (STATE_SYNC_URL and STATE_SYNC_KEY):
        return
    with _SYNC_LOCK:
        if _SYNC_TIMER is not None:
            _SYNC_TIMER.cancel()
        _SYNC_TIMER = threading.Timer(1.5, _push_remote_state)
        _SYNC_TIMER.daemon = True
        _SYNC_TIMER.start()


def load_state() -> None:
    loaded_remote = False
    if STATE_SYNC_URL and STATE_SYNC_KEY:
        try:
            with httpx.Client(timeout=10.0) as client:
                r = client.get(
                    STATE_SYNC_URL,
                    headers={"X-State-Key": STATE_SYNC_KEY},
                )
            if r.status_code == 200 and r.text.strip():
                data = r.json()
                _apply_state_dict(data)
                loaded_remote = True
                logger.info("Loaded state from remote KV: %d users", len(USERS_DB))
            else:
                logger.warning("Remote state GET HTTP %s", r.status_code)
        except Exception as exc:
            logger.warning("Failed to load remote state: %s", exc)

    if not loaded_remote:
        try:
            if not os.path.exists(STATE_FILE):
                return
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            _apply_state_dict(data)
            logger.info("Loaded state from local file: %d users", len(USERS_DB))
        except Exception as exc:
            logger.warning("Failed to load state: %s", exc)


def save_state() -> None:
    try:
        payload = {
            "user_lang": {str(k): v for k, v in USER_LANG.items()},
            "users_db": {str(k): v for k, v in USERS_DB.items()},
            "user_history": {str(k): v[:30] for k, v in USER_HISTORY.items()},
            "liked_tracks": {str(k): v[:50] for k, v in LIKED_TRACKS.items()},
            "group_song_links": dict(list(GROUP_SONG_LINKS.items())[-500:]),
            "file_id_cache": dict(list(FILE_ID_CACHE.items())[-500:]),
            "ig_links": dict(list(IG_LINKS.items())[-2000:]),
            "config": BOT_CONFIG,
        }
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
        _schedule_remote_sync()
    except Exception as exc:
        logger.warning("Failed to save state: %s", exc)


def track_user(update: Update, inc_request: bool = False) -> None:
    u = update.effective_user
    if not u:
        return
    now = int(time.time())
    rec = USERS_DB.get(u.id)
    if not rec:
        rec = {
            "id": u.id,
            "name": (u.full_name or u.first_name or "User").strip(),
            "username": u.username or "",
            "lang": USER_LANG.get(u.id, "fa"),
            "first_seen": now,
            "last_seen": now,
            "requests": 0,
        }
        USERS_DB[u.id] = rec
    else:
        rec["name"] = (u.full_name or u.first_name or rec["name"]).strip()
        rec["username"] = u.username or rec.get("username", "")
        rec["lang"] = USER_LANG.get(u.id, rec.get("lang", "fa"))
        rec["last_seen"] = now
    if inc_request:
        rec["requests"] = int(rec.get("requests", 0)) + 1
    save_state()


def record_history(user_id: int | None, track: dict) -> None:
    if not user_id or not track.get("title"):
        return
    hist = USER_HISTORY.setdefault(user_id, [])
    tk = (track.get("title", "").lower().strip(), track.get("artist", "").lower().strip())
    hist[:] = [
        x for x in hist
        if (x.get("title", "").lower().strip(), x.get("artist", "").lower().strip()) != tk
    ]
    hist.insert(0, {"title": track.get("title", ""), "artist": track.get("artist", "")})
    if len(hist) > 30:
        del hist[30:]
    save_state()


@asynccontextmanager
async def hourglass(target_msg):
    """Send a single ⏳ sticker-like message while working and delete it when done."""
    status_msg = None
    try:
        if target_msg:
            status_msg = await target_msg.reply_text("⏳")
    except Exception:
        status_msg = None
    try:
        yield
    finally:
        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass

# Supported languages
LANGUAGES = {
    "fa": {
        "button": "🇮🇷 فارسی",
        "welcome": "اینجا میتونی اهنگی رو که میخوای پیدا کنی فقط کافیه یه تیکشو یا اسمشو بفرستی.",
        "found_header": "🎵 آهنگ پیدا شد",
        "not_found": "نتونستم آهنگ رو پیدا کنم. بعداً دوباره تلاش کن.",
        "lyrics_btn": "📝 متن آهنگ",
        "similar_btn": "🎧 آهنگ‌های مشابه",
        "lyrics_not_found": "نتونستم متن این آهنگ رو پیدا کنم. بعداً دوباره تلاش کن.",
        "similar_not_found": "نتونستم آهنگ مشابهی پیدا کنم. بعداً دوباره تلاش کن.",
        "sim_dl_btn": "⬇️ دانلود",
        "sim_next_btn": "⏭ بعدی",
        "sim_end": "به آخر لیست رسیدی 🎧",
        "translate_btn": "🌐 ترجمه به فارسی",
        "orig_btn": "📄 متن اصلی",
        "translate_failed": "نتونستم ترجمه‌اش کنم. بعداً دوباره تلاش کن.",
        "liked_empty": "هنوز آهنگی لایک نکردی. زیر هر آهنگ روی قلب بزن.",
        "liked_header": "❤️ آهنگ‌های من",
        "liked_added": "به آهنگ‌های من اضافه شد ❤️",
        "liked_removed": "از آهنگ‌های من حذف شد 🤍",
        "too_big": "حجم فایل بیشتر از ۵۰ مگه و تلگرام اجازه ارسال نمیده.",
        "dl_failed": "نتونستم این لینک رو دانلود کنم. بعداً دوباره تلاش کن.",
        "video_no_song": "آهنگی توی این ویدیو پیدا نشد.",
        "song_dl_failed": "نتونستم فایل کامل این آهنگ رو پیدا کنم. بعداً دوباره تلاش کن.",
        "error": "نتونستم انجامش بدم. بعداً دوباره تلاش کن.",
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


def main_reply_keyboard(user_id: int | None) -> ReplyKeyboardMarkup:
    lang = get_lang(user_id)
    rec_label = {
        "fa": "☕ پیشنهاد برای تو",
        "en": "☕ For You",
        "ru": "☕ Для тебя",
        "tr": "☕ Senin İçin",
        "ar": "☕ لك",
        "de": "☕ Für dich",
    }.get(lang, "☕ For You")
    liked_label = {
        "fa": "آهنگ‌های من",
        "en": "My Songs",
        "ru": "Мои треки",
        "tr": "Şarkılarım",
        "ar": "أغانيّ",
        "de": "Meine Songs",
    }.get(lang, "My Songs")
    ig_label = {
        "fa": "اتصال اینستاگرام",
        "en": "Instagram",
        "ru": "Instagram",
        "tr": "Instagram",
        "ar": "إنستغرام",
        "de": "Instagram",
    }.get(lang, "Instagram")
    row1 = [KeyboardButton(rec_label), KeyboardButton(liked_label)]
    row2 = [KeyboardButton(ig_label)]
    if user_id == OWNER_ID:
        row2.append(KeyboardButton("ادمین"))
    return ReplyKeyboardMarkup(
        [row1, row2],
        resize_keyboard=True,
        is_persistent=True,
    )


FORYOU_BUTTON_TEXTS = {
    "☕ پیشنهاد برای تو",
    "☕ For You",
    "☕ Для тебя",
    "☕ Senin İçin",
    "☕ لك",
    "☕ Für dich",
    "پیشنهاد برای تو",
    "For You",
    "Для тебя",
    "Senin İçin",
    "لك",
    "Für dich",
    "🎯",
    "🎯 پیشنهاد برای تو",
    "🎯 For You",
    "🎯 Для тебя",
    "🎯 Senin İçin",
    "🎯 لك",
    "🎯 Für dich",
}
LIKED_BUTTON_TEXTS = {
    "آهنگ‌های من",
    "My Songs",
    "Мои треки",
    "Şarkılarım",
    "أغانيّ",
    "Meine Songs",
    "❤️",
    "❤️ آهنگ‌های من",
    "❤️ My Songs",
    "❤️ Мои треки",
    "❤️ Şarkılarım",
    "❤️ أغانيّ",
    "❤️ Meine Songs",
}
ADMIN_BUTTON_TEXTS = {
    "ادمین",
    "پنل ادمین",
    "🛠",
}
IG_BUTTON_TEXTS = {
    "اتصال اینستاگرام",
    "اینستاگرام",
    "Instagram",
    "إنستغرام",
    "📸 اتصال اینستاگرام",
}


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
            ],
            [
                InlineKeyboardButton(heart, callback_data=f"lik:{track_id}"),
            ],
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
    footer = (BOT_CONFIG.get("footer") or "").strip()
    if not footer:
        return
    try:
        sent = await msg.reply_text(footer)
        track_temp_msg(sent)
    except Exception as exc:
        logger.warning("Failed sending footer message: %s", exc)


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


UNWANTED_TITLE_WORDS = (
    "sped up",
    "slowed",
    "reverb",
    "nightcore",
    "karaoke",
    "instrumental",
    "8d audio",
    "bass boosted",
    "snippet",
    "preview",
    "loop",
    "tiktok version",
    "edit audio",
)


def _score_candidate(info: dict, query: str, min_dur: int = 90) -> int | None:
    """Return quality score for a full original song candidate, or None to reject."""
    dur = float(info.get("duration") or 0)
    if dur < min_dur or dur > 600:
        return None
    title = (info.get("title") or "").lower()
    q_low = query.lower()

    # Reject unwanted variants unless explicitly requested in the query
    for bad in UNWANTED_TITLE_WORDS:
        if bad in title and bad not in q_low:
            return None
    if ("cover" in title and "cover" not in q_low) or ("remix" in title and "remix" not in q_low):
        return None

    score = 0
    # Prefer normal song length (2:00 - 5:00)
    if 120 <= dur <= 320:
        score += 30
    elif 90 <= dur <= 420:
        score += 15

    # Reward query word overlap
    q_tokens = [w for w in re.split(r"\W+", q_low) if len(w) >= 2]
    matched = sum(1 for w in q_tokens if w in title)
    score += matched * 15

    # Reward official/original hints
    if "official" in title or "original" in title or "audio" in title:
        score += 8
    return score


def _try_ytdlp_search(
    search_expr: str,
    out_dir: str,
    query: str,
    min_dur: int = 90,
    extra_opts: dict | None = None,
) -> dict | None:
    search_opts = {
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "ignoreerrors": True,
        "extract_flat": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        },
    }
    dl_opts = {
        "outtmpl": os.path.join(out_dir, "song_%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "ignoreerrors": False,
        "format": "bestaudio/best",
        "max_filesize": MAX_FILE_BYTES,
        "socket_timeout": 20,
        "retries": 2,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        },
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ],
    }
    if extra_opts:
        search_opts.update(extra_opts)
        dl_opts.update(extra_opts)

    try:
        with yt_dlp.YoutubeDL(search_opts) as sydl:
            result = sydl.extract_info(search_expr, download=False)
        entries = [e for e in ((result or {}).get("entries") or []) if isinstance(e, dict)]
        if not entries and isinstance(result, dict):
            entries = [result]

        # Score & rank flat entries first (NEVER crashes on a single DRM track!)
        scored = []
        for info in entries:
            title = (info.get("title") or "").strip()
            url = info.get("url") or info.get("webpage_url")
            if not url or not title:
                continue
            # If duration is missing in flat metadata, allow it to be checked on download
            dur = float(info.get("duration") or 0)
            if dur > 0 and (dur < min_dur or dur > 600):
                continue
            low = title.lower()
            q_low = query.lower()
            if any(bad in low and bad not in q_low for bad in UNWANTED_TITLE_WORDS):
                continue
            if ("cover" in low and "cover" not in q_low) or ("remix" in low and "remix" not in q_low):
                continue
            score = 0
            if 120 <= dur <= 320:
                score += 30
            elif 90 <= dur <= 420:
                score += 15
            q_tokens = [w for w in re.split(r"\W+", q_low) if len(w) >= 2]
            score += sum(1 for w in q_tokens if w in low) * 15
            if "official" in low or "original" in low or "audio" in low:
                score += 8
            scored.append((score, info, url))
        scored.sort(key=lambda x: x[0], reverse=True)

        with yt_dlp.YoutubeDL(dl_opts) as dydl:
            for _score, info, webpage in scored[:8]:
                try:
                    dl_info = dydl.extract_info(webpage, download=True)
                    if not dl_info:
                        continue
                    filepath = str(Path(dydl.prepare_filename(dl_info)).with_suffix(".mp3"))
                    if not os.path.exists(filepath):
                        continue
                    fsize = os.path.getsize(filepath)
                    actual_dur = float(dl_info.get("duration") or info.get("duration") or 0)
                    # Reject SoundCloud Go+ 30s previews (~464-720 KB) or short clips
                    if fsize < 950_000 or (0 < actual_dur < min_dur):
                        logger.info(
                            "Skipping short/preview (%d bytes, %.0fs): %s",
                            fsize,
                            actual_dur,
                            dl_info.get("title") or info.get("title"),
                        )
                        try:
                            os.remove(filepath)
                        except OSError:
                            pass
                        continue
                    return {
                        "path": filepath,
                        "title": dl_info.get("title") or query,
                        "uploader": dl_info.get("uploader") or "",
                        "duration": actual_dur,
                    }
                except Exception as item_exc:
                    logger.info(
                        "Skipping candidate (%s): %s",
                        info.get("title") or webpage,
                        str(item_exc)[:160],
                    )
                    continue
    except Exception as exc:
        logger.warning("Audio search failed for '%s': %s", search_expr, exc)
    return None


def download_audio_by_query_sync(query: str, out_dir: str) -> dict | None:
    """Resilient FULL-LENGTH original song downloader (skips 30s Go+ previews & edits)."""
    q = (query or "").strip()
    if not q:
        return None

    # 1) SoundCloud deep search (10 results) — skips Go+ 30s previews & remixes/sped-up!
    hit = _try_ytdlp_search(f"scsearch10:{q}", out_dir, query=q, min_dur=90)
    if hit:
        logger.info("Downloaded FULL track from SoundCloud (%.0fs): %s", hit["duration"], q)
        return hit

    # 2) YouTube multi-client fallback (5 results)
    hit = _try_ytdlp_search(
        f"ytsearch5:{q} official audio",
        out_dir,
        query=q,
        min_dur=90,
        extra_opts={
            "extractor_args": {
                "youtube": {"player_client": ["android", "ios", "mweb", "web"]}
            }
        },
    )
    if hit:
        logger.info("Downloaded FULL track from YouTube (%.0fs): %s", hit["duration"], q)
        return hit

    # 3) Slightly relaxed duration (60s+) still blocking 30s previews
    hit = _try_ytdlp_search(f"scsearch10:{q}", out_dir, query=q, min_dur=60)
    if hit:
        logger.info("Downloaded track (relaxed min_dur) from SoundCloud (%.0fs): %s", hit["duration"], q)
        return hit

    logger.warning("All FULL audio sources failed for query: %s", q)
    return None


async def download_track_audio(track: dict, tmpdir: str) -> str | None:
    tk = _track_key(track)
    cached_fid = FILE_ID_CACHE.get(tk)
    if cached_fid:
        logger.info("Instant file_id cache hit for: %s", tk)
        return f"tg_fid:{cached_fid}"
    loop = asyncio.get_running_loop()
    title = (track.get("title") or "").strip()
    artist = (track.get("artist") or "").strip()
    queries = []
    if artist and title:
        queries.append(f"{artist} {title}")
        queries.append(f"{title} {artist}")
    elif title:
        queries.append(title)
    for q in queries:
        dl = await loop.run_in_executor(None, download_audio_by_query_sync, q, tmpdir)
        if dl and os.path.exists(dl["path"]):
            return dl["path"]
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
    """Send song audio + sleek card with Lyrics & Similar buttons + footer."""
    title = track.get("title") or "Unknown"
    artist = track.get("artist") or ""
    tid = cache_track(track)
    record_history(user_id, track)
    markup = song_buttons(tid, user_id)

    caption_lines = [f"🎵 <b>{title}</b>"]
    if artist:
        caption_lines.append(f"🎤 {artist}")
    if track.get("album"):
        caption_lines.append(f"💿 {track['album']}")
    caption_lines.append("")
    caption_lines.append(f"🎧 {BOT_TAG_HTML}")
    caption = "\n".join(caption_lines)

    sent = None
    if audio_path and audio_path.startswith("tg_fid:"):
        fid = audio_path[7:]
        try:
            sent = await target_msg.reply_audio(
                audio=fid,
                title=title[:64],
                performer=artist[:64] or BOT_DISPLAY_NAME,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except Exception as exc:
            logger.warning("Cached file_id failed (%s), dropping cache entry", exc)
            FILE_ID_CACHE.pop(_track_key(track), None)
            save_state()
            sent = None
    elif audio_path and os.path.exists(audio_path) and os.path.getsize(audio_path) <= MAX_FILE_BYTES:
        with open(audio_path, "rb") as f:
            sent = await target_msg.reply_audio(
                audio=f,
                title=title[:64],
                performer=artist[:64] or BOT_DISPLAY_NAME,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        if sent and sent.audio and sent.audio.file_id:
            FILE_ID_CACHE[_track_key(track)] = sent.audio.file_id
            if len(FILE_ID_CACHE) > 500:
                oldest = next(iter(FILE_ID_CACHE))
                FILE_ID_CACHE.pop(oldest, None)
            save_state()
    else:
        logger.warning("Sending text-only song card (no audio file) for %s - %s", artist, title)
        sent = await target_msg.reply_text(
            f"{caption}\n\n<i>{t(user_id, 'song_dl_failed')}</i>",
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


async def get_personalized_recommendations(user_id: int) -> list[dict]:
    """Use Gemini to suggest 6 tracks tailored to the user's listening & liked history."""
    if not GEMINI_API_KEY:
        return []
    liked = LIKED_TRACKS.get(user_id, [])[:10]
    hist = USER_HISTORY.get(user_id, [])[:15]
    seed_lines = []
    seen = set()
    for tr in liked + hist:
        key = f"{tr.get('artist', '').strip()} - {tr.get('title', '').strip()}".strip(" -")
        if key and key.lower() not in seen:
            seen.add(key.lower())
            seed_lines.append(key)

    if seed_lines:
        prompt = (
            "Based on the user's recent listening & liked songs below, recommend 6 songs "
            "that strongly match their vibe, genre, language mix, and energy. "
            "Do NOT repeat the exact same songs. "
            "Return ONLY a JSON array of objects with keys \"artist\" and \"title\".\n\n"
            "User's taste:\n- " + "\n- ".join(seed_lines[:15])
        )
    else:
        prompt = (
            "The user is new. Recommend 6 diverse, catchy, popular songs "
            "(mix of international pop/hip-hop/chill and modern Persian hits). "
            "Return ONLY a JSON array of objects with keys \"artist\" and \"title\"."
        )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {
        "systemInstruction": {
            "parts": [{"text": "You are a music curator. Output valid JSON array ONLY."}]
        },
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.9, "maxOutputTokens": 600},
    }
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = "".join(p.get("text", "") for p in parts).strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        items = json.loads(raw)
        if not isinstance(items, list):
            return []
        result = []
        for x in items[:6]:
            if isinstance(x, dict) and x.get("title"):
                result.append(
                    {
                        "title": str(x.get("title")).strip(),
                        "artist": str(x.get("artist") or "").strip(),
                        "shazam_key": "",
                        "album": "",
                    }
                )
        return result
    except Exception as exc:
        logger.warning("Gemini recommendations failed: %s", exc)
        return []


def normalize_channel(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r"^https?://(?:t\.me|telegram\.me)/", "", s, flags=re.IGNORECASE)
    s = s.split("?", 1)[0].split("/", 1)[0].strip()
    if s and not s.startswith("@") and not s.startswith("-"):
        s = "@" + s
    return s


async def is_user_joined(bot, user_id: int | None, chat_type: str | None = None) -> bool:
    # Never spam force-join inside group chats — enforce strictly inside private bot DM!
    if chat_type in ("group", "supergroup"):
        return True
    if not user_id or user_id == OWNER_ID:
        return True
    if not BOT_CONFIG.get("force_join_enabled", False):
        return True
    ch = normalize_channel(BOT_CONFIG.get("force_join_channel", "@zurxpuw"))
    if not ch:
        return True
    try:
        member = await bot.get_chat_member(chat_id=ch, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception as exc:
        logger.warning("Force-join check failed for %s: %s (failing open)", ch, exc)
        return True


def force_join_markup() -> InlineKeyboardMarkup:
    ch = normalize_channel(BOT_CONFIG.get("force_join_channel", "@zurxpuw")).lstrip("@")
    fb = normalize_channel(BOT_CONFIG.get("force_join_bot", "@tomcat_vpn_bot")).lstrip("@")
    rows = []
    if ch:
        rows.append([InlineKeyboardButton(f"@{ch}", url=f"https://t.me/{ch}")])
    if fb:
        rows.append([InlineKeyboardButton(f"@{fb}", url=f"https://t.me/{fb}")])
    rows.append([InlineKeyboardButton("✅ تایید", callback_data="fj:check")])
    return InlineKeyboardMarkup(rows)


async def send_force_join_prompt(msg) -> None:
    sent = await msg.reply_text(
        f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n"
        f"برای ادامه، اول وارد لیست زیر شو و بعد روی <b>تایید</b> بزن:",
        parse_mode=ParseMode.HTML,
        reply_markup=force_join_markup(),
    )
    track_temp_msg(sent)


def admin_main_markup() -> InlineKeyboardMarkup:
    ai_icon = "🟢" if BOT_CONFIG.get("ai_chat", True) else "🔴"
    mt_icon = "🟠" if BOT_CONFIG.get("maintenance", False) else "⚪️"
    fj_icon = "🔒" if BOT_CONFIG.get("force_join_enabled", False) else "🔓"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("👥 کاربران", callback_data="adm:users"),
                InlineKeyboardButton("📊 آمار", callback_data="adm:stats"),
            ],
            [
                InlineKeyboardButton("📢 پیام همگانی", callback_data="adm:broadcast"),
                InlineKeyboardButton("✏️ تغییر فوتر", callback_data="adm:footer"),
            ],
            [
                InlineKeyboardButton(f"{fj_icon} جوین اجباری", callback_data="adm:toggle_fj"),
                InlineKeyboardButton("📣 کانال جوین", callback_data="adm:set_fj"),
            ],
            [
                InlineKeyboardButton(f"{ai_icon} چت هوشمند", callback_data="adm:toggle_ai"),
                InlineKeyboardButton(f"{mt_icon} حالت تعمیرات", callback_data="adm:toggle_mt"),
            ],
        ]
    )


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    track_user(update)
    if update.effective_user.id != OWNER_ID:
        return
    ADMIN_STATE.pop(OWNER_ID, None)
    await cleanup_temp_msgs(context.bot, update.message.chat_id)
    safe_footer = html.escape(str(BOT_CONFIG.get("footer", POWERED_BY_TEXT)))
    sent = await update.message.reply_text(
        f"🛠 <b>پنل مدیریت {BOT_DISPLAY_NAME}</b>\n\n"
        f"👥 کاربران: <b>{len(USERS_DB)}</b>\n"
        f"🏷 فوتر فعلی: <code>{safe_footer}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_main_markup(),
    )
    track_temp_msg(sent)


async def cmd_foryou(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not update.effective_user:
        return
    track_user(update, inc_request=True)
    user_id = update.effective_user.id
    if not await is_user_joined(context.bot, user_id, msg.chat.type):
        await send_force_join_prompt(msg)
        return
    lang = get_lang(user_id)
    header = {
        "fa": "🎯 <b>پیشنهادهای ویژه بر اساس سلیقه‌ی تو:</b>\nروی هر کدوم بزن تا کامل دانلود و برات ارسال بشه 🎧",
        "en": "🎯 <b>Picked for your taste:</b>\nTap any song to get the full audio 🎧",
        "ru": "🎯 <b>Подобрано по твоему вкусу:</b>\nНажми на трек, чтобы получить полную версию 🎧",
        "tr": "🎯 <b>Tarzına özel öneriler:</b>\nİstediğine dokun, hemen gelsin 🎧",
        "ar": "🎯 <b>مقترحات على ذوقك:</b>\nاضغط على أي أغنية لتحميلها كاملة 🎧",
        "de": "🎯 <b>Passend zu deinem Geschmack:</b>\nTippe auf einen Song für die volle Datei 🎧",
    }.get(lang, "🎯 <b>Picked for your taste:</b>")

    await cleanup_temp_msgs(context.bot, msg.chat_id)
    async with hourglass(msg):
        recs = await get_personalized_recommendations(user_id)

    if not recs:
        sent_err = await msg.reply_text(t(user_id, "error"))
        track_temp_msg(sent_err)
        return

    REC_SESSIONS[user_id] = recs
    rows = []
    for i, tr in enumerate(recs):
        lbl = f"🎵 {tr['artist']} — {tr['title']}" if tr.get("artist") else f"🎵 {tr['title']}"
        rows.append([InlineKeyboardButton(lbl[:60], callback_data=f"rec:{i}")])
    sent_rec = await msg.reply_text(
        header,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )
    track_temp_msg(sent_rec)


async def search_tracks_catalog(query: str, limit: int = 8) -> list[dict]:
    """Search free keyless music APIs (iTunes + Deezer) for matching tracks."""
    q = (query or "").strip()
    if len(q) < 2:
        return []

    async def _search_itunes(client: httpx.AsyncClient) -> list[dict]:
        try:
            r = await client.get(
                "https://itunes.apple.com/search",
                params={"term": q, "entity": "song", "limit": 10},
            )
            if r.status_code != 200:
                return []
            items = r.json().get("results", [])
            out = []
            for it in items:
                title = (it.get("trackName") or "").strip()
                artist = (it.get("artistName") or "").strip()
                if not title:
                    continue
                ms = int(it.get("trackTimeMillis") or 0)
                out.append(
                    {
                        "title": title,
                        "artist": artist,
                        "album": (it.get("collectionName") or "").strip(),
                        "duration": ms // 1000 if ms else 0,
                        "shazam_key": "",
                        "preview_url": (it.get("previewUrl") or "").strip(),
                        "source": "itunes",
                    }
                )
            return out
        except Exception as exc:
            logger.warning("iTunes search failed: %s", exc)
            return []

    async def _search_deezer(client: httpx.AsyncClient) -> list[dict]:
        try:
            r = await client.get(
                "https://api.deezer.com/search",
                params={"q": q, "limit": 10},
            )
            if r.status_code != 200:
                return []
            items = r.json().get("data", [])
            out = []
            for it in items:
                title = (it.get("title") or "").strip()
                artist = ((it.get("artist") or {}).get("name") or "").strip()
                if not title:
                    continue
                out.append(
                    {
                        "title": title,
                        "artist": artist,
                        "album": ((it.get("album") or {}).get("title") or "").strip(),
                        "duration": int(it.get("duration") or 0),
                        "shazam_key": "",
                        "preview_url": (it.get("preview") or "").strip(),
                        "source": "deezer",
                    }
                )
            return out
        except Exception as exc:
            logger.warning("Deezer search failed: %s", exc)
            return []

    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        it_res, dz_res = await asyncio.gather(
            _search_itunes(client), _search_deezer(client)
        )

    seen: set[tuple[str, str]] = set()
    merged: list[dict] = []
    # Interleave so both catalogs contribute cleanly
    for pair in zip(it_res + [None] * len(dz_res), dz_res + [None] * len(it_res)):
        for tr in pair:
            if not tr:
                continue
            key = (tr["artist"].lower().strip(), tr["title"].lower().strip())
            if key in seen:
                continue
            seen.add(key)
            merged.append(tr)
            if len(merged) >= limit:
                return merged
    return merged


def _format_dur(sec: int) -> str:
    if not sec or sec <= 0:
        return ""
    return f" ({sec // 60}:{sec % 60:02d})"


async def send_song_search_results(msg, user_id: int | None, query: str) -> bool:
    """Search catalogs and show inline glass buttons for the user to pick & download."""
    results = await search_tracks_catalog(query, limit=8)
    if not results:
        return False
    sid = uuid.uuid4().hex[:8]
    if len(SEARCH_SESSIONS) > 300:
        SEARCH_SESSIONS.clear()
    SEARCH_SESSIONS[sid] = results

    rows = []
    for i, tr in enumerate(results):
        base = f"{tr['artist']} — {tr['title']}" if tr.get("artist") else tr["title"]
        dur = _format_dur(int(tr.get("duration") or 0))
        label = f"🎵 {base}{dur}"
        if len(label) > 62:
            label = f"🎵 {base[:58 - len(dur)]}…{dur}"
        rows.append([InlineKeyboardButton(label, callback_data=f"sr:{sid}:{i}")])

    header = f"🔎 نتایج جستجو برای <b>«{html.escape(query[:60])}»</b>\nروی هر کدوم بزن تا دانلود و ارسال بشه 🎧"
    sent = await msg.reply_text(
        header,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )
    track_temp_msg(sent)
    return True


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    track_user(update, inc_request=True)
    user_id = update.effective_user.id if update.effective_user else None
    if not await is_user_joined(context.bot, user_id, msg.chat.type):
        await send_force_join_prompt(msg)
        return
    q = " ".join(context.args).strip()
    if not q:
        await msg.reply_text("اسم آهنگ یا خواننده رو بنویس، مثلاً:\n<code>/search Blinding Lights</code>", parse_mode=ParseMode.HTML)
        return
    async with hourglass(msg):
        found = await send_song_search_results(msg, user_id, q)
    if not found:
        await msg.reply_text(t(user_id, "not_found"))


async def _deliver_group_song_deeplink(msg, user_id: int | None, context: ContextTypes.DEFAULT_TYPE, skey: str) -> None:
    track = GROUP_SONG_LINKS.get(skey)
    if not track:
        logger.warning("Deep-link song key not found: %s (known: %d)", skey, len(GROUP_SONG_LINKS))
        await msg.reply_text(t(user_id, "not_found"))
        return
    logger.info("Delivering deep-link song key=%s title=%s", skey, track.get("title", ""))
    track_user_id_req = user_id
    if track_user_id_req and track_user_id_req in USERS_DB:
        USERS_DB[track_user_id_req]["requests"] = int(USERS_DB[track_user_id_req].get("requests", 0)) + 1
        save_state()
    await context.bot.send_chat_action(
        chat_id=msg.chat_id, action=ChatAction.UPLOAD_VOICE
    )
    async with hourglass(msg):
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                audio_path = await download_track_audio(track, tmpdir)
                if audio_path:
                    await send_song_package(msg, user_id, track, audio_path)
                else:
                    await msg.reply_text(t(user_id, "song_dl_failed"))
            except Exception as exc:
                logger.exception("Deep-link song download failed: %s", exc)
                await msg.reply_text(t(user_id, "song_dl_failed"))


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    track_user(update)
    user_id = update.effective_user.id if update.effective_user else None
    pending_skey = None
    if context.args and context.args[0].startswith("song_"):
        pending_skey = context.args[0][5:].strip()
    if not await is_user_joined(context.bot, user_id, update.message.chat.type):
        if pending_skey and user_id:
            PENDING_START_SONG[user_id] = pending_skey
        await send_force_join_prompt(update.message)
        return
    # Handle deep-link from a group video button: ?start=song_<key>
    if pending_skey:
        await _deliver_group_song_deeplink(update.message, user_id, context, pending_skey)
        return
    if user_id and user_id in USER_LANG:
        await update.message.reply_text(
            f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n{t(user_id, 'welcome')}",
            parse_mode=ParseMode.HTML,
            reply_markup=main_reply_keyboard(user_id),
        )
        return
    await update.message.reply_text(
        f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n"
        "زبان خود را انتخاب کنید / Choose your language / Выберите язык:",
        parse_mode=ParseMode.HTML,
        reply_markup=language_markup(),
    )


async def cmd_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    track_user(update)
    user_id = update.effective_user.id if update.effective_user else None
    if not await is_user_joined(context.bot, user_id, update.message.chat.type):
        await send_force_join_prompt(update.message)
        return
    await update.message.reply_text(
        f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n"
        "زبان خود را انتخاب کنید / Choose your language / Выберите язык:",
        parse_mode=ParseMode.HTML,
        reply_markup=language_markup(),
    )


async def cmd_liked(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    track_user(update)
    user_id = update.effective_user.id if update.effective_user else None
    if not await is_user_joined(context.bot, user_id, update.message.chat.type):
        await send_force_join_prompt(update.message)
        return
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
    track_user(update)

    if data == "fj:check":
        if await is_user_joined(context.bot, user_id):
            await query.answer("✅ عضویت تایید شد!")
            # If this user arrived from a group video deep-link button, deliver that song right away!
            pending_skey = PENDING_START_SONG.pop(user_id, None) if user_id else None
            if pending_skey and query.message:
                await query.edit_message_text(f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n✅ عضویت تایید شد!", parse_mode=ParseMode.HTML)
                await _deliver_group_song_deeplink(query.message, user_id, context, pending_skey)
                return
            if user_id and user_id in USER_LANG:
                await query.edit_message_text(
                    f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n{t(user_id, 'welcome')}",
                    parse_mode=ParseMode.HTML,
                )
                await query.message.reply_text("🎵", reply_markup=main_reply_keyboard(user_id))
            else:
                await query.edit_message_text(
                    f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n"
                    "زبان خود را انتخاب کنید / Choose your language / Выберите язык:",
                    parse_mode=ParseMode.HTML,
                    reply_markup=language_markup(),
                )
        else:
            await query.answer("❌ هنوز توی کانال عضو نشدی!", show_alert=True)
        return

    # Strictly enforce force-join on EVERY non-admin button callback in private chat only
    cb_chat_type = query.message.chat.type if query.message else None
    if not data.startswith("adm:") and not await is_user_joined(context.bot, user_id, cb_chat_type):
        await query.answer("❌ اول توی کانال عضو شو!", show_alert=True)
        if query.message:
            await send_force_join_prompt(query.message)
        return

    if data.startswith("lang:"):
        await query.answer()
        code = data.split(":", 1)[1]
        if code in LANGUAGES and user_id:
            USER_LANG[user_id] = code
            if user_id in USERS_DB:
                USERS_DB[user_id]["lang"] = code
            save_state()
        await query.edit_message_text(
            f"🎧 <b>{BOT_DISPLAY_NAME}</b> 🎶\n\n{t(user_id, 'welcome')}",
            parse_mode=ParseMode.HTML,
        )
        await query.message.reply_text(
            "🎵",
            reply_markup=main_reply_keyboard(user_id),
        )
        return

    if data.startswith("ig:"):
        await query.answer()
        sub = data.split(":", 1)[1]
        if sub == "unlink" and user_id:
            removed = [k for k, v in IG_LINKS.items() if v == user_id]
            for k in removed:
                IG_LINKS.pop(k, None)
            save_state()
            await query.edit_message_text(
                "🔌 اتصال اینستاگرام قطع شد.\nهر وقت خواستی دوباره وصل شی بزن /ig"
            )
            return
        if sub == "newcode" and user_id:
            await _send_ig_link_card(query.message, user_id, edit=True)
            return
        return

    if data.startswith("adm:"):
        if user_id != OWNER_ID:
            await query.answer()
            return
        action = data.split(":", 1)[1]
        if action not in ("toggle_ai", "toggle_mt", "toggle_fj"):
            await query.answer()
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 برگشت به پنل", callback_data="adm:home")]])
        if action == "home":
            ADMIN_STATE.pop(OWNER_ID, None)
            safe_footer = html.escape(str(BOT_CONFIG.get("footer", POWERED_BY_TEXT)))
            await query.edit_message_text(
                f"🛠 <b>پنل مدیریت {BOT_DISPLAY_NAME}</b>\n\n"
                f"👥 کاربران: <b>{len(USERS_DB)}</b>\n"
                f"🏷 فوتر فعلی: <code>{safe_footer}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_main_markup(),
            )
        elif action == "users":
            if not USERS_DB:
                await query.edit_message_text("هنوز کاربری ثبت نشده.", reply_markup=back_kb)
                return
            sorted_users = sorted(
                USERS_DB.values(), key=lambda x: x.get("last_seen", 0), reverse=True
            )
            lines = [f"👥 <b>لیست کاربران ({len(sorted_users)})</b>\n"]
            for i, u in enumerate(sorted_users[:40], start=1):
                un = f"@{html.escape(str(u['username']))}" if u.get("username") else "—"
                nm = html.escape(str(u.get("name", "User")))
                lines.append(
                    f"{i}. <b>{nm}</b> ({un})\n"
                    f"   ID: <code>{u['id']}</code> | زبان: {html.escape(str(u.get('lang', 'fa')))} | درخواست: {u.get('requests', 0)}"
                )
            if len(sorted_users) > 40:
                lines.append(f"\n... و {len(sorted_users) - 40} کاربر دیگر")
            txt = "\n".join(lines)[:4000]
            try:
                await query.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=back_kb)
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    logger.warning("adm:users edit failed: %s", exc)
                    await query.edit_message_text(txt, reply_markup=back_kb)
        elif action == "stats":
            total_reqs = sum(int(u.get("requests", 0)) for u in USERS_DB.values())
            total_likes = sum(len(v) for v in LIKED_TRACKS.values())
            total_hist = sum(len(v) for v in USER_HISTORY.values())
            up_min = int((time.time() - BOT_START_TIME) // 60)
            up_str = f"{up_min // 60}h {up_min % 60}m"
            ai_st = "روشن 🟢" if BOT_CONFIG.get("ai_chat", True) else "خاموش 🔴"
            mt_st = "فعال 🟠" if BOT_CONFIG.get("maintenance", False) else "غیرفعال ⚪️"
            safe_footer = html.escape(str(BOT_CONFIG.get("footer", POWERED_BY_TEXT)))
            await query.edit_message_text(
                f"📊 <b>آمار {BOT_DISPLAY_NAME}</b>\n\n"
                f"👥 تعداد کاربران: <b>{len(USERS_DB)}</b>\n"
                f"📨 کل درخواست‌ها: <b>{total_reqs}</b>\n"
                f"❤️ کل لایک‌ها: <b>{total_likes}</b>\n"
                f"🎧 تاریخچه پخش: <b>{total_hist}</b>\n"
                f"⏱ آپتایم: <b>{up_str}</b>\n"
                f"🤖 چت هوشمند: {ai_st}\n"
                f"🛠 حالت تعمیرات: {mt_st}\n"
                f"🏷 فوتر: <code>{safe_footer}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=back_kb,
            )
        elif action == "broadcast":
            ADMIN_STATE[OWNER_ID] = "broadcast"
            cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ لغو", callback_data="adm:home")]])
            await query.edit_message_text(
                "📢 پیامی که می‌خوای برای <b>همه کاربران</b> ارسال بشه رو الان بفرست:",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
        elif action == "footer":
            ADMIN_STATE[OWNER_ID] = "set_footer"
            cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ لغو", callback_data="adm:home")]])
            await query.edit_message_text(
                f"✏️ متن فوتر جدید رو بفرست (فعلی: <code>{BOT_CONFIG.get('footer', POWERED_BY_TEXT)}</code>)\n"
                "برای حذف فوتر کلمه <code>off</code> بفرست.",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
        elif action == "toggle_ai":
            BOT_CONFIG["ai_chat"] = not BOT_CONFIG.get("ai_chat", True)
            save_state()
            st = "روشن شد 🟢" if BOT_CONFIG["ai_chat"] else "خاموش شد 🔴"
            await query.answer(f"چت هوشمند {st}", show_alert=True)
            await query.edit_message_reply_markup(reply_markup=admin_main_markup())
        elif action == "toggle_mt":
            BOT_CONFIG["maintenance"] = not BOT_CONFIG.get("maintenance", False)
            save_state()
            st = "فعال شد 🟠" if BOT_CONFIG["maintenance"] else "غیرفعال شد ⚪️"
            await query.answer(f"حالت تعمیرات {st}", show_alert=True)
            await query.edit_message_reply_markup(reply_markup=admin_main_markup())
        elif action == "toggle_fj":
            BOT_CONFIG["force_join_enabled"] = not BOT_CONFIG.get("force_join_enabled", False)
            save_state()
            st = "روشن شد 🔒" if BOT_CONFIG["force_join_enabled"] else "خاموش شد 🔓"
            await query.answer(f"جوین اجباری {st}", show_alert=True)
            safe_footer = html.escape(str(BOT_CONFIG.get("footer", POWERED_BY_TEXT)))
            fj_line = "روشن 🔒" if BOT_CONFIG["force_join_enabled"] else "خاموش 🔓"
            cur_ch = html.escape(normalize_channel(BOT_CONFIG.get("force_join_channel", "@zurxpuw")))
            await query.edit_message_text(
                f"🛠 <b>پنل مدیریت {BOT_DISPLAY_NAME}</b>\n\n"
                f"👥 کاربران: <b>{len(USERS_DB)}</b>\n"
                f"📣 جوین اجباری: <b>{fj_line}</b> ({cur_ch})\n"
                f"🏷 فوتر فعلی: <code>{safe_footer}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_main_markup(),
            )
        elif action == "set_fj":
            ADMIN_STATE[OWNER_ID] = "set_fj"
            cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ لغو", callback_data="adm:home")]])
            cur_ch = html.escape(normalize_channel(BOT_CONFIG.get("force_join_channel", "@zurxpuw")))
            await query.edit_message_text(
                f"📣 آیدی یا لینک کانال جوین اجباری رو بفرست (فعلی: <code>{cur_ch}</code>)\n"
                "مثال: <code>@zurxpuw</code>\n"
                "⚠️ یادت باشه ربات باید تو اون کانال <b>ادمین</b> باشه تا بتونه عضویت رو چک کنه.",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
        return

    if data.startswith("sr:"):
        await query.answer()
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        sid, idx_s = parts[1], parts[2]
        results = SEARCH_SESSIONS.get(sid, [])
        try:
            idx = int(idx_s)
        except ValueError:
            return
        if idx < 0 or idx >= len(results):
            await query.message.reply_text(t(user_id, "not_found"))
            return
        track = results[idx]
        track_user(update, inc_request=True)
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.UPLOAD_VOICE
        )
        async with hourglass(query.message):
            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    audio_path = await download_track_audio(track, tmpdir)
                    if audio_path:
                        await send_song_package(query.message, user_id, track, audio_path)
                    else:
                        await query.message.reply_text(t(user_id, "song_dl_failed"))
                except Exception as exc:
                    logger.exception("Search result track download failed: %s", exc)
                    await query.message.reply_text(t(user_id, "song_dl_failed"))
        return

    if data.startswith("rec:"):
        await query.answer()
        idx = int(data.split(":", 1)[1])
        recs = REC_SESSIONS.get(user_id or 0, [])
        if idx < 0 or idx >= len(recs):
            return
        track = recs[idx]
        track_user(update, inc_request=True)
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.UPLOAD_VOICE
        )
        async with hourglass(query.message):
            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    audio_path = await download_track_audio(track, tmpdir)
                    await send_song_package(query.message, user_id, track, audio_path)
                except Exception as exc:
                    logger.exception("Recommended track download failed: %s", exc)
                    await query.message.reply_text(t(user_id, "song_dl_failed"))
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
            save_state()
            await query.answer(t(user_id, "liked_removed"))
        else:
            user_likes.insert(0, dict(track))
            save_state()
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
        track_user(update, inc_request=True)
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.UPLOAD_VOICE
        )
        async with hourglass(query.message):
            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    audio_path = await download_track_audio(track, tmpdir)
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
        sent_lyr = await query.message.reply_text(
            full_text,
            parse_mode=ParseMode.HTML,
            reply_markup=lyrics_translate_button(tid, user_id),
        )
        track_temp_msg(sent_lyr)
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
        track_user(update, inc_request=True)
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.UPLOAD_VOICE
        )
        async with hourglass(query.message):
            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    audio_path = await download_track_audio(track, tmpdir)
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
    track_user(update, inc_request=True)

    audio_only = bool(AUDIO_ONLY_DOMAIN_REGEX.search(url))
    await cleanup_temp_msgs(context.bot, msg.chat_id)
    await context.bot.send_chat_action(
        chat_id=msg.chat_id,
        action=ChatAction.UPLOAD_VOICE if audio_only else ChatAction.UPLOAD_VIDEO,
    )

    async with hourglass(msg):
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
                is_group = msg.chat.type in ("group", "supergroup")

                # 1) Send video (unless audio-only source)
                if not audio_only:
                    clean_title = (
                        info["title"][:160].replace("<", "&lt;").replace(">", "&gt;")
                        if info["title"] and info["title"] != "media"
                        else ""
                    )
                    vid_caption = (
                        f"{clean_title}\n\n🎧 {BOT_TAG_HTML}"
                        if clean_title
                        else f"🎧 {BOT_TAG_HTML}"
                    )
                    # In groups: keep chat clean — send ONLY the video with a deep-link button
                    # to download the song inside private chat!
                    vid_markup = None
                    if is_group and track:
                        skey = uuid.uuid4().hex[:10]
                        GROUP_SONG_LINKS[skey] = {
                            "title": track.get("title", ""),
                            "artist": track.get("artist", ""),
                            "album": track.get("album", ""),
                            "shazam_key": track.get("shazam_key", ""),
                        }
                        if len(GROUP_SONG_LINKS) > 500:
                            oldest = next(iter(GROUP_SONG_LINKS))
                            GROUP_SONG_LINKS.pop(oldest, None)
                        save_state()
                        vid_markup = InlineKeyboardMarkup(
                            [
                                [
                                    InlineKeyboardButton(
                                        "🎧 دانلود آهنگ این ویدیو",
                                        url=f"https://t.me/{BOT_USERNAME}?start=song_{skey}",
                                    )
                                ]
                            ]
                        )
                    with open(media_path, "rb") as f:
                        sent_vid = await msg.reply_video(
                            video=f,
                            caption=vid_caption,
                            parse_mode=ParseMode.HTML,
                            supports_streaming=True,
                            reply_markup=vid_markup,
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
                    if is_group:
                        return

                # 2) Send the ACTUAL identified song MP3 (SoundCloud + YouTube multi-client!)
                if track:
                    full_audio_path = media_path if audio_only else None
                    if not full_audio_path:
                        await context.bot.send_chat_action(
                            chat_id=msg.chat_id, action=ChatAction.UPLOAD_VOICE
                        )
                        full_audio_path = await download_track_audio(track, tmpdir)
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
    """Identify a song from a voice note, audio file, or video sent directly (private chat only)."""
    msg = update.message
    if not msg:
        return
    # Never auto-echo songs/videos posted inside group chats unless explicitly called/replied to
    if msg.chat.type in ("group", "supergroup"):
        return
    user_id = update.effective_user.id if update.effective_user else None
    track_user(update, inc_request=True)
    if not await is_user_joined(context.bot, user_id):
        await send_force_join_prompt(msg)
        return

    tg_obj = msg.audio or msg.voice or msg.video or msg.video_note
    if not tg_obj:
        return

    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.UPLOAD_VOICE)
    async with hourglass(msg):
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                tg_file = await context.bot.get_file(tg_obj.file_id)
                raw_path = os.path.join(tmpdir, "incoming_media")
                await tg_file.download_to_drive(raw_path)

                track = await identify_song_multi_window(raw_path, tmpdir)
                if not track:
                    await msg.reply_text(t(user_id, "not_found"))
                    return

                audio_path = await download_track_audio(track, tmpdir)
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

    # Admin pending input states (broadcast / set_footer)
    if user_id == OWNER_ID and OWNER_ID in ADMIN_STATE:
        mode = ADMIN_STATE.pop(OWNER_ID)
        if mode == "set_footer":
            BOT_CONFIG["footer"] = "" if text.lower() == "off" else text
            save_state()
            await msg.reply_text(
                f"✅ فوتر آپدیت شد: <code>{html.escape(BOT_CONFIG['footer'] or '(خاموش)')}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_main_markup(),
            )
            return
        if mode == "set_fj":
            ch = normalize_channel(text)
            BOT_CONFIG["force_join_channel"] = ch
            save_state()
            await msg.reply_text(
                f"✅ کانال جوین اجباری روی <code>{html.escape(ch)}</code> تنظیم شد!\n"
                "حتماً ربات رو توش ادمین کن و از پنل ادمین قفل جوین اجباری رو روشن کن.",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_main_markup(),
            )
            return
        if mode == "broadcast":
            sent_ok = 0
            sent_fail = 0
            async with hourglass(msg):
                for uid in list(USERS_DB.keys()):
                    try:
                        await context.bot.send_message(chat_id=uid, text=text)
                        sent_ok += 1
                    except Exception:
                        sent_fail += 1
            await msg.reply_text(
                f"📢 ارسال همگانی تموم شد!\n✅ موفق: <b>{sent_ok}</b>\n❌ ناموفق: <b>{sent_fail}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_main_markup(),
            )
            return

    track_user(update)
    await cleanup_temp_msgs(context.bot, msg.chat_id)

    # Maintenance mode guard
    if BOT_CONFIG.get("maintenance", False) and user_id != OWNER_ID:
        await msg.reply_text("🛠 ربات موقتاً در حال به‌روزرسانیه، چند دقیقه دیگه دوباره امتحان کن! 🎧")
        return

    # Force-join check on all regular messages in private chat only (never spam groups!)
    if not await is_user_joined(context.bot, user_id, msg.chat.type):
        await send_force_join_prompt(msg)
        return

    # Wake-word handling ("تایلر ..." / "تایار ..." / "tyler ..." / "@tylermusicbot ...")
    wake_match = WAKE_WORD_REGEX.search(text)
    if wake_match:
        tail = (wake_match.group(1) or "").strip()
        if not tail:
            await msg.reply_text("جانم؟ بگو کدوم آهنگ رو می‌خوای برات بیارم 🎧")
            return
        # If asking for a song recommendation ("تایلر یه آهنگ پیشنهاد بده")
        if SUGGEST_INTENT_REGEX.search(tail):
            await cmd_foryou(update, context)
            return
        cleaned_song = WAKE_FILLER_REGEX.sub(" ", tail)
        cleaned_song = re.sub(r"\s+", " ", cleaned_song).strip(" ؟?!.,،")
        # If the user asked for a specific song after calling "تایلر"/"تایار", search & show glass buttons!
        has_song_cue = bool(
            re.search(r"(آهنگ|اهنگ|موزیک|موزيك|song|track|music|پخش|دانلود|بفرست|play|send)", tail, re.IGNORECASE)
        )
        if cleaned_song and has_song_cue:
            track_user(update, inc_request=True)
            async with hourglass(msg):
                found = await send_song_search_results(msg, user_id, cleaned_song)
            if not found:
                await msg.reply_text(t(user_id, "not_found"))
            return
        # If someone calls "تایلر <song name>" directly, try song catalog search first!
        if len(tail.split()) <= 6 and "?" not in tail and "؟" not in tail and not CHAT_GREETINGS_REGEX.match(tail):
            async with hourglass(msg):
                found = await send_song_search_results(msg, user_id, tail)
            if found:
                return
        # Otherwise let Gemini answer naturally below
        text = tail

    # In group chats, ignore unrelated chatter unless called by wake word, replied to bot, or media link
    if msg.chat.type in ("group", "supergroup"):
        is_reply_to_bot = bool(
            msg.reply_to_message
            and msg.reply_to_message.from_user
            and msg.reply_to_message.from_user.id == context.bot.id
        )
        has_media_link = bool(MEDIA_DOMAIN_REGEX.search(text))
        if not (wake_match or is_reply_to_bot or has_media_link):
            return

    # Persistent bottom keyboard buttons
    if text in ADMIN_BUTTON_TEXTS and user_id == OWNER_ID:
        await cmd_admin(update, context)
        return
    if text in FORYOU_BUTTON_TEXTS:
        await cmd_foryou(update, context)
        return
    if text in LIKED_BUTTON_TEXTS:
        await cmd_liked(update, context)
        return
    if text in IG_BUTTON_TEXTS:
        await cmd_ig(update, context)
        return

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
            async with hourglass(msg):
                with tempfile.TemporaryDirectory() as tmpdir:
                    audio_path = await download_track_audio(track, tmpdir)
                    await send_song_package(msg, user_id, track, audio_path)
            return
        if meta and meta.get("type") == "song":
            tr = TRACK_CACHE.get(meta.get("track_id", ""), meta)
            async with hourglass(msg):
                with tempfile.TemporaryDirectory() as tmpdir:
                    audio_path = await download_track_audio(tr, tmpdir)
                    await send_song_package(msg, user_id, tr, audio_path)
            return
        if rep.video or rep.audio or rep.voice:
            # Download replied media & run multi-window Shazam
            tg_obj = rep.audio or rep.voice or rep.video
            await context.bot.send_chat_action(
                chat_id=msg.chat_id, action=ChatAction.UPLOAD_VOICE
            )
            async with hourglass(msg):
                with tempfile.TemporaryDirectory() as tmpdir:
                    try:
                        tg_file = await context.bot.get_file(tg_obj.file_id)
                        raw_path = os.path.join(tmpdir, "replied_media")
                        await tg_file.download_to_drive(raw_path)
                        track = await identify_song_multi_window(raw_path, tmpdir)
                        if track:
                            audio_path = await download_track_audio(track, tmpdir)
                            await send_song_package(msg, user_id, track, audio_path)
                            return
                    except Exception as exc:
                        logger.warning("Replied media recognition failed: %s", exc)
            await msg.reply_text(t(user_id, "not_found"))
            return

    # In private chat, auto-search any short song/artist query via iTunes + Deezer
    # and display inline glass buttons to pick & download!
    if (
        msg.chat.type == "private"
        and not msg.reply_to_message
        and not wake_match
        and len(text) >= 2
        and len(text.split()) <= 6
        and "?" not in text
        and "؟" not in text
        and not CHAT_GREETINGS_REGEX.match(text)
    ):
        async with hourglass(msg):
            found = await send_song_search_results(msg, user_id, text)
        if found:
            return

    if not BOT_CONFIG.get("ai_chat", True):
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


# ──────────────────────────────────────────────────────────────────────────────
# Instagram DM ↔ Telegram Linking (/ig & Meta Messaging Webhook)
# ──────────────────────────────────────────────────────────────────────────────

def _generate_ig_code(tg_user_id: int) -> str:
    now = int(time.time())
    # Prune expired codes
    expired = [c for c, v in IG_LINK_CODES.items() if now - int(v.get("ts", 0)) > IG_CODE_TTL_SECONDS]
    for c in expired:
        IG_LINK_CODES.pop(c, None)
    # Remove any old code belonging to this same user
    for c in [c for c, v in IG_LINK_CODES.items() if v.get("tg_id") == tg_user_id]:
        IG_LINK_CODES.pop(c, None)
    for _ in range(20):
        code = f"{secrets.randbelow(900000) + 100000}"
        if code not in IG_LINK_CODES:
            IG_LINK_CODES[code] = {"tg_id": tg_user_id, "ts": now}
            return code
    code = f"{secrets.randbelow(900000) + 100000}"
    IG_LINK_CODES[code] = {"tg_id": tg_user_id, "ts": now}
    return code


def _find_ig_for_tg(tg_user_id: int) -> str | None:
    for ig_id, tid in IG_LINKS.items():
        if tid == tg_user_id:
            return ig_id
    return None


async def _send_ig_link_card(target_msg, user_id: int, edit: bool = False) -> None:
    code = _generate_ig_code(user_id)
    ig_url = f"https://ig.me/m/{IG_PAGE_USERNAME}"
    linked_ig = _find_ig_for_tg(user_id)
    if linked_ig:
        text = (
            f"<b>اتصال اینستاگرام فعاله ✅</b>\n\n"
            f"الان هر ریلز یا پستی که توی اینستاگرام دایرکت کنی به پیج <b>@{IG_PAGE_USERNAME}</b>، "
            f"بات بدون نیاز به کپی کردن لینک، همون ویدیو و آهنگ کاملش رو مستقیم برات می‌فرسته همین‌جا!\n\n"
            f"اگه می‌خوای پیج دیگه‌ای رو وصل کنی، این کد جدید رو براش دایرکت کن (با یک تپ کپی میشه):\n"
            f"<code>{code}</code>\n"
            f"اعتبار کد: ۱۵ دقیقه"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"دایرکت @{IG_PAGE_USERNAME}", url=ig_url)],
                [InlineKeyboardButton("قطع اتصال", callback_data="ig:unlink")],
            ]
        )
    else:
        text = (
            f"<b>اتصال اینستاگرام به {BOT_DISPLAY_NAME}</b>\n\n"
            f"این قابلیت چیه؟\n"
            f"بعد از وصل کردن اکانتت، دیگه لازم نیست لینک ریلز رو کپی کنی! فقط هر ریلز یا پستی که دوست داشتی رو توی اینستاگرام فوروارد (دایرکت) کن برای پیج <b>@{IG_PAGE_USERNAME}</b> — خودکار ویدیو و آهنگ کاملش میاد همین‌جا تو تلگرام!\n\n"
            f"<b>روش اتصال (فقط یک بار):</b>\n"
            f"۱. روی این کد بزن تا کپی بشه:\n"
            f"<code>{code}</code>\n"
            f"۲. دکمه پایین رو بزن تا دایرکت <b>@{IG_PAGE_USERNAME}</b> باز شه.\n"
            f"۳. همون کد ۶ رقمی رو براش بفرست — تمام! ✅\n\n"
            f"اعتبار کد: ۱۵ دقیقه"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"باز کردن دایرکت @{IG_PAGE_USERNAME}", url=ig_url)],
                [InlineKeyboardButton("کد جدید", callback_data="ig:newcode")],
            ]
        )
    if edit:
        await target_msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await target_msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_ig(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user_id = update.effective_user.id if update.effective_user else None
    if not msg or not user_id:
        return
    track_user(update)
    if not await is_user_joined(context.bot, user_id, msg.chat.type):
        await send_force_join_prompt(msg, user_id)
        return
    await _send_ig_link_card(msg, user_id, edit=False)


async def _reply_ig_dm(ig_sender_id: str, text: str) -> None:
    """Send a short text reply back to the user on Instagram DM via Meta Graph API (System User / Page / Unified token)."""
    token = IG_UNIFIED_TOKEN or IG_PAGE_ACCESS_TOKEN
    if not token or not ig_sender_id:
        return
    use_ig_graph = token.startswith("IG")
    headers = {"Authorization": f"Bearer {token}"} if use_ig_graph else {}
    params = {} if use_ig_graph else {"access_token": token}
    candidate_urls = (
        ["https://graph.instagram.com/v21.0/me/messages"]
        if use_ig_graph
        else [
            f"https://graph.facebook.com/v21.0/{IG_BUSINESS_ID}/messages",
            f"https://graph.facebook.com/v21.0/{IG_PAGE_ID}/messages",
        ]
    )
    payload = {
        "recipient": {"id": ig_sender_id},
        "message": {"text": text[:900]},
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for url in candidate_urls:
                r = await client.post(url, headers=headers, params=params, json=payload)
                if r.status_code < 400:
                    return
                logger.warning("IG DM reply failed (%d) via %s: %s", r.status_code, url, r.text[:200])
    except Exception as exc:
        logger.warning("IG DM reply exception: %s", exc)


async def _download_direct_cdn_video(url: str, out_path: str) -> bool:
    """Try direct download of Meta CDN video URLs from Instagram webhook attachments."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "*/*",
    }
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
            async with client.stream("GET", url) as resp:
                ct = (resp.headers.get("content-type") or "").lower()
                if resp.status_code != 200 or "text/html" in ct:
                    logger.info("Direct IG CDN skip: status=%d ct=%s", resp.status_code, ct[:60])
                    return False
                total = 0
                with open(out_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > MAX_FILE_BYTES:
                            logger.info("Direct IG CDN too big (>MAX_FILE_BYTES)")
                            return False
                        f.write(chunk)
                logger.info("Direct IG CDN downloaded %d bytes (ct=%s)", total, ct[:40])
                return total > 20_000
    except Exception as exc:
        logger.warning("Direct IG CDN download failed: %s", exc)
        return False


async def deliver_ig_media_to_telegram(tg_id: int, ig_sender_id: str, media_url: str, fallback_url: str = "") -> None:
    """Download an Instagram Reel/video sent via DM and deliver video + song to Telegram."""
    if _TG_BOT_APP is None:
        return
    bot = _TG_BOT_APP.bot
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            loop = asyncio.get_running_loop()
            direct_path = os.path.join(tmpdir, "ig_dm.mp4")
            media_path = ""
            if media_url and await _download_direct_cdn_video(media_url, direct_path):
                media_path = direct_path
            else:
                target = fallback_url or media_url
                if not target:
                    return
                info = await loop.run_in_executor(None, download_media_sync, target, tmpdir, False)
                media_path = info.get("path", "")

            if not media_path or not os.path.exists(media_path):
                raise FileNotFoundError("IG media download missing")
            if os.path.getsize(media_path) > MAX_FILE_BYTES:
                await bot.send_message(chat_id=tg_id, text=t(tg_id, "too_big"))
                await _reply_ig_dm(ig_sender_id, "حجم ویدیو خیلی زیاده (بیشتر از ۴۸ مگابایت).")
                return

            await bot.send_chat_action(chat_id=tg_id, action=ChatAction.UPLOAD_VIDEO)
            with open(media_path, "rb") as vf:
                sent_v = await bot.send_video(
                    chat_id=tg_id,
                    video=vf,
                    caption=f"📸 از دایرکت اینستاگرام\n\n🎧 {BOT_TAG_HTML}",
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                )
            if sent_v:
                remember_msg(sent_v.chat_id, sent_v.message_id, {"type": "video", "title": "IG DM"})

            track = await identify_song_multi_window(media_path, tmpdir)
            if track and track.get("title"):
                await bot.send_chat_action(chat_id=tg_id, action=ChatAction.UPLOAD_VOICE)
                tid = cache_track(track)
                tk = _track_key(track)
                cached_fid = FILE_ID_CACHE.get(tk)
                title = html.escape(track.get("title", ""))
                artist = html.escape(track.get("artist", ""))
                caption = f"<b>{artist}</b> — {title}\n\n🎧 {BOT_TAG_HTML}"
                kb = song_buttons(tg_id, tid, track=track)
                sent_a = None
                if cached_fid:
                    try:
                        sent_a = await bot.send_audio(
                            chat_id=tg_id,
                            audio=cached_fid,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=kb,
                        )
                    except Exception:
                        FILE_ID_CACHE.pop(tk, None)
                if not sent_a:
                    audio_path = await loop.run_in_executor(None, download_track_audio, track, tmpdir)
                    if audio_path and audio_path != f"tg_fid:{cached_fid}" and os.path.exists(audio_path):
                        with open(audio_path, "rb") as af:
                            sent_a = await bot.send_audio(
                                chat_id=tg_id,
                                audio=af,
                                title=track.get("title", "")[:64],
                                performer=track.get("artist", "")[:64],
                                caption=caption,
                                parse_mode=ParseMode.HTML,
                                reply_markup=kb,
                            )
                        if sent_a and sent_a.audio and sent_a.audio.file_id:
                            FILE_ID_CACHE[tk] = sent_a.audio.file_id
                            save_state()
                if sent_a:
                    remember_msg(sent_a.chat_id, sent_a.message_id, {"type": "song", **track})
                    record_history(tg_id, track)

            await _reply_ig_dm(ig_sender_id, "✅ ارسال شد تو تلگرامت! برو چک کن 🎧")
        except Exception as exc:
            logger.exception("IG DM media delivery failed: %s", exc)
            err_msg = (
                "⚠️ پستت از دایرکت اینستاگرام رسید، ولی اینستاگرام اجازهٔ دانلود مستقیم این ویدیو رو "
                "از روی سرور رایگان نداد.\n\n"
                "می‌تونی یه ریلز دیگه امتحان کنی یا لینکشو همین‌جا بفرستی تا دوباره تلاش کنم."
            )
            try:
                await bot.send_message(chat_id=tg_id, text=err_msg)
            except Exception:
                pass
            await _reply_ig_dm(ig_sender_id, "پستت رسید ولی اینستا اجازه دانلود این ویدیو رو نداد. یه ریلز دیگه تست کن یا لینکشو بفرست تلگرام.")


async def ig_webhook_verify(request: web.Request) -> web.Response:
    mode = request.query.get("hub.mode", "")
    token = request.query.get("hub.verify_token", "")
    challenge = request.query.get("hub.challenge", "")
    if mode == "subscribe" and token and hmac.compare_digest(token, IG_VERIFY_TOKEN):
        logger.info("Instagram webhook verified successfully.")
        return web.Response(text=challenge, status=200)
    return web.Response(text="Forbidden", status=403)


async def ig_webhook_event(request: web.Request) -> web.Response:
    raw = await request.read()
    if IG_APP_SECRET:
        sig_header = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(IG_APP_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig_header, expected):
            logger.warning("IG webhook invalid signature rejected.")
            return web.Response(text="Invalid signature", status=403)

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return web.Response(text="Bad JSON", status=400)

    if payload.get("object") not in ("instagram", "page"):
        return web.Response(text="IGNORED", status=200)

    for entry in payload.get("entry", []):
        for event in entry.get("messaging", []):
            msg_obj = event.get("message") or {}
            if msg_obj.get("is_echo"):
                continue
            ig_sender_id = str((event.get("sender") or {}).get("id") or "")
            if not ig_sender_id:
                continue
            text = (msg_obj.get("text") or "").strip()
            attachments = msg_obj.get("attachments") or []

            # 1) Check for 6-digit linking code
            m_code = IG_CODE_REGEX.search(text)
            if m_code and m_code.group(1) in IG_LINK_CODES:
                code = m_code.group(1)
                entry_info = IG_LINK_CODES.pop(code, None)
                now = int(time.time())
                if entry_info and now - int(entry_info.get("ts", 0)) <= IG_CODE_TTL_SECONDS:
                    tg_id = int(entry_info["tg_id"])
                    IG_LINKS[ig_sender_id] = tg_id
                    save_state()
                    asyncio.create_task(
                        _reply_ig_dm(
                            ig_sender_id,
                            "✅ اکانت تلگرامت وصل شد! از این به بعد هر ریلز یا پستی رو اینجا برام بفرستی، ویدیو و آهنگشو می‌فرستم تو تلگرامت 🎧",
                        )
                    )
                    if _TG_BOT_APP is not None:
                        asyncio.create_task(
                            _TG_BOT_APP.bot.send_message(
                                chat_id=tg_id,
                                text=(
                                    f"✅ <b>اینستاگرامت با موفقیت وصل شد!</b>\n\n"
                                    f"الان هر ریلز یا پستی رو توی دایرکت <b>@{IG_PAGE_USERNAME}</b> بفرستی، "
                                    f"ویدیو و آهنگ کاملش مستقیم میاد همین‌جا 🎧"
                                ),
                                parse_mode=ParseMode.HTML,
                            )
                        )
                    continue

            # 2) Check for media attachment or IG/YouTube link
            media_url = ""
            fallback_url = ""
            for att in attachments:
                atype = (att.get("type") or "").lower()
                apayload = att.get("payload") or {}
                logger.info("IG attachment: type=%s keys=%s", atype, sorted(apayload.keys()))
                aurl = (apayload.get("url") or "").strip()
                if aurl and atype in ("ig_reel", "video", "share", "reel", "media_share", "audio", "ig_post"):
                    media_url = aurl
                    break
            m_url = URL_REGEX.search(text)
            if m_url:
                cand = m_url.group(0).rstrip(".,);!")
                if MEDIA_DOMAIN_REGEX.search(cand):
                    fallback_url = cand

            if media_url or fallback_url:
                tg_id = IG_LINKS.get(ig_sender_id)
                if not tg_id:
                    asyncio.create_task(
                        _reply_ig_dm(
                            ig_sender_id,
                            f"اول باید تلگرامت رو وصل کنی! توی تلگرام برو تو @{BOT_USERNAME} و دستور /ig رو بزن تا کد ۶ رقمی بگیری.",
                        )
                    )
                else:
                    asyncio.create_task(
                        deliver_ig_media_to_telegram(tg_id, ig_sender_id, media_url, fallback_url)
                    )
            elif text and ig_sender_id not in IG_LINKS:
                asyncio.create_task(
                    _reply_ig_dm(
                        ig_sender_id,
                        f"سلام! برای وصل کردن تلگرامت برو توی @{BOT_USERNAME} و /ig رو بزن، بعد کد ۶ رقمی رو اینجا بفرست 🎧",
                    )
                )

    return web.Response(text="EVENT_RECEIVED", status=200)


PRIVACY_POLICY_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Privacy Policy — TyLer Music</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; max-width: 720px; margin: 40px auto; padding: 0 20px; line-height: 1.65; color: #1f2937; }
    h1 { font-size: 1.8rem; margin-bottom: 0.25rem; }
    h2 { font-size: 1.15rem; margin-top: 1.75rem; }
    .meta { color: #6b7280; font-size: 0.9rem; margin-bottom: 2rem; }
  </style>
</head>
<body>
  <h1>Privacy Policy — TyLer Music</h1>
  <p class="meta">Effective date: December 31, 2026 &middot; Instagram: @mytyler_music &middot; Telegram: @tylermusicbot</p>

  <h2>1. What We Collect</h2>
  <p>When you voluntarily link your Instagram account to our Telegram bot (@tylermusicbot) using a one-time 6-digit code, we store only the mapping between your Instagram-scoped sender ID and your Telegram user ID so we can forward requested media links to your Telegram chat.</p>

  <h2>2. How We Use Information</h2>
  <ul>
    <li>Verify the one-time linking code you send to @mytyler_music via Direct Message.</li>
    <li>Process media links or reels you explicitly share with @mytyler_music and send the resulting video/audio to your linked Telegram account.</li>
    <li>Maintain basic bot preferences (language, saved likes, and link status).</li>
  </ul>

  <h2>3. Data Sharing &amp; Storage</h2>
  <p>We do not sell, rent, or trade your personal data. Data is stored solely to operate the bot and is never shared with third-party advertisers.</p>

  <h2>4. Data Deletion</h2>
  <p>You can unlink your Instagram account and remove your stored link at any time by sending <code>/ig</code> to @tylermusicbot in Telegram and tapping <strong>Disconnect / قطع اتصال</strong>. For any additional deletion request, contact us at <a href="mailto:faraaz.az07@gmail.com">faraaz.az07@gmail.com</a>.</p>

  <h2>5. Contact</h2>
  <p>Questions about this policy can be sent to <a href="mailto:faraaz.az07@gmail.com">faraaz.az07@gmail.com</a>.</p>
</body>
</html>
"""


async def privacy_policy_handler(request: web.Request) -> web.Response:
    return web.Response(text=PRIVACY_POLICY_HTML, content_type="text/html", charset="utf-8")


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text=f"{BOT_DISPLAY_NAME} is running.")


async def main() -> None:
    global _TG_BOT_APP
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

    load_state()
    web_app = web.Application()
    web_app.router.add_get("/", health_handler)
    web_app.router.add_get("/privacy", privacy_policy_handler)
    web_app.router.add_get("/ig-webhook", ig_webhook_verify)
    web_app.router.add_post("/ig-webhook", ig_webhook_event)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health server listening on port %d", PORT)

    bot_app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .connection_pool_size(16)
        .pool_timeout(20.0)
        .build()
    )
    _TG_BOT_APP = bot_app
    bot_app.add_handler(CommandHandler("start", cmd_start))
    bot_app.add_handler(CommandHandler("search", cmd_search))
    bot_app.add_handler(CommandHandler("lang", cmd_lang))
    bot_app.add_handler(CommandHandler("liked", cmd_liked))
    bot_app.add_handler(CommandHandler("foryou", cmd_foryou))
    bot_app.add_handler(CommandHandler("ig", cmd_ig))
    bot_app.add_handler(CommandHandler("connect", cmd_ig))
    bot_app.add_handler(CommandHandler("admin", cmd_admin))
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
