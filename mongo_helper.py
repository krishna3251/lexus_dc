"""
Centralized MongoDB helper for Lexus bot.

Requires MONGO_URI in .env (free M0 Atlas cluster is fine).
Uses PyMongo Async for async operations with discord.py.
"""

import os
import logging
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError
from core.environment import load_environment

load_environment()

logger = logging.getLogger(__name__)

_client: AsyncMongoClient = None
_db = None


async def connect():
    """Connect to MongoDB. Call once at bot startup."""
    global _client, _db
    if _db is not None:
        return _db
    mongo_uri = os.getenv("MONGO_URI", "").strip()
    db_name = os.getenv("MONGO_DB_NAME", "lexus_bot").strip() or "lexus_bot"
    if not mongo_uri:
        logger.warning("MONGO_URI not set – MongoDB features disabled.")
        return None
    if not mongo_uri.startswith(("mongodb://", "mongodb+srv://")):
        logger.error(
            "MONGO_URI is invalid. Use a MongoDB connection URI starting with "
            "mongodb:// or mongodb+srv://, not a mongosh command."
        )
        return None
    try:
        _client = AsyncMongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
        # Verify connection
        await _client.admin.command("ping")
        _db = _client[db_name]
        try:
            for name in ("security_incidents", "security_events", "security_actions"):
                await _db[name].create_index("expires_at", expireAfterSeconds=0)
            await _db.security_incidents.create_index([("guild_id", 1), ("updated_at", -1)])
            await _db.security_baseline_versions.create_index([("guild_id", 1), ("timestamp", -1)])
            await _db.security_digest_deliveries.create_index("created_at", expireAfterSeconds=90 * 86400)
        except PyMongoError as exc:
            logger.warning("Security indexes unavailable (%s)", type(exc).__name__)
        logger.info(f"✅ Connected to MongoDB database: {db_name}")
        return _db
    except Exception as e:
        logger.error("❌ MongoDB connection failed (%s). Check the configured URI, network access and credentials.", type(e).__name__)
        if _client is not None:
            await _client.close()
        _client = None
        _db = None
        return None


async def disconnect():
    """Gracefully close MongoDB connection."""
    global _client, _db
    if _client is not None:
        await _client.close()
        _client = None
        _db = None
        logger.info("MongoDB connection closed.")


def get_db():
    """Return the database instance (None if not connected)."""
    return _db


def get_collection(name: str):
    """Shortcut to get a collection. Returns None if DB not connected."""
    if _db is None:
        return None
    return _db[name]


# ─── Collection helpers ────────────────────────────────────────────

async def get_guild_config(guild_id: int) -> dict:
    """Get full config document for a guild, or empty dict."""
    col = get_collection("guild_config")
    if col is None:
        return {}
    doc = await col.find_one({"guild_id": guild_id})
    return doc or {}


async def update_guild_config(guild_id: int, update: dict):
    """Upsert a guild config field."""
    col = get_collection("guild_config")
    if col is None:
        raise PyMongoError("Guild settings storage is unavailable")
    await col.update_one(
        {"guild_id": guild_id},
        {"$set": update},
        upsert=True,
    )


async def get_antinuke(guild_id: int) -> dict:
    """Get antinuke settings for a guild."""
    col = get_collection("antinuke")
    if col is None:
        return {}
    doc = await col.find_one({"guild_id": guild_id})
    return doc or {}


async def update_antinuke(guild_id: int, update: dict):
    """Upsert antinuke settings."""
    col = get_collection("antinuke")
    if col is None:
        return
    await col.update_one(
        {"guild_id": guild_id},
        {"$set": update},
        upsert=True,
    )


async def get_warnings(guild_id: int, user_id: int) -> list:
    """Get all warnings for a user in a guild."""
    col = get_collection("warnings")
    if col is None:
        return []
    cursor = col.find({"guild_id": guild_id, "user_id": user_id}).sort("timestamp", -1)
    return await cursor.to_list(length=100)


async def add_warning(doc: dict):
    """Insert a warning document."""
    col = get_collection("warnings")
    if col is None:
        return
    await col.insert_one(doc)


async def get_karma(guild_id: int, user_id: int) -> dict:
    """Get karma record for a user."""
    col = get_collection("karma")
    if col is None:
        return {}
    doc = await col.find_one({"guild_id": guild_id, "user_id": user_id})
    return doc or {}


async def update_karma(guild_id: int, user_id: int, update: dict):
    """Upsert karma record."""
    col = get_collection("karma")
    if col is None:
        return
    await col.update_one(
        {"guild_id": guild_id, "user_id": user_id},
        {"$set": update},
        upsert=True,
    )


async def inc_karma(guild_id: int, user_id: int, increments: dict):
    """Increment karma fields atomically."""
    col = get_collection("karma")
    if col is None:
        return
    await col.update_one(
        {"guild_id": guild_id, "user_id": user_id},
        {"$inc": increments},
        upsert=True,
    )


async def get_levels(guild_id: int, user_id: int) -> dict:
    """Get XP/level record."""
    col = get_collection("levels")
    if col is None:
        return {}
    doc = await col.find_one({"guild_id": guild_id, "user_id": user_id})
    return doc or {}


async def update_levels(guild_id: int, user_id: int, update: dict):
    """Upsert level record."""
    col = get_collection("levels")
    if col is None:
        return
    await col.update_one(
        {"guild_id": guild_id, "user_id": user_id},
        {"$set": update},
        upsert=True,
    )


async def inc_levels(guild_id: int, user_id: int, increments: dict):
    """Increment XP fields atomically."""
    col = get_collection("levels")
    if col is None:
        return
    await col.update_one(
        {"guild_id": guild_id, "user_id": user_id},
        {"$inc": increments},
        upsert=True,
    )
