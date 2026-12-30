/**
 * TyLer — Serverless Telegram Bot (Cloudflare Worker + Google Gemini)
 * Bot: @faraz_feri_bot
 * Attribution: Powered by @txpuw
 *
 * Includes:
 *   - Language selector on /start (FA, EN, RU, TR, AR, DE)
 *   - Zero owner personal name mentions
 *   - Reply-to-message context awareness (knows which video/message you replied to)
 *   - Natural conversational AI via Gemini
 *   - Cron Trigger keep-alive ping for TyLer mUsiC on Render Free
 */

const BOT_NAME = "TyLer";

const LANGUAGES = {
  fa: {
    label: "🇮🇷 فارسی",
    name: "Persian",
    welcome:
      "اینجا میتونی اهنگی رو که میخوای پیدا کنی فقط کافیه یه تیکشو یا اسمشو بفرستی.",
  },
  en: {
    label: "🇬🇧 English",
    name: "English",
    welcome:
      "Here you can find any song you want — just send a clip, a link, or its name.",
  },
  ru: {
    label: "🇷🇺 Русский",
    name: "Russian",
    welcome:
      "Здесь можно найти любую песню — просто отправь отрывок, ссылку или название.",
  },
  tr: {
    label: "🇹🇷 Türkçe",
    name: "Turkish",
    welcome:
      "Burada istediğin her şarkıyı bulabilirsin — bir kesit, link veya şarkının adını göndermen yeterli.",
  },
  ar: {
    label: "🇸🇦 العربية",
    name: "Arabic",
    welcome:
      "هنا تقدر تلاقي أي أغنية تبغاها — فقط أرسل مقطعاً أو رابطاً أو اسمها.",
  },
  de: {
    label: "🇩🇪 Deutsch",
    name: "German",
    welcome:
      "Hier findest du jeden Song, den du suchst — schick einfach einen Clip, einen Link oder den Namen.",
  },
};

function languageKeyboard() {
  return {
    inline_keyboard: [
      [
        { text: LANGUAGES.fa.label, callback_data: "lang:fa" },
        { text: LANGUAGES.en.label, callback_data: "lang:en" },
      ],
      [
        { text: LANGUAGES.ru.label, callback_data: "lang:ru" },
        { text: LANGUAGES.tr.label, callback_data: "lang:tr" },
      ],
      [
        { text: LANGUAGES.ar.label, callback_data: "lang:ar" },
        { text: LANGUAGES.de.label, callback_data: "lang:de" },
      ],
    ],
  };
}

function buildSystemPrompt() {
  return [
    `تو «${BOT_NAME}» هستی، یه ربات تلگرام خوش‌برخورد، تیز و خودمونی.`,
    "دقیق مثل یه آدم واقعی توی تلگرام تایپ کن: کوتاه، نرم، شوخ، طبیعی و بدون هیچ لحن خشک یا ربات‌طور.",
    "هیچ‌وقت اسم شخصی سازنده یا صاحب ربات رو نیار و هیچ لینک اضافی نده.",
    "اگه کاربر روی یک پیام، ویدیو یا آهنگ بالایی ریپلای کرده، متن و توضیح اون پیام دقیقاً توی ورودی بهت داده شده—همون رو مبنای جواب بذار و هیچ‌وقت نپرس «کدوم فیلم؟».",
    "زبان کاربر رو تشخیص بده و همون زبان (فارسی، انگلیسی، روسی، ترکی، عربی، آلمانی و...) جواب بده.",
    "اگه چیزی رو نمی‌دونی، خیلی راحت بگو نمی‌دونم.",
  ].join("\n");
}

