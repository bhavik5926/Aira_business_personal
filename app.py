import base64
import os
import re
import tempfile
import time
import urllib.parse
import uuid
import edge_tts
import httpx
from fastapi import FastAPI, Request
from gtts import gTTS

app = FastAPI()

BOT_NAME = "Aira"
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
ALLOWED_CHAT_ID = str(os.getenv("ALLOWED_CHAT_ID", "")).strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
APPS_SCRIPT_WEBHOOK = os.getenv("APPS_SCRIPT_WEBHOOK", "").strip()

# Female voice defaults (Render Env se AIRA_VOICE_RATE=+20% set kar sakte hain)
AIRA_VOICE = os.getenv("AIRA_VOICE", "hi-IN-SwaraNeural").strip()
AIRA_VOICE_RATE = os.getenv("AIRA_VOICE_RATE", "+20%").strip()
AIRA_VOICE_PITCH = os.getenv("AIRA_VOICE_PITCH", "+2Hz").strip()

MEMORY_TTL_SECONDS = 24 * 60 * 60  # 1 din (24 hours)
MAX_MEMORY_TURNS = 10

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

PENDING_DRAFTS = {}
LAST_DRAFT_BY_CHAT = {}
VOICE_CACHE = {}
CHAT_MEMORY = {}  # chat_id -> list of {"role": "user"|"model", "text": str, "ts": float}

QUICK_MENU_MARKUP = {
    "keyboard": [
        [{"text": "📊 Morning Brief"}, {"text": "📝 Pending Tasks"}],
        [{"text": "💰 Today Expense"}, {"text": "📈 Trading Log"}],
    ],
    "resize_keyboard": True,
}

SYSTEM_PROMPT = f"""
Tum {BOT_NAME} ho — Sir ki smart, warm, aesthetic personal AI assistant.
Hamesha "Sir" bolkar baat karo. Hinglish mein clear, natural aur complete jawab do.
Pichhle 24 hours ke context ko dhyan mein rakho agar Sir follow-up ya edit poochein.
Jab Google Search, image, ya PDF ka data mile, uske key numbers, levels, errors, specs ya dates zaroor include karo aur end mein main takeaway do.

Tumhari Core Skills:
1. Live Research & Search: Market news (MNQ, MGC, macro events), general facts, prices, comparisons — live search se verify karke batao.
2. Vision & PDF Analysis: Charts (MNQ/MGC), code/log errors, invoices, quotations, PDF datasheets analyze karke actionable next step do.
3. Trading Pro Copilot: Futures (MNQ/MGC), risk-reward, max daily loss, funded account discipline, position sizing, aur post-trade review.
4. Business & Brotek Assistant: Quotations, follow-ups, email drafts, WhatsApp drafts, aur error detection.
5. Task, Expense & Memory Management: Notes/Tasks create, edit, complete, expense tracking, aur reminders.

Safety rule: Email send ya external message bina Sir ke explicit Approve ke kabhi mat karo.
"""


