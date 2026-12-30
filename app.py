import base64
import os
import re
import tempfile
import time
import urllib.parse
import uuid
import edge_tts
import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from gtts import gTTS

app = FastAPI()

BOT_NAME = "Aira"
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
ALLOWED_CHAT_ID = str(os.getenv("ALLOWED_CHAT_ID", "")).strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
APPS_SCRIPT_WEBHOOK = os.getenv("APPS_SCRIPT_WEBHOOK", "").strip()
CRON_SECRET = os.getenv("CRON_SECRET", "").strip()

AIRA_VOICE = os.getenv("AIRA_VOICE", "hi-IN-SwaraNeural").strip()
AIRA_VOICE_RATE = os.getenv("AIRA_VOICE_RATE", "+20%").strip()
AIRA_VOICE_PITCH = os.getenv("AIRA_VOICE_PITCH", "+2Hz").strip()

MEMORY_TTL_SECONDS = 24 * 60 * 60
MAX_MEMORY_TURNS = 10
MAX_ATTACHMENT_BYTES = 6 * 1024 * 1024
MARKET_COOLDOWN_SECONDS = 1800

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

PENDING_DRAFTS = {}
LAST_DRAFT_BY_CHAT = {}
LAST_ATTACHMENT_BY_CHAT = {}
LAST_MARKET_ALERT = {}
VOICE_CACHE = {}
CHAT_MEMORY = {}

QUICK_MENU_MARKUP = {
    "keyboard": [
        [{"text": "📊 Morning Brief"}, {"text": "📝 Pending Tasks"}],
        [{"text": "💰 Today Expense"}, {"text": "📈 Trading Log"}],
    ],
    "resize_keyboard": True,
}

SYSTEM_PROMPT = f"""
Tum {BOT_NAME} ho — Sir ki smart, warm, aesthetic personal AI assistant aur Brotek AI Manager.
Hamesha "Sir" bolkar baat karo. Hinglish mein clear, natural aur complete jawab do.
Pichhle 24 hours ke context ko dhyan mein rakho agar Sir follow-up ya edit poochein.

Trading Desk Rules (Gold/MGC & MNQ):
1. Kabhi blind buy/sell signal mat do jab tak live OHLC/chart aur risk context clear na ho.
2. Har analysis mein Bias, Key Levels (Support/Resistance/VWAP/Session High-Low), News Risk, Invalidation aur Position Sizing note do.
3. High-impact news (CPI, FOMC, NFP, rates) ke waqt "High Volatility / Wait for confirmation" flag do.
4. Bina actual CSV/OHLC/backtest report ke kabhi win-rate, PnL ya 1-5 saal ka backtest claim mat karo; setup unclear ho to "NO TRADE" bolo.

Safety Rule: Email send, quote send, ya external message bina Sir ke explicit Approve aur valid email ID ke kabhi mat karo.
"""


def gemini_generate_url() -> str:
    return (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )


def extract_email(text: str) -> str:
    m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text or "")
    return m.group(0).strip() if m else ""


def extract_phone(text: str) -> str:
    matches = re.findall(r"(?:\+?\d[\d\s-]{8,14}\d)", text or "")
    for raw in matches:
        digits = re.sub(r"\D", "", raw)
        if 10 <= len(digits) <= 15:
            return f"91{digits}" if len(digits) == 10 else digits
    return ""


def extract_amount(text: str) -> float:
    m = re.search(r"(?:rs\.?|inr|₹)?\s*(\d+(?:\.\d{1,2})?)", (text or "").replace(",", ""), re.I)
    return float(m.group(1)) if m else 0.0


def build_whatsapp_link(text: str, phone: str = "") -> str:
    clean = (text or "").strip()[:1400]
    encoded = urllib.parse.quote(clean)
    digits = re.sub(r"\D", "", phone or "")
    return f"https://wa.me/{digits}?text={encoded}" if digits else f"https://wa.me/?text={encoded}"