export default {
  async fetch(request, env) {
    if (request.method === "GET") {
      return new Response(`${BOT_NAME} worker is running.`, { status: 200 });
    }

    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("Bad Request", { status: 400 });
    }

    // Handle language selection button taps
    if (update.callback_query) {
      const cq = update.callback_query;
      const data = cq.data || "";
      const chatId = cq.message?.chat?.id;
      const messageId = cq.message?.message_id;

      await answerCallbackQuery(env.TELEGRAM_BOT_TOKEN, cq.id);

      if (data.startsWith("lang:") && chatId && messageId) {
        const code = data.slice(5);
        const lang = LANGUAGES[code] || LANGUAGES.fa;
        await editTelegramMessage(
          env.TELEGRAM_BOT_TOKEN,
          chatId,
          messageId,
          `🎧 <b>${BOT_NAME}</b>\n\n${lang.welcome}`,
          "HTML"
        );
      }
      return new Response("OK", { status: 200 });
    }

    const message = update.message || update.edited_message;
    if (!message || !message.chat) {
      return new Response("OK", { status: 200 });
    }

    const chatId = message.chat.id;
    const text = (message.text || "").trim();

    if (!text) {
      return new Response("OK", { status: 200 });
    }

    if (text === "/start" || text.startsWith("/start ") || text === "/lang") {
      await sendTelegramMessage(
        env.TELEGRAM_BOT_TOKEN,
        chatId,
        `🎧 <b>${BOT_NAME}</b>\n\nزبان خود را انتخاب کنید / Choose your language / Выберите язык:`,
        languageKeyboard(),
        "HTML"
      );
      return new Response("OK", { status: 200 });
    }

    await sendTelegramChatAction(env.TELEGRAM_BOT_TOKEN, chatId, "typing");

    // Extract reply context so bot ALWAYS knows which video/message above is referenced
    let replyContext = "";
    const rep = message.reply_to_message;
    if (rep) {
      const parts = [];
      if (rep.text) parts.push(`[Replied text: ${rep.text.slice(0, 500)}]`);
      if (rep.caption) parts.push(`[Replied caption: ${rep.caption.slice(0, 500)}]`);
      if (rep.video) parts.push("[The replied message is a VIDEO.]");
      if (rep.audio) {
        parts.push(
          `[The replied message is an AUDIO track: ${rep.audio.title || ""} - ${rep.audio.performer || ""}]`
        );
      }
      if (rep.voice) parts.push("[The replied message is a VOICE message.]");
      replyContext = parts.join("\n");
    }

    const combinedPrompt = replyContext
      ? `${replyContext}\nUser message: ${text}`
      : text;

    try {
      const reply = await askGemini(
        env,
        buildSystemPrompt(),
        combinedPrompt,
        message.from?.first_name || ""
      );
      await sendTelegramMessage(env.TELEGRAM_BOT_TOKEN, chatId, reply);
    } catch {
      await sendTelegramMessage(
        env.TELEGRAM_BOT_TOKEN,
        chatId,
        "یه لحظه هنگ کردم، دوباره بفرست!"
      );
    }

    return new Response("OK", { status: 200 });
  },

  async scheduled(event, env, ctx) {
    const target = env.KEEPALIVE_URL || "https://feri-media-bot.onrender.com/";
    ctx.waitUntil(
      fetch(target, {
        method: "GET",
        headers: { "User-Agent": "tyler-keepalive/1.0" },
      }).catch(() => {})
    );
  },
};

async function askGemini(env, systemPrompt, userText, senderFirstName) {
  const model = env.GEMINI_MODEL || "gemini-3.5-flash-lite";
  const url = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(
    model
  )}:generateContent?key=${encodeURIComponent(env.GEMINI_API_KEY)}`;

  const promptText = senderFirstName
    ? `[User: ${senderFirstName}]\n${userText}`
    : userText;

  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      systemInstruction: { parts: [{ text: systemPrompt }] },
      contents: [{ role: "user", parts: [{ text: promptText }] }],
      generationConfig: { temperature: 0.85, maxOutputTokens: 600 },
    }),
  });

  if (!res.ok) {
    throw new Error(`Gemini HTTP ${res.status}`);
  }

  const data = await res.json();
  const parts = data?.candidates?.[0]?.content?.parts || [];
  return parts.map((p) => p.text || "").join("").trim() || "...";
}

async function sendTelegramMessage(botToken, chatId, text, replyMarkup, parseMode) {
  const payload = {
    chat_id: chatId,
    text: text.length > 4000 ? text.slice(0, 4000) : text,
  };
  if (replyMarkup) payload.reply_markup = replyMarkup;
  if (parseMode) payload.parse_mode = parseMode;

  await fetch(`https://api.telegram.org/bot${botToken}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

async function editTelegramMessage(botToken, chatId, messageId, text, parseMode) {
  const payload = {
    chat_id: chatId,
    message_id: messageId,
    text: text.length > 4000 ? text.slice(0, 4000) : text,
  };
  if (parseMode) payload.parse_mode = parseMode;

  await fetch(`https://api.telegram.org/bot${botToken}/editMessageText`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

async function answerCallbackQuery(botToken, callbackQueryId) {
  await fetch(`https://api.telegram.org/bot${botToken}/answerCallbackQuery`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ callback_query_id: callbackQueryId }),
  });
}

async function sendTelegramChatAction(botToken, chatId, action) {
  await fetch(`https://api.telegram.org/bot${botToken}/sendChatAction`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, action }),
  });
}
