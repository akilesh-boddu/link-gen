import asyncio
import logging
import os
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv, set_key

import main as deployer


async def handle_health_request(reader, writer):
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=5)
        while True:
            header = await asyncio.wait_for(reader.readline(), timeout=5)
            if header in (b"\\r\\n", b"\\n", b""):
                break
        parts = request_line.decode("latin-1").strip().split()
        path = parts[1].split("?", 1)[0] if len(parts) >= 2 else ""
        status = "200 OK" if path in ("/", "/healthz") else "404 Not Found"
        body = b"ok\\n" if status == "200 OK" else b"not found\\n"
        writer.write((f"HTTP/1.1 {status}\\r\\nContent-Type: text/plain\\r\\n"
                      f"Content-Length: {len(body)}\\r\\nConnection: close\\r\\n\\r\\n").encode() + body)
        await writer.drain()
    except (asyncio.TimeoutError, ValueError, ConnectionError):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            pass


async def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    await asyncio.start_server(handle_health_request, "0.0.0.0", port)
    log.info("Health server listening on port %s", port)


load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("repository-deployer")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
DEPLOY_INTERVAL_MINUTES = max(5, int(os.getenv("DEPLOY_INTERVAL_MINUTES", "120")))
ANNOUNCEMENT_CHANNEL_ID = os.getenv("ANNOUNCEMENT_CHANNEL_ID", "").strip()
SOURCE_REPO = os.getenv("SOURCE_REPO", "https://github.com/akilesh-him/abyss").strip()

if not DISCORD_TOKEN:
    raise SystemExit("DISCORD_TOKEN is missing. Add it to the existing .env file.")

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def persist_env_value(key: str, value: str):
    set_key(".env", key, value, quote_mode="never")
    os.environ[key] = value


def is_admin(interaction: discord.Interaction) -> bool:
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    return bool(member and (member.guild_permissions.administrator or member.guild_permissions.manage_guild))


async def admin_check(interaction: discord.Interaction) -> bool:
    if not is_admin(interaction):
        await interaction.response.send_message(
            "You need **Manage Server** or **Administrator** permission to use this command.",
            ephemeral=True,
        )
        return False
    return True


def result_embed(record: dict, heading: str):
    colors = {"complete": discord.Color.green(), "partial": discord.Color.orange(), "failed": discord.Color.red()}
    embed = discord.Embed(title=heading, color=colors.get(record.get("status"), discord.Color.blurple()),
                          timestamp=datetime.now(timezone.utc))
    embed.add_field(name="Source repository", value=record.get("source_repo", SOURCE_REPO), inline=False)
    for result in record.get("results", []):
        provider = result.get("provider", "Provider")
        if result.get("url"):
            value = f"[Open deployment]({result['url']})"
            if result.get("stable_url") and result["stable_url"] != result["url"]:
                value += f"\\n[Stable app URL]({result['stable_url']})"
            if result.get("version"):
                value += f"\\nVersion: `{result['version']}`"
        else:
            value = "Deployment failed: " + result.get("error", "Unknown error")[:700]
        embed.add_field(name=provider, value=value, inline=True)
    if record.get("error"):
        embed.add_field(name="Build error", value=record["error"][:900], inline=False)
    embed.set_footer(text=f"Run {record.get('id', 'unknown')} • status: {record.get('status', 'unknown')}")
    return embed


async def get_announcement_channel():
    channel_id = os.getenv("ANNOUNCEMENT_CHANNEL_ID", "").strip()
    if not channel_id.isdigit():
        return None
    channel = bot.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.exception("Could not access configured announcement channel")
            return None
    return channel


async def announce_record(record: dict, heading: str):
    channel = await get_announcement_channel()
    if channel is None:
        log.info("No usable announcement channel is configured.")
        return
    await channel.send(embed=result_embed(record, heading))


