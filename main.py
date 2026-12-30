import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional, List

import discord
from discord.ext import commands, tasks
from aiohttp import web

PREFIX = "k"
DATA_FILE = Path("bot_data.json")
NO_ROLES_NAME = "No-Roles"

DEFAULT_REASONS = [
    "Toxicity (تخريب)",
    "Spam (إزعاج)",
    "NSFW / Rule Break",
]

DURATION_OPTIONS = [
    ("1h", "1 Hour", 3600),
    ("6h", "6 Hours", 6 * 3600),
    ("12h", "12 Hours", 12 * 3600),
    ("17h", "17 Hours", 17 * 3600),
    ("24h", "24 Hours", 24 * 3600),
    ("7d", "7 Days", 7 * 86400),
]


def load_data() -> Dict[str, Any]:
    if not DATA_FILE.exists():
        return {"guilds": {}}
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"guilds": {}}


def save_data(data: Dict[str, Any]) -> None:
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DATA_FILE)


def ensure_guild(data: Dict[str, Any], guild_id: int) -> Dict[str, Any]:
    gid = str(guild_id)
    guilds = data.setdefault("guilds", {})
    if gid not in guilds:
        guilds[gid] = {
            "owners": [],
            "mods": [],
            "admins": [],
            "reasons": list(DEFAULT_REASONS),
            "whitelist_roles": [],
            "no_roles": {},  # user_id -> {roles, by, by_role, reason, expires_at, applied_at}
            "blacklist": {},  # user_id -> {by, reason, added_at}
            "log_channel": None,
            "bl_log_channel": None,
            "auto_reactions": {},  # channel_id -> [emojis]
            "clear_chat_channels": [],  # [channel_id]
            "vip_users": {},  # user_id -> {title, color}
            "stats": {"no_roles_count": 0, "removed_count": 0, "blacklist_count": 0},
        }
    return guilds[gid]


def get_actor_tier(guild: discord.Guild, member: discord.Member, gdata: Dict[str, Any]) -> Optional[str]:
    uid = member.id
    if guild.owner_id == uid or uid in gdata["owners"]:
        return "Owner"
    if uid in gdata["mods"]:
        return "Moderator"
    if uid in gdata["admins"]:
        return "Admin"
    return None


def fmt_duration(seconds: Optional[int]) -> str:
    if not seconds:
        return "Permanent"
    rem = max(0, int(seconds - time.time()))
    if rem == 0:
        return "Expired"
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins and not days:
        parts.append(f"{mins}m")
    return " ".join(parts) or "<1m"


def parse_user_id(token: str) -> Optional[int]:
    m = re.search(r"(\d{15,22})", token)
    return int(m.group(1)) if m else None


async def resolve_member(ctx: commands.Context, raw: Optional[str]) -> Optional[discord.Member]:
    if ctx.message.mentions:
        return ctx.message.mentions[0]
    if not raw:
        return None
    uid = parse_user_id(raw)
    if not uid:
        return None
    member = ctx.guild.get_member(uid)
    if member:
        return member
    try:
        return await ctx.guild.fetch_member(uid)
    except Exception:
        return None


async def get_or_create_no_roles_role(guild: discord.Guild) -> discord.Role:
    role = discord.utils.get(guild.roles, name=NO_ROLES_NAME)
    if role is None:
        role = await guild.create_role(
            name=NO_ROLES_NAME,
            permissions=discord.Permissions.none(),
            reason="Tribunal No-Roles setup (no permissions)",
        )
    else:
        if role.permissions.value != 0:
            await role.edit(permissions=discord.Permissions.none(), reason="Enforce zero permissions on No-Roles")

    # الضبط على مستوى الرومات: رؤية الرومات والكتابة فقط، ومنع أي صلاحيات إدارية/خطيرة
    for ch in guild.channels:
        try:
            if isinstance(ch, discord.TextChannel):
                overwrite = discord.PermissionOverwrite(
                    view_channel=True,
                    read_message_history=True,
                    send_messages=True,
                    attach_files=True,
                    embed_links=True,
                    manage_messages=False,
                    manage_channels=False,
                    manage_roles=False,
                    mention_everyone=False,
                )
                await ch.set_permissions(role, overwrite=overwrite, reason="No-Roles text access")
            elif isinstance(ch, discord.VoiceChannel):
                overwrite = discord.PermissionOverwrite(
                    view_channel=True,
                    connect=False,
                    speak=False,
                    mute_members=False,
                    deafen_members=False,
                    move_members=False,
                )
                await ch.set_permissions(role, overwrite=overwrite, reason="No-Roles voice restriction")
        except Exception:
            continue
    return role


