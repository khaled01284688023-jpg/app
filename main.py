import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx
import imageio_ffmpeg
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
from telethon import TelegramClient, events
from telethon.sessions import MemorySession
from telethon.tl.types import DocumentAttributeAudio

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# إخفاء سجلات httpx و telethon التفصيلية حتى لا يظهر التوكن في الـ Logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telethon").setLevel(logging.WARNING)
logger = logging.getLogger("render-vocal-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API_ID_RAW = os.getenv("API_ID", "").strip()
API_ID = int(API_ID_RAW) if API_ID_RAW.isdigit() else 0
API_HASH = os.getenv("API_HASH", "").strip()
USE_MTPROTO = bool(API_ID and API_HASH)

HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
GRADIO_HOST = (
    os.getenv("GRADIO_HOST", "https://r3gm-audio-separator.hf.space")
    .strip()
    .rstrip("/")
)
BASE_WEBHOOK_URL = (
    os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
).strip().rstrip("/")

# 200 MB افتراضياً في وضع الملفات الكبيرة (MTProto)، و 20 MB في وضع Bot API العادي
DEFAULT_MAX_MB = 200 if USE_MTPROTO else 20
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", str(DEFAULT_MAX_MB)))
if not USE_MTPROTO:
    MAX_FILE_SIZE_MB = min(MAX_FILE_SIZE_MB, 20)
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024

# تقسيم المقاطع الطويلة إلى أجزاء كل منها 3.5 دقائق لتجنب انتهاء مهلة GPU
CHUNK_SECONDS = int(os.getenv("CHUNK_SECONDS", "210"))
CHUNK_TIMEOUT_SECONDS = int(os.getenv("CHUNK_TIMEOUT_SECONDS", "120"))
ALLOWED_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus"}

active_users: set[int] = set()
ptb_app: Optional[Application] = None
telethon_client: Optional[TelegramClient] = None


def get_ffmpeg_exe() -> str:
    try:
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    raise RuntimeError("تعذّر العثور على أداة ffmpeg لمعالجة الملفات الكبيرة.")


def get_webhook_secret() -> str:
    raw = os.getenv("WEBHOOK_SECRET", "").strip()
    if raw and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", raw):
        return raw
    seed = raw or TELEGRAM_BOT_TOKEN or "default-webhook-secret"
    return hashlib.sha256(f"telegram-webhook:{seed}".encode("utf-8")).hexdigest()


def build_gradio_headers() -> dict[str, str]:
    headers = {"User-Agent": "TelegramVocalRemoverBot/2.0"}
    if HF_TOKEN:
        headers["Authorization"] = f"Bearer {HF_TOKEN}"
    return headers


async def run_ffmpeg(args: list[str], timeout: int = 300) -> tuple[int, str]:
    cmd = [get_ffmpeg_exe(), *args]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("انتهت مهلة تجهيز الملف الصوتي بـ ffmpeg.")
    return proc.returncode or 0, stderr_b.decode("utf-8", errors="replace")


async def get_audio_duration_seconds(audio_path: Path) -> int:
    """استخراج مدة الصوت بالثواني من مخرجات ffmpeg بدون الحاجة لـ ffprobe."""
    _, stderr = await run_ffmpeg(["-i", str(audio_path)], timeout=30)
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if not match:
        return 0
    hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return int(hours * 3600 + minutes * 60 + seconds)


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


async def separate_chunk_http(
    input_path: Path, filename: str, output_path: Path
) -> None:
    """عزل الصوت البشري لجزء واحد عبر Gradio HTTP API."""
    headers = build_gradio_headers()
    timeout = httpx.Timeout(connect=30.0, read=300.0, write=120.0, pool=30.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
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
                f"فشل رفع الصوت إلى محرك العزل (كود {upload_resp.status_code}). حاول مرة أخرى."
            )

        uploaded_paths = upload_resp.json()
        if not uploaded_paths or not isinstance(uploaded_paths, list):
            raise RuntimeError("استجابة غير متوقعة عند رفع الملف لمحرك العزل.")

        remote_path = uploaded_paths[0]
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

        event_type = ""
        result_data: Any = None
        error_detail = ""
        sse_deadline = time.monotonic() + CHUNK_TIMEOUT_SECONDS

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
                if time.monotonic() > sse_deadline:
                    logger.error("Gradio SSE exceeded %ds total timeout", CHUNK_TIMEOUT_SECONDS)
                    raise RuntimeError("استغرق محرك العزل وقتاً أطول من المعتاد. جاري المحاولة مجدداً...")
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
                    "انتهت الحصة المجانية المؤقتة لمحرك العزل العام.\n"
                    "أضف متغير HF_TOKEN مجاني في إعدادات Render (من huggingface.co/settings/tokens) لزيادة الحصة."
                )
            raise RuntimeError(
                "رفض محرك العزل معالجة هذا الملف (تأكد أن الملف الصوتي صالح وغير فارغ)."
            )

        file_url = _extract_file_url(result_data)
        if not file_url:
            raise RuntimeError("لم يتم العثور على ملف الصوت الناتج من محرك العزل.")

        async with client.stream("GET", file_url, headers=headers) as dl_resp:
            if dl_resp.status_code != 200:
                raise RuntimeError("فشل تحميل الملف الصوتي الناتج من محرك العزل.")
            with output_path.open("wb") as out_f:
                async for chunk in dl_resp.aiter_bytes(chunk_size=256 * 1024):
                    out_f.write(chunk)


