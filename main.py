import asyncio
import base64
import hashlib
import io
import logging
import mimetypes
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

import httpx
import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.error import Conflict
from telegram.ext import (
    ApplicationBuilder,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

import database

try:
    import config
except ImportError:
    config = None

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or (config and getattr(config, "BOT_TOKEN", None)) or "").strip()
FOUNDER_ID = (os.environ.get("FOUNDER_ID") or (config and getattr(config, "FOUNDER_ID", None)) or "8245373459").strip()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
LIVE_MEDIA_DIR = (os.environ.get("GG_LIVE_MEDIA_DIR") or "/tmp/gg_live_media").strip()

scheduler = AsyncIOScheduler()
tg_application = None

_group_meta_cache: dict[int, float] = {}
_live_chat_memory: dict[int, list[dict]] = {}
_live_media_memory: dict[str, dict] = {}
_yt_suite_by_group: dict[int, dict] = {}
GROUP_CACHE_TTL_SEC = 300.0

TELEGRAM_USERNAME_RE = re.compile(r"^@?([a-zA-Z][a-zA-Z0-9_]{3,31})$")


def normalize_button_url(raw_target: Optional[str]) -> str:
    """
    Buton hedefini (URL veya @kullaniciadi) normalize eder.
    @kullaniciadi veya kullaniciadi verilirse https://t.me/<kullaniciadi> DM bağlantısı üretir.
    """
    val = str(raw_target or "").strip()
    if not val or " " in val or "\n" in val:
        return ""
    lowered = val.lower()
    if lowered.startswith(("http://", "https://", "tg://")):
        return val
    if lowered.startswith(("t.me/", "telegram.me/")):
        return "https://" + val
    match = TELEGRAM_USERNAME_RE.match(val)
    if match:
        return f"https://t.me/{match.group(1)}"
    return ""


def _build_url_markup(btn_text: Optional[str], raw_target: Optional[str]) -> Optional[InlineKeyboardMarkup]:
    label = str(btn_text or "").strip()
    url = normalize_button_url(raw_target)
    if not label or not url:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(text=label, url=url)]])


def log_event(level: str, message: str):
    timestamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{timestamp}] [{level}] {message}", flush=True)


def _safe_media_filename(raw_name: str) -> str:
    base = os.path.basename(raw_name or "media.bin")
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return cleaned[:120] or "media.bin"


def _detect_media_kind(filename: str, content_type: str = "") -> str:
    ct = (content_type or "").lower()
    ext = os.path.splitext((filename or "").lower())[1]
    if ct.startswith("image/") or ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return "photo"
    if ct.startswith("video/") or ext in {".mp4", ".mov", ".mkv", ".webm", ".avi"}:
        return "video"
    if ct.startswith("audio/") or ext in {".mp3", ".ogg", ".wav", ".m4a", ".aac", ".flac"}:
        return "audio"
    return "document"


def _store_live_media(raw_bytes: bytes, filename: str, content_type: str = "") -> dict:
    os.makedirs(LIVE_MEDIA_DIR, exist_ok=True)
    safe_name = _safe_media_filename(filename)
    ts_ms = int(datetime.now().timestamp() * 1000)
    media_id = f"ggm_{ts_ms}_{hashlib.md5(safe_name.encode()).hexdigest()[:8]}"
    stored_name = f"{media_id}_{safe_name}"
    file_path = os.path.join(LIVE_MEDIA_DIR, stored_name)
    with open(file_path, "wb") as f:
        f.write(raw_bytes)

    guessed_ct = content_type or (mimetypes.guess_type(safe_name)[0] or "application/octet-stream")
    kind = _detect_media_kind(safe_name, guessed_ct)
    record = {
        "media_id": media_id,
        "filename": safe_name,
        "stored_name": stored_name,
        "file_path": file_path,
        "content_type": guessed_ct,
        "kind": kind,
        "url": f"/api/group/media/{media_id}",
        "bytes": raw_bytes,
    }
    _live_media_memory[media_id] = record
    if hasattr(database, "save_group_live_media"):
        try:
            database.save_group_live_media(media_id, raw_bytes, guessed_ct, safe_name)
        except Exception:
            pass
    return record


def _load_media_bytes_from_src(media_src: str) -> tuple[bytes, str, str]:
    src = str(media_src or "").strip()
    if not src:
        return b"", "", ""
    if src.startswith("data:"):
        header, b64_data = src.split(",", 1)
        m = re.search(r"data:([^;]+);base64", header)
        ct = m.group(1) if m else "application/octet-stream"
        ext = mimetypes.guess_extension(ct) or (".mp4" if ct.startswith("video/") else ".jpg")
        raw = base64.b64decode(b64_data)
        return raw, ct, f"media{ext}"
    if "/api/group/media/" in src:
        mid = src.rsplit("/", 1)[-1].split("?")[0]
        rec = _live_media_memory.get(mid)
        if rec and rec.get("bytes"):
            return bytes(rec["bytes"]), rec.get("content_type", "application/octet-stream"), rec.get("filename", "media.bin")
        if hasattr(database, "get_group_live_media"):
            try:
                db_rec = database.get_group_live_media(mid)
                if db_rec and db_rec.get("bytes"):
                    return bytes(db_rec["bytes"]), db_rec.get("content_type", "application/octet-stream"), db_rec.get("filename", "media.bin")
            except Exception:
                pass
    return b"", "", ""


def _append_live_chat_item(chat_id: int, item: dict):
    cid = int(chat_id)
    if cid not in _live_chat_memory:
        _live_chat_memory[cid] = []
    _live_chat_memory[cid].append(item)
    if len(_live_chat_memory[cid]) > 150:
        _live_chat_memory[cid] = _live_chat_memory[cid][-150:]
    if hasattr(database, "save_group_live_message"):
        try:
            database.save_group_live_message(cid, item)
        except Exception:
            pass


def _get_live_chat_items(chat_id: int, limit: int = 80) -> list[dict]:
    cid = int(chat_id)
    lim = max(1, min(200, int(limit or 80)))
    if hasattr(database, "get_group_live_messages"):
        try:
            db_items = database.get_group_live_messages(cid, lim)
            if isinstance(db_items, list) and db_items:
                return db_items[-lim:]
        except Exception:
            pass
    return _live_chat_memory.get(cid, [])[-lim:]


def _extract_reply_video_id(reply) -> Optional[str]:
    if not reply:
        return None
    if getattr(reply, "video", None):
        return reply.video.file_id
    doc = getattr(reply, "document", None)
    if doc:
        mime = (getattr(doc, "mime_type", None) or "").lower()
        fname = (getattr(doc, "file_name", None) or "").lower()
        if mime.startswith("video/") or fname.endswith((".mp4", ".mov", ".mkv", ".webm", ".avi")):
            return doc.file_id
    return None


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict):
        return
    logger.error(f"Telegram Bot Hatası: {context.error}")


async def _refresh_group_info_if_needed(bot, chat_id: int, fallback_title: str = "Grup", force: bool = False):
    cid = int(chat_id)
    now_ts = asyncio.get_running_loop().time()
    last_ts = _group_meta_cache.get(cid, 0.0)
    if not force and (now_ts - last_ts) < GROUP_CACHE_TTL_SEC:
        return
    _group_meta_cache[cid] = now_ts
    try:
        chat_info = await bot.get_chat(cid)
        photo_url = ""
        if chat_info.photo and BOT_TOKEN:
            file_obj = await bot.get_file(chat_info.photo.small_file_id)
            photo_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_obj.file_path}"
        database.register_bot_group(cid, chat_info.title or fallback_title, photo_url)
    except Exception:
        database.register_bot_group(cid, fallback_title, "")


async def track_bot_group_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = update.my_chat_member
    if not result:
        return
    chat = update.effective_chat
    if not chat:
        return
    new_status = result.new_chat_member.status
    if new_status in ["member", "administrator"]:
        await _refresh_group_info_if_needed(context.bot, chat.id, chat.title or "Yeni Grup", force=True)


