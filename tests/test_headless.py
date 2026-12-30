import asyncio
import contextlib
import json
import os
import pty
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]

from core import report  # noqa: E402
from core.discord import sender  # noqa: E402
from fake_meta import FakeMeta  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CREDS = json.dumps([{"PROFILE_ID": "1", "fs": "top-secret-token", "username": "mine"}])


class Report(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "stats.json")
        self.now = 1000.0
        self.snap = {"checks": 100, "lost": 2, "shots": 3, "cooldowns": 0, "false_wins": 1, "renamed": 1, "mode": "limited",
                     "per_second": 15.0, "pass_seconds": 150.0, "hot": 4, "hot_seconds": 1.1, "first": 3, "first_seconds": 2.2, "names": 2000, "p50": 120.0,
                     "p95": 180.0, "react_ms": 2.0, "paused": False, "found": 0, "claimed": 0, "too_many": 5,
                     "refused": ["akin"], "answers": {"taken": 95, "rate": 5},
                     "accounts": [{"id": "1", "number": 1, "nick": "sniper 1", "contact": "sniper 1 (me@example.com)", "name": "me",
                                   "status": "ready"}]}

    def stats(self):
        return report.Stats(self.path, lambda: self.now)

    def test_totals_carry_over_between_runs_and_show_the_offline_time(self):
        s = self.stats()
        s.add(self.snap, 3600)
        s.add({**self.snap, "checks": 150}, 0)
        s.save()
        self.now += 4 * 3600
        s = self.stats()
        self.assertTrue(s.due(4))
        s.add({**self.snap, "checks": 50}, 0)
        s.data["claims"].append("nice")
        self.assertEqual((s.data["checks"], s.data["runs"]), (200, 2))
        fields = {f["name"]: f["value"] for f in s.embed(self.snap)["fields"]}
        self.assertIn("**25%** of the time", fields["Online"])
        self.assertIn("limited 100%", fields["Connection"])
        self.assertIn("`nice`", fields["Claimed"])
        self.assertIn("'too many requests' from Meta: 10", fields["Connection"])
        self.assertIn("`akin`", fields["Waiting for Meta to release them"])
        self.assertEqual(report.answers_line(self.snap["answers"]),
                         "answers: 95 taken, 0 look free, 5 too many requests, 0 no answer")
        self.assertEqual(fields["Accounts"], "sniper 1 (me@example.com): `me` ready")
        self.assertNotIn("me@example.com", str(s.embed(self.snap, "nick")))
        self.assertTrue(all(0 < len(v) <= 1024 for v in fields.values()))

    def test_stats_of_the_old_version_and_damaged_files_are_accepted(self):
        with open(self.path, "w") as f:
            json.dump({"since": 500.0, "checks": 7, "runtime": 3, "runs": 2, "found": ["a"], "claims": [], "attempts": 0,
                       "throttled": 0, "false_pos": 0, "timeouts": 1}, f)
        self.assertEqual((self.stats().data["checks"], self.stats().data["found"]), (7, ["a"]))
        with open(self.path, "w") as f:
            f.write("{oops")
        self.assertEqual(self.stats().data["checks"], 0)

    def test_every_message_says_where_it_comes_from(self):
        self.assertEqual([sender({}), sender({"GITHUB_ACTIONS": "true"}), sender({"RUNS_ON": "VPS"})],
                         ["Horizon", "Horizon GitHub", "Horizon VPS"])

    def test_an_empty_report_is_still_valid(self):
        empty = {**self.snap, "pass_seconds": None, "hot": 0, "hot_seconds": None, "first": 0, "first_seconds": None, "p50": None, "react_ms": None,
                 "accounts": [], "mode": "full speed"}
        self.assertTrue(all(f["value"] for f in self.stats().embed(empty)["fields"]))
        self.assertIn("whole list every \u2014", report.status_line(empty))


