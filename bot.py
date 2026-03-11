"""
File-To-Link Bot — Solution 1 (Hybrid: Koyeb + CF R2 + CF D1)
================================================================
Flow:
  User sends file → Pyrogram MTProto fetches (up to 4GB)
  → Streams to Cloudflare R2 via S3 API
  → Saves metadata to CF D1 via CF Worker API
  → Replies with Cloudflare CDN download link

Method 3 — Manual Delete Commands (Owner Only):
  /storage          → Show R2 usage stats
  /delete {token}   → Delete specific file from R2 + D1
  /clear            → Ask confirmation to delete ALL files
  /confirmclear     → Actually delete ALL files from R2 + D1
"""

import io
import time
import asyncio
import logging
import hashlib
import mimetypes
from datetime import datetime

import boto3
from botocore.config import Config as BotoConfig
import aiohttp
from aiohttp import web
from pyrogram import Client, filters, idle, enums
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
from config import Config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("FileBot")

# ── Pyrogram Client ───────────────────────────────────────────────────────────
bot = Client(
    "session",
    api_id    = Config.API_ID,
    api_hash  = Config.API_HASH,
    bot_token = Config.BOT_TOKEN,
    in_memory = True,
)

# ── R2 S3-Compatible Client ───────────────────────────────────────────────────
r2 = boto3.client(
    "s3",
    endpoint_url          = f"https://{Config.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id     = Config.R2_ACCESS_KEY,
    aws_secret_access_key = Config.R2_SECRET_KEY,
    config                = BotoConfig(
        signature_version = "s3v4",
        retries           = {"max_attempts": 3},
    ),
)

# ══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def fmt_size(b):
    if not b:
        return "Unknown"
    for u in ["B", "KB", "MB", "GB"]:
        if b < 1024:
            return f"{b:.1f} {u}"
        b /= 1024
    return f"{b:.2f} TB"

def get_media_info(msg: Message):
    media = (
        msg.document or msg.video or msg.audio or msg.photo
        or msg.voice or msg.video_note or msg.sticker or msg.animation
    )
    if not media:
        return None
    name = getattr(media, "file_name", None)
    if not name:
        types = {
            "video": "mp4", "audio": "mp3", "voice": "ogg",
            "photo": "jpg", "sticker": "webp", "animation": "gif",
            "video_note": "mp4",
        }
        for t, ext in types.items():
            if getattr(msg, t, None):
                name = f"{t}_{msg.id}.{ext}"
                break
        name = name or f"file_{msg.id}"
    return {
        "file_id"  : media.file_id,
        "file_name": name,
        "file_size": getattr(media, "file_size", 0) or 0,
        "mime_type": (
            getattr(media, "mime_type", None)
            or mimetypes.guess_type(name)[0]
            or "application/octet-stream"
        ),
    }

def make_token(file_id: str) -> str:
    return hashlib.sha256(file_id.encode()).hexdigest()[:32]

def build_links(token: str):
    base = Config.CF_WORKER_URL
    return f"{base}/dl/{token}", f"{base}/file/{token}"

def is_owner(msg: Message) -> bool:
    return bool(msg.from_user and msg.from_user.id == Config.OWNER_ID)

def api_headers():
    return {"X-API-Secret": Config.API_SECRET, "Content-Type": "application/json"}

# ══════════════════════════════════════════════════════════════════════════════
# CF WORKER API — Save / Delete / List metadata in D1
# ══════════════════════════════════════════════════════════════════════════════

async def api_save(token: str, info: dict):
    """Save file metadata to CF D1 via Worker API."""
    async with aiohttp.ClientSession() as s:
        await s.post(
            f"{Config.CF_WORKER_URL}/api/save",
            json={
                "token"    : token,
                "file_name": info["file_name"],
                "file_size": info["file_size"],
                "mime_type": info["mime_type"],
                "r2_key"   : token,
                "uploaded_at": datetime.utcnow().isoformat(),
            },
            headers=api_headers(),
        )

async def api_get(token: str) -> dict:
    """Get file metadata from CF D1."""
    async with aiohttp.ClientSession() as s:
        r = await s.get(
            f"{Config.CF_WORKER_URL}/api/get/{token}",
            headers=api_headers(),
        )
        return await r.json()