async def _deliver_card_to_group(bot, chat_id: int, title: str, lines: list[str], media_src: str = "", media_kind: str = "", pin_it: bool = False):
    cid = int(chat_id)
    composed = ((title + "\n") if title else "") + "\n".join(f"• {str(x).strip()}" for x in (lines or []) if str(x).strip())
    raw_bytes, ct, fname = _load_media_bytes_from_src(media_src)
    stored_media_url = ""
    detected_kind = media_kind or ""

    if raw_bytes:
        rec = _store_live_media(raw_bytes, fname or "kart_medya", ct)
        stored_media_url = rec["url"]
        detected_kind = rec["kind"]

    sent_msg = None
    if bot:
        try:
            if raw_bytes:
                stream = io.BytesIO(raw_bytes)
                stream.name = fname or "kart_medya"
                if detected_kind == "video":
                    sent_msg = await bot.send_video(chat_id=cid, video=stream, caption=composed or None)
                elif detected_kind == "audio":
                    sent_msg = await bot.send_audio(chat_id=cid, audio=stream, caption=composed or None, title=fname)
                elif detected_kind == "photo":
                    sent_msg = await bot.send_photo(chat_id=cid, photo=stream, caption=composed or None)
                else:
                    sent_msg = await bot.send_document(chat_id=cid, document=stream, caption=composed or None)
            elif composed:
                sent_msg = await bot.send_message(chat_id=cid, text=composed)
            if pin_it and sent_msg:
                try:
                    await bot.pin_chat_message(chat_id=cid, message_id=sent_msg.message_id, disable_notification=False)
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Kart gönderim hatası ({cid}): {e}")

    _append_live_chat_item(
        cid,
        {
            "id": f"yt_{cid}_{int(datetime.now().timestamp() * 1000)}_{hashlib.md5((title or 'c').encode()).hexdigest()[:5]}",
            "chat_id": cid,
            "sender": "📢 Özel Kart (Sabitlendi)" if pin_it else "🪪 YT Kimlik Kartı",
            "sender_id": 0,
            "direction": "outgoing",
            "text": composed,
            "media_kind": detected_kind,
            "media_url": stored_media_url,
            "media_name": fname,
            "pinned": bool(pin_it),
            "timestamp": datetime.now().strftime("%H:%M:%S"),
        },
    )


async def run_yt_cards_broadcast_job(chat_id: int, suite_payload: dict):
    current_bot = tg_application.bot if (tg_application and tg_application.bot) else None
    cid = int(chat_id)
    target_ids = [g["chat_id"] for g in database.get_bot_groups()] if cid == 0 else [cid]
    if not target_ids:
        return

    intro_title = str(suite_payload.get("introTitle") or "⚜️ YT KİMLİK KARTLARI YAYINI").strip()
    intro_msg = str(suite_payload.get("introMsg") or "YT kimlik kartları paylaşılıyor.").strip()
    intro_media_src = str(suite_payload.get("introMediaSrc") or "").strip()
    intro_media_kind = str(suite_payload.get("introMediaKind") or "").strip()
    cards = suite_payload.get("cards") or []

    for tid in target_ids:
        await _deliver_card_to_group(
            current_bot,
            tid,
            intro_title,
            [intro_msg] if intro_msg else [],
            intro_media_src,
            intro_media_kind,
            pin_it=True,
        )
        for card in cards:
            c_title = f"🪪 {str(card.get('title') or 'YT Kimlik Kartı').strip()}"
            c_lines = card.get("lines") or []
            c_src = str(card.get("mediaSrc") or "").strip()
            c_kind = str(card.get("mediaKind") or "").strip()
            await _deliver_card_to_group(current_bot, tid, c_title, c_lines, c_src, c_kind, pin_it=False)
        database.log_action(tid, "YT_CARDS_BROADCAST", 0, "GoldenGuardian", f"{len(cards)} YT kartı paylaşıldı.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg_application
    os.makedirs(LIVE_MEDIA_DIR, exist_ok=True)
    database.init_db()
    if not scheduler.running:
        scheduler.start()

    saved_jobs = database.get_all_scheduled_jobs()
    for job in saved_jobs:
        try:
            scheduler.add_job(
                send_periodic_announcement,
                "interval",
                minutes=job["minutes"],
                args=[
                    None,
                    job["chat_id"],
                    job["msg_text"],
                    job.get("btn_text", ""),
                    job.get("btn_url", ""),
                    job.get("media_url", ""),
                ],
                id=job["job_id"],
                replace_existing=True,
            )
        except Exception as e:
            logger.error(f"Görev yüklenemedi: {e}")

    if BOT_TOKEN:
        tg_application = (
            ApplicationBuilder()
            .token(BOT_TOKEN)
            .request(HTTPXRequest(connect_timeout=30.0, read_timeout=30.0))
            .build()
        )
        tg_application.add_error_handler(global_error_handler)

        for cmd, func in COMMAND_MAP.items():
            tg_application.add_handler(CommandHandler(cmd, func))

        tg_application.add_handler(ChatMemberHandler(track_bot_group_join, ChatMemberHandler.MY_CHAT_MEMBER))
        tg_application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, master_message_router))

        await tg_application.initialize()
        await tg_application.start()
        await tg_application.updater.start_polling(drop_pending_updates=True)
        log_event("SYS", "Telegram Bot ve FastAPI aktif!")

    yield

    if tg_application:
        try:
            if tg_application.updater and tg_application.updater.running:
                await tg_application.updater.stop()
        except Exception:
            pass
        try:
            if tg_application.running:
                await tg_application.stop()
        except Exception:
            pass
        try:
            await tg_application.shutdown()
        except Exception:
            pass
    if scheduler.running:
        scheduler.shutdown()
    log_event("SYS", "Sunucu kapatıldı.")


app = FastAPI(lifespan=lifespan)

if os.path.isdir(PUBLIC_DIR):
    app.mount("/static", StaticFiles(directory=PUBLIC_DIR), name="static")


def _is_founder_id(user_id: int) -> bool:
    return bool(FOUNDER_ID) and str(int(user_id)) == str(FOUNDER_ID).strip()


def _has_staff_access(user_id: int, chat_id: int = 0) -> bool:
    if _is_founder_id(user_id):
        return True
    try:
        return bool(database.is_authorized_staff(user_id, chat_id))
    except TypeError:
        return bool(database.is_authorized_staff(user_id))


@app.get("/health")
async def health_check():
    return HTMLResponse("GOLDEN_ENTERPRISE_FASTAPI_OK")


@app.get("/api/proxy-image")
async def proxy_image(url: str):
    try:
        if not url or not url.startswith("https://api.telegram.org/"):
            return Response(status_code=400)
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, timeout=10.0)
            if resp.status_code == 200:
                return Response(content=resp.content, media_type=resp.headers.get("content-type", "image/jpeg"))
        return Response(status_code=404)
    except Exception:
        return Response(status_code=500)


@app.get("/api/group/media/{media_id}")
async def api_group_media(media_id: str):
    clean_id = re.sub(r"[^A-Za-z0-9_-]", "", media_id or "")
    rec = _live_media_memory.get(clean_id)
    if rec:
        if rec.get("file_path") and os.path.isfile(rec["file_path"]):
            return FileResponse(rec["file_path"], media_type=rec.get("content_type") or "application/octet-stream", filename=rec.get("filename"))
        if rec.get("bytes"):
            return Response(content=rec["bytes"], media_type=rec.get("content_type") or "application/octet-stream")

    if os.path.isdir(LIVE_MEDIA_DIR):
        for fname in os.listdir(LIVE_MEDIA_DIR):
            if fname.startswith(clean_id + "_"):
                fpath = os.path.join(LIVE_MEDIA_DIR, fname)
                if os.path.isfile(fpath):
                    ctype = mimetypes.guess_type(fname)[0] or "application/octet-stream"
                    return FileResponse(fpath, media_type=ctype, filename=fname)

    if hasattr(database, "get_group_live_media"):
        try:
            db_rec = database.get_group_live_media(clean_id)
            if db_rec and db_rec.get("bytes"):
                return Response(content=bytes(db_rec["bytes"]), media_type=db_rec.get("content_type") or "application/octet-stream")
        except Exception:
            pass
    return Response(status_code=404)


@app.get("/api/group/live-chat")
async def api_group_live_chat(chat_id: int, limit: int = 80):
    try:
        messages = _get_live_chat_items(int(chat_id), limit=int(limit))
        return JSONResponse({"success": True, "chat_id": int(chat_id), "messages": messages})
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e), "messages": []})


