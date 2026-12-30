"""Pretends to be Discord on localhost, with one person who types commands, presses buttons and fills in forms."""
import asyncio
import itertools
import json

from aiohttp import WSMsgType, web

BOT = {"id": "900000000000000001", "username": "panel", "discriminator": "0", "avatar": None, "global_name": None, "bot": True}
OWNER = {"id": "100000000000000001", "username": "owner", "discriminator": "0", "avatar": None, "global_name": None}
STRANGER = {**OWNER, "id": "100000000000000002", "username": "stranger"}
CHANNEL, SERVER = "200000000000000001", "300000000000000001"
RIGHTS = "84992"
TOKEN = "OTAwMDAwMDAwMDAwMDAwMDAx.abcdef.abcdefghijklmnopqrstuvwxyz"


def reply(data, status=200):
    return web.Response(body=json.dumps(data).encode(), status=status, headers={"Content-Type": "application/json"})     # exactly like Discord


def parts(payload, kind):
    """Every button (2), select (3) or text box (4) in a message or form."""
    if isinstance(payload, list):
        return [x for p in payload for x in parts(p, kind)]
    if not isinstance(payload, dict):
        return []
    return ([payload] if payload.get("type") == kind else []) + parts(payload.get("components"), kind) + parts(payload.get("component"), kind)


def words(payload):
    """All the text somebody would read in a message."""
    text = [payload.get("content") or ""]
    for e in payload.get("embeds") or []:
        text += [e.get("title") or "", e.get("description") or "", (e.get("footer") or {}).get("text", "")]
        text += [f"{f['name']}\n{f['value']}" for f in e.get("fields") or []]
    return "\n".join(text)


