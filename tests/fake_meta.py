"""Pretends to be Meta and Discord on localhost, so the tests never touch the real sites or accounts."""
import asyncio
import collections
import json
import time
from urllib.parse import parse_qs

from aiohttp import web

TOKENS = 'DTSGInitialData",[],{"token":"dtsg-%s"} "LSD",[],{"token":"lsd-%s"} "client_revision":1 "haste_session":"h"'


def refusal(code, text):
    """The two replies the real Meta gives when it doesn't hand a name out, word for word."""
    return {"data": {"fxim_update_identity_username": {"error": {
        "title": "Something Went Wrong", "description": text, "button_text": "OK", "error_code": code,
        "mutation_error_requires_reauth": {
            "__isFXCALSettingsMutationReturnData": "FXCALSettingsMutationErrorRequiresReauth", "success": False,
            "should_see_new_passwordless_flow": False, "reauth_account_ids_and_type": [], "reauth_accounts": [],
            "reauth_custom_flow": None, "web_reauth": None}}}}}


REFUSED = refusal("USERNAME_VALIDATION_FAILED", "Username is not available")
LATER = refusal("GENERIC_ERROR", "Please try again later.")


class FakeMeta:
    def __init__(self):
        self.taken = set()              # exact spelling, like the real profile links
        self.accounts = {}              # profile id -> {"fs", "name"}
        self.refused = set()            # looks free, but Meta won't hand it out
        self.mode = "normal"            # "bounce" = every name looks free, "wall" = every name looks taken,
                                        # "silent" = no answers, "busy" = HTTP 429
        self.quota = None               # requests left before it goes silent
        self.delay = self.claim_delay = 0.0
        self.page_work = 0.0            # seconds a connection stays busy after the answer to a HEAD, like the real one
        self._busy_until = collections.Counter()
        self.opens = {}                 # name -> when Meta starts to hand it out, even if it looks free before that
        self.handover = 0.0             # seconds a claim takes. Others for that name hear "try again later" meanwhile
        self.going_through = set()
        self.asked = []                 # (profile id, name) for each question to the name check
        self.claim_reply = {}           # profile id (or "*") -> reply used instead of the real behaviour
        self.pages_down = False
        self.page_lag = 0.0             # seconds until a new name shows up on the profile page
        self.checked = collections.Counter()
        self.claims = []                # (time, profile id, name)
        self.hooks = []
        self.hook_status = []
        self.url = None
        self._runner = None

    async def __aenter__(self):
        app = web.Application()
        app.router.add_route("*", "/profile/{name}/", self._profile)
        app.router.add_get("/profiles/{id}/username/", self._login_page)
        app.router.add_route("*", "/api/graphql/", self._graphql)
        app.router.add_route("*", "/hook", self._hook)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "localhost", 0, backlog=1024)
        await site.start()
        self.url = f"http://localhost:{self._runner.addresses[0][1]}"
        return self

    async def __aexit__(self, *_):
        await self._runner.cleanup()

    def account(self, profile_id, name, fs="good"):
        self.accounts[profile_id] = {"fs": fs, "name": name}
        self.taken.add(name)

    def holder(self, name):
        return next((i for i, a in self.accounts.items() if a["name"].lower() == name.lower()), None)

    def is_free(self, name):
        return name.lower() not in {t.lower() for t in self.taken} and name.lower() not in self.refused

    async def _profile(self, request):
        name = request.match_info["name"]
        if request.method == "GET":
            acc = self.accounts.get(name)
            late = acc and time.perf_counter() - acc.get("since", -1e9) < self.page_lag
            shown = acc["before" if late else "name"] if acc else name if name in self.taken else None
            if self.pages_down or not shown:
                return web.Response(text="<title>Meta Horizon</title>")
            return web.Response(content_type="text/html", text=(
                f"<title>Check out {shown}'s profile</title>"
                f'<meta property="og:image" content="https://example.com/{shown}.png?a=1&amp;b=2">'))
        self.checked[name] += 1
        if self.quota is not None:
            self.quota -= 1
        if self.mode == "silent" or (self.quota is not None and self.quota < 0):
            await asyncio.sleep(60)
        waiting = self._busy_until[id(request.transport)] - time.perf_counter() if self.page_work else 0
        if self.delay or waiting > 0:
            await asyncio.sleep(self.delay + max(0, waiting))
        self._busy_until[id(request.transport)] = time.perf_counter() + self.page_work
        if self.mode == "busy":
            return web.Response(status=429)
        there = self.mode == "wall" or name in self.taken and self.mode != "bounce"
        return web.Response(status=302, headers={"Location": f"{self.url}/profile/{name}/?next" if there else self.url + "/"})

    async def _login_page(self, request):
        acc = self.accounts.get(request.match_info["id"])
        if acc and request.cookies.get("fs") == acc["fs"]:
            return web.Response(text=TOKENS % (acc["fs"], acc["fs"]), content_type="text/html")
        return web.Response(text="<title>Log in</title>", content_type="text/html")

    async def _graphql(self, request):
        if request.method != "POST":
            return web.Response(status=405)
        form = {k: v[0] for k, v in parse_qs(await request.text()).items()}
        acc, wish = self.accounts.get(form["av"]), json.loads(form["variables"])
        name = wish["username"]
        if not acc or request.cookies.get("fs") != acc["fs"] or form.get("fb_dtsg") != "dtsg-" + acc["fs"]:
            return self._say({"errors": [{"message": "Please log in again", "code": 1357001}]})
        if "action_source" in wish:
            self.asked.append((form["av"], name))
            status = "SUCCESS" if self.is_free(name) else "ERROR_COLLISION"
            return self._say({"data": {"fx_identity_management": {"validate_username_v4": {"status_code": status}}}})
        self.claims.append((time.perf_counter(), form["av"], name))
        if self.claim_delay:
            await asyncio.sleep(self.claim_delay)
        fixed = self.claim_reply.get(form["av"], self.claim_reply.get("*"))
        if fixed is not None:
            return self._say(fixed)
        key = name.lower()
        if key in self.going_through:
            await asyncio.sleep(self.handover * 0.7)
            return self._say(LATER)
        if not self.is_free(name) or time.perf_counter() < self.opens.get(key, 0):
            return self._say(REFUSED)
        if self.handover:
            self.going_through.add(key)
            await asyncio.sleep(self.handover)
            self.going_through.discard(key)
        self.taken.discard(acc["name"])
        self.taken.add(name)
        acc.update(before=acc["name"], since=time.perf_counter(), name=name)
        return self._say({"data": {"fxim_update_identity_username": {"error": None, "identity": {"id": form["av"]}}}})

    def _say(self, reply):
        return web.Response(text=reply if isinstance(reply, str) else "for (;;);" + json.dumps(reply))

    async def _hook(self, request):
        if request.method == "GET":
            return web.json_response({"id": "1"})
        self.hooks.append(await request.json())
        status = self.hook_status.pop(0) if self.hook_status else 204
        return web.Response(status=status, headers={"Retry-After": "0.05"} if status == 429 else {})
