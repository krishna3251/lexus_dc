"""
Database persistence service for Lexus Security Engine.
Integrates with MongoDB with an automatic in-memory fallback if the database
is offline or experiencing intermittent connectivity issues.
"""

from __future__ import annotations
from datetime import datetime, timezone, timedelta
import logging
import time
from typing import Optional, Any
import mongo_helper
from core.logging import security_logger

logger = logging.getLogger(__name__)


class SecurityDatabaseService:
    """Provides resilient persistence for security events, incidents, baselines, and configuration."""

    def __init__(self):
        # In-memory fallbacks when MongoDB is offline
        self._fallback_config: dict[int, dict[str, Any]] = {}
        self._fallback_incidents: dict[tuple[int, str], dict[str, Any]] = {}
        self._fallback_baselines: dict[int, dict[str, Any]] = {}
        self._fallback_trust: dict[int, dict[str, Any]] = {}

    def is_connected(self) -> bool:
        return mongo_helper.get_db() is not None

    # ── Security Configuration ─────────────────────────────────────

    async def get_config(self, guild_id: int) -> dict[str, Any]:
        """Fetch security config for a guild or return in-memory/default."""
        try:
            col = mongo_helper.get_collection("security_config")
            if col is not None:
                doc = await col.find_one({"guild_id": guild_id})
                self._fallback_config[guild_id] = doc or {}
        except Exception as e:
            security_logger.database_failure("get_config", e)

        return self._fallback_config.get(guild_id, {"security_mode": "audit", "policy_unavailable": True})

    async def save_config(self, guild_id: int, config_data: dict[str, Any]) -> bool:
        """Upsert security configuration."""
        try:
            col = mongo_helper.get_collection("security_config")
            if col is not None:
                config_data = {**config_data, "updated_at": time.time()}
                await col.update_one(
                    {"guild_id": guild_id},
                    {"$set": config_data},
                    upsert=True
                )
                self._fallback_config.pop(guild_id, None)
                return True
        except Exception as e:
            security_logger.database_failure("save_config", e)
        return False

    # ── Incidents ──────────────────────────────────────────────────

    async def save_incident(self, incident_data: dict[str, Any]) -> bool:
        """Upsert a security incident document."""
        inc_id = incident_data.get("incident_id")
        key = (incident_data["guild_id"], inc_id)

        try:
            col = mongo_helper.get_collection("security_incidents")
            if col is not None:
                await col.update_one(
                    {"guild_id": key[0], "incident_id": inc_id},
                    {"$set": {**incident_data, "expires_at": datetime.now(timezone.utc) + timedelta(days=30)}},
                    upsert=True
                )
                return True
        except Exception as e:
            security_logger.database_failure("save_incident", e)
        self._fallback_incidents[key] = incident_data
        if len(self._fallback_incidents) > 500:
            del self._fallback_incidents[next(iter(self._fallback_incidents))]
        return False

    async def get_incident(self, guild_id: int, incident_id: str) -> Optional[dict[str, Any]]:
        """Retrieve an incident by ID."""
        try:
            col = mongo_helper.get_collection("security_incidents")
            if col is not None:
                doc = await col.find_one({"guild_id": guild_id, "incident_id": incident_id})
                if doc:
                    return doc
        except Exception as e:
            security_logger.database_failure("get_incident", e)

        return self._fallback_incidents.get((guild_id, incident_id))

    async def get_recent_incidents(self, guild_id: int, limit: int = 10) -> list[dict[str, Any]]:
        """Retrieve recent incidents for a guild."""
        try:
            col = mongo_helper.get_collection("security_incidents")
            if col is not None:
                cursor = col.find({"guild_id": guild_id}).sort("created_at", -1).limit(limit)
                return await cursor.to_list(length=limit)
        except Exception as e:
            security_logger.database_failure("get_recent_incidents", e)

        # Fallback
        items = [
            inc for inc in self._fallback_incidents.values()
            if inc.get("guild_id") == guild_id
        ]
        items.sort(key=lambda x: x.get("created_at", 0), reverse=True)
        return items[:limit]

    # ── Events & Actions (Bounded / TTL) ──────────────────────────

    async def log_event(self, event_data: dict[str, Any]) -> bool:
        """Persist a normalized security event."""
        try:
            col = mongo_helper.get_collection("security_events")
            if col is not None:
                await col.insert_one({**event_data, "expires_at": datetime.now(timezone.utc) + timedelta(days=30)})
                return True
        except Exception as e:
            security_logger.database_failure("log_event", e)
        return False

    async def log_action(self, action_data: dict[str, Any]) -> bool:
        """Persist a security action result."""
        try:
            col = mongo_helper.get_collection("security_actions")
            if col is not None:
                await col.insert_one({**action_data, "expires_at": datetime.now(timezone.utc) + timedelta(days=30)})
                return True
        except Exception as e:
            security_logger.database_failure("log_action", e)
        return False

    # ── Baselines & Snapshots ──────────────────────────────────────

    async def save_baseline(self, guild_id: int, baseline_data: dict[str, Any]) -> bool:
        """Store trusted server structural baseline."""
        try:
            versions = mongo_helper.get_collection("security_baseline_versions")
            if versions is not None:
                await versions.insert_one(dict(baseline_data))
                self._fallback_baselines[guild_id] = baseline_data
                return True
        except Exception as e:
            security_logger.database_failure("save_baseline", e)
        return False

    async def get_baseline(self, guild_id: int) -> Optional[dict[str, Any]]:
        """Read the latest immutable version, with support for legacy baselines."""
        try:
            versions = mongo_helper.get_collection("security_baseline_versions")
            if versions is not None:
                doc = await versions.find_one({"guild_id": guild_id}, sort=[("timestamp", -1), ("_id", -1)])
                if doc:
                    self._fallback_baselines[guild_id] = doc
                    return doc
            col = mongo_helper.get_collection("security_baselines")
            if col is not None:
                doc = await col.find_one({"guild_id": guild_id})
                if doc:
                    return doc
        except Exception as e:
            security_logger.database_failure("get_baseline", e)

        return self._fallback_baselines.get(guild_id)

    # ── Quarantine State ───────────────────────────────────────────

    async def begin_quarantine(self, guild_id: int, user_id: int, data: dict) -> bool:
        col = mongo_helper.get_collection("security_quarantine")
        if col is None:
            return False
        # Mongo's unique _id reserves one operation per member across workers.
        existing = await self.get_quarantine(guild_id, user_id)
        if existing:
            return False
        await col.insert_one({**data, "_id": f"{guild_id}:{user_id}", "guild_id": guild_id,
                              "user_id": user_id, "state": "pending"})
        return True

    async def get_quarantine(self, guild_id: int, user_id: int) -> Optional[dict]:
        col = mongo_helper.get_collection("security_quarantine")
        if col is None:
            raise RuntimeError("Quarantine database unavailable")
        return await col.find_one({"guild_id": guild_id, "user_id": user_id})

    async def mark_quarantine(self, record: dict, state: str) -> bool:
        col = mongo_helper.get_collection("security_quarantine")
        if col is None:
            return False
        key = {"_id": record["_id"], "quarantined_at": record["quarantined_at"],
               "state": record.get("state")}
        if state == "released":
            return bool((await col.delete_one(key)).deleted_count)
        return bool((await col.update_one(key, {"$set": {"state": state}})).matched_count)


# Global singleton instance
security_db = SecurityDatabaseService()
