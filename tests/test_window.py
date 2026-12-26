import gc
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

try:
    import customtkinter  # noqa: F401
    import tkinter
    tkinter.Tk().destroy()
    screen = True
except Exception:       # no tkinter, no customtkinter or no display
    screen = False


@unittest.skipUnless(screen, "needs a screen and customtkinter")
class Window(unittest.TestCase):
    def setUp(self):
        from core import config, meta, storage
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        for module, name, value in ((storage, "ROOT", self.dir), (config, "CONFIG", self.dir + "/checker_config.json"),
                                    (config, "SECRETS", self.dir + "/secrets.json"),
                                    (meta, "HORIZON", "http://127.0.0.1:9"), (meta, "ACCOUNTS", "http://127.0.0.1:9")):
            self.addCleanup(setattr, module, name, getattr(module, name))
            setattr(module, name, value)
        os.makedirs(self.dir + "/lists")
        with open(self.dir + "/lists/names.txt", "w") as f:
            f.write("Alpha\nbeta\nBETA\n")
        from ui.app import App
        self.errors = []
        self.app = App(config.load({}))
        self.app.report_callback_exception = lambda *error: self.errors.append(error)
        self.addCleanup(gc.enable)

    def wait(self, ready, seconds=5):
        end = time.monotonic() + seconds
        while not ready():
            self.assertLess(time.monotonic(), end)
            self.app.update()
            time.sleep(0.01)

    def test_every_page_and_button_works_and_the_engine_never_frees_window_parts(self):
        app = self.app
        self.assertFalse(gc.isenabled())
        self.wait(lambda: app.snap)
        for page in ("Accounts", "Names", "Settings", "Monitor"):
            app.show(page)
            app.update()
        self.assertEqual(app.cfg["selected_list"], "lists/names.txt")
        app.show("Names")
        app.dedup()
        with open(self.dir + "/lists/names.txt") as f:
            self.assertEqual(f.read(), "Alpha\nbeta\n")
        app.start_button.invoke()
        self.wait(lambda: app.snap["running"])
        app.recolor("Blue", 198, 0.72)
        app.start_button.invoke()
        self.wait(lambda: not app.snap["running"])
        app.quit_app()
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
