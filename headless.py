import argparse
import asyncio
import collections
import contextlib
import json
import os
import re
import select
import signal
import sys
import threading
import time

from core import config, report, trace
from core.engine import Engine
from core.repo import Shared, Talk, git
from core.storage import ROOT, Accounts, DamagedFile, path_of, read_json, write_json, write_text

try:
    from uvloop import run
except ImportError:
    from asyncio import run
try:
    import termios
except ImportError:     # Windows, where main.py has a window for accounts and webhook
    termios = None

STATUS_EVERY = 30
SAVE_EVERY = 60
REPORT_AFTER = 60
LOOK_EVERY = 300
LOOK_FOR_BOT = 5
TIME_TO_CLOSE = 600
REQUESTS = path_of("state", "requests.log")
CLAIMS = path_of("state", "claims.json")
QUIET = path_of("state", "quiet.json")      # whether Discord knows already that the other copy is silent
FIRST_NOTE = 8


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

    async def push(self):
        count, self.changes = self.changes, 0
        try:
            await git("add", "--", *(f for f in self.files if os.path.exists(path_of(f))))
            if not await git("diff", "--cached", "--name-only"):
                return
            await git("commit", "-q", "-m", "update list")
            for attempt in range(3):
                try:
                    await git("pull", "-q", "--rebase", "--autostash", "origin", self.branch)
                    await git("push", "-q", "origin", f"HEAD:{self.branch}")
                    break
                except RuntimeError:
                    with contextlib.suppress(RuntimeError):
                        await git("rebase", "--abort")
                    if attempt == 2:
                        raise
                    await asyncio.sleep(3)
            say(f"list saved to GitHub ({count} changes)")
        except (OSError, RuntimeError) as e:
            say(f"list not saved to GitHub: {e}", "warn")