async def send_log(guild: discord.Guild, channel_id: Optional[int], embed: discord.Embed) -> None:
    if not channel_id:
        return
    ch = guild.get_channel(channel_id)
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.send(embed=embed)
        except Exception:
            pass


class NoRolesSessionView(discord.ui.View):
    def __init__(
        self,
        bot: "TribunalBot",
        author_id: int,
        target: discord.Member,
        reason: str,
        actor_tier: str,
    ):
        super().__init__(timeout=120)
        self.bot = bot
        self.author_id = author_id
        self.target = target
        self.reason = reason
        self.actor_tier = actor_tier
        self.message: Optional[discord.Message] = None
        self.completed = False

        for code, label, seconds in DURATION_OPTIONS:
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"nr_{code}")
            btn.callback = self._make_callback(seconds, label)
            self.add_item(btn)

    def _make_callback(self, seconds: int, label: str):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("هذا الخيار خاص بمنفذ الأمر فقط.", ephemeral=True)
                return
            if self.completed:
                await interaction.response.defer()
                return
            self.completed = True
            for item in self.children:
                item.disabled = True

            guild = interaction.guild
            data = load_data()
            gdata = ensure_guild(data, guild.id)

            nr_role = await get_or_create_no_roles_role(guild)
            whitelist = set(gdata["whitelist_roles"])
            bot_member = guild.me

            saved_role_ids: List[int] = []
            roles_to_remove: List[discord.Role] = []
            for r in self.target.roles:
                if r.is_default() or r.id == nr_role.id or r.managed:
                    continue
                if r.id in whitelist:
                    continue
                if bot_member and r >= bot_member.top_role:
                    continue
                saved_role_ids.append(r.id)
                roles_to_remove.append(r)

            try:
                if roles_to_remove:
                    await self.target.remove_roles(*roles_to_remove, reason=f"No-Roles by {interaction.user}")
                await self.target.add_roles(nr_role, reason=f"No-Roles applied: {self.reason}")
            except discord.Forbidden:
                embed_err = discord.Embed(
                    title="⚠️ Hierarchy Error",
                    description="رتبة البوت أقل من بعض رتب العضو. ارفع رتبة البوت فوق رتب الأعضاء.",
                    color=discord.Color.red(),
                )
                await interaction.response.edit_message(embed=embed_err, view=self)
                return

            expires_at = int(time.time()) + seconds
            now_ts = int(time.time())
            gdata["no_roles"][str(self.target.id)] = {
                "roles": saved_role_ids,
                "by": interaction.user.id,
                "by_role": self.actor_tier,
                "reason": self.reason,
                "duration_label": label,
                "applied_at": now_ts,
                "expires_at": expires_at,
            }
            gdata["stats"]["no_roles_count"] = gdata["stats"].get("no_roles_count", 0) + 1
            save_data(data)

            now_str = datetime.now(timezone.utc).strftime("%A, %B %d, %Y at %I:%M %p UTC")
            embed = discord.Embed(
                title="📎 No-Roles Applied",
                description=f"{self.target.mention} is now restricted.",
                color=discord.Color.green(),
            )
            embed.add_field(name="👤 User", value=f"{self.target.mention}\n`{self.target.id}`", inline=False)
            embed.add_field(name="🛡️ Applied By", value=f"{interaction.user.mention} ({self.actor_tier})", inline=False)
            embed.add_field(name="📅 Applied On", value=now_str, inline=False)
            embed.add_field(name="⏳ Duration", value=f"in {label}", inline=False)
            embed.add_field(name="📝 Reason", value=self.reason, inline=False)
            embed.set_footer(text=f"Today • {self.target}")

            await interaction.response.edit_message(embed=embed, view=self)
            await send_log(guild, gdata.get("log_channel"), embed)

        return callback

    async def on_timeout(self) -> None:
        if self.completed or not self.message:
            return
        for item in self.children:
            item.disabled = True
        embed = discord.Embed(
            title="📎 Apply No-Roles (Expired)",
            description="The duration selection session has timed out.",
            color=discord.Color.dark_grey(),
        )
        try:
            await self.message.edit(embed=embed, view=self)
        except Exception:
            pass


class TribunalBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.guilds = True
        super().__init__(command_prefix=PREFIX, intents=intents, help_command=None)
        self.web_runner: Optional[web.AppRunner] = None

    async def setup_hook(self) -> None:
        self.expiry_watcher.start()
        port = os.getenv("PORT")
        if port:
            app = web.Application()
            app.router.add_get("/", lambda req: web.Response(text="Tribunal Bot Online"))
            self.web_runner = web.AppRunner(app)
            await self.web_runner.setup()
            site = web.TCPSite(self.web_runner, "0.0.0.0", int(port))
            await site.start()

    async def close(self) -> None:
        self.expiry_watcher.cancel()
        if self.web_runner:
            await self.web_runner.cleanup()
        await super().close()

    @tasks.loop(seconds=30)
    async def expiry_watcher(self) -> None:
        data = load_data()
        changed = False
        now = int(time.time())
        for gid, gdata in data.get("guilds", {}).items():
            guild = self.get_guild(int(gid))
            if not guild:
                continue
            nr_role = discord.utils.get(guild.roles, name=NO_ROLES_NAME)
            no_roles_map: Dict[str, Any] = gdata.get("no_roles", {})
            expired_ids = [uid for uid, info in no_roles_map.items() if info.get("expires_at") and info["expires_at"] <= now]
            for uid in expired_ids:
                info = no_roles_map.pop(uid)
                changed = True
                member = guild.get_member(int(uid))
                if member:
                    try:
                        if nr_role and nr_role in member.roles:
                            await member.remove_roles(nr_role, reason="No-Roles duration expired")
                        restore_roles = [guild.get_role(rid) for rid in info.get("roles", [])]
                        restore_roles = [r for r in restore_roles if r and not r.is_default() and not r.managed]
                        if restore_roles:
                            await member.add_roles(*restore_roles, reason="Restore roles after No-Roles")
                    except Exception:
                        pass
        if changed:
            save_data(data)

    @expiry_watcher.before_loop
    async def before_expiry_watcher(self) -> None:
        await self.wait_until_ready()


bot = TribunalBot()


def require_tier(allowed: List[str]):
    async def predicate(ctx: commands.Context) -> bool:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return False
        data = load_data()
        gdata = ensure_guild(data, ctx.guild.id)
        tier = get_actor_tier(ctx.guild, ctx.author, gdata)
        if tier in allowed:
            return True
        label = " / ".join(allowed)
        embed = discord.Embed(
            title=f"⚠️ Not {label}",
            description=f"This user is not a {label.lower()}.",
            color=discord.Color.gold(),
        )
        await ctx.reply(embed=embed, mention_author=False)
        return False
    return commands.check(predicate)


def require_creator():
    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild and ctx.author.id == ctx.guild.owner_id:
            return True
        embed = discord.Embed(
            title="⚠️ Server Creator Only",
            description="Only the server creator can run this command.",
            color=discord.Color.gold(),
        )
        await ctx.reply(embed=embed, mention_author=False)
        return False
    return commands.check(predicate)


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot or not message.guild:
        return

    data = load_data()
    gdata = ensure_guild(data, message.guild.id)

    # Auto-reactions on media
    reactions = gdata.get("auto_reactions", {}).get(str(message.channel.id))
    if reactions and (message.attachments or message.embeds):
        for emo in reactions:
            try:
                await message.add_reaction(emo)
            except Exception:
                pass

    # Clear-chat (keep media, delete text-only messages)
    if message.channel.id in gdata.get("clear_chat_channels", []):
        if not message.attachments and not message.content.startswith(PREFIX):
            try:
                await message.delete()
                return
            except Exception:
                pass

    await bot.process_commands(message)


# ---------------- Owner Management ----------------
@bot.command(name="addowner")
@require_creator()
async def cmd_addowner(ctx: commands.Context, raw: Optional[str] = None):
    member = await resolve_member(ctx, raw)
    if not member:
        await ctx.reply("حدد عضو: `kaddowner @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if member.id not in gdata["owners"]:
        gdata["owners"].append(member.id)
        save_data(data)
    embed = discord.Embed(title="👑 Owner Added", description=f"Added {member.mention} as a bot owner.", color=discord.Color.green())
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="removeowner")
@require_creator()
async def cmd_removeowner(ctx: commands.Context, raw: Optional[str] = None):
    member = await resolve_member(ctx, raw)
    if not member:
        await ctx.reply("حدد عضو: `kremoveowner @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if member.id in gdata["owners"]:
        gdata["owners"].remove(member.id)
        save_data(data)
    embed = discord.Embed(title="👑 Owner Removed", description=f"Removed {member.mention} from bot owners.", color=discord.Color.orange())
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="clearowners")
@require_creator()
async def cmd_clearowners(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["owners"].clear()
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="🧹 Owners Cleared", description="Cleared all custom bot owners.", color=discord.Color.orange()), mention_author=False)


