import discord
import logging
import os
import sys
import time
import threading
import asyncio
from pathlib import Path
from discord.ext import commands, tasks
from logging.handlers import RotatingFileHandler
from core.config import config
from core.environment import load_environment
from core.interaction_response import interaction_unavailable, report_error
from services.lavalink import LavalinkConnection

# Load credentials before importing services that inspect the environment.
load_environment()

# === Optional imports ===
try:
    import wavelink
    WAVELINK_AVAILABLE = True
except ImportError:
    WAVELINK_AVAILABLE = False

try:
    from api import app as fastapi_app
    API_AVAILABLE = True
except ImportError:
    fastapi_app = None
    API_AVAILABLE = False

try:
    from stats_store import server_stats
except ImportError:
    server_stats = {"members": 0, "channels": 0, "roles": 0, "boosts": 0, "boost_level": 0}

try:
    import mongo_helper
    MONGO_AVAILABLE = True
except ImportError:
    mongo_helper = None
    MONGO_AVAILABLE = False

# === Load env ===
TOKEN = os.getenv("DISCORD_TOKEN")

# === Logging ===
os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s]: %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler("logs/bot_log.txt", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    ]
)
from core.logging import install_secret_redaction
install_secret_redaction()

BOT_OWNER_ID = config.owner_id
BOT_VERSION = config.bot_version
LAVALINK_URI = config.lavalink_uri
LAVALINK_PASSWORD = config.lavalink_password

intents = discord.Intents.default()
intents.message_content = True
intents.guilds          = True
intents.members         = True


async def _dynamic_prefix(bot: commands.Bot, message: discord.Message):
    if not message.guild:
        return commands.when_mentioned_or("lx ")(bot, message)
    try:
        if MONGO_AVAILABLE and mongo_helper:
            cfg    = await mongo_helper.get_guild_config(message.guild.id)
            prefix = cfg.get("prefix", "lx ")
        else:
            prefix = "lx "
    except Exception:
        prefix = "lx "
    return commands.when_mentioned_or(prefix)(bot, message)


def _update_server_stats():
    """Helper to update server stats cache for the API."""
    server_stats["members"]  = sum(g.member_count or 0 for g in bot.guilds)
    server_stats["channels"] = sum(len(g.channels)     for g in bot.guilds)
    server_stats["roles"]    = sum(len(g.roles)         for g in bot.guilds)


class RequiredCogError(RuntimeError):
    """A required Discord extension did not load."""