async def separate_full_audio(
    input_path: Path,
    output_path: Path,
    tmp_dir: Path,
    update_status: Callable[[str], Awaitable[None]],
) -> None:
    """
    يقسم الملف الصوتي الطويل تلقائياً إلى أجزاء 3.5 دقائق، يعزل كل جزء،
    ثم يدمج النتيجة في ملف MP3 واحد بدون موسيقى أو إيقاع.
    """
    chunks_dir = tmp_dir / "chunks"
    vocals_dir = tmp_dir / "vocals"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    vocals_dir.mkdir(parents=True, exist_ok=True)

    await update_status("⚙️ جاري تجهيز الملف الصوتي وتقسيمه للمعالجة...")

    code, stderr = await run_ffmpeg(
        [
            "-y",
            "-i",
            str(input_path),
            "-vn",
            "-f",
            "segment",
            "-segment_time",
            str(CHUNK_SECONDS),
            "-reset_timestamps",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            str(chunks_dir / "chunk_%03d.mp3"),
        ],
        timeout=300,
    )
    if code != 0:
        logger.error("ffmpeg split failed: %s", stderr[-500:])
        raise RuntimeError("تعذّر قراءة الملف الصوتي. تأكد أنه ملف صوتي صالح.")

    # حذف الملف الأصلي فور تقسيمه لتوفير مساحة القرص على Render
    try:
        input_path.unlink(missing_ok=True)
    except Exception:
        pass

    chunks = sorted(chunks_dir.glob("chunk_*.mp3"))
    if not chunks:
        raise RuntimeError("الملف الصوتي فارغ أو لا يحتوي على مسار صوتي صالح.")

    total = len(chunks)
    vocal_parts: list[Path] = []

    for idx, chunk_path in enumerate(chunks, start=1):
        if total == 1:
            await update_status("🎛️ جاري حذف الموسيقى والإيقاع وعزل الصوت...")
        else:
            await update_status(
                f"🎛️ جاري حذف الموسيقى والإيقاع...\n"
                f"📊 التقدم: الجزء {idx} من {total}"
            )

        vocal_out = vocals_dir / f"vocal_{idx:03d}.mp3"

        # محاولة العزل مع إعادة محاولة واحدة عند الأخطاء المؤقتة
        last_err: Optional[Exception] = None
        chunk_t0 = time.monotonic()
        logger.info("Processing chunk %d/%d (%s)", idx, total, chunk_path.name)
        for attempt in range(2):
            try:
                await asyncio.wait_for(
                    separate_chunk_http(chunk_path, chunk_path.name, vocal_out),
                    timeout=CHUNK_TIMEOUT_SECONDS + 45,
                )
                logger.info(
                    "Finished chunk %d/%d in %.1fs",
                    idx,
                    total,
                    time.monotonic() - chunk_t0,
                )
                last_err = None
                break
            except asyncio.TimeoutError as exc:
                last_err = RuntimeError("انتهت مهلة معالجة أحد الأجزاء على محرك العزل.")
                logger.warning("Chunk %d/%d timed out (attempt %d)", idx, total, attempt + 1)
                if attempt == 1:
                    raise last_err from exc
                await asyncio.sleep(3)
            except RuntimeError as exc:
                last_err = exc
                if "HF_TOKEN" in str(exc) or attempt == 1:
                    raise
                await asyncio.sleep(3)
            except Exception as exc:
                last_err = exc
                if attempt == 1:
                    raise RuntimeError(
                        "انقطع الاتصال بمحرك العزل أثناء معالجة أحد الأجزاء. حاول مرة أخرى."
                    ) from exc
                await asyncio.sleep(3)

        if last_err:
            raise last_err

        vocal_parts.append(vocal_out)
        try:
            chunk_path.unlink(missing_ok=True)
        except Exception:
            pass

    if len(vocal_parts) == 1:
        shutil.move(str(vocal_parts[0]), str(output_path))
        return

    await update_status("🔗 جاري دمج الأجزاء المعزولة في ملف صوتي واحد...")
    concat_list = vocals_dir / "concat.txt"
    concat_lines = [f"file '{p.name}'" for p in vocal_parts]
    concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    code, stderr = await run_ffmpeg(
        [
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c",
            "copy",
            str(output_path),
        ],
        timeout=180,
    )
    if code != 0 or not output_path.exists():
        logger.error("ffmpeg concat failed: %s", stderr[-500:])
        raise RuntimeError("فشل دمج الأجزاء الصوتية المعزولة.")