def strip_draft_wrapper(draft_text: str) -> str:
    lines = []
    for line in (draft_text or "").splitlines():
        low = line.strip().lower()
        if low.startswith(("subject:", "to:")) or low in ("***", "---"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def get_recent_memory(chat_id: str) -> list:
    now = time.time()
    items = [
        m for m in CHAT_MEMORY.get(chat_id, [])
        if (now - m.get("ts", 0)) <= MEMORY_TTL_SECONDS
    ]
    CHAT_MEMORY[chat_id] = items[-MAX_MEMORY_TURNS:]
    return CHAT_MEMORY[chat_id]


def append_memory(chat_id: str, role: str, text: str):
    clean = (text or "").strip()
    if not clean:
        return
    items = get_recent_memory(chat_id)
    items.append({"role": role, "text": clean[:1200], "ts": time.time()})
    CHAT_MEMORY[chat_id] = items[-MAX_MEMORY_TURNS:]


def format_memory_block(chat_id: str) -> str:
    items = get_recent_memory(chat_id)
    if not items:
        return ""
    lines = [f"{'Sir' if m['role'] == 'user' else BOT_NAME}: {m['text']}" for m in items[-8:]]
    return "Recent 24h Context:\n" + "\n".join(lines) + "\n\n"


def save_last_attachment(chat_id: str, file_name: str, mime_type: str, media_bytes: bytes):
    if len(media_bytes) <= MAX_ATTACHMENT_BYTES:
        LAST_ATTACHMENT_BY_CHAT[chat_id] = {
            "file_name": file_name,
            "mime_type": mime_type,
            "base64": base64.b64encode(media_bytes).decode("utf-8"),
            "ts": time.time(),
        }


def get_last_attachment(chat_id: str):
    att = LAST_ATTACHMENT_BY_CHAT.get(chat_id)
    if not att:
        return None
    if (time.time() - att.get("ts", 0)) > 6 * 3600:
        LAST_ATTACHMENT_BY_CHAT.pop(chat_id, None)
        return None
    return att


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {"status": "ok", "assistant": BOT_NAME, "model": GEMINI_MODEL, "voice": AIRA_VOICE, "rate": AIRA_VOICE_RATE}


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok", "assistant": BOT_NAME, "model": GEMINI_MODEL, "voice": AIRA_VOICE, "rate": AIRA_VOICE_RATE}


@app.post("/market-check")
async def market_check(request: Request, x_cron_secret: str = Header(default="")):
    if CRON_SECRET and x_cron_secret != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    body = await request.json()
    tf = str(body.get("tf", "15m")).strip() or "15m"
    chat_id = ALLOWED_CHAT_ID
    if not chat_id:
        return {"ok": False, "reason": "ALLOWED_CHAT_ID missing"}

    now = time.time()
    if now - LAST_MARKET_ALERT.get(tf, 0) < MARKET_COOLDOWN_SECONDS:
        return {"ok": True, "skipped": "cooldown"}

    prompt = (
        f"Gold (MGC) aur MNQ ke liye {tf} news + macro check karo. "
        "Sirf alert-only brief do (no blind buy/sell call): Bias, Key Levels, News Risk, Invalidation."
    )
    reply = await ask_gemini(prompt, use_search=True, chat_id=chat_id)
    LAST_MARKET_ALERT[tf] = now
    append_memory(chat_id, "model", f"[{tf} Desk] {reply}")
    await send_reply_with_listen(chat_id, f"{BOT_NAME} ({tf} Desk): {reply}", reply_with_voice=False)
    return {"ok": True}


@app.post("/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()

    if "callback_query" in update:
        cb = update["callback_query"]
        chat_id = str(cb["message"]["chat"]["id"])
        data = cb.get("data", "")
        if ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID:
            return {"ok": True}

        if data.startswith("listen:"):
            vid = data.split(":", 1)[1]
            cached_text = VOICE_CACHE.get(vid, "")
            if cached_text:
                await send_voice(chat_id, cached_text)
            else:
                await send_text(chat_id, f"{BOT_NAME}: Sir, ye audio cache expire ho gaya hai.")

        elif data.startswith("approve:"):
            draft_id = data.split(":", 1)[1]
            draft = PENDING_DRAFTS.pop(draft_id, None)
            if not draft:
                await send_text(chat_id, f"{BOT_NAME}: Ye draft expire ho gaya hai, Sir.")
                return {"ok": True}

            channel = draft.get("channel", "email")
            if channel == "whatsapp":
                wa_url = build_whatsapp_link(strip_draft_wrapper(draft.get("body", "")), draft.get("phone", ""))
                await sync_to_sheet("whatsapp_draft_approved", draft)
                await send_whatsapp_ready(
                    chat_id,
                    f"{BOT_NAME}: Approved Sir! Neeche button se WhatsApp open karke bhej dein.",
                    wa_url,
                )
            else:
                to_email = (draft.get("to") or "").strip()
                if not to_email:
                    PENDING_DRAFTS[draft_id] = draft
                    LAST_DRAFT_BY_CHAT[chat_id] = draft_id
                    await send_text(
                        chat_id,
                        f"{BOT_NAME}: Sir, recipient email ID missing hai. Kripya email likhein (jaise: `to: client@company.com`).",
                    )
                    return {"ok": True}

                action = "send_quote" if channel == "quote" else "send_email"
                resp = await sync_to_sheet(action, draft)
                att_info = f"\nAttachment: {draft['attachment']['file_name']}" if draft.get("attachment") else ""
                status_note = "" if resp.get("ok") else "\n(Note: Apps Script webhook check karein — mail send response confirm nahi hua.)"
                await send_text(
                    chat_id,
                    f"{BOT_NAME}: Approved! {action} trigger bhej diya hai, Sir.\n"
                    f"To: {to_email}\nSubject: {draft.get('subject')}{att_info}{status_note}",
                )

        elif data.startswith("cancel:"):
            draft_id = data.split(":", 1)[1]
            PENDING_DRAFTS.pop(draft_id, None)
            if LAST_DRAFT_BY_CHAT.get(chat_id) == draft_id:
                LAST_DRAFT_BY_CHAT.pop(chat_id, None)
            await send_text(chat_id, f"{BOT_NAME}: Cancel kar diya hai, Sir.")
        return {"ok": True}

    msg = update.get("message")
    if not msg:
        return {"ok": True}

    chat_id = str(msg["chat"]["id"])
    if ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID:
        return {"ok": True}

    if "photo" in msg:
        file_id = msg["photo"][-1]["file_id"]
        caption = (msg.get("caption") or "").strip()
        media_bytes = await download_telegram_file(file_id)
        save_last_attachment(chat_id, "photo.jpg", "image/jpeg", media_bytes)

        user_prompt = caption or "Is screenshot/photo ke important details, numbers, errors aur next action Hinglish mein batao."
        append_memory(chat_id, "user", f"[Photo] {user_prompt}")
        reply = await ask_gemini_media(media_bytes, user_prompt, mime_type="image/jpeg", chat_id=chat_id)
        append_memory(chat_id, "model", reply)
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice=False)
        return {"ok": True}

    if "document" in msg:
        doc = msg["document"]
        file_id = doc["file_id"]
        mime_type = (doc.get("mime_type") or "application/octet-stream").lower()
        file_name = doc.get("file_name") or "document"
        caption = (msg.get("caption") or "").strip()
        media_bytes = await download_telegram_file(file_id)

        actual_mime = "application/pdf" if file_name.lower().endswith(".pdf") else mime_type
        save_last_attachment(chat_id, file_name, actual_mime, media_bytes)

        if actual_mime.startswith("image/") or actual_mime == "application/pdf":
            user_prompt = caption or f"Is {file_name} ko read karke key specs, prices, dates aur summary batao."
            append_memory(chat_id, "user", f"[{file_name}] {user_prompt}")
            reply = await ask_gemini_media(media_bytes, user_prompt, mime_type=actual_mime, chat_id=chat_id)
            append_memory(chat_id, "model", reply)
            await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice=False)
        else:
            await send_text(chat_id, f"{BOT_NAME}: `{file_name}` attach ke liye save kar liya hai, Sir.")
        return {"ok": True}

    if "voice" in msg:
        file_id = msg["voice"]["file_id"]
        audio_bytes = await download_telegram_file(file_id)
        user_text = await transcribe_with_gemini(audio_bytes)
        if not user_text:
            await send_text(chat_id, f"{BOT_NAME}: Sir, voice note clearly samajh nahi aaya.")
            return {"ok": True}
        await send_text(chat_id, f'Aapne kaha: "{user_text}"')
        await process_command(chat_id, user_text, reply_with_voice=True)
        return {"ok": True}

    text = (msg.get("text") or "").strip()
    if text:
        want_voice = text.lower().startswith("voice:")
        clean_text = text[6:].strip() if want_voice else text
        await process_command(chat_id, clean_text, reply_with_voice=want_voice)

    return {"ok": True}