@app.post("/api/group/live-chat/send")
async def api_group_live_chat_send(request: Request):
    content_type = (request.headers.get("content-type") or "").lower()
    user_id = 0
    chat_id = 0
    text = ""
    btn_text = ""
    btn_url = ""
    pin_msg = False
    raw_bytes = b""
    upload_name = ""
    upload_ct = ""

    try:
        if "application/json" in content_type:
            data = await request.json()
            user_id = int(data.get("user_id", 0) or 0)
            chat_id = int(data.get("chat_id", 0) or 0)
            text = str(data.get("text", "") or "").strip()
            btn_text = str(data.get("btn_text", "") or "").strip()
            btn_url = normalize_button_url(data.get("btn_url", ""))
            pin_msg = bool(data.get("pin", False))
        else:
            form = await request.form()
            user_id = int(str(form.get("user_id", "0") or "0").strip() or 0)
            chat_id = int(str(form.get("chat_id", "0") or "0").strip() or 0)
            text = str(form.get("text", "") or "").strip()
            btn_text = str(form.get("btn_text", "") or "").strip()
            btn_url = normalize_button_url(form.get("btn_url", ""))
            pin_msg = str(form.get("pin", "") or "").lower() in {"1", "true", "yes", "on"}
            f_item = form.get("media_file") or form.get("file")
            if f_item is not None and getattr(f_item, "filename", ""):
                upload_name = f_item.filename
                upload_ct = getattr(f_item, "content_type", "") or ""
                raw_bytes = await f_item.read()
    except Exception as e:
        return {"success": False, "error": f"İstek okunamadı: {e}"}

    if not chat_id:
        return {"success": False, "error": "Grup seçilmedi (chat_id eksik)."}
    if not _has_staff_access(user_id, chat_id):
        return {"success": False, "error": "Yetkisiz!"}
    if not text and not raw_bytes:
        return {"success": False, "error": "Mesaj veya dosya (görsel/video/MP3) girin."}
    if len(raw_bytes) > 25 * 1024 * 1024:
        return {"success": False, "error": "Dosya boyutu 25 MB sınırını aşıyor."}

    media_rec = _store_live_media(raw_bytes, upload_name, upload_ct) if (raw_bytes and upload_name) else None
    reply_markup = _build_url_markup(btn_text, btn_url)

    tg_sent = False
    if tg_application and tg_application.bot:
        try:
            bot = tg_application.bot
            if media_rec:
                kind = media_rec["kind"]
                f_stream = io.BytesIO(raw_bytes)
                f_stream.name = media_rec["filename"]
                if kind == "photo":
                    sent = await bot.send_photo(chat_id=chat_id, photo=f_stream, caption=text or None, reply_markup=reply_markup)
                elif kind == "video":
                    sent = await bot.send_video(chat_id=chat_id, video=f_stream, caption=text or None, reply_markup=reply_markup)
                elif kind == "audio":
                    sent = await bot.send_audio(chat_id=chat_id, audio=f_stream, caption=text or None, title=media_rec["filename"], reply_markup=reply_markup)
                else:
                    sent = await bot.send_document(chat_id=chat_id, document=f_stream, caption=text or None, reply_markup=reply_markup)
                if pin_msg and sent:
                    try:
                        await bot.pin_chat_message(chat_id=chat_id, message_id=sent.message_id, disable_notification=False)
                    except Exception:
                        pass
                tg_sent = True
            elif text:
                sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
                if pin_msg and sent:
                    try:
                        await bot.pin_chat_message(chat_id=chat_id, message_id=sent.message_id, disable_notification=False)
                    except Exception:
                        pass
                tg_sent = True
        except Exception as e:
            logger.error(f"Canlı grup mesajı gönderilemedi ({chat_id}): {e}")
            return {"success": False, "error": f"Telegram grubuna gönderilemedi: {e}"}

    msg_item = {
        "id": f"msg_{int(datetime.now().timestamp() * 1000)}",
        "chat_id": chat_id,
        "sender": "Panel / Yönetim",
        "sender_id": user_id,
        "direction": "outgoing",
        "text": text,
        "media_kind": media_rec["kind"] if media_rec else "",
        "media_url": media_rec["url"] if media_rec else "",
        "media_name": media_rec["filename"] if media_rec else "",
        "btn_text": btn_text,
        "btn_url": btn_url,
        "pinned": pin_msg,
        "tg_sent": tg_sent,
        "timestamp": datetime.now().strftime("%H:%M:%S"),
    }
    _append_live_chat_item(chat_id, msg_item)
    database.log_action(chat_id, "LIVE_CHAT_SEND", user_id, "Panel", f"Canlı gönderim: {(text or upload_name)[:40]}")
    return {"success": True, "message": msg_item, "messages": _get_live_chat_items(chat_id)}


