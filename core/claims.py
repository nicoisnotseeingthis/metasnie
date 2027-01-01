import asyncio
import collections
import time

import aiohttp
from yarl import URL

from . import meta
from .storage import Accounts, DamagedFile

REFRESH_EVERY = 240
WARM_EVERY = 15
REST = 180                  # how long an account keeps a fresh name before the next one may replace it
LET_GO = 600                # a name we gave up can look taken for a while before it's really somebody else's
LAST_IN_LINE = 6 * 3600
KEEP_TRYING = 2.0           # Meta often hands a name out only a second or two after it starts to look free
VERIFY_DELAYS = (0.2, 0.4, 0.8, 1.5, 3.0, 6.0)
MOST, WITHIN = 15, 20.0      # claims per account in that many seconds, because Meta limits an account that sends more and more
REST_ALL = 60.0             # when Meta limits two accounts that close together, the others stay out of it for as long
NO_ACCOUNT = "no account"


async def wait_until(event, seconds):
    """Before Python 3.12 asyncio.wait_for can swallow a cancel, and then the tool would never stop."""
    timer = asyncio.get_running_loop().call_later(seconds, event.set)
    try:
        await event.wait()
    finally:
        timer.cancel()


# claim: seconds from sending the try that worked until Meta said yes. took: the same, from the moment the name looked free
Result = collections.namedtuple("Result", "kind detail account verified gave_up claim took",
                                defaults=(None, True, None, None, None))


class Account:
    def __init__(self, number, row):
        self.number = number
        self.id, self.fs = row["PROFILE_ID"], row["fs"]
        self.name, self.since = row["username"], 0
        self.name_is_sure = False
        self.before = None              # the old name while a win is being checked
        self.apply(row)
        self.session = None
        self.tokens = None
        self.form = self.headers = None
        self.login_ok = None
        self.login_says = ""            # what came instead of the page that only somebody who is logged in gets
        self.cool_until = 0.0
        self.strikes = 0
        self.last_in_line_until = 0.0
        self.in_flight = 0
        self.last_shot = self.last_asked = 0.0
        self.recent = collections.deque(maxlen=MOST)
        self.won_in = None
        self.target = None

    def apply(self, row):
        self.enabled = bool(row["sniper_enabled"]) and not row["locked"]
        self.sniped = row["sniped"]
        self.nickname, self.email = row["label"], row["email"]

    @property
    def nick(self):
        return self.nickname or f"account {self.number}"

    @property
    def label(self):
        return f"{self.nick} ({self.name or self.id[:8]})"

    @property
    def contact(self):
        """For Discord only, because everybody can read the logs of a public repository."""
        return f"{self.nick} ({self.email})" if self.email else self.nick