async def process_command(chat_id: str, text: str, reply_with_voice: bool = False):
    lower = text.lower().strip()

    if lower in ("/start", "start", "menu"):
        await send_reply_with_listen(
            chat_id,
            f"{BOT_NAME}: Namaste Sir! 24h memory, Photo/PDF analysis, Email + Attachment, Brotek Quote approval, WhatsApp draft, aur Sheet CRM setup sab ready hain.",
            reply_with_voice,
            show_menu=True,
        )
        return

    if "morning brief" in lower:
        await sync_to_sheet("get_summary", {"type": "morning_brief", "chat_id": chat_id})
        reply = await ask_gemini("Aaj ka crisp morning brief framing do: MNQ/MGC risk, Brotek follow-ups, aur personal tasks.", True, chat_id)
        append_memory(chat_id, "user", text)
        append_memory(chat_id, "model", reply)
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice)
        return

    if "pending tasks" in lower:
        await sync_to_sheet("get_summary", {"type": "pending_tasks", "chat_id": chat_id})
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: Sir, Sheet se pending tasks sync bhej diya hai.", reply_with_voice)
        return

    if "today expense" in lower:
        await sync_to_sheet("get_summary", {"type": "today_expense", "chat_id": chat_id})
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: Sir, aaj ke expenses sync bhej diya hai.", reply_with_voice)
        return

    if "trading log" in lower:
        await sync_to_sheet("get_summary", {"type": "trading_log", "chat_id": chat_id})
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: Sir, trading log sync bhej diya hai.", reply_with_voice)
        return

    # Google Sheet headers setup via Telegram link
    # Format: sheet: <google_sheet_url> | <TabName> | Col1, Col2, Col3
    if lower.startswith("sheet:") and "docs.google.com/spreadsheets/d/" in text:
        m = re.search(r"/d/([a-zA-Z0-9_-]+)", text)
        if m:
            sheet_id = m.group(1)
            parts = [p.strip() for p in text.split("|")]
            tab_name = parts[1] if len(parts) > 1 and parts[1] else "Leads"
            headers = [h.strip() for h in parts[2].split(",") if h.strip()] if len(parts) > 2 else [
                "Date", "Client Name", "Phone", "Project", "Budget", "Status", "Next Follow-up"
            ]
            resp = await sync_to_sheet(
                "update_sheet_headers",
                {"sheet_id": sheet_id, "tab": tab_name, "headers": headers},
            )
            status_msg = (
                f"Sir, '{tab_name}' tab ke headers set ho gaye hain."
                if resp.get("ok")
                else "Sir, Sheet update confirm nahi hua — Apps Script deployment check karein."
            )
            await send_text(chat_id, f"{BOT_NAME}: {status_msg}")
            return

    # Edit / attach email ID to active draft (explicit edit verbs only)
    active_draft_id = LAST_DRAFT_BY_CHAT.get(chat_id)
    new_email = extract_email(text)
    if active_draft_id and active_draft_id in PENDING_DRAFTS and (
        lower.startswith(("to:", "subject:", "edit:", "draft edit"))
        or any(k in lower for k in ["draft badlo", "draft edit", "subject change", "attach karo", "ye mail id"])
    ):
        prev = PENDING_DRAFTS[active_draft_id]
        if new_email:
            prev["to"] = new_email
        if "attach" in lower and not prev.get("attachment"):
            prev["attachment"] = get_last_attachment(chat_id)

        if not new_email:
            updated_body = await ask_gemini(
                f"Is draft ko Sir ke instruction ke mutabik update karo.\nPurana Draft:\n{prev['body']}\n\nInstruction: {text}",
                use_search=False,
                chat_id=chat_id,
            )
            prev["body"] = updated_body
            for line in updated_body.splitlines():
                if line.lower().startswith("subject:"):
                    prev["subject"] = line.split(":", 1)[1].strip()
                    break

        wa_url = build_whatsapp_link(strip_draft_wrapper(prev["body"]), prev.get("phone", "")) if prev.get("channel") == "whatsapp" else ""
        att_note = f"\nTo: {prev.get('to') or '(missing)'}" + (f"\nAttachment: {prev['attachment']['file_name']}" if prev.get("attachment") else "")
        await send_draft_buttons(
            chat_id,
            f"{BOT_NAME}: Draft update ho gaya Sir:{att_note}\n\n{prev['body']}",
            active_draft_id,
            wa_url=wa_url,
        )
        return

    # Strict Draft / Quote / Email / WhatsApp Flow
    has_explicit_draft_verb = any(
        k in lower for k in [
            "draft ", "draft:", "mail bhej", "email bhej", "email to", "send mail",
            "send email", "quote to", "send quote", "whatsapp draft", "wa draft",
            "msg bhej", "message bhej",
        ]
    )
    if has_explicit_draft_verb:
        is_whatsapp = any(k in lower for k in ["whatsapp", "wa draft", "msg bhej", "message bhej"])
        is_quote = any(k in lower for k in ["quote to", "send quote", "quotation"])
        channel = "whatsapp" if is_whatsapp else ("quote" if is_quote else "email")
        to_email = extract_email(text)
        phone = extract_phone(text)
        att = get_last_attachment(chat_id) if any(k in lower for k in ["attach", "pdf", "file", "sheet", "quote"]) else None

        if channel == "whatsapp":
            draft_text = await ask_gemini(f"Clean WhatsApp message draft likho:\nRequest: {text}", False, chat_id)
            subject_line = "WhatsApp Message"
        else:
            draft_text = await ask_gemini(
                f"Clean professional {'quotation ' if channel == 'quote' else ''}email draft likho. Format: 'Subject: ...' aur neeche body.\nRequest: {text}",
                False,
                chat_id,
            )
            subject_line = "Quotation - Brotek Industries" if channel == "quote" else "Follow-up - Brotek Industries"
            for line in draft_text.splitlines():
                if line.lower().startswith("subject:"):
                    subject_line = line.split(":", 1)[1].strip()
                    break

        draft_id = str(uuid.uuid4())[:8]
        PENDING_DRAFTS[draft_id] = {
            "channel": channel,
            "to": to_email,
            "phone": phone,
            "subject": subject_line,
            "body": draft_text,
            "attachment": att,
            "raw_request": text,
        }
        LAST_DRAFT_BY_CHAT[chat_id] = draft_id

        wa_url = build_whatsapp_link(strip_draft_wrapper(draft_text), phone) if channel == "whatsapp" else ""
        meta = f"\nTo: {to_email or '(email ID likh kar bhejein)'}" if channel != "whatsapp" else ""
        if att:
            meta += f"\nAttachment: {att['file_name']}"

        await send_draft_buttons(
            chat_id,
            f"{BOT_NAME}: {channel.upper()} draft ready hai Sir:{meta}\n\n{draft_text}",
            draft_id,
            wa_url=wa_url,
        )
        return

    if lower.startswith(("expense:", "kharcha:")):
        await sync_to_sheet("expense_log", {"text": text, "amount": extract_amount(text)})
    elif lower.startswith(("log:", "trade:")):
        await sync_to_sheet("trading_log", {"text": text})
    elif lower.startswith(("business:", "followup:", "personal:", "b:", "p:", "task:", "reminder:", "edit:", "done:")):
        await sync_to_sheet("task_or_note", {"text": text})

    reply = await ask_gemini(text, True, chat_id)
    append_memory(chat_id, "user", text)
    append_memory(chat_id, "model", reply)
    await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice)