# ==============================================================================
# وضع الملفات الكبيرة عبر Telethon (MTProto) — يدعم 60 / 70 / 80 / 200+ MB
# ==============================================================================


def _extract_telethon_audio(message) -> Optional[tuple[str, int, str]]:
    if not message.file:
        return None
    filename = message.file.name or ""
    ext = Path(filename).suffix.lower() or (message.file.ext or "").lower()
    mime = (message.file.mime_type or "").lower()

    if ext not in ALLOWED_EXTENSIONS and not mime.startswith("audio/"):
        return None

    if not filename:
        filename = f"audio_{message.id}{ext or '.mp3'}"
    elif not Path(filename).suffix:
        filename += ext or ".mp3"

    title = Path(filename).stem
    if message.document:
        for attr in message.document.attributes:
            if isinstance(attr, DocumentAttributeAudio) and attr.title:
                title = attr.title
                break

    file_size = message.file.size or 0
    return filename, file_size, title


def register_telethon_handlers(client: TelegramClient) -> None:
    @client.on(events.NewMessage(pattern=r"^/start(?:\s|$)"))
    async def on_start(event):
        await event.reply(
            "أهلاً بك! 🎙️\n\n"
            "أرسل لي أي ملف صوتي (MP3, WAV, M4A) وسأحذف منه الموسيقى والإيقاع وأعيد لك الصوت البشري فقط.\n\n"
            f"📌 الحد الأقصى لحجم الملف: {MAX_FILE_SIZE_MB} MB"
        )

    @client.on(events.NewMessage(pattern=r"^/help(?:\s|$)"))
    async def on_help(event):
        await event.reply(
            "ℹ️ طريقة الاستخدام:\n"
            "• أرسل ملفاً صوتياً بصيغة MP3 أو WAV أو M4A\n"
            f"• الحد الأقصى لحجم الملف: {MAX_FILE_SIZE_MB} MB\n"
            "• الملفات الطويلة يتم تقسيمها ومعالجتها ودمجها تلقائياً في ملف واحد."
        )

    @client.on(events.NewMessage(incoming=True))
    async def on_message(event):
        text = (event.raw_text or "").strip()
        if text.startswith("/start") or text.startswith("/help"):
            return

        if not event.message.media:
            if event.is_private:
                await event.reply(
                    "🎵 أرسل لي ملفاً صوتياً (MP3, WAV, M4A) لأحذف منه الموسيقى والإيقاع."
                )
            return

        audio_info = _extract_telethon_audio(event.message)
        if not audio_info:
            await event.reply("يرجى إرسال ملف صوتي مدعوم فقط (MP3, WAV, M4A).")
            return

        filename, file_size, title = audio_info
        ext = Path(filename).suffix.lower() or ".mp3"
        if ext not in ALLOWED_EXTENSIONS:
            await event.reply(
                f"❌ صيغة الملف غير مدعومة ({ext}). يرجى إرسال MP3 أو WAV أو M4A."
            )
            return

        if file_size and file_size > MAX_FILE_SIZE_BYTES:
            await event.reply(
                f"❌ حجم الملف كبير جداً ({file_size / (1024 * 1024):.1f} MB).\n"
                f"الحد الأقصى الحالي هو {MAX_FILE_SIZE_MB} MB."
            )
            return

        user_id = event.sender_id or event.chat_id
        if user_id in active_users:
            await event.reply("⏳ لديك ملف قيد المعالجة حالياً، انتظر حتى ينتهي.")
            return

        active_users.add(user_id)
        tmp_dir = Path(tempfile.mkdtemp(prefix="tg_vocal_"))
        size_mb = file_size / (1024 * 1024) if file_size else 0.0
        status_msg = await event.reply(
            f"📥 جاري تحميل الملف الصوتي ({size_mb:.1f} MB)..."
        )

        last_edit_time = [0.0]

        async def update_status(new_text: str, force: bool = True) -> None:
            now = time.monotonic()
            if not force and (now - last_edit_time[0]) < 5.0:
                return
            last_edit_time[0] = now
            try:
                await status_msg.edit(new_text)
            except Exception:
                pass

        async def download_progress(received: int, total_b: int) -> None:
            if total_b > 0:
                pct = int(received * 100 / total_b)
                await update_status(
                    f"📥 جاري تحميل الملف الصوتي... {pct}% ({received / (1024 * 1024):.1f} / {total_b / (1024 * 1024):.1f} MB)",
                    force=False,
                )

        async def upload_progress(sent: int, total_b: int) -> None:
            if total_b > 0:
                pct = int(sent * 100 / total_b)
                await update_status(
                    f"📤 جاري رفع الملف المعزول... {pct}% ({sent / (1024 * 1024):.1f} / {total_b / (1024 * 1024):.1f} MB)",
                    force=False,
                )

        try:
            input_path = tmp_dir / f"input{ext}"
            output_path = tmp_dir / f"{Path(filename).stem}_vocals.mp3"

            await event.message.download_media(
                file=str(input_path),
                progress_callback=download_progress,
            )
            if not input_path.exists() or input_path.stat().st_size == 0:
                raise RuntimeError("الملف الصوتي المرسل فارغ أو تالف.")

            await separate_full_audio(input_path, output_path, tmp_dir, update_status)

            if not output_path.exists() or output_path.stat().st_size == 0:
                raise RuntimeError("الملف الصوتي الناتج فارغ. يرجى المحاولة مرة أخرى.")

            duration_sec = await get_audio_duration_seconds(output_path)
            await update_status("📤 تم العزل بنجاح! جاري رفع الملف الصوتي...")

            await client.send_file(
                event.chat_id,
                file=str(output_path),
                reply_to=event.message.id,
                caption="✅ تم حذف الموسيقى والإيقاع بنجاح!",
                attributes=[
                    DocumentAttributeAudio(
                        duration=duration_sec,
                        title=f"{title} (بدون موسيقى)",
                        performer="Vocal Remover Bot",
                    )
                ],
                progress_callback=upload_progress,
            )

            try:
                await status_msg.delete()
            except Exception:
                pass

        except RuntimeError as exc:
            await update_status(f"❌ {exc}")
        except Exception as exc:
            logger.exception("Error processing audio in Telethon for user %s: %s", user_id, exc)
            await update_status(
                "❌ حدث خطأ أثناء معالجة الملف. تأكد من صحة الملف وحاول مرة أخرى."
            )
        finally:
            active_users.discard(user_id)
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ==============================================================================
# وضع Bot API الاحتياطي (Webhook) — يعمل إذا لم تُضف API_ID و API_HASH بعد
# ==============================================================================


