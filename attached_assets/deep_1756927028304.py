import os
import re
import json
import base64
import aiohttp
import asyncio
from datetime import datetime, timedelta
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from flask import Flask, request, jsonify, redirect
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.errors import FloodWait
import logging
from typing import Dict, Any, Optional
import uuid

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Configuration
class Config:
    MONGO_DB_URI = os.getenv("MONGO_DB_URI", "mongodb://localhost:27017")
    TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", 12345))
    TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "your_api_hash")
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "your_bot_token")
    TELEGRAM_CHANNEL_ID = int(os.getenv("TELEGRAM_CHANNEL_ID", -1001234567890))
    SAVETUBE_HEX = os.getenv("SAVETUBE_HEX", "C5D58EF67A7584E4A29F6C35BBC4EB12")
    ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", 123456789))
    SERVER_BASE_URL = os.getenv("SERVER_BASE_URL", "http://localhost:5000")

# MongoDB Connection
try:
    mongo_client = AsyncIOMotorClient(Config.MONGO_DB_URI)
    db = mongo_client.YouTubeStreamAPI
    logger.info("Connected to MongoDB successfully")
except Exception as e:
    logger.error(f"Failed to connect to MongoDB: {e}")
    exit()

# Pyrogram Client
telegram_client = Client(
    "youtube_bot",
    api_id=Config.TELEGRAM_API_ID,
    api_hash=Config.TELEGRAM_API_HASH,
    bot_token=Config.TELEGRAM_BOT_TOKEN
)

# Savetube API Implementation
class SavetubeAPI:
    def __init__(self):
        self.hex_key = Config.SAVETUBE_HEX
        self.cdn_cache = None
        self.cdn_last_fetch = None

    def _hex_to_bytes(self, hex_str):
        return bytes.fromhex(hex_str)

    async def _get_cdn(self):
        if self.cdn_cache and self.cdn_last_fetch and (datetime.now() - self.cdn_last_fetch).seconds < 300:
            return self.cdn_cache
            
        retries = 3
        async with aiohttp.ClientSession() as session:
            for _ in range(retries):
                try:
                    async with session.get("https://media.savetube.me/api/random-cdn", timeout=5) as response:
                        data = await response.json()
                        if data.get("cdn"):
                            self.cdn_cache = data["cdn"]
                            self.cdn_last_fetch = datetime.now()
                            return self.cdn_cache
                except Exception as e:
                    logger.warning(f"CDN fetch failed: {e}")
                    await asyncio.sleep(1)
        raise Exception("Failed to fetch CDN after retries")

    async def _decrypt_data(self, encrypted_b64):
        encrypted_data = base64.b64decode(encrypted_b64)
        iv = encrypted_data[:16]
        ciphertext = encrypted_data[16:]
        key = self._hex_to_bytes(self.hex_key)
        
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        decryptor = cipher.decryptor()
        decrypted = decryptor.update(ciphertext) + decryptor.finalize()
        
        # PKCS7 unpad
        pad_len = decrypted[-1]
        decrypted = decrypted[:-pad_len]
        
        return json.loads(decrypted.decode())

    async def get_video_info(self, youtube_url):
        cdn = await self._get_cdn()
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"https://{cdn}/v2/info",
                json={"url": youtube_url},
                timeout=10
            ) as response:
                data = await response.json()
                if not data.get("status"):
                    raise Exception(data.get("message", "Unknown error"))
                
                decrypted = await self._decrypt_data(data["data"])
                return {
                    "title": decrypted["title"],
                    "duration": decrypted["durationLabel"],
                    "thumbnail": decrypted["thumbnail"],
                    "key": decrypted["key"]
                }

    async def get_download_url(self, video_key, quality="720", media_type="video"):
        cdn = await self._get_cdn()
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"https://{cdn}/download",
                json={
                    "downloadType": media_type,
                    "quality": quality,
                    "key": video_key
                },
                timeout=10
            ) as response:
                data = await response.json()
                if not data.get("status") or not data.get("data", {}).get("downloadUrl"):
                    raise Exception("Failed to get download URL")
                return data["data"]["downloadUrl"]

# API Key Management
class APIKeyManager:
    @staticmethod
    async def create_key(owner_id, daily_limit=100, expires_days=30):
        key = base64.b64encode(os.urandom(32)).decode()
        expires = datetime.now() + timedelta(days=expires_days)
        
        await db.api_keys.insert_one({
            "key": key,
            "owner_id": owner_id,
            "daily_limit": daily_limit,
            "used_today": 0,
            "total_used": 0,
            "created_at": datetime.now(),
            "expires_at": expires,
            "is_active": True
        })
        return key

    @staticmethod
    async def validate_key(api_key):
        key_data = await db.api_keys.find_one({"key": api_key, "is_active": True})
        if not key_data:
            return False, "Invalid API key"
        
        if datetime.now() > key_data["expires_at"]:
            return False, "API key expired"
        
        # Reset daily usage if it's a new day
        if key_data.get("last_used_date") != datetime.now().date():
            await db.api_keys.update_one(
                {"key": api_key},
                {"$set": {"used_today": 0, "last_used_date": datetime.now().date()}}
            )
            key_data["used_today"] = 0
        
        if key_data["used_today"] >= key_data["daily_limit"]:
            return False, "Daily limit exceeded"
        
        return True, key_data

    @staticmethod
    async def increment_usage(api_key):
        await db.api_keys.update_one(
            {"key": api_key},
            {"$inc": {"used_today": 1, "total_used": 1}}
        )

