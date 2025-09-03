"""
yt_api.py
Single-file Python API + Telegram cache system using Savetube.
Endpoints:
  GET /ytmp4?url=<youtube_url_or_id>&api_key=<key>
  GET /ytmp3?url=<youtube_url_or_id>&api_key=<key>
Admin:
  POST /admin/create_key  (header: X-Admin-Secret)
Notes:
  - Returns a JSON response similar to your JS implementation (title/duration/quality/url).
  - Immediately returns Savetube download URL to client (fast), then background uploads to Telegram and caches file_id in MongoDB.
Requirements (pip):
  pip install fastapi uvicorn aiohttp pyrogram tgcrypto motor python-dotenv pycryptodome
Environment variables (required):
  API_ID, API_HASH, BOT_TOKEN         # Pyrogram
  CACHE_CHANNEL_ID                    # private channel ID (int, like -1001234567890)
  MONGO_DB_URI                        # MongoDB connection URI
  ADMIN_SECRET                        # secret for admin endpoints
Optional:
  DEFAULT_VIDEO_QUALITY (e.g. "720")
  DEFAULT_AUDIO_QUALITY (e.g. "320")
  DOWNLOAD_DIR (default: "./downloads")
"""

import os
import re
import json
import base64
import asyncio
import logging
import secrets
import datetime
from typing import Optional, Dict, Any
from zoneinfo import ZoneInfo

import aiohttp
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pyrogram import Client
from pyrogram.types import Message
from motor.motor_asyncio import AsyncIOMotorClient
from Crypto.Cipher import AES

# -------------------
# Basic logger wrapper (used by Mongo snippet)
# -------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
def LOGGER(name: str):
    return logging.getLogger(name)

# -------------------
# Config (from env)
# -------------------
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CACHE_CHANNEL_ID = int(os.getenv("CACHE_CHANNEL_ID", "0"))  # must be int like -1001234567890
MONGO_DB_URI = os.getenv("MONGO_DB_URI", "")
ADMIN_SECRET = os.getenv("ADMIN_SECRET", secrets.token_urlsafe(16))
DEFAULT_VIDEO_QUALITY = os.getenv("DEFAULT_VIDEO_QUALITY", "720")
DEFAULT_AUDIO_QUALITY = os.getenv("DEFAULT_AUDIO_QUALITY", "320")
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "./downloads")
SAVETUBE_BASE = "https://media.savetube.me"  # used to get random cdn

if not (API_ID and API_HASH and BOT_TOKEN and CACHE_CHANNEL_ID and MONGO_DB_URI):
    LOGGER(__name__).warning("One or more required env vars are missing. Make sure API_ID, API_HASH, BOT_TOKEN, CACHE_CHANNEL_ID, MONGO_DB_URI are set.")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# -------------------
# MongoDB connection (use exactly this connection pattern)
# -------------------
LOGGER(__name__).info("Connecting to your Mongo Database...")
try:
    _mongo_async_ = AsyncIOMotorClient(MONGO_DB_URI)
    mongodb = _mongo_async_.Yukki
    LOGGER(__name__).info("Connected to your Mongo Database.")
except Exception as e:
    LOGGER(__name__).error(f"Failed to connect to your Mongo Database: {e}")
    raise SystemExit(1)

# ensure indexes (run async on startup)
async def ensure_indexes():
    await mongodb.cache.create_index("ytid")
    await mongodb.cache.create_index([("ytid", 1), ("type", 1)])
    await mongodb.apikeys.create_index("key", unique=True)
    await mongodb.requests.create_index("timestamp")

