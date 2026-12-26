import asyncio
import collections
import time

import aiohttp
from yarl import URL

from . import meta
from .storage import Accounts, DamagedFile

REFRESH_EVERY = 240
WARM_EVERY = 15
GRACE = 600
VERIFY_DELAYS = (0.2, 0.4, 0.8, 1.5, 3.0)
VERIFY_LONGER = (6.0, 12.0, 30.0)
NO_ACCOUNT = "no account"

Result = collections.namedtuple("Result", "kind detail account verified", defaults=(None, True))


class Account:
    def __init__(self, number, row):
        self.number = number
        self.id, self.fs = row["PROFILE_ID"], row["fs"]
        self.name = None
        self.apply(row)
        self.session = None
        self.tokens = None
        self.form = self.headers = None
        self.login_ok = None
        self.cool_until = 0.0
        self.strikes = 0
        self.in_flight = 0
        self.last_shot = 0.0
        self.target = None

    def apply(self, row):
        self.enabled, self.locked = bool(row["sniper_enabled"]), bool(row["locked"])
        self.sniped = row["sniped"] or None
        self.name = self.name or row["username"]

    @property
    def label(self):
        return f"account {self.number} ({self.name or self.id[:8]})"


class Claimer:
    def __init__(self, cfg, emit, wanted=lambda: (), store=None, ssl=None):
        self.cfg, self.emit, self.wanted = cfg, emit, wanted
        self.store = store or Accounts()
        self.ssl = ssl
        self.accounts = []
        self.grace = {}
        self.shots = self.cooldowns = self.false_wins = 0
        self.first_shot_ms = collections.deque(maxlen=500)
        self._idle = None
        self._plain = None
        self._tasks = set()

    def _log(self, text, tag="info"):
        self.emit("log", text=text, tag=tag)

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ---- accounts

    async def start(self):
        self._idle = asyncio.Event()
        self._plain = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=self.ssl or True),
                                            headers=meta.ACCOUNT_HEADERS)
        await self.reload()
        self._spawn(self._upkeep())

    async def close(self):
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for acc in self.accounts:
            await acc.session.close()
        if self._plain:
            await self._plain.close()

    async def reload(self):
        rows = self.store.load()
        old = {(a.id, a.fs): a for a in self.accounts}
        fresh, new = [], []
        for number, row in enumerate(rows, 1):
            acc = old.pop((row["PROFILE_ID"], row["fs"]), None)
            if acc:
                acc.number = number
                acc.apply(row)
            else:
                acc = Account(number, row)
                acc.session = self._session(acc)
                new.append(acc)
            fresh.append(acc)
        self.accounts = fresh
        for acc in old.values():
            await acc.session.close()
        if new:
            await asyncio.gather(*(self.refresh(a) for a in new))
            new = await self._drop_twins(new)
            ready = sum(a.login_ok is True for a in new)
            self._log(f"{ready}/{len(new)} accounts logged in", "info" if ready == len(new) else "warn")
            for acc in new:
                if acc.login_ok and (why := self.blocker(acc)):
                    self._log(f"{acc.label}: {why}, so it won't be used to claim", "warn")
        self.emit("accounts")

    async def _drop_twins(self, new):
        """The same profile added twice would fight itself for names, so keep the entry that can log in."""
        best = {}
        for acc in self.accounts:
            twin = best.get(acc.id)
            best[acc.id] = max(twin or acc, acc, key=lambda a: (a.login_ok is True, a.number))
        extra = [a for a in self.accounts if best[a.id] is not a]
        for acc in extra:
            self._log(f"{acc.label} is the same profile as account {best[acc.id].number}, ignoring the extra entry", "warn")
            await acc.session.close()
        self.accounts = [a for a in self.accounts if best[a.id] is a]
        return [a for a in new if a not in extra]

    def _session(self, acc):
        jar = aiohttp.CookieJar(quote_cookie=False)
        jar.update_cookies({"fs": acc.fs, "locale": "en_US"}, URL(meta.ACCOUNTS))
        return aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=16, keepalive_timeout=75, ttl_dns_cache=600, ssl=self.ssl or True),
            cookie_jar=jar, headers=meta.ACCOUNT_HEADERS)

    async def refresh(self, acc):
        await asyncio.gather(self._refresh_login(acc), self._refresh_name(acc))

    async def _refresh_login(self, acc):
        try:
            async with acc.session.get(meta.username_page(acc.id), timeout=aiohttp.ClientTimeout(total=15)) as r:
                status, page = r.status, await r.text(errors="replace")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            if acc.login_ok is None:
                self._log(f"{acc.label}: could not reach Meta ({type(e).__name__}), retrying", "warn")
            return False
        tokens = meta.parse_tokens(page)
        if tokens:
            acc.tokens = tokens
            acc.form = meta.gql_form(tokens, meta.CLAIM_OP, acc.id)
            acc.headers = meta.gql_headers(tokens, meta.CLAIM_OP, acc.id)
            acc.login_ok = True
            return True
        if status < 500 and status != 429 and acc.login_ok is not False:
            acc.login_ok = False
            self.emit("login", account=acc.label)
        return False

    async def _fetch(self, url, timeout=6):
        try:
            async with self._plain.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                return await r.text(errors="replace")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            return ""

    async def profile_name(self, profile_id):
        return meta.parse_username(await self._fetch(f"{meta.HORIZON}/profile/{profile_id}/?locale=en_US"))

    async def profile_image(self, name):
        return meta.parse_image(await self._fetch(meta.profile_url(name) + "?locale=en_US"))

    async def _refresh_name(self, acc):
        name = await self.profile_name(acc.id)
        if name and name != acc.name and acc.target is None:
            self._set_name(acc, name)

    def _set_name(self, acc, name):
        if acc.name and acc.name.lower() != name.lower():
            self.grace[acc.name.lower()] = time.time() + GRACE
        acc.name = name
        changes = {"username": name}
        if acc.sniped and acc.sniped.lower() != name.lower():
            acc.sniped, acc.locked = None, False
            changes.update(sniped=None, locked=False)
            self._log(f"{acc.label}: no longer holds the claimed name, back in use")
        self._save(acc, **changes)

    def _save(self, acc, **changes):
        try:
            self.store.update(acc.id, **changes)
        except (OSError, DamagedFile) as e:
            self._log(f"could not update creds.json: {e}", "err")
        self.emit("accounts")

    def own_names(self):
        now = time.time()
        self.grace = {k: t for k, t in self.grace.items() if t > now}
        return {a.name.lower() for a in self.accounts if a.name} | set(self.grace)

    def blocker(self, acc):
        if not acc.enabled:
            return "switched off"
        if acc.sniped:
            return f"holds {acc.sniped}"
        if acc.locked:
            return "locked"
        if self.cfg.get("protect_names", True) and acc.name and acc.name.lower() in self.wanted():
            return f"holds {acc.name}"
        if acc.login_ok is False:
            return "login expired"
        if not acc.tokens:
            return "not logged in yet"
        left = acc.cool_until - time.monotonic()
        return f"cooling down {left:.0f}s" if left > 0 else None

    def status(self, acc):
        why = self.blocker(acc)
        return f"{why}, login expired" if acc.login_ok is False and why != "login expired" else why or "ready"

    def ready(self):
        return [a for a in self.accounts if self.blocker(a) is None]

    async def _upkeep(self):
        due = {}
        while True:
            await asyncio.sleep(WARM_EVERY)
            now = time.monotonic()
            jobs = []
            for i, acc in enumerate(self.accounts):
                first = now + REFRESH_EVERY * (i + 1) / (len(self.accounts) + 1)
                lost = not acc.tokens and acc.login_ok is not False
                if lost or now >= due.setdefault(acc.id, first):
                    due[acc.id] = now + REFRESH_EVERY
                    jobs.append(self.refresh(acc))
                else:
                    jobs.append(self._keep_warm(acc))
            await asyncio.gather(*jobs, return_exceptions=True)

    async def _keep_warm(self, acc):
        """One open connection per shot of the opening volley, so none of them has to wait for a handshake."""
        await asyncio.gather(*(self._ping(acc) for _ in range(self.cfg["snipe_burst"])))

    async def _ping(self, acc):
        try:    # GET, because aiohttp hangs up after a HEAD reply without a length
            async with acc.session.get(meta.ACCOUNTS + "/robots.txt", timeout=aiohttp.ClientTimeout(total=4)) as r:
                await r.read()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            pass

    # ---- claiming

    async def _shot(self, acc, name, seen_at=None):
        body = acc.form + meta.claim_variables(acc.id, name)
        self.shots += 1
        acc.last_shot = time.monotonic()
        if seen_at is not None:
            self.first_shot_ms.append((time.perf_counter() - seen_at) * 1000)
        try:
            async with acc.session.post(meta.API, data=body.encode(), headers=acc.headers,
                                        timeout=aiohttp.ClientTimeout(total=5)) as r:
                kind, detail = meta.read_claim(r.status, await r.text(errors="replace"))
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            kind, detail = meta.ERROR, f"no answer ({type(e).__name__})"
        finally:
            acc.in_flight -= 1
            if not acc.in_flight:
                self._idle.set()
        return acc, kind, detail

    async def _take_idle(self, key, gentle, patience=5.0):
        """An account may only chase one name at a time: winning a second one would throw the first away."""
        deadline = time.monotonic() + patience
        while True:
            ready = self.ready()
            idle = [a for a in ready if a.target is None and not a.in_flight]
            left = deadline - time.monotonic()
            if idle or not ready or left <= 0:
                if gentle:
                    idle = sorted(idle, key=lambda a: a.last_shot)[:1]
                for acc in idle:
                    acc.target = key
                return idle
            self._idle.clear()
            try:
                await asyncio.wait_for(self._idle.wait(), left)
            except asyncio.TimeoutError:
                pass

    def _why_nobody(self):
        if not self.accounts:
            return "no accounts added"
        return "; ".join(f"{a.label}: {self.blocker(a) or f'busy with {a.target}'}" for a in self.accounts)

    async def claim(self, name, seen_at=None, rounds=None, interval=None, everyone=False, gentle=False):
        accs = await self._take_idle(name.lower(), gentle)
        if not accs:
            return Result(NO_ACCOUNT, self._why_nobody())
        try:
            burst = 1 if gentle else self.cfg["snipe_burst"]
            acc, kind, detail = await self._volley(accs, name, seen_at, burst, rounds, interval, everyone)
            if kind != meta.WON:
                return Result(kind, detail, acc)
            return await self._settle(acc, name)
        finally:
            for acc in accs:
                acc.target = None
            self._idle.set()

    async def _volley(self, accs, name, seen_at, burst, rounds, interval, everyone):
        rounds = self.cfg["snipe_rounds"] if rounds is None else rounds
        interval = interval or self.cfg["snipe_interval"]
        pending, told = set(), set()
        best = (None, meta.ERROR, "no answer")

        def shoot(acc, seen=None):
            acc.in_flight += 1
            pending.add(self._spawn(self._shot(acc, name, seen)))

        for n in range(burst):
            for i, acc in enumerate(accs):
                shoot(acc, seen_at if n == i == 0 else None)

        usable, turn = list(accs), 0
        next_at = time.monotonic() + interval
        while pending or (rounds > 0 and usable):
            more = rounds > 0 and usable
            gap = max(0.0, next_at - time.monotonic()) if more else None
            if pending:
                done, _ = await asyncio.wait(pending, timeout=gap, return_when=asyncio.FIRST_COMPLETED)
            else:
                done = await asyncio.sleep(gap, ())
            pending.difference_update(done)
            for task in done:
                acc, kind, detail = task.result()
                if kind == meta.WON:
                    return acc, kind, detail
                if kind in (meta.COOLDOWN, meta.LOGIN) and acc in usable:
                    usable.remove(acc)
                    self._rest(acc, kind)
                elif kind == meta.REJECTED:
                    acc.strikes = 0
                if kind == meta.REJECTED or best[0] is None:
                    best = (acc, kind, detail)
                if kind != meta.REJECTED and acc.number not in told:
                    told.add(acc.number)
                    self._log(f"{acc.label}: {detail}", "err")
            if more and time.monotonic() >= next_at:
                rounds -= 1
                next_at = max(next_at + interval, time.monotonic())
                for _ in range(len(usable)):
                    acc = usable[turn % len(usable)]
                    turn += 1
                    if acc.in_flight < 4:
                        shoot(acc)
                        if not everyone:
                            break
        return best

    def _rest(self, acc, kind):
        if kind == meta.LOGIN:
            acc.tokens = None
            return
        self.cooldowns += 1
        acc.strikes += 1
        acc.cool_until = time.monotonic() + min(3600, 90 * 2 ** (acc.strikes - 1))

    async def _settle(self, acc, name):
        """Lock the account right away, then use the profile page as proof that the name really arrived."""
        acc.strikes = 0
        acc.name, acc.sniped, acc.locked = name, name, True
        self._save(acc, username=name, sniped=name, locked=True)
        shown = None
        try:
            for delay in (*VERIFY_DELAYS, *VERIFY_LONGER):
                if delay in VERIFY_LONGER and not shown:
                    break
                await asyncio.sleep(delay)
                shown = await self.profile_name(acc.id) or shown
                if shown and shown.lower() == name.lower():
                    return Result(meta.WON, "", acc)
        except asyncio.CancelledError:
            return Result(meta.WON, "", acc, False)
        if not shown:
            return Result(meta.WON, "", acc, False)
        self.false_wins += 1
        acc.name, acc.sniped, acc.locked = shown, None, False
        self._save(acc, username=shown, sniped=None, locked=False)
        return Result(meta.REJECTED, f"Meta said ok, but account {acc.number} still shows {shown}", acc)

    async def validate(self, name):
        """Ask Meta's own name check. None means no logged-in account could ask."""
        now = time.monotonic()
        for acc in sorted((a for a in self.accounts if a.tokens), key=lambda a: a.cool_until > now):
            body = meta.gql_form(acc.tokens, meta.VALIDATE_OP, acc.id) + meta.validate_variables(acc.id, name)
            try:
                async with acc.session.post(meta.API, data=body.encode(), timeout=aiohttp.ClientTimeout(total=8),
                                            headers=meta.gql_headers(acc.tokens, meta.VALIDATE_OP, acc.id)) as r:
                    status = meta.read_validation(await r.text(errors="replace"))
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                status = None
            if status:
                return status
        return None