async def api_delete(token: str) -> dict:
    """Delete file metadata from CF D1."""
    async with aiohttp.ClientSession() as s:
        r = await s.delete(
            f"{Config.CF_WORKER_URL}/api/delete/{token}",
            headers=api_headers(),
        )
        return await r.json()

async def api_clear() -> dict:
    """Delete ALL file metadata from CF D1."""
    async with aiohttp.ClientSession() as s:
        r = await s.delete(
            f"{Config.CF_WORKER_URL}/api/clear",
            headers=api_headers(),
        )
        return await r.json()

async def api_list() -> dict:
    """List all files from CF D1."""
    async with aiohttp.ClientSession() as s:
        r = await s.get(
            f"{Config.CF_WORKER_URL}/api/list",
            headers=api_headers(),
        )
        return await r.json()

# ══════════════════════════════════════════════════════════════════════════════
# R2 OPERATIONS
# ══════════════════════════════════════════════════════════════════════════════

async def upload_to_r2(file_id: str, token: str, info: dict) -> bool:
    """
    Stream file from Telegram via Pyrogram → upload to Cloudflare R2.
    Uses multipart upload for files over 5MB (R2 requirement).
    """
    try:
        file_size = info["file_size"]
        mime      = info["mime_type"]
        file_name = info["file_name"]
        MIN_PART  = 5 * 1024 * 1024   # R2 minimum multipart size = 5MB

        if file_size and file_size > MIN_PART:
            # ── Multipart upload for large files ──────────────────────────────
            mpu = r2.create_multipart_upload(
                Bucket      = Config.R2_BUCKET_NAME,
                Key         = token,
                ContentType = mime,
                Metadata    = {"filename": file_name},
            )
            upload_id = mpu["UploadId"]
            parts     = []
            part_num  = 1
            buffer    = io.BytesIO()
            buf_size  = 0

            async for chunk in bot.stream_media(file_id):
                buffer.write(chunk)
                buf_size += len(chunk)

                if buf_size >= MIN_PART:
                    buffer.seek(0)
                    part = r2.upload_part(
                        Bucket     = Config.R2_BUCKET_NAME,
                        Key        = token,
                        UploadId   = upload_id,
                        PartNumber = part_num,
                        Body       = buffer.read(),
                    )
                    parts.append({"PartNumber": part_num, "ETag": part["ETag"]})
                    part_num += 1
                    buffer    = io.BytesIO()
                    buf_size  = 0

            # Upload remaining bytes as final part
            if buf_size > 0:
                buffer.seek(0)
                part = r2.upload_part(
                    Bucket     = Config.R2_BUCKET_NAME,
                    Key        = token,
                    UploadId   = upload_id,
                    PartNumber = part_num,
                    Body       = buffer.read(),
                )
                parts.append({"PartNumber": part_num, "ETag": part["ETag"]})

            r2.complete_multipart_upload(
                Bucket          = Config.R2_BUCKET_NAME,
                Key             = token,
                UploadId        = upload_id,
                MultipartUpload = {"Parts": parts},
            )

        else:
            # ── Single upload for small files ─────────────────────────────────
            buffer = io.BytesIO()
            async for chunk in bot.stream_media(file_id):
                buffer.write(chunk)
            buffer.seek(0)
            r2.put_object(
                Bucket      = Config.R2_BUCKET_NAME,
                Key         = token,
                Body        = buffer,
                ContentType = mime,
                Metadata    = {"filename": file_name},
            )

        return True

    except Exception as e:
        log.error(f"R2 upload error: {e}")
        return False


def r2_delete(token: str) -> bool:
    """Delete a file from R2 by its key (token)."""
    try:
        r2.delete_object(Bucket=Config.R2_BUCKET_NAME, Key=token)
        return True
    except Exception as e:
        log.error(f"R2 delete error: {e}")
        return False


def r2_storage_stats() -> dict:
    """Return total file count and bytes used in R2 bucket."""
    try:
        total_size  = 0
        total_files = 0
        paginator   = r2.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=Config.R2_BUCKET_NAME):
            for obj in page.get("Contents", []):
                total_size  += obj["Size"]
                total_files += 1
        return {"size": total_size, "files": total_files}
    except Exception as e:
        log.error(f"R2 stats error: {e}")
        return {"size": 0, "files": 0}

# ══════════════════════════════════════════════════════════════════════════════
# BOT HANDLERS
# ══════════════════════════════════════════════════════════════════════════════

