import collections
import os
import time

from . import meta
from .storage import DamagedFile, path_of, read_json, read_names, rename_in_list, write_json

HOT_DAYS = 14
HOT_MAX = 80
HOT_SHARE = 0.25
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


class NameBook:
    """Which names to watch, which one to check next, and what past runs taught us about them."""

    def __init__(self, list_file, priority_file="", memory_file=None, clock=time.time):
        self.list_file, self.priority_file = list_file, priority_file
        self.memory_file = memory_file or path_of("state", "memory.json")
        self.wall = clock
        self.entries = {}
        self.moves, self.dead = {}, {}
        self.passes = 0
        self._all, self._hot, self._retry = [], collections.deque(), []
        self._i, self._credit, self.picked = 0, 0.0, 0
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
        for path in (self.list_file, self.priority_file):
            try:
                s = os.stat(path)
                out.append((s.st_mtime_ns, s.st_size))
            except OSError:
                out.append(None)
        return out

    def reload(self):
        """Pick up edits to the list files without a restart. Returns True when something changed."""
        stamp = self._file_stamp()
        if stamp == self._stamp:
            return False
        self._stamp = stamp
        self.priority = {n.lower() for n in read_names(self.priority_file)} if self.priority_file else set()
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
        cutoff = self.wall() - HOT_DAYS * 86400
        active = [(len(t), t[-1], k) for k, t in self.moves.items() if t and t[-1] > cutoff]
        learned = [k for _, _, k in sorted(active, reverse=True)[:HOT_MAX]]
        return [k for k in dict.fromkeys([*sorted(self.priority), *learned]) if k in self.entries]

    def arrange(self):
        self._all = list(self.entries.values())
        self._i = min(self._i, max(0, len(self._all) - 1))
        hot = [self.entries[k] for k in self.hot_keys() if k not in self.dead]
        self._hot = collections.deque(sorted(hot, key=lambda e: e.last))
        self._retry = [self.entries[k] for k, d in self.dead.items() if d.get("moving") and k in self.entries]

    @property
    def hot_count(self):
        return len(self._hot)

    def is_hot(self, entry):
        return entry in self._hot

    def hot_seconds(self, per_second):
        return max(HOT_GAP, len(self._hot) / (per_second * HOT_SHARE)) if self._hot and per_second else None

    def next(self, now):
        """Everyone gets a turn; names that move a lot get extra turns in between."""
        for e in self._retry:
            if not e.busy and now - e.last >= HOT_GAP and self.due(e.key):
                e.last = now
                return e
        self._credit = min(self._credit + HOT_SHARE, 2.0)
        for _ in range(len(self._hot) if self._credit >= 1 else 0):
            e = self._hot[0]
            self._hot.rotate(-1)
            if not e.busy and now - e.last >= HOT_GAP:
                self._credit -= 1
                e.last = now
                return e
        for _ in range(len(self._all)):
            e = self._all[self._i]
            self._i += 1
            self.picked += 1
            if self._i >= len(self._all):
                self._i = 0
                self.passes += 1
            if e.busy or (e.key in self.dead and now - e.last < DEAD_GAP):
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
        old = entry.name
        entry.rename(new)
        for path in (self.list_file, self.priority_file):
            if path and os.path.exists(path):
                rename_in_list(path, old, new)
        self._stamp = self._file_stamp()
        self.dead.pop(entry.key, None)
        self.moved(entry.key)
