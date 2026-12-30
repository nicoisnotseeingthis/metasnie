"""The control panel on Discord: one message that updates itself, with buttons only the bot's owner can use."""
import asyncio
import base64
import contextlib
import logging
import os
import re
from datetime import datetime

import aiohttp
import discord
from discord import app_commands, ui
from yarl import URL

from . import config, meta
from .report import duration
from .speed import BLOCKED, LIMITED
from .storage import ROOT, DamagedFile, path_of, read_json, write_json

PLACE = path_of("state", "panel.json")
UPDATE_EVERY = 30       # Discord is strict about changing older messages often
GITHUB_EVERY = 300
RIGHTS = discord.Permissions(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
GREEN, ORANGE, RED, GREY = 0x3BA55D, 0xFAA61A, 0xED4245, 0x747F8D
SPEEDS = (500, 400, 300, 200, 100)
NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")
GRAY, BLUE = discord.ButtonStyle.secondary, discord.ButtonStyle.primary
GOOD, BAD = discord.ButtonStyle.success, discord.ButtonStyle.danger


logging.getLogger("discord").setLevel(logging.ERROR)
if os.environ.get("DISCORD_URL"):       # for the tests
    discord.http.Route.BASE = os.environ["DISCORD_URL"]
    discord.gateway.DiscordWebSocket.DEFAULT_GATEWAY = URL(os.environ["DISCORD_URL"].replace("http", "ws", 1) + "/ws/")


def link(bot):
    return f"https://discord.com/oauth2/authorize?client_id={bot}&permissions={RIGHTS.value}&scope=bot+applications.commands"


async def invite(token):
    """The link that puts the bot into a server. Raises ValueError when Discord doesn't know the token."""
    first = token.split(".")[0]
    bot = base64.urlsafe_b64decode(first + "=" * (-len(first) % 4)).decode()    # a token begins with the bot's id
    with contextlib.suppress(aiohttp.ClientError, asyncio.TimeoutError):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=True) as s, \
                s.get(discord.http.Route.BASE + "/applications/@me", headers={"Authorization": f"Bot {token}"}) as r:
            if r.status == 401:
                raise ValueError
            if r.status == 200:
                bot = (await r.json())["id"]
    if not bot.isdigit():
        raise ValueError
    return link(bot)


def ago(when):
    return f"<t:{int(when)}:R>"


def ms(seconds):
    return f"{seconds * 1000:,.0f}ms" if seconds is not None else "?"


def names_in(text):
    """Names separated by spaces, commas or new lines, with or without @."""
    words = [w.lstrip("@") for w in re.split(r"[\s,;]+", text) if w.strip("@")]
    bad = [w for w in words if not NAME.fullmatch(w)]
    if bad or not words:
        raise Problem(f"That doesn't look like a name: `{bad[0][:40]}`" if bad else "There was no name in that.")
    return list(dict.fromkeys(words))


def some(names, most=15):
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(f"`{n}`" for n in names[:most]) + more


class Problem(Exception):
    """Something to tell the person who clicked."""


class View(ui.View):
    def __init__(self, panel, timeout=840):
        super().__init__(timeout=timeout)
        self.panel = panel

    async def interaction_check(self, i):
        return await self.panel.allowed(i)

    async def on_error(self, i, error, item):
        await self.panel.trouble(i, error)

    def button(self, label, action, style=GRAY, emoji=None, row=None, custom_id=None, disabled=False):
        button = ui.Button(label=label, style=style, emoji=emoji, row=row, custom_id=custom_id, disabled=disabled)
        button.callback = action
        self.add_item(button)

    def choice(self, hint, options, action, row=None):
        select = ui.Select(placeholder=hint, options=options, row=row)

        async def chosen(i):
            await action(i, select.values[0])
        select.callback = chosen
        self.add_item(select)


class Ask(ui.Modal):
    """A small form. Each field is a label, an example and more options for the text box."""

    def __init__(self, panel, title, fields, then):
        super().__init__(title=title, timeout=840)
        self.panel, self.then = panel, then
        self.boxes = [ui.TextInput(label=label, placeholder=hint, **{"max_length": 300, **more}) for label, hint, more in fields]
        for box in self.boxes:
            self.add_item(box)

    async def interaction_check(self, i):
        return await self.panel.allowed(i)

    async def on_error(self, i, error):
        await self.panel.trouble(i, error)

    async def on_submit(self, i):
        await self.then(i, *(box.value.strip() for box in self.boxes))


