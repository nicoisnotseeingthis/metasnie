import collections

OPEN, LIMITED, BLOCKED = "full speed", "limited", "blocked"

WINDOW = 240.0
MIN_RATE = 2.0
GROWTH = 0.004
OPEN_AGAIN = 100.0
START_SLOTS = 24


class Speed:
    """Finds out how much is allowed: everything until something pushes back, then just below that point."""

    def __init__(self, ceiling, now=0.0, timeout=1.5, cap=None, cut=0.6):
        self.ceiling, self.top, self.cap, self.cut = max(1, ceiling), cap, cap, cut
        self.floor = min(8, self.ceiling)
        self.slots = min(START_SLOTS, self.ceiling)
        self.timeout = timeout
        self.mode = OPEN
        self.rate = None
        self.good = None
        self.latency = 0.13
        self.resume_at = now
        self._growth = GROWTH
        self._start = self._next = self._last_cut = self._refill = now
        self._ok = self._lost = 0
        self._history = collections.deque()
        self._tests = []
        self._burst = 0
        self._test_from = None
        self.blocks = 0

    def ok(self, seconds):
        self._ok += 1
        self.latency += (seconds - self.latency) * 0.02

    def lost(self):
        self._lost += 1

    def wait(self, now, in_flight):
        """Seconds until another request may start, or None when every slot is busy."""
        if self.mode == BLOCKED:
            return max(0.0, self.resume_at - now)
        if in_flight >= self.slots:
            return None
        if self._burst or self.mode == OPEN and not self.cap:
            return 0.0
        return max(0.0, self._next - now)

    def started(self, now, count=1):
        if self._burst:
            self._burst = max(0, self._burst - count)
        elif self.mode == LIMITED:
            self._next = max(self._next, now - 1.0) + count / self.rate
        elif self.cap:
            self._next = max(self._next, now - 0.1) + count / self.cap

    def per_second(self):
        last = list(self._history)[-5:]
        return sum(ok for _, ok, _ in last) / len(last) if last else 0.0

    def answered(self, seconds, now):
        return sum(ok for t, ok, _ in list(self._history) if t > now - seconds) + self._ok

    def _since(self, start):
        rows = [r for r in self._history if r[0] > start]
        return sum(r[1] for r in rows), sum(r[2] for r in rows)

    def tick(self, now):
        ok, lost = self._ok, self._lost
        self._ok = self._lost = 0
        self._history.append((now, ok, lost))
        while self._history[0][0] <= now - WINDOW:
            self._history.popleft()
        if self.mode == OPEN:
            self._tick_open(now, ok, lost)
        elif self.mode == LIMITED and not self._testing(now):
            self._tick_limited(now)

    def _tick_open(self, now, ok, lost):
        if self.cap:
            self.cap = min(self.top, self.cap * (1 + GROWTH))
        if lost >= min(8, self.slots) and lost >= ok:
            self._slow_down(now)
        elif lost > 0.1 * (ok + lost) and ok + lost >= 10:
            self.slots = max(self.floor, int(self.slots * 0.9))
        elif ok:
            self.slots = min(self.ceiling, self.slots + 4)

    def _learn(self, now):
        self.good = max(MIN_RATE, 0.95 * self.answered(WINDOW, now) / WINDOW)

    def _pace(self, now, rate):
        self.mode = LIMITED
        self.slots = min(START_SLOTS, self.ceiling)
        self.rate = max(MIN_RATE, rate)
        self._last_cut = self._next = now

    def _slow_down(self, now):
        self._learn(now)
        self._refill = self._start + (int((now - self._start) // WINDOW) + 1) * WINDOW
        self._pace(now, self.good / 3)
        # Was that a real limit or just a hiccup? A small burst before the quota refills tells them apart.
        self._tests = [now + s for s in (4, 30, 120) if now + s < self._refill - 5]

    def _testing(self, now):
        if self._test_from is not None:
            if now < self._test_from + self.timeout + 1:
                return True
            ok, lost = self._since(self._test_from)
            self._test_from, self._burst = None, 0
            self._last_cut = self._next = now
            if ok >= 0.8 * self.slots and lost <= 0.1 * ok:
                self._open(START_SLOTS)
                return True
        elif self._tests and now >= self._tests[0]:
            self._tests.pop(0)
            self._test_from, self._burst = now, self.slots
            self._next = now + self.timeout + 1
            return True
        return False

    def _open(self, slots):
        self.mode, self.rate = OPEN, None
        self.slots = min(self.ceiling, max(self.floor, int(slots)))
        self._growth = GROWTH
        self._tests, self._burst, self._test_from = [], 0, None

    def _tick_limited(self, now):
        ok, lost = self._since(max(now - 5.0, self._last_cut - 0.5))
        if lost >= 3 and lost > 0.25 * (ok + lost):
            if now - self._last_cut < 4:
                return
            if self.rate > self.good * 1.05:
                self._learn(now)
                self._growth = max(self._growth / 2, 0.0002)
                self._refill = now + 60
            self._pace(now, self.rate * self.cut)
        elif ok and not lost:
            if self.rate < self.good:
                self.rate = min(self.good, self.rate * (1.2 if now >= self._refill else 1.02))
            else:
                self.rate *= 1 + self._growth
            if self.rate > OPEN_AGAIN:
                self._open(self.rate * self.latency * 1.2)

    def block(self, now):
        if self.mode != BLOCKED and self.cap:
            self.cap = max(self.top / 10, self.per_second() / 2)
        self.blocks += 1
        pause = min(300.0, 15.0 * 2 ** (self.blocks - 1))
        self.mode, self.resume_at = BLOCKED, now + pause
        self._tests, self._burst, self._test_from = [], 0, None
        return pause

    def unblock(self, now):
        self.blocks = 0
        if self.good is None:
            return self._open(START_SLOTS)
        self._refill = now
        self._growth = GROWTH
        self._pace(now, self.good / 3)