@app.post("/api/group/command")
async def api_group_command(request: Request):
    content_type = (request.headers.get("content-type") or "").lower()
    user_id = 0
    chat_id = 0
    raw_cmd = ""
    raw_bytes = b""
    upload_name = ""
    upload_ct = ""

    try:
        if "application/json" in content_type:
            data = await request.json()
            user_id = int(data.get("user_id", 0) or 0)
            chat_id = int(data.get("chat_id", 0) or 0)
            raw_cmd = str(data.get("command", "") or "").strip()
        else:
            form = await request.form()
            user_id = int(str(form.get("user_id", "0") or "0").strip() or 0)
            chat_id = int(str(form.get("chat_id", "0") or "0").strip() or 0)
            raw_cmd = str(form.get("command", "") or "").strip()
            f_item = form.get("media_file") or form.get("file")
            if f_item is not None and getattr(f_item, "filename", ""):
                upload_name = f_item.filename
                upload_ct = getattr(f_item, "content_type", "") or ""
                raw_bytes = await f_item.read()
    except Exception as e:
        return {"success": False, "error": f"Komut isteği okunamadı: {e}"}

    if not chat_id:
        return {"success": False, "error": "Grup seçilmedi (chat_id eksik)."}
    if not _has_staff_access(user_id, chat_id):
        return {"success": False, "error": "Yetkisiz!"}
    if not raw_cmd:
        return {"success": False, "error": "Komut boş olamaz."}

    normalized = raw_cmd if raw_cmd.startswith("/") else f"/{raw_cmd}"
    parts = normalized.split(maxsplit=1)
    cmd_name = parts[0][1:].split("@")[0].lower()
    arg_str = parts[1].strip() if len(parts) > 1 else ""

    media_rec = _store_live_media(raw_bytes, upload_name, upload_ct) if (raw_bytes and upload_name) else None
    bot = tg_application.bot if (tg_application and tg_application.bot) else None

    if cmd_name == "welcome":
        if not arg_str:
            return {"success": False, "error": "Kullanım: /welcome <mesaj>"}
        database.update_group_setting(chat_id, "welcome_msg", arg_str)
        database.log_action(chat_id, "CMD_WELCOME", user_id, "Panel", arg_str[:50])
        return {"success": True, "summary": "✅ Hoş geldin mesajı güncellendi."}

    if cmd_name == "butonmetni":
        if not arg_str:
            return {"success": False, "error": "Kullanım: /butonmetni <yazı>"}
        database.update_group_setting(chat_id, "btn_text", arg_str)
        database.log_action(chat_id, "CMD_BTN_TEXT", user_id, "Panel", arg_str[:40])
        return {"success": True, "summary": "✅ Hoş geldin buton metni güncellendi."}

    if cmd_name == "butonlinki":
        if not arg_str:
            return {"success": False, "error": "Kullanım: /butonlinki <url veya @kullaniciadi>"}
        resolved_url = normalize_button_url(arg_str)
        if not resolved_url:
            return {"success": False, "error": "Geçerli bir link veya @kullaniciadi girin."}
        database.update_group_setting(chat_id, "btn_url", resolved_url)
        database.log_action(chat_id, "CMD_BTN_URL", user_id, "Panel", resolved_url[:60])
        return {"success": True, "summary": f"✅ Hoş geldin butonu güncellendi ({resolved_url})."}

    if cmd_name == "duyurubutonmetni":
        if not arg_str:
            return {"success": False, "error": "Kullanım: /duyurubutonmetni <yazı>"}
        database.update_group_setting(chat_id, "announcement_btn_text", arg_str)
        database.log_action(chat_id, "CMD_ANN_BTN_TEXT", user_id, "Panel", arg_str[:40])
        return {"success": True, "summary": "✅ Varsayılan duyuru buton metni güncellendi."}

    if cmd_name == "duyurubutonlinki":
        if not arg_str:
            return {"success": False, "error": "Kullanım: /duyurubutonlinki <url veya @kullaniciadi>"}
        resolved_url = normalize_button_url(arg_str)
        if not resolved_url:
            return {"success": False, "error": "Geçerli bir link veya @kullaniciadi girin."}
        database.update_group_setting(chat_id, "announcement_btn_url", resolved_url)
        database.log_action(chat_id, "CMD_ANN_BTN_URL", user_id, "Panel", resolved_url[:60])
        return {"success": True, "summary": f"✅ Varsayılan duyuru butonu güncellendi ({resolved_url})."}

    if cmd_name == "duyuru":
        def_settings = database.get_announcement_settings(chat_id)
        btn_text = def_settings.get("announcement_btn_text", def_settings.get("btn_text", ""))
        btn_url = def_settings.get("announcement_btn_url", def_settings.get("btn_url", ""))
        msg_text = arg_str
        if "|" in arg_str:
            segs = [s.strip() for s in arg_str.split("|")]
            msg_text = segs[0]
            if len(segs) > 1 and segs[1]:
                btn_text = segs[1]
            if len(segs) > 2 and segs[2]:
                btn_url = segs[2]
        if not msg_text and not media_rec:
            return {"success": False, "error": "Duyuru metni veya medya belirtin."}

        resolved_url = normalize_button_url(btn_url)
        reply_markup = _build_url_markup(btn_text, resolved_url)

        if bot:
            if media_rec:
                f_stream = io.BytesIO(raw_bytes)
                f_stream.name = media_rec["filename"]
                if media_rec["kind"] == "video":
                    sent = await bot.send_video(chat_id=chat_id, video=f_stream, caption=msg_text or None, reply_markup=reply_markup)
                elif media_rec["kind"] == "audio":
                    sent = await bot.send_audio(chat_id=chat_id, audio=f_stream, caption=msg_text or None, title=media_rec["filename"], reply_markup=reply_markup)
                elif media_rec["kind"] == "photo":
                    sent = await bot.send_photo(chat_id=chat_id, photo=f_stream, caption=msg_text or None, reply_markup=reply_markup)
                else:
                    sent = await bot.send_document(chat_id=chat_id, document=f_stream, caption=msg_text or None, reply_markup=reply_markup)
            else:
                sent = await bot.send_message(chat_id=chat_id, text=msg_text, reply_markup=reply_markup)
            if sent:
                try:
                    await bot.pin_chat_message(chat_id=chat_id, message_id=sent.message_id, disable_notification=False)
                except Exception:
                    pass

        database.save_template_db(
            chat_id,
            "announcement",
            f"Panel Duyuru: {(msg_text or upload_name)[:24]}",
            msg_text,
            media_rec["url"] if media_rec else "",
            btn_text,
            resolved_url,
            0,
        )
        _append_live_chat_item(
            chat_id,
            {
                "id": f"ann_{int(datetime.now().timestamp() * 1000)}",
                "chat_id": chat_id,
                "sender": "📢 Duyuru (Sabitlendi)",
                "sender_id": user_id,
                "direction": "outgoing",
                "text": msg_text,
                "media_kind": media_rec["kind"] if media_rec else "",
                "media_url": media_rec["url"] if media_rec else "",
                "media_name": media_rec["filename"] if media_rec else "",
                "btn_text": btn_text if resolved_url else "",
                "btn_url": resolved_url,
                "pinned": True,
                "timestamp": datetime.now().strftime("%H:%M:%S"),
            },
        )
        database.log_action(chat_id, "CMD_DUYURU", user_id, "Panel", (msg_text or upload_name)[:50])
        return {"success": True, "summary": "📌 Duyuru gruba gönderildi ve sabitlendi."}

    if cmd_name == "zamanladur" or (cmd_name == "zamanla" and arg_str.lower().startswith("dur")):
        job_to_remove = database.get_latest_scheduled_job(chat_id)
        if not job_to_remove:
            return {"success": False, "error": "Aktif zamanlanmış görev bulunamadı."}
        try:
            scheduler.remove_job(job_to_remove["job_id"])
        except Exception:
            pass
        database.remove_scheduled_job_db(job_to_remove["job_id"])
        database.log_action(chat_id, "CMD_ZAMANLADUR", user_id, "Panel", "Zamanlı görev durduruldu.")
        return {"success": True, "summary": "🛑 Zamanlanmış duyuru durduruldu."}

    if cmd_name == "zamanla":
        btn_text, btn_url, minutes, msg_text = "", "", 0, ""
        if "|" in arg_str:
            segs = [s.strip() for s in arg_str.split("|")]
            if not segs or not segs[0].isdigit():
                return {"success": False, "error": "Dakika sayısal olmalıdır."}
            minutes = int(segs[0])
            msg_text = segs[1] if len(segs) > 1 else ""
            btn_text = segs[2] if len(segs) > 2 else ""
            btn_url = segs[3] if len(segs) > 3 else ""
        else:
            segs = arg_str.split(maxsplit=1)
            if not segs or not segs[0].isdigit():
                return {"success": False, "error": "Kullanım: /zamanla <dakika> <mesaj>"}
            minutes = int(segs[0])
            msg_text = segs[1] if len(segs) > 1 else ""

        if minutes < 1:
            return {"success": False, "error": "Dakika en az 1 olmalıdır."}

        sched_settings = database.get_announcement_settings(chat_id)
        if not btn_text:
            btn_text = sched_settings.get("scheduled_btn_text", "")
        if not btn_url:
            btn_url = sched_settings.get("scheduled_btn_url", "")
        resolved_url = normalize_button_url(btn_url)

        media_url = media_rec["url"] if media_rec else ""
        job_id = hashlib.md5(f"{chat_id}_{minutes}_{msg_text[:20]}_{media_url[-12:]}".encode()).hexdigest()
        scheduler.add_job(
            send_periodic_announcement,
            "interval",
            minutes=minutes,
            args=[bot, chat_id, msg_text, btn_text, resolved_url, media_url],
            id=job_id,
            replace_existing=True,
        )
        database.save_scheduled_job(job_id, chat_id, minutes, msg_text, btn_text, resolved_url, media_url)
        database.save_template_db(chat_id, "schedule", f"Panel Zamanlı ({minutes}dk)", msg_text, media_url, btn_text, resolved_url, minutes)
        database.log_action(chat_id, "CMD_ZAMANLA", user_id, "Panel", f"Her {minutes} dk başlatıldı.")
        return {"success": True, "summary": f"⏰ Her {minutes} dakikada bir çalışacak duyuru başlatıldı."}

    if cmd_name in {"defol", "undefol", "itaat", "unitaat", "uyari", "warn", "unuyari", "unwarn"}:
        if not arg_str:
            return {"success": False, "error": f"Hedef kullanıcı belirtin: /{cmd_name} <kullanıcı>"}
        clean_target = arg_str.split()[0].lstrip("@").lower()
        target_id = (
            int(clean_target)
            if clean_target.isdigit() or (clean_target.startswith("-") and clean_target[1:].isdigit())
            else (database.get_user_id_by_username(chat_id, clean_target) or database.get_user_id_by_username(0, clean_target))
        )
        if not target_id:
            return {"success": False, "error": f"@{clean_target} için kullanıcı ID bulunamadı."}

        if cmd_name in {"uyari", "warn"}:
            w_cnt = database.add_warning(target_id)
            if w_cnt >= 3:
                if bot:
                    try:
                        await bot.ban_chat_member(chat_id=chat_id, user_id=target_id)
                    except Exception:
                        pass
                database.reset_warnings(target_id)
                database.log_action(chat_id, "CMD_AUTO_BAN", user_id, clean_target, "3 uyarı ile banlandı.")
                return {"success": True, "summary": f"🚫 @{clean_target} 3 uyarıya ulaştı ve banlandı."}
            database.log_action(chat_id, "CMD_WARN", user_id, clean_target, f"Uyarı ({w_cnt}/3)")
            return {"success": True, "summary": f"⚠️ @{clean_target} uyarıldı ({w_cnt}/3)."}

        if cmd_name in {"unuyari", "unwarn"}:
            database.reset_warnings(target_id)
            database.log_action(chat_id, "CMD_UNWARN", user_id, clean_target, "Uyarılar sıfırlandı.")
            return {"success": True, "summary": f"✅ @{clean_target} uyarıları sıfırlandı."}

        act_map = {"defol": "ban", "undefol": "unban", "itaat": "mute", "unitaat": "unmute"}
        mapped_act = act_map[cmd_name]
        if bot:
            if mapped_act == "ban":
                await bot.ban_chat_member(chat_id=chat_id, user_id=target_id)
            elif mapped_act == "unban":
                await bot.unban_chat_member(chat_id=chat_id, user_id=target_id, only_if_banned=True)
            elif mapped_act == "mute":
                await bot.restrict_chat_member(chat_id=chat_id, user_id=target_id, permissions=ChatPermissions(can_send_messages=False))
            elif mapped_act == "unmute":
                await bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=target_id,
                    permissions=ChatPermissions(
                        can_send_messages=True,
                        can_send_polls=True,
                        can_send_other_messages=True,
                        can_add_web_page_previews=True,
                    ),
                )
        database.log_action(chat_id, f"CMD_{mapped_act.upper()}", user_id, clean_target, f"ID: {target_id}")
        return {"success": True, "summary": f"✅ /{cmd_name} komutu @{clean_target} için uygulandı."}

    return {"success": False, "error": f"Bilinmeyen komut: /{cmd_name}"}


