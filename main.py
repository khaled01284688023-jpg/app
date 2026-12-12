import asyncio
import hashlib
import hmac
import logging
import os
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from gradio_client import Client, handle_file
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
logger = logging.getLogger("render-vocal-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
GRADIO_SPACE = os.getenv("GRADIO_SPACE", "r3gm/Audio_separator").strip() or "r3gm/Audio_separator"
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


def _extract_result_path(result: Any) -> Optional[Path]:
    """استخراج مسار ملف الصوت البشري المعزول من نتيجة Gradio."""
    candidates: list[Path] = []

    def collect(item: Any) -> None:
        if isinstance(item, str) and item:
            p = Path(item)
            if p.exists():
                candidates.append(p)
        elif isinstance(item, dict):
            path_val = item.get("path")
            if isinstance(path_val, str) and Path(path_val).exists():
                candidates.append(Path(path_val))
        elif isinstance(item, (list, tuple)):
            for sub in item:
                collect(sub)

    collect(result)
    if not candidates:
        return None

    for path in candidates:
        if "vocal" in path.name.lower():
            return path
    return candidates[0]


def separate_vocals_sync(input_path: Path, download_dir: Path) -> Path:
    """استدعاء محرك عزل الصوت المجاني (GPU) بدون الحاجة لإعداد سيرفر ثانٍ."""
    client_kwargs: dict[str, Any] = {"download_files": str(download_dir)}
    if HF_TOKEN:
        client_kwargs["hf_token"] = HF_TOKEN

    try:
        client = Client(GRADIO_SPACE, **client_kwargs)
        result = client.predict(
            media_file=handle_file(str(input_path)),
            stem=["vocal"],
            main=False,
            dereverb=False,
            vocal_effects=False,
            background_effects=False,
            vocal_reverb_room_size=0.15,
            vocal_reverb_damping=0.7,
            vocal_reverb_dryness=0.8,
            vocal_reverb_wet_level=0.2,
            vocal_delay_seconds=0.0,
            vocal_delay_mix=0.0,
            vocal_compressor_threshold_db=-15,
            vocal_compressor_ratio=4.0,
            vocal_compressor_attack_ms=1.0,
            vocal_compressor_release_ms=100,
            vocal_gain_db=0,
            background_highpass_freq=120,
            background_lowpass_freq=11000,
            background_reverb_room_size=0.1,
            background_reverb_damping=0.5,
            background_reverb_wet_level=0.25,
            background_compressor_threshold_db=-15,
            background_compressor_ratio=4.0,
            background_compressor_attack_ms=15,
            background_compressor_release_ms=60,
            background_gain_db=0,
            target_format="MP3",
            api_name="/sound_separate",
        )
    except Exception as exc:
        err_text = str(exc)
        logger.error("Vocal separation backend error: %s", err_text)
        if "quota" in err_text.lower() or "exceeded" in err_text.lower():
            raise RuntimeError(
                "تم الوصول للحد المجاني المؤقت لمعالج العزل العام. "
                "انتظر قليلاً ثم أعد المحاولة (أو أضف HF_TOKEN مجاني في إعدادات Render لزيادة الحصة)."
            ) from exc
        raise RuntimeError(
            "تعذّر الاتصال بمحرك عزل الصوت حالياً. يرجى المحاولة مرة أخرى بعد لحظات."
        ) from exc

    output_path = _extract_result_path(result)
    if not output_path or output_path.stat().st_size == 0:
        raise RuntimeError("لم يتم استلام ملف صوتي معزول صالح. يرجى المحاولة مرة أخرى.")
    return output_path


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
        download_dir = tmp_dir / "out"
        download_dir.mkdir(parents=True, exist_ok=True)

        tg_file = await context.bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=str(input_path))

        try:
            await status_msg.edit_text("🎛️ جاري حذف الموسيقى والإيقاع وعزل الصوت...")
        except Exception:
            pass

        output_path = await asyncio.to_thread(
            separate_vocals_sync, input_path, download_dir
        )

        try:
            await status_msg.edit_text("📤 تم العزل بنجاح! جاري إرسال الملف...")
        except Exception:
            pass

        await context.bot.send_chat_action(
            chat_id=message.chat_id,
            action=ChatAction.UPLOAD_DOCUMENT,
        )

        send_name = f"{Path(filename).stem}_vocals{output_path.suffix or '.mp3'}"
        with output_path.open("rb") as result_file:
            await message.reply_audio(
                audio=result_file,
                filename=send_name,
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