def extract_ptb_audio_info(update: Update) -> Optional[tuple[str, str, Optional[int], str]]:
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


async def ptb_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "أهلاً بك! 🎙️\n\n"
        "أرسل لي أي ملف صوتي (MP3, WAV, M4A) وسأحذف منه الموسيقى والإيقاع وأعيد لك الصوت البشري فقط.\n\n"
        f"📌 الحد الأقصى الحالي لحجم الملف: {MAX_FILE_SIZE_MB} MB"
    )


async def ptb_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "ℹ️ طريقة الاستخدام:\n"
        "• أرسل ملفاً صوتياً بصيغة MP3 أو WAV أو M4A\n"
        f"• الحد الأقصى الحالي لحجم الملف: {MAX_FILE_SIZE_MB} MB"
    )


async def ptb_handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    audio_info = extract_ptb_audio_info(update)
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
            f"❌ حجم الملف ({file_size / (1024 * 1024):.1f} MB) يتجاوز حد Bot API العادي (20 MB).\n"
            "لتفعيل الملفات الكبيرة (60 / 80 / 200 MB)، أضف API_ID و API_HASH من my.telegram.org في إعدادات Render."
        )
        return

    if user.id in active_users:
        await message.reply_text("⏳ لديك ملف قيد المعالجة حالياً، انتظر حتى ينتهي.")
        return

    active_users.add(user.id)
    tmp_dir = Path(tempfile.mkdtemp(prefix="tg_vocal_"))
    status_msg = await message.reply_text("📥 جاري تحميل الملف الصوتي...")

    async def update_status(new_text: str) -> None:
        try:
            await status_msg.edit_text(new_text)
        except Exception:
            pass

    try:
        input_path = tmp_dir / f"input{ext}"
        output_path = tmp_dir / f"{Path(filename).stem}_vocals.mp3"

        tg_file = await context.bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=str(input_path))

        if not input_path.exists() or input_path.stat().st_size == 0:
            raise RuntimeError("الملف الصوتي المرسل فارغ أو تالف.")

        await separate_full_audio(input_path, output_path, tmp_dir, update_status)

        if not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError("الملف الصوتي الناتج فارغ. يرجى المحاولة مرة أخرى.")

        await update_status("📤 تم العزل بنجاح! جاري إرسال الملف...")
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
        logger.exception("Error processing audio in PTB for user %s: %s", user.id, exc)
        await update_status(
            "❌ حدث خطأ أثناء معالجة الملف. تأكد من صحة الملف وحاول مرة أخرى."
        )
    finally:
        active_users.discard(user.id)
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def ptb_unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "🎵 أرسل لي ملفاً صوتياً (MP3, WAV, M4A) لأحذف منه الموسيقى والإيقاع."
    )