@bot.command(name="ownerlist")
async def cmd_ownerlist(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    lines = [f"Creator: <@{ctx.guild.owner_id}>"]
    for uid in gdata["owners"]:
        lines.append(f"• <@{uid}> (`{uid}`)")
    await ctx.reply(embed=discord.Embed(title="👑 Bot Owners", description="\n".join(lines), color=discord.Color.blurple()), mention_author=False)


# ---------------- Moderator System ----------------
@bot.command(name="addmod")
@require_tier(["Owner"])
async def cmd_addmod(ctx: commands.Context, raw: Optional[str] = None):
    member = await resolve_member(ctx, raw)
    if not member:
        await ctx.reply("حدد عضو: `kaddmod @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if member.id not in gdata["mods"]:
        gdata["mods"].append(member.id)
        save_data(data)
    embed = discord.Embed(title="📋 Moderator Added", description=f"Successfully added {member.mention} as a moderator.", color=discord.Color.green())
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="removemod")
@require_tier(["Owner"])
async def cmd_removemod(ctx: commands.Context, raw: Optional[str] = None):
    member = await resolve_member(ctx, raw)
    if not member:
        await ctx.reply("حدد عضو: `kremovemod @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if member.id in gdata["mods"]:
        gdata["mods"].remove(member.id)
        save_data(data)
    embed = discord.Embed(title="📋 Moderator Removed", description=f"Removed {member.mention} from moderators.", color=discord.Color.orange())
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="clearmods")
@require_tier(["Owner"])
async def cmd_clearmods(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["mods"].clear()
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="🧹 Moderators Cleared", description="Removed all moderators.", color=discord.Color.orange()), mention_author=False)


@bot.command(name="modlist")
async def cmd_modlist(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    desc = "\n".join(f"• <@{uid}> (`{uid}`)" for uid in gdata["mods"]) or "No moderators."
    await ctx.reply(embed=discord.Embed(title="📋 Moderators List", description=desc, color=discord.Color.blurple()), mention_author=False)


# ---------------- Admin Management ----------------
@bot.command(name="addadmin")
@require_tier(["Owner", "Moderator"])
async def cmd_addadmin(ctx: commands.Context, raw: Optional[str] = None):
    member = await resolve_member(ctx, raw)
    if not member:
        await ctx.reply("حدد عضو: `kaddadmin @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if member.id not in gdata["admins"]:
        gdata["admins"].append(member.id)
        save_data(data)
    embed = discord.Embed(title="🛡️ Admin Added", description=f"Successfully added {member.mention} as a bot admin.", color=discord.Color.green())
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="removeadmin")
@require_tier(["Owner", "Moderator"])
async def cmd_removeadmin(ctx: commands.Context, raw: Optional[str] = None):
    member = await resolve_member(ctx, raw)
    if not member:
        await ctx.reply("حدد عضو: `kremoveadmin @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if member.id in gdata["admins"]:
        gdata["admins"].remove(member.id)
        save_data(data)
    embed = discord.Embed(title="🛡️ Admin Removed", description=f"Removed {member.mention} from bot admins.", color=discord.Color.orange())
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="clearadmins")
@require_tier(["Owner"])
async def cmd_clearadmins(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["admins"].clear()
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="🧹 Admins Cleared", description="Removed all bot admins.", color=discord.Color.orange()), mention_author=False)


@bot.command(name="adminlist")
async def cmd_adminlist(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    owners = "\n".join(f"• <@{uid}>" for uid in gdata["owners"]) or "None"
    admins = "\n".join(f"• <@{uid}>" for uid in gdata["admins"]) or "None"
    embed = discord.Embed(title="🛡️ Owners & Admins", color=discord.Color.blurple())
    embed.add_field(name="Owners", value=f"Creator: <@{ctx.guild.owner_id}>\n{owners}", inline=False)
    embed.add_field(name="Admins", value=admins, inline=False)
    await ctx.reply(embed=embed, mention_author=False)


# ---------------- Custom Presets ----------------
@bot.command(name="addreason")
@require_tier(["Owner"])
async def cmd_addreason(ctx: commands.Context, *, reason_text: Optional[str] = None):
    if not reason_text:
        await ctx.reply("اكتب السبب: `kaddreason [reasonText]`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["reasons"].append(reason_text)
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="✅ Reason Added", description=reason_text, color=discord.Color.green()), mention_author=False)


