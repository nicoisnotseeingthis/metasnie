import json
import os
import re
import threading
import time
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_lock = threading.RLock()
_not_a_name = re.compile(r"[\s#<>=/\\?%|\ufffd]")


class DamagedFile(Exception):
    pass


def path_of(*parts):
    return os.path.join(ROOT, *parts)


def write_text(path, text, private=False):
    with _lock:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:      # Windows: antivirus or an editor can hold the file for a moment
                if attempt == 4:
                    raise
                time.sleep(0.05)


def write_json(path, data, private=False):
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", private)


def read_json(path, default):
    try:
        with _lock, open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise DamagedFile(f"{os.path.relpath(path, ROOT)} is not valid JSON ({e})") from e


def edit_names(path, add=(), remove=()):
    """Changes only these lines, so notes and the order stay."""
    remove = {n.lower() for n in remove}
    with _lock:
        try:
            with open(path, encoding="utf-8-sig", errors="surrogateescape") as f:
                rows = f.read().splitlines()
        except FileNotFoundError:
            rows = []
        rows = [r for r in rows if r.strip().lower() not in remove]
        there = {r.strip().lower() for r in rows}
        rows += [n for n in add if n.lower() not in there]
        write_text(path, "".join(r + "\n" for r in rows))


def read_names(path):
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            rows = [line.strip() for line in f]
    except FileNotFoundError:
        return []
    seen, out = set(), []
    for name in rows:
        if name and not _not_a_name.search(name) and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def rename_in_list(path, old, new):
    with _lock:
        with open(path, encoding="utf-8-sig", errors="surrogateescape") as f:
            rows = [line.rstrip("\r\n") for line in f]
        write_text(path, "\n".join(new if r.strip() == old else r for r in rows) + "\n")


def token_in(text):
    """The fs token, also when it comes with the rest of the cookies, as an export or as a row from the browser's tools."""
    found = (re.search(r'"name"\s*:\s*"fs"[^{}]*?"value"\s*:\s*"([^"]+)"', text) or re.search(r'"value"\s*:\s*"([^"]+)"[^{}]*?"name"\s*:\s*"fs"', text)
             or re.search(r"""(?:^|[\s;,{"'])fs["']?\s*[=:]\s*["']?([^"';,\s}]+)""", text) or re.search(r"(?:^|\n)\s*fs\s+(\S+)", text))
    token = "".join((found[1] if found else text).split()).strip("\"';,")
    return token if "%" in token else quote(token, safe="-_.~")     # some tools show it decoded, but Meta wants it the other way


class Accounts:
    FIELDS = {"label": None, "email": None, "username": None, "sniped": None, "rate_limited": False,
              "rate_limited_since": None, "sniper_enabled": True, "locked": False}

    def __init__(self, path=None):
        self.path = path or path_of("creds", "creds.json")
        # Not part of creds.json, because GitHub rebuilds that from a secret on every run.
        self.history_path = os.path.join(os.path.dirname(path), "history.json") if path else path_of("state", "history.json")

    def history(self):
        """Which name each account has since when, and when our accounts let go of other names."""
        try:
            data = read_json(self.history_path, {})
            return {i: (str(name), int(since)) for i, (name, since) in data["held"].items()}, dict(data["left"])
        except (DamagedFile, AttributeError, KeyError, TypeError, ValueError):
            return {}, {}

    def save_history(self, held, left):
        write_json(self.history_path, {"held": held, "left": dict(sorted(left.items(), key=lambda row: row[1])[-200:])})

    def load(self):
        return self.tidy(read_json(self.path, []))

    def tidy(self, data):
        if not isinstance(data, list):
            raise DamagedFile("creds.json must be a list of accounts")
        rows = []
        for row in data:
            if isinstance(row, dict) and row.get("PROFILE_ID") and row.get("fs"):
                row = {**self.FIELDS, **row, "PROFILE_ID": str(row["PROFILE_ID"]).strip(), "fs": str(row["fs"]).strip()}
                if row["sniped"] in ("", "null"):
                    row["sniped"] = None
                row["locked"] = bool(row["locked"]) and not row["sniped"]   # older versions locked an account after every claim
                rows.append(row)
        return rows

    def save(self, rows):
        write_json(self.path, rows, private=True)

    def add(self, profile_id, fs, username=None):
        with _lock:
            rows = [r for r in self.load() if r["PROFILE_ID"] != profile_id.strip()]
            rows.append({"PROFILE_ID": profile_id.strip(), "fs": token_in(fs), **self.FIELDS,
                         "username": username or None})
            self.save(rows)

    def remove(self, profile_id):
        with _lock:
            self.save([r for r in self.load() if r["PROFILE_ID"] != profile_id])

    def update(self, profile_id, **fields):
        with _lock:
            rows = self.load()
            for r in rows:
                if r["PROFILE_ID"] == profile_id:
                    r.update(fields)
            self.save(rows)
