import os
import time

KEEP = 50_000_000       # bytes per file, about 25 minutes at full speed


def clean(text):
    return " ".join(str(text).split())


class Trace:
    """Writes every request down. Two files take turns, so the disk can't fill up."""

    def __init__(self, path, keep=KEEP):
        self.path, self.keep = path, keep
        self._rows = []

    def add(self, name, what, detail, seconds):
        now = time.time()
        stamp = f"{time.strftime('%H:%M:%S', time.localtime(now))}.{int(now * 1000) % 1000:03d}"
        self._rows.append(f"{stamp}\t{name}\t{what}\t{clean(detail)}\t{seconds * 1000:.0f}ms\n")

    def flush(self):
        rows, self._rows = self._rows, []
        try:
            if rows:
                with open(self.path, "ab") as f:
                    f.write("".join(rows).encode())
                    full = f.tell() > self.keep
                if full:
                    os.replace(self.path, self.path + ".old")
        except OSError:     # a full disk must not stop the checks
            pass


def pretty(row):
    stamp, name, what, detail, took = row.split("\t")
    return f"{stamp}  {name:<20} {what:<26} {took:>6}  {detail}".rstrip()


def is_about(row, names):
    parts = row.split("\t", 2)
    return len(parts) == 3 and (not names or parts[1].lower() in names)


def past(path, names, count=20):
    """The last requests for these names, oldest first."""
    found = []
    for part in (path + ".old", path):
        try:
            with open(part, encoding="utf-8", errors="replace") as f:
                found = [*found, *(row.rstrip("\n") for row in f if row.endswith("\n") and is_about(row, names))][-count:]
        except FileNotFoundError:
            pass
    return found


def follow(path, names, pause=0.25):
    """Every new request, for as long as somebody watches. None means that nothing came for a moment."""
    f, rest = open(path, "rb"), b""
    f.seek(0, os.SEEK_END)
    try:
        while True:
            piece = f.read()
            if not piece:
                try:
                    moved_on = os.stat(path).st_ino != os.fstat(f.fileno()).st_ino
                except FileNotFoundError:
                    moved_on = False
                if moved_on:
                    piece = f.read()
                    f.close()
                    f = open(path, "rb")
                else:
                    time.sleep(pause)
                    yield None
            *rows, rest = (rest + piece).split(b"\n")
            for row in rows:
                row = row.decode(errors="replace")
                if is_about(row, names):
                    yield row
    finally:
        f.close()
