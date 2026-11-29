"""Private, per-recipient daily counts of durable security and recovery records."""

from datetime import datetime, timedelta, timezone
import logging

import discord
from pymongo.errors import DuplicateKeyError, PyMongoError

import mongo_helper

logger = logging.getLogger(__name__)


async def daily_digest(bot, guild, end):
    """Report the preceding UTC day. Preserve ambiguous sends for manual review."""
    start = end - timedelta(days=1)
    receipts = mongo_helper.get_collection("security_digest_deliveries")
    if receipts is None:
        return
    day = start.date().isoformat()
    key = {"guild_id": guild.id}
    queries = (
        ("Recorded incidents updated", "security_incidents",
         {"updated_at": {"$gte": start.timestamp(), "$lt": end.timestamp()}}),
        ("Open incidents now", "security_incidents", {"state": {"$in": ["OPEN", "CONTAINED"]}}),
        ("Pending quarantine or release", "security_quarantine", {"state": {"$in": ["pending", "releasing"]}}),
        ("Outstanding channel recovery records", "security_lockdowns", {}),
        ("Failed actions recorded", "security_actions",
         {"success": False, "timestamp": {"$gte": start.timestamp(), "$lt": end.timestamp()}}),
    )
    lines = [f"**Lexus security · {discord.utils.escape_markdown(guild.name)}**",
             f"Recorded activity for {day} UTC. Recovery counts as of <t:{int(datetime.now(timezone.utc).timestamp())}:f>."]
    for label, collection, query in queries:
        try:
            count = await mongo_helper.get_collection(collection).count_documents({**key, **query}, maxTimeMS=3000)
        except PyMongoError:
            count = "unavailable"
        lines.append(f"{label}: {count}")
    audit = guild.me and guild.me.guild_permissions.view_audit_log
    lines.append(f"Audit-log permission now: {'available' if audit else 'missing'}.")
    lines.append("Counts cover stored records. Offline periods and failed writes may be missing.")
    for recipient in {guild.owner_id, bot.owner_id} - {None}:
        receipt = {"_id": f"{day}:{guild.id}:{recipient}"}
        try:
            await receipts.insert_one({**receipt, **key, "state": "sending", "created_at": end})
        except DuplicateKeyError:
            continue
        try:
            user = bot.get_user(recipient) or await bot.fetch_user(recipient)
            await user.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())
            state = "delivered"
        except (discord.Forbidden, discord.NotFound):
            state = "undeliverable"
        except discord.HTTPException:
            state = "delivery_unknown"
        await receipts.update_one(receipt, {"$set": {"state": state}})
