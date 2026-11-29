"""
Quarantine manager for Lexus Security Engine.
Provides isolated containment of compromised or suspicious actors, saves previous roles
for seamless release, and implements quarantine hold protection against unauthorized tampering.
"""

from __future__ import annotations
import asyncio
from weakref import WeakValueDictionary
import time
import logging
from typing import Optional, Any
import discord
from security.models import ActionResult, SecurityActionType, GuildSecurityConfig
from core.permissions import can_bot_act_on_member, can_bot_manage_role
from core.logging import security_logger
from services.database import security_db

logger = logging.getLogger(__name__)


class QuarantineManager:
    """Manages member quarantine states, role stripping, and role restoration."""

    def __init__(self):
        self._locks = WeakValueDictionary()

    @staticmethod
    def valid_role(guild, role):
        return (role is not None and not role.is_default() and not role.managed
                and role.permissions.value == 0 and role < guild.me.top_role
                and all(ch.overwrites_for(role).pair()[0].value == 0 for ch in guild.channels))

    async def setup_quarantine_role(self, guild: discord.Guild) -> Optional[discord.Role]:
        """Ensure a dedicated, isolated Quarantine role exists in the guild."""
        bot = guild.me
        if not bot.guild_permissions.manage_roles:
            return None

        # Look for existing role
        for r in guild.roles:
            if r.name.lower() == "lexus-quarantine" and self.valid_role(guild, r):
                return r

        # Create isolated quarantine role
        try:
            role = await guild.create_role(
                name="lexus-quarantine",
                color=discord.Color.dark_grey(),
                permissions=discord.Permissions.none(),
                reason="Lexus Security Quarantine System Setup"
            )
            # Apply overwrites to all channels
            for ch in guild.channels:
                try:
                    await ch.set_permissions(
                        role,
                        send_messages=False,
                        send_messages_in_threads=False,
                        create_public_threads=False,
                        create_private_threads=False,
                        speak=False,
                        add_reactions=False
                    )
                except Exception:
                    pass
            return role
        except Exception as e:
            logger.error(f"Failed to create quarantine role in {guild.name}: {e}")
            return None

    async def quarantine_member(
        self,
        guild: discord.Guild,
        member: discord.Member,
        reason: str,
        config: GuildSecurityConfig
    ) -> ActionResult:
        """Quarantine a member by saving their roles and applying the quarantine role."""
        lock = self._locks.setdefault((guild.id, member.id), asyncio.Lock())
        async with lock:
            try:
                return await self._apply(guild, member, reason, config)
            except Exception as exc:
                return self._error(member, f"Quarantine incomplete ({type(exc).__name__}). Check the recovery record.")

    @staticmethod
    def _error(member, message):
        return ActionResult(False, SecurityActionType.QUARANTINE, target_id=member.id, error=message)

    async def _apply(self, guild, member, reason, config):
        allowed, detail = can_bot_act_on_member(guild.me, member, "manage_roles")
        if not allowed:
            return self._error(member, detail)
        record = await security_db.get_quarantine(guild.id, member.id)
        if record:
            return self._error(member, "An existing quarantine record requires review or release.")
        role = guild.get_role(config.quarantine_role_id)
        if not self.valid_role(guild, role):
            return self._error(member, "Configure a manageable quarantine role with zero guild permissions.")
        if role in member.roles:
            return self._error(member, "The quarantine role was already assigned outside this operation.")
        stripped = [r for r in member.roles if not r.is_default() and not r.managed]
        record = {"quarantine_role_id": role.id, "previous_roles": [r.id for r in stripped],
                  "quarantined_at": time.time(), "reason": reason}
        if not await security_db.begin_quarantine(guild.id, member.id, record):
            return self._error(member, "Could not reserve a durable quarantine record.")
        record.update(_id=f"{guild.id}:{member.id}", state="pending")
        kept = [r for r in member.roles if r.managed]
        updated = await member.edit(roles=[*kept, role], reason=f"Lexus quarantine: {reason}"[:512])
        if updated is None or role not in updated.roles:
            return self._error(member, "Role edit could not be verified. Recovery record retained.")
        for channel in guild.channels:
            permissions = channel.permissions_for(updated)
            if permissions.view_channel and (permissions.send_messages or permissions.speak
                    or permissions.send_messages_in_threads or permissions.add_reactions):
                return self._error(member, "Member retains communication access. Review or release pending quarantine.")
        if not await security_db.mark_quarantine(record, "applied"):
            return self._error(member, "Role edit completed. Recovery record needs reconciliation.")
        return ActionResult(True, SecurityActionType.QUARANTINE, target_id=member.id, reason=reason)

    async def release_member(self, guild, member, config):
        lock = self._locks.setdefault((guild.id, member.id), asyncio.Lock())
        async with lock:
            try:
                record = await security_db.get_quarantine(guild.id, member.id)
                if not record:
                    return self._error(member, "No quarantine record exists for this member.")
                role_id = record.get("quarantine_role_id") or config.quarantine_role_id
                if not role_id:
                    return self._error(member, "The legacy record needs its original quarantine role.")
                allowed, detail = can_bot_act_on_member(guild.me, member, "manage_roles")
                if not allowed:
                    return self._error(member, detail)
                if record.get("state") != "releasing":
                    if not await security_db.mark_quarantine(record, "releasing"):
                        return self._error(member, "Recovery record changed. Try release again.")
                    record["state"] = "releasing"
                missing = []
                for role_id_to_restore in record["previous_roles"]:
                    role = guild.get_role(role_id_to_restore)
                    if role is None:
                        missing.append(role_id_to_restore)
                    elif not role.managed and role not in member.roles:
                        await member.add_roles(role, reason="Lexus quarantine release")
                quarantine_role = guild.get_role(role_id)
                if quarantine_role:
                    await member.remove_roles(quarantine_role, reason="Lexus quarantine release")
                if missing:
                    return self._error(member, f"Quarantine role removed. {len(missing)} original roles no longer exist; record retained.")
                if not await security_db.mark_quarantine(record, "released"):
                    return self._error(member, "Roles restored. Retry to close the recovery record.")
                return ActionResult(True, SecurityActionType.QUARANTINE, target_id=member.id, reason="Released from quarantine.")
            except Exception as exc:
                return self._error(member, f"Release incomplete ({type(exc).__name__}). Retry after checking permissions.")


# Global quarantine manager instance
quarantine_manager = QuarantineManager()