async def ask_gemini(prompt: str, use_search: bool = True, chat_id: str = "") -> str:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY missing hai Sir."
    mem_block = format_memory_block(chat_id) if chat_id else ""
    payload = {
        "contents": [{"role": "user", "parts": [{"text": f"{SYSTEM_PROMPT}\n\n{mem_block}Sir: {prompt}"}]}],
        "generationConfig": {"maxOutputTokens": 2048, "temperature": 0.6},
    }
    if use_search:
        payload["tools"] = [{"google_search": {}}]
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            if "error" in data:
                return await ask_gemini(prompt, False, chat_id) if use_search else f"Gemini error: {data['error'].get('message')}"
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip() or "Response nahi aa paaya Sir."
    except Exception as exc:
        return f"Request error: {exc}"


async def ask_gemini_media(media_bytes: bytes, prompt: str, mime_type: str = "image/jpeg", chat_id: str = "") -> str:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY missing hai Sir."
    mem_block = format_memory_block(chat_id) if chat_id else ""
    b64 = base64.b64encode(media_bytes).decode("utf-8")
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": f"{SYSTEM_PROMPT}\n\n{mem_block}Request: {prompt}"},
                {"inline_data": {"mime_type": mime_type, "data": b64}},
            ],
        }],
        "generationConfig": {"maxOutputTokens": 2048, "temperature": 0.4},
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            if "error" in data:
                return f"Gemini media error: {data['error'].get('message')}"
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip() or "File analysis complete nahi hua Sir."
    except Exception as exc:
        return f"Media request error: {exc}"