class Tool(unittest.IsolatedAsyncioTestCase):
    """A copy of the tool in its own folder, which talks to a pretended Meta."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = os.path.join(self.temp.name, "tool")
        os.makedirs(os.path.join(self.dir, "lists"))
        shutil.copytree(os.path.join(ROOT, "core"), os.path.join(self.dir, "core"), ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(os.path.join(ROOT, "headless.py"), self.dir)
        self.meta = await FakeMeta().__aenter__()
        self.addAsyncCleanup(self.meta.__aexit__)
        self.meta.delay = 0.01
        names = [f"name{i}" for i in range(40)] + ["Cool"]
        self.meta.taken.update(names)
        self.meta.account("1", "mine", fs="top-secret-token")
        self.write("lists/names.txt", "\n".join(names) + "\n")
        self.write("checker_config.json", json.dumps({"selected_list": "lists\\names.txt", "snipe_mode": True, "cycle_delay": 0}))
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}, "HORIZON_URL": self.meta.url,
                    "ACCOUNTS_URL": self.meta.url, "WEBHOOK_URL": self.meta.url + "/hook", "CREDS_JSON": CREDS}
        self.process, self.lines = None, []

    def write(self, name, text):
        os.makedirs(os.path.dirname(os.path.join(self.dir, name)), exist_ok=True)
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def read(self, name):
        with open(os.path.join(self.dir, name)) as f:
            return f.read()

    async def begin(self, *args, script=("headless.py",), **env):
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, *script, *args, cwd=self.dir, env={**self.env, **env},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self.addAsyncCleanup(self.end)
        self.reader = asyncio.ensure_future(self.read_output())

    async def read_output(self):
        async for line in self.process.stdout:
            self.lines.append(line.decode().rstrip())

    @contextlib.asynccontextmanager
    async def running(self, script):
        """Like on a server, where systemd stops the script and everything it started."""
        self.process = await asyncio.create_subprocess_exec("sh", script, cwd=self.dir, env=self.env, start_new_session=True,
                                                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self.reader = asyncio.ensure_future(self.read_output())
        try:
            yield
        finally:
            os.killpg(self.process.pid, signal.SIGTERM)
            await asyncio.wait_for(self.process.wait(), 15)
            await self.reader

    async def end(self, sig=signal.SIGTERM):
        if self.process.returncode is None:
            self.process.send_signal(sig)
        await asyncio.wait_for(self.process.wait(), 15)
        await self.reader
        return self.process.returncode

    async def until(self, check, seconds=12):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, "\n".join(self.lines))
            await asyncio.sleep(0.03)

    def said(self, text):
        return any(text in line for line in self.lines)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd or self.dir,
                              check=True, capture_output=True, text=True).stdout

    def publish(self):
        """Turns the folder into a clone, and returns the repository and a second clone for somebody else's changes."""
        origin, other = (os.path.join(self.temp.name, n) for n in ("origin.git", "other"))
        self.git("init", "-q", "--bare", "-b", "main", origin, cwd=self.temp.name)
        self.write(".gitignore", "creds/\nstate/\n__pycache__/\n.venv/\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "start")
        self.git("remote", "add", "origin", origin)
        self.git("push", "-q", "-u", "origin", "main")
        self.git("clone", "-q", origin, other, cwd=self.temp.name)
        return origin, other


class Headless(Tool):
    async def test_claims_reports_and_stops_cleanly(self):
        creds = json.dumps([{**json.loads(CREDS)[0], "label": "sniper 1", "email": "me@example.com"}])
        await self.begin(script=("-c", "import headless; headless.REPORT_AFTER = 5; headless.main()"), CREDS_JSON=creds,
                         REPORT_NOW="1", RUNS_ON="VPS")
        await self.until(lambda: self.said("watching 41 names"))
        self.meta.taken.discard("name3")
        await self.until(lambda: self.said("CLAIMED name3") and len(self.meta.hooks) == 1)
        await self.until(lambda: len(self.meta.hooks) == 2, 16)
        claim, fields = ({f["name"]: f["value"] for f in hook["embeds"][0]["fields"]} for hook in self.meta.hooks)
        self.assertIn("`name3`", fields["Claimed"])
        self.assertEqual((claim["Account"], claim["Email"]), ("`sniper 1`", "`me@example.com`"))
        self.assertFalse(self.said("me@example.com"))       # everybody can read the logs of a public repository
        self.assertIn("sniper 1 (me@example.com): `name3` ready", fields["Accounts"])
        self.assertEqual({hook["username"] for hook in self.meta.hooks}, {"Horizon VPS"})
        self.assertTrue(self.said("no automatic updates here"))     # this folder is not a git clone
        self.assertEqual(await self.end(signal.SIGINT), 0)
        self.assertTrue(self.said("asked to stop"))
        self.assertNotIn("**0**", fields["Checks"])
        self.assertGreater(json.loads(self.read("state/stats.json"))["runtime"], 0)
        history = json.loads(self.read("state/history.json"))
        self.assertEqual((history["held"]["1"][0], set(history["left"])), ("name3", {"mine"}))
        output = "\n".join(self.lines)
        for secret in ("top-secret-token", "/hook", "me@example.com"):
            self.assertNotIn(secret, output)
        self.assertTrue(self.said("CLAIMED name3 on sniper 1 (name3)"))
        self.assertNotIn("Traceback", output)

    async def test_every_request_can_be_watched_on_a_server(self):
        creds = json.dumps([{**json.loads(CREDS)[0], "label": "sniper 1", "email": "me@example.com"}])
        self.write("creds/creds.json", creds)
        self.meta.refused.add("name3")
        await self.begin(script=("-c", "import headless; headless.STATUS_EVERY = 2; headless.main()"), RUNS_ON="VPS")
        await self.until(lambda: self.said("watching 41 names"))
        self.meta.taken.discard("name3")
        await self.until(lambda: self.said("name3 looks free but Meta won't hand it out") and self.said("answers: "))
        viewer = await asyncio.create_subprocess_exec(sys.executable, "headless.py", "--show", "NAME3", cwd=self.dir, env=self.env,
                                                      stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        everything = await asyncio.create_subprocess_exec(sys.executable, "headless.py", "--show", cwd=self.dir, env=self.env,
                                                          stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        await asyncio.sleep(4)
        texts = []
        for p in (viewer, everything):
            p.send_signal(signal.SIGINT)
            texts.append((await asyncio.wait_for(p.communicate(), 10))[0].decode())
            self.assertEqual(p.returncode, 0, texts[-1])
        about, live = texts
        self.assertIn("Meta answers this machine normally.", about)
        self.assertIn("name3: its page looks free, but Meta's own name check says: taken", about)
        self.assertRegex(about, r"name3 +looks free +\d+ms +HTTP 302")
        self.assertRegex(about, r"name3 +claim with sniper 1 +\d+ms +USERNAME_VALIDATION_FAILED")
        self.assertNotRegex(about, r"name4 +taken")
        self.assertGreater(live.count(" taken "), 300)
        self.assertGreater(len({line.split()[1] for line in live.splitlines()}), 35)
        await self.end()
        written = self.read("state/requests.log")
        for text in (about, live, written):
            for secret in ("top-secret-token", "me@example.com", "Traceback"):
                self.assertNotIn(secret, text)

    async def test_requests_are_only_written_down_on_a_server(self):
        await self.begin(MAX_RUNTIME="2")
        await asyncio.wait_for(self.process.wait(), 15)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "state", "requests.log")))

    async def test_max_runtime(self):
        await self.begin(MAX_RUNTIME="2")
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 0)
        await self.reader
        self.assertTrue(self.said("max runtime reached"))

    async def test_a_run_that_cannot_close_still_ends(self):
        code = ("import asyncio, headless; headless.TIME_TO_CLOSE = 1; "
                "headless.Engine.close = lambda self: asyncio.sleep(60); headless.main()")
        await self.begin(script=("-c", code), MAX_RUNTIME="2")
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 1)
        await self.reader
        self.assertTrue(self.said("max runtime reached") and self.said("closing took too long"), "\n".join(self.lines))

    async def test_check_mode_reads_only(self):
        await self.begin("--check")
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 0)
        await self.reader
        self.assertTrue(self.said("Everything works."), "\n".join(self.lines))
        self.assertTrue(self.said("account 1 (mine): logged in and ready to claim"))
        self.assertEqual((self.meta.claims, self.meta.hooks), ([], []))
        self.meta.accounts["1"]["fs"] = "changed"
        self.lines.clear()
        await self.begin("--check")
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 1)
        await self.reader
        self.assertTrue(self.said("FIX  account 1 (mine): login expired"), "\n".join(self.lines))

    async def setup_terminal(self):
        screen, (master, slave) = [], pty.openpty()
        self.process = await asyncio.create_subprocess_exec(sys.executable, "headless.py", "--setup", cwd=self.dir, env=self.env,
                                                            stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        self.reader = asyncio.ensure_future(asyncio.sleep(0))
        self.addAsyncCleanup(self.end)
        self.addCleanup(os.close, master)

        def read():
            try:
                screen.append(os.read(master, 65536).decode())
            except OSError:
                asyncio.get_running_loop().remove_reader(master)
        asyncio.get_running_loop().add_reader(master, read)

        async def paste(text, answer):
            await asyncio.get_running_loop().run_in_executor(None, os.write, master, text.encode())
            seen = len(screen)
            await self.until(lambda: answer in "".join(screen[seen:]))
        return screen, paste

    async def test_setup_saves_webhook_and_accounts_without_showing_them(self):
        hook = "https://discord.com/api/webhooks/123/very-secret"
        rows = [{"PROFILE_ID": 1, "fs": "secret-one" + "x" * 6000, "username": "me"}, {"PROFILE_ID": "2", "fs": "secret-two"}]
        screen, paste = await self.setup_terminal()
        await self.until(lambda: "Paste your Discord webhook" in "".join(screen))
        await paste("https://example.com/very-secret\r", "doesn't look right")
        await paste(hook + "\r", "Paste your accounts")
        await paste('[{"PROFILE_ID": "1", \r', "doesn't look right")
        await paste("[]\r", "doesn't look right")
        await paste(json.dumps(rows, indent=2).replace("\n", "\r") + "\r\r", "2 saved: me, 2")
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 0)
        self.assertEqual(json.loads(self.read("secrets.json"))["webhook_url"], hook)
        self.assertEqual([(r["PROFILE_ID"], r["fs"]) for r in json.loads(self.read("creds/creds.json"))],
                         [("1", rows[0]["fs"]), ("2", "secret-two")])
        self.assertNotIn("secret-", "".join(screen))
        for name in ("secrets.json", "creds/creds.json"):
            self.assertEqual(os.stat(os.path.join(self.dir, name)).st_mode & 0o777, 0o600)

    async def test_setup_changes_nothing_when_both_steps_are_skipped(self):
        self.write("creds/creds.json", CREDS)
        screen, paste = await self.setup_terminal()
        await self.until(lambda: "Paste your Discord webhook" in "".join(screen))
        await paste("\r", "Paste your accounts")
        await paste("\r", "Skipped, nothing changed.")
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 0)
        self.assertEqual(self.read("creds/creds.json"), CREDS)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "secrets.json")))

    async def test_damaged_creds_stop_the_tool_with_a_clear_message(self):
        self.write("creds/creds.json", "[{")
        await self.begin()
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 2)
        await self.reader
        self.assertTrue(self.said("creds.json is not valid JSON"))
        self.assertFalse(self.said("Traceback"))
        self.assertEqual(self.read("creds/creds.json"), "[{")

    async def test_missing_list(self):
        os.remove(os.path.join(self.dir, "lists/names.txt"))
        await self.begin()
        self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 1)
        await self.reader
        self.assertTrue(self.said("no names to watch"))

    async def test_run_sh_picks_up_what_changes_on_github_by_itself(self):
        for name in ("run.sh", "requirements.txt"):
            shutil.copy(os.path.join(ROOT, name), self.dir)
        self.meta.taken.add("new")
        self.write("headless.py", re.sub(r"(?m)^LOOK_EVERY = .*", "LOOK_EVERY = 1", self.read("headless.py")))
        _, other = self.publish()
        self.write(".venv/bin/python", f'#!/bin/sh\n[ "$2" = pip ] || exec "{sys.executable}" "$@"\n')
        os.chmod(os.path.join(self.dir, ".venv/bin/python"), 0o755)

        async def change(name, old, new, seen):
            path = os.path.join(other, name)
            with open(path) as f:
                before = f.read()
            self.assertIn(old, before)
            with open(path, "w") as f:
                f.write(before.replace(old, new))
            self.git("commit", "-q", "-a", "-m", "change", cwd=other)
            self.git("push", "-q", cwd=other)
            await self.until(lambda: self.said(seen), 25)
            self.assertTrue(self.said("something changed on GitHub"))
            self.lines.clear()

        async with self.running("run.sh"):
            await self.until(lambda: self.said("watching 41 names"))
            self.write("lists/names.txt", self.read("lists/names.txt").replace("name20\n", "NAME20\n"))
            await change("lists/names.txt", "name21\n", "new\nname21\n", "watching 42 names")     # too close to the change above
            self.assertEqual((self.git("status", "--short"), "new" in self.read("lists/names.txt").split()), ("", True))
            await change("run.sh", "export RUNS_ON", "echo hello from the new one\nexport RUNS_ON", "hello from the new one")
            await self.until(lambda: self.said("watching 42 names"))

    async def test_on_github_list_fixes_are_pushed_even_if_someone_else_pushed_first(self):
        origin, other = self.publish()
        await self.begin(GITHUB_ACTIONS="true", GITHUB_REF_NAME="main")
        await self.until(lambda: self.said("watching 41 names"))
        with open(os.path.join(other, "notes.txt"), "w") as f:
            f.write("hi")
        self.git("add", ".", cwd=other)
        self.git("commit", "-q", "-m", "someone else", cwd=other)
        self.git("push", "-q", "origin", "main", cwd=other)
        self.meta.taken.discard("Cool")
        self.meta.taken.add("COOL")
        await self.until(lambda: self.said("Cool is now written COOL"))
        self.assertEqual(await self.end(), 0)
        self.assertTrue(self.said("list saved to GitHub (1 changes)"), "\n".join(self.lines))
        self.assertIn("COOL", self.git("show", "main:lists/names.txt", cwd=origin).split())
        self.assertEqual(self.git("log", "--format=%s %an", "main", cwd=origin).split("\n")[:3],
                         ["update list bot", "someone else t", "start t"])


if __name__ == "__main__":
    unittest.main()