class Bot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=_dynamic_prefix,
            intents=intents,
            help_command=None,
            owner_id=BOT_OWNER_ID
        )
        self.start_time          = time.time()
        self.commands_used       = 0
        self.status_cycle        = 0
        self.processing_commands = set()
        self.lavalink = LavalinkConnection(wavelink) if WAVELINK_AVAILABLE else None
        self.commands_synced = False
        self.required_cogs_loaded = False
        self.ready_lock = asyncio.Lock()

    async def setup_hook(self):
        logging.info("⚙️  Running setup_hook...")

        if MONGO_AVAILABLE and mongo_helper:
            try:
                db = await mongo_helper.connect()
                logging.info("✅ MongoDB connected" if db is not None else "⚠️ MongoDB not connected")
            except Exception as e:
                logging.error(f"❌ MongoDB error: {e}")

        cog_root = Path(__file__).resolve().parent / "cogs"
        cog_files = sorted(path.name for path in cog_root.glob("*.py") if path.name != "__init__.py")
        priority  = [f for f in cog_files if f.startswith(("security", "ai_engine", "help", "admin", "core"))]
        rest      = [f for f in cog_files if f not in priority]

        loaded: list[str] = []
        failed: list[tuple[str, str, str]] = []

        for filename in priority + rest:
            cog_path = f"cogs.{filename[:-3]}"
            try:
                if cog_path not in self.extensions:
                    await self.load_extension(cog_path)
                loaded.append(filename)
                logging.info(f"✅ Loaded: {cog_path}")
            except Exception as e:
                exc_type = type(e).__name__
                exc_msg = str(e)
                failed.append((filename, exc_type, exc_msg))
                logging.error(f"❌ Failed {cog_path} [{exc_type}]: {exc_msg}")

        logging.info("📦 Startup Cog Summary:")
        logging.info(f"   Loaded cogs: {len(loaded)}")
        logging.info(f"   Failed cogs: {len(failed)}")
        if failed:
            for fname, exc_type, err_msg in failed:
                logging.error(f"   ❌ {fname} | {exc_type}: {err_msg}")

        required = {"security.py", "ai_engine.py", "help.py"}
        self.required_cogs_loaded = required.issubset(loaded)
        if not self.required_cogs_loaded:
            raise RequiredCogError(f"Required Discord modules failed: {', '.join(sorted(required.difference(loaded)))}")

        if not self.status_rotation.is_running():
            self.status_rotation.start()
        if MONGO_AVAILABLE and mongo_helper and mongo_helper.get_db() is None and not self.connect_database.is_running():
            self.connect_database.start()

    @tasks.loop(seconds=30)
    async def connect_database(self):
        if await mongo_helper.connect() is not None:
            self.connect_database.stop()

    @connect_database.before_loop
    async def before_connect_database(self):
        await self.wait_until_ready()

    async def close(self):
        logging.info("🛑 Closing bot session...")
        self.status_rotation.cancel()
        self.connect_database.cancel()
        brain = getattr(self, "ai_engine", None)
        if brain is not None:
            try:
                await brain.close()
            except Exception:
                logging.exception("Error closing AI engine")
        try:
            from security.engine import security_engine
            await security_engine.stop()
        except Exception as e:
            logging.error(f"Error stopping security engine: {e}")

        try:
            if self.lavalink is not None:
                await self.lavalink.close()
        except Exception:
            logging.exception("Error closing Lavalink")
        try:
            # Unload cogs and close Discord's gateway before the event loop ends.
            await super().close()
        finally:
            if MONGO_AVAILABLE and mongo_helper:
                try:
                    await mongo_helper.disconnect()
                except Exception:
                    logging.exception("Error disconnecting Mongo")

    async def process_commands(self, message: discord.Message):
        if message.id in self.processing_commands:
            return
        self.processing_commands.add(message.id)
        try:
            ctx = await self.get_context(message)
            if ctx.valid:
                await self.invoke(ctx)
        finally:
            self.processing_commands.discard(message.id)

    async def on_command_completion(self, ctx):
        self.commands_used += 1

    async def on_app_command_completion(self, interaction, command):
        if not hasattr(command, "wrapped"):
            self.commands_used += 1

    @tasks.loop(minutes=5)
    async def status_rotation(self):
        statuses = [
            "for commands | lx help",
            f"over {len(self.guilds)} servers",
            f"{len(self.users)} users",
            f"{self.commands_used} commands used",
            f"Lexus v{BOT_VERSION} | lx bio",
        ]
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name=statuses[self.status_cycle % len(statuses)]
            )
        )
        self.status_cycle += 1

    @status_rotation.before_loop
    async def before_status(self):
        await self.wait_until_ready()


bot = Bot()
if fastapi_app is not None:
    fastapi_app.state.bot_readiness = lambda: bot.is_ready() and bot.required_cogs_loaded


async def connect_lavalink():
    if bot.lavalink is not None and LAVALINK_PASSWORD:
        await bot.lavalink.connect(bot, LAVALINK_URI, LAVALINK_PASSWORD)


@bot.event
async def on_wavelink_node_ready(payload):
    logging.info("✅ Lavalink node ready: %s", payload.node.identifier)