@app.post("/api/yt-cards/save")
async def api_yt_cards_save(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0) or 0)
        chat_id = int(data.get("chat_id", 0) or 0)
        if not _has_staff_access(user_id, chat_id):
            return {"success": False, "error": "Yetkisiz!"}
        _yt_suite_by_group[chat_id] = {
            "cards": data.get("cards") or [],
            "introTitle": str(data.get("introTitle") or "⚜️ YT KİMLİK KARTLARI YAYINI"),
            "introMsg": str(data.get("introMsg") or ""),
            "introMediaSrc": str(data.get("introMediaSrc") or ""),
            "introMediaKind": str(data.get("introMediaKind") or ""),
            "minutes": max(1, int(data.get("minutes") or 15)),
        }
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/yt-cards/publish")
async def api_yt_cards_publish(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0) or 0)
        chat_id = int(data.get("chat_id", 0) or 0)
        if not _has_staff_access(user_id, chat_id):
            return {"success": False, "error": "Yetkisiz!"}
        payload = data.get("suite") or _yt_suite_by_group.get(chat_id) or {}
        _yt_suite_by_group[chat_id] = {**payload, "minutes": max(1, int(payload.get("minutes") or 15))}
        await run_yt_cards_broadcast_job(chat_id, _yt_suite_by_group[chat_id])
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/yt-cards/schedule")
async def api_yt_cards_schedule(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0) or 0)
        chat_id = int(data.get("chat_id", 0) or 0)
        enabled = bool(data.get("enabled", True))
        minutes = max(1, int(data.get("minutes") or 15))
        if not _has_staff_access(user_id, chat_id):
            return {"success": False, "error": "Yetkisiz!"}

        job_id = f"yt_suite_job_{chat_id}"
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass

        if enabled:
            payload = data.get("suite") or _yt_suite_by_group.get(chat_id) or {}
            payload = {**payload, "minutes": minutes}
            _yt_suite_by_group[chat_id] = payload
            scheduler.add_job(
                run_yt_cards_broadcast_job,
                "interval",
                minutes=minutes,
                args=[chat_id, payload],
                id=job_id,
                replace_existing=True,
            )
            database.log_action(chat_id, "YT_SCHEDULE_START", user_id, "Panel", f"Her {minutes} dk YT kart yayını başlatıldı.")
            return {"success": True, "enabled": True, "minutes": minutes}

        database.log_action(chat_id, "YT_SCHEDULE_STOP", user_id, "Panel", "YT kart süreli yayını durduruldu.")
        return {"success": True, "enabled": False, "minutes": minutes}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/stats")
async def api_get_stats():
    return database.get_bot_statistics()


@app.get("/api/logs")
async def api_get_logs(filter: str = "all", limit: int = 100):
    try:
        return database.get_recent_logs(limit=limit, log_filter=filter)
    except Exception:
        return []


@app.post("/api/logs/clear")
async def api_clear_logs(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0))
        days = int(data.get("days", 0))
        if not database.is_authorized_staff(user_id) and not _is_founder_id(user_id):
            return {"success": False, "error": "Yetkisiz!"}
        database.clear_logs_by_retention(days)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/admin-stats")
async def api_get_admin_stats():
    return database.get_admin_performance_stats()


@app.get("/api/groups")
async def api_get_groups():
    return database.get_bot_groups()


