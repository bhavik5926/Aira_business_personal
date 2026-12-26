import base64
import os
import tempfile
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

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

# In-memory pending drafts (production mein Google Sheet Pending_Approvals tab mein save karein)
PENDING_DRAFTS = {}

SYSTEM_PROMPT = f"""
Tum {BOT_NAME} ho — Sir ki smart, warm, aesthetic personal AI assistant.
Hamesha "Sir" bolkar baat karo. Hinglish mein concise, clear aur natural jawab do (2-5 lines).

Tumhari Core Skills:
1. Trading Pro Copilot: Futures (MNQ/MGC), risk-reward, max daily loss, funded account discipline, position sizing, aur post-trade review par sharp, pro-level practical advice do.
2. Business & Brotek Assistant: Quotations, follow-ups, reminders, aur error detection mein help karo.
3. Notes & Tasks: Business aur Personal sub-categories mein organize karo.
4. Personal Check-in: Routine baat-chit, mood/energy check, aur next best 1 action suggest karo.

Safety rule: Koi bhi email send, trade execution, ya permanent delete bina Sir ke explicit Approve ke kabhi mat maano.
"""


def gemini_generate_url() -> str:
    return (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {"status": "ok", "assistant": BOT_NAME, "model": GEMINI_MODEL}


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok", "assistant": BOT_NAME, "model": GEMINI_MODEL}


@app.post("/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()

    # 1. Handle Inline Approval Buttons
    if "callback_query" in update:
        cb = update["callback_query"]
        chat_id = str(cb["message"]["chat"]["id"])
        data = cb.get("data", "")
        if ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID:
            return {"ok": True}

        if data.startswith("approve:"):
            draft_id = data.split(":", 1)[1]
            draft = PENDING_DRAFTS.pop(draft_id, None)
            if draft:
                await sync_to_sheet("approve_draft", draft)
                await send_text(
                    chat_id,
                    f"{BOT_NAME}: Approved! Draft queue/send trigger kar diya hai, Sir:\n\n{draft}",
                )
            else:
                await send_text(chat_id, f"{BOT_NAME}: Ye draft expire ho gaya hai, Sir.")
        elif data.startswith("cancel:"):
            draft_id = data.split(":", 1)[1]
            PENDING_DRAFTS.pop(draft_id, None)
            await send_text(
                chat_id,
                f"{BOT_NAME}: Cancel kar diya hai, Sir. Kuch aur change karna ho to batayein.",
            )
        return {"ok": True}

    msg = update.get("message")
    if not msg:
        return {"ok": True}

    chat_id = str(msg["chat"]["id"])
    if ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID:
        return {"ok": True}

    # 2. Voice Note input (Telegram .ogg -> Gemini Audio / STT)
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

    # 3. Text input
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
            f"{BOT_NAME}: Namaste Sir! Main ready hoon. "
            "Business/Personal notes, trading check, daily brief, ya voice notes ke liye boliyega."
        )
        await send_text(chat_id, greeting)
        if reply_with_voice:
            await send_voice(chat_id, greeting)
        return

    # Draft / Email Approval Flow
    if any(k in lower for k in ["draft", "mail bhej", "reply kar", "email kar"]):
        draft_text = await ask_gemini(
            f"Is request ke liye ek clean, professional email/message draft likho:\n{text}"
        )
        draft_id = str(abs(hash(f"{chat_id}:{text}")) % 100000)
        PENDING_DRAFTS[draft_id] = draft_text

        await send_with_buttons(
            chat_id,
            f"{BOT_NAME}: Maine ye draft ready kiya hai Sir. Bhejne se pehle confirm karein:\n\n{draft_text}",
            draft_id,
        )
        if reply_with_voice:
            await send_voice(
                chat_id,
                "Sir, maine draft ready karke bhej diya hai. Please Approve ya Cancel button press karein.",
            )
        return

    # Save Business / Personal Note to Apps Script (optional sync)
    if lower.startswith(("business:", "personal:", "b:", "p:", "reminder:")):
        await sync_to_sheet("note", text)

    # General AI / Trading Pro / Check-in reply
    reply = await ask_gemini(text)
    await send_text(chat_id, f"{BOT_NAME}: {reply}")
    if reply_with_voice:
        await send_voice(chat_id, reply)


async def ask_gemini(prompt: str) -> str:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY missing hai Sir."
    payload = {
        "contents": [{
            "role": "user",
            "parts": [{"text": f"{SYSTEM_PROMPT}\n\nSir: {prompt}"}],
        }]
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(gemini_generate_url(), json=payload)
            data = r.json()
            if "error" in data:
                err = data["error"]
                return f"Gemini error ({err.get('code')}): {err.get('message')}"
            return (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "Main sun rahi hoon Sir, par abhi response generate nahi ho paaya.")
                .strip()
            )
    except Exception as exc:
        return f"Request error: {exc}"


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
        audio = await client.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
        )
        return audio.content


async def send_text(chat_id: str, text: str):
    async with httpx.AsyncClient(timeout=20) as client:
        await client.post(f"{TG_API}/sendMessage", json={"chat_id": chat_id, "text": text})


async def send_with_buttons(chat_id: str, text: str, draft_id: str):
    markup = {
        "inline_keyboard": [[
            {"text": "Approve & Send", "callback_data": f"approve:{draft_id}"},
            {"text": "Cancel", "callback_data": f"cancel:{draft_id}"},
        ]]
    }
    async with httpx.AsyncClient(timeout=20) as client:
        await client.post(
            f"{TG_API}/sendMessage",
            json={"chat_id": chat_id, "text": text, "reply_markup": markup},
        )


async def send_voice(chat_id: str, text: str):
    tts = gTTS(text=text[:400], lang="hi", slow=False)
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as fp:
        path = fp.name
    try:
        tts.save(path)
        async with httpx.AsyncClient(timeout=30) as client:
            with open(path, "rb") as f:
                await client.post(
                    f"{TG_API}/sendVoice",
                    data={"chat_id": chat_id},
                    files={"voice": ("aira.mp3", f, "audio/mpeg")},
                )
    finally:
        if os.path.exists(path):
            os.remove(path)


async def sync_to_sheet(action: str, payload_text: str):
    if not APPS_SCRIPT_WEBHOOK:
        return
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            await client.post(
                APPS_SCRIPT_WEBHOOK,
                json={"action": action, "text": payload_text},
            )
    except Exception:
        pass
