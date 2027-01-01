import os

from .storage import path_of, read_json, write_json

CONFIG = path_of("checker_config.json")
SECRETS = path_of("secrets.json")
SECRET_KEYS = ("webhook_url", "bot_token", "github_token")

DEFAULTS = {
    "concurrency": 64,
    "max_per_second": 500,
    "timeout_total": 1.5,
    "timeout_connect": 3.0,
    "loop_mode": True,
    "snipe_mode": False,
    "protect_names": False,
    "snipe_burst": 3,
    "snipe_rounds": 12,
    "snipe_interval": 0.05,
    "selected_list": "lists/text_content.txt",
    "priority_list": "lists/priority.txt",
    "locked_list": "lists/locked.txt",
    "proxies": "",
    "copy_clipboard": True,
    "sound_alert": True,
    "webhook_enabled": False,
    "webhook_url": "",
    "bot_token": "",
    "github_token": "",
    "panel_channel": "",
    "paused": False,
    "webhook_template": "",
    "report_hours": 4,
    "theme_hue": 270,
    "theme_sat": 0.92,
    "opacity": 1.0,
    "preset": "Purple",
}


def _number(cfg, key, low, high, cast):
    try:
        cfg[key] = min(high, max(low, cast(cfg[key])))
    except (TypeError, ValueError):
        cfg[key] = DEFAULTS[key]


def tidy(cfg):
    for key in ("selected_list", "priority_list", "locked_list"):
        cfg[key] = str(cfg.get(key) or "").replace("\\", "/")
    cfg["panel_channel"] = "".join(c for c in str(cfg.get("panel_channel") or "") if c.isdigit())
    _number(cfg, "concurrency", 1, 512, int)
    _number(cfg, "max_per_second", 1, 5000, int)
    _number(cfg, "timeout_total", 0.3, 30.0, float)
    _number(cfg, "timeout_connect", 0.1, 30.0, float)
    _number(cfg, "snipe_burst", 1, 5, int)
    _number(cfg, "snipe_rounds", 0, 100, int)
    _number(cfg, "snipe_interval", 0.02, 5.0, float)
    _number(cfg, "report_hours", 0.1, 168.0, float)
    return cfg


def load(env=os.environ):
    cfg = {**DEFAULTS, **read_json(CONFIG, {}), **read_json(SECRETS, {})}
    if env.get("WEBHOOK_URL"):
        cfg["webhook_url"], cfg["webhook_enabled"] = env["WEBHOOK_URL"].strip(), True
    if env.get("REPORT_HOURS"):
        cfg["report_hours"] = env["REPORT_HOURS"]
    if env.get("PROXIES"):
        cfg["proxies"] = env["PROXIES"]
    return tidy(cfg)


def save(cfg):
    write_json(CONFIG, {k: v for k, v in cfg.items() if k not in SECRET_KEYS})
    write_json(SECRETS, {k: cfg.get(k, "") for k in SECRET_KEYS}, private=True)


def list_path(cfg, key="selected_list"):
    name = cfg.get(key) or ""
    return name if os.path.isabs(name) else path_of(*name.split("/")) if name else ""


def lists(cfg):
    """What each list is called -> its file. Every text file in the folder is one, and each has its own priority names."""
    main = DEFAULTS["selected_list"]
    try:
        files = sorted(f for f in os.listdir(path_of("lists")) if f.endswith(".txt") and f not in ("priority.txt", "locked.txt"))
    except FileNotFoundError:
        files = []
    found = {"main": main, **{f[:-4]: f"lists/{f}" for f in files if f"lists/{f}" != main}}
    if main != cfg["selected_list"] and not os.path.exists(path_of(*main.split("/"))):
        del found["main"]
    return found


def list_name(cfg):
    return next((name for name, file in lists(cfg).items() if file == cfg["selected_list"]), os.path.basename(cfg["selected_list"]))


def choose(file):
    """The settings that make the tool use this list."""
    own = file.replace("lists/", "lists/priority/", 1)
    return {"selected_list": file, "priority_list": DEFAULTS["priority_list"] if file == DEFAULTS["selected_list"] else own}


def proxies(cfg):
    raw = cfg.get("proxies") or ""
    return [p.strip() for p in (raw if isinstance(raw, list) else raw.split(",")) if p.strip()]