class Bot(discord.Client):
    def __init__(self, panel):
        super().__init__(intents=discord.Intents(guilds=True), allowed_mentions=discord.AllowedMentions.none(),
                         max_messages=None, chunk_guilds_at_startup=False)
        self.panel = panel
        self.tree = app_commands.CommandTree(self)
        self.tree.error(panel.trouble)

    async def setup_hook(self):
        await self.panel.ready(self)

    async def on_guild_join(self, _):
        self.panel.refresh()


class Panel:
    def __init__(self, token, engine, shared, log, claims=(), lines=()):
        self.token, self.engine, self.shared, self.log = token, engine, shared, log
        self.claims, self.lines = claims, lines
        self.bot, self.owners = None, set()
        self._github, self._shown, self._told = "", None, None
        self._changed = asyncio.Event()
        try:
            self.place = read_json(PLACE, {})
        except DamagedFile:
            self.place = {}

    # ---- running

    async def run(self):
        """Whatever goes wrong on Discord, the search for names goes on. Ends only when the token doesn't work."""
        watch = asyncio.ensure_future(self._watch_github())
        self._pause = 5
        try:
            while True:
                self.bot = Bot(self)
                try:
                    await self.bot.start(self.token)
                except discord.LoginFailure:
                    if self.engine.paused:
                        self.pause(False)       # nobody could end it now
                    return self.log("the Discord bot token doesn't work, so there is no panel. Set it again with --panel", "err")
                except Exception as e:
                    self.log(f"the panel lost Discord, trying again in {self._pause}s: {type(e).__name__}: {e}", "warn")
                finally:
                    with contextlib.suppress(Exception):
                        await self.bot.close()
                await asyncio.sleep(self._pause)
                self._pause = min(300, self._pause * 2)
        finally:
            watch.cancel()

    async def ready(self, bot):
        app = bot.application
        self.owners = {m.id for m in app.team.members} if app.team else {app.owner.id}
        bot.add_view(self.main_view())

        self._command_in = ""       # not known yet
        self._updates = bot.loop.create_task(self._keep_fresh(bot))
        self._pause = 5
        self.log("the Discord panel is ready")

    async def _place_command(self, bot):
        """Only the server with the panel's channel gets /panel. While the bot isn't in there, /panel says so everywhere."""
        channel = bot.get_channel(self.home) if self.home else None
        server = getattr(channel, "guild", None)
        if self._command_in == (server and server.id):
            return

        async def panel(i: discord.Interaction):
            if await self.allowed(i):
                await self.open_here(i)
        bot.tree.clear_commands(guild=None)
        bot.tree.add_command(app_commands.Command(name="panel", description="Show the control panel", callback=panel),
                             guild=server, override=True)
        try:
            await bot.tree.sync()
            if server:
                await bot.tree.sync(guild=server)
            self._command_in = server and server.id
        except (discord.HTTPException, OSError, asyncio.TimeoutError) as e:
            self._tell(f"could not set up /panel: {e}")

    async def _keep_fresh(self, bot):
        await bot.wait_until_ready()
        self._changed.set()
        while not bot.is_closed():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._changed.wait(), UPDATE_EVERY)
            self._changed.clear()
            await self._place_command(bot)
            if self.home and self.place.get("channel") != self.home:
                try:
                    await self._post(self.home)
                except (discord.HTTPException, OSError, asyncio.TimeoutError) as e:
                    self._tell(f"can't write in the panel's channel yet, is the bot in there? ({e})")
                continue
            if "message" not in self.place:
                continue
            embed = self.main_embed()
            if embed.to_dict() == self._shown:
                continue
            try:
                message = bot.get_partial_messageable(self.place["channel"]).get_partial_message(self.place["message"])
                await message.edit(embed=embed, view=self.main_view())
                self._shown = embed.to_dict()
            except discord.NotFound:
                self._remember(channel=None, message=None)
            except (discord.HTTPException, OSError, asyncio.TimeoutError) as e:
                self._tell(f"could not update the panel: {e}")

    def _tell(self, text):
        if text != self._told:
            self._told = text
            self.log(text, "warn")

    @property
    def home(self):
        return int(self.engine.cfg["panel_channel"] or 0)

    async def _post(self, channel):
        old = self.place
        message = await self.bot.get_partial_messageable(channel).send(embed=self.main_embed(), view=self.main_view())
        self._remember(channel=channel, message=message.id)
        await self._drop(old)

    async def _drop(self, old):
        if "message" in old:
            with contextlib.suppress(discord.HTTPException):
                await self.bot.get_partial_messageable(old["channel"]).get_partial_message(old["message"]).delete()

    async def _watch_github(self):
        while True:
            try:
                started = await self.shared.github_runs()
                self._github = f"running, started {ago(datetime.fromisoformat(started.replace('Z', '+00:00')).timestamp())}" \
                    if started else "not running right now, it starts by itself"
            except Exception:
                self._github = ""
            await asyncio.sleep(GITHUB_EVERY)

    def refresh(self):
        self._changed.set()

    def _remember(self, **what):
        self.place = {k: v for k, v in {**self.place, **what}.items() if v}
        self._shown = None
        write_json(PLACE, self.place)

    async def allowed(self, i):
        if i.user.id not in self.owners:
            text = "Only the owner of this bot can use the panel."
        elif not self.home or i.channel_id == self.home:
            return True
        elif self.bot.get_channel(self.home):
            text = f"The panel only works in <#{self.home}>."
        else:
            text = f"I'm not in the server with the panel's channel yet. Add me there with this link:\n{link(self.bot.application_id)}"
        await i.response.send_message(text, ephemeral=True)
        return False

    async def trouble(self, i, error):
        error = getattr(error, "original", error)
        if not isinstance(error, Problem):
            self.log(f"panel: {type(error).__name__}: {error}", "err")
        await self.say(i, str(error) if isinstance(error, Problem) else f"That didn't work: {type(error).__name__}")

    async def say(self, i, text="", **more):
        """Only the person who clicked sees it."""
        if i.response.is_done():
            await i.followup.send(text, ephemeral=True, **more)
        else:
            await i.response.send_message(text, ephemeral=True, **more)

    async def open_here(self, i):
        if i.guild_id and not (i.app_permissions.view_channel and i.app_permissions.send_messages):
            raise Problem("I can't write in this channel. Give the bot access to it first: Edit Channel, Permissions, add the bot.")
        old, embed = self.place, self.main_embed()
        await i.response.send_message(embed=embed, view=self.main_view())
        message = await i.original_response()
        self._remember(channel=i.channel_id, message=message.id)
        await self._drop(old)

    # ---- the message everybody in the channel sees

    def main_embed(self):
        s = self.engine.snapshot()
        color, state = (GREY, "\u23f8\ufe0f Paused") if s["paused"] else \
            (RED, "\U0001f534 Meta is blocking the checks, waiting for a bit") if s["mode"] == BLOCKED else \
            (ORANGE, "\U0001f7e0 Running a bit slower right now") if s["mode"] == LIMITED else \
            (GREEN, "\U0001f7e2 Running at full speed") if s["running"] else (RED, "\U0001f534 Stopped")
        embed = discord.Embed(title="Sniper panel", description=f"**{state}**", color=color)
        speed = f"**{s['per_second']:.0f}** checks/s"
        if s["p50"]:
            speed += f"\nanswers in {s['p50']:.0f}ms"
        embed.add_field(name="Speed", value=f"{speed}\n{s['too_many']:,} rate limits")
        turns = [f"**{s['names']:,}** names"]
        turns += [f"{s[n]:,} {what} every {duration(s[f'{n}_seconds'])}" for n, what in (("hot", "active"), ("first", "priority")) if s[n]]
        embed.add_field(name="Names", value="\n".join([*turns, f"all others every {duration(s['pass_seconds'])}"]))
        fast = [c["claim"] for c in self.claims if c.get("claim")]
        claims = f"**{len(self.claims)}** on the VPS"
        if fast:
            claims += f"\nfastest {ms(min(fast))}\nusually {ms(sorted(fast)[len(fast) // 2])}"
        embed.add_field(name="Claims", value=claims)
        embed.add_field(name="Snipers", value="\n".join(self.sniper_line(a) for a in s["accounts"])[:1000] or "none yet", inline=False)
        if self.claims:
            embed.add_field(name="Last claims", value="\n".join(self.claim_line(c) for c in list(self.claims)[-5:][::-1])[:1024], inline=False)
        github = f"\U0001f310 GitHub's copy: {self._github or 'no news'}"
        if not self.shared.linked:
            github += "\n\u26a0\ufe0f Not linked yet, so changes you make here only count on the VPS"
        elif self.shared.waiting:
            github += "\n\u23f3 Your last change is on its way to GitHub"
        embed.add_field(name="\u200b", value=github, inline=False)
        embed.set_footer(text="Updates by itself. Only you can use the buttons.")
        return embed

    def main_view(self):
        view = View(self, timeout=None)
        paused = self.engine.paused
        view.button("Go on" if paused else "Pause", self.flip_pause, GOOD if paused else GRAY,
                    "\u25b6\ufe0f" if paused else "\u23f8\ufe0f", 0, "sniper:pause")
        view.button("Snipers", self.open_snipers, BLUE, "\U0001f3af", 0, "sniper:snipers")
        view.button("Names", self.open_names, BLUE, "\U0001f4dd", 0, "sniper:names")
        view.button("Claims", self.open_claims, GRAY, "\U0001f3c6", 0, "sniper:claims")
        view.button("Settings", self.open_settings, GRAY, "\u2699\ufe0f", 1, "sniper:settings")
        view.button("Log", self.open_log, GRAY, "\U0001f4dc", 1, "sniper:log")
        view.button("GitHub", self.open_github, GRAY, "\U0001f517", 1, "sniper:github")
        return view

    @staticmethod
    def sniper_line(a):
        icon = "\U0001f512" if a["status"].startswith("locked") else "\U0001f7e2" if a["status"].startswith("ready") else "\U0001f534"
        extra = "" if a["status"] in ("ready", "locked") else f" \u00b7 {a['status']}"
        return f"{icon} **{a['nick']}** \u00b7 `{a['name'] or '?'}`{extra}"

    @staticmethod
    def claim_line(c):
        return f"`{c['name']}` \u00b7 {c['nick']} \u00b7 **{ms(c.get('claim'))}** \u00b7 {ago(c['at'])}"

    def pause(self, on):
        self.engine.pause(on)
        self.shared.setting("paused", on)
        self.log("paused from the panel" if on else "going on, from the panel")

    async def flip_pause(self, i):
        self.pause(not self.engine.paused)
        embed = self.main_embed()
        await i.response.edit_message(embed=embed, view=self.main_view())

    # ---- snipers

    def account(self, key):
        found = next((a for a in self.engine.claimer.accounts if a.id == key), None)
        if not found:
            raise Problem("That sniper isn't there any more.")
        return found

    def locked(self, acc):
        return bool(self.engine.book.locked & {acc.nick.lower(), (acc.name or "").lower()})

    async def open_snipers(self, i):
        await self.say(i, embed=self.snipers_embed(), view=self.snipers_view())

    def snipers_embed(self):
        rows = [f"{self.sniper_line(a)}\n\u2003{a['email'] or 'no email saved'}" for a in self.engine.snapshot()["accounts"]]
        return discord.Embed(title="Snipers", description="\n".join(rows)[:4000] or "none yet", color=GREEN)

    def snipers_view(self, picked=None):
        view = View(self)
        options = [discord.SelectOption(label=a.nick[:100], value=a.id, description=(a.name or "?")[:100], default=a.id == picked)
                   for a in self.engine.claimer.accounts[:25]]
        if options:
            view.choice("Pick a sniper", options, self.show_sniper, 0)
        if picked:
            acc = self.account(picked)
            locked = self.locked(acc)

            def on(action):
                async def run(i):
                    await action(i, self.account(picked))
                return run
            view.button("Unlock" if locked else "Lock", on(self.flip_lock), GOOD if locked else BLUE,
                        "\U0001f513" if locked else "\U0001f512", 1)
            view.button("Change name", on(self.ask_new_name), GRAY, "\u270f\ufe0f", 1, disabled=locked)
            view.button("New login", on(self.ask_new_login), GRAY, "\U0001f511", 1)
            view.button("Remove", on(self.ask_remove), BAD, "\U0001f5d1\ufe0f", 1)
        view.button("Add a sniper", self.ask_sniper, GOOD, "\u2795", 2)
        return view

    def sniper_embed(self, acc):
        login = {True: "works", False: "expired, it needs a new one"}.get(acc.login_ok, "being checked")
        embed = discord.Embed(title=acc.nick, color=RED if acc.login_ok is False else GREEN,
                              description=f"**{acc.name or '?'}**" + (f"  [profile]({meta.profile_url(acc.name)})" if acc.name else ""))
        embed.add_field(name="Status", value=self.engine.claimer.status(acc))
        embed.add_field(name="Login", value=login)
        embed.add_field(name="Email", value=acc.email or "none saved")
        last = next((c for c in reversed(self.claims) if c["nick"] == acc.nick), None)
        if last:
            embed.add_field(name="Last claim on the VPS", value=self.claim_line(last), inline=False)
        embed.add_field(name="What the lock does", inline=False,
                        value="A locked sniper keeps its name. An unlocked one can give it up for a new name from your list.")
        return embed

    async def show_sniper(self, i, key):
        await i.response.edit_message(embed=self.sniper_embed(self.account(key)), view=self.snipers_view(key))

    def file(self, key):
        return os.path.relpath(config.list_path(self.engine.cfg, key), ROOT).replace(os.sep, "/")

    def update_lists(self):
        self.engine.book.reload()
        self._changed.set()

    async def flip_lock(self, i, acc):
        file = self.file("locked_list")
        if self.locked(acc):
            self.shared.names(file, remove=[acc.nick, *([acc.name] if acc.name else [])])
        else:
            self.shared.names(file, add=[acc.nick])
        self.update_lists()
        self.log(f"{acc.label}: {'locked' if self.locked(acc) else 'unlocked'} from the panel")
        await self.show_sniper(i, acc.id)
        if not self.shared.linked:
            await self.say(i, "Done on the VPS. GitHub's copy doesn't know about this until you link it, see the **GitHub** button.")

    async def ask_new_name(self, i, acc):
        async def go(i, name):
            name, = names_in(name)[:1]
            await i.response.defer(ephemeral=True, thinking=True)
            await self.say(i, await self.engine.claim_now(name, only=self.account(acc.id)))
            self._changed.set()
        await i.response.send_modal(Ask(self, f"New name for {acc.nick}"[:45], [
            ("Name", f"replaces {acc.name or 'the one it has'}"[:100], {"max_length": 40})], go))

    async def ask_new_login(self, i, acc):
        async def go(i, fs):
            await i.response.defer(ephemeral=True, thinking=True)
            claimer, old = self.engine.claimer, self.account(acc.id).fs
            claimer.store.update(acc.id, fs=fs)
            await claimer.reload()
            works = self.account(acc.id).login_ok
            if works is False:
                claimer.store.update(acc.id, fs=old)
                await claimer.reload()
                raise Problem("Meta doesn't accept that token, so I kept the old one.")
            self._changed.set()
            await self.say(i, f"{acc.nick} is logged in on the VPS. For GitHub's copy, change it in the secret CREDS_JSON too.")
        await i.response.send_modal(Ask(self, f"New login for {acc.nick}"[:45], [
            ("fs token", "it goes through Discord to your VPS", {"max_length": 1000})], go))

    async def ask_remove(self, i, acc):
        async def go(i):
            self.engine.claimer.store.remove(acc.id)
            await self.engine.claimer.reload()
            self._changed.set()
            await i.response.edit_message(content=f"{acc.nick} is removed from the VPS. GitHub's copy still uses it until you "
                                                  "take it out of the secret CREDS_JSON.", view=None)
        view = View(self)
        view.button(f"Yes, remove {acc.nick}"[:80], go, BAD)
        await self.say(i, f"Remove **{acc.nick}** (`{acc.name}`) from the tool? The Meta account itself stays as it is.", view=view)

    async def ask_sniper(self, i):
        async def go(i, nick, email, profile, fs):
            if not profile.isdigit():
                raise Problem("The profile ID is a long number.")
            claimer = self.engine.claimer
            if any(r["PROFILE_ID"] == profile for r in claimer.store.load()):
                raise Problem("That one is already there. Pick it in the list and press **New login** instead.")
            await i.response.defer(ephemeral=True, thinking=True)
            claimer.store.add(profile, fs)
            claimer.store.update(profile, label=nick, email=email or None)
            await claimer.reload()
            if self.account(profile).login_ok is False:
                claimer.store.remove(profile)
                await claimer.reload()
                raise Problem("Meta doesn't accept that token, so I didn't add it.")
            self._changed.set()
            await self.say(i, f"{nick} is added on the VPS. For GitHub's copy, add it to the secret CREDS_JSON too.")
        await i.response.send_modal(Ask(self, "Add a sniper", [
            ("What to call it", f"sniper {len(self.engine.claimer.accounts) + 1}", {"max_length": 40}),
            ("Email", "only shown on Discord", {"required": False}), ("Profile ID", "PROFILE_ID, a long number", {"max_length": 40}),
            ("fs token", "it goes through Discord to your VPS", {"max_length": 1000})], go))

    # ---- names

    async def open_names(self, i):
        book = self.engine.book
        embed = discord.Embed(title="Names", color=GREEN, description=f"**{len(book):,}** names, **{len(book.priority):,}** with priority")
        moving = [book.entries[k].name for k in book.hot_keys()]
        if moving:
            embed.add_field(name="Active, checked 4 times a second", value=some(moving, 25)[:1024], inline=False)
        if book.dead:
            embed.add_field(name="Waiting for Meta to release them", inline=False,
                            value=some([book.entries[k].name for k in book.dead if k in book.entries], 25)[:1024] or "none")
        view = View(self)
        view.button("Add", self.ask_add, GOOD, "\u2795", 0)
        view.button("Add with priority", self.ask_add_first, GOOD, "\u2b50", 0)
        view.button("Remove", self.ask_drop, BAD, "\U0001f5d1\ufe0f", 0)
        view.button("Look one up", self.ask_look, BLUE, "\U0001f50e", 1)
        view.button("Claim one now", self.ask_claim, BLUE, "\u26a1", 1)
        await self.say(i, embed=embed, view=view)

    async def ask_names(self, i, title, then):
        async def go(i, text):
            await then(i, names_in(text))
        await i.response.send_modal(Ask(self, title, [
            ("Names", "one or more, with spaces, commas or new lines between them",
             {"style": discord.TextStyle.paragraph, "max_length": 4000})], go))

    async def ask_add(self, i):
        await self.ask_names(i, "Add names", self.add)

    async def ask_add_first(self, i):
        await self.ask_names(i, "Add names with priority", lambda i, names: self.add(i, names, True))

    async def add(self, i, names, first=False):
        book = self.engine.book
        new = [n for n in names if n.lower() not in book.entries]
        if new:
            self.shared.names(self.file("selected_list"), add=new)
        if first:
            self.shared.names(self.file("priority_list"), add=names)
        self.update_lists()
        text = f"Added {some(new)}." if new else "Already on your list."
        await self.say(i, text + (f" With priority: {some(names)}." if first else "") + self.where())

    async def ask_drop(self, i):
        await self.ask_names(i, "Remove names", self.drop)

    async def drop(self, i, names):
        book = self.engine.book
        there = [n for n in names if n.lower() in book.entries]
        if not there:
            raise Problem("None of these are on your list.")
        for key in ("selected_list", "priority_list"):
            self.shared.names(self.file(key), remove=there)
        self.update_lists()
        await self.say(i, f"Removed {some(there)}." + self.where())

    def where(self):
        return " GitHub gets it in a moment." if self.shared.linked else " That's only on the VPS until you link GitHub."

    async def ask_look(self, i):
        async def go(i, name):
            name, = names_in(name)[:1]
            await i.response.defer(ephemeral=True, thinking=True)
            spelling, verdict, doing = await self.engine.explain(name)
            await self.say(i, f"**{spelling}**: {verdict}\n{doing}")
        await i.response.send_modal(Ask(self, "Look up a name", [("Name", "for example sleek", {"max_length": 40})], go))

    async def ask_claim(self, i):
        async def go(i, name):
            name, = names_in(name)[:1]
            await i.response.defer(ephemeral=True, thinking=True)
            await self.say(i, await self.engine.claim_now(name))
            self._changed.set()
        await i.response.send_modal(Ask(self, "Claim a name now", [
            ("Name", "an unlocked sniper gives up its name for this", {"max_length": 40})], go))

    # ---- the rest

    async def open_claims(self, i):
        rows = [self.claim_line(c) + (f" \u00b7 gave up `{c['gave_up']}`" if c.get("gave_up") else "") for c in list(self.claims)[-20:][::-1]]
        embed = discord.Embed(title="Claims on the VPS", color=GREEN, description="\n".join(rows)[:4000] or "none yet, since the panel is there")
        embed.set_footer(text="What GitHub's copy claims comes in as a message from your webhook.")
        await self.say(i, embed=embed)

    async def open_log(self, i):
        rows, size = [], 0
        for line in reversed(self.lines):
            size += len(line) + 1
            if size > 1850:
                break
            rows.append(line.replace("```", "'''"))
        await self.say(i, "```\n" + ("\n".join(reversed(rows)) or "nothing yet") + "\n```")

    def settings(self):
        cfg = self.engine.cfg
        view = View(self)
        view.button("Turn claiming off" if cfg["snipe_mode"] else "Turn claiming on", self.flip_claiming,
                    BAD if cfg["snipe_mode"] else GOOD, row=0)
        view.choice("Most checks a second", [discord.SelectOption(label=f"{n} checks a second", value=str(n), default=n == cfg["max_per_second"])
                                             for n in SPEEDS], self.pick_speed, 1)
        embed = discord.Embed(title="Settings", color=GREEN, description=(
            f"Claiming is **{'on' if cfg['snipe_mode'] else 'off'}**\nAt most **{cfg['max_per_second']}** checks a second\n\n"
            f"Going slower helps if Meta starts to limit you.\nThis counts for the VPS{' and GitHub' if self.shared.linked else ' only'}."))
        return {"embed": embed, "view": view}

    async def open_settings(self, i):
        await self.say(i, **self.settings())

    async def flip_claiming(self, i):
        on = not self.engine.cfg["snipe_mode"]
        self.engine.cfg["snipe_mode"] = on
        self.shared.setting("snipe_mode", on)
        self.log(f"claiming turned {'on' if on else 'off'} from the panel")
        await i.response.edit_message(**self.settings())

    async def pick_speed(self, i, value):
        self.engine.set_speed(int(value))
        self.shared.setting("max_per_second", int(value))
        await i.response.edit_message(**self.settings())

    async def open_github(self, i):
        if self.shared.linked:
            return await self.say(i, "GitHub is linked. What you change here goes to GitHub too, and its copy starts again with it.")
        await i.response.defer(ephemeral=True, thinking=True)
        repo, key = await self.shared.repo(), await self.shared.make_key()
        embed = discord.Embed(title="Link GitHub", color=ORANGE, description=(
            "Then your changes here count for GitHub's copy too.\n\n"
            f"**1.** Open [this page](https://github.com/{repo}/settings/keys/new)\n"
            "**2.** Title: `sniper panel`\n"
            f"**3.** Key: copy all of this\n```\n{key}\n```\n"
            "**4.** Tick **Allow write access**, then click **Add key**\n"
            "**5.** Come back and press **Done**"))
        view = View(self)
        view.button("Done", self.finish_link, GOOD)
        await self.say(i, embed=embed, view=view)

    async def finish_link(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await self.shared.link()
        except (OSError, RuntimeError) as e:
            self.log(f"could not link GitHub: {e}", "warn")
            raise Problem("GitHub doesn't let me in yet. Check that the whole key is there and **Allow write access** is ticked, "
                          "then press **Done** again.") from None
        self._changed.set()
        await self.say(i, "Linked! From now on your changes go to GitHub too.")

