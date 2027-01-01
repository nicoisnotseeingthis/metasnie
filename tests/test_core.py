import asyncio
import collections
import heapq
import json
import os
import re
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]

from core import claims, config, engine, lines, meta, names, speed, storage, trace  # noqa: E402
from fake_meta import LATER, REFUSED, FakeMeta, refusal  # noqa: E402

claims.VERIFY_DELAYS = (0.02, 0.05, 0.1, 0.3, 0.4)
claims.KEEP_TRYING = 0.2
COOL = refusal("GENERIC_ERROR", "You've done this too many times. Please try again later.")
FAKE_OK = {"data": {"fxim_update_identity_username": {"identity": {"id": "1"}}}}


class ReadingReplies(unittest.TestCase):
    def test_check_replies(self):
        home = meta.HORIZON + "/"
        for code, where, expected in ((302, home, meta.FREE), (302, "https://x/login/?next=/profile/Cool/", meta.TAKEN),
                                      (302, "https://x/somewhere", meta.UNKNOWN), (404, "", meta.FREE),
                                      (200, "", meta.TAKEN), (429, "", meta.RATE), (500, "", meta.UNKNOWN)):
            self.assertEqual(meta.parse_status(code, where, "Cool"), expected, (code, where))

    def test_only_a_clear_yes_counts_as_a_claim(self):
        def reply(result):
            return json.dumps({"data": {"fxim_update_identity_username": result}})
        for text, expected in (
                (reply({"error": None, "identity": {"id": "1"}}), meta.WON),
                ("for (;;);" + reply({"identity": {"id": "1"}}), meta.WON),
                (reply({"error": {"error_code": "USERNAME_VALIDATION_FAILED"}}), meta.REJECTED),
                (reply({"error": {"description": "Username is not available"}}), meta.REJECTED),
                (reply({"error": {"description": "Please try again later"}}), meta.COOLDOWN),
                (json.dumps(REFUSED), meta.REJECTED), (json.dumps(LATER), meta.LATER), (json.dumps(COOL), meta.COOLDOWN),
                (json.dumps(LATER).replace('"reauth_accounts": []', '"reauth_accounts": [{"id": "1"}]'), meta.LOGIN),
                (reply({"error": {"mutation_error_requires_reauth": {"web_reauth": True}}}), meta.LOGIN),
                (reply(None), meta.ERROR),
                (json.dumps({"data": None, "errors": [{"message": "Rate limit exceeded"}]}), meta.COOLDOWN),
                (json.dumps({"error": 1357001, "errorSummary": "Not logged in"}), meta.LOGIN),
                ("{}", meta.ERROR), ("[]", meta.ERROR), ("<html>oops</html>", meta.ERROR), ("", meta.ERROR)):
            self.assertEqual(meta.read_claim(200, text)[0], expected, text)
        self.assertEqual(meta.read_claim(429, "")[0], meta.COOLDOWN)

    def test_capitalisations(self):
        found = meta.case_variants("abc")
        self.assertEqual(len(found), 7)
        self.assertNotIn("abc", found)
        self.assertIn("LongerNAME".lower().capitalize(), meta.case_variants("LongerNAME"))


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "creds.json")

    def test_damaged_creds_are_never_overwritten(self):
        with open(self.path, "w") as f:
            f.write('[{"PROFILE_ID": "1", "fs": "abc"')
        store = storage.Accounts(self.path)
        for action in (store.load, lambda: store.add("2", "x"), lambda: store.update("1", locked=True)):
            self.assertRaises(storage.DamagedFile, action)
        with open(self.path) as f:
            self.assertEqual(f.read(), '[{"PROFILE_ID": "1", "fs": "abc"')

    def test_old_creds_format_still_loads(self):
        with open(self.path, "w") as f:
            json.dump([{"PROFILE_ID": 123, "fs": " tok ", "username": "me"}, {"fs": "no id"}], f)
        store = storage.Accounts(self.path)
        store.update("123", locked=True)
        self.assertEqual([(r["PROFILE_ID"], r["fs"], r["locked"], r["sniper_enabled"]) for r in store.load()],
                         [("123", "tok", True, True)])
        if os.name == "posix":
            self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_only_locks_set_by_hand_count(self):
        store = storage.Accounts(self.path)
        rows = [{"PROFILE_ID": i, "fs": "x", "sniped": sniped, "locked": locked}
                for i, sniped, locked in (("1", "name", True), ("2", "null", True), ("3", None, False))]
        store.save(rows)
        self.assertEqual([r["locked"] for r in store.load()], [False, True, False])
        self.assertEqual([claims.Account(1, r).enabled for r in store.load()], [True, False, True])

    def test_a_list_with_a_broken_character_still_works(self):
        path = os.path.join(self.dir.name, "list.txt")
        with open(path, "wb") as f:
            f.write(b"Good\ncaf\xe9\nOther\n")
        self.assertEqual(storage.read_names(path), ["Good", "Other"])
        storage.rename_in_list(path, "Good", "GOOD")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"GOOD\ncaf\xe9\nOther\n")

    def test_a_damaged_history_is_ignored(self):
        store = storage.Accounts(self.path)
        for text in ("", "[]", "{", '{"held": 1, "left": {}}', '{"held": {}}', '{"held": {"1": "x"}, "left": {}}'):
            with open(store.history_path, "w") as f:
                f.write(text)
            self.assertEqual(store.history(), ({}, {}))
        store.save_history({"1": ("Name", 5)}, {f"n{i}": i for i in range(300)})
        held, left = store.history()
        self.assertEqual((held, len(left), "n299" in left, "n0" in left), ({"1": ("Name", 5)}, 200, True, False))

    def test_webhook_is_kept_out_of_the_shared_config(self):
        old = config.CONFIG, config.SECRETS
        self.addCleanup(lambda: (setattr(config, "CONFIG", old[0]), setattr(config, "SECRETS", old[1])))
        config.CONFIG, config.SECRETS = (os.path.join(self.dir.name, n) for n in ("checker_config.json", "secrets.json"))
        config.save({**config.DEFAULTS, "webhook_url": "https://discord.example/abc"})
        with open(config.CONFIG) as f:
            self.assertNotIn("discord.example", f.read())
        self.assertEqual(config.load({})["webhook_url"], "https://discord.example/abc")
        self.assertEqual(config.load({"WEBHOOK_URL": "https://other.example/x"})["webhook_url"], "https://other.example/x")


class Requests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "requests.log")

    def test_two_files_take_turns_and_nothing_gets_lost_for_the_viewer(self):
        t = trace.Trace(self.path, keep=300)
        t.add("first", "taken", "HTTP 200", 0.064)
        t.flush()
        viewer = trace.follow(self.path, {"cool"}, pause=0)
        self.assertIsNone(next(viewer))
        seen = []
        for i in range(60):
            t.add("Cool" if i % 2 else "other", "looks free", f"HTTP 302\n\t{i}", 0.05)
            t.flush()
            seen += [row for row in (next(viewer), next(viewer)) if row]
        self.assertEqual([row.split("\t")[3] for row in seen], [f"HTTP 302 {i}" for i in range(1, 60, 2)])
        self.assertEqual(sorted(os.listdir(self.dir.name)), ["requests.log", "requests.log.old"])
        self.assertLess(sum(os.path.getsize(os.path.join(self.dir.name, f)) for f in os.listdir(self.dir.name)), 800)
        self.assertEqual([row.split("\t")[3] for row in trace.past(self.path, {"cool"}, 2)], ["HTTP 302 57", "HTTP 302 59"])
        self.assertIn("looks free", trace.pretty(seen[0]))

    def test_a_full_disk_does_not_matter(self):
        t = trace.Trace(os.path.join(self.dir.name, "missing", "requests.log"))
        t.add("a", "taken", "", 0.1)
        t.flush()
        self.assertEqual(t._rows, [])


