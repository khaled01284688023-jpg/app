import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# إخفاء سجلات httpx حتى لا يظهر توكن البوت داخل الـ Logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("render-vocal-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
GRADIO_HOST = (
    os.getenv("GRADIO_HOST", "https://r3gm-audio-separator.hf.space")
    .strip()
    .rstrip("/")
)
BASE_WEBHOOK_URL = (
    os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
).strip().rstrip("/")

MAX_FILE_SIZE_MB = 20  # الحد الأقصى لتحميل الملفات عبر Telegram Bot API
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
ALLOWED_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus"}

active_users: set[int] = set()
ptb_app: Optional[Application] = None


def get_webhook_secret() -> str:
    raw = os.getenv("WEBHOOK_SECRET", "").strip()
    if raw and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", raw):
        return raw
    seed = raw or TELEGRAM_BOT_TOKEN or "default-webhook-secret"
    return hashlib.sha256(f"telegram-webhook:{seed}".encode("utf-8")).hexdigest()


def build_gradio_headers() -> dict[str, str]:
    headers = {"User-Agent": "TelegramVocalRemoverBot/1.0"}
    if HF_TOKEN:
        headers["Authorization"] = f"Bearer {HF_TOKEN}"
    return headers


def extract_audio_info(update: Update) -> Optional[tuple[str, str, Optional[int], str]]:
    """استخراج بيانات الملف الصوتي (MP3, WAV, M4A...) من رسالة تيليجرام."""
    message = update.effective_message
    if not message:
        return None

    if message.audio:
        audio = message.audio
        filename = audio.file_name or f"audio_{audio.file_unique_id}.mp3"
        if not Path(filename).suffix:
            filename += ".mp3"
        title = audio.title or Path(filename).stem
        return audio.file_id, filename, audio.file_size, title

    if message.document:
        doc = message.document
        filename = doc.file_name or ""
        ext = Path(filename).suffix.lower()
        mime = (doc.mime_type or "").lower()
        if ext in ALLOWED_EXTENSIONS or mime.startswith("audio/"):
            if not filename:
                filename = f"audio_{doc.file_unique_id}.mp3"
            elif not ext:
                filename += ".mp3"
            return doc.file_id, filename, doc.file_size, Path(filename).stem

    return None


def _extract_file_url(payload: Any) -> Optional[str]:
    """استخراج رابط تحميل ملف الصوت المعزول من نتيجة Gradio."""
    items: list[dict[str, Any]] = []

    def collect(obj: Any) -> None:
        if isinstance(obj, dict):
            if obj.get("url") or obj.get("path"):
                items.append(obj)
        elif isinstance(obj, list):
            for el in obj:
                collect(el)

    collect(payload)
    if not items:
        return None

    chosen = items[0]
    for item in items:
        name = str(item.get("orig_name") or item.get("path") or "").lower()
        if "vocal" in name:
            chosen = item
            break

    url = chosen.get("url")
    if isinstance(url, str) and url.startswith("http"):
        return url
    path = chosen.get("path")
    if isinstance(path, str) and path:
        return f"{GRADIO_HOST}/gradio_api/file={path}"
    return None