# Telegram Cache Manager
class TelegramCacheManager:
    @staticmethod
    async def get_cached_file(video_id, quality, media_type):
        return await db.cache.find_one({
            "video_id": video_id,
            "quality": quality,
            "media_type": media_type
        })

    @staticmethod
    async def save_to_cache(video_id, quality, media_type, file_data):
        await db.cache.update_one(
            {
                "video_id": video_id,
                "quality": quality,
                "media_type": media_type
            },
            {"$set": {
                **file_data,
                "cached_at": datetime.now()
            }},
            upsert=True
        )

    @staticmethod
    async def upload_to_telegram(url, video_id, quality, media_type, title):
        try:
            # Generate a unique filename
            filename = f"{video_id}_{quality}_{media_type}_{uuid.uuid4().hex}.{media_type}"
            filepath = os.path.join("downloads", filename)
            os.makedirs("downloads", exist_ok=True)
            
            # Download file from Savetube
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        raise Exception("Failed to download file")
                    
                    with open(filepath, "wb") as f:
                        async for chunk in response.content.iter_chunked(1024*1024):
                            f.write(chunk)
            
            # Upload to Telegram
            if media_type == "video":
                message = await telegram_client.send_video(
                    Config.TELEGRAM_CHANNEL_ID,
                    filepath,
                    caption=f"{title}\nQuality: {quality}p"
                )
                file_data = {
                    "file_id": message.video.file_id,
                    "file_size": message.video.file_size,
                    "duration": message.video.duration
                }
            else:
                message = await telegram_client.send_audio(
                    Config.TELEGRAM_CHANNEL_ID,
                    filepath,
                    caption=title,
                    title=title[:64]  # Telegram title limit
                )
                file_data = {
                    "file_id": message.audio.file_id,
                    "file_size": message.audio.file_size,
                    "duration": message.audio.duration
                }
            
            # Clean up
            if os.path.exists(filepath):
                os.remove(filepath)
            
            # Save to cache
            await TelegramCacheManager.save_to_cache(
                video_id, quality, media_type,
                {**file_data, "title": title}
            )
            
            return file_data
        except FloodWait as e:
            await asyncio.sleep(e.value)
            return await TelegramCacheManager.upload_to_telegram(url, video_id, quality, media_type, title)
        except Exception as e:
            logger.error(f"Telegram upload failed: {e}")
            # Clean up on error
            if os.path.exists(filepath):
                os.remove(filepath)
            raise

# URL Generator for unique streaming links
class URLGenerator:
    @staticmethod
    async def generate_telegram_url(file_id, media_type):
        # Generate a unique streaming URL for Telegram files
        unique_id = uuid.uuid4().hex
        await db.stream_urls.insert_one({
            "unique_id": unique_id,
            "file_id": file_id,
            "media_type": media_type,
            "created_at": datetime.now(),
            "expires_at": datetime.now() + timedelta(hours=1)
        })
        
        return f"{Config.SERVER_BASE_URL}/stream/{unique_id}.{media_type}"

# Main API Functions
savetube = SavetubeAPI()

