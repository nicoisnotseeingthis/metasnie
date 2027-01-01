import collections
import os
import time

from . import meta
from .storage import DamagedFile, path_of, read_json, read_names, rename_in_list, write_json

HOT_DAYS = 14
ONCE_DAYS = 2               # a name that moved only once isn't active for longer than this
HOT_MAX = 80
HOT_SHARE = 0.15            # of all checks, for the names that change hands a lot
HICCUP = 5                  # more names than this in one minute is Meta answering wrong, not people moving
FIRST_SHARE = 0.85          # of all checks, for the names on the priority list
HOT_GAP = 0.25
DEAD_GAP = 60.0
RETRY = (60, 300, 900, 3600, 3 * 3600, 6 * 3600)
RETRY_MOVED = (2, 4, 8, 15, 30, 60, 120, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600)


class Entry:
    __slots__ = ("name", "key", "path", "busy", "last", "state", "seen_taken", "noticed", "turn")

    def __init__(self, name):
        self.key = name.lower()
        self.busy = False
        self.last = -1e9
        self.state = None
        self.turn = 0
        self.seen_taken = -1e9
        self.noticed = 1e9
        self.rename(name)

    def rename(self, name):
        self.name = name
        self.path = meta.profile_path(name).encode()


def locked_in(path):
    """Accounts, or the names on them, that must stay as they are."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            return {line.strip().lower() for line in f} - {""}
    except OSError:
        return set()


class ExtraTurns:
    """Names that are checked more often than the rest, as long as that takes at most this share of all checks."""

    def __init__(self, share):
        self.share, self.credit, self.names = share, 0.0, collections.deque()

    def __len__(self):
        return len(self.names)

    def seconds(self, per_second):
        return max(HOT_GAP, len(self) / (per_second * self.share)) if self.names and per_second else None

    def next(self, now):
        self.credit = min(self.credit + self.share, 2.0)
        for _ in range(len(self) if self.credit >= 1 else 0):
            e = self.names[0]
            self.names.rotate(-1)
            if not e.busy and now - e.last >= HOT_GAP:
                self.credit -= 1
                return e


class NameBook:
    """Which names to watch, which one to check next, and what past runs taught us about them."""

    def __init__(self, list_file, priority_file="", memory_file=None, clock=time.time, locked_file=""):
        self.list_file, self.priority_file, self.locked_file = list_file, priority_file, locked_file
        self.memory_file = memory_file or path_of("state", "memory.json")
        self.wall = clock
        self.entries = {}
        self.moves, self.dead = {}, {}
        self.passes = 0
        self.hot, self.first = ExtraTurns(HOT_SHARE), ExtraTurns(FIRST_SHARE)
        self._all, self._retry = [], []
        self._i = self.picked = 0
        self._pass_began, self._pass_took = None, 0.0
        self._stamp = None
        self._dirty = False
        self._read_memory()
        self.reload()

    def __len__(self):
        return len(self.entries)

    def _read_memory(self):
        try:
            data = read_json(self.memory_file, {})
        except DamagedFile:
            data = {}
        cutoff = self.wall() - HOT_DAYS * 86400
        for key, times in (data.get("moves") or {}).items():
            times = [t for t in times if t > cutoff]
            if times:
                self.moves[key] = times
        self.dead = {k: v for k, v in (data.get("dead") or {}).items() if {"since", "tries", "next"} <= set(v)}

    def save(self):
        if self._dirty:
            write_json(self.memory_file, {"moves": self.moves, "dead": self.dead})
            self._dirty = False

    def _file_stamp(self):
        out = []
        for path in (self.list_file, self.priority_file, self.locked_file):
            try:
                s = os.stat(path)
                out.append((s.st_mtime_ns, s.st_size))
            except OSError:
                out.append(None)
        return out

    def use(self, list_file, priority_file):
        self.list_file, self.priority_file, self._stamp = list_file, priority_file, None
        self.reload()

    def reload(self):
        """Pick up edits to the list files without a restart. Returns True when something changed."""
        stamp = self._file_stamp()
        if stamp == self._stamp:
            return False
        self._stamp = stamp
        self.priority = {n.lower() for n in read_names(self.priority_file)} if self.priority_file else set()
        self.locked = locked_in(self.locked_file)
        names = read_names(self.list_file)
        known = {n.lower() for n in names}
        names += [n for n in (read_names(self.priority_file) if self.priority_file else []) if n.lower() not in known]
        fresh = {}
        for name in names:
            key = name.lower()
            entry = self.entries.get(key) or Entry(name)
            if entry.name != name:
                entry.rename(name)
            fresh[key] = entry
        self.entries = fresh
        self.arrange()
        return True

    def hot_keys(self):
        now, minutes = self.wall(), collections.Counter(t // 60 for times in self.moves.values() for t in times)
        active = []
        for k, times in self.moves.items():
            t = [x for x in times if minutes[x // 60] <= HICCUP and x > now - HOT_DAYS * 86400]
            if len(t) > 1 or t and t[0] > now - ONCE_DAYS * 86400:
                active.append((len(t), t[-1], k))
        return [k for _, _, k in sorted(active, reverse=True)[:HOT_MAX] if k in self.entries]

    def arrange(self):
        self._all = list(self.entries.values())
        self._i = min(self._i, max(0, len(self._all) - 1))
        hot = set(self.hot_keys())
        for group, keys in ((self.hot, hot), (self.first, self.priority - hot)):
            names = [self.entries[k] for k in keys if k in self.entries and k not in self.dead]
            group.names = collections.deque(sorted(names, key=lambda e: e.last))
        self._extra = hot | self.priority
        self._retry = [self.entries[k] for k, d in self.dead.items() if d.get("moving") and k in self.entries]

    def seconds(self, per_second):
        """How often an active name and a priority name get their turn."""
        hot = self.hot.seconds(per_second)
        return hot, self.first.seconds(per_second - (len(self.hot) / hot if hot else 0))

    def next(self, now):
        """Everyone gets a turn; names that move a lot or have priority get extra turns in between."""
        for e in self._retry:
            if not e.busy and now - e.last >= HOT_GAP and self.due(e.key):
                e.last = now
                return e
        e = self.hot.next(now) or self.first.next(now)
        if e:
            e.last = now
            return e
        for _ in range(len(self._all)):
            e = self._all[self._i]
            self._i += 1
            self.picked += 1
            if self._i >= len(self._all):
                self._i = 0
                self.passes += 1
                self._pass_took, self._pass_began = now - (self._pass_began or now), now
            ago = now - e.last
            if e.busy or (e.key in self.dead and ago < DEAD_GAP) or (e.key in self._extra and ago < self._pass_took / 2):
                continue
            e.last = now
            return e
        return None

    def moved(self, key):
        self.moves[key] = [*self.moves.get(key, []), round(self.wall())][-10:]
        self._dirty = True
        self.arrange()

    def bury(self, key, was_moving=False):
        """The name looks free but Meta won't hand it out. Try again later, less and less often."""
        d = self.dead.get(key) or {"since": round(self.wall()), "tries": 0, "next": 0, "moving": was_moving}
        steps = RETRY_MOVED if d.get("moving") else RETRY
        d["next"] = round(self.wall() + steps[min(d["tries"], len(steps) - 1)])
        d["last"] = round(self.wall())
        d["tries"] += 1
        new = key not in self.dead
        self.dead[key] = d
        self._dirty = True
        if new:
            self.arrange()

    def revive(self, key):
        if self.dead.pop(key, None):
            self._dirty = True
            self.arrange()

    def just_freed(self, key):
        """True while a name that was freed a moment ago is still in its quick first retries."""
        d = self.dead.get(key)
        return bool(d and d.get("moving") and d["next"] - d.get("last", d["since"]) < 300)

    def due(self, key):
        d = self.dead.get(key)
        return d is None or self.wall() >= d["next"]

    def spelling(self, entry):
        """While a dead name waits for its next try, see if somebody took it in other capitals."""
        if self.due(entry.key):
            return entry.name
        entry.turn = (entry.turn + 1) % 4
        return (entry.name, entry.key, entry.key.capitalize(), entry.key.upper())[entry.turn]

    def try_soon(self, entry):
        if entry.key in self.dead:
            self.dead[entry.key].update(next=0, moving=False)
            entry.last = -1e9

    def rename(self, entry, new):
        old, known = entry.name, entry.state is not None or entry.key in self.dead
        entry.rename(new)
        for path in (self.list_file, self.priority_file):
            if path and os.path.exists(path):
                rename_in_list(path, old, new)
        self._stamp = self._file_stamp()
        self.dead.pop(entry.key, None)
        if known:       # otherwise the list just had other capitals, nobody did anything
            self.moved(entry.key)
        else:
            self.arrange()