@bot.on_message(filters.command("start") & (filters.private | filters.group))
async def cmd_start(_, msg: Message):
    btns = []
    if Config.UPDATES_CHANNEL:
        btns.append([InlineKeyboardButton(
            "📢 Updates Channel",
            url=f"https://t.me/{Config.UPDATES_CHANNEL}"
        )])
    await msg.reply_text(
        f"👋 <b>Hello {msg.from_user.first_name}!</b>\n\n"
        "📁 <b>File To Link Bot</b>\n"
        "Send any file up to <b>4 GB</b> and get an instant Cloudflare CDN link!\n\n"
        "⚡ <b>Stack:</b> Pyrogram MTProto + Cloudflare R2 + D1\n\n"
        "<b>Commands:</b>\n"
        "/start    — Welcome message\n"
        "/help     — How to use\n"
        "/ping     — Speed check\n\n"
        "<b>Owner Commands:</b>\n"
        "/storage         — R2 storage usage\n"
        "/delete {token}  — Delete a specific file\n"
        "/clear           — Delete all files",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(btns) if btns else None,
    )


@bot.on_message(filters.command("help") & (filters.private | filters.group))
async def cmd_help(_, msg: Message):
    await msg.reply_text(
        "📖 <b>Help</b>\n\n"
        "<b>Everyone:</b>\n"
        "/start — Welcome\n"
        "/help  — This message\n"
        "/ping  — Check bot speed\n\n"
        "<b>Owner only:</b>\n"
        "/storage          — Show R2 usage stats\n"
        "/delete {token}   — Delete a specific file\n"
        "/clear            — Delete ALL files (asks confirmation)\n\n"
        "<b>How to delete a file:</b>\n"
        "The token is shown when you upload a file.\n"
        "Example: <code>/delete abc123def456abc123def456abc12345</code>",
        parse_mode=enums.ParseMode.HTML,
    )


@bot.on_message(filters.command("ping") & (filters.private | filters.group))
async def cmd_ping(_, msg: Message):
    t = time.time()
    m = await msg.reply_text("🏓 Pinging…")
    ms = round((time.time() - t) * 1000)
    await m.edit_text(
        f"🏓 <b>Pong!</b>  <code>{ms}ms</code>\n"
        "🐍 Pyrogram · ☁️ Cloudflare R2 · 🗄️ D1",
        parse_mode=enums.ParseMode.HTML,
    )


# ── /storage ──────────────────────────────────────────────────────────────────
@bot.on_message(filters.command("storage") & filters.private)
async def cmd_storage(_, msg: Message):
    if not is_owner(msg):
        await msg.reply_text("❌ <b>Owner only command.</b>", parse_mode=enums.ParseMode.HTML)
        return

    m = await msg.reply_text("📊 <b>Fetching R2 stats…</b>", parse_mode=enums.ParseMode.HTML)

    stats   = await asyncio.get_event_loop().run_in_executor(None, r2_storage_stats)
    used_gb = stats["size"] / (1024 ** 3)
    free_gb = 10.0 - used_gb
    pct     = min((used_gb / 10.0) * 100, 100)
    filled  = int(pct / 5)
    bar     = "█" * filled + "░" * (20 - filled)

    await m.edit_text(
        f"📦 <b>R2 Storage — Free Tier (10 GB)</b>\n\n"
        f"<code>[{bar}] {pct:.1f}%</code>\n\n"
        f"📂 <b>Files stored:</b> {stats['files']}\n"
        f"💾 <b>Used:</b>  {fmt_size(stats['size'])}\n"
        f"✅ <b>Free:</b>  {free_gb:.2f} GB\n"
        f"📏 <b>Total:</b> 10.00 GB",
        parse_mode=enums.ParseMode.HTML,
    )