class Claimer:
    def __init__(self, cfg, emit, wanted=lambda: (), store=None, ssl=None, locked=set):
        self.cfg, self.emit, self.wanted, self.locked = cfg, emit, wanted, locked
        self.store = store or Accounts()
        self.ssl = ssl
        self.accounts = []
        self.reserved = {}              # profile id -> the name it is waiting for
        self.held, self.left = self.store.history()
        self.trace = None
        self.fakes = {}
        self.over = set()               # names that somebody else has got while we were still claiming
        self.limited_at = self.rest_until = -1e9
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
                if acc.id in self.held:
                    (acc.name, acc.since), acc.name_is_sure = self.held[acc.id], True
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
                if acc.login_ok and (why := self._excluded(acc)):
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
            self._log(f"{acc.label} is the same profile as {best[acc.id].nick}, ignoring the extra entry", "warn")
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
        acc.login_says = "" if tokens else f"HTTP {status}, {meta.parse_title(page) or 'no title'}"
        if tokens:
            acc.tokens = tokens
            acc.form = meta.gql_form(tokens, meta.CLAIM_OP, acc.id)
            acc.headers = meta.gql_headers(tokens, meta.CLAIM_OP, acc.id)
            acc.login_ok = True
            return True
        if status < 500 and status != 429 and acc.login_ok is not False:
            acc.login_ok = False
            self.emit("login", account=acc.label, contact=acc.contact)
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
        had = acc.name
        name = await self.profile_name(acc.id)
        if not name or acc.target is not None or acc.name != had or (name == had and acc.name_is_sure):
            return
        acc.name = name
        if acc.name_is_sure:
            self._got_name(acc, had)
        else:       # the name in creds.json can be old, so this is not a change
            acc.name_is_sure, acc.since = True, int(time.time()) - REST
            self._save_history(acc)
        if acc.sniped and acc.sniped.lower() != name.lower():
            acc.sniped = None
        self._save(acc)

    def _got_name(self, acc, old):
        """Only spare accounts take back a name we let go of, or our accounts would swap names in circles."""
        now, new, old = int(time.time()), acc.name.lower(), (old or "").lower()
        if new != old:
            acc.since = now
            if old and not self.holder(old):
                self.left[old] = now
            self.left.pop(new, None)
        self._save_history(acc)

    def _save_history(self, acc=None):
        if acc:
            self.held[acc.id] = (acc.name, acc.since)
        try:
            self.store.save_history(self.held, self.left)
        except OSError as e:
            self._log(f"could not save which names were given up: {e}", "warn")

    def _save(self, acc):
        try:
            self.store.update(acc.id, username=acc.name, sniped=acc.sniped)
        except (OSError, DamagedFile) as e:
            self._log(f"could not update creds.json: {e}", "err")
        self.emit("accounts")

    def holder(self, key):
        """Our account with this name, as far as we know."""
        return next((a for a in self.accounts if (a.name or "").lower() == key), None)

    def swapping(self, key):
        """True while we check that an account really got the name it gave this one up for."""
        return any((a.before or "").lower() == key for a in self.accounts)

    async def let_go(self, acc, key):
        """Was the name taken off our account, by hand or by the other copy of this tool? Its page can be a bit late."""
        for delay in (0, *VERIFY_DELAYS[:3]):
            await asyncio.sleep(delay)
            await self._refresh_name(acc)
            if (acc.name or "").lower() != key:
                return True
        return False

    def seen_taken(self, key):
        """Somebody else took a name we let go of, so the next time it's free is a new chance."""
        self.fakes.pop(key, None)
        if self.left.get(key, time.time()) < time.time() - LET_GO:
            del self.left[key]
            self._save_history()

    def skip(self, key):
        """When a name is free while every account only just got another one, those are not given up for it later."""
        able = [a for a in self.accounts if a.tokens and not self._excluded(a)]
        if able and all(self.just_won(a) for a in able):
            self.left[key] = int(time.time())
            self._save_history()

    def holds(self, acc):
        """The account's name, if it's worth keeping: it is on the list or was claimed earlier."""
        key = (acc.name or "").lower()
        return acc.name if key and (key in self.wanted() or key == (acc.sniped or "").lower()) else None

    def _is_spare(self, acc):
        return bool(acc.name) and not self.holds(acc)

    def _held_since(self, acc):
        return -1 if self._is_spare(acc) else acc.since

    def just_won(self, acc):
        """Names that drop together must not push each other out of the same account."""
        return acc.before is not None or time.time() - self._held_since(acc) < REST

    def _excluded(self, acc):
        if not acc.enabled:
            return "switched off"
        if acc.id in self.reserved:
            return f"going for {self.reserved[acc.id]}"
        if self.locked() & {acc.nick.lower(), (acc.name or "").lower()}:
            return "locked"
        if self.cfg.get("protect_names") and self.holds(acc):
            return f"holds {self.holds(acc)}"

    def blocker(self, acc):
        resting = self.rest_until - time.monotonic()
        return self._excluded(acc) or self.unable(acc) or (f"resting {resting:.0f}s, Meta limits the others" if resting > 0 else None)

    @staticmethod
    def unable(acc):
        if acc.login_ok is False:
            return "login expired"
        if not acc.tokens:
            return "not logged in yet"
        left = acc.cool_until - time.monotonic()
        return f"cooling down {left:.0f}s" if left > 0 else None

    def status(self, acc):
        why = self.blocker(acc)
        if acc.login_ok is False and why != "login expired":
            return f"{why}, login expired"
        return why or ("ready, but its last claim didn't work" if self._last_in_line(acc) else "ready")

    def ready(self):
        return [a for a in self.accounts if self.blocker(a) is None]

    def _last_in_line(self, acc):
        return acc.last_in_line_until > time.monotonic()

    def _move_back(self, acc):
        if not self._last_in_line(acc):
            self._log(f"{acc.label}: Meta didn't let this account change its name, so the others go first for a while", "warn")
        acc.last_in_line_until = time.monotonic() + LAST_IN_LINE

    async def _upkeep(self):
        due, turn = {}, 0
        while True:
            await asyncio.sleep(WARM_EVERY)
            turn += 1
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
                    if (turn + i) % 2:      # a name can change by hand or by the other copy of this tool
                        jobs.append(self._refresh_name(acc))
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
        body, start = acc.form + meta.claim_variables(acc.id, name), time.perf_counter()
        self.shots += 1
        acc.last_shot = time.monotonic()
        acc.recent.append(acc.last_shot)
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
        if kind == meta.WON:
            acc.won_in = time.perf_counter() - start
        self._note(name, f"claim with {acc.nick}", "got it" if kind == meta.WON else detail, start)
        return acc, kind, detail

    def _note(self, name, what, detail, start):
        if self.trace:
            self.trace.add(name, what, detail, time.perf_counter() - start)

    def _candidates(self, key, by_hand):
        if isinstance(by_hand, Account):    # the one somebody picked, so a lock or its own name in other letters are fine
            return [by_hand] if by_hand in self.accounts and not self.unable(by_hand) else []
        ready = [a for a in self.ready() if (a.name or "").lower() != key]
        if by_hand:
            return ready
        ours = key in self.left or self.holder(key)
        return [a for a in ready if not self.just_won(a) and (not ours or self._is_spare(a))]

    def _pick(self, key, by_hand):
        """Spare accounts go first, then the one that has had its name the longest.
        Each chases one name at a time, because a second win would replace the first."""
        idle = [a for a in self._candidates(key, by_hand) if a.target is None and not a.in_flight]
        faked = self.fakes.get(key, ())
        best = min(idle, key=lambda a: (a.id in faked, self._last_in_line(a), self._held_since(a), a.last_shot), default=None)
        if best:
            best.target = key
        return best

    async def _wait_for_one(self, key, by_hand, patience):
        deadline = time.monotonic() + patience
        while True:
            acc, left = self._pick(key, by_hand), deadline - time.monotonic()
            if acc or left <= 0 or not self._candidates(key, by_hand):
                return acc
            self._idle.clear()
            await wait_until(self._idle, left)

    def _why_nobody(self, key, by_hand=False):
        if isinstance(by_hand, Account):
            return self.unable(by_hand) or f"busy with {by_hand.target}"
        def why(a):
            if (a.name or "").lower() == key:
                return "already has it"
            return self.blocker(a) or (f"busy with {a.target}" if a.target and a.before is None else "got this name just now")
        return "; ".join(f"{a.label}: {why(a)}" for a in self.accounts) or "no accounts added"

    async def claim(self, name, seen_at=None, rounds=None, interval=None, gentle=False, by_hand=False, patience=5.0):
        key = name.lower()
        first = await self._wait_for_one(key, by_hand, patience)
        if not first:
            return Result(NO_ACCOUNT, self._why_nobody(key, by_hand))
        used, shots, began, paced = [first], self.shots, time.monotonic(), not interval
        interval = interval or self.cfg["snipe_interval"]
        seconds = interval * (self.cfg["snipe_rounds"] if rounds is None else rounds)
        extra = KEEP_TRYING if rounds is None and seconds else 0.0
        try:
            acc, kind, detail, doubted = await self._volley(name, used, seen_at, 1 if gentle else self.cfg["snipe_burst"],
                                                            interval, seconds, extra, by_hand, paced)
            if kind != meta.WON:
                if self.shots - shots > 2:
                    self._log(f"{name}: {self.shots - shots} claims in {time.monotonic() - began:.1f}s with "
                              f"{', '.join(a.nick for a in used)}, but Meta says: {detail}")
                return Result(kind, detail, acc)
            done, answered_in = time.perf_counter(), acc.won_in
            self._let_go([a for a in used if a is not acc])
            used = [acc]
            result = await self._settle(acc, name)
            if result.kind == meta.WON:     # so it wasn't the name when others failed on it a moment ago
                recent = {i for i, at in self.fakes.pop(key, {}).items() if time.monotonic() - at < 600}
                for a in self.accounts:
                    if a is not acc and (a in doubted or a.id in recent):
                        self._move_back(a)
                result = result._replace(claim=answered_in, took=None if seen_at is None else done - seen_at)
            return result
        finally:
            self._let_go(used)

    def _let_go(self, accs):
        for acc in accs:
            acc.target = None
        self._idle.set()

    async def _volley(self, name, used, seen_at, burst, interval, seconds, extra, by_hand, paced):
        """One account fires, a few times at once and then less and less often, or with a pace that somebody picked every
        `interval`. Another one joins if that account has a problem, and once if the name was refused, because that can be
        about the account too."""
        pending, usable, errors, later = set(), [], collections.Counter(), collections.Counter()
        refused, doubted = [], []
        best = (None, meta.ERROR, "no answer")
        start = time.monotonic()
        until = start + seconds + extra
        latest, next_at, turn = until + 4, start + interval, 0

        def shoot(acc, seen=None):
            acc.in_flight += 1
            pending.add(self._spawn(self._shot(acc, name, seen)))

        def spent(acc):
            return paced and len(acc.recent) == MOST and acc.recent[0] > time.monotonic() - WITHIN

        def join(acc, seen=None):
            if acc not in used:
                used.append(acc)
            usable.append(acc)
            for n in range(1 if acc is not used[0] and any(a not in usable for a in used) or spent(acc) else burst):
                shoot(acc, None if n else seen)

        def more_to_come():
            return any(not spent(a) for a in usable) and next_at < until + interval / 2 and name.lower() not in self.over

        join(used[0], seen_at)
        while True:
            more = more_to_come()
            if not pending and not more:
                other = self._pick(name.lower(), by_hand) if len(refused) == 1 and not doubted else None
                if not other:
                    return *best, ()
                doubted = refused[:]
                join(other)
            gap = max(0.0, next_at - time.monotonic()) if more else None
            if pending:
                done, _ = await asyncio.wait(pending, timeout=gap, return_when=asyncio.FIRST_COMPLETED)
            else:
                done = await asyncio.sleep(gap, ())
            pending.difference_update(done)
            for task in done:
                acc, kind, detail = task.result()
                if kind == meta.WON:
                    return acc, kind, detail, doubted
                if kind in (meta.REJECTED, meta.LATER):
                    acc.strikes = errors[acc] = 0
                    later[acc] = later[acc] + 1 if kind == meta.LATER else 0
                    if kind == meta.LATER:
                        until = max(until, min(time.monotonic() + 1, latest))
                    if acc not in refused:
                        refused.append(acc)
                else:
                    errors[acc] += 1
                    if errors[acc] == 1:
                        self._log(f"{acc.label}: {detail}", "err")
                    if acc in usable:
                        if kind != meta.ERROR:
                            usable.remove(acc)
                            self._cool_down(acc, kind)
                        elif errors[acc] < 3 and not more_to_come():
                            shoot(acc)
                if kind in (meta.REJECTED, meta.LATER) or best[0] is None:
                    best = (acc, kind, detail)
            stuck = all(errors[a] >= max(2, burst) or later[a] > burst + 1 for a in usable)
            if stuck and (other := self._pick(name.lower(), by_hand)):
                join(other)
            if more and usable and time.monotonic() >= next_at:
                if paced:
                    interval = max(interval, min(0.3, 1.5 * interval))
                next_at = max(next_at + interval, time.monotonic())
                for _ in usable:
                    turn += 1
                    acc = usable[turn % len(usable)]
                    if acc.in_flight < 4 and not spent(acc):
                        shoot(acc)
                        break

    def _cool_down(self, acc, kind):
        if kind == meta.LOGIN:
            acc.tokens = None
            return
        self.cooldowns += 1
        acc.strikes += 1
        now = time.monotonic()
        acc.cool_until = now + min(3600, 90 * 2 ** (acc.strikes - 1))
        if now - self.limited_at < REST_ALL:
            self.rest_until = now + REST_ALL
        self.limited_at = now

    async def _settle(self, acc, name):
        """Use the profile page as proof that the name really arrived."""
        gave_up = self.holds(acc)
        acc.before, acc.name, acc.strikes = acc.name or "", name, 0
        shown = None
        try:
            for delay in VERIFY_DELAYS:
                await asyncio.sleep(delay)
                shown = await self.profile_name(acc.id) or shown
                if shown and shown.lower() == name.lower():
                    break
        except asyncio.CancelledError:
            shown = None
        old, acc.before = acc.before, None
        if shown and shown.lower() != name.lower():
            self.false_wins += 1
            acc.name = shown
            self.fakes.setdefault(name.lower(), {})[acc.id] = time.monotonic()
            return Result(meta.REJECTED, f"Meta said ok, but {acc.nick} still shows {shown}", acc)
        acc.sniped, acc.name_is_sure, acc.last_in_line_until = name, True, 0.0
        self._got_name(acc, old)
        self._save(acc)
        return Result(meta.WON, "", acc, bool(shown), gave_up)

    async def validate(self, name):
        """Ask Meta's own name check. None means no logged-in account could ask."""
        now = time.monotonic()
        for acc in sorted((a for a in self.accounts if a.tokens), key=lambda a: (a.cool_until > now, a.last_asked)):
            acc.last_asked = now
            body = meta.gql_form(acc.tokens, meta.VALIDATE_OP, acc.id) + meta.validate_variables(acc.id, name)
            start = time.perf_counter()
            try:
                async with acc.session.post(meta.API, data=body.encode(), timeout=aiohttp.ClientTimeout(total=8),
                                            headers=meta.gql_headers(acc.tokens, meta.VALIDATE_OP, acc.id)) as r:
                    status = meta.read_validation(await r.text(errors="replace"))
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                status = None
            self._note(name, f"name check with {acc.nick}", status or "no answer", start)
            if status:
                return status
        return None