class FakeDiscord:
    def __init__(self):
        self.ids = itertools.count(700000000000000001)
        self.commands, self.messages, self.replies = [], {}, {}
        self.edits = 0
        self.token = TOKEN
        self.socket, self.ready = None, asyncio.Event()

    async def __aenter__(self):
        app = web.Application()
        for method, path, action in (
                ("GET", "/users/@me", self._me), ("GET", "/oauth2/applications/@me", self._app), ("GET", "/applications/@me", self._app),
                ("GET", "/gateway/bot", self._where), ("GET", "/ws/", self._ws), ("PUT", "/applications/{a}/commands", self._sync),
                ("POST", "/interactions/{id}/{token}/callback", self._callback), ("POST", "/webhooks/{a}/{token}", self._followup),
                ("GET", "/webhooks/{a}/{token}/messages/@original", self._original),
                ("PATCH", "/channels/{c}/messages/{m}", self._edit), ("DELETE", "/channels/{c}/messages/{m}", self._delete)):
            app.router.add_route(method, path, action)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "localhost", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://localhost:{self.port}"
        return self

    async def __aexit__(self, *_):
        await self._runner.cleanup()

    # ---- what the bot talks to

    def _known(self, request):
        return request.headers.get("Authorization") == f"Bot {self.token}"

    async def _me(self, request):
        return reply(BOT) if self._known(request) else reply({"message": "401: Unauthorized", "code": 0}, status=401)

    async def _app(self, request):
        if not self._known(request):
            return reply({"message": "401: Unauthorized", "code": 0}, status=401)
        return reply({"id": BOT["id"], "name": "panel", "description": "", "icon": None, "summary": "", "verify_key": "k", "flags": 0,
                                  "bot_public": True, "bot_require_code_grant": False, "owner": OWNER, "team": None, "rpc_origins": []})

    async def _where(self, request):
        return reply({"url": f"ws://localhost:{self.port}/ws/", "shards": 1, "session_start_limit": {
            "total": 1000, "remaining": 999, "reset_after": 0, "max_concurrency": 1}})

    async def _ws(self, request):
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(request)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 40000}, "s": None, "t": None})
        async for message in ws:
            data = json.loads(message.data) if message.type in (WSMsgType.TEXT, WSMsgType.BINARY) else {}
            if data.get("op") == 1:
                await ws.send_json({"op": 11, "d": None})
            elif data.get("op") == 2:
                assert data["d"]["intents"] == 1
                self.socket = ws
                await self._dispatch("READY", {"v": 10, "user": BOT, "guilds": [{"id": SERVER, "unavailable": True}], "session_id": "s", "resume_gateway_url": f"ws://localhost:{self.port}/ws/",
                                               "application": {"id": BOT["id"], "flags": 0}})
                await self._dispatch("GUILD_CREATE", {
                    "id": SERVER, "name": "server", "icon": None, "splash": None, "discovery_splash": None, "owner_id": OWNER["id"], "features": [],
                    "afk_channel_id": None, "afk_timeout": 60, "verification_level": 0, "default_message_notifications": 0, "nsfw_level": 0,
                    "explicit_content_filter": 0, "mfa_level": 0, "system_channel_id": None, "system_channel_flags": 0, "premium_tier": 0,
                    "rules_channel_id": None, "public_updates_channel_id": None, "preferred_locale": "en-US", "premium_progress_bar_enabled": False,
                    "large": False, "unavailable": False, "member_count": 2, "emojis": [], "stickers": [], "threads": [], "stage_instances": [],
                    "voice_states": [], "presences": [], "guild_scheduled_events": [], "soundboard_sounds": [],
                    "roles": [{"id": SERVER, "name": "@everyone", "color": 0, "hoist": False, "position": 0, "permissions": "0", "managed": False,
                               "mentionable": False, "flags": 0}],
                    "members": [{"user": BOT, "roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0}],
                    "channels": [{"id": CHANNEL, "type": 0, "name": "panel", "position": 0, "permission_overwrites": [], "nsfw": False}]})
                self.ready.set()
        return ws

    async def _dispatch(self, kind, data):
        await self.socket.send_json({"op": 0, "t": kind, "s": next(self.ids) % 1000000, "d": data})

    async def _sync(self, request):
        self.commands = [{**c, "id": str(next(self.ids)), "application_id": BOT["id"], "version": "1", "default_member_permissions": None}
                         for c in await request.json()]
        return reply(self.commands)

    def _message(self, data, old=None):
        message = {"id": str(next(self.ids)), "channel_id": CHANNEL, "author": BOT, "content": "", "timestamp": "2026-01-01T00:00:00+00:00",
                   "edited_timestamp": None, "tts": False, "mention_everyone": False, "mentions": [], "mention_roles": [], "attachments": [],
                   "embeds": [], "pinned": False, "type": 0, "components": [], "flags": 0, **(old or {}), **data}
        for e in message["embeds"]:
            assert len(e.get("description") or "") <= 4096 and len(e.get("fields") or []) <= 25
            assert all(0 < len(f["name"]) <= 256 and 0 < len(f["value"]) <= 1024 for f in e.get("fields") or []), e
        assert len(message["content"] or "") <= 2000
        assert all(len(b.get("label") or "") <= 80 for b in parts(message, 2))
        self.messages[message["id"]] = message
        return message

    @staticmethod
    async def _body(request):
        if request.content_type.startswith("multipart"):
            return json.loads((await request.post())["payload_json"])
        return await request.json()

    async def _callback(self, request):
        body, seen = await self._body(request), self.replies[request.match_info["token"]]
        kind, data = body["type"], body.get("data") or {}
        message = None
        if kind == 4:
            message = self._message(data)
        elif kind == 7:
            message = self._message(data, self.messages[seen["on"]])
        elif kind == 9:
            assert len(data["title"]) <= 45 and all(len(t.get("label") or "") <= 45 for t in parts(data, 4))
            assert all(len(t.get("placeholder") or "") <= 100 for t in parts(data, 4))
        seen["first"] = message
        if kind != 5:
            seen["queue"].put_nowait(message or data)
        if request.query.get("with_response") not in ("true", "True", "1"):
            return web.Response(status=204)
        about = {"id": request.match_info["id"], "type": seen["type"]}
        if message:
            about["response_message_id"] = message["id"]
        return reply({"interaction": about, "resource": {"type": kind, **({"message": message} if message else {})}})

    async def _original(self, request):
        return reply(self.replies[request.match_info["token"]]["first"])

    async def _followup(self, request):
        message = self._message(await self._body(request))
        self.replies[request.match_info["token"]]["queue"].put_nowait(message)
        return reply(message)

    async def _edit(self, request):
        body, old = await self._body(request), self.messages.get(request.match_info["m"])
        if not old:
            return reply({"message": "Unknown Message", "code": 10008}, status=404)
        self.edits += 1
        return reply(self._message(body, old))

    async def _delete(self, request):
        self.messages.pop(request.match_info["m"], None)
        return web.Response(status=204)

    # ---- the person

    async def _do(self, kind, data, user, on=None, **more):
        token = f"token{next(self.ids)}"
        reply = self.replies[token] = {"queue": asyncio.Queue(), "on": on and on["id"], "type": kind, "first": None}
        await self._dispatch("INTERACTION_CREATE", {
            "id": str(next(self.ids)), "application_id": BOT["id"], "type": kind, "token": token, "version": 1, "channel_id": CHANNEL,
            "channel": {"id": CHANNEL, "type": 0, "name": "panel", "position": 0, "permissions": "0", "guild_id": SERVER}, "guild_id": SERVER,
            "member": {"user": user, "roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0,
                       "permissions": "0"}, "locale": "en-US", "data": data, "app_permissions": RIGHTS, "entitlements": [], "authorizing_integration_owners": {"0": SERVER}, "context": 0, "attachment_size_limit": 1000000,
            **({"message": on} if on else {}), **more})
        return reply["queue"]

    async def _answer(self, queue):
        return await asyncio.wait_for(queue.get(), 15)

    async def command(self, name="panel", user=OWNER, **more):
        found = next(c for c in self.commands if c["name"] == name)
        return await self._answer(await self._do(2, {"id": found["id"], "name": name, "type": 1}, user, **more))

    async def press(self, message, label, user=OWNER, answers=1):
        button = next(b for b in parts(message, 2) if b.get("label") == label)
        assert not button.get("disabled"), f"{label} can't be pressed"
        queue = await self._do(3, {"custom_id": button["custom_id"], "component_type": 2}, user, message)
        got = [await self._answer(queue) for _ in range(answers)]
        return got[0] if answers == 1 else got

    async def pick(self, message, value, user=OWNER):
        select, = parts(message, 3)
        assert value in [o["value"] for o in select["options"]]
        return await self._answer(await self._do(3, {"custom_id": select["custom_id"], "component_type": 3, "values": [value]}, user, message))

    async def fill(self, form, *texts, user=OWNER):
        boxes = parts(form, 4)
        assert len(boxes) == len(texts), [b.get("label") for b in boxes]
        rows = [{"type": 1, "components": [{"type": 4, "custom_id": b["custom_id"], "value": t}]} for b, t in zip(boxes, texts)]
        return await self._answer(await self._do(5, {"custom_id": form["custom_id"], "components": rows}, user))