# ── /delete {token} ───────────────────────────────────────────────────────────
@bot.on_message(filters.command("delete") & filters.private)
async def cmd_delete(_, msg: Message):
    if not is_owner(msg):
        await msg.reply_text("❌ <b>Owner only command.</b>", parse_mode=enums.ParseMode.HTML)
        return

    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2:
        await msg.reply_text(
            "⚠️ <b>Usage:</b>\n<code>/delete {token}</code>\n\n"
            "<b>Example:</b>\n"
            "<code>/delete abc123def456abc123def456abc12345</code>\n\n"
            "💡 The token is shown after uploading a file.",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    token = parts[1].strip()
    m     = await msg.reply_text(
        f"🗑️ <b>Deleting…</b>\n<code>{token}</code>",
        parse_mode=enums.ParseMode.HTML,
    )

    # Delete from R2
    r2_ok = await asyncio.get_event_loop().run_in_executor(None, r2_delete, token)

    # Delete from D1 via CF Worker API
    d1_ok = False
    try:
        res   = await api_delete(token)
        d1_ok = res.get("success", False)
    except Exception as e:
        log.error(f"api_delete error: {e}")

    if r2_ok and d1_ok:
        await m.edit_text(
            f"✅ <b>File Deleted!</b>\n\n"
            f"🗑️ Removed from <b>R2 storage</b>\n"
            f"🗑️ Removed from <b>D1 database</b>\n\n"
            f"🔑 Token: <code>{token}</code>",
            parse_mode=enums.ParseMode.HTML,
        )
    elif r2_ok or d1_ok:
        await m.edit_text(
            f"⚠️ <b>Partial Delete</b>\n\n"
            f"R2 storage : {'✅ Deleted' if r2_ok else '❌ Failed / Not found'}\n"
            f"D1 database: {'✅ Deleted' if d1_ok else '❌ Failed / Not found'}\n\n"
            f"🔑 Token: <code>{token}</code>",
            parse_mode=enums.ParseMode.HTML,
        )
    else:
        await m.edit_text(
            f"❌ <b>Delete Failed</b>\n\n"
            f"Token not found in R2 or D1.\n"
            f"It may have already been deleted.\n\n"
            f"🔑 Token: <code>{token}</code>",
            parse_mode=enums.ParseMode.HTML,
        )


# ── /clear (asks confirmation) ────────────────────────────────────────────────
@bot.on_message(filters.command("clear") & filters.private)
async def cmd_clear(_, msg: Message):
    if not is_owner(msg):
        await msg.reply_text("❌ <b>Owner only command.</b>", parse_mode=enums.ParseMode.HTML)
        return

    # Get count first so user knows what they're deleting
    stats = await asyncio.get_event_loop().run_in_executor(None, r2_storage_stats)

    await msg.reply_text(
        f"⚠️ <b>Confirm Delete All Files</b>\n\n"
        f"📂 Files: <b>{stats['files']}</b>\n"
        f"💾 Size:  <b>{fmt_size(stats['size'])}</b>\n\n"
        f"This will permanently delete <b>ALL files</b> from R2 and D1.\n"
        f"This action <b>cannot be undone!</b>\n\n"
        f"To confirm, reply:\n<code>/confirmclear</code>",
        parse_mode=enums.ParseMode.HTML,
    )


# ── /confirmclear (actually deletes everything) ───────────────────────────────
@bot.on_message(filters.command("confirmclear") & filters.private)
async def cmd_confirm_clear(_, msg: Message):
    if not is_owner(msg):
        return

    m = await msg.reply_text(
        "🗑️ <b>Clearing all files…</b>\n<i>This may take a moment.</i>",
        parse_mode=enums.ParseMode.HTML,
    )

    # Get all tokens from D1
    tokens = []
    try:
        data   = await api_list()
        tokens = [row["token"] for row in data.get("files", [])]
    except Exception as e:
        log.error(f"api_list error: {e}")

    # Delete every file from R2
    r2_deleted = 0
    for token in tokens:
        ok = await asyncio.get_event_loop().run_in_executor(None, r2_delete, token)
        if ok:
            r2_deleted += 1

    # Clear all records from D1
    d1_deleted = 0
    try:
        res        = await api_clear()
        d1_deleted = res.get("deleted", 0)
    except Exception as e:
        log.error(f"api_clear error: {e}")

    await m.edit_text(
        f"✅ <b>All Files Cleared!</b>\n\n"
        f"🗑️ R2 files deleted:    <b>{r2_deleted}</b>\n"
        f"🗑️ D1 records deleted:  <b>{d1_deleted}</b>\n\n"
        f"💾 R2 storage is now <b>free!</b>",
        parse_mode=enums.ParseMode.HTML,
    )


# ── File handler — private + group ────────────────────────────────────────────
@bot.on_message(
    (filters.private | filters.group) &
    (filters.document | filters.video | filters.audio | filters.photo |
     filters.voice | filters.video_note | filters.animation | filters.sticker)
)
async def handle_file(_, msg: Message):
    info = get_media_info(msg)
    if not info:
        return

    token = make_token(info["file_id"])

    proc = await msg.reply_text(
        f"⬆️ <b>Uploading to Cloudflare R2…</b>\n\n"
        f"📄 {info['file_name']}\n"
        f"📦 {fmt_size(info['file_size'])}",
        parse_mode=enums.ParseMode.HTML,
    )

    start = time.time()
    ok    = await upload_to_r2(info["file_id"], token, info)

    if not ok:
        await proc.edit_text(
            "❌ <b>R2 Upload Failed.</b>\n\n"
            "Check R2 credentials in Koyeb env vars.",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    elapsed = round(time.time() - start, 1)

    # Save metadata to D1
    try:
        await api_save(token, info)
    except Exception as e:
        log.error(f"api_save error: {e}")

    dl, page = build_links(token)

    await proc.edit_text(
        f"✅ <b>Link Ready!</b>  <i>({elapsed}s)</i>\n\n"
        f"📄 <b>File:</b>   <code>{info['file_name']}</code>\n"
        f"📦 <b>Size:</b>   {fmt_size(info['file_size'])}\n"
        f"🏷️ <b>Type:</b>   <code>{info['mime_type']}</code>\n"
        f"☁️ <b>Stored:</b> Cloudflare R2\n\n"
        f"🔗 <b>Download Link:</b>\n<code>{dl}</code>\n\n"
        f"🌐 <b>Web Page:</b>\n<code>{page}</code>\n\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🔑 <b>Token:</b> <code>{token}</code>\n"
        f"<i>To delete: /delete {token}</i>",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⬇️ Download", url=dl),
            InlineKeyboardButton("🌐 Web Page", url=page),
        ]]),
    )