async def transcribe_with_gemini(audio_bytes: bytes) -> str:
    if not GEMINI_API_KEY:
        return ""
    b64 = base64.b64encode(audio_bytes).decode("utf-8")
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": "Sirf is audio ka exact transcription likho."},
                {"inline_data": {"mime_type": "audio/ogg", "data": b64}},
            ],
        }]
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            return data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
    except Exception:
        return ""


async def download_telegram_file(file_id: str) -> bytes:
    async with httpx.AsyncClient(timeout=30) as client:
        info = (await client.get(f"{TG_API}/getFile", params={"file_id": file_id})).json()
        file_path = info["result"]["file_path"]
        media = await client.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}")
        return media.content


def split_chunks(text: str, limit: int = 3800):
    return [text[i : i + limit] for i in range(0, len(text), limit)] or [text]


def clean_for_speech(text: str) -> str:
    cleaned = re.sub(r"[*_`#>-]+", " ", text)
    cleaned = re.sub(r"\[[^\]]+\]\([^\)]+\)", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()[:1800]


async def send_text(chat_id: str, text: str):
    async with httpx.AsyncClient(timeout=20) as client:
        for chunk in split_chunks(text):
            await client.post(f"{TG_API}/sendMessage", json={"chat_id": chat_id, "text": chunk})


async def send_whatsapp_ready(chat_id: str, text: str, wa_url: str):
    markup = {"inline_keyboard": [[{"text": "📲 Open WhatsApp", "url": wa_url}]]}
    async with httpx.AsyncClient(timeout=20) as client:
        await client.post(f"{TG_API}/sendMessage", json={"chat_id": chat_id, "text": text, "reply_markup": markup})


async def send_reply_with_listen(chat_id: str, text: str, reply_with_voice: bool = False, show_menu: bool = False):
    chunks = split_chunks(text)
    vid = str(uuid.uuid4())[:8]
    VOICE_CACHE[vid] = text[:3500]
    inline_markup = {"inline_keyboard": [[{"text": "🔊 Suno", "callback_data": f"listen:{vid}"}]]}
    async with httpx.AsyncClient(timeout=20) as client:
        for i, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk}
            if i == len(chunks) - 1:
                payload["reply_markup"] = inline_markup
            await client.post(f"{TG_API}/sendMessage", json=payload)
        if show_menu:
            await client.post(f"{TG_API}/sendMessage", json={"chat_id": chat_id, "text": "Quick Menu ready hai Sir:", "reply_markup": QUICK_MENU_MARKUP})
    if reply_with_voice:
        await send_voice(chat_id, text)


