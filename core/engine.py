import asyncio
import collections
import random
import secrets
import ssl
import time

import aiohttp

from . import config, meta
from .claims import NO_ACCOUNT, Claimer, wait_until
from .discord import Discord
from .lines import BREATHER, Lines
from .names import Entry, NameBook, locked_in
from .speed import BLOCKED, LIMITED, OPEN, Speed
from .storage import DamagedFile

ANNOUNCE_AGAIN = 12 * 3600
CARRY_ON_AFTER = 5
EXTRA_DIALS = 8
UNCONFIRMED_PER_MINUTE = 6
SANITY_EVERY = 30
LIVE = 5                    # seconds of answers that count as 'right now'
ASK_EVERY = 15              # one question about one of the names that Meta doesn't hand out
NO_ANSWER = "none"
ANSWERS = {meta.TAKEN: "taken", meta.FREE: "looks free", meta.RATE: "TOO MANY REQUESTS", meta.UNKNOWN: "strange answer",
           NO_ANSWER: "no answer"}
CLAIMABLE = ("SUCCESS", "OK_GENERIC")
CATCH_FAST = 900        # seconds, after that a name somebody waits for is looked at less often
WHY_NOT = {"ERROR_COLLISION": "taken", "ERROR_INVALID": "not a valid name", "ERROR_RESERVED": "reserved by Meta"}


class NoLine(Exception):
    """A new connection could not be opened."""


def short(seconds):
    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    return f"{seconds:.1f}s" if seconds < 100 else f"{seconds / 60:.0f}min"


def nobody():
    """A name that nobody has."""
    return "zq" + secrets.token_hex(5)


def tls_context():
    context = ssl.create_default_context()
    context.set_alpn_protocols(["http/1.1"])
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return context