class CmdsGroup(app_commands.Group):
    def __init__(self):
        super().__init__(name="cmds", description="Configure and control repository deployments")

    @app_commands.command(name="setup", description="Choose the channel for deployment announcements")
    @app_commands.describe(channel="Text channel where deployment results should be posted")
    async def setup(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if not await admin_check(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("Run this command inside your server.", ephemeral=True)
            return
        if not channel.permissions_for(interaction.guild.me).send_messages:
            await interaction.response.send_message(
                f"I cannot send messages in {channel.mention}. Give me Send Messages and Embed Links permissions.",
                ephemeral=True,
            )
            return
        persist_env_value("ANNOUNCEMENT_CHANNEL_ID", str(channel.id))
        persist_env_value("GUILD_ID", str(interaction.guild_id))
        await interaction.response.send_message(
            f"Setup complete. Deployment results will be posted in {channel.mention}.\\n"
            f"Current source: `{deployer.REPO_URL}`. Schedule: every {DEPLOY_INTERVAL_MINUTES} minutes.",
            ephemeral=True,
        )

    @app_commands.command(name="repo", description="Change the GitHub repository to deploy")
    @app_commands.describe(repository_url="Full GitHub repository URL")
    async def repo(self, interaction: discord.Interaction, repository_url: str):
        if not await admin_check(interaction):
            return
        try:
            normalized = deployer.normalize_repo_url(repository_url)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        persist_env_value("SOURCE_REPO", normalized)
        deployer.REPO_URL = normalized
        await interaction.response.send_message(f"Source repository updated to `{normalized}`.", ephemeral=True)

    @app_commands.command(name="deploy", description="Build and deploy the selected repository now")
    async def deploy(self, interaction: discord.Interaction):
        if not await admin_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            record = await asyncio.to_thread(deployer.deploy_all, deployer.REPO_URL)
            await announce_record(record, "Repository deployment results")
            await interaction.followup.send(
                f"Deployment run `{record['id']}` finished with status **{record['status']}**. "
                "Check the announcement channel for the provider URLs.",
                ephemeral=True,
            )
        except Exception:
            log.exception("Manual deployment failed")
            await interaction.followup.send("The deployment could not be started. Check the bot logs.", ephemeral=True)

    @app_commands.command(name="status", description="Show the most recent deployment")
    async def status(self, interaction: discord.Interaction):
        if not await admin_check(interaction):
            return
        files = sorted(deployer.HISTORY.glob("*.json"), reverse=True)
        if not files:
            await interaction.response.send_message("No deployment runs have been recorded yet.", ephemeral=True)
            return
        import json
        try:
            record = json.loads(files[0].read_text(encoding="utf-8"))
            await interaction.response.send_message(embed=result_embed(record, "Latest deployment"), ephemeral=True)
        except (OSError, ValueError):
            await interaction.response.send_message("Could not read the latest deployment record.", ephemeral=True)

    @app_commands.command(name="pause", description="Pause scheduled deployments")
    async def pause(self, interaction: discord.Interaction):
        if not await admin_check(interaction):
            return
        if scheduled_deploy.is_running():
            scheduled_deploy.cancel()
        await interaction.response.send_message("Scheduled deployments paused. Manual /cmds deploy still works.", ephemeral=True)

    @app_commands.command(name="resume", description="Resume scheduled deployments")
    async def resume(self, interaction: discord.Interaction):
        if not await admin_check(interaction):
            return
        if not scheduled_deploy.is_running():
            scheduled_deploy.start()
        await interaction.response.send_message("Scheduled deployments resumed.", ephemeral=True)


bot.tree.add_command(CmdsGroup())


@tasks.loop(minutes=DEPLOY_INTERVAL_MINUTES)
async def scheduled_deploy():
    try:
        record = await asyncio.to_thread(deployer.deploy_all, deployer.REPO_URL)
        await announce_record(record, "Scheduled repository deployment")
    except Exception:
        log.exception("Scheduled deployment failed")
        channel = await get_announcement_channel()
        if channel:
            await channel.send("The scheduled deployment could not be completed. Check the bot logs.")


@scheduled_deploy.before_loop
async def before_scheduled_deploy():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id if bot.user else "unknown")
    try:
        synced = await bot.tree.sync()
        log.info("Synced %d application commands", len(synced))
    except discord.HTTPException:
        log.exception("Could not sync slash commands")
    if not scheduled_deploy.is_running():
        scheduled_deploy.start()


@bot.event
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    log.exception("Slash command error", exc_info=error)
    message = "Something went wrong while running that command. Check the bot logs."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


async def main():
    await start_health_server()
    await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
