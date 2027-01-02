"""The control panel on Discord: one message that updates itself, with buttons only the bot's owner can use."""
import asyncio
import base64
import contextlib
import io
import logging
import os
import re
import time
from datetime import datetime

import aiohttp
import discord
from discord import app_commands, ui
from yarl import URL

from . import config, meta, repo
from .report import duration
from .speed import BLOCKED, LIMITED
from .storage import ROOT, DamagedFile, path_of, read_json, read_names, token_in, write_json

PLACE = path_of("state", "panel.json")
LIVE_EVERY = 5
LIVE_FOR = 55 * 60      # Discord is strict about changing messages often when they are older than an hour
UPDATE_EVERY = 30
GITHUB_EVERY = 300
RIGHTS = discord.Permissions(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
COLOR, RED = 0x2F6FED, 0xED4245
STAYS = 24 * 3600       # seconds that a button or a form keeps working
SPEEDS = (500, 400, 300, 200, 100)
NEW_TOKEN = ("Most often it's dead because that account was logged out in the browser. Log in again in a private window, copy the "
             "cookie called **fs**, and close the window without logging out.")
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


def columns(names):
    """As many next to each other as fit on a phone."""
    width = max(map(len, names), default=0) + 2
    each = max(1, min(3, 36 // width))
    rows = [names[n:n + each] for n in range(0, len(names), each)]
    return "```\n" + "\n".join("".join(n.ljust(width) for n in row).rstrip() for row in rows) + "\n```"


def card(title, text="", color=COLOR):
    return discord.Embed(title=title, description=text or None, color=color)


def icon_of(status):
    return next((icon for word, icon in (("locked", "\U0001f512"), ("ready", "\U0001f7e2"), ("going", "\u26a1")) if status.startswith(word)),
                "\U0001f534")


def reason(text):
    """What Meta said, without the codes around it."""
    said = re.search(r"\(([^()]*)\)$", text)
    return said[1].split(" | ")[-1] if said else text


class Problem(Exception):
    """Something to tell the person who clicked."""


class View(ui.View):
    def __init__(self, panel, timeout=STAYS):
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

    def choice(self, hint, options, action, row=None, **more):
        select = ui.Select(placeholder=hint, options=options, row=row, **more)

        async def chosen(i):
            await action(i, select.values[0])
        select.callback = chosen
        self.add_item(select)


class Ask(ui.Modal):
    """A small form. Each field is a label, an example and more options for the text box."""

    def __init__(self, panel, title, fields, then, key=None):
        """With a key from Panel.forms it still works when the tool was restarted while somebody was filling it in."""
        super().__init__(title=title, timeout=STAYS, **({"custom_id": f"form:{key}"} if key else {}))
        self.panel, self.then = panel, then
        self.boxes = [ui.TextInput(label=label, placeholder=hint, **{"max_length": 300, **more}, **({"custom_id": f"box:{n}"} if key else {}))
                      for n, (label, hint, more) in enumerate(fields)]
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

    async def on_interaction(self, i):
        if i.type in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            await asyncio.sleep(0.1)
            if not i.extras.get("known") and not i.response.is_done():
                try:
                    await self.panel.from_before(i)
                except Exception as e:
                    await self.panel.trouble(i, e)


class Panel:
    def __init__(self, token, engine, shared, log, claims=(), lines=(), missed=(), restart=None, talk=None):
        self.token, self.engine, self.shared, self.log = token, engine, shared, log
        self.claims, self.lines, self.missed, self.restart, self.talk = claims, lines, missed, restart, talk
        self.bot, self.owners = None, set()
        self._github, self._shown, self._buttons, self._told = "", None, None, None
        self._changed = asyncio.Event()
        self.forms = {"sniper": self.add_sniper, "list": self.add_list, "token": self.add_token}
        try:
            self.place = read_json(PLACE, {})
        except DamagedFile:
            self.place = {}

    # ---- running

    async def run(self):
        """Whatever goes wrong on Discord, the search for names goes on. Ends only when the token doesn't work."""
        watch = asyncio.ensure_future(self._watch_github())
        self._pause = 5
        for key, wish in self.place.get("catching", {}).items():
            if key not in self.engine.catches:
                self.begin_catch(wish["id"], wish["name"])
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
                await asyncio.wait_for(self._changed.wait(), LIVE_EVERY if self.live else UPDATE_EVERY)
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
            embed, view, where = self.main_embed(), self.main_view(), self.place["message"]
            if embed.to_dict() == self._shown:
                continue
            # the buttons and the menu are only sent when they have to be, so nothing closes while somebody is choosing
            buttons = {} if self._shown and view.to_components() == self._buttons else {"view": view}
            try:
                message = bot.get_partial_messageable(self.place["channel"]).get_partial_message(where)
                await asyncio.wait_for(message.edit(embed=embed, **buttons), 20)
                if where == self.place.get("message"):
                    self._shown, self._buttons = embed.to_dict(), view.to_components()
            except discord.NotFound:
                self._remember(channel=None, message=None)
            except (discord.HTTPException, OSError, asyncio.TimeoutError) as e:
                self._tell(f"could not update the panel: {e}")

    @property
    def live(self):
        message = self.place.get("message")
        return bool(message) and time.time() - discord.utils.snowflake_time(message).timestamp() < LIVE_FOR

    def _tell(self, text):
        if text != self._told:
            self._told = text
            self.log(text, "warn")

    @property
    def home(self):
        return int(self.engine.cfg["panel_channel"] or 0)

    async def _post(self, channel):
        old = self.place
        message = await self.bot.get_partial_messageable(channel).send(embed=self.main_embed(True), view=self.main_view())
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

    async def from_before(self, i):
        """A button or a form that was opened before the last restart."""
        if not await self.allowed(i):
            return
        then = self.forms.get((i.data.get("custom_id") or "").removeprefix("form:"))
        if not then:
            raise Problem("I was restarted after you opened that. Please open it again from the panel.")
        boxes = [box for row in i.data.get("components", ()) for box in row.get("components") or [row.get("component") or {}]]
        said = {box.get("custom_id"): box.get("value") or "" for box in boxes}
        await then(i, *(said.get(f"box:{n}", "").strip() for n in range(len(boxes))))

    async def allowed(self, i):
        i.extras["known"] = True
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
        with contextlib.suppress(discord.HTTPException):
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
        old, embed = self.place, self.main_embed(True)
        await i.response.send_message(embed=embed, view=self.main_view())
        message = await i.original_response()
        self._remember(channel=i.channel_id, message=message.id)
        await self._drop(old)

    # ---- the message everybody in the channel sees

    def main_embed(self, live=None):
        s = self.engine.snapshot()
        bad = s["mode"] == BLOCKED or not s["running"]
        state = "\u23f8\ufe0f Paused" if s["paused"] else "\U0001f534 Stopped" if not s["running"] else \
            "\U0001f534 Meta is blocking the checks, waiting for a bit" if s["mode"] == BLOCKED else \
            "\U0001f7e0 Running a bit slower right now" if s["mode"] == LIMITED else "\U0001f7e2 Running at full speed"
        embed = card("\U0001f3af Sniper panel", f"### {state}", RED if bad and not s["paused"] else COLOR)
        embed.add_field(name="\u26a1 Speed", value="\n".join([
            f"**{s['per_second']:.0f}** checks a second", "**{:.0f}ms** per answer\n{:.0f}ms to {:.0f}ms".format(*s["live"]) if s["live"] else "no answers right now",
            f"**{s['too_many']:,}** rate limits"]))
        turns = [f"List: **{config.list_name(self.engine.cfg)}**", f"**{s['names']:,}** names, every **{duration(s['pass_seconds'])}**"]
        turns += [f"**{s[n]:,}** {what}, every **{duration(s[f'{n}_seconds'])}**"
                  for n, what in (("first", "priority"), ("hot", "active")) if s[n]]
        embed.add_field(name="\U0001f4dd Names", value="\n".join(turns))
        claims = self.all_claims()
        fast = sorted(c["claim"] for c in claims if c.get("claim"))
        embed.add_field(name="\U0001f3c6 Claims", value="\n".join([f"**{len(claims)}** so far"] + (
            [f"fastest **{ms(fast[0])}**", f"usually **{ms(fast[len(fast) // 2])}**"] if fast else [])))
        embed.add_field(name="\U0001f464 Snipers", inline=False,
                        value="\n".join(self.sniper_line(a) for a in s["accounts"])[:1000] or "none yet")
        if s["accounts"] and all(self.locked(a) for a in self.engine.claimer.accounts):
            embed.add_field(name="\u26a0\ufe0f All snipers are locked", inline=False,
                            value="So nothing gets claimed by itself. Unlock one, or add another sniper.")
        if self.engine.catches:
            embed.add_field(name="\u26a1 Going for", inline=False,
                            value="\n".join(self.catch_line(j) for j in self.engine.catches.values())[:1024])
        if claims:
            embed.add_field(name="\U0001f551 Last claims", inline=False,
                            value="\n".join(self.claim_line(c) for c in claims[:5])[:1024])
        github = self.both(s)
        if not self.shared.linked:
            github += "\n\u26a0\ufe0f Not linked yet, so changes you make here only count on the VPS"
        elif self.shared.waiting:
            github += "\n\u23f3 Your last change is on its way to GitHub"
        embed.add_field(name="\U0001f517 Both copies", value=github[:1024], inline=False)
        embed.set_footer(text=f"Live, changes every {LIVE_EVERY} seconds" if self.live or live else
                         f"Changes every {UPDATE_EVERY} seconds \u00b7 type /panel to make it live again")
        return embed

    def github_note(self):
        """What GitHub's copy said about itself, unless that was too long ago."""
        return self.talk.heard if self.talk and self.talk.heard and self.talk.silent() < self.talk.LATE / 2 else None

    def both(self, s):
        claimer, cfg, there = self.engine.claimer, self.engine.cfg, self.github_note()
        here = {"mode": s["mode"], "paused": s["paused"], "claiming": cfg["snipe_mode"], "speed": s["per_second"], "list": config.list_name(cfg),
                "ready": len(claimer.ready()), "snipers": len(claimer.accounts)}

        def line(who, n):
            wrong = "paused" if n["paused"] else "Meta is blocking its checks" if n["mode"] == BLOCKED else "claiming is off" if not n["claiming"] \
                else "no sniper can claim" if not n["ready"] else ""
            return (f"{chr(0x1F7E0) if wrong else chr(0x1F7E2)} **{who}** \u00b7 {wrong or 'all good'}\n{n['speed']:.0f} checks a second \u00b7 "
                    f"list {n['list']} \u00b7 {n['ready']} of {n['snipers']} snipers can claim")
        rows = [line("VPS", here)]
        try:
            rows.append(line("GitHub", there) + f" \u00b7 heard {ago(there['at'])}" if there else
                        f"\u26aa **GitHub** \u00b7 {self._github or 'not heard from yet'}")
            if there and there["list"] != here["list"]:
                rows.append("\u23f3 They use different lists right now. GitHub needs about a minute after a switch.")
            if there and there["snipers"] != here["snipers"]:
                rows.append("\u26a0\ufe0f They don't have the same snipers. Pick **GitHub** in the menu to send yours there.")
        except (KeyError, TypeError, ValueError):       # a note from another version of the tool
            rows[1:] = ["\u26aa **GitHub** \u00b7 running"]
        return "\n".join(rows)

    def all_claims(self):
        """The ones of both copies, the newest first."""
        there = self.talk.heard.get("claims") if self.talk and self.talk.heard else None
        rows = [{**c, "where": "VPS"} for c in self.claims]
        rows += [{**c, "where": "GitHub"} for c in there or () if isinstance(c, dict) and {"at", "name", "nick"} <= set(c)]
        return sorted(rows, key=lambda c: -c["at"])

    def main_view(self):
        view, paused = View(self, timeout=None), self.engine.paused
        view.button("Change a name", self.ask_change, BLUE, None, 0, "sniper:change")
        view.button("Catch a drop", self.ask_catch, BLUE, None, 0, "sniper:catch")
        view.button("Go on" if paused else "Pause", self.flip_pause, GOOD if paused else GRAY, None, 0, "sniper:pause")
        view.choice("Everything else", [discord.SelectOption(label=label, value=key, description=text, emoji=emoji)
                                        for key, (label, text, emoji, _) in self.pages().items()], self.open_page, 1, custom_id="sniper:more")
        return view

    def pages(self):
        return {"snipers": ("Snipers", "Lock, log in, add or remove them", "\U0001f464", self.open_snipers),
                "names": ("Names", "See your lists, add, remove, look up", "\U0001f4dd", self.open_names),
                "lists": ("Lists", "Switch to another list, make a new one", "\U0001f4da", self.open_lists),
                "claims": ("Claims", "What was claimed and what was missed", "\U0001f3c6", self.open_claims),
                "settings": ("Settings", "Claiming on or off, speed, restart", "\u2699\ufe0f", self.open_settings),
                "log": ("Log", "What it's doing", "\U0001f4dc", self.open_log),
                "github": ("GitHub", "Make your changes count there too", "\U0001f310", self.open_github)}

    async def open_page(self, i, key):
        await self.pages()[key][3](i)
        self._shown = None      # sending the panel again lets the same thing be picked twice in a row
        self.refresh()

    async def flip_page(self, i, make, page=None):
        """A long list, one page after the other. `make` returns the title, the rows, how many fit and how to write them."""
        title, rows, size, write, *extra = make()
        last = max(0, (len(rows) - 1) // size)
        page, fresh = min(max(page or 0, 0), last), page is None
        embed = card(title, write(rows[page * size:(page + 1) * size]) if rows else "Nothing here yet.")
        embed.set_footer(text=f"Page {page + 1} of {last + 1} \u00b7 {len(rows):,} in total")
        view = View(self)

        def to(number):
            async def turn(i):
                await self.flip_page(i, make, number)
            return turn

        async def ask(i):
            async def go(i, number):
                if not number.isdigit():
                    raise Problem("That's not a page number.")
                await self.flip_page(i, make, int(number) - 1)
            await i.response.send_modal(Ask(self, "Go to a page", [("Page", f"1 to {last + 1}", {"max_length": 5})], go))
        if last:
            view.button(None, to(page - 1), BLUE, "\u25c0\ufe0f", disabled=not page)
            view.button(f"{page + 1} / {last + 1}", ask)
            view.button(None, to(page + 1), BLUE, "\u25b6\ufe0f", disabled=page == last)
        for label, action in extra:
            view.button(label, action, row=1)
        if fresh:
            await self.say(i, embed=embed, view=view)
        else:
            await i.response.edit_message(embed=embed, view=view)

    @staticmethod
    def sniper_line(a):
        icon = icon_of(a["status"])
        extra = "" if a["status"] in ("ready", "locked") else f" \u00b7 *{a['status']}*"
        return f"{icon} {a['nick']} \u00b7 **{a['name'] or '?'}**{extra}"

    @staticmethod
    def claim_line(c):
        return f"**{c['name']}** \u00b7 {c['nick']} \u00b7 `{ms(c.get('claim'))}` \u00b7 {c['where']} \u00b7 {ago(c['at'])}"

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
        embed = card("\U0001f464 Snipers", "Pick one below to change it.")
        for a in self.engine.snapshot()["accounts"][:25]:
            icon = icon_of(a["status"])
            since = f"\nhas it since {ago(a['since'])}" if a["since"] else ""
            embed.add_field(name=f"{icon} {a['nick']}"[:256], value=f"**{a['name'] or '?'}**\n{a['status']}\n{a['email'] or 'no email saved'}{since}"[:1024])
        return embed

    def sniper_options(self, picked=None):
        return [discord.SelectOption(label=a.nick[:100], value=a.id, default=a.id == picked, emoji="\U0001f512" if self.locked(a) else None,
                                     description=" \u00b7 ".join(filter(None, (a.name or "?", self.engine.claimer.unable(a))))[:100]) for a in self.engine.claimer.accounts[:25]]

    def snipers_view(self, picked=None):
        view = View(self)
        options = self.sniper_options(picked)
        if options:
            view.choice("Pick a sniper", options, self.show_sniper, 0)
        if picked:
            acc = self.account(picked)
            locked = self.locked(acc)

            def on(action):
                async def run(i):
                    await action(i, self.account(picked))
                return run
            view.button("Change name", on(self.ask_new_name), BLUE, None, 1)
            view.button("Unlock" if locked else "Lock", on(self.flip_lock), GRAY, None, 1)
            view.button("Login and email", on(self.ask_edit), GRAY, None, 1)
            view.button("Remove", on(self.ask_remove), BAD, None, 1)
        else:
            view.button("Add a sniper", self.ask_sniper, GRAY, None, 1)
            view.button("Check all logins", self.check_logins, GRAY, None, 1)
        return view

    def sniper_embed(self, acc):
        login = {True: "\u2705 works", False: "\u274c expired, it needs a new one"}.get(acc.login_ok, "being checked")
        embed = card(f"\U0001f464 {acc.nick}", f"## {acc.name or '?'}" + (f"\n[Open the profile]({meta.profile_url(acc.name)})" if acc.name else ""),
                     RED if acc.login_ok is False else COLOR)
        embed.add_field(name="Status", value=self.engine.claimer.status(acc))
        embed.add_field(name="Login", value=login)
        embed.add_field(name="Email", value=acc.email or "none saved")
        last = next((c for c in self.all_claims() if c["nick"] == acc.nick), None)
        if last:
            embed.add_field(name="Last claim", value=self.claim_line(last), inline=False)
        embed.set_footer(text="Locked: keeps its name. Unlocked: can give it up for a new name from your list.")
        return embed

    async def show_sniper(self, i, key):
        await i.response.edit_message(embed=self.sniper_embed(self.account(key)), view=self.snipers_view(key))

    def file(self, key):
        return os.path.relpath(config.list_path(self.engine.cfg, key), ROOT).replace(os.sep, "/")

    def update_lists(self):
        self.engine.book.reload()
        self._changed.set()

    def set_lock(self, acc, on):
        file = self.file("locked_list")
        if on:
            self.shared.names(file, add=[acc.nick])
        else:
            self.shared.names(file, remove=[acc.nick, *([acc.name] if acc.name else [])])
        self.update_lists()
        self.log(f"{acc.label}: {'locked' if on else 'unlocked'} from the panel")

    async def flip_lock(self, i, acc):
        self.set_lock(acc, not self.locked(acc))
        await self.show_sniper(i, acc.id)
        if not self.shared.linked:
            await self.say(i, "Done on the VPS. GitHub's copy doesn't know about this until you link it, pick **GitHub** in the menu.")

    async def ask_change(self, i):
        await self.ask_who(i, "\u270f\ufe0f Change a name", "Which sniper gets a new name? This works for locked ones too.", self.ask_new_name)

    async def ask_catch(self, i):
        await self.ask_who(i, "Catch a drop", "**1.** Pick who should get the name, and type the name.\n**2.** Drop the name on the other account.\n\n"
                           "It checks the name all the time and claims it the moment it's free. If the name is on one of your own snipers, "
                           "it can move it for you.", self.ask_drop, self.engine.catches.values(), True)

    async def ask_who(self, i, title, text, then, running=(), anyone=False):
        options = self.sniper_options()
        if not options:
            raise Problem("There are no snipers yet. Add one under **Snipers**.")

        async def chosen(i, key):
            await then(i, self.account(key) if key != "any" else None)
        view, embed = View(self), card(title, text)
        if anyone:
            options = [discord.SelectOption(label="Any sniper that isn't locked", value="any", description="the best chance to get it"), *options[:24]]
        view.choice("Pick a sniper", options, chosen)
        running = list(running)[:20]
        if running:
            embed.add_field(name="Going for", value="\n".join(self.catch_line(j) for j in running)[:1024])
        for job in running:
            view.button(f"Stop {job['name']}", self.stopper(job), BAD)
        await self.say(i, embed=embed, view=view)

    def catch_line(self, job):
        nick = next((a.nick for a in self.engine.claimer.accounts if a.id == job["id"]), "any sniper")
        return f"**{job['name']}** \u00b7 {nick} \u00b7 checked {job['looks']:,} times \u00b7 started {ago(job['at'])}"

    def stopper(self, job):
        async def stop(i):
            if not job["end"]:
                self.engine.stop_catch(job["name"].lower())
            await i.response.edit_message(embed=card(f"Stopped going for {job['name']}"), view=None)
        return stop

    def begin_catch(self, key, name, dropped=False):
        job = self.engine.catch(key, name, dropped)
        self._remember(catching={**self.place.get("catching", {}), name.lower(): {"id": key, "name": name}})

        def over(_):
            if job["end"]:      # or it goes on after the restart
                self._remember(catching={k: v for k, v in self.place.get("catching", {}).items() if k != name.lower()})
                self.log(f"{name}: {job['end']}, checked {job['looks']} times, {job['tries']} claims")
        job["task"].add_done_callback(over)
        self.refresh()
        return job

    async def ask_new_name(self, i, acc):
        async def go(i, name):
            await self.rename(i, acc.id, name)
        await i.response.send_modal(Ask(self, f"New name for {acc.nick}"[:45], [
            ("New name", f"replaces {acc.name or 'the one it has'}"[:100], {"max_length": 40})], go))

    async def ask_drop(self, i, acc):
        async def go(i, name):
            names, acc_now = names_in(name), acc and self.account(acc.id)
            key, busy = names[0].lower(), acc and self.engine.claimer.reserved.get(acc.id)
            if len(names) > 1:
                raise Problem("Only one name at a time, please.")
            if acc and key == (acc_now.name or "").lower():
                raise Problem(f"{acc.nick} already has that name.")
            if busy or key in self.engine.catches:
                raise Problem(f"{acc.nick} is already going for **{busy}**. Stop that one first." if busy else "Another sniper is already going for that.")
            holder = self.engine.claimer.holder(key)
            if holder and not acc:
                raise Problem(f"{holder.nick} has that one. Pick the sniper it should go to, then I can move it.")
            why = self.engine.claimer.unable(acc_now) if acc else None
            if why or not acc and not self.engine.claimer.ready():
                raise Problem(f"{acc.nick} can't claim right now: {why}. Pick another sniper, or wait for that." if why else
                              "None of your unlocked snipers can claim right now. Look at **Snipers** to see why.")
            if holder:
                return await self.offer_move(i, holder, acc_now)
            await i.response.defer(ephemeral=True, thinking=True)
            await self.follow(i, self.begin_catch(acc and acc.id, names[0]))
        await i.response.send_modal(Ask(self, f"Catch a drop with {acc.nick if acc else 'any sniper'}"[:45], [
            ("Name", f"replaces {acc.name or 'the one it has'}"[:100] if acc else "for example entry", {"max_length": 40})], go))

    async def offer_move(self, i, giver, taker):
        async def ask(i):
            async def go(i, new):
                a, b = self.account(giver.id), self.account(taker.id)
                names, name, old, was_locked = names_in(new), a.name, b.name, self.locked(b)
                if len(names) > 1 or names[0].lower() == name.lower() or self.engine.claimer.holder(names[0].lower()):
                    raise Problem("That has to be one new name that none of your snipers has.")
                giver_locked = self.locked(a)
                await i.response.defer(ephemeral=True, thinking=True)
                worked, text = await self.engine.move(a, b, names[0])
                self.refresh()
                if a.name == names[0]:
                    self.changed(a, name, giver_locked)
                if worked:
                    self.log(f"{name}: moved from {a.nick} to {b.nick} on the panel")
                    embed, view = self.changed(b, old, was_locked)
                    embed.description += f"\n{a.nick} is now **{a.name}**"
                    return await self.say(i, embed=embed, view=view)
                if a.name == names[0]:      # it's gone from there, so keep going for it
                    return await self.follow(i, self.begin_catch(b.id, name, True))
                await self.say(i, embed=card(f"\u274c {name} is still on {a.nick}"[:256], text[:4000], RED))
            await i.response.send_modal(Ask(self, f"Move {giver.name} to {taker.nick}"[:45], [
                (f"New name for {giver.nick}"[:45], "any free name, because it can't be without one", {"max_length": 40})], go))
        view = View(self)
        view.button("Move it now", ask, BLUE)
        await self.say(i, embed=card(f"{giver.nick} has {giver.name} right now"[:256], (
            f"I can move it to **{taker.nick}**. {giver.nick} gets another name, and {taker.nick} claims it in the same moment. "
            "Somebody else could still be faster, but that's the best chance there is.")), view=view)

    async def follow(self, i, job):
        """Discord lets a private message change for 15 minutes. The sniper itself goes on for as long as it takes."""
        locked = {a.id for a in self.engine.claimer.accounts if self.locked(a)}

        def now():
            acc = next((a for a in self.engine.claimer.accounts if a.id == job["id"]), None)
            wait = self.engine.claimer.unable(acc) if acc else None if job["id"] or self.engine.claimer.ready() else \
                "Meta limits them, so they take a short break"
            hint = f"\n**{acc.nick if acc else 'Your snipers'} can't claim right now: {wait}**" if wait else \
                "\n**It was free, but somebody else was faster.** Still trying, in case it gets free again." if job["missed"] else ""
            says = f"\nClaimed {job['tries']} times, Meta says: {reason(job['says'])}" if job["tries"] else ""
            return card(f"\u26a1 Going for {job['name']}", self.catch_line(job) + says + hint + "\n\nYou can close this, it goes on until it has the name.")
        view, end = View(self), asyncio.get_running_loop().time() + 780
        view.button("Stop", self.stopper(job), BAD)
        message = await i.followup.send(embed=now(), view=view, ephemeral=True, wait=True)
        while not job["task"].done() and asyncio.get_running_loop().time() < end:
            await asyncio.wait([job["task"]], timeout=4)
            if not job["task"].done():
                await message.edit(embed=now())
        if job["won"]:
            embed, view = self.changed(self.account(job["id"]), job["names"].get(job["id"]), job["id"] in locked)
            await message.edit(embed=embed, view=view)
        elif job["end"] and job["end"] != "stopped":
            await message.edit(embed=card(f"Not going for {job['name']} any more", job["end"]), view=None)

    async def rename(self, i, key, name):
        names, acc = names_in(name), self.account(key)
        if len(names) > 1:
            raise Problem("Only one name at a time, please.")
        old, was_locked = acc.name, self.locked(acc)
        await i.response.defer(ephemeral=True, thinking=True)
        worked, text = await self.engine.change_name(acc, names[0])
        self.refresh()
        if not worked:
            text = f"Meta says: {reason(text)}" if "not claimed" in text else text
            return await self.say(i, embed=card(f"\u274c {acc.nick} is still {acc.name or 'the same'}"[:256], text[:4000], RED))
        self.log(f"{acc.nick}: changed from {old or '?'} to {acc.name} on the panel")
        embed, view = self.changed(acc, old, was_locked)
        await self.say(i, embed=embed, view=view)

    def changed(self, acc, old, was_locked):
        if was_locked and old and old.lower() != acc.name.lower():      # the lock belongs to the sniper, not to the old name
            self.shared.names(self.file("locked_list"), add=[acc.nick], remove=[old])
            self.update_lists()
        embed = card(f"\u2705 {acc.nick} is now {acc.name}"[:256], f"~~{old or '?'}~~ \u2192 **{acc.name}**\nthe claim took **{ms(acc.won_in)}**")
        view, key = View(self), acc.id
        if not self.locked(acc):
            embed.set_footer(text="This sniper isn't locked, so it can give the name up for a new one from your list.")

            async def keep(i):
                acc = self.account(key)
                if not self.locked(acc):
                    self.set_lock(acc, True)
                await i.response.edit_message(embed=card(f"\U0001f512 {acc.nick} keeps {acc.name}"[:256], self.where().strip()), view=None)
            view.button("Lock it so it keeps this name", keep, BLUE)
        return embed, view

    async def check_logins(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        claimer = self.engine.claimer
        for acc in list(claimer.accounts):
            await claimer.refresh(acc)
        self.refresh()
        rows = [("\u2705" if a.login_ok else "\u274c") + f" {a.nick} \u00b7 **{a.name or '?'}**" for a in claimer.accounts]
        await self.say(i, embed=card("\U0001f504 Logins", "\n".join(rows)[:4000] or "none yet"))

    async def ask_edit(self, i, acc):
        async def go(i, fs, email):
            await i.response.defer(ephemeral=True, thinking=True)
            claimer, old, fs = self.engine.claimer, self.account(acc.id).fs, token_in(fs)
            claimer.store.update(acc.id, email=email or None, **({"fs": fs} if fs else {}))
            await claimer.reload()
            if fs and self.account(acc.id).login_ok is False:
                says = self.account(acc.id).login_says
                claimer.store.update(acc.id, fs=old)
                await claimer.reload()
                raise Problem(f"Meta doesn't accept that token, so I kept the old one. {NEW_TOKEN}\n-# Meta's answer: {says}")
            self.refresh()
            await self.say(i, f"{acc.nick} is saved on the VPS" + (" and logged in" if fs else "") + "." + await self.share_accounts())
        await i.response.send_modal(Ask(self, f"Login and email of {acc.nick}"[:45], [
            ("New fs token", "leave this empty to keep the login it has", {"max_length": 4000, "required": False}),
            ("Email", "shown in your claim messages", {"required": False, "max_length": 100, "default": acc.email or None})], go))

    async def ask_remove(self, i, acc):
        async def go(i):
            self.engine.claimer.store.remove(acc.id)
            await self.engine.claimer.reload()
            self._changed.set()
            await i.response.edit_message(content=f"{acc.nick} is removed from the VPS.", view=None)
            await self.say(i, (await self.share_accounts()).strip())
        view = View(self)
        view.button(f"Yes, remove {acc.nick}"[:80], go, BAD)
        await self.say(i, f"Remove **{acc.nick}** (`{acc.name}`) from the tool? The Meta account itself stays as it is.", view=view)

    async def add_sniper(self, i, nick, email, profile, fs):
        await i.response.defer(ephemeral=True, thinking=True)
        number = re.search(r"profiles?/(\d+)", profile) or re.search(r"\d{6,}", profile) or re.fullmatch(r"\d+", profile)
        if not number:
            raise Problem("That's not a profile ID. It's the long number in the address when you open "
                          "accountscenter.meta.com \u2192 Profiles \u2192 that profile. You can also paste the whole address.")
        claimer, profile, fs = self.engine.claimer, number[number.lastindex or 0], token_in(fs)
        if any(a.nick.lower() == nick.lower() for a in claimer.accounts):
            raise Problem(f"There is a {nick} already, so call this one something else.")
        if any(r["PROFILE_ID"] == profile for r in claimer.store.load()):
            raise Problem("That one is already there. Pick it in the list and press **Login and email** instead.")
        claimer.store.add(profile, fs)
        claimer.store.update(profile, label=nick, email=email or None)
        await claimer.reload()
        acc = self.account(profile)
        if acc.login_ok is False:
            claimer.store.remove(profile)
            await claimer.reload()
            self.log(f"{nick} not added, Meta didn't accept its token ({acc.login_says})", "warn")
            raise Problem(f"Meta doesn't accept that token, so I didn't add it. {NEW_TOKEN}\n-# Meta's answer: {acc.login_says}")
        self._changed.set()
        text = f"{nick} is added on the VPS" + (f" and logged in as **{acc.name}**." if acc.tokens and acc.name else ".")
        if not acc.tokens:
            text += f" But Meta didn't answer the login yet{f' ({acc.login_says})' if acc.login_says else ''}, so I keep trying."
        elif not acc.name:
            text += f" But I can't find a Horizon profile with the ID {profile}, so please check that number."
        await self.say(i, text + await self.share_accounts())

    async def ask_sniper(self, i):
        await i.response.send_modal(Ask(self, "Add a sniper", [
            ("What to call it", f"sniper {len(self.engine.claimer.accounts) + 1}", {"max_length": 40}),
            ("Email", "only shown on Discord", {"required": False}), ("Profile ID", "the long number, or the address with it", {"max_length": 300}),
            ("fs token", "the value of the cookie called fs", {"max_length": 4000})], self.add_sniper, "sniper"))

    # ---- names

    def name_lists(self):
        book = self.engine.book

        def spelled(keys):
            return sorted((book.entries[k].name for k in keys if k in book.entries), key=str.lower)
        return {"all": ("All names", spelled(book.entries)), "first": ("Priority", spelled(book.priority)),
                "hot": ("Active, checked 4 times a second", spelled(book.hot_keys())),
                "dead": ("Waiting for Meta to release them", spelled(book.dead))}

    async def open_names(self, i):
        lists = self.name_lists()
        embed = card("\U0001f4dd Names", "\n".join(f"**{len(names):,}** \u00b7 {title}" for title, names in lists.values()))
        view = View(self)

        extra = {"all": ("Get it as a file", self.send_list), "first": ("Take priority off", self.ask_demote)}

        async def chosen(i, key):
            await self.flip_page(i, lambda: (f"\U0001f4dd {self.name_lists()[key][0]}", self.name_lists()[key][1], 60, columns,
                                             *([extra[key]] if key in extra else [])))
        view.choice("Show a whole list", [discord.SelectOption(label=title, value=key, description=f"{len(names):,} names")
                                          for key, (title, names) in lists.items()], chosen, 0)
        view.button("Add", self.ask_add, BLUE, None, 1)
        view.button("Remove", self.ask_drop_names, GRAY, None, 1)
        view.button("Look up", self.ask_look, GRAY, None, 1)
        await self.say(i, embed=embed, view=view)

    async def send_list(self, i):
        text = "\n".join(e.name for e in self.engine.book.entries.values())
        await self.say(i, "Your whole list:", file=discord.File(io.BytesIO(text.encode()), "names.txt"))

    async def ask_demote(self, i):
        async def go(i, names):
            there = [n for n in names if n.lower() in self.engine.book.priority]
            if not there:
                raise Problem("None of these have priority.")
            self.shared.names(self.file("priority_list"), remove=there)
            self.update_lists()
            await self.say(i, f"No priority any more, but still on your list: {some(there)}." + self.where())
        await self.ask_names(i, "Take priority off", go)

    async def ask_names(self, i, title, then):
        async def go(i, text):
            await then(i, names_in(text))
        await i.response.send_modal(Ask(self, title, [
            ("Names", "one or more, with spaces, commas or new lines between them",
             {"style": discord.TextStyle.paragraph, "max_length": 4000})], go))

    async def ask_add(self, i):
        await self.ask_names(i, "Add names", self.add)

    async def add(self, i, names):
        book = self.engine.book
        new = [n for n in names if n.lower() not in book.entries]
        if new:
            self.shared.names(self.file("selected_list"), add=new)
        self.update_lists()
        view, plain = View(self), [n for n in names if n.lower() not in book.priority]

        async def first(i):
            self.shared.names(self.file("priority_list"), add=plain)
            self.update_lists()
            await i.response.edit_message(content=f"With priority now: {some(plain)}." + self.where(), view=None)
        if plain:
            view.button("Give them priority" if len(plain) > 1 else "Give it priority", first, BLUE)
        await self.say(i, (f"Added {some(new)} to **{config.list_name(self.engine.cfg)}**." if new else "Already on your list.") + self.where(),
                       view=view)

    async def ask_drop_names(self, i):
        await self.ask_names(i, "Remove names", self.drop)

    async def drop(self, i, names):
        book = self.engine.book
        there = [n for n in names if n.lower() in book.entries]
        if not there:
            raise Problem("None of these are on your list.")
        if len(there) >= len(book.entries):
            raise Problem("That would leave the list empty. Add another name first, or switch to another list.")
        for key in ("selected_list", "priority_list"):
            self.shared.names(self.file(key), remove=there)
        self.update_lists()
        await self.say(i, f"Removed {some(there)}." + self.where())

    # ---- lists

    def lists(self):
        """The name of each list -> its file and how many names are in it. Discord can show 25 of them."""
        found = config.lists(self.engine.cfg)
        return {name: (file, len(read_names(path_of(*file.split("/"))))) for name, file in list(found.items())[:25]}

    def lists_page(self):
        lists, now = self.lists(), self.engine.cfg["selected_list"]
        embed = card("\U0001f4da Lists", "\n".join(
            f"{chr(0x1F7E2) if file == now else chr(0x26AA)} **{name}** \u00b7 {count:,} names" for name, (file, count) in lists.items())
            + "\n\nOnly the green one is used. Each list has its own priority names.")
        view = View(self)
        view.choice("Switch to another list", [
            discord.SelectOption(label=name, value=name, description=f"{count:,} names", default=file == now)
            for name, (file, count) in lists.items()], self.switch_list, 0)
        view.button("New list", self.ask_list, BLUE, None, 1)
        view.button("Delete a list", self.ask_delete, GRAY, None, 1)
        return {"embed": embed, "view": view}

    async def open_lists(self, i):
        await self.say(i, **self.lists_page())

    async def switch_list(self, i, name):
        file, count = self.lists().get(name, ("", 0))
        if not count:
            raise Problem(f"{name} is empty, so there would be nothing to check." if file else "That list isn't there any more.")
        self.engine.use_list(file)
        for key, value in config.choose(file).items():
            self.shared.setting(key, value)
        self.refresh()
        await i.response.edit_message(content=None, **self.lists_page())

    async def add_list(self, i, title, text):
        name, names = re.sub(r"\s+", "-", title), names_in(text)
        taken = {n.lower() for n in (*config.lists(self.engine.cfg), "main", "priority", "locked", "text_content")}
        if not re.fullmatch(r"[\w-]{1,30}", name):
            raise Problem("Only letters, numbers, spaces and - in the name of a list, please.")
        if name.lower() in taken:
            raise Problem(f"There is a list called {name} already. Switch to it to add names.")
        if len(config.lists(self.engine.cfg)) >= 25:
            raise Problem("25 lists is the most that fits in Discord's menu. Delete one first.")
        self.shared.names(f"lists/{name}.txt", add=names)
        self.log(f"new list {name} with {len(names)} names, from the panel")
        view = View(self)

        async def use(i):
            await self.switch_list(i, name)
        view.button("Use it now", use, BLUE)
        await self.say(i, f"Made the list **{name}** with {len(names):,} name{'s' * (len(names) != 1)}." + self.where(), view=view)

    async def ask_list(self, i):
        await i.response.send_modal(Ask(self, "New list", [
            ("What it's called", "for example 3 letters", {"max_length": 30}),
            ("Names", "with spaces, commas or new lines between them. You can add more later.",
             {"style": discord.TextStyle.paragraph, "max_length": 4000})], self.add_list, "list"))

    async def ask_delete(self, i):
        others = {name: file for name, (file, _) in self.lists().items()
                  if file not in (self.engine.cfg["selected_list"], config.DEFAULTS["selected_list"])}
        if not others:
            raise Problem("There's nothing to delete. The main list and the one that is used stay.")

        async def sure(i, name):
            async def go(i):
                file = others[name]
                if file == self.engine.cfg["selected_list"]:
                    raise Problem(f"{name} is used right now. Switch to another list first.")
                self.shared.delete(file)
                self.shared.delete(config.choose(file)["priority_list"])
                self.log(f"list {name} deleted from the panel")
                await i.response.edit_message(content=f"**{name}** is deleted." + self.where(), view=None)
            view = View(self)
            view.button(f"Delete {name}", go, BAD)
            await i.response.edit_message(content=f"Delete **{name}** and all its names?", view=view)
        view = View(self)
        view.choice("Which one?", [discord.SelectOption(label=name, value=name) for name in others], sure)
        await self.say(i, "The main list and the one that is used aren't in here.", view=view)

    def where(self):
        return " GitHub gets it in a moment." if self.shared.linked else " That's only on the VPS until you link GitHub."

    async def ask_look(self, i):
        async def go(i, names):
            if len(names) > 10:
                raise Problem("10 names at a time, please.")
            await i.response.defer(ephemeral=True, thinking=True)
            embed = card("\U0001f50e Look up")
            for name in names:
                spelling, verdict, doing = await self.engine.explain(name)
                embed.add_field(name=spelling, value=f"{verdict}\n{doing}"[:1024], inline=False)
            await self.say(i, embed=embed)
        await self.ask_names(i, "Look up names, 10 at most", go)

    # ---- the rest

    async def open_claims(self, i):
        def claimed():
            return "\U0001f3c6 Claims", [
                self.claim_line(c) + (f" \u00b7 gave up {c['gave_up']}" if c.get("gave_up") else "") for c in self.all_claims()
            ], 15, "\n".join, ("What was missed?", lambda i: self.flip_page(i, missed))

        def missed():
            return "Free but not claimed, since the last start", [
                f"**{m['name']}** \u00b7 {ago(m['at'])}\n{(m['why'] or 'claiming is off')[:150]}" for m in reversed(self.missed)
            ], 12, "\n".join
        await self.flip_page(i, claimed)

    async def open_log(self, i):
        await self.flip_page(i, lambda: ("\U0001f4dc Log, newest first page", [r.replace("```", "\'\'\'")[:190] for r in reversed(self.lines)], 20,
                                         lambda rows: "```\n" + "\n".join(reversed(rows)) + "\n```"))

    def settings(self):
        cfg = self.engine.cfg
        view = View(self)
        view.button("Turn claiming off" if cfg["snipe_mode"] else "Turn claiming on", self.flip_claiming,
                    BAD if cfg["snipe_mode"] else GOOD, row=0)
        view.choice("Most checks a second", [discord.SelectOption(label=f"{n} checks a second", value=str(n), default=n == cfg["max_per_second"])
                                             for n in SPEEDS], self.pick_speed, 1)
        view.button("Update and restart", self.do_restart, GRAY, None, 0)
        embed = card("\u2699\ufe0f Settings", (
            f"Claiming is **{'on' if cfg['snipe_mode'] else 'off'}**\nAt most **{cfg['max_per_second']}** checks a second\n\n"
            f"Going slower helps if Meta starts to limit you.\nThis counts for the VPS{' and GitHub' if self.shared.linked else ' only'}."))
        return {"embed": embed, "view": view}

    async def do_restart(self, i):
        await i.response.edit_message(embed=card("\U0001f504 Restarting the VPS", "It gets the newest update and is back in about half a minute."), view=None)
        self.log("restarting, from the panel")
        self.restart()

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
            return await self.say(i, **self.github_page())
        await i.response.defer(ephemeral=True, thinking=True)
        repo, key = await self.shared.repo(), await self.shared.make_key()
        embed = card("\U0001f310 Link GitHub", (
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
        await self.say(i, "Linked! From now on your changes go to GitHub too.", **self.github_page())

    def github_page(self):
        has = bool(self.engine.cfg["github_token"])
        embed = card("\U0001f310 GitHub", (
            "\u2705 Lists, names, locks, settings and pause go there by themselves\n"
            + ("\u2705 Your snipers go there by themselves too" if has else
               "\u26aa Your snipers don't go there yet. Connect them, then adding or removing one here counts there too")
            + "\n\n" + self.both(self.engine.snapshot())
            + "\n\n**Catch a drop** and **Change a name** always run on the VPS, so the two don't claim with the same sniper at once."))
        view = View(self)
        if has:
            view.button("Send my snipers now", self.send_accounts, BLUE)
            view.button("Restart GitHub", self.restart_github)
        view.button("New token" if has else "Connect my snipers", self.ask_token, GRAY if has else BLUE)
        return {"embed": embed, "view": view}

    async def ask_token(self, i):
        url = "https://github.com/settings/personal-access-tokens/new?name=sniper+panel&expires_in=366&secrets=write&actions=write"
        name = (await self.shared.repo() or "").split("/")[-1]

        async def paste(i):
            await i.response.send_modal(Ask(self, "Token from GitHub", [
                ("Token", "starts with github_pat_", {"max_length": 400})], self.add_token, "token"))
        view = View(self)
        view.button("Paste the token", paste, GOOD)
        embed = card("\U0001f310 Connect your snipers to GitHub", (
            f"**1.** Open [this page]({url})\n"
            f"**2.** Under **Repository access** pick **Only select repositories** and choose `{name}`\n"
            "**3.** Under **Permissions** there should be **Secrets** and **Actions**, both on **Read and write**. Add them if they're missing\n"
            "**4.** Click **Generate token** and copy it\n**5.** Come back and press **Paste the token**\n\n"
            "This replaces the accounts on GitHub with the ones on the VPS: "
            + ", ".join(a.nick for a in self.engine.claimer.accounts) + "\n\nThe token stays on your VPS. It works for a year."))
        await self.say(i, embed=embed, view=view)

    async def add_token(self, i, token):
        await i.response.defer(ephemeral=True, thinking=True)
        if not re.fullmatch(r"(github_pat_|ghp_)\w{20,}", token):
            raise Problem("That's not a GitHub token. It starts with `github_pat_`.")
        await self._give(token)
        self.engine.cfg["github_token"] = token
        write_json(config.SECRETS, {**read_json(config.SECRETS, {}), "github_token": token}, private=True)
        self.log("the snipers go to GitHub by themselves from now on")
        await self.say(i, "Connected! GitHub has the same snipers now and starts again with them.")

    async def _give(self, token):
        try:
            place = await self.shared.repo()
            await repo.give_accounts(token, place, self.engine.claimer.store.load())
            await repo.start_github(token, place)
        except (OSError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, ImportError) as e:
            self.log(f"could not send the snipers to GitHub: {e}", "warn")
            raise Problem(f"GitHub didn't take the snipers: {e or type(e).__name__}.") from None

    async def share_accounts(self):
        token = self.engine.cfg["github_token"]
        if not token:
            return " GitHub doesn't know that yet. Pick **GitHub** in the menu to connect your snipers."
        try:
            await self._give(token)
            return " GitHub has it too and starts again with it."
        except Problem as e:
            return f" {e}"

    async def send_accounts(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        await self._give(self.engine.cfg["github_token"])
        await self.say(i, "Done, GitHub has the same snipers now and starts again with them.")

    async def restart_github(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await repo.start_github(self.engine.cfg["github_token"], await self.shared.repo())
        except (OSError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise Problem(f"That didn't work: {e or type(e).__name__}.") from None
        self.log("GitHub's copy restarted from the panel")
        await self.say(i, "GitHub's copy is starting again. It needs about a minute.")

