# Overview

This project is a single-file Python API service that provides YouTube video and audio downloading functionality with integrated caching via Telegram. The system serves as a proxy between clients and the Savetube service, offering fast initial responses while implementing a sophisticated background caching mechanism using Telegram channels and MongoDB for persistent storage.

# User Preferences

Preferred communication style: Simple, everyday language.

# System Architecture

## API Framework
- **FastAPI** serves as the primary web framework, providing async support and automatic API documentation
- RESTful endpoints handle video (`/ytmp4`) and audio (`/ytmp3`) download requests
- Admin endpoint (`/admin/create_key`) manages API key creation with secret-based authentication

## Caching Strategy
- **Dual-layer caching**: Immediate response from Savetube + background Telegram upload
- **Telegram as storage**: Uses Pyrogram client to upload files to a private channel for long-term caching
- **MongoDB persistence**: Stores file metadata and Telegram file IDs for future retrieval
- **Cache key generation**: Uses URL-based hashing to identify previously processed content

## Authentication & Security
- API key-based access control for download endpoints
- Admin secret for privileged operations
- AES encryption utilities available for sensitive data handling
- Configurable quality settings for both video and audio downloads

## Asynchronous Processing
- Background task system for Telegram uploads after initial response
- Non-blocking architecture using asyncio and aiohttp
- Concurrent handling of multiple download requests

## Configuration Management
- Environment variable-based configuration
- Support for optional quality defaults and download directories
- Flexible deployment through environment-specific settings

# External Dependencies

## Core Services
- **Savetube API**: Primary YouTube download service provider
- **Telegram Bot API**: File storage and caching backend via Pyrogram
- **MongoDB**: Persistent metadata and cache index storage

## Python Libraries
- **FastAPI + Uvicorn**: Web framework and ASGI server
- **Pyrogram + TGCrypto**: Telegram client library with encryption
- **Motor**: Async MongoDB driver
- **aiohttp**: Async HTTP client for external API calls
- **PyCryptodome**: Cryptographic operations

## Infrastructure Requirements
- Private Telegram channel for file storage
- MongoDB database for cache management
- Python 3.11+ runtime environment with asyncio support

## Configuration Dependencies
- Telegram API credentials (API_ID, API_HASH, BOT_TOKEN)
- MongoDB connection URI
- Admin authentication secret
- Channel ID for Telegram cache storage