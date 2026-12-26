import asyncio
import queue
import threading

from core.engine import Engine
from core.storage import DamagedFile


class Backend:
    """Runs the engine on its own thread. The window only ever talks to it through call() and the events queue."""

    def __init__(self, cfg):
        self.events = queue.SimpleQueue()
        self.engine = Engine(cfg, self._emit)
        try:
            import uvloop
            self.loop = uvloop.new_event_loop()
        except ImportError:
            self.loop = asyncio.new_event_loop()
        self._ready = None
        self._thread = threading.Thread(target=self._run, name="engine", daemon=True)
        self._thread.start()

    def _emit(self, kind, **info):
        self.events.put((kind, info))

    def _log(self, text, tag="err"):
        self._emit("log", text=text, tag=tag)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self._ready = asyncio.Event()
        self.loop.create_task(self._live())
        self.loop.run_forever()
        self.loop.close()

    async def _live(self):
        try:
            await self.engine.open()
        except Exception as e:
            self._log(str(e) if isinstance(e, DamagedFile) else f"{type(e).__name__}: {e}")
        self._ready.set()
        while True:
            self._emit("snapshot", **self.engine.snapshot())
            await asyncio.sleep(0.5)

    def call(self, work, done=None):
        """Runs `await work()` on the engine's thread, then done(result) back in the window."""
        async def job():
            await self._ready.wait()
            try:
                result = await work()
            except Exception as e:
                self._log(f"{type(e).__name__}: {e}")
                result = None
            if done:
                self._emit("done", run=lambda: done(result))
        self.loop.call_soon_threadsafe(lambda: self.loop.create_task(job()))

    def close(self, seconds=12):
        async def finish():
            try:
                await asyncio.wait_for(self.engine.close(), seconds)
            finally:
                rest = asyncio.all_tasks() - {asyncio.current_task()}
                for task in rest:
                    task.cancel()
                await asyncio.gather(*rest, return_exceptions=True)
        try:
            asyncio.run_coroutine_threadsafe(finish(), self.loop).result(seconds + 1)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(2)