class Names(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.list = os.path.join(self.dir.name, "list.txt")
        self.now = 1_000_000.0

    def book(self, rows, priority=""):
        with open(self.list, "w") as f:
            f.write("\n".join(rows) + "\n")
        fast = os.path.join(self.dir.name, "fast.txt")
        with open(fast, "w") as f:
            f.write(priority)
        return names.NameBook(self.list, fast, os.path.join(self.dir.name, "memory.json"), lambda: self.now)

    def picks(self, book, seconds, per_second=100):
        out = []
        for i in range(int(seconds * per_second)):
            e = book.next(self.now + i / per_second)
            if e:
                out.append(e.name)
        return out

    def test_busy_names_are_checked_far_more_often(self):
        book = self.book([f"n{i}" for i in range(1000)], "n7\n")
        got = self.picks(book, 20)
        self.assertGreaterEqual(got.count("n7"), 35)
        self.assertGreater(len(set(got)), 990)

    def test_a_long_priority_list_leaves_enough_turns_for_all_others(self):
        rows = [f"n{i}" for i in range(2350)]
        book = self.book(rows, "\n".join(rows[:400]) + "\n")
        book.moved("n5")
        book.moved("n2000")
        self.picks(book, 60, 500)
        self.now += 60
        got = collections.Counter(self.picks(book, 300, 500))
        gaps = {name: 300 / got[name] for name in rows}
        self.assertLess(max(gaps["n5"], gaps["n2000"]), 0.3)
        self.assertLess(max(gaps[n] for n in rows[:400] if n != "n5"), 1.2)
        self.assertLess(max(gaps[n] for n in rows[400:]), 32)

    def test_when_everything_has_priority_nothing_is_forgotten(self):
        rows = [f"n{i}" for i in range(1000)]
        got = collections.Counter(self.picks(self.book(rows, "\n".join(rows)), 40, 500))
        self.assertGreater(min(got[name] for name in rows), 12)

    def test_a_name_that_moved_is_remembered_after_a_restart(self):
        book = self.book(["a", "b", "c"])
        book.moved("b")
        book.save()
        self.assertEqual(len(self.book(["a", "b", "c"]).hot), 1)
        self.now += 15 * 86400
        self.assertEqual(len(self.book(["a", "b", "c"]).hot), 0)

    def test_dead_names_back_off_and_survive_a_restart(self):
        book = self.book(["a", "b"])
        waits = []
        for _ in range(7):
            book.bury("a")
            waits.append(book.dead["a"]["next"] - self.now)
        self.assertEqual(waits, [60, 300, 900, 3600, 10800, 21600, 21600])
        book.save()
        again = self.book(["a", "b"])
        self.assertFalse(again.due("a"))
        self.assertLessEqual(self.picks(again, 100, 10).count("a"), 3)
        self.now += 21600
        self.assertTrue(again.due("a"))

    def test_list_edits_are_picked_up_and_renames_are_saved(self):
        book = self.book(["# notes", "Cool", "cool", "", "other"])
        self.assertEqual([e.name for e in book.entries.values()], ["Cool", "other"])
        self.assertFalse(book.reload())
        book.rename(book.entries["cool"], "COOL")
        with open(self.list) as f:
            self.assertEqual(f.read().split("\n"), ["# notes", "COOL", "cool", "", "other", ""])
        self.assertFalse(book.reload())
        with open(self.list, "a") as f:
            f.write("fresh\n")
        self.assertTrue(book.reload())
        self.assertIn("fresh", book.entries)

    def test_on_short_lists_busy_names_are_never_checked_less(self):
        book = self.book(["a", "b", "c", "d"], "a\nb\n")
        got = self.picks(book, 4)
        self.assertGreater(book.passes, 50)
        self.assertGreaterEqual(min(got.count("a"), got.count("b")), max(got.count("c"), got.count("d")))

    def test_spellings_take_turns_while_a_dead_name_waits(self):
        book = self.book(["Cool", "other"])
        entry = book.entries["cool"]
        self.assertEqual([book.spelling(entry) for _ in range(3)], ["Cool"] * 3)
        book.bury("cool")
        self.assertEqual({book.spelling(entry) for _ in range(4)}, {"Cool", "cool", "COOL"})
        book.try_soon(entry)
        self.assertEqual([book.spelling(entry) for _ in range(3)], ["Cool"] * 3)
        self.assertFalse(book.just_freed("cool"))

    def test_a_name_freed_but_refused_is_retried_quickly_at_first(self):
        book = self.book([f"n{i}" for i in range(1000)])
        book.bury("n5", was_moving=True)
        self.assertNotIn("n5", self.picks(book, 0.04))
        self.now += 2
        self.assertEqual(self.picks(book, 0.01), ["n5"])
        book.bury("n5")
        self.assertEqual(book.dead["n5"]["next"] - self.now, 4)


def drive(seconds, answers, ceiling=64, latency=0.13, timeout=1.5):
    """Runs the speed control against a pretend server. answers(now) says whether a request gets a reply."""
    s, now, events, n, sent = speed.Speed(ceiling, 0.0, timeout), 0.0, [(1.0, 0, "tick")], 0, []
    in_flight = 0
    while now < seconds:
        wait = s.wait(now, in_flight)
        if wait == 0.0 and s.mode != speed.BLOCKED:
            s.started(now)
            in_flight += 1
            n += 1
            good = answers(now)
            sent.append((now, good))
            heapq.heappush(events, (now + (latency if good else timeout), n, "ok" if good else "lost"))
            continue
        if wait is not None and now + wait < events[0][0]:
            now += max(wait, 1e-4)
            continue
        now, _, what = heapq.heappop(events)
        if what == "tick":
            s.tick(now)
            heapq.heappush(events, (now + 1.0, 0, "tick"))
        else:
            in_flight -= 1
            s.ok(latency) if what == "ok" else s.lost()
    return s, sent


class SpeedControl(unittest.TestCase):
    @staticmethod
    def quota(size=4500, window=300):
        used = {}

        def answers(now):
            used[now // window] = used.get(now // window, 0) + 1
            return used[now // window] <= size
        return answers

    def test_full_speed_when_nothing_is_wrong(self):
        s, sent = drive(20, lambda now: True)
        self.assertEqual((s.mode, s.slots), (speed.OPEN, 64))
        self.assertGreater(len(sent), 8000)

    def test_never_more_in_flight_than_asked_for(self):
        s, sent = drive(20, lambda now: True, ceiling=5)
        self.assertLessEqual(len(sent), 20 / 0.13 * 5 + 5)

    def test_settles_under_a_limit_instead_of_hammering(self):
        s, sent = drive(3600, self.quota())
        late = [good for t, good in sent if t > 600]
        self.assertEqual(s.mode, speed.LIMITED)
        self.assertLess(late.count(False) / len(late), 0.06)
        self.assertGreater(late.count(True) / 3000, 12)

    def test_a_short_hiccup_is_not_mistaken_for_a_limit(self):
        s, sent = drive(40, lambda now: not 10 < now < 12)
        self.assertEqual(s.mode, speed.OPEN)
        self.assertGreater(sum(good for t, good in sent if t > 25), 5000)

    def test_never_more_per_second_than_asked_for(self):
        s, now, sent = speed.Speed(64, cap=100), 0.0, 0
        while now < 10:
            wait = s.wait(now, 0)
            if wait:
                now += wait
                continue
            s.started(now)
            sent += 1
        self.assertAlmostEqual(sent, 1000, delta=15)

    def test_blocks_back_off(self):
        s = speed.Speed(64)
        self.assertEqual([s.block(0) for _ in range(6)], [15, 30, 60, 120, 240, 300])
        s.unblock(1000)
        self.assertEqual((s.mode, s.blocks), (speed.OPEN, 0))

    def test_after_a_block_it_restarts_at_half_speed(self):
        s = speed.Speed(64, cap=500)
        for second in range(1, 11):
            s._ok = 400
            s.tick(second)
        s.block(10)
        s.block(25)
        s.unblock(60)
        self.assertEqual((s.mode, s.cap), (speed.OPEN, 200))
        for second in range(400):
            s._ok = 200
            s.tick(60 + second)
        self.assertEqual(s.cap, 500)


class Connections(unittest.IsolatedAsyncioTestCase):
    """The connection code against servers that behave in every way a real one might."""

    REPLY = b"HTTP/1.1 302 Found\r\nLocation: https://x/profile/a/\r\n\r\n"
    GOOD = (302, "https://x/profile/a/")

    async def serve(self, talk):
        """talk(reader, writer, n) handles the n-th connection."""
        self.connections = 0

        async def accept(reader, writer):
            self.connections += 1
            try:
                await talk(reader, writer, self.connections)
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            writer.close()
        server = await asyncio.start_server(accept, "127.0.0.1", 0)
        self.addCleanup(server.close)
        self.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        pool = lines.Lines(self.url, meta.CHECK_HEADERS, None, 1.0)
        self.addCleanup(pool.close)
        return pool

    async def test_a_connection_is_used_again_unless_the_server_ends_it(self):
        for reply, expected in ((self.REPLY, 1),
                                (self.REPLY.replace(b"\r\n\r\n", b"\r\nconnection: Close\r\n\r\n"), 5),
                                (self.REPLY.replace(b"1.1", b"1.0"), 5),
                                (b"HTTP/1.1 103 Early Hints\r\nLink: x\r\n\r\n" + self.REPLY, 1),
                                (self.REPLY + b"a body that should not be here", 5)):
            async def talk(reader, writer, n):
                while await reader.readuntil(b"\r\n\r\n"):
                    writer.write(reply)
            pool = await self.serve(talk)
            for _ in range(5):
                line = pool.take() or await pool.dial()
                self.assertEqual(await pool.ask(line, b"/profile/a/", 2), self.GOOD, reply)
            self.assertEqual((self.connections, len(pool)), (expected, expected == 1), reply)

    async def test_the_connection_that_rested_longest_goes_first(self):
        async def talk(reader, writer, n):
            while await reader.readuntil(b"\r\n\r\n"):
                writer.write(self.REPLY)
        pool = await self.serve(talk)
        first, second = await pool.dial(), await pool.dial()
        for line in (first, second):
            await pool.ask(line, b"/profile/a/", 2)
        self.assertIsNone(pool.take(5))
        first.free_since -= 10
        self.assertIs(pool.take(5), first)
        pool.give_back(first, used=False)
        self.assertIs(pool.take(5), first)
        pool.give_back(first)
        self.assertIsNone(pool.take(5))
        self.assertEqual([pool.take(), pool.take(), pool.take()], [second, first, None])

    async def test_what_is_sent(self):
        seen = []

        async def talk(reader, writer, n):
            seen.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(self.REPLY)
        pool = await self.serve(talk)
        await pool.ask(await pool.dial(), meta.profile_path("na me").encode(), 2)
        first, *fields = seen[0].decode().strip().split("\r\n")
        self.assertEqual(first, "HEAD /profile/na%20me/ HTTP/1.1")
        self.assertIn(f"Host: {self.url[7:]}", fields)
        self.assertIn("Connection: keep-alive", fields)

    async def test_cookies_are_sent_back(self):
        given = [b"a=1; path=/; Secure", b"b=2=2; expires=Fri, 25-Dec-2099 10:00:00 GMT", b"", b"a=3; Max-Age=60",
                 b"a=x; Max-Age=0", b"b=deleted; expires=Thu, 01-Jan-1970 00:00:01 GMT", b""]
        seen = []

        async def talk(reader, writer, n):
            for cookie in given:
                question = await reader.readuntil(b"\r\n\r\n")
                seen.append(next((x[8:] for x in question.split(b"\r\n") if x.startswith(b"Cookie: ")), None))
                extra = b"\r\nSet-Cookie: " + cookie if cookie else b""
                writer.write(self.REPLY.replace(b"\r\n\r\n", extra + b"\r\n\r\n"))
            await reader.read()
        pool = await self.serve(talk)
        line = await pool.dial()
        for _ in given:
            self.assertEqual(await pool.ask(line, b"/profile/a/", 2), self.GOOD)
        self.assertEqual(seen, [None, b"a=1", b"a=1; b=2=2", b"a=1; b=2=2", b"b=2=2; a=3", b"b=2=2", None])

    async def test_other_known_addresses_step_in(self):
        async def talk(reader, writer, n):
            while await reader.readuntil(b"\r\n\r\n"):
                writer.write(self.REPLY)
        pool = await self.serve(talk)
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            closed_port = unused.getsockname()[1]
        good, bad = ((socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)) for port in (pool.port, closed_port))
        answers = [[good], [bad], socket.gaierror("no DNS"), [bad], [bad]]

        async def getaddrinfo(*_, **__):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        loop = asyncio.get_running_loop()
        with mock.patch.object(loop, "getaddrinfo", getaddrinfo), mock.patch.object(lines, "LOOKUP_SECONDS", 0):
            for known in ([good], [bad, good], [bad, good], [bad, good]):
                self.assertEqual(await pool.ask(await pool.dial(), b"/profile/a/", 2), self.GOOD)
                self.assertEqual(list(pool._known), known)
            with mock.patch.object(lines, "REMEMBER_SECONDS", 0):
                await pool.dial()
            self.assertEqual(list(pool._known), [bad])
        with self.assertRaises(OSError):
            await pool.dial()

    async def test_a_late_answer_is_never_taken_for_the_next_one(self):
        async def talk(reader, writer, n):
            await reader.readuntil(b"\r\n\r\n")
            await asyncio.sleep(0.2 if n == 1 else 0)
            writer.write(self.REPLY.replace(b"/a/", b"/late/") if n == 1 else self.REPLY)
            await reader.read()
        pool = await self.serve(talk)
        with self.assertRaises(asyncio.TimeoutError):
            await pool.ask(await pool.dial(), b"/profile/late/", 0.05)
        self.assertIsNone(pool.take())
        await asyncio.sleep(0.2)
        self.assertEqual(await pool.ask(await pool.dial(), b"/profile/a/", 2), self.GOOD)
        self.assertEqual(len(pool), 1)

    async def test_nonsense_is_an_error_and_not_an_answer(self):
        for reply in (b"SSH-2.0-hello\r\n\r\n", b"x" * 70000, b""):
            async def talk(reader, writer, n):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(reply)
            pool = await self.serve(talk)
            with self.assertRaises(ConnectionError):
                await pool.ask(await pool.dial(), b"/profile/a/", 2)
            self.assertEqual(len(pool), 0)

    async def test_a_connection_that_was_closed_while_waiting_is_replaced(self):
        async def talk(reader, writer, n):
            while await reader.readuntil(b"\r\n\r\n"):
                writer.write(self.REPLY)
                if n == 1:
                    return await reader.readuntil(b"\r\n\r\n")      # hangs up without answering the second question
        await self.serve(talk)
        meta.HORIZON = self.url
        tool = engine.Engine(config.tidy(dict(config.DEFAULTS)), lambda *a, **k: None)
        tool._connect()
        self.addCleanup(lambda: tool.lines.close())
        tool.dial = speed.Speed(8)
        for _ in range(3):
            self.assertEqual(await tool._ask(b"/profile/a/", tool.lines.take()), self.GOOD)
        self.assertEqual(self.connections, 2)


class Live(unittest.IsolatedAsyncioTestCase):
    """The real engine against the fake Meta."""

    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.meta = await FakeMeta().__aenter__()
        self.addAsyncCleanup(self.meta.__aexit__)
        self.meta.delay = 0.01
        meta.HORIZON = meta.ACCOUNTS = self.meta.url
        meta.API = self.meta.url + "/api/graphql/"
        self.events, self.engine = [], None
        self.store = storage.Accounts(os.path.join(self.dir.name, "creds.json"))
        self.list, self.locked = (os.path.join(self.dir.name, name) for name in ("list.txt", "locked.txt"))

    def says(self, text):
        return [i["text"] for k, i in self.events if k == "log" and text in i["text"]]

    def happened(self, kind):
        return [i for k, i in self.events if k == kind]

    async def until(self, check, seconds=6):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, "\n".join(self.says("")))
            await asyncio.sleep(0.02)

    async def launch(self, extra=(), accounts=(("1", "mine"),), count=40, **cfg):
        rows = [f"name{i}" for i in range(count)]
        self.meta.taken.update(rows)
        self.meta.taken.update(extra)
        with open(self.list, "w") as f:
            f.write("\n".join([*rows, *extra]) + "\n")
        for pid, name in accounts:
            self.meta.account(pid, name)
            self.store.add(pid, "good", name)
        self.cfg = config.tidy({**config.DEFAULTS, "selected_list": self.list, "priority_list": "", "locked_list": self.locked, "snipe_mode": True,
                                "webhook_enabled": True, "webhook_url": self.meta.url + "/hook", **cfg})
        self.store.save(self.store.load())
        with open(self.store.path) as f:
            self.original_creds = f.read()
        await self.begin()

    async def begin(self):
        self.engine = engine.Engine(self.cfg, lambda kind, **info: self.events.append((kind, info)), self.store,
                                    os.path.join(self.dir.name, "memory.json"))
        self.addAsyncCleanup(self.engine.close)
        await self.engine.open()
        self.assertTrue(await self.engine.start())
        await self.until(lambda: self.engine.book.passes >= 2)

    async def restart_like_github(self):
        """The state folder is kept, creds.json is written again from the secret."""
        await self.engine.close()
        with open(self.store.path, "w") as f:
            f.write(self.original_creds)
        await self.begin()

    def rest(self, seconds):
        patch = mock.patch.multiple(claims, REST=seconds, LET_GO=seconds)
        patch.start()
        self.addCleanup(patch.stop)

    def drop(self, *free):
        self.meta.taken -= set(free)

    def rename_by_hand(self, profile_id, name):
        self.meta.taken.discard(self.meta.accounts[profile_id]["name"])
        self.meta.account(profile_id, name)

    def on(self):
        return {i: a["name"] for i, a in self.meta.accounts.items()}

    def titles(self):
        return [h["embeds"][0]["title"] for h in self.meta.hooks]

    async def test_checks_share_a_few_connections(self):
        await self.launch(count=200)
        await self.until(lambda: self.engine.checks > 1000)
        self.assertLess(self.engine.lines.opened, 300)
        self.assertEqual(self.engine.lost, 0)

    async def test_no_check_waits_for_what_is_left_of_the_one_before(self):
        self.meta.page_work = 0.2
        await self.launch(count=200)
        await self.until(lambda: self.engine.checks > 1000)
        self.assertLess(self.engine.snapshot()["p50"], 150)

    async def test_running_out_of_new_connections_does_not_slow_down_the_open_ones(self):
        await self.launch(count=200)

        async def no_ports():
            await asyncio.sleep(0.05)
            raise asyncio.TimeoutError
        self.engine.lines._open = no_ports
        before = self.engine.checks
        await asyncio.sleep(2.5)
        self.assertGreater(self.engine.checks - before, 500)
        self.assertEqual(self.engine.speed.mode, speed.OPEN)
        self.meta.taken.discard("name7")
        await self.until(lambda: self.engine.claimed)

    async def test_no_network_is_noticed_without_hammering_and_recovers(self):
        await self.launch()
        works = self.engine.lines._open

        async def no_network():
            raise OSError("Network is unreachable")
        self.engine.lines._open = no_network
        for line in list(self.engine.lines._all):
            line.transport.abort()
        before = self.engine.lost
        await self.until(lambda: self.engine.snapshot()["mode"] == speed.LIMITED)
        self.assertLess(self.engine.lost - before, 400)
        self.assertEqual(len(self.says("can't connect to Meta")), 1)
        self.engine.lines._open = works
        await self.until(lambda: self.engine.snapshot()["mode"] == speed.OPEN, 15)

    async def test_a_freed_name_is_claimed_confirmed_and_reported_once(self):
        await self.launch()
        self.meta.taken.discard("name7")
        await self.until(lambda: self.engine.claimed and self.meta.hooks)
        self.assertEqual(self.meta.accounts["1"]["name"], "name7")
        row = self.store.load()[0]
        self.assertEqual((row["username"], row["sniped"], row["locked"]), ("name7", "name7", False))
        await asyncio.sleep(0.3)
        self.assertEqual(self.titles(), ["Claimed  name7"])
        self.assertEqual(self.meta.hooks[0]["embeds"][0]["thumbnail"]["url"], "https://example.com/name7.png?a=1&b=2")
        claim, = self.happened("claimed")
        self.assertEqual((claim["name"], claim["account"], claim["nick"]), ("name7", "account 1 (name7)", "account 1"))

    async def test_a_fake_ok_from_meta_is_not_a_claim(self):
        await self.launch()
        self.meta.claim_reply["*"] = FAKE_OK
        self.meta.taken.discard("name7")
        await self.until(lambda: "name7" in self.engine.book.dead)
        self.assertEqual((self.engine.claimed, self.engine.claimer.false_wins, self.titles()), (0, 1, []))
        self.assertEqual(self.engine.claimer.blocker(self.engine.claimer.accounts[0]), None)

    async def test_a_slow_profile_page_does_not_turn_a_win_into_a_loss(self):
        await self.launch()
        self.meta.page_lag = 0.5
        self.meta.taken -= {"name7", "name8"}
        await self.until(lambda: self.engine.claimed)
        self.assertEqual(self.engine.claimer.false_wins, 0)
        won = self.meta.accounts["1"]["name"]
        await self.until(lambda: f"Claimed  {won}" in self.titles())
        self.assertEqual({n for _, _, n in self.meta.claims}, {won})

    async def test_a_win_is_kept_when_the_profile_page_is_down(self):
        await self.launch()
        self.meta.pages_down = True
        self.meta.taken.discard("name7")
        await self.until(lambda: self.meta.hooks)
        self.assertIn("didn't load", self.meta.hooks[0]["embeds"][0]["fields"][-1]["value"])
        self.assertEqual(self.store.load()[0]["username"], "name7")

    async def test_the_message_about_a_claim_says_how_fast_it_was(self):
        self.meta.claim_delay = 0.12
        await self.launch()
        await self.until(lambda: self.engine.snapshot()["pass_seconds"])
        with mock.patch.dict(os.environ, {"RUNS_ON": "VPS"}):
            self.drop("name7")
            await self.until(lambda: self.meta.hooks)
        fields = {f["name"]: f["value"] for f in self.meta.hooks[0]["embeds"][0]["fields"]}
        self.assertEqual((fields["Claimed by"], fields["Account"]), ("**VPS**", "`account 1`"))
        self.assertRegex(fields["Checking"], r"^\*\*[1-9]\d* names/s\*\*\nanswers in \d+ms\nthis name every ")
        self.assertRegex(fields["Noticed"], r"^at most \*\*\d+ms\*\*")
        self.assertEqual(fields["Email"], "none saved for this account")
        claim, took = (int(n) for n in re.findall(r"(\d+)ms", fields["Claiming"]))
        self.assertTrue(120 <= claim <= took < 400, fields["Claiming"])
        self.assertTrue(self.says(f"the claim itself took {claim}ms"))
        self.assertTrue(self.says(f"CLAIMED name7 on account 1 (name7), which gave up mine for it, {took}ms after noticing")
                        or self.says(f"CLAIMED name7 on account 1 (name7), {took}ms after noticing"))

    async def test_an_account_claims_again_without_any_help(self):
        self.rest(0.5)
        await self.launch()
        self.drop("name1")
        await self.until(lambda: self.engine.claimed == 1)
        await asyncio.sleep(1.1)
        self.drop("name2")
        await self.until(lambda: self.engine.claimed == 2 and len(self.meta.hooks) == 2)
        self.assertEqual(self.on(), {"1": "name2"})
        self.assertTrue(self.says("CLAIMED name2 on account 1 (name2), which gave up name1 for it"))
        self.assertIn({"name": "Gave up", "value": "`name1`", "inline": True}, self.meta.hooks[1]["embeds"][0]["fields"])
        await self.until(lambda: "name1" in self.engine.book.dead)      # seen as free, but left alone
        await asyncio.sleep(0.3)
        self.assertEqual({n for _, _, n in self.meta.claims}, {"name1", "name2"})
        self.assertEqual((self.on(), self.titles()), ({"1": "name2"}, ["Claimed  name1", "Claimed  name2"]))

    async def test_accounts_never_take_each_others_old_names_in_circles(self):
        self.rest(0.5)
        await self.launch(accounts=(("1", "name1"), ("2", "name2")))
        self.drop("name3")
        await self.until(lambda: self.engine.claimed == 1)
        self.assertEqual(self.on(), {"1": "name3", "2": "name2"})
        await self.until(lambda: "name1" in self.engine.book.dead)
        self.drop("name4")
        await self.until(lambda: self.engine.claimed == 2)
        self.assertEqual(self.on(), {"1": "name3", "2": "name4"})
        await self.until(lambda: "name2" in self.engine.book.dead)
        await self.restart_like_github()
        for key in ("name1", "name2"):
            self.engine.book.revive(key)
        await self.until(lambda: {"name1", "name2"} <= set(self.engine.book.dead))
        self.assertEqual({n for _, _, n in self.meta.claims}, {"name3", "name4"})
        self.drop("name5")
        await self.until(lambda: self.engine.claimed == 1)
        self.assertEqual(self.on(), {"1": "name5", "2": "name4"})

    async def test_an_old_name_is_a_new_chance_once_somebody_else_had_it(self):
        self.rest(0.5)
        await self.launch(accounts=(("1", "name1"),))
        self.drop("name2")
        await self.until(lambda: "name1" in self.engine.book.dead)
        self.meta.taken.add("Name1")
        self.engine.book.dead["name1"]["next"], self.engine.book.entries["name1"].last = 0, -1e9
        await self.until(lambda: self.engine.renamed and "name1" not in self.engine.claimer.left)
        self.drop("Name1")
        await self.until(lambda: self.engine.claimed == 2)
        self.assertEqual(self.on(), {"1": "Name1"})

    async def test_a_new_owner_with_other_capitals_is_noticed_while_the_name_is_set_aside(self):
        self.rest(0.5)
        with mock.patch.object(names, "DEAD_GAP", 0.05):
            await self.launch(accounts=(("1", "name1"),))
            self.drop("name2")
            await self.until(lambda: "name1" in self.engine.book.dead)
            self.assertGreater(self.engine.book.dead["name1"]["next"], time.time() + 30)
            self.meta.taken.add("NAME1")
            await self.until(lambda: self.engine.renamed and "name1" not in self.engine.claimer.left)
        self.assertEqual(self.engine.book.entries["name1"].name, "NAME1")

    async def test_after_a_restart_the_tool_knows_its_names_even_when_the_profile_pages_are_down(self):
        self.rest(0.5)
        await self.launch(accounts=(("1", "plain"),))
        self.drop("name1")
        await self.until(lambda: self.engine.claimed == 1)
        self.meta.pages_down = True
        await self.restart_like_github()
        self.assertEqual(self.engine.claimer.accounts[0].name, "name1")
        self.meta.pages_down = False
        await asyncio.sleep(1.1)
        self.drop("name2")
        await self.until(lambda: self.engine.claimed == 1)
        self.assertTrue(self.says("CLAIMED name2 on account 1 (name2), which gave up name1 for it"))

    async def test_a_name_that_changed_while_we_were_off_counts_as_given_up(self):
        await self.launch(accounts=(("1", "name1"), ("2", "spare")))
        await self.engine.close()
        self.rename_by_hand("1", "temporary")
        await self.begin()
        await self.until(lambda: self.engine.claimed == 1)
        self.assertIn(self.on(), ({"1": "temporary", "2": "name1"}, {"1": "name1", "2": "spare"}))

    async def test_when_all_accounts_just_got_a_name_the_rest_is_reported_and_left_alone(self):
        await self.launch()
        self.drop("name1", "name2", "name3")
        await self.until(lambda: self.engine.claimed == 1 and self.engine.found == 2)
        got = self.on()["1"]
        self.assertEqual(set(self.engine.claimer.left) - {"mine"}, {"name1", "name2", "name3"} - {got})
        self.rest(0)
        for _ in range(3):
            tries = {key: d["tries"] for key, d in self.engine.book.dead.items() if key != "mine"}
            for key in tries:
                self.engine.book.dead[key]["next"] = 0
                self.engine.book.entries[key].last = -1e9
            await self.until(lambda: all(self.engine.book.dead[k]["tries"] > n for k, n in tries.items()))  # noqa: B023
        self.assertEqual((self.on()["1"], self.engine.claimed, self.engine.found), (got, 1, 2))

    async def test_a_name_dropped_by_hand_is_taken_back_at_once_by_a_spare_account(self):
        await self.launch(accounts=(("1", "name1"), ("2", "spare")))
        for holder, other in (("1", "2"), ("2", "1"), ("1", "2")):
            claimed, dropped = self.engine.claimed, time.monotonic()
            self.rename_by_hand(holder, f"temporary{claimed}")
            await self.until(lambda: self.engine.claimed > claimed)     # noqa: B023
            self.assertLess(time.monotonic() - dropped, 1.5)
            self.assertEqual(self.on(), {holder: f"temporary{claimed}", other: "name1"})
        self.assertEqual({n for _, _, n in self.meta.claims}, {"name1"})
        self.assertNotIn("name1", self.engine.claimer.left)

    async def test_the_account_that_dropped_a_name_takes_it_back_when_no_other_is_spare(self):
        await self.launch(accounts=(("1", "name1"), ("2", "name2")))
        self.rename_by_hand("1", "temporary")
        await self.until(lambda: self.engine.claimed == 1)
        self.assertEqual(self.on(), {"1": "name1", "2": "name2"})

    async def test_accounts_with_names_from_the_list_do_not_take_back_a_dropped_one(self):
        await self.launch(accounts=(("1", "name1"), ("2", "name2")))
        self.rename_by_hand("1", "name3")       # like the other copy of the tool does it
        await self.until(lambda: "name1" in self.engine.book.dead)
        await asyncio.sleep(0.4)
        self.assertEqual((self.on(), self.meta.claims, self.engine.found), ({"1": "name3", "2": "name2"}, [], 0))

    async def test_a_name_we_still_have_is_left_alone_when_its_page_is_missing_for_a_moment(self):
        await self.launch(accounts=(("1", "plain"), ("2", "spare")))
        self.drop("name1")
        await self.until(lambda: self.engine.claimed == 1 and self.meta.hooks)
        shots = len(self.meta.claims)
        self.drop("name1")
        await asyncio.sleep(1)
        self.meta.taken.add("name1")
        await asyncio.sleep(0.3)
        self.assertEqual((len(self.meta.claims), self.engine.found, "name1" in self.engine.book.dead), (shots, 0, False))

    async def test_a_name_that_changed_elsewhere_is_noticed_soon(self):
        with mock.patch.object(claims, "WARM_EVERY", 0.1):
            await self.launch(accounts=(("1", "plain"), ("2", "spare")))
            for pid, name in (("1", "name1"), ("2", "name2")):
                self.meta.account(pid, name)
            await self.until(lambda: [a.name for a in self.engine.claimer.accounts] == ["name1", "name2"])

    async def test_our_own_name_in_other_capitals_is_not_claimed_over_and_over(self):
        await self.launch(accounts=(("1", "COOL"), ("2", "spare")), extra=("Cool",))
        self.drop("Cool")
        await self.until(lambda: self.engine.renamed)
        shots = len(self.meta.claims)
        await asyncio.sleep(0.6)
        self.assertEqual((self.on(), len(self.meta.claims), self.engine.found), ({"1": "COOL", "2": "spare"}, shots, 0))
        self.assertEqual(self.engine.book.entries["cool"].name, "COOL")

    async def test_the_same_profile_added_twice_is_used_once(self):
        self.meta.account("1", "mine")
        with open(self.store.path, "w") as f:
            json.dump([{"PROFILE_ID": "1", "fs": "good"}, {"PROFILE_ID": "1", "fs": "stale"}], f)
        await self.launch(accounts=())
        self.assertEqual([(a.number, a.fs) for a in self.engine.claimer.accounts], [(1, "good")])
        self.assertTrue(self.says("same profile as account 1"))
        await self.engine.claimer.reload()
        self.assertEqual(len(self.engine.claimer.accounts), 1)

    async def test_a_name_meta_refuses_is_left_alone(self):
        self.meta.refused.add("ghost")
        with mock.patch.object(names, "RETRY_MOVED", (60,) * 13):
            await self.launch(extra=["ghost"])
            self.meta.taken.discard("ghost")
            await self.until(lambda: "ghost" in self.engine.book.dead)
            fired = len(self.meta.claims)
            self.assertLess(fired, 30)
            await asyncio.sleep(1)
            self.assertEqual(len(self.meta.claims), fired)
            await self.engine.close()
            await self.begin()
            await asyncio.sleep(0.5)
        self.assertEqual(len(self.meta.claims), fired)
        self.assertEqual(self.titles(), [])

    async def test_a_dead_name_that_comes_back_to_life_is_claimed(self):
        self.meta.refused.add("ghost")
        await self.launch(extra=["ghost"])
        self.meta.taken.discard("ghost")
        await self.until(lambda: "ghost" in self.engine.book.dead)
        self.meta.refused.discard("ghost")
        self.engine.book.dead["ghost"]["next"] = 0
        await self.until(lambda: self.engine.claimed)
        self.assertEqual(self.meta.accounts["1"]["name"], "ghost")

    async def test_old_refused_names_are_asked_about_instead_of_fired_at(self):
        self.meta.refused.add("ghost")
        await self.launch(extra=["ghost"])
        self.meta.taken.discard("ghost")
        await self.until(lambda: "ghost" in self.engine.book.dead)
        dead = self.engine.book.dead["ghost"]
        dead.update(next=0, moving=False)
        self.engine.book.entries["ghost"].last = -1e9
        self.meta.claims.clear()
        await self.until(lambda: dead["tries"] == 2)
        self.assertEqual(self.meta.claims, [])

    async def wait_for_release(self, *banned):
        """These names have looked free for ages, but Meta doesn't hand them out."""
        patch = mock.patch.object(engine, "ASK_EVERY", 0.1)
        patch.start()
        self.addCleanup(patch.stop)
        self.meta.refused.update(banned)
        await self.launch(extra=banned, accounts=(("1", "mine"), ("2", "spare")))
        self.drop(*banned)
        await self.until(lambda: all(name in self.engine.book.dead for name in banned) and not self.engine._handling)
        for name in banned:
            self.engine.book.dead[name] = {"since": 0, "tries": 20, "next": time.time() + 9999, "last": time.time()}
        self.engine.book.arrange()
        self.meta.asked.clear()
        self.meta.claims.clear()

    async def test_the_name_of_a_banned_account_is_claimed_soon_after_meta_releases_it(self):
        await self.wait_for_release("ghost", "ghoul")
        await self.until(lambda: len(self.meta.asked) >= 4)
        self.assertEqual({name for _, name in self.meta.asked[:2]}, {"ghost", "ghoul"})
        self.assertEqual({pid for pid, _ in self.meta.asked[:2]}, {"1", "2"})
        self.assertEqual(self.meta.claims, [])
        self.assertIn("Meta hasn't released it", self.engine._what_we_do("ghost", self.engine.book.entries["ghost"]))
        self.meta.refused.discard("ghoul")
        await self.until(lambda: self.engine.claimed == 1, 5)
        self.assertEqual(self.on(), {"1": "mine", "2": "ghoul"})
        self.assertNotIn("ghoul", self.engine.book.dead)

    async def test_a_name_that_is_only_said_to_be_available_is_not_fired_at_all_the_time(self):
        await self.wait_for_release("ghost")
        self.meta.claim_reply["*"] = REFUSED
        self.meta.refused.clear()
        await self.until(lambda: self.engine.book.dead["ghost"]["tries"] == 1, 10)
        fired = len(self.meta.claims)
        await asyncio.sleep(2.5)
        self.assertEqual((len(self.meta.claims), len(self.says("available now"))), (fired, 1))
        self.meta.claim_reply.clear()
        self.engine.book.dead["ghost"]["next"] = 0
        await self.until(lambda: self.engine.claimed == 1, 5)

    async def test_an_account_without_a_name_from_the_list_goes_first(self):
        await self.launch(accounts=(("1", "name1"), ("2", "spare")))
        self.drop("name3")
        await self.until(lambda: self.engine.claimed)
        self.assertEqual(self.on(), {"1": "name1", "2": "name3"})
        self.assertEqual({pid for _, pid, _ in self.meta.claims}, {"2"})
        self.assertFalse(self.says("gave up"))

    async def test_names_that_drop_together_go_to_different_accounts(self):
        self.meta.claim_delay = 0.1
        await self.launch(accounts=(("1", "mine"), ("2", "name2")))
        self.drop("name3", "name4")
        await self.until(lambda: self.engine.claimed == 2)
        self.assertEqual(set(self.on().values()), {"name3", "name4"})

    async def test_a_locked_account_and_a_locked_name_are_never_given_up(self):
        with open(self.locked, "w") as f:
            f.write("sniper 1\nPrecious\n")
        await self.launch(accounts=(("1", "junk"), ("2", "precious"), ("3", "name3"), ("4", "name4")))
        await self.engine.close()
        self.store.update("1", label="Sniper 1")
        await self.begin()
        self.assertTrue(self.says("Sniper 1 (junk): locked, so it won't be used to claim"))
        self.drop("name10", "name11", "name12")
        await self.until(lambda: self.engine.claimed == 2 and self.engine.found)
        self.assertEqual((self.on()["1"], self.on()["2"]), ("junk", "precious"))
        self.assertIn("CLAIMED", await self.engine.claim_now("free1"))
        self.assertIn("CLAIMED", await self.engine.claim_now("free2"))
        self.assertEqual({pid for _, pid, _ in self.meta.claims}, {"3", "4"})
        with open(self.locked, "w") as f:
            f.write("precious\n")
        self.engine.book.reload()
        self.assertEqual([a.nick for a in self.engine.claimer.ready()], ["Sniper 1", "account 3", "account 4"])

    async def test_names_can_be_protected(self):
        await self.launch(accounts=(("1", "name1"),), protect_names=True)
        self.assertTrue(self.says("holds name1, so it won't be used"))
        self.drop("name3")
        await self.until(lambda: self.engine.found)
        self.assertEqual((self.on(), self.meta.claims), ({"1": "name1"}, []))

    async def test_locks_from_older_versions_do_not_keep_an_account_from_claiming(self):
        self.meta.account("1", "name1")
        with open(self.store.path, "w") as f:
            json.dump([{"PROFILE_ID": "1", "fs": "good", "username": "name1", "sniped": "name1", "locked": True}], f)
        await self.launch(accounts=())
        self.drop("name3")
        await self.until(lambda: self.engine.claimed)
        self.assertEqual(self.on(), {"1": "name3"})

    async def test_another_account_steps_in_when_the_first_has_trouble(self):
        self.meta.claim_reply["1"] = {"errors": [{"message": "Something went wrong"}]}
        await self.launch(accounts=(("1", "mine"), ("2", "name2")))
        self.drop("name3")
        await self.until(lambda: self.engine.claimed)
        self.assertEqual(self.on(), {"1": "mine", "2": "name3"})

    async def test_try_again_later_does_not_end_a_claim(self):
        self.meta.claim_reply["1"] = LATER
        await self.launch()
        self.drop("name3")
        await self.until(lambda: len(self.meta.claims) > 10)
        self.meta.claim_reply.clear()
        await self.until(lambda: self.engine.claimed)
        self.assertEqual((self.on(), self.engine.claimer.cooldowns), ({"1": "name3"}, 0))

    async def test_shots_that_get_in_each_others_way_are_no_problem(self):
        self.meta.handover = 0.5
        await self.launch(accounts=(("1", "mine"), ("2", "name2")))
        self.drop("name3")
        await self.until(lambda: self.engine.claimed)
        self.assertGreater(len(self.meta.claims), 1)
        self.assertEqual((self.on(), self.engine.claimer.cooldowns), ({"1": "name3", "2": "name2"}, 0))
        self.assertEqual({pid for _, pid, _ in self.meta.claims}, {"1"})

    async def test_an_account_that_only_hears_try_again_later_gets_help(self):
        self.meta.claim_reply["1"] = LATER
        await self.launch(accounts=(("1", "mine"), ("2", "name2")))
        self.drop("name3")
        await self.until(lambda: self.engine.claimed)
        self.assertEqual((self.on(), self.engine.claimer.cooldowns), ({"1": "mine", "2": "name3"}, 0))

    async def test_a_name_that_is_handed_out_a_moment_after_it_looks_free(self):
        with mock.patch.object(claims, "KEEP_TRYING", 3.0), mock.patch.object(names, "RETRY_MOVED", (60,) * 13):
            await self.launch()
            self.meta.opens["name3"] = time.perf_counter() + 1.5
            self.drop("name3")
            await self.until(lambda: self.engine.claimed)
        self.assertEqual(self.on(), {"1": "name3"})
        self.assertFalse(self.says("won't hand it out"))

    async def test_an_account_that_is_quietly_refused_does_not_hold_up_the_others(self):
        self.rest(0.5)
        self.meta.claim_reply["1"] = REFUSED
        await self.launch(accounts=(("1", "mine"), ("2", "other")))
        self.drop("name3")
        await self.until(lambda: self.engine.claimed == 1)
        self.assertEqual(self.on(), {"1": "mine", "2": "name3"})
        self.assertTrue(self.says("account 1 (mine): Meta didn't let this account change its name"))
        await asyncio.sleep(1.1)
        self.meta.claims.clear()
        self.drop("name4")
        await self.until(lambda: self.engine.claimed == 2)
        self.assertEqual({pid for _, pid, _ in self.meta.claims}, {"2"})

    async def test_an_account_whose_wins_are_never_real_goes_last(self):
        self.meta.claim_reply["1"] = FAKE_OK
        with mock.patch.object(names, "RETRY_MOVED", (0,) * 13):
            await self.launch(accounts=(("1", "mine"), ("2", "name2")))
            self.drop("name3")
            await self.until(lambda: self.engine.claimed)
        self.assertEqual((self.on(), self.engine.claimer.false_wins), ({"1": "mine", "2": "name3"}, 1))
        self.assertTrue(self.says("account 1 (mine): Meta didn't let this account change its name"))

    async def test_a_name_that_nobody_really_gets_is_not_held_against_the_accounts(self):
        self.meta.claim_reply["*"] = FAKE_OK
        with mock.patch.object(names, "RETRY_MOVED", (0,) * 13):
            await self.launch(accounts=(("1", "mine"), ("2", "name2")))
            self.drop("name3")
            await self.until(lambda: self.engine.claimer.false_wins >= 3)
        self.assertEqual([self.engine.claimer.status(a) for a in self.engine.claimer.accounts], ["ready", "ready"])
        self.meta.taken.add("name3")
        self.meta.claim_reply.clear()
        self.drop("name4")
        await self.until(lambda: "name4" in self.on().values())
        self.assertEqual(self.on()["1"], "name4")

    async def test_a_refused_name_that_got_an_owner_while_we_were_off_is_watched_again(self):
        self.meta.refused.add("ghost")
        await self.launch(extra=["ghost"])
        self.drop("ghost")
        await self.until(lambda: "ghost" in self.engine.book.dead)
        self.engine.book.dead["ghost"]["next"] = time.time() + 9999
        await self.engine.close()
        self.meta.refused.clear()
        self.meta.taken.add("ghost")
        await self.begin()
        await self.until(lambda: "ghost" not in self.engine.book.dead)
        self.drop("ghost")
        await self.until(lambda: self.engine.claimed)

    async def test_one_account_never_throws_a_fresh_win_away(self):
        self.meta.claim_delay = 0.05
        await self.launch()
        self.meta.taken -= {"name1", "name2", "name3"}
        await self.until(lambda: self.engine.claimed)
        first = self.meta.accounts["1"]["name"]
        await asyncio.sleep(0.8)
        self.assertEqual(self.meta.accounts["1"]["name"], first)
        self.assertEqual(self.engine.claimed, 1)
        self.assertTrue(self.says("not claimed: account 1"))

    async def test_new_capitalisation_updates_the_list(self):
        await self.launch(extra=["Cool"])
        self.meta.taken.discard("Cool")
        self.meta.taken.add("COOL")
        await self.until(lambda: self.engine.renamed)
        with open(self.list) as f:
            self.assertIn("COOL", f.read().split())
        self.assertEqual(self.happened("renamed"), [{"old": "Cool", "new": "COOL"}])
        await self.engine.close()
        self.assertEqual(self.titles(), ["Capitalisation changed"])

    async def test_when_everything_looks_free_nothing_is_claimed(self):
        await self.launch()
        self.meta.mode = "bounce"
        await self.until(lambda: self.engine.speed.mode == speed.BLOCKED)
        await asyncio.sleep(0.5)
        self.assertEqual((self.engine.claimed, self.engine.found, self.titles()), (0, 0, []))
        self.assertLessEqual(len({n for _, _, n in self.meta.claims}), 2)
        self.engine.speed.resume_at = 0
        await self.until(lambda: self.engine.speed.blocks == 2)
        self.meta.mode = "normal"
        self.engine.speed.resume_at = 0
        await self.until(lambda: self.engine.speed.mode != speed.BLOCKED)
        self.meta.taken.discard("name9")
        await self.until(lambda: self.engine.claimed)

    async def test_when_every_name_looks_taken_it_notices_and_waits(self):
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(engine, "SANITY_EVERY", 1).start()
        await self.launch()
        await asyncio.sleep(1.5)
        self.assertEqual((self.engine.speed.mode, self.engine.blocks), (speed.OPEN, 0))
        self.meta.mode = "wall"
        self.meta.taken.discard("name9")
        await self.until(lambda: self.engine.speed.mode == speed.BLOCKED)
        self.assertTrue(self.says("Meta says 'taken' even for names that nobody has"))
        self.engine.speed.resume_at = 0
        await self.until(lambda: self.engine.speed.blocks == 2)
        self.meta.mode = "normal"
        self.engine.speed.resume_at = 0
        await self.until(lambda: self.engine.claimed)

    async def look(self, *names):
        return [line async for line in self.engine.look(names)]

    async def test_a_name_is_explained_in_plain_words(self):
        await self.launch(extra=("Cool",))
        self.meta.refused.add("name4")
        self.meta.taken -= {"name4", "Cool"}
        self.meta.taken.add("COOL")
        await self.until(lambda: "name4" in self.engine.book.dead)
        await self.engine.close()
        said = await self.look("name4", "name5", "COOL", "stranger", "mine")
        text = "\n".join(said)
        self.assertEqual(said[0], "Meta answers this machine normally.")
        self.assertIn("name4: its page looks free, but Meta's own name check says: taken. So nobody can claim it", text)
        self.assertIn("The tool couldn't get it", text)
        self.assertIn("name5: taken\n   It's on your list and gets checked all the time.", text)
        self.assertIn("COOL: taken", text)
        self.assertIn("stranger: AVAILABLE\n   It's not on your list, so the tool doesn't watch it.", text)
        self.assertIn("mine: taken\n   account 1 has it.", text)
        self.meta.mode = "wall"
        said = await self.look("stranger")
        self.assertIn("Meta is limiting this machine", said[0])
        self.assertIn("name check says it's free, but its page says: taken", said[1])
        self.assertEqual(self.engine.claimed, 0)

    async def test_blocked_from_the_very_start(self):
        self.meta.mode = "bounce"
        with self.assertRaises(AssertionError):
            await self.launch()
        self.assertEqual(self.engine.speed.mode, speed.BLOCKED)
        self.assertEqual((self.meta.claims, self.engine.found), ([], 0))

    async def test_a_cooling_account_rests_while_the_other_claims(self):
        self.meta.claim_reply["1"] = COOL
        await self.launch(accounts=(("1", "mine"), ("2", "spare")))
        self.meta.refused.add("name4")
        self.meta.taken.discard("name4")
        await self.until(lambda: "name4" in self.engine.book.dead)
        self.assertIn("cooling down", self.engine.claimer.blocker(self.engine.claimer.accounts[0]))
        self.assertIsNone(self.engine.claimer.blocker(self.engine.claimer.accounts[1]))
        self.meta.claims.clear()
        self.meta.taken.discard("name5")
        await self.until(lambda: self.engine.claimed)
        self.assertEqual({pid for _, pid, _ in self.meta.claims}, {"2"})

    async def test_an_expired_login_is_reported_once(self):
        self.meta.account("9", "gone", fs="new")
        self.store.add("9", "stale", "gone")
        await self.launch()
        await self.until(lambda: self.meta.hooks)
        self.assertEqual(self.titles(), ["Account login expired"])
        self.assertEqual([self.engine.claimer.blocker(a) for a in self.engine.claimer.accounts], ["login expired", None])
        await self.engine.claimer.refresh(self.engine.claimer.accounts[0])
        self.assertEqual(len(self.happened("login")), 1)

    async def test_stopping_mid_claim_still_reports_the_win(self):
        self.meta.claim_delay = 0.4
        await self.launch()
        self.meta.taken.discard("name5")
        await self.until(lambda: self.meta.claims)
        await self.engine.close()
        self.assertEqual((self.engine.claimed, self.titles()), (1, ["Claimed  name5"]))

    async def test_stopping_works_even_when_a_connection_is_freed_at_that_very_moment(self):
        await self.launch()
        for turns in range(5):
            self.engine.lines.take = lambda: None
            self.engine.dial.wait = lambda *_: 0.4
            await self.until(lambda: not self.engine._in_flight)
            self.engine._slot.set()
            for _ in range(turns):
                await asyncio.sleep(0)
            _, late = await asyncio.wait([asyncio.ensure_future(self.engine.stop())], timeout=3)
            self.assertFalse(late, turns)
            await self.engine.start()

    async def test_start_right_after_stop_waits_for_the_claim_that_is_going_through(self):
        self.meta.claim_delay = 0.4
        await self.launch()
        self.meta.taken.discard("name5")
        await self.until(lambda: self.meta.claims)
        stops = [asyncio.ensure_future(self.engine.stop()) for _ in range(2)]
        await asyncio.sleep(0.05)
        self.assertEqual(await asyncio.gather(self.engine.start(), self.engine.start()), [True, True])
        self.assertTrue(all(job.done() for job in stops))
        self.assertEqual(self.engine.claimed, 1)
        await self.until(lambda: self.engine.book.passes >= 2)
        self.assertEqual((len(self.says("watching")), len(self.says("stopped"))), (2, 1))

    async def test_an_unexpected_problem_does_not_end_the_run(self):
        with mock.patch.object(engine, "CARRY_ON_AFTER", 0.05):
            await self.launch()
            book, next_name = self.engine.book, self.engine.book.next
            book.next = mock.Mock(side_effect=[RuntimeError("one"), RuntimeError("two")])
            self.engine.speed.tick = mock.Mock(side_effect=[ValueError("three"), None, None, None])
            await self.until(lambda: self.engine.speed.tick.call_count >= 2)
            book.next = next_name
            before = self.engine.checks
            await self.until(lambda: self.engine.checks > before + 50)
        self.assertTrue(self.engine.running)
        self.assertEqual(len(self.says("unexpected problem, carrying on")), 2)

    async def test_without_accounts_free_names_are_still_announced_once(self):
        await self.launch(accounts=(), snipe_mode=False, webhook_template="go get {name}")
        self.meta.taken.discard("name6")
        await self.until(lambda: self.engine.found and self.meta.hooks)
        await asyncio.sleep(0.4)
        self.assertEqual(self.titles(), ["Available  name6"])
        self.assertEqual(self.meta.hooks[0]["embeds"][0]["description"], "go get name6")

    async def test_discord_retries_and_notices_a_deleted_webhook(self):
        await self.launch(accounts=(), snipe_mode=False)
        self.meta.hook_status = [429, 500]
        self.engine.discord.problem("one", "x")
        await self.until(lambda: len(self.meta.hooks) == 3, 8)
        self.meta.hook_status = [404]
        self.engine.discord.problem("two", "x")
        await self.until(lambda: self.says("no longer exists"))
        self.engine.discord.problem("three", "x")
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.meta.hooks), 4)

    async def test_single_pass_mode_stops_by_itself(self):
        self.meta.delay = 0
        with self.assertRaises(AssertionError):
            await self.launch(loop_mode=False)
        self.assertFalse(self.engine.running)
        self.assertEqual({self.meta.checked[f"name{i}"] for i in range(40)}, {1})

    async def test_swap_fire_keeps_trying_until_the_name_drops(self):
        await self.launch()
        job = asyncio.ensure_future(self.engine.claim_now("name8", 3.0, 0.05))
        await asyncio.sleep(0.6)
        self.meta.taken.discard("name8")
        self.assertIn("CLAIMED name8", await job)
        self.assertGreater(len(self.meta.claims), 5)

    async def test_swap_fire_moves_a_name_between_two_accounts(self):
        await self.launch(accounts=(("1", "name1"), ("2", "name2")))
        job = asyncio.ensure_future(self.engine.claim_now("name1", 3.0, 0.05))
        await asyncio.sleep(0.4)
        self.rename_by_hand("1", "temporary")
        self.assertIn("CLAIMED name1 on account 2", await job)
        self.assertEqual({pid for _, pid, _ in self.meta.claims}, {"2"})

    async def test_quick_check(self):
        await self.launch(snipe_mode=False)
        self.assertEqual(await self.engine.quick_check("name1"), ("name1: taken", False))
        self.assertEqual(await self.engine.quick_check("unused"), ("unused is AVAILABLE", True))


if __name__ == "__main__":
    unittest.main()
