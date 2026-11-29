"""Recovery and privacy invariants at storage, policy, and Discord boundaries."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bson import BSON
from core.events import SecurityEventType
from security.baseline import BaselineManager
from security.dedup import EventDeduplicator
from security.incidents import Incident
from security.models import GuildSecurityConfig, SecurityEvent, SecurityState
from security.quarantine import QuarantineManager
from services.database import SecurityDatabaseService
from services.snapshots import GuildStructureSnapshot
from cogs.moderation import ModerationCog


class AuditRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_baseline_round_trip_after_restart_and_failed_replacement(self):
        old = GuildStructureSnapshot(42, "server", 1, True, {42: {"name": "@everyone"}},
                                     {12: {"overwrites": {"42": {"allow": 0, "deny": 1}}}})
        durable = []
        coll = MagicMock()

        async def insert(doc):
            durable.append(BSON.encode(doc))

        async def latest(*args, **kwargs):
            return BSON(durable[-1]).decode() if durable else None

        coll.insert_one = AsyncMock(side_effect=insert)
        coll.find_one = AsyncMock(side_effect=latest)
        with patch("services.database.mongo_helper.get_collection", return_value=coll):
            storage = SecurityDatabaseService()
            self.assertTrue(await storage.save_baseline(42, old.to_dict()))
            coll.insert_one.side_effect = OSError("offline")
            self.assertFalse(await storage.save_baseline(42, {**old.to_dict(), "roles": {}}))
            self.assertEqual(GuildStructureSnapshot.from_dict(await SecurityDatabaseService().get_baseline(42)), old)
        self.assertEqual(len(durable), 1)

    async def test_baseline_refuses_capture_during_incident(self):
        with patch("security.baseline.capture_guild_snapshot") as capture:
            for state in (SecurityState.RAID, SecurityState.PANIC, SecurityState.RECOVERY, SecurityState.ELEVATED):
                success, _, _ = await BaselineManager().capture_and_save_baseline(SimpleNamespace(id=42), state)
                self.assertFalse(success)
            capture.assert_not_called()

    async def test_quarantine_requires_durable_intent_before_role_edit(self):
        manager = QuarantineManager()
        role = SimpleNamespace(id=44)
        member = SimpleNamespace(id=17, roles=[], edit=AsyncMock())
        guild = SimpleNamespace(id=42, me=object(), get_role=lambda _: role)
        with patch("security.quarantine.can_bot_act_on_member", return_value=(True, "")), \
             patch.object(manager, "valid_role", return_value=True), \
             patch("security.quarantine.security_db.get_quarantine", AsyncMock(return_value=None)), \
             patch("security.quarantine.security_db.begin_quarantine", AsyncMock(return_value=False)):
            result = await manager.quarantine_member(guild, member, "test", GuildSecurityConfig(42, quarantine_role_id=44))
            self.assertFalse(result.success)
            member.edit.assert_not_awaited()

    async def test_missing_quarantine_record_never_strips_roles(self):
        member = SimpleNamespace(id=17, edit=AsyncMock(), remove_roles=AsyncMock())
        with patch("security.quarantine.security_db.get_quarantine", AsyncMock(return_value=None)):
            result = await QuarantineManager().release_member(SimpleNamespace(id=42), member, GuildSecurityConfig(42))
        self.assertFalse(result.success)
        member.edit.assert_not_awaited()
        member.remove_roles.assert_not_awaited()

    def test_incident_evidence_discards_message_body_without_changing_detector_input(self):
        event = SecurityEvent(42, SecurityEventType.MESSAGE, metadata={"content": "private message", "message_id": 1})
        inc = Incident("example", 42, None)
        inc.add_event(event)
        self.assertEqual(inc.to_dict()["events"][0]["metadata"], {"message_id": 1})
        self.assertEqual(event.metadata["content"], "private message")

    def test_audit_redelivery_deduplicates_across_time_buckets(self):
        dedup = EventDeduplicator()
        event = SecurityEvent(42, SecurityEventType.ROLE_UPDATE, timestamp=10, metadata={"audit": {"audit_id": 55}})
        self.assertFalse(dedup.check_and_record(event))
        event.timestamp += 5
        self.assertTrue(dedup.check_and_record(event))
        event.guild_id += 1
        self.assertFalse(dedup.check_and_record(event))

    async def test_only_original_and_still_authorized_moderator_can_confirm(self):
        actor = SimpleNamespace(id=1, top_role=5, guild_permissions=SimpleNamespace(kick_members=True))
        guild = SimpleNamespace(id=7, owner_id=9, me=SimpleNamespace(id=6, top_role=7,
            guild_permissions=SimpleNamespace(kick_members=True)), get_member=lambda _: SimpleNamespace(id=2, top_role=1))
        interaction = SimpleNamespace(guild=guild, user=actor, response=SimpleNamespace(send_message=AsyncMock()))
        cog = ModerationCog.__new__(ModerationCog)
        cog.has_mod_role_or_owner = AsyncMock(return_value=True)
        self.assertTrue(await cog.authorize_submit(interaction, 1, 2, "kick_members"))
        self.assertFalse(await cog.authorize_submit(interaction, 3, 2, "kick_members"))
        actor.guild_permissions.kick_members = False
        self.assertFalse(await cog.authorize_submit(interaction, 1, 2, "kick_members"))

    async def test_release_after_interrupted_apply_uses_original_record_after_restart(self):
        ordinary = SimpleNamespace(id=51, managed=False, is_default=lambda: False)
        quarantine = SimpleNamespace(id=52, managed=False, is_default=lambda: False)
        member = SimpleNamespace(id=17, roles=[ordinary], add_roles=AsyncMock(), remove_roles=AsyncMock())
        member.edit = AsyncMock(return_value=SimpleNamespace(roles=[quarantine]))
        guild = SimpleNamespace(id=42, channels=[], me=object(), get_role={51: ordinary, 52: quarantine}.get)
        config = GuildSecurityConfig(42, quarantine_role_id=52)
        database = MagicMock()
        records = {}

        async def begin(guild_id, member_id, data):
            self.assertEqual(member.edit.await_count, 0)
            records.update(data, _id="42:17", state="pending")
            return True

        async def transition(record, state):
            if state == "applied":
                raise ConnectionError("simulated acknowledgement loss")
            self.assertEqual(record["state"], records["state"])
            records["state"] = state
            return True

        async def read(*_):
            return dict(records) or None

        database.begin_quarantine = AsyncMock(side_effect=begin)
        database.mark_quarantine = AsyncMock(side_effect=transition)
        database.get_quarantine = AsyncMock(side_effect=read)
        with patch("security.quarantine.security_db", database), \
             patch("security.quarantine.can_bot_act_on_member", return_value=(True, "")), \
             patch.object(QuarantineManager, "valid_role", return_value=True):
            result = await QuarantineManager().quarantine_member(guild, member, "test", config)
            self.assertFalse(result.success)
            self.assertEqual(records["state"], "pending")
            self.assertEqual(records["previous_roles"], [51])
            member.roles = [quarantine]
            result = await QuarantineManager().release_member(guild, member, GuildSecurityConfig(42))
            self.assertTrue(result.success)
            member.add_roles.assert_awaited_once_with(ordinary, reason="Lexus quarantine release")
            member.remove_roles.assert_awaited_once_with(quarantine, reason="Lexus quarantine release")
            self.assertEqual(records["state"], "released")
