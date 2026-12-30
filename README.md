---
title: Feri Media & Chat Bot
emoji: 🤖
colorFrom: green
colorTo: blue
sdk: docker
app_port: 7860
pinned: false
---

# Feri Media & Chat Bot (رایگان روی Hugging Face Spaces)

این بات هم چت هوش مصنوعی (Gemini) داره، هم کانال فراز (`@zurxpuw`) رو معرفی می‌کنه، هم با **`yt-dlp` + `ffmpeg` + `ShazamIO`**:
- لینک **اینستاگرام / تیک‌تاک / یوتیوب / ایکس** می‌گیره و ویدیو رو دانلود می‌کنه
- لینک **ساندکلاد** می‌گیره و صوت (MP3) می‌فرسته
- از روی فایل دانلودشده **اسم آهنگ** رو با **ShazamIO** تشخیص می‌ده

## راه‌اندازی رایگان در Hugging Face Spaces

1. یک اکانت رایگان در https://huggingface.co بساز.
2. برو **Spaces → Create new Space**:
   - **SDK:** `Docker` (Blank)
   - **Hardware:** `CPU basic (free)`
   - **Visibility:** `Private` (توصیه می‌شه)
3. این ۴ فایل رو آپلود کن داخل Space:
   - `app.py`
   - `Dockerfile`
   - `requirements.txt`
   - `README.md`
4. توی **Settings → Variables and secrets** این Secretها رو اضافه کن:
   - `TELEGRAM_BOT_TOKEN`: توکن بات از `@BotFather`
   - `GEMINI_API_KEY`: کلید Gemini API
   - (اختیاری) `GEMINI_MODEL`: پیش‌فرض `gemini-3.5-flash-lite`
   - (اختیاری) `OWNER_ID`: پیش‌فرض `6139621283`
   - (اختیاری) `CHANNEL_URL`: پیش‌فرض `https://t.me/zurxpuw`
   - (اختیاری) `CHANNEL_HANDLE`: پیش‌فرض `@zurxpuw`
5. Space خودکار بیلد می‌شه و بالا میاد!

## نکته مهم
- به جای یک توکن مشترک روی هم Cloudflare هم Hugging Face، **یا** این بات رو روی یک توکن جدا (مثلاً یک بات جدید توی `@BotFather`) بذار، **یا** وقتی این Space ران شد خودش webhook قبلی Cloudflare رو پاک می‌کنه و میاد روی polling.
- یوتیوب گاهی روی IP سرورهای رایگان کپچا/Sign-in می‌ذاره و پیج‌های پرایوت اینستا هم دانلود نمی‌شن.