@bot.command(name="removereason")
@require_tier(["Owner"])
async def cmd_removereason(ctx: commands.Context, index: Optional[int] = None):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if index is None or index < 1 or index > len(gdata["reasons"]):
        await ctx.reply("حدد رقم صحيح من `kreasons`.", mention_author=False)
        return
    removed = gdata["reasons"].pop(index - 1)
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="🗑️ Reason Removed", description=removed, color=discord.Color.orange()), mention_author=False)


@bot.command(name="reasons")
@require_tier(["Owner"])
async def cmd_reasons(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    lines = [f"{i+1}. {r}" for i, r in enumerate(gdata["reasons"])] or ["No preset reasons."]
    await ctx.reply(embed=discord.Embed(title="📝 Preset Reasons", description="\n".join(lines), color=discord.Color.blurple()), mention_author=False)


# ---------------- No-Roles System ----------------
@bot.command(name="addnoroles")
@require_tier(["Owner", "Moderator", "Admin"])
async def cmd_addnoroles(ctx: commands.Context, raw_user: Optional[str] = None, *, rest: str = ""):
    target = await resolve_member(ctx, raw_user)
    if not target:
        embed = discord.Embed(
            title="📎 Apply No-Roles (Expired)",
            description="Mention a valid user: `kaddnoroles @user [reason]`",
            color=discord.Color.dark_grey(),
        )
        await ctx.reply(embed=embed, mention_author=False)
        return

    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    actor_tier = get_actor_tier(ctx.guild, ctx.author, gdata) or "Admin"
    reason = rest.strip() or (gdata["reasons"][0] if gdata["reasons"] else "Rule violation")

    view = NoRolesSessionView(bot, ctx.author.id, target, reason, actor_tier)
    prompt = discord.Embed(
        title="⏳ Select No-Roles Duration",
        description=f"Target: {target.mention}\nReason: `{reason}`\nChoose duration within 2 minutes.",
        color=discord.Color.blurple(),
    )
    msg = await ctx.reply(embed=prompt, view=view, mention_author=False)
    view.message = msg


@bot.command(name="removenoroles")
@require_tier(["Owner", "Moderator", "Admin"])
async def cmd_removenoroles(ctx: commands.Context, raw_user: Optional[str] = None):
    target = await resolve_member(ctx, raw_user)
    if not target:
        await ctx.reply("حدد عضو: `kremovenoroles @user`", mention_author=False)
        return

    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    actor_tier = get_actor_tier(ctx.guild, ctx.author, gdata)
    record = gdata["no_roles"].get(str(target.id))

    if record and actor_tier == "Admin" and record.get("by") != ctx.author.id:
        await ctx.reply("فقط Owners/Mods أو الأدمن الذي طبق No-Roles يقدر يشيله.", mention_author=False)
        return

    nr_role = discord.utils.get(ctx.guild.roles, name=NO_ROLES_NAME)
    try:
        if nr_role and nr_role in target.roles:
            await target.remove_roles(nr_role, reason=f"Removed No-Roles by {ctx.author}")
        if record:
            restore_roles = [ctx.guild.get_role(rid) for rid in record.get("roles", [])]
            restore_roles = [r for r in restore_roles if r and not r.is_default() and not r.managed]
            if restore_roles:
                await target.add_roles(*restore_roles, reason="Restore roles after No-Roles")
    except discord.Forbidden:
        await ctx.reply("تعذر تعديل الرتب بسبب ترتيب رتب البوت.", mention_author=False)
        return

    gdata["no_roles"].pop(str(target.id), None)
    gdata["stats"]["removed_count"] = gdata["stats"].get("removed_count", 0) + 1
    save_data(data)

    now_str = datetime.now(timezone.utc).strftime("%A, %B %d, %Y at %I:%M %p UTC")
    embed = discord.Embed(
        title="📎 No-Roles Removed",
        description=f"Successfully removed No-Roles restriction from {target.mention}.",
        color=discord.Color.green(),
    )
    embed.add_field(name="👤 User", value=target.mention, inline=False)
    embed.add_field(name="🛡️ Removed By", value=f"{ctx.author.mention} ({actor_tier})", inline=False)
    embed.add_field(name="📅 Removed On", value=now_str, inline=False)
    await ctx.reply(embed=embed, mention_author=False)
    await send_log(ctx.guild, gdata.get("log_channel"), embed)


@bot.command(name="check")
async def cmd_check(ctx: commands.Context, raw_user: Optional[str] = None):
    target = await resolve_member(ctx, raw_user) or ctx.author
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    rec = gdata["no_roles"].get(str(target.id))
    if not rec:
        await ctx.reply(f"{target.mention} لا يملك No-Roles حالياً.", mention_author=False)
        return
    embed = discord.Embed(title="🔍 No-Roles Status", color=discord.Color.blurple())
    embed.add_field(name="User", value=target.mention, inline=False)
    embed.add_field(name="Applied By", value=f"<@{rec['by']}> ({rec.get('by_role', 'Staff')})", inline=False)
    embed.add_field(name="Reason", value=rec.get("reason", "-"), inline=False)
    embed.add_field(name="Remaining", value=fmt_duration(rec.get("expires_at")), inline=False)
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="nrlist")
async def cmd_nrlist(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    items = gdata.get("no_roles", {})
    if not items:
        await ctx.reply("لا يوجد أعضاء تحت No-Roles حالياً.", mention_author=False)
        return
    lines = [f"• <@{uid}> — {fmt_duration(info.get('expires_at'))} — {info.get('reason', '')}" for uid, info in items.items()]
    await ctx.reply(embed=discord.Embed(title="📜 No-Roles Users", description="\n".join(lines[:25]), color=discord.Color.blurple()), mention_author=False)


@bot.command(name="clearnoroles")
@require_tier(["Owner", "Moderator"])
async def cmd_clearnoroles(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    nr_role = discord.utils.get(ctx.guild.roles, name=NO_ROLES_NAME)
    count = 0
    for uid, info in list(gdata["no_roles"].items()):
        member = ctx.guild.get_member(int(uid))
        if member:
            try:
                if nr_role and nr_role in member.roles:
                    await member.remove_roles(nr_role, reason="Clear all No-Roles")
                restore_roles = [ctx.guild.get_role(rid) for rid in info.get("roles", [])]
                restore_roles = [r for r in restore_roles if r and not r.is_default() and not r.managed]
                if restore_roles:
                    await member.add_roles(*restore_roles, reason="Restore roles after clear No-Roles")
            except Exception:
                pass
        count += 1
    gdata["no_roles"].clear()
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="🧹 No-Roles Cleared", description=f"Cleared {count} entries.", color=discord.Color.orange()), mention_author=False)


