"""The copy of the repository on this machine, and how changes made here get to GitHub."""
import asyncio
import base64
import contextlib
import json
import os
import re
import time

import aiohttp

from .storage import ROOT, DamagedFile, edit_names, path_of, read_json, write_json, write_text

KEY = path_of("creds", "github_key")
HOSTS = path_of("creds", "github_hosts")
HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
TREE = path_of("state", "share")
MEMORY = path_of("state", "shared.json")
SETTINGS = "checker_config.json"
API = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
GONE = ""       # stands for the whole file, when a list is deleted


async def git(*args, cwd=ROOT, env=None):
    p = await asyncio.create_subprocess_exec(
        "git", "-c", "user.name=bot", "-c", "user.email=bot@users.noreply.github.com", *args, cwd=cwd,
        env={**os.environ, **(env or {})},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), 60)
    except asyncio.TimeoutError:
        p.kill()
        raise RuntimeError(f"git {args[0]} took too long") from None
    if p.returncode:
        raise RuntimeError(f"git {args[0]}: {err.decode(errors='replace').strip()[-200:]}")
    return out.decode(errors="replace").strip()


async def _ask_github(token, method, path, **body):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), trust_env=True, headers=headers) as s, \
            s.request(method, f"{API}/repos/{path}", json=body or None) as r:
        text = await r.text()
        if r.status == 401:
            raise RuntimeError("GitHub doesn't know that token, or it has run out")
        if r.status in (403, 404):
            raise RuntimeError("that token isn't allowed to do this. It needs this repository, with Secrets and Actions on \"Read and write\"")
        if r.status >= 300:
            raise RuntimeError(f"GitHub answered HTTP {r.status}")
        return json.loads(text) if text else {}


async def give_accounts(token, repo, rows):
    """Puts the accounts into the secret that GitHub's copy reads when it starts."""
    from nacl.public import PublicKey, SealedBox
    key = await _ask_github(token, "GET", f"{repo}/actions/secrets/public-key")
    sealed = SealedBox(PublicKey(base64.b64decode(key["key"]))).encrypt(json.dumps(rows).encode())
    await _ask_github(token, "PUT", f"{repo}/actions/secrets/CREDS_JSON", encrypted_value=base64.b64encode(sealed).decode(), key_id=key["key_id"])


async def start_github(token, repo):
    """Starts GitHub's copy, or starts it again when it's running."""
    await _ask_github(token, "POST", f"{repo}/actions/workflows/op_checker.yml/dispatches", ref="main")


class Talk:
    """Each copy of the tool leaves a note on GitHub about how it's doing, and reads the one of the other copy.
    The notes are outside of the branches, so they start nothing, and a new one replaces the old one."""

    EVERY, LATE = 120, 600      # seconds

    def __init__(self, me, other, push):
        self.me, self.other, self._push = me, other, push
        self.heard = None

    @staticmethod
    def _place(who):
        return f"refs/status/{who.lower()}"

    async def tell(self, note):
        tree = await git("hash-object", "-t", "tree", "-w", "/dev/null")
        await self._push(await git("commit-tree", tree, "-m", json.dumps(note)), self._place(self.me))

    async def hear(self):
        place = self._place(self.other)
        try:
            await git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin", f"+{place}:{place}")
        except RuntimeError as e:
            if "remote ref" in str(e):      # it never said anything
                return
            raise
        with contextlib.suppress(ValueError, TypeError, KeyError):
            note = json.loads(await git("log", "-1", "--format=%B", place))
            self.heard = {**note, "at": float(note["at"])}

    def silent(self):
        """Seconds since the last note, or None when there never was one."""
        return max(0.0, time.time() - self.heard["at"]) if self.heard else None