async def separate_vocals_http(
    input_path: Path, filename: str, output_path: Path
) -> None:
    """استدعاء محرك عزل الصوت مباشرة عبر Gradio HTTP API باستخدام httpx بدون gradio_client."""
    headers = build_gradio_headers()
    timeout = httpx.Timeout(connect=30.0, read=300.0, write=120.0, pool=30.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        # 1) رفع الملف الصوتي إلى المحرك
        with input_path.open("rb") as audio_f:
            upload_resp = await client.post(
                f"{GRADIO_HOST}/gradio_api/upload",
                headers=headers,
                files={"files": (filename, audio_f, "application/octet-stream")},
            )
        if upload_resp.status_code != 200:
            logger.error(
                "Gradio upload failed (%s): %s",
                upload_resp.status_code,
                upload_resp.text[:300],
            )
            raise RuntimeError(
                f"فشل رفع الملف إلى محرك العزل (كود {upload_resp.status_code}). حاول مرة أخرى."
            )

        uploaded_paths = upload_resp.json()
        if not uploaded_paths or not isinstance(uploaded_paths, list):
            logger.error("Unexpected upload response: %s", uploaded_paths)
            raise RuntimeError("استجابة غير متوقعة عند رفع الملف لمحرك العزل.")

        remote_path = uploaded_paths[0]

        # 2) إرسال طلب عزل الصوت البشري فقط بصيغة MP3
        call_payload = {
            "data": [
                {
                    "path": remote_path,
                    "orig_name": filename,
                    "meta": {"_type": "gradio.FileData"},
                },
                ["vocal"],
                False,
                False,
                False,
                False,
                0.15,
                0.7,
                0.8,
                0.2,
                0.0,
                0.0,
                -15,
                4.0,
                1.0,
                100,
                0,
                120,
                11000,
                0.1,
                0.5,
                0.25,
                -15,
                4.0,
                15,
                60,
                0,
                "MP3",
            ]
        }

        call_resp = await client.post(
            f"{GRADIO_HOST}/gradio_api/call/sound_separate",
            headers={**headers, "Content-Type": "application/json"},
            json=call_payload,
        )
        if call_resp.status_code != 200:
            logger.error(
                "Gradio call failed (%s): %s",
                call_resp.status_code,
                call_resp.text[:300],
            )
            raise RuntimeError(
                f"فشل بدء عملية العزل (كود {call_resp.status_code}). حاول مرة أخرى."
            )

        event_id = call_resp.json().get("event_id")
        if not event_id:
            raise RuntimeError("لم يتم استلام معرف العملية من محرك العزل.")

        # 3) انتظار نتيجة المعالجة عبر SSE
        event_type = ""
        result_data: Any = None
        error_detail = ""

        async with client.stream(
            "GET",
            f"{GRADIO_HOST}/gradio_api/call/sound_separate/{event_id}",
            headers=headers,
        ) as sse_resp:
            if sse_resp.status_code != 200:
                body = (await sse_resp.aread()).decode("utf-8", errors="replace")
                logger.error("Gradio SSE failed (%s): %s", sse_resp.status_code, body[:300])
                raise RuntimeError("انقطع الاتصال بمحرك عزل الصوت. حاول مرة أخرى.")

            async for raw_line in sse_resp.aiter_lines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("event:"):
                    event_type = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data_str = line.split(":", 1)[1].strip()
                    if event_type == "complete":
                        try:
                            result_data = json.loads(data_str)
                        except json.JSONDecodeError:
                            result_data = None
                        break
                    elif event_type == "error":
                        error_detail = data_str
                        logger.error("Gradio separation returned error event: %s", data_str)
                        break

        if event_type == "error":
            low = error_detail.lower()
            if any(k in low for k in ("quota", "zerogpu", "exceeded", "sign in", "gpu", "limit")):
                raise RuntimeError(
                    "انتهت الحصة المجانية المؤقتة لـ IP سيرفر Render المشترك.\n"
                    "لحل المشكلة نهائياً: أضف متغير HF_TOKEN مجاني في إعدادات Render "
                    "(من huggingface.co/settings/tokens)."
                )
            raise RuntimeError(
                "رفض محرك العزل معالجة هذا الملف (تأكد أن الملف الصوتي صالح وغير فارغ)."
            )

        file_url = _extract_file_url(result_data)
        if not file_url:
            logger.error("Could not extract output file URL from: %s", result_data)
            raise RuntimeError("لم يتم العثور على ملف الصوت الناتج من محرك العزل.")

        # 4) تحميل ملف الصوت المعزول (MP3)
        async with client.stream("GET", file_url, headers=headers) as dl_resp:
            if dl_resp.status_code != 200:
                logger.error("Failed to download vocals (%s) from %s", dl_resp.status_code, file_url)
                raise RuntimeError("فشل تحميل الملف الصوتي الناتج من محرك العزل.")
            with output_path.open("wb") as out_f:
                async for chunk in dl_resp.aiter_bytes(chunk_size=256 * 1024):
                    out_f.write(chunk)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "أهلاً بك! 🎙️\n\n"
        "أرسل لي أي ملف صوتي (MP3, WAV, M4A) وسأحذف منه الموسيقى والإيقاع وأعيد لك الصوت البشري فقط.\n\n"
        "📌 الحد الأقصى لحجم الملف: 20 MB"
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "ℹ️ طريقة الاستخدام:\n"
        "• أرسل ملفاً صوتياً بصيغة MP3 أو WAV أو M4A\n"
        "• الحد الأقصى لحجم الملف: 20 MB\n"
        "• انتظر ثواني معدودة وسيصلك الصوت بدون موسيقى أو إيقاع."
    )