@bot.command(name="setlogchannel")
@require_tier(["Owner"])
async def cmd_setlogchannel(ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
    ch = channel or ctx.channel
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["log_channel"] = ch.id
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="📝 Log Channel Set", description=f"No-Roles logs -> {ch.mention}", color=discord.Color.green()), mention_author=False)


# ---------------- Blacklist System (NO BAN / NO KICK) ----------------
@bot.command(name="addblacklist")
@require_tier(["Owner"])
async def cmd_addblacklist(ctx: commands.Context, raw_user: Optional[str] = None, *, reason: str = "Blacklisted"):
    uid = parse_user_id(raw_user or "")
    if not uid:
        await ctx.reply("حدد عضو: `kaddblacklist @user [reason]`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["blacklist"][str(uid)] = {"by": ctx.author.id, "reason": reason, "added_at": int(time.time())}
    gdata["stats"]["blacklist_count"] = gdata["stats"].get("blacklist_count", 0) + 1
    save_data(data)
    embed = discord.Embed(
        title="⛔ Blacklist Added (No Ban)",
        description=f"Added <@{uid}> (`{uid}`) to blacklist.\nReason: {reason}",
        color=discord.Color.red(),
    )
    await ctx.reply(embed=embed, mention_author=False)
    await send_log(ctx.guild, gdata.get("bl_log_channel"), embed)


@bot.command(name="removeblacklist")
@require_tier(["Owner"])
async def cmd_removeblacklist(ctx: commands.Context, raw_user: Optional[str] = None):
    uid = parse_user_id(raw_user or "")
    if not uid:
        await ctx.reply("حدد عضو: `kremoveblacklist @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["blacklist"].pop(str(uid), None)
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="✅ Blacklist Removed", description=f"Removed <@{uid}> from blacklist.", color=discord.Color.green()), mention_author=False)


