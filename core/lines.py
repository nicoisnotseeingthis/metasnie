import asyncio
import collections
import re
import socket
import struct
import sys
from urllib.parse import urlsplit

import aiohappyeyeballs

# aiohttp hangs up after every HEAD reply that doesn't state a length, so each check used to need a new connection.
# Most of GitHub's machines can open only ~4,500 of those to one address every 4 minutes. When connections don't stay
# open after all, the other addresses that Meta's DNS gave help out.

IDLE_SECONDS = 50
BREATHER = 0.25     # Meta works on a page for ~0.1s after it answered a HEAD. The next question on that line has to wait
LOOKUP_SECONDS = 5
REMEMBER_SECONDS = 1200
_reply = re.compile(rb"HTTP/1\.([01]) (\d{3})")
_location = re.compile(rb"\r\nlocation:[ \t]*([^\r\n]*)", re.I)
_hangs_up = re.compile(rb"\r\nconnection:[ \t]*close", re.I)
_cookie = re.compile(rb"\r\nset-cookie:[ \t]*([^=;\r\n]+)=([^;\r\n]*)([^\r\n]*)", re.I)
_expired = re.compile(rb"max-age=(0|-)|expires=[^;]*1970", re.I)


class Line(asyncio.Protocol):
    """One connection that answers one question at a time and stays open for the next."""

    def __init__(self):
        self.transport = self.answer = None
        self.open, self.data, self.free_since = False, b"", 0.0

    def connection_made(self, transport):
        self.transport, self.open = transport, True

    def ask(self, question):
        self.data, self.answer = b"", asyncio.get_running_loop().create_future()
        self.transport.write(question)
        return self.answer

    def data_received(self, data):
        if self.answer is None or self.answer.done():
            return self.close()
        self.data += data
        while (end := self.data.find(b"\r\n\r\n")) >= 0:
            head, self.data = self.data[:end], self.data[end + 4:]
            first = _reply.match(head)
            if first and first[2][:1] == b"1":      # only announces the real reply
                continue
            if self.data or not first or first[1] == b"0" or _hangs_up.search(head):
                self.close()
            return first and self.answer.set_result((int(first[2]), head))
        if len(self.data) > 65536:
            self.close()

    def connection_lost(self, error):
        self.open = False
        if self.answer and not self.answer.done():
            self.answer.set_exception(error or ConnectionResetError("the connection was closed"))

    def close(self):
        self.open = False
        self.transport.abort()


class Lines:
    def __init__(self, base, headers, tls, connect_seconds):
        url = urlsplit(base)
        self.host, self.port = url.hostname, url.port or (443 if url.scheme == "https" else 80)
        self.tls = tls if url.scheme == "https" else None
        self.connect_seconds = connect_seconds
        fields = {"Host": url.netloc, **headers, "Accept": "*/*"}
        self._fields = (" HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields.items())).encode()
        self._cookies, self._rest = {}, self._fields + b"\r\n"
        self._idle, self._all = collections.deque(), set()
        self._known, self._lookup, self._looked_at = {}, None, 0.0
        self.opened = 0

    def __len__(self):
        return sum(line.open for line in self._all)

    def take(self, rest=0.0):
        """The open line that has rested longest, if that was long enough."""
        now = asyncio.get_running_loop().time()
        while self._idle:
            line = self._idle[0]
            rested = now - line.free_since
            if line.open and rested < IDLE_SECONDS:
                return self._idle.popleft() if rested >= rest else None
            self.drop(self._idle.popleft())

    def drop(self, line):
        self._all.discard(line)
        line.open = False
        line.transport.abort()

    async def _look_up(self):
        loop = asyncio.get_running_loop()
        found = await loop.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        now = loop.time()
        others = {a: seen for a, seen in self._known.items() if a not in found and now - seen < REMEMBER_SECONDS}
        self._known = {**dict.fromkeys(found, now), **others}

    async def _where(self):
        """All addresses worth trying, the newest first. The next one gets its turn when one doesn't connect quickly."""
        now = asyncio.get_running_loop().time()
        idle = self._lookup is None or self._lookup.done()
        if idle and (not self._known or now - self._looked_at >= LOOKUP_SECONDS):
            self._looked_at = now
            self._lookup = asyncio.ensure_future(self._look_up())
            self._lookup.add_done_callback(lambda task: task.cancelled() or task.exception())
        if not self._known:
            await asyncio.shield(self._lookup)
        return list(self._known)

    async def _open(self):
        sock = await aiohappyeyeballs.start_connection(await self._where(), happy_eyeballs_delay=0.25, interleave=1)
        if sys.platform != "win32":     # hang up with a reset, GitHub's network frees the port much sooner after one
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        _, line = await asyncio.get_running_loop().create_connection(
            Line, sock=sock, ssl=self.tls, server_hostname=self.host if self.tls else None)
        return line

    async def dial(self):
        line = await asyncio.wait_for(self._open(), self.connect_seconds)
        self._all.add(line)
        self.opened += 1
        return line

    async def ask(self, line, path, seconds):
        """Returns (status code, Location). The line goes back to the free ones by itself."""
        loop = asyncio.get_running_loop()
        answer = line.ask(b"HEAD " + path + self._rest)
        timer = loop.call_later(max(0.0, seconds), self._too_late, answer)
        try:
            code, head = await answer
        except BaseException:
            self.drop(line)
            raise
        finally:
            timer.cancel()
        self.give_back(line)
        self._keep_cookies(head)
        where = _location.search(head)
        return code, where[1].decode("latin-1").strip() if where else ""

    def give_back(self, line, used=True):
        if not line.open:
            self._all.discard(line)
        elif used:
            line.free_since = asyncio.get_running_loop().time()
            self._idle.append(line)
        else:
            self._idle.appendleft(line)

    def _keep_cookies(self, head):
        """Meta should see one visitor who comes back, not a new one for every check."""
        new = _cookie.findall(head)
        for name, value, rest in new:
            self._cookies.pop(name, None)
            if value and not _expired.search(rest):
                self._cookies[name] = value
        if new:
            line = b"Cookie: " + b"; ".join(b"%s=%s" % c for c in self._cookies.items()) + b"\r\n" if self._cookies else b""
            self._rest = self._fields + line + b"\r\n"

    @staticmethod
    def _too_late(answer):
        if not answer.done():
            answer.set_exception(asyncio.TimeoutError())

    def close(self):
        if self._lookup:
            self._lookup.cancel()
        for line in list(self._all):
            self.drop(line)
        self._idle.clear()
