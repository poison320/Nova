"""Discord bot: pings you when Roblox ships a new client/Studio version.

Run:  python roblox_pinger_bot.py
Env:  DISCORD_TOKEN (required), ALERT_CHANNEL_ID,
      PING_USER_IDS (comma-separated staff user IDs to ping individually;
      legacy singular PING_USER_ID still works, both are merged),
      PING_ROLE_ID / PING_ROLE_IDS (optional role also pinged),
      POLL_SECONDS (default 60), PORT (optional keep-alive HTTP server,
      Render free web services set this automatically).

Slash commands (no Message Content privileged intent needed):
  /version        show the currently tracked versions
  /forcecheck     check right now and report
  /pingtest       send a test ping to the alert channel
  /setchannel     (admin) save this channel as the alert channel
  /addping        (admin) ping this user on every update too
  /removeping     (admin) stop pinging this user
  /pinglist       show everyone (and any role) currently pinged
  /addpingrole    (admin) also ping a staff role
  /removepingrole (admin) stop pinging a role

First run only records the current versions, no ping. Later runs ping
only when a version actually changes (compared on clientVersionUpload).
"""

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

try:
    from aiohttp import web
except ImportError:  # keep-alive server is optional
    web = None

PLATFORMS = {
    "Windows Player": "https://clientsettingscdn.roblox.com/v2/client-version/windowsplayer",
    "Studio": "https://clientsettingscdn.roblox.com/v2/client-version/windowsstudio",
    "Mac Player": "https://clientsettingscdn.roblox.com/v2/client-version/macplayer",
}
STATE_FILE = Path(__file__).with_name("state.json")


def load_dotenv() -> None:
    """Tiny .env reader so local runs need no extra dependency. Real env wins."""
    env_file = Path(__file__).with_name(".env")
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
ALERT_CHANNEL_ID = os.environ.get("ALERT_CHANNEL_ID", "").strip()


def merge_ids(*sources) -> list[int]:
    """Merge ID sources (env strings and/or saved lists), deduped, order kept.

    Accepts comma/space/semicolon-separated strings or lists of ints/strs.
    Non-numeric junk is dropped, so a typo'd env var can never crash the bot.
    """
    merged: list[int] = []
    seen: set[int] = set()
    for source in sources:
        if source is None:
            continue
        values = source if isinstance(source, (list, tuple, set)) else [source]
        for value in values:
            for part in re.split(r"[\s,;]+", str(value).strip()):
                if part.isdigit() and int(part) not in seen:
                    seen.add(int(part))
                    merged.append(int(part))
    return merged


# Permanent ping targets from env (survive Render redeploys).
# Singular legacy vars are still honoured and merged in.
ENV_PING_USER_IDS = merge_ids(os.environ.get("PING_USER_IDS", ""), os.environ.get("PING_USER_ID", ""))
ENV_PING_ROLE_IDS = merge_ids(os.environ.get("PING_ROLE_IDS", ""), os.environ.get("PING_ROLE_ID", ""))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("roblox-pinger-bot")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    # Retry: on Windows, OneDrive/antivirus can briefly lock state.json.
    for attempt in range(5):
        try:
            tmp.replace(STATE_FILE)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2 * (attempt + 1))


def fetch_versions() -> dict:
    """Blocking fetch, called via asyncio.to_thread so the loop never stalls."""
    import requests

    versions = {}
    for name, url in PLATFORMS.items():
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("version") or not data.get("clientVersionUpload"):
            raise ValueError(f"empty version payload for {name}: {data!r}")
        versions[name] = {
            "version": data["version"],
            "upload": data["clientVersionUpload"],
        }
    return versions


def alert_channel_id(state: dict) -> int | None:
    """Env wins, then whatever /setchannel saved, else None."""
    raw = ALERT_CHANNEL_ID or str(state.get("config", {}).get("alert_channel_id", ""))
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


class RobloxPingerBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()  # no privileged intents needed
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.state: dict = load_state()
        self._check_lock = asyncio.Lock()  # on_ready + poll must never double-ping

    # --- ping targets: env vars (permanent) merged with /addping saves ---
    def ping_targets(self) -> tuple[list[int], list[int]]:
        """(user_ids, role_ids) pinged on every alert, deduped."""
        config = self.state.get("config", {})
        users = merge_ids(ENV_PING_USER_IDS, config.get("ping_user_ids"))
        roles = merge_ids(ENV_PING_ROLE_IDS, config.get("ping_role_ids"))
        return users, roles

    def mention_content(self) -> str:
        users, roles = self.ping_targets()
        parts = [f"<@{uid}>" for uid in users] + [f"<@&{rid}>" for rid in roles]
        return " ".join(parts) if parts else "@here"

    def allowed_mentions(self) -> discord.AllowedMentions:
        users, roles = self.ping_targets()
        if not users and not roles:
            return discord.AllowedMentions(everyone=True)
        return discord.AllowedMentions(
            users=[discord.Object(id=uid) for uid in users],
            roles=[discord.Object(id=rid) for rid in roles],
            everyone=False,
        )

    def _saved_ids(self, key: str) -> list[str]:
        return [str(v) for v in self.state.get("config", {}).get(key, [])]

    def _save_ping_ids(self, key: str, ids: list[str]) -> None:
        self.state.setdefault("config", {})[key] = ids
        save_state(self.state)

    def add_ping_user(self, user_id: int) -> bool:
        """Save a user to ping. False = already covered (saved or env)."""
        if user_id in merge_ids(ENV_PING_USER_IDS, self._saved_ids("ping_user_ids")):
            return False
        saved = self._saved_ids("ping_user_ids")
        saved.append(str(user_id))
        self._save_ping_ids("ping_user_ids", saved)
        return True

    def remove_ping_user(self, user_id: int) -> bool:
        """Remove a saved user. False = not in the saved list (may be env-only)."""
        saved = self._saved_ids("ping_user_ids")
        if str(user_id) not in saved:
            return False
        saved.remove(str(user_id))
        self._save_ping_ids("ping_user_ids", saved)
        return True

    def add_ping_role(self, role_id: int) -> bool:
        if role_id in merge_ids(ENV_PING_ROLE_IDS, self._saved_ids("ping_role_ids")):
            return False
        saved = self._saved_ids("ping_role_ids")
        saved.append(str(role_id))
        self._save_ping_ids("ping_role_ids", saved)
        return True

    def remove_ping_role(self, role_id: int) -> bool:
        saved = self._saved_ids("ping_role_ids")
        if str(role_id) not in saved:
            return False
        saved.remove(str(role_id))
        self._save_ping_ids("ping_role_ids", saved)
        return True

    async def setup_hook(self) -> None:
        await self.tree.sync()
        if web is not None and os.environ.get("PORT"):
            asyncio.create_task(start_health_server(self))
        self.poll.start()

    async def on_ready(self) -> None:
        log.info("logged in as %s", self.user)
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="for Roblox updates",
            )
        )
        await self.check_versions(announce_baseline=True)

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll(self) -> None:
        await self.check_versions()

    @poll.before_loop
    async def _before_poll(self) -> None:
        await self.wait_until_ready()

    async def alert(self, name: str, old: dict, new: dict) -> None:
        cid = alert_channel_id(self.state)
        if cid is None:
            log.warning("no alert channel set; use /setchannel in the channel you want pinged")
            return
        channel = self.get_channel(cid)
        if channel is None:
            log.warning("alert channel %s not visible to the bot", cid)
            return

        embed = discord.Embed(
            title=f"Roblox update detected: {name}",
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Version", value=f"`{old.get('version')}` -> `{new['version']}`", inline=False)
        embed.add_field(name="Build", value=f"`{new['upload']}`", inline=False)
        await channel.send(
            content=self.mention_content(),
            embed=embed,
            allowed_mentions=self.allowed_mentions(),
        )

    async def check_versions(self, announce_baseline: bool = False) -> list[str]:
        """Fetch, diff, ping on change. Returns human-readable change lines."""
        async with self._check_lock:
            return await self._check_versions_locked(announce_baseline)

    async def _check_versions_locked(self, announce_baseline: bool = False) -> list[str]:
        try:
            fresh = await asyncio.to_thread(fetch_versions)
        except Exception as exc:  # keep last-known state on any failure
            log.warning("version fetch failed (%s); will retry next poll", exc)
            return [f"fetch failed: {exc}"]

        changes: list[str] = []
        dirty = False
        for name, new in fresh.items():
            known = self.state.get(name)
            if known is None:
                self.state[name] = new
                dirty = True
                if announce_baseline:
                    log.info("%s baseline recorded: %s (%s)", name, new["version"], new["upload"])
                continue
            if known.get("upload") != new["upload"]:
                log.info("%s changed: %s -> %s", name, known.get("version"), new["version"])
                await self.alert(name, known, new)
                self.state[name] = new
                dirty = True
                changes.append(f"{name}: `{known.get('version')}` -> `{new['version']}`")
        if dirty:
            save_state(self.state)
        return changes


async def start_health_server(bot: RobloxPingerBot) -> None:
    """GET / -> 200. Point UptimeRobot (every 5 min) at it to keep Render free awake."""
    app = web.Application()

    async def index(_request):
        return web.Response(text="roblox-pinger up\n")

    app.router.add_get("/", index)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.environ["PORT"]))
    await site.start()
    log.info("health server listening on PORT=%s", os.environ["PORT"])


