import collections
import time

from .discord import COLORS
from .engine import ANSWERS
from .meta import UNKNOWN
from .speed import BLOCKED, LIMITED
from .storage import DamagedFile, path_of, read_json, write_json

COUNTERS = {"checks": "checks", "timeouts": "lost", "attempts": "shots", "throttled": "cooldowns",
            "false_pos": "false_wins", "renamed": "renamed", "too_many": "too_many"}


def duration(seconds):
    if seconds is None:
        return "\u2014"
    if seconds < 10:
        return f"{seconds:.1f}s" if seconds >= 1 else f"{seconds:.2f}s"
    if seconds < 100:
        return f"{seconds:.0f}s"
    if seconds < 6000:
        return f"{seconds / 60:.0f}min"
    return f"{seconds / 3600:.1f}h"


def status_line(snap):
    parts = [f"{snap['per_second']:.0f} checks/s" + (f" of {snap['p50']:.0f}ms" if snap.get("p50") else ""),
             f"whole list every {duration(snap['pass_seconds'])}"]
    if snap["hot"]:
        parts.append(f"{snap['hot']} active names every {duration(snap['hot_seconds'])}")
    if snap["first"]:
        parts.append(f"{snap['first']} priority names every {duration(snap['first_seconds'])}")
    parts += ["paused" if snap["paused"] else snap["mode"],
              f"{100 * snap['lost'] / max(1, snap['checks']):.1f}% lost",
              f"found {snap['found']}", f"claimed {snap['claimed']}"]
    return " | ".join(parts)


def answers_line(answers):
    """How Meta answered, so a limit is easy to see."""
    shown = [k for k in ANSWERS if k != UNKNOWN or answers.get(k)]
    return "answers: " + ", ".join(f"{answers.get(k, 0):,} {ANSWERS[k].lower().replace('looks', 'look')}" for k in shown)


def _top(names, cap=10):
    items = collections.Counter(names).most_common()
    text = ", ".join(f"`{n}`" + (f" \u00d7{k}" if k > 1 else "") for n, k in items[:cap])
    return (text + (f"  +{len(items) - cap} more" if len(items) > cap else "")) or "\u2014"


class Stats:
    """Totals since the last report, kept on disk so one report can cover several runs."""

    def __init__(self, path=None, clock=time.time):
        self.path, self.wall = path or path_of("state", "stats.json"), clock
        self._seen = {}
        self.data = self._fresh()
        try:
            old = read_json(self.path, {})
            if isinstance(old, dict):
                self.data.update({k: v for k, v in old.items() if isinstance(v, type(self.data.get(k)))
                                  or isinstance(v, (int, float)) and isinstance(self.data.get(k), (int, float))})
        except DamagedFile:
            pass
        self.data["runs"] += 1

    def _fresh(self):
        return {"since": self.wall(), "checks": 0, "timeouts": 0, "runtime": 0.0, "limited": 0.0, "blocked": 0.0,
                "runs": 0, "found": [], "claims": [], "attempts": 0, "throttled": 0, "false_pos": 0, "renamed": 0,
                "too_many": 0}

    def add(self, snap, seconds):
        for key, source in COUNTERS.items():
            self.data[key] += max(0, snap[source] - self._seen.get(source, 0))
            self._seen[source] = snap[source]
        self.data["runtime"] += seconds
        if snap["mode"] in (LIMITED, BLOCKED):
            self.data["limited" if snap["mode"] == LIMITED else "blocked"] += seconds

    def save(self):
        write_json(self.path, self.data)

    def reset(self):
        self.data = {**self._fresh(), "runs": 1}
        self.save()

    def due(self, hours):
        return self.wall() - self.data["since"] >= hours * 3600

    def embed(self, snap, who="contact"):
        d = self.data
        age = max(self.wall() - d["since"], d["runtime"], 1.0)
        ran = max(d["runtime"], 1.0)
        speed = f"whole list every **{duration(snap['pass_seconds'])}**"
        if snap["hot"]:
            speed += f"\n{snap['hot']} active names every **{duration(snap['hot_seconds'])}**"
        if snap["first"]:
            speed += f"\n{snap['first']} priority names every **{duration(snap['first_seconds'])}**"
        link = f"limited {100 * d['limited'] / ran:.0f}% of the time"
        if d["blocked"] >= 1:
            link += f" \u00b7 blocked {100 * d['blocked'] / ran:.0f}%"
        if snap["p50"] is not None:
            link += f"\nanswers in {snap['p50']:.0f}ms \u00b7 slowest 5% over {snap['p95']:.0f}ms"
        link += f" \u00b7 {100 * d['timeouts'] / max(1, d['checks']):.1f}% lost"
        link += f"\n'too many requests' from Meta: {d['too_many']:,}"
        claims = f"{d['attempts']} tries \u00b7 {d['throttled']} cooldowns \u00b7 {d['false_pos']} fake successes caught"
        if snap["react_ms"] is not None:
            claims += f"\nfirst try {snap['react_ms']:.0f}ms after spotting a name"
        fields = [
            ("Checks", f"**{d['checks']:,}**\n{d['checks'] / ran:.0f}/s \u00b7 {snap['names']:,} names", True),
            ("Online", f"**{100 * d['runtime'] / age:.0f}%** of the time\n{d['runs']} run(s)", True),
            ("Speed now", speed, True),
            ("Claimed", f"**{len(set(d['claims']))}**\n{_top(d['claims'])}", True),
            ("Available, not claimed", f"**{len(set(d['found']))}**\n{_top(d['found'])}", True),
            ("Capitalisation fixes", f"**{d['renamed']}**", True),
            ("Waiting for Meta to release them", f"**{len(snap['refused'])}**\n{_top(snap['refused'])}", False),
            ("Connection", link, False),
            ("Claiming", claims, False),
        ]
        if snap["accounts"]:
            rows = [f"{a[who]}: `{a['name'] or a['id'][:8]}` {a['status']}" for a in snap["accounts"]]
            fields.append(("Accounts", "\n".join(rows)[:1000], False))
        return {"title": f"Update \u2014 last {duration(age)}", "color": COLORS["update"],
                "fields": [{"name": n, "value": v, "inline": i} for n, v, i in fields]}
