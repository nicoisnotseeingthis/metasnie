import os
import sys
import time
import collections
import json
import subprocess
import threading
import types

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_tk = types.ModuleType("tkinter")
_tk.__path__ = []

def _make_dummy(name):
    return type(name, (), {})

def _tk_getattr(name):
    if name in ("ttk", "filedialog", "messagebox"):
        full = f"tkinter.{name}"
        if full not in sys.modules:
            sub = types.ModuleType(full)
            sub.__getattr__ = lambda n: _make_dummy(n)
            sub.__path__ = []
            sys.modules[full] = sub
        return sys.modules[full]
    return _make_dummy(name)

_tk.__getattr__ = _tk_getattr
sys.modules["tkinter"] = _tk

import main as M

CFG = M.cfg_load()

if os.environ.get("WEBHOOK_URL"):
    CFG["webhook_url"] = os.environ["WEBHOOK_URL"]
    CFG["webhook_enabled"] = True

LIST = CFG.get("selected_list", "").replace("\\", "/")
CFG["selected_list"] = LIST

os.makedirs("lists", exist_ok=True)
os.makedirs("creds", exist_ok=True)
if os.environ.get("CREDS_JSON") and not os.path.exists(os.path.join("creds", "creds.json")):
    with open(os.path.join("creds", "creds.json"), "w") as _f:
        _f.write(os.environ["CREDS_JSON"])

if not LIST or not os.path.exists(LIST):
    print(f"[FATAL] list not found: {LIST}", flush=True)
    sys.exit(1)

NAMES = M.names_load(LIST)
if not NAMES:
    print("[FATAL] list is empty", flush=True)
    sys.exit(1)

MAX_RUNTIME = int(os.environ.get("MAX_RUNTIME", "0"))

_QUIET = {"taken", "timeout", "unknown"}


def log(msg, tag="info"):
    if tag in _QUIET:
        return
    print(f"[{time.strftime('%H:%M:%S')}] [{tag}] {msg}", flush=True)

_claim_seen = {}
_claim_lock = threading.Lock()


def _first_claim(name, window=20):
    now = time.time()
    with _claim_lock:
        if now - _claim_seen.get(name, 0) < window:
            return False
        _claim_seen[name] = now
        return True


def _hook_ready():
    return bool(CFG.get("webhook_enabled") and CFG.get("webhook_url"))


def send_claimed(name, acct=""):
    if not _hook_ready():
        return

    def _send():
        embed = {
            "title": f"Claimed  {name}",
            "url": M.profile_url(name),
            "color": M.HOOK_COLORS["claimed"],
            "fields": [{"name": "Account", "value": f"`{acct}`" if acct else "\u2014", "inline": True}],
        }
        img = M.fetch_profile_image(name)  # best-effort; a slow/failed fetch never blocks claiming
        if img:
            embed["thumbnail"] = {"url": img}
        M.hook_post(CFG["webhook_url"], embed, content="@everyone", ping=True)

    threading.Thread(target=_send, daemon=True).start()


REPORT_EVERY = float(os.environ.get("REPORT_HOURS") or CFG.get("report_hours", 4)) * 3600
STATS_FILE = os.path.join("state", "stats.json")
os.makedirs("state", exist_ok=True)

def _fresh_stats():
    return {"since": time.time(), "checks": 0, "runtime": 0.0, "runs": 0,
            "found": [], "claims": [], "attempts": 0, "throttled": 0, "false_pos": 0,
            "timeouts": 0}

try:
    with open(STATS_FILE) as _f:
        stats = {**_fresh_stats(), **json.load(_f)}
except Exception:
    stats = _fresh_stats()
stats["runs"] += 1

def save_stats():
    try:
        with open(STATS_FILE, "w") as f:
            json.dump(stats, f)
    except Exception:
        pass

def _top(names, cap=10):
    items = collections.Counter(names).most_common()
    if not items:
        return "\u2014"
    out = ", ".join(f"`{n}`" + (f" \u00d7{k}" if k > 1 else "") for n, k in items[:cap])
    extra = len(items) - cap
    return out + (f"  +{extra} more" if extra > 0 else "")


