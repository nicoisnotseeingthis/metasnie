import argparse
import asyncio
import os
import signal
import sys
import threading
import time

from core import config, report
from core.engine import Engine
from core.storage import ROOT, DamagedFile, path_of, write_text

try:
    from uvloop import run
except ImportError:
    from asyncio import run

STATUS_EVERY = 30
SAVE_EVERY = 60
TIME_TO_CLOSE = 600


def say(text, tag="info"):
    print(f"[{time.strftime('%H:%M:%S')}] [{tag}] {text}", flush=True)


def leave_anyway():
    say("closing took too long, leaving anyway", "warn")
    os._exit(1)


def write_creds():
    path = path_of("creds", "creds.json")
    if os.environ.get("CREDS_JSON") and not os.path.exists(path):
        write_text(path, os.environ["CREDS_JSON"], private=True)


class ListSync:
    """On GitHub, sends capitalisation fixes back to the repository, a couple of minutes' worth at a time."""

    WAIT = 120

    def __init__(self, files):
        self.files = [os.path.relpath(f, ROOT) for f in files if f]
        self.branch = os.environ.get("GITHUB_REF_NAME") or "main"
        self.changes, self._timer = 0, None

    def changed(self):
        self.changes += 1
        if self._timer is None or self._timer.done():
            self._timer = asyncio.ensure_future(self._later())

    async def _later(self):
        await asyncio.sleep(self.WAIT)
        await self.push()

    async def close(self):
        if self._timer and self.changes:
            self._timer.cancel()
            await self.push()
        elif self._timer:
            await asyncio.gather(self._timer, return_exceptions=True)

    async def _git(self, *args, ok=(0,)):
        p = await asyncio.create_subprocess_exec(
            "git", "-c", "user.name=bot", "-c", "user.email=bot@users.noreply.github.com", *args, cwd=ROOT,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(p.communicate(), 60)
        except asyncio.TimeoutError:
            p.kill()
            raise RuntimeError(f"git {args[0]} took too long") from None
        if p.returncode not in ok:
            raise RuntimeError(f"git {args[0]}: {err.decode(errors='replace').strip()[-200:]}")
        return p.returncode

    async def push(self):
        count, self.changes = self.changes, 0
        try:
            await self._git("add", "--", *(f for f in self.files if os.path.exists(path_of(f))))
            if await self._git("diff", "--cached", "--quiet", ok=(0, 1)) == 0:
                return
            await self._git("commit", "-q", "-m", "update list")
            for attempt in range(3):
                try:
                    await self._git("pull", "-q", "--rebase", "--autostash", "origin", self.branch)
                    await self._git("push", "-q", "origin", f"HEAD:{self.branch}")
                    break
                except RuntimeError:
                    await self._git("rebase", "--abort", ok=range(256))
                    if attempt == 2:
                        raise
                    await asyncio.sleep(3)
            say(f"list saved to GitHub ({count} changes)")
        except (OSError, RuntimeError) as e:
            say(f"list not saved to GitHub: {e}", "warn")


class Runner:
    def __init__(self):
        write_creds()
        self.cfg = config.load()
        self.stats = report.Stats()
        self.engine = Engine(self.cfg, self.on_event)
        self.sync = None
        if os.environ.get("GITHUB_ACTIONS"):
            self.sync = ListSync([config.list_path(self.cfg), config.list_path(self.cfg, "priority_list")])
        self._mark = self._begin = time.monotonic()

    def on_event(self, kind, **info):
        if kind == "log":
            say(info["text"], info["tag"])
        elif kind == "login":
            say(f"{info['account']}: login expired, it needs a fresh fs token", "err")
        elif kind == "claimed":
            self.stats.data["claims"].append(info["name"])
        elif kind == "found":
            self.stats.data["found"].append(info["name"])
        elif kind == "renamed" and self.sync:
            self.sync.changed()

    def count(self):
        now = time.monotonic()
        self.stats.add(self.engine.snapshot(), now - self._mark)
        self._mark = now
        try:
            self.stats.save()
        except OSError as e:
            say(f"could not save stats: {e}", "warn")

    def post_report(self):
        embed = self.stats.embed(self.engine.snapshot())
        say(" | ".join(f"{f['name']}: {f['value']}".replace("\n", ", ").replace("*", "").replace("`", "")
                       for f in embed["fields"]), "report")
        self.engine.discord.post(embed)
        self.stats.reset()

    async def run(self):
        stop, loop = asyncio.Event(), asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:     # Windows
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        limit = int(os.environ.get("MAX_RUNTIME") or 0)
        try:
            await self.engine.open()
            if self.cfg["webhook_enabled"] and not self.cfg["webhook_url"]:
                say("Discord alerts are on, but no webhook is set. Put it in WEBHOOK_URL or secrets.json", "warn")
            if not await self.engine.start():
                return 1
            await self._watch(stop, limit)
        finally:
            self.count()
            await self.engine.close()
            self.count()
            if self.sync:
                await self.sync.close()
        return 0

    async def _watch(self, stop, limit):
        seconds, report_now = 0, bool(os.environ.get("REPORT_NOW"))
        while self.engine.running:
            try:
                await asyncio.wait_for(stop.wait(), 1)
                return say("asked to stop, finishing up")
            except asyncio.TimeoutError:
                seconds += 1
            if limit and time.monotonic() - self._begin >= limit:
                return say("max runtime reached, stopping")
            if seconds % STATUS_EVERY == 0:
                say(report.status_line(self.engine.snapshot()), "stats")
            if seconds % SAVE_EVERY == 0:
                self.count()
            if seconds >= 10 and (report_now or self.stats.due(self.cfg["report_hours"])):
                report_now = False
                self.count()
                self.post_report()


async def check():
    """Tries everything once without claiming or posting anything."""
    write_creds()
    engine = Engine({**config.load(), "snipe_mode": False}, lambda *a, **k: None)
    failed = 0
    async for ok, text in engine.self_test():
        failed += not ok
        print(("  ok   " if ok else "  FIX  ") + text, flush=True)
    print("\nEverything works." if not failed else f"\n{failed} thing(s) to fix, see the FIX lines above.")
    return 1 if failed else 0


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Watches the name list without a window.")
    parser.add_argument("--check", action="store_true", help="test logins, connection and webhook, then exit")
    limit = int(os.environ.get("MAX_RUNTIME") or 0)
    if limit:       # the next run on GitHub can't start before this one has ended
        timer = threading.Timer(limit + TIME_TO_CLOSE, leave_anyway)
        timer.daemon = True
        timer.start()
    try:
        return run(check() if parser.parse_args().check else Runner().run())
    except DamagedFile as e:
        say(f"{e}. Fix or delete that file, nothing was changed.", "err")
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