@bot.command(name="clearblacklist")
@require_tier(["Owner"])
async def cmd_clearblacklist(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["blacklist"].clear()
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="🧹 Blacklist Cleared", description="Cleared all blacklist entries.", color=discord.Color.orange()), mention_author=False)


@bot.command(name="blcheck")
@require_tier(["Owner"])
async def cmd_blcheck(ctx: commands.Context, raw_user: Optional[str] = None):
    uid = parse_user_id(raw_user or "")
    if not uid:
        await ctx.reply("حدد عضو: `kblcheck @user`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    rec = gdata["blacklist"].get(str(uid))
    if not rec:
        await ctx.reply(f"<@{uid}> غير موجود في القائمة السوداء.", mention_author=False)
        return
    await ctx.reply(f"<@{uid}> في القائمة السوداء — السبب: {rec.get('reason')}", mention_author=False)


@bot.command(name="bllist")
@require_tier(["Owner"])
async def cmd_bllist(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    items = gdata.get("blacklist", {})
    if not items:
        await ctx.reply("القائمة السوداء فارغة.", mention_author=False)
        return
    lines = [f"• <@{uid}> (`{uid}`) — {info.get('reason', '')}" for uid, info in items.items()]
    await ctx.reply(embed=discord.Embed(title="⛔ Blacklist", description="\n".join(lines[:25]), color=discord.Color.red()), mention_author=False)


@bot.command(name="setbllogchannel")
@require_tier(["Owner"])
async def cmd_setbllogchannel(ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
    ch = channel or ctx.channel
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["bl_log_channel"] = ch.id
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="📝 BL Log Channel Set", description=f"Blacklist logs -> {ch.mention}", color=discord.Color.green()), mention_author=False)


# ---------------- Auto-Reactions / Clear-Chat ----------------
@bot.command(name="addreaction")
@require_tier(["Owner"])
async def cmd_addreaction(ctx: commands.Context, channel: Optional[discord.TextChannel] = None, *emojis: str):
    ch = channel or ctx.channel
    if not emojis:
        await ctx.reply("مثال: `kaddreaction #media 👍 ❤️`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["auto_reactions"][str(ch.id)] = list(emojis)
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="✨ Auto-Reaction Set", description=f"{ch.mention}: {' '.join(emojis)}", color=discord.Color.green()), mention_author=False)


@bot.command(name="addclearchat")
@require_tier(["Owner"])
async def cmd_addclearchat(ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
    ch = channel or ctx.channel
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    lst = gdata["clear_chat_channels"]
    if ch.id in lst:
        lst.remove(ch.id)
        state = "Disabled"
    else:
        lst.append(ch.id)
        state = "Enabled"
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="🧹 Clear-Chat Toggled", description=f"{ch.mention}: {state} (keeps media)", color=discord.Color.blurple()), mention_author=False)