def build_commands(bot: RobloxPingerBot) -> None:
    @bot.tree.command(name="version", description="Show tracked Roblox versions")
    async def version(interaction: discord.Interaction) -> None:
        lines = []
        for name in PLATFORMS:
            known = bot.state.get(name, {})
            lines.append(f"**{name}**: `{known.get('version', 'unknown')}` (`{known.get('upload', '?')}`)")
        embed = discord.Embed(title="Tracked Roblox versions", description="\n".join(lines), color=discord.Color.blue())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="forcecheck", description="Check Roblox versions right now")
    async def forcecheck(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        changes = await bot.check_versions()
        msg = "\n".join(changes) if changes else "No changes. Versions are current."
        await interaction.followup.send(msg, ephemeral=True)

    @bot.tree.command(name="pingtest", description="Send a test ping to the alert channel")
    async def pingtest(interaction: discord.Interaction) -> None:
        cid = alert_channel_id(bot.state)
        if cid is None:
            await interaction.response.send_message("No alert channel set. Run /setchannel here first.", ephemeral=True)
            return
        channel = bot.get_channel(cid)
        if channel is None:
            await interaction.response.send_message(f"Channel {cid} is not visible to me.", ephemeral=True)
            return
        await channel.send(
            f"{bot.mention_content()} test ping from roblox-pinger. Update alerts work.",
            allowed_mentions=bot.allowed_mentions(),
        )
        await interaction.response.send_message("Test ping sent.", ephemeral=True)

    @bot.tree.command(name="setchannel", description="Save this channel as the alert channel (admin)")
    @app_commands.default_permissions(administrator=True)
    async def setchannel(interaction: discord.Interaction) -> None:
        bot.state.setdefault("config", {})["alert_channel_id"] = interaction.channel_id
        save_state(bot.state)
        await interaction.response.send_message("This channel is now the alert channel.", ephemeral=True)

    @bot.tree.command(name="addping", description="Also ping this user individually on every Roblox update (admin)")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(user="Staff member to ping on updates")
    async def addping(interaction: discord.Interaction, user: discord.User) -> None:
        if user.bot:
            await interaction.response.send_message("Bots don't need update pings — pick a person.", ephemeral=True)
            return
        if bot.add_ping_user(user.id):
            msg = f"{user.mention} will now be pinged individually on every Roblox update."
        elif user.id in ENV_PING_USER_IDS:
            msg = f"{user.mention} is already pinged via the PING_USER_IDS env var on the host."
        else:
            msg = f"{user.mention} is already in the ping list."
        await interaction.response.send_message(msg, ephemeral=True)

    @bot.tree.command(name="removeping", description="Stop pinging this user on Roblox updates (admin)")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(user="Staff member to stop pinging")
    async def removeping(interaction: discord.Interaction, user: discord.User) -> None:
        if bot.remove_ping_user(user.id):
            msg = f"{user.mention} removed from the ping list."
            if user.id in ENV_PING_USER_IDS:
                msg += " Note: still pinged via the PING_USER_IDS env var on the host — remove it there to fully stop."
        elif user.id in ENV_PING_USER_IDS:
            msg = f"{user.mention} is pinged from the PING_USER_IDS env var on the host, not /addping. Remove it there instead."
        else:
            msg = f"{user.mention} isn't in the ping list."
        await interaction.response.send_message(msg, ephemeral=True)

    @bot.tree.command(name="addpingrole", description="Also ping a staff role on every Roblox update (admin)")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(role="Staff role to ping on updates")
    async def addpingrole(interaction: discord.Interaction, role: discord.Role) -> None:
        changed = bot.add_ping_role(role.id)
        msg =(
            f"{role.mention} will now be pinged on every Roblox update."
            if changed
            else f"{role.mention} is already in the ping list."
        )
        me = interaction.guild.me if interaction.guild else None
        can_ping = role.mentionable or (
            me is not None
            and interaction.channel is not None
            and interaction.channel.permissions_for(me).mention_everyone
        )
        if not can_ping:
            msg += (
                "\nWarning: I can't actually ping this role yet. Either set the role to"
                " **Mentionable** (Role settings) or give me the **Mention Everyone**"
                " permission in the alert channel."
            )
        await interaction.response.send_message(msg, ephemeral=True)

    @bot.tree.command(name="removepingrole", description="Stop pinging this role on Roblox updates (admin)")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(role="Staff role to stop pinging")
    async def removepingrole(interaction: discord.Interaction, role: discord.Role) -> None:
        if bot.remove_ping_role(role.id):
            msg = f"{role.mention} removed from the ping list."
            if role.id in ENV_PING_ROLE_IDS:
                msg += " Note: still pinged via the PING_ROLE_ID env var on the host — remove it there to fully stop."
        elif role.id in ENV_PING_ROLE_IDS:
            msg = f"{role.mention} is pinged from the PING_ROLE_ID env var on the host, not /addpingrole. Remove it there instead."
        else:
            msg = f"{role.mention} isn't in the ping list."
        await interaction.response.send_message(msg, ephemeral=True)

    @bot.tree.command(name="pinglist", description="Show everyone pinged on Roblox updates")
    async def pinglist(interaction: discord.Interaction) -> None:
        users, roles = bot.ping_targets()
        if not users and not roles:
            desc = "Nobody — alerts fall back to @here. Add staff with /addping."
        else:
            lines = [f"<@{uid}>" for uid in users] + [f"<@&{rid}>" for rid in roles]
            desc = "\n".join(lines)
            desc += "\n\nIDs: " + ", ".join(str(x) for x in users + roles)
        embed = discord.Embed(title="Pinged on Roblox updates", description=desc, color=discord.Color.blue())
        await interaction.response.send_message(embed=embed, ephemeral=True)


def main() -> None:
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is not set. See .env.example / README.md")
    bot = RobloxPingerBot()
    build_commands(bot)

    async def runner() -> None:
        async with bot:
            await bot.start(TOKEN)

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