@app.post("/api/verify-admin")
async def api_verify_admin(request: Request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    if _is_founder_id(user_id):
        return {"authorized": True, "is_founder": True}
    if database.is_authorized_staff(user_id):
        return {
            "authorized": True,
            "is_founder": False,
            "permissions": database.get_staff_permissions(user_id),
        }
    if not FOUNDER_ID:
        return {"authorized": True, "is_founder": True}
    return {"authorized": False}


@app.post("/api/staff/list")
async def api_get_staff_list(request: Request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    chat_id = int(data.get("chat_id", 0))
    if not database.is_authorized_staff(user_id) and not _is_founder_id(user_id):
        return {"success": False, "error": "Yetkisiz!"}
    return database.get_all_staff(chat_id)


@app.post("/api/staff/add")
async def api_add_staff(request: Request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    chat_id = int(data.get("chat_id", 0))
    input_value = str(data.get("staff_input", "")).strip()
    full_name = str(data.get("full_name", "🛡️ Muhafız")).strip() or "🛡️ Muhafız"
    if not _is_founder_id(user_id) and not database.is_authorized_staff(user_id):
        return {"success": False, "error": "Yetkisiz!"}
    if not input_value:
        return {"success": False, "error": "Boş değer"}
    clean_val = input_value.lstrip("@").lower()
    target_id = (
        int(clean_val)
        if clean_val.isdigit() or (clean_val.startswith("-") and clean_val[1:].isdigit())
        else (
            database.get_user_id_by_username(chat_id, clean_val)
            or int(hashlib.md5(clean_val.encode()).hexdigest()[:8], 16)
        )
    )
    database.add_staff_member(target_id, clean_val, full_name, user_id, chat_id)
    database.log_action(chat_id, "STAFF_ADD", user_id, clean_val, f"Yetkili eklendi: {full_name} (ID: {target_id})")
    return {"success": True, "target_id": target_id}


@app.post("/api/staff/toggle")
async def api_toggle_staff_perm(request: Request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    target_id = int(data.get("target_id", 0))
    chat_id = int(data.get("chat_id", 0))
    perm_field = str(data.get("perm", ""))
    if not _is_founder_id(user_id):
        database.record_suspicious_ai_alert(user_id, chat_id, "STAFF_TOGGLE", f"Yetkisiz yetki değiştirme girişimi ({perm_field})", 95)
        return {"success": False, "error": "Sadece Kurucu yetki değiştirebilir!"}
    if perm_field in ["can_ban", "can_mute"]:
        new_val = database.toggle_staff_permission(target_id, chat_id, perm_field)
        if new_val is not None:
            database.log_action(
                chat_id,
                "STAFF_PERM",
                user_id,
                str(target_id),
                f"{perm_field} -> {'AÇIK' if new_val else 'KAPALI'}",
            )
            return {"success": True, "new_val": bool(new_val)}
    return {"success": False, "error": "Geçersiz izin alanı."}


@app.post("/api/staff/remove")
async def api_remove_staff(request: Request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    target_id = int(data.get("target_id", 0))
    chat_id = int(data.get("chat_id", 0))
    if not _is_founder_id(user_id):
        return {"success": False, "error": "Yetkisiz!"}
    database.remove_staff_member(target_id, chat_id)
    database.log_action(chat_id, "STAFF_REMOVE", user_id, str(target_id), "Yetkili silindi.")
    return {"success": True}


@app.post("/api/member/action")
async def api_member_action(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0))
        target_input = str(data.get("target", "")).strip()
        action = str(data.get("action", "")).strip()
        chat_id = int(data.get("chat_id", 0))

        founder = _is_founder_id(user_id)
        if not founder and not database.is_authorized_staff(user_id, chat_id):
            database.record_suspicious_ai_alert(user_id, chat_id, action, "Yetkisiz üye işlemi girişimi", 88)
            return {"success": False, "error": "⛔ Yetkisiz erişim!"}

        if not founder:
            perms = database.get_staff_permissions(user_id, chat_id)
            if action in ["ban", "unban"] and not perms.get("can_ban", True):
                database.record_suspicious_ai_alert(user_id, chat_id, action, "Kapalı olan BAN yetkisi ile işlem denemesi", 90)
                return {"success": False, "error": "❌ Ban yetkiniz kapalı!"}
            if action in ["mute", "unmute"] and not perms.get("can_mute", True):
                database.record_suspicious_ai_alert(user_id, chat_id, action, "Kapalı olan MUTE yetkisi ile işlem denemesi", 90)
                return {"success": False, "error": "❌ Mute yetkiniz kapalı!"}

        if not tg_application or not tg_application.bot:
            return {"success": False, "error": "Bot aktif değil!"}

        bot = tg_application.bot
        clean_target = target_input.lstrip("@").lower()
        target_id = (
            int(clean_target)
            if clean_target.isdigit() or (clean_target.startswith("-") and clean_target[1:].isdigit())
            else database.get_user_id_by_username(chat_id, clean_target)
        )
        if not target_id and chat_id == 0:
            for g in database.get_bot_groups():
                uid = database.get_user_id_by_username(g["chat_id"], clean_target)
                if uid:
                    target_id = uid
                    break

        if not target_id:
            return {"success": False, "error": "Kullanıcı bulunamadı!"}

        target_chats = [g["chat_id"] for g in database.get_bot_groups()] if chat_id == 0 else [chat_id]
        for cid in target_chats:
            try:
                if action == "ban":
                    await bot.ban_chat_member(chat_id=cid, user_id=target_id)
                    database.log_action(cid, "WEB_BAN", user_id, clean_target, f"Banlandı (ID: {target_id})")
                elif action == "unban":
                    await bot.unban_chat_member(chat_id=cid, user_id=target_id, only_if_banned=True)
                    database.log_action(cid, "WEB_UNBAN", user_id, clean_target, f"Banı kaldırıldı (ID: {target_id})")
                elif action == "mute":
                    await bot.restrict_chat_member(chat_id=cid, user_id=target_id, permissions=ChatPermissions(can_send_messages=False))
                    database.log_action(cid, "WEB_MUTE", user_id, clean_target, f"Susturuldu (ID: {target_id})")
                elif action == "unmute":
                    perms_chat = ChatPermissions(
                        can_send_messages=True,
                        can_send_polls=True,
                        can_send_other_messages=True,
                        can_add_web_page_previews=True,
                    )
                    await bot.restrict_chat_member(chat_id=cid, user_id=target_id, permissions=perms_chat)
                    database.log_action(cid, "WEB_UNMUTE", user_id, clean_target, f"Susturması kaldırıldı (ID: {target_id})")
            except Exception as sub_e:
                logger.error(f"Grup {cid} hata: {sub_e}")

        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/settings/update")
async def api_update_settings(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0))
        chat_id = int(data.get("chat_id", 0))
        if not database.is_authorized_staff(user_id) and not _is_founder_id(user_id):
            return {"success": False, "error": "Yetkisiz!"}
        if chat_id:
            url_keys = {"btn_url", "announcement_btn_url", "scheduled_btn_url"}
            for key in [
                "welcome_msg",
                "btn_text",
                "btn_url",
                "media_url",
                "announcement_btn_text",
                "announcement_btn_url",
                "scheduled_btn_text",
                "scheduled_btn_url",
            ]:
                if key in data:
                    val = normalize_button_url(data[key]) if key in url_keys else data[key]
                    database.update_group_setting(chat_id, key, val)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


class TemplateData(BaseModel):
    user_id: int
    chat_id: int
    name: str
    msg: str
    media: Optional[str] = ""
    btn_text: Optional[str] = ""
    btn_url: Optional[str] = ""
    mins: Optional[int] = 0
    template_id: Optional[int] = None


@app.post("/api/templates/list")
async def api_list_templates(request: Request):
    try:
        data = await request.json()
        chat_id = int(data.get("chat_id", 0))
        return database.get_group_templates(chat_id)
    except Exception:
        return {"announcements": [], "schedules": []}


@app.post("/api/templates/save-announcement")
async def api_save_announcement(data: TemplateData):
    try:
        founder = _is_founder_id(data.user_id)
        if not database.is_authorized_staff(data.user_id) and not founder:
            return {"success": False, "error": "Yetkisiz!"}
        resolved_url = normalize_button_url(data.btn_url)
        database.save_template_db(
            data.chat_id,
            "announcement",
            data.name,
            data.msg,
            data.media,
            data.btn_text,
            resolved_url,
            0,
            data.template_id,
        )
        database.log_action(data.chat_id, "SAVE_ANN_TEMPLATE", data.user_id, "Admin", f"Duyuru şablonu: {data.name}")
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/templates/save-schedule")
async def api_save_schedule(data: TemplateData):
    try:
        founder = _is_founder_id(data.user_id)
        if not database.is_authorized_staff(data.user_id) and not founder:
            return {"success": False, "error": "Yetkisiz!"}
        resolved_url = normalize_button_url(data.btn_url)
        database.save_template_db(
            data.chat_id,
            "schedule",
            data.name,
            data.msg,
            data.media,
            data.btn_text,
            resolved_url,
            data.mins,
            data.template_id,
        )
        database.log_action(data.chat_id, "SAVE_SCH_TEMPLATE", data.user_id, "Admin", f"Zamanlama şablonu: {data.name}")
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/templates/delete")
async def api_delete_template(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0))
        chat_id = int(data.get("chat_id", 0))
        template_id = data.get("template_id")
        founder = _is_founder_id(user_id)
        if not database.is_authorized_staff(user_id) and not founder:
            return {"success": False, "error": "Yetkisiz!"}
        database.database_delete_template_db(chat_id, template_id)
        database.log_action(data.chat_id, "DELETE_TEMPLATE", user_id, "Admin", f"Şablon silindi ID: {template_id}")
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _serve_html(filename: str):
    paths_to_check = [os.path.join(PUBLIC_DIR, filename), os.path.join(BASE_DIR, filename)]
    for path in paths_to_check:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return HTMLResponse(
                        content=f.read(),
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
                    )
            except Exception as e:
                logger.error(f"HTML hata ({filename}): {e}")
    return HTMLResponse(content=f"{filename} bulunamadı!", status_code=500)


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def handle_root():
    return _serve_html("index.html")


async def _delete_after_delay(context, chat_id, message_id, delay=5):
    await asyncio.sleep(delay)
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def send_auto_delete_message(context, chat_id, text, delay=5):
    try:
        msg = await context.bot.send_message(chat_id=chat_id, text=text)
        asyncio.create_task(_delete_after_delay(context, chat_id, msg.message_id, delay))
    except Exception as e:
        logger.error(f"Mesaj hata: {e}")


async def is_user_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, action_type="general") -> bool:
    chat_id = update.effective_chat.id
    user = update.effective_user
    if not user:
        return False
    if _is_founder_id(user.id):
        return True

    if action_type == "ban" and database.is_perm_explicitly_disabled_in_staff(user.id, chat_id, "can_ban"):
        database.record_suspicious_ai_alert(user.id, chat_id, "BOT_BAN", "Kapalı olan BAN yetkisi ile komut denemesi", 90)
        await send_auto_delete_message(context, chat_id, "❌ Ban yetkiniz kapalı!", 4)
        return False

    if action_type == "mute" and database.is_perm_explicitly_disabled_in_staff(user.id, chat_id, "can_mute"):
        database.record_suspicious_ai_alert(user.id, chat_id, "BOT_MUTE", "Kapalı olan MUTE yetkisi ile komut denemesi", 90)
        await send_auto_delete_message(context, chat_id, "❌ Mute yetkiniz kapalı!", 4)
        return False

    if database.is_authorized_staff(user.id, chat_id):
        perms = database.get_staff_permissions(user.id, chat_id)
        if action_type == "ban" and not perms.get("can_ban", True):
            await send_auto_delete_message(context, chat_id, "❌ Ban yetkiniz kapalı!", 4)
            return False
        if action_type == "mute" and not perms.get("can_mute", True):
            await send_auto_delete_message(context, chat_id, "❌ Mute yetkiniz kapalı!", 4)
            return False
        return True

    if update.effective_chat.type in ["group", "supergroup"]:
        try:
            member = await context.bot.get_chat_member(chat_id, user.id)
            if member.status in ["administrator", "creator"]:
                return True
        except Exception:
            pass
    else:
        return True

    await send_auto_delete_message(context, chat_id, "❌ Yetkiniz yok!", 4)
    return False


async def get_target_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if update.message and update.message.reply_to_message:
        target = update.message.reply_to_message.from_user
        if target and target.username:
            database.save_user(chat_id, target.id, target.username.lower())
        return target
    if context.args:
        clean_arg = context.args[0].strip().lstrip("@").lower()
        if clean_arg.isdigit() or (clean_arg.startswith("-") and clean_target[1:].isdigit()):
            try:
                member = await context.bot.get_chat_member(chat_id, int(clean_arg))
                return member.user
            except Exception:
                class TempUser:
                    def __init__(self, uid):
                        self.id, self.full_name, self.username = uid, f"Kullanıcı_{uid}", f"id_{uid}"

                return TempUser(int(clean_arg))
        else:
            db_uid = database.get_user_id_by_username(chat_id, clean_arg) or database.get_user_id_by_username(0, clean_arg)
            if db_uid:
                try:
                    return (await context.bot.get_chat_member(chat_id, db_uid)).user
                except Exception:
                    pass

            class UsernameTarget:
                def __init__(self, uname):
                    self.id, self.full_name, self.username = f"@{uname}", f"@{uname}", uname

            return UsernameTarget(clean_arg)
    return None


async def send_periodic_announcement(bot, chat_id, text, btn_text, btn_url, media_url):
    try:
        current_bot = bot or (tg_application and tg_application.bot)
        if not current_bot:
            return
        if not btn_text or not btn_url:
            sched_settings = database.get_announcement_settings(chat_id)
            if not btn_text:
                btn_text = sched_settings.get("scheduled_btn_text", "")
            if not btn_url:
                btn_url = sched_settings.get("scheduled_btn_url", "")

        reply_markup = _build_url_markup(btn_text, btn_url)

        media_str = str(media_url or "").strip()
        if media_str.startswith("/api/group/media/"):
            raw_bytes, ct, fname = _load_media_bytes_from_src(media_str)
            if raw_bytes:
                stream = io.BytesIO(raw_bytes)
                stream.name = fname or "media.bin"
                kind = _detect_media_kind(fname, ct)
                if kind == "video":
                    await current_bot.send_video(chat_id=chat_id, video=stream, caption=text or None, reply_markup=reply_markup)
                elif kind == "audio":
                    await current_bot.send_audio(chat_id=chat_id, audio=stream, caption=text or None, title=fname, reply_markup=reply_markup)
                elif kind == "photo":
                    await current_bot.send_photo(chat_id=chat_id, photo=stream, caption=text or None, reply_markup=reply_markup)
                else:
                    await current_bot.send_document(chat_id=chat_id, document=stream, caption=text or None, reply_markup=reply_markup)
                return
        if media_str.startswith("video:"):
            video_file_id = media_str.split(":", 1)[1].strip()
            await current_bot.send_video(chat_id=chat_id, video=video_file_id, caption=text or None, reply_markup=reply_markup)
        elif media_str:
            await current_bot.send_photo(chat_id=chat_id, photo=media_str, caption=text or None, reply_markup=reply_markup)
        else:
            await current_bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
    except Exception as e:
        logger.error(f"Zamanlı duyuru hata: {e}")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type in ["group", "supergroup"]:
        await _refresh_group_info_if_needed(context.bot, chat.id, chat.title or "Grup", force=True)
        try:
            await update.message.delete()
        except Exception:
            pass
        return

    welcome_text = (
        "🤖 Grup Yönetim & Golden Staff Güvenlik Botu\n\n"
        "📜 Yönetici Komutları:\n"
        "- /welcome <mesaj> - Hoş geldin mesajı\n"
        "- /butonmetni <yazı> - Hoş geldin butonu yazısı\n"
        "- /butonlinki <url veya @kullaniciadi> - Hoş geldin butonu linki / DM\n"
        "- /duyuru <mesaj> - Duyuru gönder (Otomatik Pinlenir)\n"
        "- /duyuru <mesaj> | <buton metni> | <link veya @kullaniciadi> - Özel butonlu duyuru\n"
        "- /duyurubutonmetni <yazı> - Varsayılan duyuru butonu yazısı\n"
        "- /duyurubutonlinki <url veya @kullaniciadi> - Varsayılan duyuru butonu linki / DM\n"
        "- /zamanla <dakika> <mesaj> - Periyodik duyuru başlat\n"
        "- /zamanla <dakika> | <mesaj> | <buton metni> | <link veya @kullaniciadi> - Butonlu periyodik duyuru\n"
        "- /zamanladur veya /zamanla dur - Zamanlanmış paylaşımı durdur\n"
        "- /defol <kullanıcı> - Banla\n"
        "- /undefol <kullanıcı> - Ban kaldır\n"
        "- /itaat <kullanıcı> - Sustur\n"
        "- /unitaat <kullanıcı> - Susturma kaldır\n"
        "- /uyari <kullanıcı> - Uyarı ver (3 uyarıda otomatik banlar)\n"
        "- /unuyari <kullanıcı> - Uyarı sıfırla\n\n"
        "⚜️ Powered by 𝘽𝙍𝙀𝙎𝙆𝘼𝙑𝙄𝘾𝘼 🇷🇸"
    )
    base_url = os.environ.get("WEBAPP_URL", "https://golden-guardian-bot.onrender.com").rstrip("/")
    keyboard = [
        [InlineKeyboardButton(text="🛡️ Paneli Aç", web_app=WebAppInfo(url=f"{base_url}/"))],
    ]
    await update.message.reply_text(welcome_text, reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context):
        return
    text = " ".join(context.args)
    if text:
        database.update_group_setting(update.effective_chat.id, "welcome_msg", text)
        await send_auto_delete_message(context, update.effective_chat.id, "✅ Hoş geldin mesajı güncellendi!", 4)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_butonmetni(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context):
        return
    text = " ".join(context.args)
    if text:
        database.update_group_setting(update.effective_chat.id, "btn_text", text)
        await send_auto_delete_message(context, update.effective_chat.id, "✅ Hoş geldin buton metni güncellendi!", 4)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_butonlinki(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context):
        return
    if context.args:
        resolved = normalize_button_url(context.args[0])
        if resolved:
            database.update_group_setting(update.effective_chat.id, "btn_url", resolved)
            await send_auto_delete_message(context, update.effective_chat.id, "✅ Hoş geldin buton hedefi güncellendi!", 4)
        else:
            await send_auto_delete_message(context, update.effective_chat.id, "❌ Geçerli link veya @kullaniciadi girin!", 4)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_duyurubutonmetni(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context):
        return
    text = " ".join(context.args)
    if text:
        database.update_group_setting(update.effective_chat.id, "announcement_btn_text", text)
        await send_auto_delete_message(context, update.effective_chat.id, "✅ Duyuru buton metni güncellendi!", 4)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_duyurubutonlinki(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context):
        return
    if context.args:
        resolved = normalize_button_url(context.args[0])
        if resolved:
            database.update_group_setting(update.effective_chat.id, "announcement_btn_url", resolved)
            await send_auto_delete_message(context, update.effective_chat.id, "✅ Duyuru buton hedefi güncellendi!", 4)
        else:
            await send_auto_delete_message(context, update.effective_chat.id, "❌ Geçerli link veya @kullaniciadi girin!", 4)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_duyuru(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "general"):
        return
    chat_id = update.effective_chat.id
    reply = update.message.reply_to_message
    raw_text = update.message.text.partition(" ")[2].strip()

    photo_file_id = None
    video_file_id = None
    if reply:
        if reply.photo:
            photo_file_id = reply.photo[-1].file_id
        else:
            video_file_id = _extract_reply_video_id(reply)
        if not raw_text:
            raw_text = reply.caption or reply.text or ""

    if not raw_text and not photo_file_id and not video_file_id:
        await send_auto_delete_message(context, chat_id, "❌ Duyuru metni, görsel veya video belirtmelisiniz!", 4)
        try:
            await update.message.delete()
        except Exception:
            pass
        return

    def_settings = database.get_announcement_settings(chat_id)
    btn_text = def_settings.get("announcement_btn_text", def_settings.get("btn_text", ""))
    btn_url = def_settings.get("announcement_btn_url", def_settings.get("btn_url", ""))
    msg_text = raw_text

    if "|" in raw_text:
        parts = [p.strip() for p in raw_text.split("|")]
        msg_text = parts[0]
        if len(parts) > 1 and parts[1]:
            btn_text = parts[1]
        if len(parts) > 2 and parts[2]:
            btn_url = parts[2]

    resolved_url = normalize_button_url(btn_url)
    reply_markup = _build_url_markup(btn_text, resolved_url)

    try:
        stored_media = ""
        if video_file_id:
            sent_msg = await context.bot.send_video(
                chat_id=chat_id,
                video=video_file_id,
                caption=msg_text or None,
                reply_markup=reply_markup,
            )
            stored_media = f"video:{video_file_id}"
        elif photo_file_id:
            sent_msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=photo_file_id,
                caption=msg_text or None,
                reply_markup=reply_markup,
            )
            stored_media = photo_file_id
        else:
            sent_msg = await context.bot.send_message(
                chat_id=chat_id,
                text=msg_text,
                reply_markup=reply_markup,
            )

        await context.bot.pin_chat_message(chat_id=chat_id, message_id=sent_msg.message_id, disable_notification=False)
        admin_user = update.effective_user
        database.log_action(
            chat_id,
            "ANNOUNCEMENT",
            admin_user.id,
            f"@{admin_user.username or admin_user.first_name}",
            f"Duyuru: {(msg_text or 'Video')[:30]}...",
        )

        auto_name = f"Chat Duyurusu: {msg_text[:20]}..." if msg_text else "Chat Duyurusu"
        database.save_template_db(chat_id, "announcement", auto_name, msg_text, stored_media, btn_text, resolved_url, 0)
    except Exception as e:
        logger.error(f"Duyuru hata: {e}")
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_zamanladur(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "general"):
        return
    chat_id = update.effective_chat.id
    job_to_remove = database.get_latest_scheduled_job(chat_id)
    if job_to_remove:
        job_id = job_to_remove["job_id"]
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass
        database.remove_scheduled_job_db(job_id)
        admin_user = update.effective_user
        database.log_action(
            chat_id,
            "SCHEDULE_STOP",
            admin_user.id,
            f"@{admin_user.username or admin_user.first_name}",
            "Periyodik duyuru durduruldu.",
        )
        await send_auto_delete_message(context, chat_id, "🛑 Periyodik duyuru durduruldu!", 5)
    else:
        await send_auto_delete_message(context, chat_id, "❌ Aktif periyodik duyuru bulunamadı!", 5)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_zamanla(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "general"):
        return
    chat_id = update.effective_chat.id
    reply = update.message.reply_to_message
    raw_args = update.message.text.partition(" ")[2].strip()

    if raw_args.lower().startswith("dur"):
        return await cmd_zamanladur(update, context)

    media_url = ""
    if reply:
        if reply.photo:
            media_url = reply.photo[-1].file_id
        else:
            vid_id = _extract_reply_video_id(reply)
            if vid_id:
                media_url = f"video:{vid_id}"

    btn_text, btn_url, minutes, msg_text = "", "", 0, ""
    if "|" in raw_args:
        parts = [p.strip() for p in raw_args.split("|")]
        try:
            minutes = int(parts[0])
        except ValueError:
            await send_auto_delete_message(context, chat_id, "❌ Dakika sayısal olmalıdır!", 5)
            try:
                await update.message.delete()
            except Exception:
                pass
            return
        msg_text = parts[1] if len(parts) > 1 else ""
        btn_text = parts[2] if len(parts) > 2 else ""
        btn_url = parts[3] if len(parts) > 3 else ""
    else:
        parts = raw_args.split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            await send_auto_delete_message(context, chat_id, "❌ Format: /zamanla <dakika> <mesaj>", 6)
            try:
                await update.message.delete()
            except Exception:
                pass
            return
        minutes = int(parts[0])
        msg_text = parts[1] if len(parts) > 1 else ""

    if not msg_text and reply:
        msg_text = reply.caption or reply.text or ""

    if not btn_text or not btn_url:
        sched_settings = database.get_announcement_settings(chat_id)
        if not btn_text:
            btn_text = sched_settings.get("scheduled_btn_text", "")
        if not btn_url:
            btn_url = sched_settings.get("scheduled_btn_url", "")
    resolved_url = normalize_button_url(btn_url)

    job_id = hashlib.md5(f"{chat_id}_{minutes}_{msg_text[:20]}_{media_url[-12:]}".encode()).hexdigest()
    scheduler.add_job(
        send_periodic_announcement,
        "interval",
        minutes=minutes,
        args=[context.bot, chat_id, msg_text, btn_text, resolved_url, media_url],
        id=job_id,
        replace_existing=True,
    )

    database.save_scheduled_job(job_id, chat_id, minutes, msg_text, btn_text, resolved_url, media_url)
    auto_name = f"Chat Zamanlı ({minutes}dk): {msg_text[:15]}..." if msg_text else f"Periyodik {minutes}dk"
    database.save_template_db(chat_id, "schedule", auto_name, msg_text, media_url, btn_text, resolved_url, minutes)

    admin_user = update.effective_user
    database.log_action(
        chat_id,
        "SCHEDULE_START",
        admin_user.id,
        f"@{admin_user.username or admin_user.first_name}",
        f"Her {minutes} dk periyodik başlatıldı.",
    )
    await send_auto_delete_message(context, chat_id, f"✅ Her {minutes} dakikada bir paylaşılacak görev başlatıldı!", 5)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_defol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "ban"):
        return
    chat_id = update.effective_chat.id
    user = await get_target_user(update, context)
    if user:
        try:
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user.id)
            uname = getattr(user, "username", str(user.id))
            admin_user = update.effective_user
            database.log_action(
                chat_id,
                "BAN",
                admin_user.id,
                f"@{admin_user.username or admin_user.first_name}",
                f"@{uname} banlandı.",
            )
            await send_auto_delete_message(context, chat_id, f"🚫 @{uname} gruptan banlandı!", 5)
        except Exception as e:
            logger.error(f"Ban hata: {e}")
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_undefol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "ban"):
        return
    chat_id = update.effective_chat.id
    user = await get_target_user(update, context)
    if user:
        try:
            await context.bot.unban_chat_member(chat_id=chat_id, user_id=user.id, only_if_banned=True)
            uname = getattr(user, "username", str(user.id))
            admin_user = update.effective_user
            database.log_action(
                chat_id,
                "UNBAN",
                admin_user.id,
                f"@{admin_user.username or admin_user.first_name}",
                f"@{uname} banı kaldırıldı.",
            )
            await send_auto_delete_message(context, chat_id, f"✅ @{uname} banı kaldırıldı!", 5)
        except Exception as e:
            logger.error(f"Unban hata: {e}")
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_itaat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "mute"):
        return
    chat_id = update.effective_chat.id
    user = await get_target_user(update, context)
    if user:
        try:
            await context.bot.restrict_chat_member(chat_id=chat_id, user_id=user.id, permissions=ChatPermissions(can_send_messages=False))
            uname = getattr(user, "username", str(user.id))
            admin_user = update.effective_user
            database.log_action(
                chat_id,
                "MUTE",
                admin_user.id,
                f"@{admin_user.username or admin_user.first_name}",
                f"@{uname} susturuldu.",
            )
            await send_auto_delete_message(context, chat_id, f"🔇 @{uname} susturuldu!", 5)
        except Exception as e:
            logger.error(f"Mute hata: {e}")
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_unitaat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "mute"):
        return
    chat_id = update.effective_chat.id
    user = await get_target_user(update, context)
    if user:
        try:
            perms = ChatPermissions(
                can_send_messages=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            )
            await context.bot.restrict_chat_member(chat_id=chat_id, user_id=user.id, permissions=perms)
            uname = getattr(user, "username", str(user.id))
            admin_user = update.effective_user
            database.log_action(
                chat_id,
                "UNMUTE",
                admin_user.id,
                f"@{admin_user.username or admin_user.first_name}",
                f"@{uname} susturması kaldırıldı.",
            )
            await send_auto_delete_message(context, chat_id, f"🔊 @{uname} susturması kaldırıldı!", 5)
        except Exception as e:
            logger.error(f"Unmute hata: {e}")
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_uyari(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "ban"):
        return
    chat_id = update.effective_chat.id
    user = await get_target_user(update, context)
    if user:
        uname = getattr(user, "username", str(user.id))
        admin_user = update.effective_user
        current_warns = database.add_warning(user.id)
        if current_warns >= 3:
            try:
                await context.bot.ban_chat_member(chat_id=chat_id, user_id=user.id)
                database.reset_warnings(user.id)
                database.log_action(
                    chat_id,
                    "AUTO_BAN_WARN",
                    admin_user.id,
                    f"@{admin_user.username or admin_user.first_name}",
                    f"@{uname} 3 uyarı ile banlandı.",
                )
                await send_auto_delete_message(context, chat_id, f"🚫 @{uname} 3 uyarıyı aştığı için otomatik banlandı!", 6)
            except Exception as e:
                logger.error(f"Otomatik ban: {e}")
        else:
            database.log_action(
                chat_id,
                "WARN",
                admin_user.id,
                f"@{admin_user.username or admin_user.first_name}",
                f"@{uname} uyarıldı ({current_warns}/3).",
            )
            await send_auto_delete_message(context, chat_id, f"⚠️ @{uname} uyarıldı! ({current_warns}/3)", 5)
    try:
        await update.message.delete()
    except Exception:
        pass