def extract_video_id(url):
    patterns = [
        r'(?:v=|\/)([0-9A-Za-z_-]{11}).*',
        r'(?:embed\/)([0-9A-Za-z_-]{11})',
        r'(?:shorts\/)([0-9A-Za-z_-]{11})'
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return url  # Assume it's already a video ID

# Stream endpoint for Telegram files
@app.route('/stream/<unique_id>.<media_type>', methods=['GET'])
async def stream_file(unique_id, media_type):
    try:
        # Find the stream record
        record = await db.stream_urls.find_one({
            "unique_id": unique_id,
            "media_type": media_type,
            "expires_at": {"$gt": datetime.now()}
        })
        
        if not record:
            return "URL expired or invalid", 404
        
        # Get file from Telegram
        file = await telegram_client.get_messages(
            Config.TELEGRAM_CHANNEL_ID, 
            record["file_id"]
        )
        
        # Generate direct download URL
        if media_type == "mp4" and hasattr(file, 'video'):
            file_url = await telegram_client.get_file(file.video.file_id)
        elif media_type == "mp3" and hasattr(file, 'audio'):
            file_url = await telegram_client.get_file(file.audio.file_id)
        else:
            return "File not found", 404
        
        # Redirect to Telegram's CDN
        return redirect(f"https://api.telegram.org/file/bot{Config.TELEGRAM_BOT_TOKEN}/{file_url.file_path}")
        
    except Exception as e:
        logger.error(f"Stream error: {e}")
        return "Error streaming file", 500

@app.route('/ytmp4', methods=['GET'])
async def yt_mp4():
    try:
        # API key validation
        api_key = request.args.get('api_key')
        if not api_key:
            return jsonify({
                "status": False,
                "message": "API key required"
            }), 401
        
        valid, key_data = await APIKeyManager.validate_key(api_key)
        if not valid:
            return jsonify({
                "status": False,
                "message": key_data
            }), 401
        
        # Get video URL/ID
        video_url = request.args.get('url')
        if not video_url:
            return jsonify({
                "status": False,
                "message": "URL parameter required"
            }), 400
        
        video_id = extract_video_id(video_url)
        quality = request.args.get('quality', '720')
        
        # Check cache first
        cached = await TelegramCacheManager.get_cached_file(video_id, quality, "video")
        if cached:
            # Generate unique streaming URL
            stream_url = await URLGenerator.generate_telegram_url(cached["file_id"], "mp4")
            
            await APIKeyManager.increment_usage(api_key)
            return jsonify({
                "status": True,
                "cached": True,
                "title": cached["title"],
                "duration": cached["duration"],
                "quality": quality,
                "url": stream_url,
                "file_size": cached["file_size"]
            })
        
        # Get from Savetube
        video_info = await savetube.get_video_info(video_url)
        download_url = await savetube.get_download_url(video_info["key"], quality, "video")
        
        # Return direct URL immediately and cache in background
        asyncio.create_task(
            TelegramCacheManager.upload_to_telegram(
                download_url, video_id, quality, "video", video_info["title"]
            )
        )
        
        await APIKeyManager.increment_usage(api_key)
        return jsonify({
            "status": True,
            "cached": False,
            "title": video_info["title"],
            "duration": video_info["duration"],
            "quality": quality,
            "url": download_url
        })
        
    except Exception as e:
        logger.error(f"ytmp4 error: {e}")
        return jsonify({
            "status": False,
            "message": str(e)
        }), 500

@app.route('/ytmp3', methods=['GET'])
async def yt_mp3():
    try:
        # API key validation
        api_key = request.args.get('api_key')
        if not api_key:
            return jsonify({
                "status": False,
                "message": "API key required"
            }), 401
        
        valid, key_data = await APIKeyManager.validate_key(api_key)
        if not valid:
            return jsonify({
                "status": False,
                "message": key_data
            }), 401
        
        # Get video URL/ID
        video_url = request.args.get('url')
        if not video_url:
            return jsonify({
                "status": False,
                "message": "URL parameter required"
            }), 400
        
        video_id = extract_video_id(video_url)
        
        # Check cache first
        cached = await TelegramCacheManager.get_cached_file(video_id, "high", "audio")
        if cached:
            # Generate unique streaming URL
            stream_url = await URLGenerator.generate_telegram_url(cached["file_id"], "mp3")
            
            await APIKeyManager.increment_usage(api_key)
            return jsonify({
                "status": True,
                "cached": True,
                "title": cached["title"],
                "duration": cached["duration"],
                "url": stream_url,
                "file_size": cached["file_size"]
            })
        
        # Get from Savetube
        video_info = await savetube.get_video_info(video_url)
        download_url = await savetube.get_download_url(video_info["key"], "high", "audio")
        
        # Return direct URL immediately and cache in background
        asyncio.create_task(
            TelegramCacheManager.upload_to_telegram(
                download_url, video_id, "high", "audio", video_info["title"]
            )
        )
        
        await APIKeyManager.increment_usage(api_key)
        return jsonify({
            "status": True,
            "cached": False,
            "title": video_info["title"],
            "duration": video_info["duration"],
            "url": download_url
        })
        
    except Exception as e:
        logger.error(f"ytmp3 error: {e}")
        return jsonify({
            "status": False,
            "message": str(e)
        }), 500

# Cleanup expired stream URLs
async def cleanup_expired_urls():
    while True:
        try:
            await db.stream_urls.delete_many({
                "expires_at": {"$lt": datetime.now()}
            })
            await asyncio.sleep(3600)  # Run every hour
        except Exception as e:
            logger.error(f"Cleanup error: {e}")
            await asyncio.sleep(300)

# Admin commands for Telegram bot
@telegram_client.on_message(filters.command("createkey") & filters.user(Config.ADMIN_USER_ID))
async def create_key_command(client, message: Message):
    try:
        parts = message.text.split()
        daily_limit = int(parts[1]) if len(parts) > 1 else 100
        expires_days = int(parts[2]) if len(parts) > 2 else 30
        
        key = await APIKeyManager.create_key(
            message.from_user.id, daily_limit, expires_days
        )
        
        await message.reply(f"API key created:\n`{key}`\n\nDaily limit: {daily_limit}\nExpires in: {expires_days} days")
    except Exception as e:
        await message.reply(f"Error: {e}")

# Start everything
async def start_services():
    await telegram_client.start()
    logger.info("Telegram client started")
    
    # Start cleanup task
    asyncio.create_task(cleanup_expired_urls())

if __name__ == '__main__':
    loop = asyncio.get_event_loop()
    loop.run_until_complete(start_services())
    app.run(host='0.0.0.0', port=5000, debug=False)