def gemini_generate_url() -> str:
    return (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )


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
    lines = []
    for m in items[-8:]:
        who = "Sir" if m["role"] == "user" else BOT_NAME
        lines.append(f"{who}: {m['text']}")
    return "Recent 24h Context:\n" + "\n".join(lines) + "\n\n"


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
        if low.startswith("subject:") or low in ("***", "---"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {
        "status": "ok",
        "assistant": BOT_NAME,
        "model": GEMINI_MODEL,
        "voice": AIRA_VOICE,
        "rate": AIRA_VOICE_RATE,
        "memory_ttl_hours": 24,
    }


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {
        "status": "ok",
        "assistant": BOT_NAME,
        "model": GEMINI_MODEL,
        "voice": AIRA_VOICE,
        "rate": AIRA_VOICE_RATE,
        "memory_ttl_hours": 24,
    }


@app.post("/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()

    # 1. Inline Callback Buttons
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
            if draft:
                channel = draft.get("channel", "email")
                if channel == "whatsapp":
                    wa_url = build_whatsapp_link(
                        strip_draft_wrapper(draft.get("body", "")),
                        draft.get("phone", ""),
                    )
                    await sync_to_sheet("whatsapp_draft_approved", draft)
                    await send_whatsapp_ready(
                        chat_id,
                        f"{BOT_NAME}: Approved Sir! Neeche button se WhatsApp open karke bhej dein.",
                        wa_url,
                    )
                else:
                    await sync_to_sheet("send_email", draft)
                    await send_text(
                        chat_id,
                        f"{BOT_NAME}: Approved! Email send ke liye bhej diya hai, Sir.\n\n"
                        f"To: {draft.get('to') or '(Sheet mein check karein)'}\n"
                        f"Subject: {draft.get('subject')}",
                    )
            else:
                await send_text(chat_id, f"{BOT_NAME}: Ye draft expire ho gaya hai, Sir.")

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

    # 2. Photo / Screenshot input
    if "photo" in msg:
        file_id = msg["photo"][-1]["file_id"]
        caption = (msg.get("caption") or "").strip()
        media_bytes = await download_telegram_file(file_id)
        user_prompt = caption or (
            "Is screenshot/photo ko carefully analyze karo. Important details, numbers, errors ya "
            "key takeaways Hinglish mein point-by-point batao aur next best action suggest karo."
        )
        append_memory(chat_id, "user", f"[Photo] {user_prompt}")
        reply = await ask_gemini_media(media_bytes, user_prompt, mime_type="image/jpeg", chat_id=chat_id)
        append_memory(chat_id, "model", reply)
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice=False)
        return {"ok": True}

    # 3. Document input (PDF or Image)
    if "document" in msg:
        doc = msg["document"]
        file_id = doc["file_id"]
        mime_type = (doc.get("mime_type") or "").lower()
        file_name = doc.get("file_name") or "document"
        caption = (msg.get("caption") or "").strip()

        if mime_type.startswith("image/") or mime_type == "application/pdf" or file_name.lower().endswith(".pdf"):
            actual_mime = "application/pdf" if file_name.lower().endswith(".pdf") else (mime_type or "image/png")
            media_bytes = await download_telegram_file(file_id)
            user_prompt = caption or (
                f"Is {file_name} ko carefully read aur analyze karo. Specs, flange/line size, prices, "
                "dates, totals, ya key points Hinglish mein summarize karo aur next action do."
            )
            append_memory(chat_id, "user", f"[{file_name}] {user_prompt}")
            reply = await ask_gemini_media(media_bytes, user_prompt, mime_type=actual_mime, chat_id=chat_id)
            append_memory(chat_id, "model", reply)
            await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice=False)
            return {"ok": True}

    # 4. Voice Note input
    if "voice" in msg:
        file_id = msg["voice"]["file_id"]
        audio_bytes = await download_telegram_file(file_id)
        user_text = await transcribe_with_gemini(audio_bytes)
        if not user_text:
            await send_text(
                chat_id,
                f"{BOT_NAME}: Sir, voice note clearly samajh nahi aaya — ek baar phir bolenge?",
            )
            return {"ok": True}
        await send_text(chat_id, f'Aapne kaha: "{user_text}"')
        await process_command(chat_id, user_text, reply_with_voice=True)
        return {"ok": True}

    # 5. Text input
    text = (msg.get("text") or "").strip()
    if text:
        want_voice = text.lower().startswith("voice:")
        clean_text = text[6:].strip() if want_voice else text
        await process_command(chat_id, clean_text, reply_with_voice=want_voice)

    return {"ok": True}


