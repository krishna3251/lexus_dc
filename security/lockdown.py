"""Reversible lockdown with a durable journal of changed permission fields."""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4
from weakref import WeakValueDictionary

import discord
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

import mongo_helper
from core.logging import security_logger
from security.models import ActionResult, GuildSecurityConfig, SecurityActionType

logger = logging.getLogger(__name__)
LOCKED_FIELDS = (
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
)


class LockdownManager:
    """Preserve the original overwrite before editing Discord."""

    def __init__(self):
        self._guild_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def _guild_lock(self, guild_id: int) -> asyncio.Lock:
        return self._guild_locks.setdefault(guild_id, asyncio.Lock())

    @staticmethod
    def _journal():
        return mongo_helper.get_collection("security_lockdowns")

    async def status(self, guild_id: int) -> str:
        journal = self._journal()
        if journal is None:
            return "Journal unavailable"
        try:
            entry = await journal.find_one({"guild_id": guild_id}, {"_id": 1})
        except PyMongoError:
            return "Journal unavailable"
        return "Recovery pending" if entry else "Ready"

    @staticmethod
    def _result(*, reason=None, error=None):
        return ActionResult(
            success=error is None, action=SecurityActionType.LOCKDOWN,
            reason=reason, error=error,
        )

    async def _apply(self, journal, guild, channel, fields, reason, scope):
        current = channel.overwrites_for(guild.default_role)
        original = {name: getattr(current, name) for name in fields if getattr(current, name) is not False}
        if not original:
            return False
        operation = uuid4().hex
        key = {"_id": str(channel.id)}
        entry = await journal.find_one_and_update(
            key, {"$setOnInsert": {"guild_id": guild.id, "channel_id": channel.id, "operation": operation,
                                   "original": original, "scope": scope, "state": "pending"}},
            upsert=True, return_document=ReturnDocument.AFTER)
        if entry.get("operation") != operation:
            return False
        key["operation"] = operation
        current.update(**dict.fromkeys(original, False))
        try:
            await channel.set_permissions(guild.default_role, overwrite=current, reason=reason[:512])
        except (discord.Forbidden, discord.NotFound):
            await journal.delete_one(key)
            raise
        result = await journal.update_one(key, {"$set": {"state": "applied"}})
        return bool(result.matched_count)

    async def channel_lock(self, guild, channel, reason, *, release=False):
        journal = self._journal()
        if journal is None:
            return self._result(error="Channel lock history is unavailable.")
        async with self._guild_lock(guild.id):
            try:
                if not release:
                    if await self._apply(journal, guild, channel, ("send_messages",), reason, "channel"):
                        return self._result(reason="Channel locked.")
                    return self._result(error="Channel already locked or recovery pending.")
                entry = await journal.find_one({"_id": str(channel.id), "guild_id": guild.id, "scope": "channel"})
                if not entry or entry.get("state") != "applied":
                    return self._result(error="No confirmed single-channel lock to release. Review the current overwrite.")
                current = channel.overwrites_for(guild.default_role)
                if current.send_messages is False:
                    current.send_messages = entry["original"]["send_messages"]
                    await channel.set_permissions(guild.default_role, overwrite=None if current.is_empty() else current,
                                                  reason=reason[:512])
                await journal.delete_one({"_id": entry["_id"], "operation": entry["operation"]})
                return self._result(reason="Channel lock released.")
            except (discord.HTTPException, PyMongoError) as exc:
                return self._result(error=f"Channel lock operation incomplete ({type(exc).__name__}).")

    async def lock_guild(
        self, guild: discord.Guild, reason: str, config: GuildSecurityConfig,
    ) -> ActionResult:
        if not guild.me or not guild.me.guild_permissions.manage_roles:
            return self._result(error="Bot lacks Manage Roles permission")
        journal = self._journal()
        if journal is None:
            return self._result(error="Lockdown requires an available recovery journal")

        locked_channels = failed = 0
        everyone = guild.default_role
        async with self._guild_lock(guild.id):
            for channel in guild.text_channels:
                if channel.id in config.protected_channels or channel.id == config.security_log_channel_id:
                    continue
                try:
                    if await self._apply(journal, guild, channel, LOCKED_FIELDS, reason, "guild"):
                        locked_channels += 1
                except (discord.HTTPException, PyMongoError) as exc:
                    logger.warning("Lockdown failed in guild %s channel %s (%s)", guild.id, channel.id, type(exc).__name__)
                    failed += 1

        security_logger.event(
            incident_id="LOCKDOWN", guild_id=guild.id, actor_id=None, event_type="LOCKDOWN_ACTIVE",
            risk="CRITICAL", score=95.0, action="LOCKDOWN",
            result="FAILED" if failed or not locked_channels else "SUCCESS",
            details=f"Locked {locked_channels} channels, {failed} failed",
        )
        if failed:
            return self._result(error=f"Locked {locked_channels} channels. {failed} failed. Check the recovery journal before retrying.")
        if not locked_channels:
            return self._result(error="No eligible channels needed changes")
        return self._result(reason=f"Lockdown activated across {locked_channels} channels")

    async def unlock_guild(self, guild: discord.Guild, config: GuildSecurityConfig) -> ActionResult:
        if not guild.me or not guild.me.guild_permissions.manage_roles:
            return self._result(error="Bot lacks Manage Roles permission")
        journal = self._journal()
        if journal is None:
            return self._result(error="Lockdown recovery journal is unavailable")

        restored = pending = removed = 0
        everyone = guild.default_role
        async with self._guild_lock(guild.id):
            try:
                async for entry in journal.find({"guild_id": guild.id, "scope": {"$ne": "channel"}}):
                    if entry.get("state", "applied") != "applied":
                        pending += 1
                        continue
                    key = {"_id": entry["_id"]}
                    try:
                        channel = await guild.fetch_channel(entry["channel_id"])
                        current = channel.overwrites_for(everyone)
                        changes = {
                            name: value for name, value in entry["original"].items()
                            if getattr(current, name) is False
                        }
                        if changes:
                            current.update(**changes)
                            await channel.set_permissions(
                                everyone, overwrite=None if current.is_empty() else current,
                                reason="Lexus Security: Lockdown released",
                            )
                        await journal.delete_one(key)
                        restored += 1
                    except discord.NotFound:
                        await journal.delete_one(key)
                        removed += 1
                    except (discord.HTTPException, PyMongoError) as exc:
                        logger.warning("Lockdown restore failed in guild %s channel %s (%s)",
                                       guild.id, entry["channel_id"], type(exc).__name__)
                        pending += 1
            except PyMongoError:
                return self._result(error=f"Processed {restored} channels before the journal became unavailable. Retry release.")
        security_logger.event(
            incident_id="LOCKDOWN", guild_id=guild.id, actor_id=None, event_type="LOCKDOWN_RELEASED",
            risk="CRITICAL", score=0.0, action="LOCKDOWN_RELEASE",
            result="FAILED" if pending or not (restored or removed) else "SUCCESS",
            details=f"Processed {restored} channels, {pending} pending, {removed} deleted",
        )
        if pending:
            return self._result(error=f"Processed {restored} channels. {pending} still need recovery. Retry release.")
        if not restored and not removed:
            return self._result(error="No lockdown recovery entries were found")
        return self._result(reason=f"Lockdown released. Processed {restored} channels and removed {removed} deleted channels.")


lockdown_manager = LockdownManager()