@bot.event
async def on_ready():
    logging.info(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")
    async with bot.ready_lock:
        if not bot.commands_synced:
            try:
                synced = await bot.tree.sync()
                bot.commands_synced = True
                logging.info(f"✅ Synced {len(synced)} slash commands")
            except Exception as e:
                logging.error(f"❌ Sync failed: {e}")
    _update_server_stats()
    await connect_lavalink()
    logging.info(f"🚀 Ready! {len(bot.users)} users across {len(bot.guilds)} servers")


@bot.event
async def on_guild_join(guild: discord.Guild):
    _update_server_stats()
    channel = guild.system_channel or next(
        (ch for ch in guild.text_channels if ch.permissions_for(guild.me).send_messages), None
    )
    if channel:
        try:
            await channel.send(embed=discord.Embed(
                title="👋 Thanks for adding LX Bot!",
                description="Use `lx help` to see all commands.",
                color=discord.Color.green()
            ))
        except discord.Forbidden:
            pass


@bot.event
async def on_guild_remove(guild: discord.Guild):
    _update_server_stats()


@bot.command(name="bio", aliases=["about", "owner"])
async def bio_command(ctx: commands.Context):
    embed = discord.Embed(title="🤖 About LX Bot", color=discord.Color.green())
    embed.add_field(name="Owner",   value=f"<@{BOT_OWNER_ID}>",       inline=True)
    embed.add_field(name="Version", value=BOT_VERSION,                 inline=True)
    embed.add_field(name="Serving", value=f"{len(bot.guilds)} servers", inline=True)
    embed.set_thumbnail(url=bot.user.display_avatar.url)
    await ctx.send(embed=embed)


@bot.command(name="restart")
@commands.is_owner()
async def restart(ctx: commands.Context):
    await ctx.send("🔄 Restarting...")
    await bot.close()
    os.execv(sys.executable, ["python"] + sys.argv)


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if interaction_unavailable(error):
        logging.warning("Command interaction already acknowledged or expired; skipping duplicate error reply")
        return
    embed = discord.Embed(title="⚠️ Error", color=discord.Color.red())
    if isinstance(error, commands.MissingRequiredArgument):
        embed.description = f"Missing argument: **{error.param.name}**"
    elif isinstance(error, commands.MissingPermissions):
        embed.description = "You don't have permission to use this command."
    elif isinstance(error, commands.CommandOnCooldown):
        embed.description = f"Cooldown active. Retry in **{error.retry_after:.1f}s**"
    else:
        embed.description = "An unexpected error occurred."
        logging.error("Command error: %s", error, exc_info=(type(error), error, error.__traceback__))
    try:
        if ctx.interaction is not None:
            await report_error(ctx.interaction, error, embed)
        else:
            await ctx.send(embed=embed, delete_after=10)
    except discord.HTTPException as reply_error:
        logging.warning("Unable to deliver command error (code %s)", reply_error.code)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
    if interaction_unavailable(error):
        logging.warning("Slash interaction already acknowledged or expired; skipping duplicate error reply")
        return
    logging.error("Slash error: %s", error, exc_info=(type(error), error, error.__traceback__))
    embed = discord.Embed(title="⚠️ Error", description="Something went wrong.", color=discord.Color.red())
    try:
        await report_error(interaction, error, embed)
    except discord.HTTPException as reply_error:
        logging.warning("Unable to deliver slash error (code %s)", reply_error.code)


# === API server — binds to $PORT for Render health checks ===
def run_api():
    import uvicorn

    port = int(os.environ.get("PORT", 10000))
    if not API_AVAILABLE or fastapi_app is None:
        # If api.py is missing, spin up a minimal health-check server
        from fastapi import FastAPI
        _app = FastAPI()

        @_app.get("/")
        @_app.head("/")
        def root():
            return {"status": "ok"}

        logging.info(f"🌐 Fallback health server on port {port}")
        uvicorn.run(_app, host="0.0.0.0", port=port, log_level="warning")
        return

    logging.info(f"🌐 API server on port {port}")
    uvicorn.run(fastapi_app, host="0.0.0.0", port=port, log_level="warning")


async def start_bot():
    if not TOKEN:
        logging.critical("❌ DISCORD_TOKEN not set in environment!")
        return
    async with bot:
        await _start_with_retries()


async def _start_with_retries():
    for attempt in range(1, 6):
        try:
            logging.info(f"🚀 Starting bot (attempt {attempt}/5)")
            await bot.start(TOKEN)
            return
        except RequiredCogError:
            raise
        except discord.LoginFailure:
            raise RuntimeError("Discord login failed. Check DISCORD_TOKEN.") from None
        except discord.HTTPException as e:
            wait = min(30 * attempt, 300)
            logging.warning(f"⚠️ HTTP {e.status} — retrying in {wait}s")
            await asyncio.sleep(wait)
        except Exception as e:
            wait = min(10 * attempt, 60)
            logging.error(f"❌ {e} — retrying in {wait}s")
            await asyncio.sleep(wait)
    raise RuntimeError("Discord startup retries exhausted")


if __name__ == "__main__":
    if not TOKEN:
        logging.critical("❌ DISCORD_TOKEN not set in environment!")
        sys.exit(1)
    # Start web server first (Render health checks need it)
    threading.Thread(target=run_api, daemon=True).start()

    try:
        asyncio.run(start_bot())
    except KeyboardInterrupt:
        logging.info("🛑 Shutdown initiated by user.")
    except Exception as e:
        logging.critical(f"💥 Fatal error: {e}", exc_info=True)
        sys.exit(1)