class Shared:
    """Changes made on the panel. They count here at once, and on GitHub too as soon as this machine is linked with it."""

    WAIT = 15

    def __init__(self, log):
        self.log = log
        try:
            data = read_json(MEMORY, {})
        except DamagedFile:
            data = {}
        self.linked = bool(data.get("linked"))
        self.waiting = data.get("waiting") or {}        # file -> {name or setting: what it should be}
        self.sent = set()
        self._timer, self._busy = None, asyncio.Lock()
        for file, wishes in self.waiting.items():       # an update may have put the old files back
            self._apply(path_of(file), wishes)

    def names(self, file, add=(), remove=()):
        self._change(file, {**{n.lower(): n for n in add}, **{n.lower(): None for n in remove}})

    def delete(self, file):
        self.waiting.pop(file, None)
        self._change(file, {GONE: None})

    def setting(self, key, value):
        self._change(SETTINGS, {key: value})

    def _change(self, file, wishes):
        self._apply(path_of(file), wishes)
        self.waiting.setdefault(file, {}).update(wishes)
        self._save()
        self.send_soon()

    @staticmethod
    def _apply(path, wishes):
        if GONE in wishes and os.path.exists(path):
            os.remove(path)
        wishes = {k: v for k, v in wishes.items() if k != GONE}
        if path.endswith(".json"):
            write_json(path, {**read_json(path, {}), **wishes})
        elif wishes:
            edit_names(path, [n for n in wishes.values() if n], [k for k, n in wishes.items() if not n])

    def _save(self):
        write_json(MEMORY, {"linked": self.linked, "waiting": self.waiting})

    def send_soon(self):
        if self.linked and self.waiting and (self._timer is None or self._timer.done()):
            self._timer = asyncio.ensure_future(self._later())

    async def _later(self):
        await asyncio.sleep(self.WAIT)      # several clicks become one change
        await self.send()

    async def close(self):
        if self._timer and not self._timer.done():
            self._timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._timer
            await self.send()

    async def send(self):
        """Uses a second folder, so the files the tool works with stay as they are."""
        async with self._busy:
            wishes = {file: dict(rows) for file, rows in self.waiting.items()}
            if not wishes:
                return
            try:
                for attempt in range(3):
                    branch = await self._fresh_copy()
                    for file, rows in wishes.items():
                        self._apply(os.path.join(TREE, file), rows)
                    await git("add", "-A", cwd=TREE)
                    if not await git("status", "--porcelain", cwd=TREE):
                        break
                    await git("commit", "-q", "-m", "change from the panel", cwd=TREE)
                    try:
                        await self._push(branch)
                        self.sent.add(await git("rev-parse", "HEAD", cwd=TREE))
                        self.log("change from the panel saved to GitHub")
                        break
                    except RuntimeError:        # somebody else was faster
                        if attempt == 2:
                            raise
            except (OSError, RuntimeError, DamagedFile) as e:
                return self.log(f"change from the panel not saved to GitHub yet: {e}", "warn")
            for file, rows in wishes.items():
                left = {k: v for k, v in self.waiting.get(file, {}).items() if k not in rows or rows[k] != v}
                self.waiting[file] = left
            self.waiting = {file: rows for file, rows in self.waiting.items() if rows}
            self._save()
            self.send_soon()

    async def _fresh_copy(self):
        upstream = await git("rev-parse", "--abbrev-ref", "@{u}")
        await git("fetch", "-q")
        if not os.path.exists(os.path.join(TREE, ".git")):
            await git("worktree", "prune")
            await git("worktree", "add", "-q", "-f", "--detach", TREE, upstream)
        await git("reset", "-q", "--hard", upstream, cwd=TREE)
        return upstream.split("/", 1)[1]

    async def push_note(self, commit, place):
        if self.linked:
            await self._to_github(f"+{commit}:{place}")

    async def _push(self, branch, *options):
        await self._to_github(*options, what=f"HEAD:{branch}", cwd=TREE)

    async def _to_github(self, *options, what=None, cwd=ROOT):
        ssh = f"ssh -i '{KEY}' -o IdentitiesOnly=yes -o BatchMode=yes -o UserKnownHostsFile='{HOSTS}' -o StrictHostKeyChecking=yes"
        *options, what = (*options, what) if what else options
        await git("push", "-q", *options, await self._address(), what, cwd=cwd, env={"GIT_SSH_COMMAND": ssh})

    async def _address(self):
        repo = await self.repo()
        return f"git@github.com:{repo}.git" if repo else await git("remote", "get-url", "origin")

    async def repo(self):
        found = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(\.git)?/?$", await git("remote", "get-url", "origin"))
        return found[1] if found else None

    async def make_key(self):
        """The public half may be seen by everybody, the other one never leaves this machine."""
        if not os.path.exists(KEY):
            os.makedirs(os.path.dirname(KEY), exist_ok=True)
            p = await asyncio.create_subprocess_exec("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "sniper panel", "-f", KEY,
                                                     stdin=asyncio.subprocess.DEVNULL)
            if await p.wait():
                raise RuntimeError("could not make a key")
        write_text(HOSTS, HOST_KEY, private=True)
        with open(KEY + ".pub") as f:
            return f.read().strip()

    async def link(self):
        """Raises RuntimeError when GitHub doesn't let this machine write."""
        async with self._busy:
            await self._push(await self._fresh_copy(), "--dry-run")
        self.linked = True
        self._save()
        self.send_soon()

    async def only_ours(self, old, new):
        return set((await git("rev-list", f"{old}..{new}")).split()) <= self.sent

    async def github_runs(self):
        """When GitHub's copy was started, or None when it isn't running."""
        repo = await self.repo()
        if not repo:
            return None
        url = f"{API}/repos/{repo}/actions/workflows/op_checker.yml/runs?status=in_progress&per_page=1"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=True) as s, s.get(url) as r:
            rows = json.loads(await r.text()).get("workflow_runs") if r.status == 200 else None
        if rows is None:
            raise RuntimeError(f"HTTP {r.status}")
        return rows[0]["run_started_at"] if rows else None