class Engine:
    def __init__(self, cfg, emit, store=None, memory_file=None, trace=None):
        self.cfg, self._emit = cfg, emit
        self._store, self._memory_file = store, memory_file
        self.book = self.speed = self.dial = self.lines = self.claimer = self.discord = None
        self.running = self.paused = False
        self.found = self.claimed = self.renamed = 0
        self.checks = self.lost = self.blocks = 0
        self.latencies = collections.deque(maxlen=2000)
        self.answers, self.trace = collections.Counter(), trace
        self._tls = None
        self._session = None
        self._checks, self._decisions = set(), set()
        self._in_flight = self._dialing = 0
        self._slot = None
        self._run = None
        self._handling = set()
        self.catches, self._catching = {}, set()
        self._fires = collections.deque()
        self._picks = collections.deque(maxlen=31)
        self._announced = {}
        self._asked, self._ask_gap, self._ask_at = {}, ASK_EVERY, 0.0
        self._recent = collections.deque(maxlen=5)
        self._taken = collections.deque(maxlen=12)
        self._last_free = -1e9
        self._told_at = {}
        self._starved_at = -1e9
        self._mode = OPEN

    def emit(self, kind, **info):
        if kind == "login" and self.discord:
            self.discord.problem("Account login expired",
                                 f"`{info['contact']}` can't claim until you add a fresh fs token.")
        self._emit(kind, **info)

    def log(self, text, tag="info"):
        self._emit("log", text=text, tag=tag)

    # ---- life cycle

    async def open(self):
        self._slot = asyncio.Event()
        self._tls = tls_context()
        self.load_names()
        self.claimer = Claimer(self.cfg, self.emit, self._wanted, self._store, self._tls, self._locked)
        self.claimer.trace = self.trace
        self.discord = Discord(self.cfg, self.log, self.claimer.profile_image)
        await self.discord.start()
        await self.claimer.start()

    def _wanted(self):
        return self.book.entries if self.book else ()

    def _locked(self):
        return self.book.locked if self.book else locked_in(config.list_path(self.cfg, "locked_list"))

    def load_names(self):
        path = config.list_path(self.cfg)
        self.book = NameBook(path, config.list_path(self.cfg, "priority_list"), self._memory_file,
                             locked_file=config.list_path(self.cfg, "locked_list"))
        return len(self.book)

    def use_list(self, file):
        """Switches to another list while it's running."""
        self.cfg.update(config.choose(file))
        if self.book:
            self.book.use(config.list_path(self.cfg), config.list_path(self.cfg, "priority_list"))
            self._picks.clear()
            self.log(f"now using the list {config.list_name(self.cfg)}, {len(self.book)} names")
            self._emit("state")

    async def start(self):
        while self._run and not self._run.done():
            if self.running:
                return True
            await asyncio.wait([self._run])     # the last run is still finishing a claim
        if not self.load_names():
            self.log(f"no names to watch in {self.cfg.get('selected_list') or 'the selected list'}", "err")
            return False
        now, ceiling = asyncio.get_running_loop().time(), int(self.cfg["concurrency"])
        self._connect()
        self.speed = Speed(ceiling, now, self._seconds, self.cfg["max_per_second"])
        # Connections that can't be opened never reach Meta, so there is no need to back off much.
        self.dial = Speed(ceiling, now, self.lines.connect_seconds, cut=0.85)
        self._starved_at, self._mode = -1e9, OPEN
        self.running, self.paused = True, False
        self._in_flight = self._dialing = 0
        self._picks.clear()
        self._run = self._spawn(self._main(), set())
        hot, first = len(self.book.hot), len(self.book.first)
        self.log(f"watching {len(self.book)} names" + (f", {hot} of them extra closely" if hot else "")
                 + (f", {first} with priority" if first else ""))
        self._emit("state")
        return True

    def _connect(self):
        self._seconds, connect = float(self.cfg["timeout_total"]), float(self.cfg["timeout_connect"])
        self.lines = Lines(meta.HORIZON, meta.CHECK_HEADERS, self._tls, connect)
        self._proxies, self._turn, self._session = config.proxies(self.cfg), 0, None
        if self._proxies:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=600, keepalive_timeout=75, ssl=self._tls),
                headers=meta.CHECK_HEADERS, timeout=aiohttp.ClientTimeout(total=connect + self._seconds, connect=connect))

    async def _disconnect(self):
        self.lines.close()
        if self._session:
            await self._session.close()

    async def _main(self):
        clock = asyncio.ensure_future(self._keep_going(self._clock))
        try:
            await self._keep_going(self._pump)
            while self.running and (self._in_flight or self._handling):
                await asyncio.sleep(0.05)
        finally:
            self.running = False
            clock.cancel()
            for task in list(self._checks):
                task.cancel()
            await asyncio.gather(clock, *self._checks, return_exceptions=True)
            self._save_memory()
            if self._decisions:     # a claim may be going through right now, so let it finish and be reported
                _, late = await asyncio.wait(self._decisions, timeout=5)
                for task in late:
                    task.cancel()
                await asyncio.gather(*late, return_exceptions=True)
            await self._disconnect()
            self._save_memory()
            if self.trace:
                self.trace.flush()
            self.log("stopped")
            self._emit("state")

    async def _keep_going(self, work):
        """A problem nobody thought of must not end a run that should last for months."""
        while True:
            try:
                return await work()
            except Exception as e:
                self._tell(work.__name__, f"unexpected problem, carrying on: {e!r}")
                await asyncio.sleep(CARRY_ON_AFTER)

    async def stop(self):
        if self._run and not self._run.done():
            if self.running:
                self.running = False
                self._run.cancel()
            await asyncio.wait([self._run])

    async def close(self):
        for task in list(self._catching):
            task.cancel()
        await asyncio.gather(*self._catching, return_exceptions=True)
        await self.stop()
        if self.claimer:
            await self.claimer.close()
        if self.discord:
            await self.discord.close()

    def pause(self, on=True):
        self.paused = on
        self._emit("state")

    def _spawn(self, coro, group):
        def finished(task):
            group.discard(task)
            if not task.cancelled() and task.exception():
                self.log(f"unexpected problem: {task.exception()!r}", "err")
        task = asyncio.ensure_future(coro)
        group.add(task)
        task.add_done_callback(finished)
        return task

    def _save_memory(self):
        try:
            self.book.save()
        except OSError as e:
            self.log(f"could not save memory: {e}", "warn")

    async def _clock(self):
        loop, seconds = asyncio.get_running_loop(), 0
        while True:
            await asyncio.sleep(1)
            seconds += 1
            self.speed.tick(loop.time())
            self.dial.tick(loop.time())
            if self.paused or self.speed.mode == BLOCKED:
                self._picks.clear()
            else:
                self._picks.append(self.book.picked)
            self._watch_mode()
            if self.trace:
                self.trace.flush()
            if seconds % SANITY_EVERY == 1 % SANITY_EVERY and not self.paused and self.speed.mode != BLOCKED:
                self._spawn(self._look_for_a_wall(), self._checks)
            if loop.time() >= self._ask_at and not self.paused and self.speed.mode != BLOCKED:
                self._ask_at = loop.time() + self._ask_gap
                self._spawn(self._ask_if_released(), self._decisions)
            if seconds % 15 == 0:
                if self.book.reload():
                    self.log(f"list changed, now watching {len(self.book)} names")
                self._save_memory()
            if seconds % 300 == 0:
                self.book.arrange()

    def _watch_mode(self):
        before, self._mode = self._mode, self.speed.mode
        if self._mode == OPEN and asyncio.get_running_loop().time() - self._starved_at < 3:
            self._mode = LIMITED
        if self._mode == before:
            return
        if self._mode == LIMITED and before == OPEN:
            if self.speed.mode == LIMITED:
                self.log(f"Meta stopped answering, slowing down to about {self.speed.good:.0f} checks/s", "warn")
            else:
                self.log(f"this network allows only about {self.dial.good:.0f} new connections/s, checks are slower", "warn")
        elif self._mode == OPEN:
            self.log("back to full speed")
        self._emit("state")

    # ---- checking

    async def _pump(self):
        loop, speed = asyncio.get_running_loop(), self.speed
        while self.running:
            if self.paused:
                await asyncio.sleep(0.1)
                continue
            now = loop.time()
            wait = speed.wait(now, self._in_flight)
            if wait is None:
                self._slot.clear()
                await self._slot.wait()
                continue
            if wait > 0:
                await asyncio.sleep(min(wait, 0.5))
                continue
            if speed.mode == BLOCKED:
                await self._try_unblock()
                continue
            if not self.cfg.get("loop_mode", True) and self.book.passes:
                return
            line = None
            if not self._proxies:
                line, wait = self._pick_line(now)
                if wait != 0.0:     # no free line and no new one allowed yet
                    if self.dial.mode == LIMITED:
                        self._starved_at = now
                    self._slot.clear()
                    await wait_until(self._slot, min(wait or 0.5, 0.5))
                    continue
            entry = self.book.next(now)
            if entry is None:
                if line:
                    self.lines.give_back(line, used=False)
                await asyncio.sleep(0.05)
                continue
            speed.started(now)
            entry.busy = True
            self._in_flight += 1
            if not line:
                self._dialing += 1
            self._spawn(self._check(entry, line), self._checks)

    def _pick_line(self, now):
        """A line that had a breather, or else a few new ones, or else a tired one. Without any, says how long to wait."""
        line = self.lines.take(BREATHER)
        wait = 0.0 if line else self.dial.wait(now, self._dialing)
        if not line and (wait != 0.0 or self._dialing >= EXTRA_DIALS):
            line = self.lines.take()
        return line, 0.0 if line else wait

    async def _head(self, path, name, line=None):
        start = time.perf_counter()
        try:
            code, where = await self._send(path, line)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, NoLine):
            self._note(name, NO_ANSWER, "", start)
            raise
        status = meta.parse_status(code, where, name)
        self._note(name, status, f"HTTP {code} {where}", start)
        if status == meta.UNKNOWN:
            self._tell("reply", f"Meta sent a reply I don't recognise: HTTP {code} {where[:120]}")
        return status

    def _note(self, name, status, detail, start):
        self.answers[status] += 1
        if self.trace:
            self.trace.add(name, ANSWERS[status], detail, time.perf_counter() - start)

    async def _send(self, path, line):
        if self._proxies:
            self._turn += 1
            async with self._session.head(meta.HORIZON + path.decode(), allow_redirects=False,
                                          proxy=self._proxies[self._turn % len(self._proxies)]) as r:
                return r.status, r.headers.get("Location", "")
        return await self._ask(path, line)

    async def _ask(self, path, line):
        if line:
            try:
                return await self.lines.ask(line, path, self._seconds)
            except ConnectionError:     # it was closed while it was waiting for work
                pass
        return await self.lines.ask(await self._new_line(), path, self._seconds)

    async def _new_line(self):
        loop = asyncio.get_running_loop()
        start = loop.time()
        self.dial.started(start)
        try:
            line = await self.lines.dial()
        except (asyncio.TimeoutError, OSError) as e:
            self.dial.lost()
            if not isinstance(e, asyncio.TimeoutError):
                self._tell("connect", f"can't connect to Meta: {e}")
                await asyncio.sleep(0.25)
            raise NoLine from e
        self.dial.ok(loop.time() - start)
        return line

    def _tell(self, topic, text):
        """Warnings that could repeat many times a second are shown once a minute."""
        now = time.monotonic()
        if now - self._told_at.get(topic, -1e9) > 60:
            self._told_at[topic] = now
            self.log(text, "warn")

    async def _check(self, entry, line):
        loop = asyncio.get_running_loop()
        start, name = loop.time(), self.book.spelling(entry)
        try:
            status = await self._head(entry.path if name == entry.name else meta.profile_path(name).encode(), name, line)
            took = loop.time() - start
            self.checks += 1
            if status in (meta.TAKEN, meta.FREE):
                self.speed.ok(took)
                self.latencies.append(took)
                if name == entry.name:
                    self._judge(entry, status == meta.TAKEN, loop.time())
                elif status == meta.TAKEN:
                    self.book.try_soon(entry)
            elif status == meta.RATE:
                self._blocked("Meta says too many requests")
            else:
                self.speed.lost()
        except NoLine:
            self.checks += 1
            self.lost += 1
        except asyncio.TimeoutError:
            self.checks += 1
            self.lost += 1
            self.speed.lost()
        except (aiohttp.ClientError, OSError):
            self.lost += 1
            self.speed.lost()
            await asyncio.sleep(0.25)
        finally:
            entry.busy = False
            self._in_flight -= 1
            if not line:
                self._dialing -= 1
            self._slot.set()

    def _judge(self, entry, taken, now):
        if taken:
            if entry.state == meta.FREE or entry.key in self.book.dead:
                self.book.revive(entry.key)
                self.book.moved(entry.key)
                self._announced.pop(entry.key, None)
            self.claimer.seen_taken(entry.key)
            entry.state, entry.seen_taken = meta.TAKEN, now
            self._recent.append(now)
            self._taken.append(entry)
            return
        if self.speed.mode == BLOCKED or entry.key in self._handling or not self.book.due(entry.key):
            return
        if self.claimer.swapping(entry.key):
            return
        while self._fires and now - self._fires[0] > 60:
            self._fires.popleft()
        trusted = (len(self._recent) == 5 and now - self._recent[0] < 3 and now - self._last_free > 1
                   and len(self._fires) < UNCONFIRMED_PER_MINUTE)
        if trusted:
            self._fires.append(now)
        self._last_free = now
        self._recent.clear()
        self._handling.add(entry.key)
        entry.noticed = now - entry.seen_taken
        self._spawn(self._handle(entry, trusted, entry.state == meta.TAKEN, time.perf_counter()), self._decisions)

    # ---- deciding whether 'free' is real

    async def _probe(self, name):
        loop = asyncio.get_running_loop()
        start = loop.time()
        self.speed.started(start)
        self.checks += 1
        try:
            status = await self._head(meta.profile_path(name).encode(), name, self.lines.take())
        except asyncio.TimeoutError:
            self.speed.lost()
            self.lost += 1
            return None
        except (aiohttp.ClientError, OSError, NoLine):
            return None
        self.speed.ok(loop.time() - start)
        return status

    def _controls(self, skip=None):
        names = [e.name for e in dict.fromkeys(reversed(self._taken)) if e is not skip and e.state == meta.TAKEN]
        names += [a.name for a in self.claimer.accounts if a.name and a.login_ok]
        if len(names) < 2:
            others = [e.name for e in self.book.entries.values() if e is not skip and e.key not in self.book.dead]
            names += random.sample(others, min(2, len(others)))
        return list(dict.fromkeys(names))[:2]

    async def _is_real(self, entry):
        """Meta sometimes bounces every name. Two names that should be taken tell us if that's happening."""
        again, *controls = await asyncio.gather(self._probe(entry.name),
                                                *(self._probe(name) for name in self._controls(entry)))
        if controls and all(c == meta.FREE for c in controls):
            self._blocked("Meta is answering 'free' for every name")
            return False
        return again == meta.FREE and (meta.TAKEN in controls or not controls)

    async def _look_for_a_wall(self):
        """Meta can also hide that it's limiting us, by sending the page of a taken name for every name."""
        for _ in range(2):
            if await self._probe(nobody()) != meta.TAKEN:
                return
        self._blocked("Meta says 'taken' even for names that nobody has, so free names can't be seen")

    def _blocked(self, why):
        if self.speed.mode == BLOCKED:
            return
        self.blocks += 1
        pause = self.speed.block(asyncio.get_running_loop().time())
        self.log(f"{why}. Pausing checks for {pause:.0f}s", "warn")
        self._emit("state")

    async def _try_unblock(self):
        now = asyncio.get_running_loop().time()
        free, *answers = await asyncio.gather(*(self._probe(name) for name in (nobody(), *self._controls())))
        if meta.TAKEN in answers and free != meta.TAKEN:
            self.speed.unblock(now)
            self.log("Meta is answering normally again")
        else:
            pause = self.speed.block(now)
            self.log(f"still blocked, trying again in {pause:.0f}s", "warn")
            if self.speed.blocks == 4:
                self.discord.problem("Checks are blocked", "Meta has been blocking this connection for a few minutes. "
                                                           "Checks are paused and will resume by themselves.")
        self._emit("state")

    async def _find_case(self, entry):
        """Profile links are case-sensitive, so a name also looks free when its owner only changed the capitals."""
        variants = meta.case_variants(entry.name)
        for i in range(0, len(variants), 8):
            group = variants[i:i + 8]
            answers = await asyncio.gather(*(self._probe(v) for v in group))
            for variant, answer in zip(group, answers):
                if answer == meta.TAKEN:
                    return variant
        return None

    def _waiting(self):
        """Names that look free but aren't handed out, except the ones that dropped just now or that we gave up ourselves."""
        return [e for key in self.book.dead if (e := self.book.entries.get(key)) and key not in self.claimer.left
                and not self.book.just_freed(key)]

    async def _ask_if_released(self):
        """The name of a banned account has no page, so only Meta's own name check can tell when it's released."""
        names = [e for e in self._waiting() if e.key not in self._handling
                 and (self.book.due(e.key) or not self.book.dead[e.key].get("false_hope"))]
        if not names or not any(a.tokens for a in self.claimer.accounts):
            return
        entry = min(names, key=lambda e: self._asked.get(e.key, 0))
        self._asked[entry.key] = time.monotonic()
        status = await self.claimer.validate(entry.name)
        self._ask_gap = ASK_EVERY if status else min(2 * self._ask_gap, 900)
        dead = self.book.dead.get(entry.key)
        if not status or not dead or entry.key in self._handling:
            return
        if status not in CLAIMABLE:
            dead.pop("false_hope", None)
            return
        if not dead.get("false_hope"):
            dead.update(tries=0, false_hope=True)
            self.log(f"Meta says {entry.name} is available now, trying to claim it")
        self._handling.add(entry.key)
        await self._handle(entry, True, False, time.perf_counter(), released=True)

    async def _handle(self, entry, trusted, moved, seen_at, released=False):
        try:
            await self._decide(entry, trusted, moved, seen_at, released)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, DamagedFile) as e:
            self.log(f"{entry.name}: {type(e).__name__}: {e}", "err")
        finally:
            self._handling.discard(entry.key)

    async def _decide(self, entry, trusted, moved, seen_at, released):
        name, sniping = entry.name, bool(self.cfg.get("snipe_mode"))
        if not (trusted and sniping) and not await self._is_real(entry):
            return
        why, dead, guess = "", entry.key in self.book.dead, False
        holder = self.claimer.holder(entry.key)
        gone = holder and self._spawn(self.claimer.let_go(holder, entry.key), self._decisions)
        if holder and (self.claimer.just_won(holder) or not sniping) and not await gone:
            return
        if sniping and dead and not released and not self.book.just_freed(entry.key):
            status = await self.claimer.validate(name)
            if status not in CLAIMABLE and (status or not self.claimer.ready()):
                return await self._not_claimable(entry, moved, WHY_NOT.get(status, status) or "no account could ask")
            guess = not status
        if sniping:
            result = await self.claimer.claim(name, seen_at, None if moved or released else 0, gentle=dead and not released,
                                              patience=5.0 if moved else 60.0)
            if result.kind == meta.WON:
                return self._won(entry, result)
            if trusted and not await self._is_real(entry):
                return
            if holder and result.kind == NO_ACCOUNT and await gone:     # so that account can take it back itself
                result = await self.claimer.claim(name, seen_at)
                if result.kind == meta.WON:
                    return self._won(entry, result)
            why = result.detail
            if result.kind in (meta.REJECTED, meta.LATER) or guess:
                return await self._not_claimable(entry, moved, why)
        variant = await self._find_case(entry)
        if variant:
            return self._rename(entry, variant)
        status = await self.claimer.validate(name)
        if status and status not in CLAIMABLE:
            return await self._not_claimable(entry, moved, WHY_NOT.get(status, status), searched=True)
        known = sniping and entry.key in self.claimer.left      # nothing new if we gave it up ourselves
        if sniping and not known:
            self.claimer.skip(entry.key)
        self._set_aside(entry, moved)
        if not known:
            self._announce(entry, why)

    def _set_aside(self, entry, moved):
        entry.state = meta.FREE
        if moved:
            self.book.moved(entry.key)
        self.book.bury(entry.key, moved and entry.key not in self.claimer.left)

    async def _not_claimable(self, entry, moved, why, searched=False):
        if not searched and not self.book.just_freed(entry.key):
            variant = await self._find_case(entry)
            if variant:
                return self._rename(entry, variant)
        first = entry.key not in self.book.dead
        self._set_aside(entry, moved)
        if first:
            self.log(f"{entry.name} looks free but Meta won't hand it out ({why}). I'll keep retrying it quietly")

    def _rename(self, entry, variant):
        old = entry.name
        self.book.rename(entry, variant)
        entry.state = meta.TAKEN
        self.renamed += 1
        self.log(f"{old} is now written {variant}, list updated")
        self.discord.renamed(old, variant)
        self._emit("renamed", old=old, new=variant)

    def _won(self, entry, result):
        self.claimed += 1
        self.book.revive(entry.key)
        entry.state = meta.TAKEN
        self.log(self._report_win(entry.name, result, entry), "available")

    def _facts(self, entry):
        """How fast the checks are, for the message about a claim."""
        snap = self.snapshot()
        every = snap["hot_seconds" if entry in self.book.hot.names else "first_seconds" if entry in self.book.first.names
                     else "pass_seconds"]
        speed = f"**{snap['per_second']:.0f} names/s**"
        if snap["p50"]:
            speed += f"\nanswers in {snap['p50']:.0f}ms"
        if every:
            speed += f"\nthis name every {short(every)}"
        if entry.noticed < 1e8:
            yield "Noticed", f"at most **{short(entry.noticed)}**\nafter it got free"
        if snap["per_second"]:      # not known yet in the first second
            yield "Checking", speed

    def _report_win(self, name, result, entry=None):
        acc = result.account
        claim = f"{result.claim * 1000:.0f}ms"
        total = f"\n{result.took * 1000:.0f}ms in total after noticing" if result.took is not None else ""
        facts = [("Claiming", f"**{claim}** for the claim itself{total}"), *(self._facts(entry) if entry else ())]
        self.discord.claimed(name, acc.nick, acc.email, result.verified, result.gave_up, facts)
        self._emit("claimed", name=name, account=acc.label, nick=acc.nick, claim=result.claim, took=result.took,
                   gave_up=result.gave_up)
        text = f"CLAIMED {name} on {acc.label}"
        if result.gave_up:
            text += f", which gave up {result.gave_up} for it"
        if result.took is not None:
            text += f", {short(result.took)} after noticing that it's free"
        text += f", the claim itself took {claim}"
        return text + ("" if result.verified else " (profile page didn't load, so please double-check)")

    def _announce(self, entry, why):
        last = self._announced.get(entry.key, -1e9)
        if time.monotonic() - last < ANNOUNCE_AGAIN:
            return
        self._announced[entry.key] = time.monotonic()
        self.found += 1
        self.log(f"AVAILABLE {entry.name}" + (f" - not claimed: {why}" if why else ""), "available")
        self.discord.available(entry.name, why)
        self._emit("found", name=entry.name, why=why)

    # ---- things a person asks for

    async def quick_check(self, name):
        status = await self.claimer.validate(name)
        if status is None:
            return "can't check: no account is logged in", False
        if status not in CLAIMABLE:
            return f"{name}: {WHY_NOT.get(status, status)}", False
        if not self.cfg.get("snipe_mode"):
            return f"{name} is AVAILABLE", True
        return await self.claim_now(name), True

    async def claim_now(self, name, seconds=0.0, interval=0.1, only=None, once=False):
        rounds = 0 if once else int(seconds / interval) if seconds else None
        key = name.lower()
        busy = key in self._handling
        self._handling.add(key)     # or the watcher would take the name for another account in between
        try:
            result = await self.claimer.claim(name, None, rounds, interval if seconds else None, gentle=once,
                                              by_hand=only or True)
        finally:
            if not busy:
                self._handling.discard(key)
        if result.kind != meta.WON:
            return f"{name}: not claimed ({result.detail})"
        self.claimed += 1
        return self._report_win(name, result)

    async def change_name(self, acc, name):
        """Somebody picked the account, so a lock doesn't matter. Returns whether it worked, and what to say."""
        holder = self.claimer.holder(name.lower())
        if holder and (holder is not acc or acc.name == name):
            return False, f"{holder.nick} already has {holder.name}." + ("" if holder is acc else " Change that one first.")
        status = None if holder else await self.claimer.validate(name)
        if status and status not in CLAIMABLE:
            return False, f"Meta says {name} is {WHY_NOT.get(status, status)}."
        text = await self.claim_now(name, only=acc)
        return acc.name == name, text

    def catch(self, profile_id, name, dropped=False):
        """One account, or with None whichever can, gets a name as soon as it's free."""
        job = {"name": name, "id": profile_id, "at": time.time(), "looks": 0, "tries": 0, "says": "", "missed": 0, "end": None, "won": False,
               "dropped": dropped, "names": {a.id: a.name for a in self.claimer.accounts}}
        self.catches[name.lower()] = job
        job["task"] = self._spawn(self._catch(job), self._catching)
        return job

    async def move(self, giver, taker, new):
        """Gives a name to another of our accounts, which claims it the moment the first one has let go of it."""
        name = giver.name
        status = await self.claimer.validate(new)
        if status and status not in CLAIMABLE:
            return False, f"Meta says {new} is {WHY_NOT.get(status, status)}. Nothing was changed."
        key = name.lower()
        self._handling.add(key)
        self.claimer.reserved[taker.id] = name
        giving = asyncio.ensure_future(self.claim_now(new, only=giver))
        try:
            while giver.name != new and not giving.done():
                await asyncio.sleep(0.005)
            if giver.name == new:
                text = await self.claim_now(name, only=taker)
                await giving
            if giver.name != new:
                return False, f"{giver.nick} couldn't change to {new}, so nothing was moved. {await giving}"
            return (taker.name or "").lower() == key, text
        finally:
            self._handling.discard(key)
            self.claimer.reserved.pop(taker.id, None)

    def stop_catch(self, key):
        job = self.catches.get(key)
        if job:
            job["end"] = "stopped"
            job["task"].cancel()

    async def _catch(self, job):
        """Only looks until the name is free, because Meta limits an account that claims too much before that.
        Then it claims like for any other name, and a few more times while the name stays free."""
        name, key, claimer = job["name"], job["name"].lower(), self.claimer
        owner, began, one = claimer.holder(key), time.monotonic(), job["id"]
        asked = looked = tried = -1e9
        page, ask, looks, dropped, again = None, None, set(), job["dropped"], 0.0
        said, gone, firing = False, 0, None
        self._handling.add(key)     # nobody else here goes for it meanwhile
        if one:
            claimer.reserved[one] = name

        async def fire(once=False):
            shots = claimer.shots
            claimer.over.discard(key)
            says = await self.claim_now(name, only=acc, once=once)
            if claimer.shots > shots:
                job["says"] = says
                job["tries"] += claimer.shots - shots
        try:
            while True:
                acc = next((a for a in claimer.accounts if a.id == one), None)
                if one and not acc:
                    job["end"] = "that sniper isn't there any more"
                    return
                has = next((a for a in claimer.accounts if a is not owner and (a.name or "").lower() == key and a.before is None), None)
                if has:
                    job["won"] = not one or has is acc
                    job["end"], job["id"] = f"{has.nick} got it", has.id
                    return
                now = time.monotonic()
                fresh = now - began < CATCH_FAST
                if not ask and now - asked >= 5 and any(claimer.unable(a) is None for a in claimer.accounts):
                    asked, ask = now, asyncio.ensure_future(claimer.validate(name))
                if len(looks) < 12 and now - looked >= (0.02 if fresh else 0.1):
                    looked = now
                    looks.add(asyncio.ensure_future(self._probe(name)))
                for look in [x for x in looks if x.done()]:
                    looks.discard(look)
                    before, seen = page, look.result()
                    job["looks"] += 1
                    if seen in (meta.FREE, meta.TAKEN):
                        page = seen
                        dropped = dropped or before == meta.TAKEN and page == meta.FREE
                        gone = gone + 1 if page == meta.TAKEN else 0
                        if gone == 3 and again:     # the answer to a claim that worked can still be on its way
                            job["missed"] += 1
                            again = 0.0
                            claimer.over.add(key)
                if ask and ask.done():      # only when the answer changes, because it can say yes to a name nobody gets
                    before, said, ask = said, ask.result() in CLAIMABLE if ask.result() else said, None
                    dropped = dropped or said and not before
                if firing and firing.done():
                    firing, tried = firing.result(), time.monotonic()
                if firing:
                    pass
                elif dropped:
                    dropped, again = False, 1.0
                    firing = asyncio.ensure_future(fire())
                elif again and (page == meta.FREE or said) and now - tried >= again:
                    again = min(60.0, 2 * again)
                    firing = asyncio.ensure_future(fire(once=True))
                await asyncio.sleep(0.005)
        finally:
            claimer.over.discard(key)
            for task in (ask, firing, *looks):
                if task:
                    task.cancel()
            self._handling.discard(key)
            claimer.reserved.pop(one, None)
            self.catches.pop(key, None)
            self._emit("state")

    async def self_test(self):
        """Tries everything once without claiming or posting anything. Yields (ok, text) lines."""
        await self.open()
        try:
            names = [e.name for e in self.book.entries.values()]
            yield bool(names), f"{len(names)} names in {self.cfg['selected_list']}, {len(self.book.hot)} active ones"
            for acc in self.claimer.accounts:
                why = self.claimer.blocker(acc)
                if acc.login_ok:
                    why = f"logged in, but {why}, so it won't be used to claim" if why else "logged in and ready to claim"
                yield acc.login_ok is True, f"{acc.label}: {why}"
            if not self.claimer.accounts:
                yield True, "no accounts added, so names can be spotted but not claimed"
            async for line in self._test_checks(names):
                yield line
            if any(a.tokens for a in self.claimer.accounts):
                status = await self.claimer.validate(nobody())
                yield status in CLAIMABLE, f"Meta's own name check answers {status or 'nothing'}"
            if self.cfg.get("webhook_enabled"):
                yield await self.discord.exists(), "Discord webhook"
        finally:
            await self.close()

    async def _test_checks(self, names):
        self._connect()
        self._seconds = self.lines.connect_seconds = 5.0
        self.dial = Speed(8, asyncio.get_running_loop().time())
        try:
            tests = [(n, meta.TAKEN) for n in random.sample(names, min(10, len(names)))]
            tests.append((nobody(), meta.FREE))
            right, took = 0, []
            for name, expected in tests:
                start = time.perf_counter()
                try:
                    right += await self._head(meta.profile_path(name).encode(), name, self.lines.take()) == expected
                    took.append((time.perf_counter() - start) * 1000)
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError, NoLine):
                    pass
                await asyncio.sleep(BREATHER)
            text = f"{right} of {len(tests)} test checks gave the expected answer"
            yield right >= 0.7 * len(tests), text + (f", {sorted(took)[len(took) // 2]:.0f}ms each" if took else "")
            if took and not self._proxies:
                closed = self.lines.opened - 1
                yield True, (f"Meta closed {closed} of {len(tests)} connections, so runs on GitHub can still slow down"
                             if closed else "Meta keeps connections open, so runs on GitHub should no longer slow down")
        finally:
            await self._disconnect()

    async def look(self, names):
        """Says in plain words what Meta and the tool think about a few names. Claims nothing."""
        await self.open()
        self._connect()
        self._seconds = self.lines.connect_seconds = 5.0
        self.speed = self.dial = Speed(8, asyncio.get_running_loop().time())
        try:
            yield {meta.FREE: "Meta answers this machine normally.",
                   meta.TAKEN: "Meta is limiting this machine: it says 'taken' even for a name that nobody has.",
                   meta.RATE: "Meta is limiting this machine: too many requests.",
                   }.get(await self._probe(nobody()), "Meta gives this machine no clear answer right now.")
            for name in names:
                spelling, verdict, doing = await self.explain(name)
                yield f"\n{spelling}: {verdict}"
                yield f"   {doing}"
        finally:
            await self._disconnect()
            await self.close()

    async def _verdict(self, name):
        page, says = await self._probe(name), await self.claimer.validate(name)
        shown = ANSWERS[page or NO_ANSWER]
        if page == meta.FREE:
            variant = await self._find_case(Entry(name))
            if variant:
                return f"taken, its owner writes it {variant}"
        if says in CLAIMABLE:
            return "AVAILABLE" if page == meta.FREE else f"Meta's own name check says it's free, but its page says: {shown}"
        if page != meta.FREE:
            return shown
        if says is None:
            return "its page looks free, but no account is logged in to ask Meta's own name check"
        return f"its page looks free, but Meta's own name check says: {WHY_NOT.get(says, says)}. So nobody can claim it right now"

    def _what_we_do(self, key, entry):
        holder = self.claimer.holder(key)
        if holder:
            return f"{holder.nick} has it."
        if not entry:
            return "It's not on your list, so the tool doesn't watch it."
        dead = self.book.dead.get(key)
        if not dead:
            return "It's on your list and gets checked all the time."
        since, again = (time.strftime("%b %d %H:%M", time.localtime(dead[k])) for k in ("since", "next"))
        waiting = self._waiting()
        if entry in waiting and not dead.get("false_hope"):
            return (f"It's on your list. Nobody has it since {since} or longer, but Meta hasn't released it. The tool asks Meta "
                    f"about it every {short(ASK_EVERY * len(waiting))} and claims it when it's released.")
        return f"It's on your list. The tool couldn't get it {dead['tries']} times since {since} and tries again after {again}."

    async def explain(self, name):
        entry = self.book.entries.get(name.lower())
        spelling = entry.name if entry else name
        return spelling, await self._verdict(spelling), self._what_we_do(name.lower(), entry)

    def set_speed(self, per_second):
        self.cfg["max_per_second"] = per_second
        if self.speed:
            self.speed.top = self.speed.cap = per_second

    # ---- numbers for the screen and the reports

    def snapshot(self):
        lately = list(self.latencies)
        lat = sorted(lately)
        answers = self.speed.answered(LIVE, time.monotonic()) if self.speed and self.running else 0
        live = sorted(lately[-answers:]) if answers else []
        book, per_second = self.book, self.speed.per_second() if self.speed and self.running else 0.0
        shots = sorted(self.claimer.first_shot_ms) if self.claimer else []
        often = book.seconds(per_second) if book else (None, None)
        return {
            "running": self.running, "paused": self.paused,
            "mode": BLOCKED if self.speed and self.speed.mode == BLOCKED else self._mode,
            "lines": len(self.lines) if self.lines else 0, "opened": self.lines.opened if self.lines else 0,
            "per_second": per_second,
            "pass_seconds": self._pass_seconds() if self.running else None,
            "hot_seconds": often[0], "first_seconds": often[1], "first": len(book.first) if book else 0,
            "names": len(book) if book else 0, "hot": len(book.hot) if book else 0,
            "dead": len(book.dead) if book else 0, "passes": book.passes if book else 0,
            "checks": self.checks, "lost": self.lost, "blocks": self.blocks,
            "answers": dict(self.answers), "too_many": self.answers[meta.RATE],
            "refused": [book.entries[k].name for k in book.dead if k in book.entries] if book else [],
            "found": self.found, "claimed": self.claimed, "renamed": self.renamed,
            "p50": lat[len(lat) // 2] * 1000 if lat else None,
            "live": [x * 1000 for x in (live[len(live) // 2], live[0], live[-1])] if live else None,
            "p95": lat[int(len(lat) * 0.95)] * 1000 if lat else None,
            "shots": self.claimer.shots if self.claimer else 0,
            "cooldowns": self.claimer.cooldowns if self.claimer else 0,
            "false_wins": self.claimer.false_wins if self.claimer else 0,
            "react_ms": shots[len(shots) // 2] if shots else None,
            "accounts": [{"id": a.id, "number": a.number, "nick": a.nick, "contact": a.contact, "name": a.name,
                          "status": self.claimer.status(a), "enabled": a.enabled, "email": a.email, "since": a.since,
                          "login_ok": a.login_ok}
                         for a in self.claimer.accounts] if self.claimer else [],
        }

    def _pass_seconds(self):
        done = self._picks[-1] - self._picks[0] if len(self._picks) > 2 else 0
        return len(self.book) * (len(self._picks) - 1) / done if done else None