class Runner:
    def __init__(self):
        write_creds()
        self.server = bool(os.environ.get("RUNS_ON"))
        self.lines = collections.deque(maxlen=200)
        self.shared = Shared(self.log) if self.server else None
        self.cfg = config.load()
        self.stats = report.Stats()
        try:
            self.claims = collections.deque(read_json(CLAIMS, []), 200)
        except DamagedFile:
            self.claims = collections.deque(maxlen=200)
        self.missed = collections.deque(maxlen=200)
        self._stop = None
        # Not on GitHub: everybody can read the logs there, and 500 lines a second are too many for it.
        self.engine = Engine(self.cfg, self.on_event, trace=trace.Trace(REQUESTS) if self.server else None)
        self._answers = collections.Counter()
        self.sync = None
        if os.environ.get("GITHUB_ACTIONS"):
            self.sync = ListSync([config.list_path(self.cfg), config.list_path(self.cfg, "priority_list")])
        self.talk = Talk("VPS", "GitHub", self.shared.push_note) if self.server else \
            Talk("GitHub", "VPS", lambda commit, place: git("push", "-q", "origin", f"+{commit}:{place}")) if self.sync else None
        self._news = self.panel = self._panel = self._talking = None
        self._since = round(time.time())
        self._mark = self._begin = time.monotonic()

    def log(self, text, tag="info"):
        say(text, tag)
        self.lines.append(f"{time.strftime('%H:%M:%S')} {text}")

    def on_event(self, kind, **info):
        if kind == "log":
            self.log(info["text"], info["tag"])
        elif kind == "login":
            self.log(f"{info['account']}: login expired, it needs a fresh fs token", "err")
        elif kind == "claimed":
            self.stats.data["claims"].append(info["name"])
            self.claims.append({"at": round(time.time()), **{k: info[k] for k in ("name", "nick", "claim", "took", "gave_up")}})
            if self.server or self.sync:
                write_json(CLAIMS, list(self.claims))
            if self.panel:
                self.panel.refresh()
        elif kind == "found":
            self.stats.data["found"].append(info["name"])
            self.missed.append({"at": round(time.time()), "name": info["name"], "why": info["why"]})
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

    def post_status(self):
        snap = self.engine.snapshot()
        before, self._answers = self._answers, collections.Counter(snap["answers"])
        say(f"{report.status_line(snap)} | {report.answers_line(self._answers - before)}", "stats")

    def post_report(self):
        snap = self.engine.snapshot()
        say(" | ".join(f"{f['name']}: {f['value']}".replace("\n", ", ").replace("*", "").replace("`", "")
                       for f in self.stats.embed(snap, "nick")["fields"]), "report")
        self.engine.discord.post(self.stats.embed(snap))
        self.stats.reset()

    async def run(self):
        stop, loop = asyncio.Event(), asyncio.get_running_loop()
        self._stop = stop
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
            if self.cfg["paused"]:
                self.engine.pause()
                self.log("still paused, as set on the panel")
            if self.server:
                self._news = asyncio.ensure_future(self._look_for_news(stop))
                self._panel = asyncio.ensure_future(self._run_panel())
            if self.talk:
                self._talking = asyncio.ensure_future(self._talk())
            await self._watch(stop, limit)
        finally:
            if self._talking:
                self._talking.cancel()
            if self._news:
                self._news.cancel()
            await self._close_panel()
            self.count()
            await self.engine.close()
            self.count()
            if self.sync:
                await self.sync.close()
        return 0

    def note(self):
        """How this copy is doing. Everybody can read it, so there is nothing about the accounts in it but their names."""
        snap, claimer = self.engine.snapshot(), self.engine.claimer
        return {"at": round(time.time()), "since": self._since, "mode": snap["mode"], "paused": snap["paused"], "speed": round(snap["per_second"]),
                "list": config.list_name(self.cfg), "names": snap["names"], "claiming": bool(self.cfg["snipe_mode"]),
                "snipers": len(claimer.accounts), "ready": len(claimer.ready()), "claimed": len(self.claims), "claims": list(self.claims)[-20:]}

    async def _talk(self):
        said = None
        await asyncio.sleep(FIRST_NOTE)
        while True:
            try:
                await self.talk.tell(self.note())
                await self.talk.hear()
                said = None
            except (OSError, RuntimeError) as e:
                if str(e) != said:
                    said = str(e)
                    self.log(f"could not talk to the other copy: {e}", "warn")
            if self.panel:
                self.panel.refresh()
            if self.sync:
                self._is_vps_there()
            await asyncio.sleep(self.talk.EVERY)

    def _is_vps_there(self):
        """When the VPS is down, its panel is too, so only this copy can tell."""
        silent = self.talk.silent()
        if silent is None:
            return
        try:
            known = bool(read_json(QUIET, False))
        except DamagedFile:
            known = False
        quiet = silent > self.talk.LATE
        if quiet == known:
            return
        write_json(QUIET, quiet)
        self.log("the VPS went quiet" if quiet else "the VPS is back", "warn" if quiet else "info")
        if quiet:
            self.engine.discord.problem("The VPS went quiet", (
                f"Nothing from it for {report.duration(silent)}, so the panel is probably off too. GitHub's copy goes on.\n\n"
                "If it doesn't come back, press **Reboot** on the Linode website."))
        else:
            self.engine.discord.good("The VPS is back", "Both copies are running again.")

    async def _run_panel(self):
        """Starts as soon as --panel has saved a token, and again when that one is replaced."""
        used = ""
        while True:
            token = self.cfg["bot_token"]
            if token and token != used:
                used = token
                try:
                    from core.panel import Panel
                    self.panel = Panel(token, self.engine, self.shared, self.log, self.claims, self.lines, self.missed, self._stop.set, self.talk)
                    await self.panel.run()
                except Exception as e:
                    self.log(f"no Discord panel: {e!r}", "warn")
            await asyncio.sleep(LOOK_FOR_BOT)
            with contextlib.suppress(DamagedFile):
                self.cfg["bot_token"] = read_json(config.SECRETS, {}).get("bot_token") or ""

    async def _close_panel(self):
        try:
            if self._panel:
                self._panel.cancel()
                await asyncio.wait([self._panel], timeout=5)
            if self.shared:
                await self.shared.close()
        except Exception as e:
            say(f"could not close the panel: {e!r}", "warn")

    async def _look_for_news(self, stop):
        """run.sh gets whatever is new on GitHub and starts the tool again with it."""
        try:
            known = await git("rev-parse", "@{u}")
            while (new := await git("rev-parse", "@{u}")) == known or await self.shared.only_ours(known, new):
                known = new
                await asyncio.sleep(LOOK_EVERY)
                try:
                    await git("fetch", "-q")
                except RuntimeError as e:
                    say(f"could not look for updates: {e}", "warn")
        except (OSError, RuntimeError) as e:
            return say(f"no automatic updates here: {e}", "warn")
        say("something changed on GitHub, starting again with it")
        stop.set()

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
                self.post_status()
            if seconds % SAVE_EVERY == 0:
                self.count()
            if seconds >= REPORT_AFTER and (report_now or self.stats.due(self.cfg["report_hours"])):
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


async def explain(names):
    engine = Engine({**config.load(), "snipe_mode": False}, lambda *a, **k: None)
    async for text in engine.look(names):
        print(text, flush=True)