async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    audio_info = extract_audio_info(update)
    if not audio_info:
        await message.reply_text("يرجى إرسال ملف صوتي مدعوم فقط (MP3, WAV, M4A).")
        return

    file_id, filename, file_size, title = audio_info
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        await message.reply_text(
            f"❌ صيغة الملف غير مدعومة ({ext}). يرجى إرسال MP3 أو WAV أو M4A."
        )
        return

    if file_size and file_size > MAX_FILE_SIZE_BYTES:
        await message.reply_text(
            f"❌ حجم الملف كبير جداً ({file_size / (1024 * 1024):.1f} MB).\n"
            f"الحد الأقصى الذي يدعمه بوت تيليجرام هو {MAX_FILE_SIZE_MB} MB."
        )
        return

    if user.id in active_users:
        await message.reply_text("⏳ لديك ملف قيد المعالجة حالياً، انتظر حتى ينتهي.")
        return

    active_users.add(user.id)
    tmp_dir = Path(tempfile.mkdtemp(prefix="tg_vocal_"))
    status_msg = await message.reply_text("📥 جاري تحميل الملف الصوتي...")

    try:
        input_path = tmp_dir / f"input{ext}"
        output_path = tmp_dir / f"{Path(filename).stem}_vocals.mp3"

        tg_file = await context.bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=str(input_path))

        if not input_path.exists() or input_path.stat().st_size == 0:
            raise RuntimeError("الملف الصوتي المرسل فارغ أو تالف.")

        try:
            await status_msg.edit_text("🎛️ جاري حذف الموسيقى والإيقاع وعزل الصوت...")
        except Exception:
            pass

        await separate_vocals_http(input_path, filename, output_path)

        if not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError("الملف الصوتي الناتج فارغ. يرجى المحاولة مرة أخرى.")

        try:
            await status_msg.edit_text("📤 تم العزل بنجاح! جاري إرسال الملف...")
        except Exception:
            pass

        await context.bot.send_chat_action(
            chat_id=message.chat_id,
            action=ChatAction.UPLOAD_DOCUMENT,
        )

        with output_path.open("rb") as result_file:
            await message.reply_audio(
                audio=result_file,
                filename=output_path.name,
                title=f"{title} (بدون موسيقى)",
                caption="✅ تم حذف الموسيقى والإيقاع بنجاح!",
            )

        try:
            await status_msg.delete()
        except Exception:
            pass

    except RuntimeError as exc:
        try:
            await status_msg.edit_text(f"❌ {exc}")
        except Exception:
            await message.reply_text(f"❌ {exc}")
    except Exception as exc:
        logger.exception("Error processing audio for user %s: %s", user.id, exc)
        try:
            await status_msg.edit_text(
                "❌ حدث خطأ أثناء معالجة الملف. تأكد من صحة الملف وحاول مرة أخرى."
            )
        except Exception:
            pass
    finally:
        active_users.discard(user.id)
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def handle_unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "🎵 أرسل لي ملفاً صوتياً (MP3, WAV, M4A) لأحذف منه الموسيقى والإيقاع."
    )


def create_ptb_application() -> Application:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("متغير البيئة TELEGRAM_BOT_TOKEN غير موجود!")

    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(
        MessageHandler(filters.AUDIO | filters.Document.ALL, handle_audio)
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_unsupported)
    )
    return application


@asynccontextmanager
async def lifespan(_: FastAPI):
    global ptb_app
    ptb_app = create_ptb_application()
    await ptb_app.initialize()
    await ptb_app.start()

    if BASE_WEBHOOK_URL:
        webhook_url = f"{BASE_WEBHOOK_URL}/webhook"
        secret = get_webhook_secret()
        try:
            await ptb_app.bot.set_webhook(
                url=webhook_url,
                secret_token=secret,
                allowed_updates=Update.ALL_TYPES,
            )
            logger.info("Telegram Webhook registered at %s", webhook_url)
        except Exception as exc:
            logger.error("Failed to register Telegram Webhook: %s", exc)

    yield

    await ptb_app.stop()
    await ptb_app.shutdown()


web_app = FastAPI(title="Telegram Vocal Remover Bot", lifespan=lifespan)


@web_app.get("/")
async def root():
    return {
        "service": "Telegram Vocal Remover Bot",
        "status": "running",
        "mode": "webhook" if BASE_WEBHOOK_URL else "standby",
    }


@web_app.get("/health")
async def health():
    return {"status": "ok"}


@web_app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
):
    if ptb_app is None:
        raise HTTPException(status_code=503, detail="Bot not initialized")

    expected = get_webhook_secret()
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, expected
    ):
        raise HTTPException(status_code=403, detail="Invalid webhook secret token")

    data = await request.json()
    update = Update.de_json(data=data, bot=ptb_app.bot)
    await ptb_app.update_queue.put(update)
    return {"ok": True}


if __name__ == "__main__":
    if BASE_WEBHOOK_URL:
        import uvicorn

        port = int(os.getenv("PORT", "10000"))
        uvicorn.run("main:web_app", host="0.0.0.0", port=port, workers=1)
    else:
        logger.info("Running bot locally in Polling mode...")
        local_app = create_ptb_application()
        local_app.run_polling(allowed_updates=Update.ALL_TYPES)
