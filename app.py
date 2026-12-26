import base64
import os
import re
import tempfile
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

# Female voice defaults (+30% crisp speed)
AIRA_VOICE = os.getenv("AIRA_VOICE", "hi-IN-SwaraNeural").strip()
AIRA_VOICE_RATE = os.getenv("AIRA_VOICE_RATE", "+30%").strip()
AIRA_VOICE_PITCH = os.getenv("AIRA_VOICE_PITCH", "+2Hz").strip()

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

PENDING_DRAFTS = {}
VOICE_CACHE = {}

SYSTEM_PROMPT = f"""
Tum {BOT_NAME} ho — Sir ki smart, warm, aesthetic personal AI assistant.
Hamesha "Sir" bolkar baat karo. Hinglish mein clear, natural aur complete jawab do.
Jab Google Search ya image/screenshot ka data mile, uske key numbers, levels, errors ya dates zaroor include karo aur end mein main takeaway do.

Tumhari Core Skills:
1. Live Research & Search: Market news (MNQ, MGC, macro events), general facts, prices, comparisons — live search se verify karke batao.
2. Vision & Screenshots: Charts (MNQ/MGC), code/log errors, invoices, quotations aur datasheets analyze karke actionable next step do.
3. Trading Pro Copilot: Futures (MNQ/MGC), risk-reward, max daily loss, funded account discipline, position sizing, aur post-trade review par sharp advice do.
4. Business & Brotek Assistant: Quotations, follow-ups, email drafts, aur error detection.
5. Task Management: Notes/Tasks create, edit, complete, ya organize karne mein help karo.

Safety rule: Email send ya permanent delete bina Sir ke explicit Approve ke kabhi mat karo.
"""


def gemini_generate_url() -> str:
    return (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {
        "status": "ok",
        "assistant": BOT_NAME,
        "model": GEMINI_MODEL,
        "voice": AIRA_VOICE,
        "rate": AIRA_VOICE_RATE,
    }


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {
        "status": "ok",
        "assistant": BOT_NAME,
        "model": GEMINI_MODEL,
        "voice": AIRA_VOICE,
        "rate": AIRA_VOICE_RATE,
    }


@app.post("/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()

    # 1. Handle Inline Buttons (Listen / Approve / Cancel)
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
        photo_list = msg["photo"]
        file_id = photo_list[-1]["file_id"]
        caption = (msg.get("caption") or "").strip()
        image_bytes = await download_telegram_file(file_id)

        user_prompt = caption or (
            "Is screenshot/photo ko carefully analyze karo. Important details, numbers, errors ya "
            "key takeaways Hinglish mein point-by-point batao aur next best action suggest karo."
        )
        reply = await ask_gemini_image(image_bytes, user_prompt, mime_type="image/jpeg")
        await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice=False)
        return {"ok": True}

    # 3. Image sent as Document
    if "document" in msg and (msg["document"].get("mime_type") or "").startswith("image/"):
        doc = msg["document"]
        file_id = doc["file_id"]
        mime_type = doc.get("mime_type", "image/png")
        caption = (msg.get("caption") or "").strip()
        image_bytes = await download_telegram_file(file_id)

        user_prompt = caption or (
            "Is image/document ko analyze karo aur saari important details, numbers aur next step batao."
        )
        reply = await ask_gemini_image(image_bytes, user_prompt, mime_type=mime_type)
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

    if lower in ("/start", "start"):
        greeting = (
            f"{BOT_NAME}: Namaste Sir! Main ready hoon — Live Google Search, "
            "screenshot/photo analysis, crisp female voice summaries, tasks/reminders, aur email draft approval sab on hai."
        )
        await send_reply_with_listen(chat_id, greeting, reply_with_voice)
        return

    # Draft / Email Approval Flow
    if any(k in lower for k in ["draft", "mail bhej", "email bhej", "reply kar", "email kar"]):
        draft_text = await ask_gemini(
            "Is request ke liye ek clean, professional email draft likho. "
            f"Format: 'Subject: ...' aur neeche body.\nRequest: {text}",
            use_search=False,
        )
        draft_id = str(uuid.uuid4())[:8]
        subject_line = "Follow-up from Brotek Industries"
        for line in draft_text.splitlines():
            if line.lower().startswith("subject:"):
                subject_line = line.split(":", 1)[1].strip()
                break

        PENDING_DRAFTS[draft_id] = {
            "to": "",
            "subject": subject_line,
            "body": draft_text,
            "raw_request": text,
        }

        await send_draft_buttons(
            chat_id,
            f"{BOT_NAME}: Maine ye draft ready kiya hai Sir. Approve karte hi send ho jayega:\n\n{draft_text}",
            draft_id,
        )
        if reply_with_voice:
            await send_voice(
                chat_id,
                "Sir, maine draft ready kar diya hai. Check karke Approve ya Cancel press karein.",
            )
        return

    # Task / Reminder / Note Sync
    if any(
        lower.startswith(p)
        for p in ("business:", "personal:", "b:", "p:", "task:", "reminder:", "edit:", "done:")
    ):
        await sync_to_sheet("task_or_note", {"text": text})

    reply = await ask_gemini(text, use_search=True)
    await send_reply_with_listen(chat_id, f"{BOT_NAME}: {reply}", reply_with_voice)


async def ask_gemini(prompt: str, use_search: bool = True) -> str:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY missing hai Sir."
    payload = {
        "contents": [{
            "role": "user",
            "parts": [{"text": f"{SYSTEM_PROMPT}\n\nSir: {prompt}"}],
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
                    return await ask_gemini(prompt, use_search=False)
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


async def ask_gemini_image(image_bytes: bytes, prompt: str, mime_type: str = "image/jpeg") -> str:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY missing hai Sir."
    b64 = base64.b64encode(image_bytes).decode("utf-8")
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": f"{SYSTEM_PROMPT}\n\nSir ne ye image/screenshot bheja hai.\nRequest: {prompt}"},
                {"inline_data": {"mime_type": mime_type, "data": b64}},
            ],
        }],
        "generationConfig": {
            "maxOutputTokens": 2048,
            "temperature": 0.4,
        },
    }
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            if "error" in data:
                err = data["error"]
                return f"Gemini image error ({err.get('code')}): {err.get('message')}"
            parts = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [])
            )
            full_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            return full_text or "Sir, image dekh liya par clear response generate nahi ho paaya."
    except Exception as exc:
        return f"Image request error: {exc}"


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


async def send_reply_with_listen(chat_id: str, text: str, reply_with_voice: bool = False):
    chunks = split_chunks(text)
    vid = str(uuid.uuid4())[:8]
    VOICE_CACHE[vid] = text[:3500]
    markup = {"inline_keyboard": [[{"text": "🔊 Suno", "callback_data": f"listen:{vid}"}]]}

    async with httpx.AsyncClient(timeout=20) as client:
        for i, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk}
            if i == len(chunks) - 1:
                payload["reply_markup"] = markup
            await client.post(f"{TG_API}/sendMessage", json=payload)

    if reply_with_voice:
        await send_voice(chat_id, text)


async def send_draft_buttons(chat_id: str, text: str, draft_id: str):
    markup = {
        "inline_keyboard": [[
            {"text": "✅ Approve & Send", "callback_data": f"approve:{draft_id}"},
            {"text": "❌ Cancel", "callback_data": f"cancel:{draft_id}"},
        ]]
    }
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