async def cmd_unuyari(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_user_admin(update, context, "ban"):
        return
    chat_id = update.effective_chat.id
    user = await get_target_user(update, context)
    if user:
        uname = getattr(user, "username", str(user.id))
        admin_user = update.effective_user
        database.reset_warnings(user.id)
        database.log_action(
            chat_id,
            "UNWARN",
            admin_user.id,
            f"@{admin_user.username or admin_user.first_name}",
            f"@{uname} uyarıları sıfırlandı.",
        )
        await send_auto_delete_message(context, chat_id, f"✅ @{uname} uyarıları sıfırlandı!", 5)
    try:
        await update.message.delete()
    except Exception:
        pass


COMMAND_MAP = {
    "start": cmd_start,
    "help": cmd_start,
    "welcome": cmd_welcome,
    "butonmetni": cmd_butonmetni,
    "butonlinki": cmd_butonlinki,
    "duyurubutonmetni": cmd_duyurubutonmetni,
    "duyurubutonlinki": cmd_duyurubutonlinki,
    "duyuru": cmd_duyuru,
    "zamanla": cmd_zamanla,
    "zamanladur": cmd_zamanladur,
    "defol": cmd_defol,
    "undefol": cmd_undefol,
    "itaat": cmd_itaat,
    "unitaat": cmd_unitaat,
    "uyari": cmd_uyari,
    "warn": cmd_uyari,
    "unuyari": cmd_unuyari,
    "unwarn": cmd_unuyari,
}


async def master_message_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    user, chat, chat_id = update.effective_user, update.effective_chat, update.effective_chat.id
    if chat and chat.type in ["group", "supergroup"]:
        await _refresh_group_info_if_needed(context.bot, chat_id, chat.title or "Grup", force=False)

        sender_label = (
            f"@{user.username}"
            if (user and user.username)
            else ((user.full_name if user else "") or "Üye")
        )
        txt = msg.text or msg.caption or ""
        m_kind = ""
        m_url = ""
        m_name = ""

        try:
            if msg.photo and BOT_TOKEN:
                f_obj = await context.bot.get_file(msg.photo[-1].file_id)
                m_kind = "photo"
                m_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{f_obj.file_path}"
                m_name = "photo.jpg"
            elif msg.video and BOT_TOKEN:
                f_obj = await context.bot.get_file(msg.video.file_id)
                m_kind = "video"
                m_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{f_obj.file_path}"
                m_name = msg.video.file_name or "video.mp4"
            elif msg.audio and BOT_TOKEN:
                f_obj = await context.bot.get_file(msg.audio.file_id)
                m_kind = "audio"
                m_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{f_obj.file_path}"
                m_name = msg.audio.file_name or msg.audio.title or "audio.mp3"
            elif msg.document and BOT_TOKEN:
                f_obj = await context.bot.get_file(msg.document.file_id)
                m_kind = "document"
                m_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{f_obj.file_path}"
                m_name = msg.document.file_name or "dosya"
        except Exception:
            pass

        if txt or m_url:
            _append_live_chat_item(
                chat_id,
                {
                    "id": f"tg_{chat_id}_{msg.message_id}",
                    "chat_id": chat_id,
                    "sender": sender_label,
                    "sender_id": user.id if user else 0,
                    "direction": "incoming",
                    "text": txt,
                    "media_kind": m_kind,
                    "media_url": m_url,
                    "media_name": m_name,
                    "timestamp": datetime.now().strftime("%H:%M:%S"),
                },
            )

    if user and user.username:
        database.save_user(chat_id, user.id, user.username.lower())


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    uvicorn.run("main:app", host="0.0.0.0", port=port)