# ── Channel auto-link ─────────────────────────────────────────────────────────
@bot.on_message(
    filters.channel &
    (filters.document | filters.video | filters.audio |
     filters.photo | filters.animation)
)
async def handle_channel(client, msg: Message):
    info = get_media_info(msg)
    if not info:
        return
    try:
        token = make_token(info["file_id"])
        ok    = await upload_to_r2(info["file_id"], token, info)
        if not ok:
            return
        await api_save(token, info)
        dl, page = build_links(token)
        await client.edit_message_reply_markup(
            msg.chat.id, msg.id,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⬇️ Download", url=dl),
                InlineKeyboardButton("🌐 Web Page", url=page),
            ]]),
        )
    except Exception as e:
        log.error(f"Channel error: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# WEB SERVER (health check — downloads served by CF Worker)
# ══════════════════════════════════════════════════════════════════════════════

async def health_handler(_):
    return web.Response(text="OK")

async def home_handler(_):
    return web.Response(content_type="text/html", text="""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>File To Link Bot</title>
<style>body{background:#0f0f0f;color:#eee;font-family:sans-serif;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
.b{text-align:center}h1{color:#f6821f;font-size:2rem;margin-bottom:12px}
p{color:#888;margin-bottom:6px}.ok{color:#22c55e;margin-top:16px}
.stack{display:flex;gap:8px;justify-content:center;margin-top:12px}
.tag{background:#1a1a2e;border:1px solid #333;border-radius:999px;
padding:3px 12px;font-size:.75rem;color:#94a3b8}</style></head>
<body><div class="b">
<h1>📁 File To Link Bot</h1>
<p>Pyrogram MTProto · Cloudflare R2 Storage · D1 Database</p>
<div class="stack">
  <span class="tag">✅ Private</span>
  <span class="tag">✅ Groups</span>
  <span class="tag">✅ Channels</span>
</div>
<div class="ok">🟢 Running on Koyeb</div>
</div></body></html>""")

def build_web_app():
    app = web.Application()
    app.router.add_get("/", home_handler)
    app.router.add_get("/health", health_handler)
    return app

# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

async def start_web_server():
    runner = web.AppRunner(build_web_app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", Config.PORT).start()
    log.info(f"✅ Web server on port {Config.PORT}")

async def main():
    log.info("🚀 Starting File-To-Link Bot (R2 Edition)")
    await bot.start()
    asyncio.get_event_loop().create_task(start_web_server())
    me = await bot.get_me()
    log.info(f"✅ Bot: @{me.username}")
    await idle()
    await bot.stop()

if __name__ == "__main__":
    bot.run(main())