async def process_command(chat_id: str, text: str, reply_with_voice: bool = False):
    lower = text.lower().strip()

    # Quick Menu Shortcuts
    if lower in ("/start", "start", "menu"):
        greeting = (
            f"{BOT_NAME}: Namaste Sir! Main ready hoon — 24h memory, Live Search, "
            "Photo & PDF analysis, crisp female voice summaries, Expense/Trade/Task sync, "
            "aur Email + WhatsApp draft approval sab on hai."
        )
        await send_reply_with_listen(chat_id, greeting, reply_with_voice, show_menu=True)
        return

    if "morning brief" in lower:
        await sync_to_sheet("get_summary", {"type": "morning_brief"})
        reply = await ask_gemini(
            "Aaj ka crisp morning brief framing do: MNQ/MGC risk discipline, Brotek follow-up check, "
            "aur personal tasks ka focus summary.",
            use_search=True,
            chat_id=chat_id,
        )
        append_memory(chat_id, "user", text)
        append_memory(chat_id, "model", reply)
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice)
        return

    if "pending tasks" in lower:
        await sync_to_sheet("get_summary", {"type": "pending_tasks"})
        await send_reply_with_listen(
            chat_id,
            f"{BOT_NAME}: Sir, Sheet se pending tasks sync request bhej di hai. "
            "Naya task jodne ke liye `task: ...` ya `business: ...` likhein.",
            reply_with_voice,
        )
        return

    if "today expense" in lower:
        await sync_to_sheet("get_summary", {"type": "today_expense"})
        await send_reply_with_listen(
            chat_id,
            f"{BOT_NAME}: Sir, aaj ke expenses ka sync request bhej diya hai. "
            "Entry ke liye `expense: 450 petrol` likhein.",
            reply_with_voice,
        )
        return

    if "trading log" in lower:
        await sync_to_sheet("get_summary", {"type": "trading_log"})
        await send_reply_with_listen(
            chat_id,
            f"{BOT_NAME}: Sir, trading log summary sync kar di hai. "
            "Trade jodne ke liye `log: MNQ long +180 rule followed` likhein.",
            reply_with_voice,
        )
        return

    # Edit existing pending draft
    active_draft_id = LAST_DRAFT_BY_CHAT.get(chat_id)
    if active_draft_id and active_draft_id in PENDING_DRAFTS and any(
        k in lower for k in ["subject", "edit", "badlo", "change", "jodo", "add", "naam", "last me", "neeche"]
    ):
        prev = PENDING_DRAFTS[active_draft_id]
        updated_body = await ask_gemini(
            "Is draft ko Sir ke instruction ke mutabik update karo. Clean format rakho.\n\n"
            f"Purana Draft:\n{prev['body']}\n\nInstruction: {text}",
            use_search=False,
            chat_id=chat_id,
        )
        phone = extract_phone(text) or prev.get("phone", "")
        subject_line = prev.get("subject", "Follow-up")
        for line in updated_body.splitlines():
            if line.lower().startswith("subject:"):
                subject_line = line.split(":", 1)[1].strip()
                break

        prev["body"] = updated_body
        prev["subject"] = subject_line
        prev["phone"] = phone
        if any(k in lower for k in ["whatsapp", "wa ", "wp "]):
            prev["channel"] = "whatsapp"

        wa_url = build_whatsapp_link(strip_draft_wrapper(updated_body), phone)
        append_memory(chat_id, "user", text)
        append_memory(chat_id, "model", updated_body)
        await send_draft_buttons(
            chat_id,
            f"{BOT_NAME}: Draft update kar diya hai Sir:\n\n{updated_body}",
            active_draft_id,
            wa_url=wa_url,
        )
        if reply_with_voice:
            await send_voice(chat_id, "Sir, draft update ho gaya hai. Buttons se approve ya WhatsApp open kar lein.")
        return

    # Draft / Email / WhatsApp Approval Flow
    is_whatsapp = any(k in lower for k in ["whatsapp", "wa ", "wp ", "msg bhej", "message bhej"])
    is_email = any(k in lower for k in ["draft", "mail bhej", "email bhej", "reply kar", "email kar"])

    if is_whatsapp or is_email:
        channel = "whatsapp" if is_whatsapp else "email"
        phone = extract_phone(text)
        if channel == "whatsapp":
            draft_text = await ask_gemini(
                "Is request ke liye ek clean, natural WhatsApp message draft likho "
                "(bina extra markdown stars ke, seedha bhejne layak).\n"
                f"Request: {text}",
                use_search=False,
                chat_id=chat_id,
            )
            subject_line = "WhatsApp Message"
        else:
            draft_text = await ask_gemini(
                "Is request ke liye ek clean, professional email draft likho. "
                "Format: 'Subject: ...' aur neeche body.\n"
                f"Request: {text}",
                use_search=False,
                chat_id=chat_id,
            )
            subject_line = "Follow-up from Brotek Industries"
            for line in draft_text.splitlines():
                if line.lower().startswith("subject:"):
                    subject_line = line.split(":", 1)[1].strip()
                    break

        draft_id = str(uuid.uuid4())[:8]
        PENDING_DRAFTS[draft_id] = {
            "channel": channel,
            "to": "",
            "phone": phone,
            "subject": subject_line,
            "body": draft_text,
            "raw_request": text,
        }
        LAST_DRAFT_BY_CHAT[chat_id] = draft_id

        append_memory(chat_id, "user", text)
        append_memory(chat_id, "model", draft_text)
        wa_url = build_whatsapp_link(strip_draft_wrapper(draft_text), phone)
        await send_draft_buttons(
            chat_id,
            f"{BOT_NAME}: Maine ye {channel.upper()} draft ready kiya hai Sir:\n\n{draft_text}",
            draft_id,
            wa_url=wa_url,
        )
        if reply_with_voice:
            await send_voice(
                chat_id,
                "Sir, draft ready hai. Approve ya WhatsApp button se aage badh sakte hain.",
            )
        return

    # Expense Sync
    if lower.startswith(("expense:", "kharcha:")):
        await sync_to_sheet("expense_log", {"text": text, "amount": extract_amount(text)})

    # Trading Journal Sync
    if lower.startswith(("log:", "trade:")):
        await sync_to_sheet("trading_log", {"text": text})

    # Task / Reminder / Business Follow-up / Note Sync
    if lower.startswith((
        "business:", "followup:", "personal:", "b:", "p:",
        "task:", "reminder:", "edit:", "done:",
    )):
        await sync_to_sheet("task_or_note", {"text": text})

    reply = await ask_gemini(text, use_search=True, chat_id=chat_id)
    append_memory(chat_id, "user", text)
    append_memory(chat_id, "model", reply)
    await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice)