# ---------------- Whitelist Tools ----------------
@bot.command(name="addwhitelistrole")
@require_tier(["Owner"])
async def cmd_addwhitelistrole(ctx: commands.Context, raw_role: Optional[str] = None):
    role = ctx.message.role_mentions[0] if ctx.message.role_mentions else None
    if not role and raw_role:
        rid = parse_user_id(raw_role)
        role = ctx.guild.get_role(rid) if rid else None
    if not role:
        await ctx.reply("حدد رتبة: `kaddwhitelistrole @role|roleId`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if role.id not in gdata["whitelist_roles"]:
        gdata["whitelist_roles"].append(role.id)
        save_data(data)
    await ctx.reply(embed=discord.Embed(title="✅ Whitelist Role Added", description=role.mention, color=discord.Color.green()), mention_author=False)


@bot.command(name="removewhitelistrole")
@require_tier(["Owner"])
async def cmd_removewhitelistrole(ctx: commands.Context, raw_role: Optional[str] = None):
    role = ctx.message.role_mentions[0] if ctx.message.role_mentions else None
    if not role and raw_role:
        rid = parse_user_id(raw_role)
        role = ctx.guild.get_role(rid) if rid else None
    if not role:
        await ctx.reply("حدد رتبة: `kremovewhitelistrole @role|roleId`", mention_author=False)
        return
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    if role.id in gdata["whitelist_roles"]:
        gdata["whitelist_roles"].remove(role.id)
        save_data(data)
    await ctx.reply(embed=discord.Embed(title="🗑️ Whitelist Role Removed", description=role.mention, color=discord.Color.orange()), mention_author=False)


@bot.command(name="whitelistroles")
@require_tier(["Owner"])
async def cmd_whitelistroles(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    lines = [f"<@&{rid}> (`{rid}`)" for rid in gdata["whitelist_roles"]] or ["No whitelisted roles."]
    await ctx.reply(embed=discord.Embed(title="🛡️ Whitelisted Roles", description="\n".join(lines), color=discord.Color.blurple()), mention_author=False)


# ---------------- Utility ----------------
@bot.command(name="stats")
@require_tier(["Owner"])
async def cmd_stats(ctx: commands.Context):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    st = gdata["stats"]
    embed = discord.Embed(title="📊 Server Statistics", color=discord.Color.blurple())
    embed.add_field(name="Active No-Roles", value=str(len(gdata["no_roles"])), inline=True)
    embed.add_field(name="Total Applied", value=str(st.get("no_roles_count", 0)), inline=True)
    embed.add_field(name="Total Removed", value=str(st.get("removed_count", 0)), inline=True)
    embed.add_field(name="Blacklist Entries", value=str(len(gdata["blacklist"])), inline=True)
    embed.add_field(name="Mods / Admins", value=f"{len(gdata['mods'])} / {len(gdata['admins'])}", inline=True)
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="panel")
@require_tier(["Owner"])
async def cmd_panel(ctx: commands.Context):
    nr_role = discord.utils.get(ctx.guild.roles, name=NO_ROLES_NAME)
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    embed = discord.Embed(title="🎛️ Server Control Panel", color=discord.Color.dark_theme())
    embed.add_field(name="No-Roles Role", value=nr_role.mention if nr_role else "Will be auto-created", inline=True)
    embed.add_field(name="Log Channel", value=f"<#{gdata['log_channel']}>" if gdata.get("log_channel") else "Not set", inline=True)
    embed.add_field(name="BL Log Channel", value=f"<#{gdata['bl_log_channel']}>" if gdata.get("bl_log_channel") else "Not set", inline=True)
    embed.add_field(name="Ban / Kick", value="Disabled (0 permissions)", inline=False)
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="vip")
@require_tier(["Owner"])
async def cmd_vip(ctx: commands.Context, *, title: str = "VIP Owner"):
    data = load_data()
    gdata = ensure_guild(data, ctx.guild.id)
    gdata["vip_users"][str(ctx.author.id)] = {"title": title}
    save_data(data)
    await ctx.reply(embed=discord.Embed(title="💎 VIP Updated", description=f"Identity set to: **{title}**", color=discord.Color.gold()), mention_author=False)


@bot.command(name="help")
async def cmd_help(ctx: commands.Context):
    embed = discord.Embed(title="Commands List", description=f"Prefix: `{PREFIX}`", color=discord.Color.blurple())
    embed.add_field(
        name="Owner Management",
        value="`kaddowner` `kremoveowner` `kclearowners` `kownerlist`",
        inline=False,
    )
    embed.add_field(
        name="Moderator / Admin",
        value="`kaddmod` `kremovemod` `kclearmods` `kmodlist`\n`kaddadmin` `kremoveadmin` `kclearadmins` `kadminlist`",
        inline=False,
    )
    embed.add_field(
        name="No-Roles System",
        value="`kaddnoroles` `kremovenoroles` `kcheck` `knrlist` `kclearnoroles` `ksetlogchannel`",
        inline=False,
    )
    embed.add_field(
        name="Blacklist / Media / Whitelist",
        value="`kaddblacklist` `kremoveblacklist` `kclearblacklist` `kblcheck` `kbllist` `ksetbllogchannel`\n`kaddreaction` `kaddclearchat`\n`kaddwhitelistrole` `kremovewhitelistrole` `kwhitelistroles`",
        inline=False,
    )
    embed.add_field(
        name="Presets & Utility",
        value="`kaddreason` `kremovereason` `kreasons`\n`kstats` `kpanel` `khelp` `kvip`",
        inline=False,
    )
    await ctx.reply(embed=embed, mention_author=False)


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable.")
    bot.run(token)
