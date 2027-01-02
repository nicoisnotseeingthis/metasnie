import asyncio
import json
import os
import pty
import shutil
import subprocess
import sys
import time
import unittest

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]

from test_headless import ROOT, Tool  # noqa: E402
from core.panel import Problem, names_in  # noqa: E402
from fake_discord import STRANGER, TOKEN, FakeDiscord, words  # noqa: E402

SNIPERS = [{"PROFILE_ID": "1", "fs": "top-secret-token", "username": "mine", "label": "sniper 1", "email": "one@example.com"},
           {"PROFILE_ID": "2", "fs": "second-token", "username": "other", "label": "sniper 2", "email": "two@example.com"}]
SECRET = ("top-secret-token", "second-token", "fresh-token", "/hook", TOKEN)


class Panel(Tool):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.discord = await FakeDiscord().__aenter__()
        self.addAsyncCleanup(self.discord.__aexit__)
        self.meta.account("2", "other", fs="second-token")
        self.write("checker_config.json", json.dumps({
            "selected_list": "lists/names.txt", "priority_list": "lists/priority.txt", "locked_list": "lists/locked.txt",
            "snipe_mode": True, "max_per_second": 200}))
        self.write("lists/priority.txt", "name1\n")
        self.write("lists/locked.txt", "")
        self.write("secrets.json", json.dumps({"bot_token": TOKEN}))
        self.env.update(RUNS_ON="VPS", DISCORD_URL=self.discord.url, CREDS_JSON=json.dumps(SNIPERS), NO_PROXY="*", no_proxy="*")
        self.script = ("import core.panel as p, core.repo as r, headless as h; p.UPDATE_EVERY = 0.5; r.Shared.WAIT = 0.5; "
                       "h.LOOK_EVERY = h.LOOK_FOR_BOT = 1; h.main()")

    async def open(self, **env):
        await self.begin(script=("-c", self.script), **env)
        await self.until(lambda: self.discord.commands, 20)
        return await self.discord.command()

    def nothing_secret(self):
        shown = json.dumps(list(self.discord.messages.values())) + "\n".join(self.lines)
        for text in SECRET:
            self.assertNotIn(text, shown)

    async def shows(self, message, text, seconds=12):
        await self.until(lambda: text in words(self.discord.messages.get(message["id"], {})), seconds)

    async def test_it_shows_everything_and_keeps_itself_up_to_date(self):
        panel = await self.open()
        self.assertFalse(panel["flags"] & 64)
        for text in ("Sniper panel", "sniper 1", "**mine**", "sniper 2", "**41** names", "Not linked yet"):
            self.assertIn(text, words(panel))
        self.assertNotIn("@example.com", words(panel))      # everybody in the channel can read this one
        await self.shows(panel, "**1** priority, every")
        self.meta.taken.discard("name7")
        await self.shows(panel, "**name7** \u00b7 sniper 1")
        self.assertIn("**1** so far", words(self.discord.messages[panel["id"]]))
        claims = await self.discord.pick(panel, "claims")
        self.assertTrue(claims["flags"] & 64)
        self.assertRegex(words(claims), r"\*\*name7\*\* \u00b7 sniper 1 \u00b7 `[\d,]+ms` \u00b7 VPS \u00b7 <t:\d+:R>")
        self.assertIn("CLAIMED name7", words(await self.discord.pick(panel, "log")))
        sniper = await self.discord.pick(await self.discord.pick(panel, "snipers"), "1")
        self.assertRegex(words(sniper), r"Last claim\n\*\*name7\*\*")
        for page in ("names", "lists", "settings"):
            self.assertNotIn("didn't work", words(await self.discord.pick(panel, page)))
        moved = await self.discord.command()
        await self.until(lambda: panel["id"] not in self.discord.messages)      # only one panel at a time
        self.assertIn(moved["id"], self.discord.messages)
        self.assertEqual(await self.end(), 0)
        self.assertEqual(json.loads(self.read("state/claims.json"))[0]["name"], "name7")
        self.nothing_secret()

    async def test_nobody_else_can_use_it(self):
        panel = await self.open()
        for reply in (await self.discord.command(user=STRANGER), await self.discord.press(panel, "Pause", STRANGER),
                      await self.discord.pick(panel, "snipers", STRANGER)):
            self.assertEqual((reply["content"], reply["flags"] & 64), ("Only the owner of this bot can use the panel.", 64))
        snipers = await self.discord.pick(panel, "snipers")
        self.assertIn("Only the owner", (await self.discord.pick(snipers, "1", STRANGER))["content"])
        form = await self.discord.press(await self.discord.pick(panel, "names"), "Add")
        self.assertIn("Only the owner", (await self.discord.fill(form, "sneaky", user=STRANGER))["content"])
        self.assertNotIn("sneaky", self.read("lists/names.txt"))
        self.assertFalse(self.said("paused"))
        there = await self.discord.command(app_permissions="0")
        self.assertIn("I can't write in this channel", there["content"])

    async def test_pause_lasts_until_it_is_ended(self):
        panel = await self.open()
        paused = await self.discord.press(panel, "Pause")
        self.assertIn("Paused", words(paused))
        await asyncio.sleep(0.5)
        before = sum(self.meta.checked.values())
        await asyncio.sleep(0.5)
        self.assertEqual(sum(self.meta.checked.values()), before)
        self.assertEqual(await self.end(), 0)
        self.lines.clear()
        self.discord.ready.clear()
        await self.begin(script=("-c", self.script))
        await self.until(lambda: self.said("still paused") and self.discord.ready.is_set(), 20)
        await self.discord.press(self.discord.messages[panel["id"]], "Go on")      # the old message still works
        before = sum(self.meta.checked.values())
        await self.until(lambda: sum(self.meta.checked.values()) > before + 20)

    async def test_lock_rename_and_unlock_a_sniper(self):
        panel = await self.open()
        snipers = await self.discord.pick(panel, "snipers")
        self.assertIn("one@example.com", words(snipers))
        one = await self.discord.pick(snipers, "1")
        self.assertIn("ready", words(one))
        one, note = await self.discord.press(one, "Lock", answers=2)
        self.assertIn("locked", words(one))
        self.assertIn("GitHub's copy doesn't know about this", note["content"])
        self.assertEqual(self.read("lists/locked.txt").split("\n"), ["sniper 1", ""])
        await self.shows(panel, "\U0001f512 sniper 1")
        self.meta.taken.discard("name3")
        await self.until(lambda: self.said("CLAIMED name3 on sniper 2"))
        one, _ = await self.discord.press(one, "Unlock", answers=2)
        self.assertEqual(self.read("lists/locked.txt"), "")
        said = await self.discord.fill(await self.discord.press(one, "Change name"), "@brandnew")
        self.assertIn("sniper 1 is now brandnew", words(said))
        self.assertEqual((self.meta.accounts["1"]["name"], self.meta.accounts["2"]["name"]), ("brandnew", "name3"))

    async def test_add_change_and_remove_snipers(self):
        self.meta.account("3", "third", fs="fresh-token")
        panel = await self.open()
        snipers = await self.discord.pick(panel, "snipers")

        async def add(*texts):
            return (await self.discord.fill(await self.discord.press(snipers, "Add a sniper"), *texts))["content"]
        self.assertIn("doesn't accept that token", await add("sniper 3", "", "3", "wrong"))
        self.assertIn("long number", await add("sniper 3", "", "abc", "fresh-token"))
        self.assertIn("already there", await add("sniper 3", "", "1", "wrong"))
        self.assertIn("sniper 3 is added", await add("sniper 3", "three@example.com", "3", "fresh-token"))
        saved = {r["PROFILE_ID"]: r for r in json.loads(self.read("creds/creds.json"))}
        self.assertEqual((sorted(saved), saved["3"]["email"], saved["1"]["fs"]), (["1", "2", "3"], "three@example.com", "top-secret-token"))
        snipers = await self.discord.pick(panel, "snipers")
        three = await self.discord.pick(snipers, "3")
        self.assertIn("kept the old one", (await self.discord.fill(await self.discord.press(three, "Login and email"), "wrong", ""))["content"])
        self.meta.accounts["3"]["fs"] = "newer-token"
        self.assertIn("logged in", (await self.discord.fill(await self.discord.press(three, "Login and email"), "newer-token", ""))["content"])
        sure = await self.discord.press(three, "Remove")
        self.assertEqual(len(json.loads(self.read("creds/creds.json"))), 3)
        self.assertIn("removed", (await self.discord.press(sure, "Yes, remove sniper 3"))["content"])
        self.assertEqual([r["PROFILE_ID"] for r in json.loads(self.read("creds/creds.json"))], ["1", "2"])
        self.assertIn("isn't there any more", (await self.discord.press(three, "Lock"))["content"])
        self.nothing_secret()

    async def test_names_and_settings(self):
        self.meta.taken.update(("fresh", "Extra"))
        panel = await self.open()
        names = await self.discord.pick(panel, "names")
        self.assertIn("**41** \u00b7 All names\n**1** \u00b7 Priority", words(names))

        async def do(label, text):
            return words(await self.discord.fill(await self.discord.press(names, label), text))
        self.assertIn("Added `fresh`, `Extra`", await do("Add", "@fresh, Extra name1"))
        there = await self.discord.fill(await self.discord.press(names, "Add"), "name2")
        self.assertIn("With priority now: `name2`", words(await self.discord.press(there, "Give it priority")))
        self.assertIn("doesn't look like a name", await do("Add", "what is <this>"))
        self.assertIn("Removed `name5`", await do("Remove", "NAME5 nope".replace("NAME5", "name5")))
        self.assertIn("None of these", await do("Remove", "nope"))
        rows = self.read("lists/names.txt").split()
        self.assertEqual((rows[-2:], "name5" in rows, len(rows)), (["fresh", "Extra"], False, 42))
        self.assertEqual(self.read("lists/priority.txt").split(), ["name1", "name2"])
        await self.until(lambda: self.meta.checked["fresh"])
        self.assertIn("checked all the time", await do("Look up", "fresh"))

        settings = await self.discord.pick(panel, "settings")
        self.assertIn("**200** checks", words(settings))
        self.assertIn("**100** checks", words(await self.discord.pick(settings, "100")))
        off = await self.discord.press(settings, "Turn claiming off")
        self.assertIn("**off**", words(off))
        saved = json.loads(self.read("checker_config.json"))
        self.assertEqual((saved["snipe_mode"], saved["max_per_second"], saved["selected_list"]), (False, 100, "lists/names.txt"))
        self.assertNotIn("bot_token", saved)
        shots = len(self.meta.claims)
        self.meta.taken.discard("name9")
        await self.until(lambda: self.said("AVAILABLE name9"))
        self.assertEqual(len(self.meta.claims), shots)

    async def test_changes_reach_github_once_it_is_linked(self):
        origin, other = self.publish()
        panel = await self.open()
        names = await self.discord.pick(panel, "names")

        async def add(name):
            self.meta.taken.add(name)
            return (await self.discord.fill(await self.discord.press(names, "Add"), name))["content"]

        def there():
            return self.git("show", "main:lists/names.txt", cwd=origin).split()
        self.assertIn("only on the VPS", await add("early"))
        await asyncio.sleep(1.5)
        self.assertNotIn("early", there())
        steps = await self.discord.pick(panel, "github")
        key = self.read("creds/github_key.pub").strip()
        self.assertIn(key, words(steps))
        self.assertNotIn("PRIVATE", words(steps))
        self.assertEqual(os.stat(os.path.join(self.dir, "creds/github_key")).st_mode & 0o77, 0)
        hidden = origin + ".away"
        os.rename(origin, hidden)
        self.assertIn("doesn't let me in yet", (await self.discord.press(steps, "Done"))["content"])
        os.rename(hidden, origin)
        self.assertIn("Linked!", (await self.discord.press(steps, "Done"))["content"])
        await self.until(lambda: "early" in there())        # what was changed before is sent too
        with open(os.path.join(other, "lists/locked.txt"), "w") as f:
            f.write("somebody\n")
        self.git("commit", "-q", "-a", "-m", "someone else", cwd=other)
        self.git("pull", "-q", "--rebase", cwd=other)
        self.lines.clear()
        self.assertIn("GitHub gets it", await add("late"))
        await self.until(lambda: "late" in there())
        await asyncio.sleep(2.5)
        self.assertFalse(self.said("starting again"))       # its own changes are no news
        self.assertEqual(self.git("log", "-1", "--format=%s %an", "main", cwd=origin).strip(), "change from the panel bot")
        self.assertEqual(sorted(self.git("diff", "--name-only", "main~2", "main", cwd=origin).split()), ["lists/names.txt"])
        self.git("pull", "-q", "--rebase", cwd=other)
        self.git("push", "-q", cwd=other)
        await self.until(lambda: self.said("something changed on GitHub"))

    async def test_changes_survive_an_update_that_does_not_fit(self):
        for name in ("run.sh", "requirements.txt"):
            shutil.copy(os.path.join(ROOT, name), self.dir)
        text = self.read("headless.py").replace("LOOK_EVERY = 300", "LOOK_EVERY = 1")
        self.write("headless.py", text)
        self.meta.taken.update(("mypick", "theirs"))
        _, other = self.publish()
        self.write(".venv/bin/python", f'#!/bin/sh\n[ "$2" = pip ] || exec "{sys.executable}" "$@"\n')
        os.chmod(os.path.join(self.dir, ".venv/bin/python"), 0o755)
        async with self.running("run.sh"):
            await self.until(lambda: self.discord.commands, 25)
            names = await self.discord.pick(await self.discord.command(), "names")
            await self.discord.fill(await self.discord.press(names, "Add"), "mypick")
            with open(os.path.join(other, "lists/names.txt"), "a") as f:
                f.write("theirs\n")
            self.git("commit", "-q", "-a", "-m", "change", cwd=other)
            self.git("push", "-q", cwd=other)
            await self.until(lambda: self.said("watching 43 names"), 25)
            self.assertEqual(self.read("lists/names.txt").split()[-2:], ["theirs", "mypick"])

    async def test_a_token_saved_later_or_a_bad_one(self):
        self.write("secrets.json", json.dumps({"webhook_url": "https://discord.com/api/webhooks/1/x", "bot_token": TOKEN.replace("abcdef.", "wrong1.")}))
        await self.begin(script=("-c", self.script))
        await self.until(lambda: self.said("the Discord bot token doesn't work"), 20)
        before = sum(self.meta.checked.values())
        await self.until(lambda: sum(self.meta.checked.values()) > before + 20)

        def paste(text):
            boss, screen = pty.openpty()
            p = subprocess.Popen([sys.executable, "headless.py", "--panel"], cwd=self.dir, env=self.env,
                                 stdin=screen, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            time.sleep(2)
            os.write(boss, text.encode() + b"\r")
            return p, boss, screen
        p, boss, screen = await asyncio.to_thread(paste, TOKEN.replace("abcdef.", "wrong2."))
        await asyncio.sleep(3)
        self.assertIsNone(p.poll())
        os.write(boss, TOKEN.encode() + b"\r")
        out = (await asyncio.to_thread(p.communicate, None, 20))[0].decode()
        os.close(boss)
        os.close(screen)
        self.assertIn("doesn't look right", out)
        self.assertIn("client_id=900000000000000001&permissions=84992", out)
        self.assertNotIn(TOKEN, out)
        self.assertIn("webhooks/1/x", self.read("secrets.json"))
        await self.until(lambda: self.discord.commands, 20)
        self.assertIn("Sniper panel", words(await self.discord.command()))


class Words(unittest.TestCase):
    def test_names_in(self):
        self.assertEqual(names_in("@a, b\nc;d  a"), ["a", "b", "c", "d"])
        for text in ("", " , ", "a b!", "x" * 41, "`hi`"):
            with self.assertRaises(Problem):
                names_in(text)


if __name__ == "__main__":
    unittest.main()