def show(names):
    """Every request of the tool that runs on this machine, live. With names, only the ones about them."""
    if names:
        run(explain(names))
        print("\nThe last requests for that, then new ones as they happen. Ctrl+C ends this.", flush=True)
    wanted = {n.lower() for n in names}
    if not os.path.exists(REQUESTS):
        print("Nothing is written down yet. That starts within 5 minutes after an update, while the tool runs on a server.")
        return 1
    for row in trace.past(REQUESTS, wanted):
        print(trace.pretty(row))
    for row in trace.follow(REQUESTS, wanted):
        if row:
            print(trace.pretty(row))
        else:
            sys.stdout.flush()


@contextlib.contextmanager
def unseen(fd):
    """Doesn't show what is typed or pasted, so it can't end up in a screenshot. Long lines are fine this way too."""
    before, quiet = termios.tcgetattr(fd), termios.tcgetattr(fd)
    quiet[3] &= ~(termios.ECHO | termios.ICANON)
    termios.tcsetattr(fd, termios.TCSANOW, quiet)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)


def pasted(fd, whole=bool):
    """A text with several lines arrives in pieces, so this waits a moment for more until it is a whole one."""
    text = b""
    while not text.endswith((b"\n", b"\r")) or not whole(text) and select.select([fd], [], [], 1)[0]:
        piece = os.read(fd, 65536)
        if not piece:
            raise EOFError
        text += piece
    while select.select([fd], [], [], 0.3)[0] and os.read(fd, 65536):
        pass
    return text.decode(errors="replace").strip()


def is_json(text):
    try:
        return not text.strip() or bool(json.loads(text))
    except ValueError:
        return False


def save_webhook(text):
    if not re.fullmatch(r"https://\S*discord(app)?\.com/api/\S*webhooks/\d+/\S+", text):
        raise ValueError
    write_json(config.SECRETS, {**read_json(config.SECRETS, {}), "webhook_url": text}, private=True)
    return "Webhook saved."


def save_bot(text):
    from core.panel import invite
    if not re.fullmatch(r"[\w-]{18,}\.[\w-]{5,}\.[\w-]{25,}", text):
        raise ValueError
    link = run(invite(text))
    write_json(config.SECRETS, {**read_json(config.SECRETS, {}), "bot_token": text}, private=True)
    return f"Saved. Now open this link to put the bot in your server:\n\n{link}\n\nThen type /panel there."


def save_accounts(text):
    store = Accounts()
    rows = store.tidy(json.loads(text))
    if not rows:
        raise ValueError
    store.save(rows)
    return f"{len(rows)} saved: " + ", ".join(str(r["label"] or r["username"] or r["PROFILE_ID"]) for r in rows)


WEBHOOK = ("your Discord webhook", "It starts with https://discord.com/api/webhooks/", bool, save_webhook)
ACCOUNTS = ("your accounts, the same text as in the GitHub secret CREDS_JSON",
            "It starts with [ and has PROFILE_ID and fs in it", is_json, save_accounts)
BOT = ("your Discord bot token", "It's the long text you get after Reset Token on the bot's page", bool, save_bot)


def setup(questions):
    """Asks for these things and saves them on this machine."""
    fd = sys.stdin.fileno()
    if not os.isatty(fd):
        print("This only works in a terminal.")
        return 1
    with unseen(fd):
        print("You won't see what you paste, that's on purpose. Press Enter without pasting to skip a step.")
        for what, hint, whole, save in questions:
            print(f"\nPaste {what}, then press Enter:", flush=True)
            while text := pasted(fd, whole):
                try:
                    print(save(text), flush=True)
                    break
                except (DamagedFile, ValueError):
                    print(f"That doesn't look right. {hint}. Please paste it again:", flush=True)
            else:
                print("Skipped, nothing changed.", flush=True)
    return 0


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Watches the name list without a window.")
    parser.add_argument("--check", action="store_true", help="test logins, connection and webhook, then exit")
    parser.add_argument("--show", nargs="*", metavar="NAME", help="show every request live, or only the ones for some names")
    if termios:
        parser.add_argument("--setup", action="store_true", help="add webhook and accounts, then exit")
        parser.add_argument("--panel", action="store_true", help="add the Discord bot for the control panel, then exit")
    args = parser.parse_args()
    limit = int(os.environ.get("MAX_RUNTIME") or 0)
    if limit:       # the next run on GitHub can't start before this one has ended
        timer = threading.Timer(limit + TIME_TO_CLOSE, leave_anyway)
        timer.daemon = True
        timer.start()
    try:
        if termios and (args.setup or args.panel):
            return setup([BOT] if args.panel else [WEBHOOK, ACCOUNTS])
        if args.show is not None:
            return show(args.show)
        return run(check() if args.check else Runner().run())
    except DamagedFile as e:
        say(f"{e}. Fix or delete that file, nothing was changed.", "err")
        return 2
    except (KeyboardInterrupt, EOFError):
        return 1 if termios and (args.setup or args.panel) else 0


if __name__ == "__main__":
    sys.exit(main())