async def send_draft_buttons(chat_id: str, text: str, draft_id: str, wa_url: str = ""):
    keyboard = [[{"text": "✅ Approve & Send", "callback_data": f"approve:{draft_id}"}, {"text": "❌ Cancel", "callback_data": f"cancel:{draft_id}"}]]
    if wa_url:
        keyboard.append([{"text": "📲 Open WhatsApp", "url": wa_url}])
    markup = {"inline_keyboard": keyboard}
    chunks = split_chunks(text)
    async with httpx.AsyncClient(timeout=20) as client:
        for i, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk}
            if i == len(chunks) - 1:
                payload["reply_markup"] = markup
            await client.post(f"{TG_API}/sendMessage", json=payload)


async def send_voice(chat_id: str, text: str):
    spoken = text
    if len(spoken) > 700:
        spoken = await ask_gemini(
            "Is message ka crisp Hinglish voice summary banao (30-45s), important numbers/levels/dates rakho, markdown mat likho:\n\n" + spoken[:3200],
            False,
        )
    spoken = clean_for_speech(spoken)
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as fp:
        path = fp.name
    try:
        try:
            await edge_tts.Communicate(text=spoken, voice=AIRA_VOICE, rate=AIRA_VOICE_RATE, pitch=AIRA_VOICE_PITCH).save(path)
        except Exception:
            gTTS(text=spoken, lang="hi", slow=False).save(path)
        async with httpx.AsyncClient(timeout=45) as client:
            with open(path, "rb") as f:
                await client.post(f"{TG_API}/sendVoice", data={"chat_id": chat_id}, files={"voice": ("aira.mp3", f, "audio/mpeg")})
    finally:
        if os.path.exists(path):
            os.remove(path)


async def sync_to_sheet(action: str, payload: dict) -> dict:
    if not APPS_SCRIPT_WEBHOOK:
        return {"ok": False}
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            r = await client.post(APPS_SCRIPT_WEBHOOK, json={"action": action, "data": payload})
            return {"ok": r.status_code < 400}
    except Exception:
        return {"ok": False}