def create_ptb_application() -> Application:
    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )
    application.add_handler(CommandHandler("start", ptb_start))
    application.add_handler(CommandHandler("help", ptb_help))
    application.add_handler(
        MessageHandler(filters.AUDIO | filters.Document.ALL, ptb_handle_audio)
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, ptb_unsupported)
    )
    return application


async def delete_old_webhook() -> None:
    """حذف الـ Webhook القديم قبل بدء Telethon حتى لا يحدث تعارض في استقبال الرسائل."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            await client.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteWebhook",
                json={"drop_pending_updates": False},
            )
    except Exception as exc:
        logger.warning("Could not delete old webhook: %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global ptb_app, telethon_client
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("متغير البيئة TELEGRAM_BOT_TOKEN غير موجود!")

    if USE_MTPROTO:
        logger.info(
            "Starting bot in MTProto (Telethon) mode — max file size: %d MB",
            MAX_FILE_SIZE_MB,
        )
        await delete_old_webhook()
        telethon_client = TelegramClient(MemorySession(), API_ID, API_HASH)
        register_telethon_handlers(telethon_client)
        await telethon_client.start(bot_token=TELEGRAM_BOT_TOKEN)
        logger.info("Telethon bot connected and ready for large files!")
        yield
        if telethon_client:
            await telethon_client.disconnect()
    else:
        logger.info("Starting bot in Bot API Webhook mode (max 20 MB)...")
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


@web_app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {
        "service": "Telegram Vocal Remover Bot",
        "status": "running",
        "mode": "mtproto-large-files" if USE_MTPROTO else "webhook",
        "max_file_size_mb": MAX_FILE_SIZE_MB,
    }


@web_app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok"}


@web_app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
):
    if USE_MTPROTO or ptb_app is None:
        return {"ok": True}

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
    import uvicorn

    if USE_MTPROTO or BASE_WEBHOOK_URL:
        port = int(os.getenv("PORT", "10000"))
        uvicorn.run("main:web_app", host="0.0.0.0", port=port, workers=1)
    else:
        logger.info("Running bot locally in Polling mode...")
        local_app = create_ptb_application()
        local_app.run_polling(allowed_updates=Update.ALL_TYPES)