def build_report():
    hrs = max((time.time() - stats["since"]) / 3600, 0.01)
    cps = stats["checks"] / stats["runtime"] if stats["runtime"] > 0 else 0
    uniq = sorted(set(stats["found"]))
    claimed = stats["claims"]
    fields = [
        {"name": "Checks", "value": f"**{stats['checks']:,}**\n{cps:.0f}/s avg \u00b7 {len(NAMES):,} names", "inline": True},
        {"name": "Available", "value": f"**{len(uniq)}** confirmed\n{_top(uniq)}", "inline": True},
        {"name": "Claimed", "value": f"**{len(set(claimed))}** unique\n{_top(claimed)}", "inline": True},
        {"name": "Claims", "value": f"{stats['attempts']} shots \u00b7 {stats['throttled']} throttled \u00b7 {stats['false_pos']} false positives filtered", "inline": False},
    ]
    eng = globals().get("engine")
    if eng is not None:
        lat = sorted(eng._lat)
        if lat:
            p50, p95 = lat[len(lat) // 2] * 1000, lat[int(len(lat) * 0.95)] * 1000
            ans = max(stats["checks"] - stats["timeouts"], 0)
            tpct = 100 * stats["timeouts"] / max(stats["checks"], 1)
            fields.append({"name": "Speed", "value": f"p50 **{p50:.0f}ms** \u00b7 p95 {p95:.0f}ms\n{ans / max(stats['runtime'], 1):.0f}/s answered \u00b7 {tpct:.0f}% timeouts \u00b7 limit {eng._limit}", "inline": False})
        if M.CLAIM_LAT:
            cl = sorted(M.CLAIM_LAT)
            fields.append({"name": "Detect \u2192 claim", "value": f"median **{cl[len(cl) // 2]:.0f}ms** \u00b7 worst {cl[-1]:.0f}ms", "inline": False})
    return {
        "title": f"Update \u2014 last {hrs:.1f}h",
        "color": M.HOOK_COLORS["update"],
        "fields": fields,
        "footer": {"text": f"{stats['runs']} run(s)"},
    }


def post_report():
    embed = build_report()
    log(" | ".join(f"{f['name']}: {f['value']}".replace("\n", " ") for f in embed["fields"]), "report")
    if _hook_ready():
        M.hook_post(CFG["webhook_url"], embed)
    stats.clear(); stats.update(_fresh_stats()); stats["runs"] = 1
    save_stats()

_seen = {"checks": 0, "t": time.time(), "thr": 0, "fp": 0, "to": 0}

def flush_stats(final=False):
    eng = globals().get("engine")
    now = time.time()
    if eng is not None:
        stats["checks"] += max(eng._total_checks - _seen["checks"], 0)
        stats["timeouts"] += max(eng._timeouts - _seen["to"], 0)
        stats["throttled"] += max(eng._throttle_events - _seen["thr"], 0)
        stats["false_pos"] += max(eng._false_pos - _seen["fp"], 0)
        _seen.update(checks=eng._total_checks, thr=eng._throttle_events, fp=eng._false_pos, to=eng._timeouts)
    stats["runtime"] += now - _seen["t"]
    _seen["t"] = now
    save_stats()
    if not final and (now - stats["since"] >= REPORT_EVERY or os.environ.get("REPORT_NOW")):
        os.environ.pop("REPORT_NOW", None)
        post_report()

def _stats_thread():
    while True:
        time.sleep(60)
        flush_stats()

threading.Thread(target=_stats_thread, daemon=True).start()

_orig_change = M.MetaUsernameSniper.change

def _patched_change(self, name, retries=3, retry_delay=0.15):
    res = _orig_change(self, name, retries, retry_delay)
    stats["attempts"] += 1
    if res.get("success") and _first_claim(name):
        stats["claims"].append(name)
        acct = self.cred.get("username") or self.profile_id[:8]
        send_claimed(name, acct)
    return res

M.MetaUsernameSniper.change = _patched_change

last_stats = [0.0]

def on_stats(cycle, found, ms, cps, checked):
    now = time.time()
    if now - last_stats[0] > 2:
        eng = globals().get("engine")
        extra = f" | limit {eng._limit} | timeouts {eng._timeouts} ({eng._to_frac*100:.0f}%)" if eng else ""
        log(f"cycle {cycle} | found {found} | cps {cps:.0f} | checked {checked}{extra}", "stats")
        last_stats[0] = now

def on_status(s):
    log(f"status: {s}", "info")

def on_found(name):
    log(f"FOUND {name}", "available")
    stats["found"].append(name)

def on_snipe(name):
    log(f"SNIPE {name}", "snipe")
    M.snipe_claim(name, on_log=log)

log(
    f"loaded {len(NAMES)} names | snipe={CFG.get('snipe_mode', False)} | "
    f"webhook={CFG.get('webhook_enabled', False)}",
    "info",
)

M.refresh_account_usernames(on_log=log)

engine = M.Engine(CFG, log, on_status, on_found, on_stats, on_snipe)
_git_lock = threading.Lock()


_rn = {"n": 0, "timer": None}
_rn_lock = threading.Lock()


def _push_list():
    with _rn_lock:
        n, _rn["n"], _rn["timer"] = _rn["n"], 0, None
    with _git_lock:
        g = ["git", "-c", "user.name=bot", "-c", "user.email=bot@users.noreply.github.com"]
        try:
            subprocess.run(g + ["add", LIST], check=True, timeout=30)
            subprocess.run(g + ["commit", "-m", "update list"], check=True, timeout=30)
            if subprocess.run(g + ["pull", "--rebase", "origin", "main"], timeout=60).returncode:
                subprocess.run(g + ["rebase", "--abort"], timeout=30)
            subprocess.run(g + ["push", "origin", "HEAD:main"], check=True, timeout=60)
            log(f"list updated ({n} changes)", "info")
        except Exception as e:
            log(f"list update not pushed: {e}", "warn")


def on_rename(old, new):
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    with _rn_lock:
        _rn["n"] += 1
        if _rn["timer"] is None:
            _rn["timer"] = threading.Timer(120, _push_list)
            _rn["timer"].daemon = True
            _rn["timer"].start()


engine.on_rename = on_rename
engine.start()
if time.time() - stats["since"] >= REPORT_EVERY:
    flush_stats()

try:
    if MAX_RUNTIME > 0:
        log(f"running for max {MAX_RUNTIME}s", "info")
        time.sleep(MAX_RUNTIME)
        log("max runtime reached, stopping", "warn")
        engine.stop()
    else:
        while engine.running:
            time.sleep(1)
except KeyboardInterrupt:
    log("interrupted, stopping", "warn")
    engine.stop()
finally:
    time.sleep(2)
    flush_stats(final=True)