async def ask_gemini(prompt: str, use_search: bool = True, chat_id: str = "") -> str:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY missing hai Sir."
    mem_block = format_memory_block(chat_id) if chat_id else ""
    payload = {
        "contents": [{
            "role": "user",
            "parts": [{"text": f"{SYSTEM_PROMPT}\n\n{mem_block}Sir: {prompt}"}],
        }],
        "generationConfig": {
            "maxOutputTokens": 2048,
            "temperature": 0.6,
        },
    }
    if use_search:
        payload["tools"] = [{"google_search": {}}]

    try:
        async with httpx.AsyncClient(timeout=45) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            if "error" in data:
                if use_search:
                    return await ask_gemini(prompt, use_search=False, chat_id=chat_id)
                err = data["error"]
                return f"Gemini error ({err.get('code')}): {err.get('message')}"
            parts = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [])
            )
            full_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            return full_text or "Main sun rahi hoon Sir, par abhi response generate nahi ho paaya."
    except Exception as exc:
        return f"Request error: {exc}"


async def ask_gemini_media(
    media_bytes: bytes,
    prompt: str,
    mime_type: str = "image/jpeg",
    chat_id: str = "",
) -> str:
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
        "generationConfig": {
            "maxOutputTokens": 2048,
            "temperature": 0.4,
        },
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            if "error" in data:
                err = data["error"]
                return f"Gemini media error ({err.get('code')}): {err.get('message')}"
            parts = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [])
            )
            full_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            return full_text or "Sir, file dekh liya par clear response generate nahi ho paaya."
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
                {
                    "text": (
                        "Sirf is audio ka exact transcription (Hinglish/Hindi/English jo bola gaya hai) likho. "
                        "Extra commentary mat do."
                    )
                },
                {"inline_data": {"mime_type": "audio/ogg", "data": b64}},
            ],
        }]
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            return (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
    except Exception:
        return ""


async def download_telegram_file(file_id: str) -> bytes:
    async with httpx.AsyncClient(timeout=30) as client:
        info = (await client.get(f"{TG_API}/getFile", params={"file_id": file_id})).json()
        file_path = info["result"]["file_path"]
        media = await client.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
        )
        return media.content