# -------------------
# Pyrogram client
# -------------------
pg_client = Client("yt_cache_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
# -------------------
# FastAPI app
# -------------------
app = FastAPI(title="YT -> Telegram Cache API (Savetube)")

# -------------------
# Constants and utilities
# -------------------
YT_RE = re.compile(r'(?:https?://)?(?:www\.)?(?:youtube\.com/(?:watch\?v=|embed/|shorts/)|youtu\.be/)?([A-Za-z0-9_-]{11})')

# hex key from original JS (same AES-CBC key)
AES_HEX_KEY = "C5D58EF67A7584E4A29F6C35BBC4EB12"
AES_KEY_BYTES = bytes.fromhex(AES_HEX_KEY)

# in-memory quick cache (very small, speeds up repeated queries)
IN_MEMORY_CACHE: Dict[str, Dict[str, Any]] = {}  # key = f"{ytid}:{type}" -> record
PROCESSING_SET = set()  # ytid:type currently being uploaded

# -------------------
# Helper: get current date string in IST for daily limit
# -------------------
def ist_date_str() -> str:
    now_ist = datetime.datetime.now(ZoneInfo("Asia/Kolkata"))
    return now_ist.strftime("%Y-%m-%d")

# -------------------
# Helper: decrypt Savetube data (AES-CBC, iv first 16 bytes)
# -------------------
def pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        return data
    pad_len = data[-1]
    if pad_len < 1 or pad_len > 16:
        # fallback: return as-is
        return data
    return data[:-pad_len]

def decrypt_savetube_data(b64_encrypted: str) -> dict:
    raw = base64.b64decode(b64_encrypted)
    if len(raw) < 16:
        raise ValueError("Encrypted payload too short")
    iv = raw[:16]
    ciphertext = raw[16:]
    cipher = AES.new(AES_KEY_BYTES, AES.MODE_CBC, iv=iv)
    decrypted = cipher.decrypt(ciphertext)
    decrypted = pkcs7_unpad(decrypted)
    txt = decrypted.decode(errors="ignore")
    return json.loads(txt)

# -------------------
# Savetube: get random CDN, info, download link (async)
# -------------------
async def get_random_cdn(session: aiohttp.ClientSession, retries: int = 5) -> str:
    for _ in range(retries):
        try:
            async with session.get(f"{SAVETUBE_BASE}/api/random-cdn", timeout=8) as r:
                js = await r.json()
                if js and js.get("cdn"):
                    return js["cdn"]
        except Exception:
            await asyncio.sleep(0.2)
    raise RuntimeError("Failed to get CDN after retries")

async def savetube_info(session: aiohttp.ClientSession, youtube_url: str) -> dict:
    cdn = await get_random_cdn(session)
    async with session.post(f"https://{cdn}/v2/info", json={"url": youtube_url}, timeout=15) as r:
        js = await r.json()
    if not js.get("status"):
        raise RuntimeError(js.get("message", "Failed to fetch video info"))
    decrypted = decrypt_savetube_data(js["data"])
    # decrypted likely contains title, durationLabel, thumbnail, key, formats...
    return decrypted

async def savetube_get_download(session: aiohttp.ClientSession, key: str, quality: str, download_type: str = "video", retries: int = 5) -> str:
    # download_type: "video" or "audio"
    for _ in range(retries):
        try:
            cdn = await get_random_cdn(session)
            payload = {"downloadType": download_type, "quality": quality, "key": key}
            async with session.post(f"https://{cdn}/download", json=payload, timeout=20) as r:
                js = await r.json()
            if js.get("status") and js.get("data", {}).get("downloadUrl"):
                return js["data"]["downloadUrl"]
        except Exception:
            await asyncio.sleep(0.2)
    raise RuntimeError("Failed to get download link after retries")

# -------------------
# Helper: extract YouTube id or produce full URL
# -------------------
def normalize_youtube_input(inp: str) -> str:
    inp = inp.strip()
    m = YT_RE.search(inp)
    if m:
        vidid = m.group(1)
        return f"https://www.youtube.com/watch?v={vidid}"
    # if no match, maybe user sent straight 11-char id
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", inp):
        return f"https://www.youtube.com/watch?v={inp}"
    # else assume valid URL passed in
    return inp

def extract_vidid(inp: str) -> Optional[str]:
    m = YT_RE.search(inp.strip())
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", inp.strip()):
        return inp.strip()
    return None

# -------------------
# DB cache ops
# -------------------
async def get_cached_file(ytid: str, media_type: str):
    key = f"{ytid}:{media_type}"
    if key in IN_MEMORY_CACHE:
        return IN_MEMORY_CACHE[key]
    doc = await mongodb.cache.find_one({"ytid": ytid, "type": media_type})
    if doc:
        IN_MEMORY_CACHE[key] = doc
    return doc

async def save_cache_record(ytid: str, media_type: str, file_id: str, chat_id: int, msg_id: int, file_name: str, meta: dict):
    doc = {
        "ytid": ytid,
        "type": media_type,
        "file_id": file_id,
        "chat_id": chat_id,
        "msg_id": msg_id,
        "file_name": file_name,
        "meta": meta,
        "cached_at": datetime.datetime.utcnow()
    }
    await mongodb.cache.update_one({"ytid": ytid, "type": media_type}, {"$set": doc}, upsert=True)
    IN_MEMORY_CACHE[f"{ytid}:{media_type}"] = doc
    return doc

# -------------------
# API key: check, create, increment usage
# -------------------
async def check_api_key(key: str):
    if not key:
        raise HTTPException(status_code=401, detail="API key required")
    record = await mongodb.apikeys.find_one({"key": key})
    if not record:
        raise HTTPException(status_code=401, detail="Invalid API key")
    # expiry check
    expiry = record.get("expiry_date")
    if expiry:
        if isinstance(expiry, str):
            expiry_date = datetime.datetime.fromisoformat(expiry)
        else:
            expiry_date = expiry
        if expiry_date < datetime.datetime.utcnow():
            raise HTTPException(status_code=403, detail="API key expired")
    # daily usage check using IST date
    today = ist_date_str()
    if record.get("last_used_date") != today:
        # reset
        await mongodb.apikeys.update_one({"key": key}, {"$set": {"used_today": 0, "last_used_date": today}})
        record["used_today"] = 0
        record["last_used_date"] = today
    used = record.get("used_today", 0)
    limit = record.get("daily_limit", 1000)
    if used >= limit:
        raise HTTPException(status_code=429, detail="Daily limit reached")
    # increment
    await mongodb.apikeys.update_one({"key": key}, {"$inc": {"used_today": 1}})
    return record

async def create_api_key_internal(owner: str = "user", daily_limit: int = 1000, days_valid: int = 30, is_admin: bool = False):
    key = secrets.token_urlsafe(24)
    expiry = None
    if days_valid:
        expiry = (datetime.datetime.utcnow() + datetime.timedelta(days=days_valid)).isoformat()
    doc = {
        "key": key,
        "owner": owner,
        "daily_limit": daily_limit,
        "used_today": 0,
        "last_used_date": None,
        "expiry_date": expiry,
        "is_admin": is_admin,
        "created_at": datetime.datetime.utcnow()
    }
    await mongodb.apikeys.insert_one(doc)
    return doc

# -------------------
# Background: download + upload to telegram, save to mongodb
# -------------------
async def download_file_stream(session: aiohttp.ClientSession, url: str, dest_path: str):
    # streaming download
    async with session.get(url, timeout=120) as r:
        r.raise_for_status()
        with open(dest_path, "wb") as f:
            async for chunk in r.content.iter_chunked(64 * 1024):
                f.write(chunk)

async def background_download_and_upload(ytid: str, media_type: str, download_url: str, title: str, quality: str, meta: dict):
    key = f"{ytid}:{media_type}"
    if key in PROCESSING_SET:
        LOGGER(__name__).info(f"{key} already processing, skipping duplicate background task.")
        return
    PROCESSING_SET.add(key)
    tmp_ext = "mp4" if media_type == "video" else "mp3"
    safe_name = re.sub(r'[^\w\-_\. ]', "_", title)[:120] or ytid
    filename = f"{ytid}_{media_type}_{quality}.{tmp_ext}"
    filepath = os.path.join(DOWNLOAD_DIR, filename)
    session = aiohttp.ClientSession()
    try:
        LOGGER(__name__).info(f"Background: downloading {ytid} -> {filepath}")
        await download_file_stream(session, download_url, filepath)
        LOGGER(__name__).info(f"Background: upload to Telegram channel {CACHE_CHANNEL_ID}")
        # Upload using pyrogram
        if media_type == "video":
            sent: Message = await pg_client.send_video(CACHE_CHANNEL_ID, filepath, caption=title)
            file_id = sent.video.file_id
            msg_id = sent.id
        else:
            sent: Message = await pg_client.send_audio(CACHE_CHANNEL_ID, filepath, caption=title)
            file_id = sent.audio.file_id
            msg_id = sent.id
        await save_cache_record(ytid, media_type, file_id, sent.chat.id, msg_id, filename, {"title": title, "quality": quality, **(meta or {})})
        LOGGER(__name__).info(f"Background: cached {ytid}:{media_type} as file_id {file_id}")
    except Exception as e:
        LOGGER(__name__).error(f"Background task failed for {ytid}:{media_type}: {e}")
    finally:
        await session.close()
        try:
            if os.path.exists(filepath):
                os.remove(filepath)
        except Exception:
            pass
        PROCESSING_SET.discard(key)

# -------------------
# Choose best quality from decrypted info (best-effort)
# -------------------
def choose_best_video_quality(decrypted: dict) -> str:
    # Try to find highest height in available streams/formats
    candidates = []
    for k in ("formats", "streams", "videos", "renditions", "quality"):
        arr = decrypted.get(k)
        if isinstance(arr, list):
            for it in arr:
                # try properties
                h = None
                if isinstance(it, dict):
                    h = it.get("height") or it.get("quality") or (it.get("label") and int(re.sub(r'\D', '', str(it.get("label"))) or 0))
                if h:
                    try:
                        candidates.append(int(h))
                    except Exception:
                        pass
    if candidates:
        return str(max(candidates))
    # fallback default
    return DEFAULT_VIDEO_QUALITY or "720"

def choose_best_audio_quality(decrypted: dict) -> str:
    # pick a reasonable audio bitrate
    return DEFAULT_AUDIO_QUALITY or "320"

# -------------------
# Helper: Get Telegram direct download URL
# -------------------
async def get_telegram_download_url(file_id: str) -> Optional[str]:
    """Get direct download URL from Telegram file_id"""
    try:
        # Get file info from Telegram
        file_info = await pg_client.get_file(file_id)
        bot_token = BOT_TOKEN
        direct_url = f"https://api.telegram.org/file/bot{bot_token}/{file_info.file_path}"
        return direct_url
    except Exception as e:
        # Fallback: construct URL using file_id directly (works for many cases)
        LOGGER(__name__).warning(f"Failed to get file path, using file_id fallback: {e}")
        try:
            # Alternative approach - use file_id directly for smaller files
            bot_token = BOT_TOKEN
            fallback_url = f"https://api.telegram.org/bot{bot_token}/getFile?file_id={file_id}"
            return fallback_url
        except:
            return None

# -------------------
# API endpoints
# -------------------
class ResultModel(BaseModel):
    status: bool
    creator: str = "@Nottyboyy"
    telegram: str = "https://t.me/ZeeMusicUpdate"
    result: Optional[dict] = None
    message: Optional[str] = None

@app.on_event("startup")
async def startup():
    await ensure_indexes()
    # start pyrogram client
    await pg_client.start()
    LOGGER(__name__).info("Pyrogram client started.")

@app.on_event("shutdown")
async def shutdown():
    await pg_client.stop()
    LOGGER(__name__).info("Pyrogram client stopped.")

@app.get("/ytmp4")
async def ytmp4(request: Request):
    api_key = request.query_params.get("api_key") or request.headers.get("X-Api-Key")
    await check_api_key(api_key)
    url_param = request.query_params.get("url")
    if not url_param:
        return JSONResponse(status_code=400, content={"status": False, "message": "Parameter 'url' diperlukan", "creator": "@Nottyboyy", "telegram": "https://t.me/ZeeMusicUpdate"})
    yt_url = normalize_youtube_input(url_param)
    vidid = extract_vidid(url_param) or extract_vidid(yt_url) or url_param

    # check cache
    cached = await get_cached_file(vidid, "video")
    if cached:
        # Get Telegram direct streaming URL
        telegram_url = await get_telegram_download_url(cached["file_id"])
        tlink = f"https://t.me/{(cached['chat_id'])}/{cached['msg_id']}" if isinstance(cached.get("chat_id"), int) else None
        
        response_data = {
            "title": cached["meta"].get("title") if cached.get("meta") else None,
            "duration": cached["meta"].get("duration") if cached.get("meta") else None,
            "quality": cached["meta"].get("quality") if cached.get("meta") else DEFAULT_VIDEO_QUALITY,
            "source": "telegram_cache",
            "file_id": cached["file_id"],
            "telegram_msg": {"chat_id": cached["chat_id"], "msg_id": cached["msg_id"], "tlink": tlink}
        }
        
        # Add direct streaming URL (primary)
        if telegram_url:
            response_data["url"] = telegram_url
        
        return JSONResponse(content={
            "status": True,
            "creator": "@Nottyboyy",
            "telegram": "https://t.me/ZeeMusicUpdate",
            "result": response_data
        })

    # not cached: call Savetube to get instant download link
    session = aiohttp.ClientSession()
    try:
        decrypted = await savetube_info(session, yt_url)
        best_quality = choose_best_video_quality(decrypted)
        # attempt to get download url for best quality (fallback handled inside function)
        download_url = await savetube_get_download(session, decrypted.get("key"), best_quality, download_type="video")
        # Immediately return download_url to user for streaming
        response_payload = {
            "status": True,
            "creator": "@Nottyboyy",
            "telegram": "https://t.me/ZeeMusicUpdate",
            "result": {
                "title": decrypted.get("title"),
                "duration": decrypted.get("durationLabel"),
                "quality": f"{best_quality}p",
                "source": "savetube",
                "url": download_url
            }
        }
        # Trigger background upload & cache (fire-and-forget)
        asyncio.create_task(background_download_and_upload(vidid, "video", download_url, decrypted.get("title", vidid), best_quality, {"duration": decrypted.get("durationLabel"), "thumbnail": decrypted.get("thumbnail")}))
        return JSONResponse(content=response_payload)
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": False, "message": str(e), "creator": "@Nottyboyy", "telegram": "https://t.me/ZeeMusicUpdate"})
    finally:
        await session.close()

@app.get("/ytmp3")
async def ytmp3(request: Request):
    api_key = request.query_params.get("api_key") or request.headers.get("X-Api-Key")
    await check_api_key(api_key)
    url_param = request.query_params.get("url")
    if not url_param:
        return JSONResponse(status_code=400, content={"status": False, "message": "Parameter 'url' diperlukan", "creator": "@Nottyboyy", "telegram": "https://t.me/ZeeMusicUpdate"})
    yt_url = normalize_youtube_input(url_param)
    vidid = extract_vidid(url_param) or extract_vidid(yt_url) or url_param

    # check cache
    cached = await get_cached_file(vidid, "audio")
    if cached:
        # Get Telegram direct streaming URL
        telegram_url = await get_telegram_download_url(cached["file_id"])
        tlink = f"https://t.me/{(cached['chat_id'])}/{cached['msg_id']}" if isinstance(cached.get("chat_id"), int) else None
        
        response_data = {
            "title": cached["meta"].get("title") if cached.get("meta") else None,
            "duration": cached["meta"].get("duration") if cached.get("meta") else None,
            "quality": cached["meta"].get("quality") if cached.get("meta") else DEFAULT_AUDIO_QUALITY,
            "source": "telegram_cache",
            "file_id": cached["file_id"],
            "telegram_msg": {"chat_id": cached["chat_id"], "msg_id": cached["msg_id"], "tlink": tlink}
        }
        
        # Add direct streaming URL (primary)
        if telegram_url:
            response_data["url"] = telegram_url
        
        return JSONResponse(content={
            "status": True,
            "creator": "@Nottyboyy",
            "telegram": "https://t.me/ZeeMusicUpdate",
            "result": response_data
        })

    # not cached: call Savetube to get instant download link
    session = aiohttp.ClientSession()
    try:
        decrypted = await savetube_info(session, yt_url)
        best_quality = choose_best_audio_quality(decrypted)
        download_url = await savetube_get_download(session, decrypted.get("key"), best_quality, download_type="audio")
        # return download url immediately
        response_payload = {
            "status": True,
            "creator": "@Nottyboyy",
            "telegram": "https://t.me/ZeeMusicUpdate",
            "result": {
                "title": decrypted.get("title"),
                "duration": decrypted.get("durationLabel"),
                "quality": f"{best_quality}",
                "source": "savetube",
                "url": download_url
            }
        }
        # background upload
        asyncio.create_task(background_download_and_upload(vidid, "audio", download_url, decrypted.get("title", vidid), best_quality, {"duration": decrypted.get("durationLabel"), "thumbnail": decrypted.get("thumbnail")}))
        return JSONResponse(content=response_payload)
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": False, "message": str(e), "creator": "@Nottyboyy", "telegram": "https://t.me/ZeeMusicUpdate"})
    finally:
        await session.close()

# -------------------
# Admin endpoints  
# -------------------
@app.post("/admin/create_key")
async def create_key(request: Request):
    admin_secret = request.headers.get("X-Admin-Secret")
    if admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=401, detail="Invalid admin secret")
    body = await request.json() if request.headers.get("content-type") == "application/json" else {}
    owner = body.get("owner", "user")
    daily_limit = body.get("daily_limit", 1000) 
    days_valid = body.get("days_valid", 30)
    is_admin = body.get("is_admin", False)
    doc = await create_api_key_internal(owner, daily_limit, days_valid, is_admin)
    return JSONResponse(content={
        "status": True,
        "creator": "@Nottyboyy", 
        "telegram": "https://t.me/ZeeMusicUpdate",
        "result": {
            "key": doc["key"],
            "owner": doc["owner"],
            "daily_limit": doc["daily_limit"],
            "expires": doc.get("expiry_date"),
            "is_admin": doc["is_admin"]
        }
    })

# Health check
@app.get("/")
async def health():
    return {"status": "ok", "service": "YouTube API with Telegram Cache"}

if __name__ == "__main__":
    import uvicorn, os
    port = int(os.environ.get("PORT", 5000))
    uvicorn.run(app, host="0.0.0.0", port=port)
