import asyncio
import collections
import os
import time

import aiohttp

from . import meta

COLORS = {"claimed": 0x2ECC71, "available": 0x3498DB, "rename": 0xF1C40F, "update": 0x5865F2, "problem": 0xE74C3C}
RENAME_BATCH = 30


def place(env=os.environ):
    return "GitHub" if env.get("GITHUB_ACTIONS") else env.get("RUNS_ON") or ""


def sender(env=os.environ):
    """GitHub and a server can post to the same channel, so every message says which one wrote it."""
    return f"Horizon {place(env)}".strip()


class Discord:
    def __init__(self, cfg, log, image=None):
        self.cfg, self.log, self.image = cfg, log, image
        self._queue = collections.deque(maxlen=200)
        self._wake = None
        self._task = None
        self._session = None
        self._renames, self._rename_timer = [], None
        self._dead_url = None

    @property
    def url(self):
        url = self.cfg.get("webhook_url") if self.cfg.get("webhook_enabled") else ""
        return url if url and url != self._dead_url else ""

    async def start(self):
        self._wake = asyncio.Event()
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        self._task = asyncio.ensure_future(self._run())

    async def close(self):
        if self._renames:
            self._flush_renames()
        deadline = time.monotonic() + 6
        while (self._queue or self._wake.is_set()) and self.url and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        await self._session.close()

    def post(self, embed, everyone=False, picture_of=None):
        if not self.url:
            return
        embed = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **embed}
        self._queue.append((embed, everyone, picture_of))
        self._wake.set()

    async def _run(self):
        while True:
            await self._wake.wait()
            while self._queue:
                embed, everyone, picture_of = self._queue.popleft()
                try:
                    picture = await self.image(picture_of) if picture_of and self.image else None
                    if picture:
                        embed["thumbnail"] = {"url": picture}
                    await self._send(embed, everyone)
                except Exception as e:
                    self.log(f"Discord message failed: {type(e).__name__}: {e}", "warn")
            self._wake.clear()

    async def _send(self, embed, everyone):
        payload = {"username": sender(), "embeds": [embed],
                   "allowed_mentions": {"parse": ["everyone"] if everyone else []}}
        if everyone:
            payload["content"] = "@everyone"
        for attempt in range(5):
            url = self.url
            if not url:
                return
            wait = 1.5 * (attempt + 1)
            try:
                async with self._session.post(url, json=payload) as r:
                    if r.status < 300:
                        return
                    if r.status in (401, 403, 404):
                        self._dead_url = url
                        self.log(f"Discord says this webhook no longer exists (HTTP {r.status}). Alerts are off until you set a new one.", "err")
                        return
                    if r.status == 429:
                        wait = min(30.0, float(r.headers.get("Retry-After") or wait))
                    elif r.status < 500:
                        self.log(f"Discord refused a message (HTTP {r.status})", "warn")
                        return
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
                pass
            await asyncio.sleep(wait)
        self.log("Discord did not accept a message after 5 tries", "warn")

    async def exists(self):
        """Looks the webhook up without posting."""
        try:
            async with self._session.get(self.url) as r:
                return r.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            return False

    async def test(self, url):
        payload = {"username": sender(), "embeds": [{"title": "Webhook works", "color": COLORS["available"],
                                                     "description": "Alerts will show up here."}]}
        try:
            async with self._session.post(url, json=payload) as r:
                return r.status < 300, f"HTTP {r.status}"
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            return False, type(e).__name__

    # ---- messages

    def claimed(self, name, account, email=None, verified=True, gave_up=None, facts=()):
        fields = [{"name": "Claimed by", "value": f"**{place() or 'this PC'}**", "inline": True},
                  {"name": "Account", "value": f"`{account}`", "inline": True},
                  {"name": "Email", "value": f"`{email}`" if email else "none saved for this account", "inline": True}]
        fields += [{"name": title, "value": text, "inline": True} for title, text in facts]
        if gave_up:
            fields.append({"name": "Gave up", "value": f"`{gave_up}`", "inline": True})
        if not verified:
            fields.append({"name": "Check", "value": "Meta said yes, but the profile page didn't load to confirm it",
                           "inline": False})
        self.post({"title": f"Claimed  {name}", "url": meta.profile_url(name), "color": COLORS["claimed"],
                   "fields": fields}, everyone=True, picture_of=name)

    def available(self, name, why=""):
        lines = []
        template = (self.cfg.get("webhook_template") or "").strip()
        if template:
            lines.append(template.replace("{name}", name))
        if why:
            lines.append(f"Not claimed: {why}"[:900])
        embed = {"title": f"Available  {name}", "url": meta.profile_url(name), "color": COLORS["available"]}
        if lines:
            embed["description"] = "\n".join(lines)
        self.post(embed, picture_of=name)

    def problem(self, title, text):
        self.post({"title": title, "description": text[:1500], "color": COLORS["problem"]})

    def good(self, title, text):
        self.post({"title": title, "description": text[:1500], "color": COLORS["claimed"]})

    def renamed(self, old, new):
        if not self.url:
            return
        self._renames.append((old, new))
        if self._rename_timer is None:
            self._rename_timer = asyncio.get_running_loop().call_later(RENAME_BATCH, self._flush_renames)

    def _flush_renames(self):
        if self._rename_timer:
            self._rename_timer.cancel()
        items, self._renames, self._rename_timer = self._renames, [], None
        text = "\n".join(f"`@{old}`  \u2192  `@{new}`" for old, new in items[:15])
        if len(items) > 15:
            text += f"\n\u2026and {len(items) - 15} more"
        embed = {"title": "Capitalisation changed" + (f" ({len(items)})" if len(items) > 1 else ""),
                 "description": text, "color": COLORS["rename"]}
        if len(items) == 1:
            embed["url"] = meta.profile_url(items[0][1])
        self.post(embed)