def split_chunks(text: str, limit: int = 3800):
    return [text[i : i + limit] for i in range(0, len(text), limit)] or [text]


def clean_for_speech(text: str) -> str:
    cleaned = re.sub(r"[*_`#>-]+", " ", text)
    cleaned = re.sub(r"\[[^\]]+\]\([^\)]+\)", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:1800]


async def send_text(chat_id: str, text: str):
    async with httpx.AsyncClient(timeout=20) as client:
        for chunk in split_chunks(text):
            await client.post(f"{TG_API}/sendMessage", json={"chat_id": chat_id, "text": chunk})


async def send_whatsapp_ready(chat_id: str, text: str, wa_url: str):
    markup = {"inline_keyboard": [[{"text": "📲 Open WhatsApp", "url": wa_url}]]}
    async with httpx.AsyncClient(timeout=20) as client:
        await client.post(
            f"{TG_API}/sendMessage",
            json={"chat_id": chat_id, "text": text, "reply_markup": markup},
        )


async def send_reply_with_listen(
    chat_id: str,
    text: str,
    reply_with_voice: bool = False,
    show_menu: bool = False,
):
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
            await client.post(
                f"{TG_API}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": "Quick Menu ready hai Sir:",
                    "reply_markup": QUICK_MENU_MARKUP,
                },
            )

    if reply_with_voice:
        await send_voice(chat_id, text)


async def send_draft_buttons(chat_id: str, text: str, draft_id: str, wa_url: str = ""):
    row1 = [
        {"text": "✅ Approve & Send", "callback_data": f"approve:{draft_id}"},
        {"text": "❌ Cancel", "callback_data": f"cancel:{draft_id}"},
    ]
    keyboard = [row1]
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
            "Is message ka crisp Hinglish voice summary banao jo 30-45 second mein suna ja sake. "
            "Saari IMPORTANT details zaroor rakhna: exact numbers, price levels, dates, errors, "
            "main bias/conclusion, aur next action. Markdown, bullets, emojis mat likho — seedha natural spoken style mein likho:\n\n"
            + spoken[:3200],
            use_search=False,
        )
    spoken = clean_for_speech(spoken)

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as fp:
        path = fp.name

    try:
        try:
            communicate = edge_tts.Communicate(
                text=spoken,
                voice=AIRA_VOICE,
                rate=AIRA_VOICE_RATE,
                pitch=AIRA_VOICE_PITCH,
            )
            await communicate.save(path)
        except Exception:
            tts = gTTS(text=spoken, lang="hi", slow=False)
            tts.save(path)

        async with httpx.AsyncClient(timeout=45) as client:
            with open(path, "rb") as f:
                await client.post(
                    f"{TG_API}/sendVoice",
                    data={"chat_id": chat_id},
                    files={"voice": ("aira.mp3", f, "audio/mpeg")},
                )
    finally:
        if os.path.exists(path):
            os.remove(path)


async def sync_to_sheet(action: str, payload: dict):
    if not APPS_SCRIPT_WEBHOOK:
        return
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            await client.post(APPS_SCRIPT_WEBHOOK, json={"action": action, "data": payload})
    except Exception:
        pass
