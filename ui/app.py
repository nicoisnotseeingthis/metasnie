import collections
import gc
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk

from core import config, storage
from core.names import HOT_DAYS
from core.report import duration
from core.speed import BLOCKED, LIMITED

from .backend import Backend
from .theme import PRESETS, palette

PAGES = ("Monitor", "Accounts", "Names", "Settings")
MONO = "Consolas" if sys.platform == "win32" else "Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono"
LOG_LINES = 2000


def keep_awake(on):
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000003 if on else 0x80000000)


class App(ctk.CTk):
    def __init__(self, cfg):
        ctk.set_appearance_mode("dark")
        super().__init__()
        self.cfg = cfg
        self.snap = None
        self.history = collections.deque(maxlen=LOG_LINES)
        self.found = []
        self.rates = collections.deque(maxlen=600)
        self.page = PAGES[0]
        self._save_job = None
        self._account_rows, self._account_shape = {}, None
        self.title("Meta Horizon Username Checker")
        self.geometry("1140x720")
        self.minsize(940, 600)
        self.build()
        gc.disable()    # see clean_up
        self._polls = 0
        self.backend = Backend(cfg)
        self.protocol("WM_DELETE_WINDOW", self.quit_app)
        self.after(80, self.poll)

    # ---- building blocks

    def font(self, size=13, bold=False, mono=False):
        return ctk.CTkFont(MONO if mono else None, size, "bold" if bold else "normal")

    def panel(self, parent, **grid):
        frame = ctk.CTkFrame(parent, fg_color=self.c["panel"], corner_radius=10)
        if grid:
            frame.grid(sticky="nsew", **grid)
        return frame

    def text(self, parent, text="", size=13, bold=False, color="text", **options):
        return ctk.CTkLabel(parent, text=text, font=self.font(size, bold), text_color=self.c[color],
                            fg_color="transparent", height=0, anchor="w", justify="left", **options)

    def button_colors(self, main):
        c = self.c
        return {"fg_color": c["accent" if main else "raised"], "hover_color": c["accent_hover" if main else "raised_hover"],
                "text_color": c["on_accent" if main else "text"]}

    def button(self, parent, text, command, main=False, width=0, height=32):
        return ctk.CTkButton(parent, text=text, command=command, width=width or 20 + 8 * len(text), height=height,
                             corner_radius=8, font=self.font(13, main), **self.button_colors(main))

    def entry(self, parent, hint="", width=140, **options):
        return ctk.CTkEntry(parent, placeholder_text=hint, width=width, height=34, corner_radius=8, border_width=1,
                            font=self.font(), fg_color=self.c["field"], border_color=self.c["line"],
                            text_color=self.c["text"], placeholder_text_color=self.c["dim"], **options)

    def box(self, parent, mono=True, **options):
        return ctk.CTkTextbox(parent, font=self.font(12, mono=mono), fg_color=self.c["field"], text_color=self.c["text"],
                              corner_radius=8, border_width=0, scrollbar_button_color=self.c["raised"],
                              scrollbar_button_hover_color=self.c["raised_hover"], **options)

    def switch(self, parent, text, key, after=None):
        """A toggle that is saved the moment it changes."""
        def changed():
            self.set(key, bool(toggle.get()))
            if after:
                after()
        toggle = ctk.CTkSwitch(parent, text=text, command=changed, font=self.font(), text_color=self.c["text"],
                               fg_color=self.c["line"], progress_color=self.c["accent"], button_color="#ffffff",
                               button_hover_color="#e8e6e7")
        if self.cfg.get(key):
            toggle.select()
        return toggle

    def set(self, key, value):
        if self.cfg.get(key) != value:
            self.cfg[key] = value
            self.save_soon()

    def save_soon(self):
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(400, self.save)

    def save(self):
        self._save_job = None
        try:
            config.save(self.cfg)
        except OSError as e:
            self.log(f"could not save settings: {e}", "err")

    # ---- layout

    def build(self):
        for child in self.winfo_children():
            child.destroy()
        self._account_rows, self._account_shape = {}, None
        self.c = palette(self.cfg["theme_hue"], self.cfg["theme_sat"])
        self.configure(fg_color=self.c["bg"])
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.build_side()
        self.pages = {}
        for name in PAGES:
            frame = ctk.CTkFrame(self, fg_color="transparent")
            self.pages[name] = frame
            getattr(self, f"build_{name.lower()}")(frame)
        self.show(self.page)
        for row in self.history:
            self.write_log(*row)
        self.refresh_found()
        if self.snap:
            self.update_numbers()
        self.after(50, lambda: self.attributes("-alpha", float(self.cfg["opacity"])))

    def build_side(self):
        side = ctk.CTkFrame(self, fg_color=self.c["side"], corner_radius=0, width=216)
        side.grid(row=0, column=0, sticky="ns")
        side.grid_propagate(False)
        side.grid_columnconfigure(0, weight=1)
        side.grid_rowconfigure(5, weight=1)
        self.text(side, "Horizon", 22, True).grid(row=0, column=0, sticky="w", padx=20, pady=(22, 16))
        self.tabs = {}
        for i, name in enumerate(PAGES, 1):
            tab = ctk.CTkButton(side, text=name, anchor="w", height=38, corner_radius=8, font=self.font(14),
                                fg_color="transparent", hover_color=self.c["raised"], text_color=self.c["text"],
                                command=lambda n=name: self.show(n))
            tab.grid(row=i, column=0, sticky="ew", padx=10, pady=2)
            self.tabs[name] = tab
        self.state_text = self.text(side, "Logging in\u2026", 13, color="dim", wraplength=176)
        self.state_text.grid(row=6, column=0, sticky="ew", padx=20, pady=(0, 14))
        self.claim_switch = self.switch(side, "Claim automatically", "snipe_mode")
        self.claim_switch.grid(row=7, column=0, sticky="w", padx=20, pady=(0, 14))
        self.start_button = self.button(side, "Start", self.toggle_run, main=True, height=44)
        self.start_button.grid(row=8, column=0, sticky="ew", padx=16, pady=(0, 8))
        self.pause_button = self.button(side, "Pause", self.toggle_pause, height=36)
        self.pause_button.grid(row=9, column=0, sticky="ew", padx=16, pady=(0, 18))
        self.pause_button.configure(state="disabled")

    def show(self, name):
        self.page = name
        for n, frame in self.pages.items():
            if n == name:
                frame.grid(row=0, column=1, sticky="nsew", padx=18, pady=18)
            else:
                frame.grid_forget()
            self.tabs[n].configure(fg_color=self.c["raised"] if n == name else "transparent",
                                   font=self.font(14, n == name))
        if name == "Names":
            self.load_lists()

    # ---- monitor page

    def build_monitor(self, page):
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)

        top = self.panel(page, row=0, column=0, columnspan=2)
        self.numbers = {}
        for i, (key, label) in enumerate((("speed", "checks per second"), ("pass", ""), ("hot", ""), ("claimed", ""))):
            top.grid_columnconfigure(i, weight=1, uniform="n")
            value, caption = self.text(top, "\u2014", 28, True), self.text(top, label, 12, color="dim")
            value.grid(row=0, column=i, sticky="w", padx=18, pady=(16, 0))
            caption.grid(row=1, column=i, sticky="w", padx=18, pady=(2, 10))
            self.numbers[key] = (value, caption)
        self.graph_font = self.font(11)
        self.graph = tk.Canvas(top, height=56, bg=self.c["panel"], highlightthickness=0)
        self.graph.grid(row=2, column=0, columnspan=4, sticky="ew", padx=18, pady=(0, 14))
        self.graph.bind("<Configure>", lambda _: self.draw_graph())

        tools = ctk.CTkFrame(page, fg_color="transparent")
        tools.grid(row=1, column=0, columnspan=2, sticky="ew", pady=12)
        tools.grid_columnconfigure(0, weight=2)
        tools.grid_columnconfigure(1, weight=3)
        quick = self.panel(tools, row=0, column=0, padx=(0, 6))
        quick.grid_columnconfigure(0, weight=1)
        self.text(quick, "Check one name", 13, True).grid(row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(12, 8))
        self.quick_name = self.entry(quick, "name")
        self.quick_name.grid(row=1, column=0, sticky="ew", padx=(16, 8), pady=(0, 14))
        self.quick_name.bind("<Return>", lambda _: self.quick_check())
        self.button(quick, "Check", self.quick_check).grid(row=1, column=1, padx=(0, 16), pady=(0, 14))

        swap = self.panel(tools, row=0, column=1, padx=(6, 0))
        swap.grid_columnconfigure(0, weight=1)
        self.text(swap, "Swap fire: keep trying to claim a name", 13, True).grid(row=0, column=0, columnspan=6, sticky="w",
                                                                                 padx=16, pady=(12, 8))
        self.swap_name = self.entry(swap, "name", 120)
        self.swap_name.grid(row=1, column=0, sticky="ew", padx=(16, 8), pady=(0, 14))
        self.swap_seconds, self.swap_ms = self.entry(swap, width=48), self.entry(swap, width=54)
        for i, (field, value, unit) in enumerate(((self.swap_seconds, "5", "s, every"), (self.swap_ms, "100", "ms"))):
            field.insert(0, value)
            field.grid(row=1, column=1 + 2 * i, pady=(0, 14))
            self.text(swap, unit, color="dim").grid(row=1, column=2 + 2 * i, padx=(6, 10), pady=(0, 14))
        self.swap_button = self.button(swap, "Fire", self.swap_fire)
        self.swap_button.grid(row=1, column=5, padx=(0, 16), pady=(0, 14))

        logs = self.panel(page, row=2, column=0, padx=(0, 6))
        logs.grid_columnconfigure(0, weight=1)
        logs.grid_rowconfigure(1, weight=1)
        self.text(logs, "Activity", 13, True).grid(row=0, column=0, sticky="w", padx=16, pady=10)
        self.button(logs, "Clear", self.clear_log, height=26).grid(row=0, column=1, padx=12)
        self.log_box = self.box(logs, wrap="word", state="disabled")
        self.log_box.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=8, pady=(0, 8))
        indent = round(self.font(12, mono=True).measure("00:00:00  ") * ctk.ScalingTracker.get_widget_scaling(self))
        for tag, color in (("info", "text"), ("available", "green"), ("warn", "amber"), ("err", "red"), ("time", "dim")):
            self.log_box.tag_config(tag, foreground=self.c[color], lmargin2=indent)

        side = self.panel(page, row=2, column=1, padx=(6, 0))
        side.grid_rowconfigure(1, weight=1)
        side.grid_columnconfigure(0, weight=1)
        self.found_title = self.text(side, "Found", 13, True)
        self.found_title.grid(row=0, column=0, sticky="w", padx=16, pady=10)
        self.button(side, "Save", self.save_found, height=26).grid(row=0, column=1, padx=(0, 6))
        self.button(side, "Clear", self.clear_found, height=26).grid(row=0, column=2, padx=(0, 12))
        self.found_box = self.box(side, width=250, wrap="none", state="disabled", cursor="hand2")
        self.found_box.grid(row=1, column=0, columnspan=3, sticky="nsew", padx=8, pady=(0, 8))
        self.found_box.tag_config("claimed", foreground=self.c["green"])
        self.found_box.tag_config("note", foreground=self.c["dim"])
        self.found_box.bind("<ButtonRelease-1>", self.copy_found)

    def draw_graph(self):
        g, width, height = self.graph, self.graph.winfo_width(), 56
        g.delete("all")
        if len(self.rates) < 2 or width < 50:
            g.create_line(0, height - 1, width, height - 1, fill=self.c["line"])
            return
        span = max(120, len(self.rates))
        top, step = max(max(self.rates), 10) * 1.1, width / (span - 1)
        x0 = width - step * (len(self.rates) - 1)
        points = [(x0 + i * step, height - 1 - (height - 4) * r / top) for i, r in enumerate(self.rates)]
        g.create_polygon([(x0, height), *points, (width, height)], fill=self.c["raised"], outline="")
        g.create_line(points, fill=self.c["accent"], width=2)
        minutes = -(-span // 120)
        g.create_text(0, 1, anchor="nw", text="last minute" if minutes == 1 else f"last {minutes} minutes",
                      fill=self.c["dim"], font=self.graph_font)

    def log(self, text, tag="info"):
        row = (time.strftime("%H:%M:%S"), text, tag)
        self.history.append(row)
        self.write_log(*row)

    def write_log(self, when, text, tag):
        box = self.log_box
        follow = box.yview()[1] > 0.99
        box.configure(state="normal")
        box.insert("end", f"{when}  ", "time")
        box.insert("end", f"{text}\n", tag)
        extra = int(box.index("end-1c").split(".")[0]) - LOG_LINES
        if extra > 200:
            box.delete("1.0", f"{extra}.0")
        box.configure(state="disabled")
        if follow:
            box.see("end")

    def clear_log(self):
        self.history.clear()
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def add_found(self, name, note):
        self.found = [f for f in self.found if f[0] != name] + [(name, note)]
        self.refresh_found()
        if self.cfg["copy_clipboard"]:
            self.copy(name)
        if self.cfg["sound_alert"]:
            self.beep()

    def beep(self):
        if sys.platform == "win32":
            import winsound
            threading.Thread(target=winsound.Beep, args=(1100, 150), daemon=True).start()
        else:
            self.bell()

    def refresh_found(self):
        self.found_title.configure(text=f"Found  {len(self.found)}" if self.found else "Found")
        self.found_box.configure(state="normal")
        self.found_box.delete("1.0", "end")
        for name, note in reversed(self.found):
            self.found_box.insert("end", name, "claimed" if note == "claimed" else "")
            self.found_box.insert("end", f"  {note}\n", "note")
        if not self.found:
            self.found_box.insert("end", "Free names show up here.\nClick one to copy it.", "note")
        self.found_box.configure(state="disabled")

    def copy(self, name):
        try:
            self.clipboard_clear()
            self.clipboard_append(name)
        except tk.TclError:
            pass

    def copy_found(self, event):
        row = int(self.found_box.index(f"@{event.x},{event.y}").split(".")[0]) - 1
        names = [f[0] for f in reversed(self.found)]
        if row < len(names):
            self.copy(names[row])
            self.log(f"copied {names[row]}")

    def save_found(self):
        if not self.found:
            return
        path = filedialog.asksaveasfilename(defaultextension=".txt", initialfile="available.txt")
        if path:
            storage.write_text(path, "\n".join(name for name, _ in self.found) + "\n")

    def clear_found(self):
        self.found.clear()
        self.refresh_found()

    def quick_check(self):
        name = self.quick_name.get().strip()
        if not name:
            return
        self.quick_name.delete(0, "end")

        def done(answer):
            if answer:
                text, good = answer
                self.log(text, "available" if good else "info")
                if good and not text.startswith("CLAIMED"):
                    self.add_found(name, "available")
        self.backend.call(lambda: self.backend.engine.quick_check(name), done)

    def swap_fire(self):
        name = self.swap_name.get().strip()
        try:
            seconds = min(60.0, max(0.5, float(self.swap_seconds.get().replace(",", "."))))
            every = min(5.0, max(0.05, float(self.swap_ms.get().replace(",", ".")) / 1000))
        except ValueError:
            return self.log("swap fire needs numbers for the seconds and milliseconds", "err")
        if not name:
            return self.log("type the name to claim first", "warn")
        self.swap_button.configure(state="disabled", text="Firing")
        self.log(f"trying to claim {name} for {seconds:g}s")

        def done(text):
            self.swap_button.configure(state="normal", text="Fire")
            if text:
                self.log(text, "available" if text.startswith("CLAIMED") else "warn")
        self.backend.call(lambda: self.backend.engine.claim_now(name, seconds, every), done)

    # ---- accounts page

    def build_accounts(self, page):
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        add = self.panel(page, row=0, column=0)
        add.grid_columnconfigure((0, 1), weight=1)
        self.text(add, "Add an account", 15, True).grid(row=0, column=0, sticky="w", padx=18, pady=(14, 8))
        self.new_id = self.entry(add, "Profile ID")
        self.new_fs = self.entry(add, "fs token", show="\u2022")
        self.new_id.grid(row=1, column=0, sticky="ew", padx=(18, 8), pady=(0, 16))
        self.new_fs.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(0, 16))
        self.new_fs.bind("<Return>", lambda _: self.add_account())
        self.button(add, "Add", self.add_account, main=True, width=80, height=34).grid(row=1, column=2, padx=(0, 18), pady=(0, 16))

        bar = ctk.CTkFrame(page, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", pady=12)
        bar.grid_columnconfigure(0, weight=1)
        self.switch(bar, "Never give up a name that is on my list (accounts that hold one are left alone)",
                    "protect_names").grid(row=0, column=0, sticky="w", padx=4)
        self.button(bar, "Log in again", self.relogin).grid(row=0, column=1)
        self.account_list = ctk.CTkScrollableFrame(page, fg_color=self.c["panel"], corner_radius=10,
                                                   scrollbar_button_color=self.c["raised"],
                                                   scrollbar_button_hover_color=self.c["raised_hover"])
        self.account_list.grid(row=2, column=0, sticky="nsew")
        self.account_list.grid_columnconfigure(0, weight=1)

    def update_accounts(self):
        accounts = self.snap["accounts"]
        shape = [(a["id"], a["number"], a["enabled"], a["locked"], a["sniped"]) for a in accounts]
        if shape != self._account_shape:
            self._account_shape = shape
            for child in self.account_list.winfo_children():
                child.destroy()
            self._account_rows = {a["id"]: self.account_row(i, a) for i, a in enumerate(accounts)}
            if not accounts:
                self.text(self.account_list, "No accounts yet. Without one, free names are spotted but not claimed.",
                          color="dim").grid(row=0, column=0, sticky="w", padx=12, pady=14)
        for a in accounts:
            name, status = self._account_rows[a["id"]]
            color = "green" if a["status"] == "ready" else "red" if "login" in a["status"] else "amber"
            for widget, options in ((name, {"text": a["name"] or "unknown name"}),
                                    (status, {"text": a["status"], "text_color": self.c[color]})):
                if widget.cget("text") != options["text"]:
                    widget.configure(**options)

    def account_row(self, i, a):
        row = ctk.CTkFrame(self.account_list, fg_color=self.c["field"], corner_radius=8)
        row.grid(row=i, column=0, sticky="ew", padx=6, pady=4)
        row.grid_columnconfigure(1, weight=1)
        self.text(row, str(a["number"]), 15, True, "dim", width=26).grid(row=0, column=0, rowspan=2, padx=(14, 6))
        name = self.text(row, a["name"] or "unknown name", 14, True)
        name.grid(row=0, column=1, sticky="w", pady=(10, 0))
        self.text(row, a["id"], 12, color="dim").grid(row=1, column=1, sticky="w", pady=(2, 10))
        status = self.text(row, "", 13, wraplength=210)
        status.grid(row=0, column=2, rowspan=2, padx=12)
        use = ctk.CTkSwitch(row, text="Use", width=70, font=self.font(), text_color=self.c["text"],
                            fg_color=self.c["line"], progress_color=self.c["accent"], button_color="#ffffff",
                            button_hover_color="#e8e6e7",
                            command=lambda: self.change_account(a["id"], sniper_enabled=bool(use.get())))
        if a["enabled"]:
            use.select()
        use.grid(row=0, column=3, rowspan=2, padx=(0, 6))
        if a["sniped"]:
            free = self.button(row, "Release", lambda: self.release(a))
        else:
            free = self.button(row, "Unlock" if a["locked"] else "Lock",
                               lambda: self.change_account(a["id"], locked=not a["locked"]))
        free.grid(row=0, column=4, rowspan=2, padx=3)
        self.button(row, "Test", lambda: self.test_account(a["id"])).grid(row=0, column=5, rowspan=2, padx=3)
        self.button(row, "Remove", lambda: self.remove_account(a)).grid(row=0, column=6, rowspan=2, padx=(3, 12))
        return name, status

    def accounts_job(self, change):
        claimer = self.backend.engine.claimer

        async def work():
            change(claimer.store)
            await claimer.reload()
        self.backend.call(work)

    def add_account(self):
        profile_id, fs = self.new_id.get().strip(), self.new_fs.get().strip()
        if not profile_id or not fs:
            return
        self.new_id.delete(0, "end")
        self.new_fs.delete(0, "end")
        self.accounts_job(lambda store: store.add(profile_id, fs))

    def change_account(self, profile_id, **changes):
        self.accounts_job(lambda store: store.update(profile_id, **changes))

    def release(self, a):
        if messagebox.askyesno("Release account", f"This account holds {a['sniped']}. If you release it, the next "
                                                  f"claim replaces that name and {a['sniped']} is lost.\n\nRelease it?"):
            self.change_account(a["id"], sniped=None, locked=False)

    def remove_account(self, a):
        if messagebox.askyesno("Remove account", f"Remove {a['name'] or a['id']} from this tool?"):
            self.accounts_job(lambda store: store.remove(a["id"]))

    def test_account(self, profile_id):
        claimer = self.backend.engine.claimer

        async def work():
            acc = next((x for x in claimer.accounts if x.id == profile_id), None)
            if acc:
                await claimer.refresh(acc)
                return f"{acc.label}: login works" if acc.login_ok else f"{acc.label}: login expired, add it again with a fresh fs token"

        def done(text):
            if text:
                self.log(text, "info" if "works" in text else "err")
                self.show("Monitor")
        self.backend.call(work, done)

    def relogin(self):
        claimer = self.backend.engine.claimer

        async def work():
            for acc in claimer.accounts:
                await claimer.refresh(acc)
            return sum(a.login_ok is True for a in claimer.accounts), len(claimer.accounts)
        self.backend.call(work, lambda r: r and self.log(f"{r[0]}/{r[1]} accounts logged in", "info" if r[0] == r[1] else "warn"))

    # ---- names page

    def build_names(self, page):
        page.grid_columnconfigure(0, weight=3, uniform="l")
        page.grid_columnconfigure(1, weight=2, uniform="l")
        page.grid_rowconfigure(0, weight=1)
        left = self.panel(page, row=0, column=0, padx=(0, 6))
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(2, weight=1)
        head = ctk.CTkFrame(left, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 6))
        head.grid_columnconfigure(0, weight=1)
        self.text(head, "Names to watch", 15, True).grid(row=0, column=0, sticky="w")
        self.list_menu = ctk.CTkOptionMenu(
            head, values=[""], command=self.pick_list, width=190, height=32, corner_radius=8, font=self.font(),
            dropdown_font=self.font(), fg_color=self.c["raised"], button_color=self.c["raised"], text_color=self.c["text"],
            button_hover_color=self.c["raised_hover"], dropdown_fg_color=self.c["panel"], dropdown_text_color=self.c["text"],
            dropdown_hover_color=self.c["raised"])
        self.list_menu.grid(row=0, column=1)
        self.list_info = self.text(left, "", 12, color="dim")
        self.list_info.grid(row=1, column=0, sticky="w", padx=18, pady=(0, 8))
        self.list_box = self.box(left, wrap="none")
        self.list_box.grid(row=2, column=0, sticky="nsew", padx=12)
        row = ctk.CTkFrame(left, fg_color="transparent")
        row.grid(row=3, column=0, sticky="ew", padx=12, pady=12)
        self.button(row, "Save list", self.save_list, main=True).pack(side="right")
        self.button(row, "Remove duplicates", self.dedup).pack(side="right", padx=8)
        self.button(row, "Reload", self.load_lists).pack(side="right")

        right = self.panel(page, row=0, column=1, padx=(6, 0))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(2, weight=1)
        self.text(right, "Checked extra often", 15, True).grid(row=0, column=0, sticky="w", padx=18, pady=(18, 6))
        self.text(right, "Put the names here that you want most. They get checked many times more often than the rest.",
                  12, color="dim", wraplength=225).grid(row=1, column=0, sticky="w", padx=18, pady=(0, 8))
        self.priority_box = self.box(right, wrap="none")
        self.priority_box.grid(row=2, column=0, sticky="nsew", padx=12)
        self.learned = self.text(right, "", 12, color="dim", wraplength=225)
        self.learned.grid(row=3, column=0, sticky="w", padx=18, pady=(10, 0))
        self.button(right, "Save", self.save_priority, main=True).grid(row=4, column=0, sticky="e", padx=12, pady=12)

    def load_lists(self):
        folder = storage.path_of("lists")
        os.makedirs(folder, exist_ok=True)
        extra = os.path.basename(self.cfg["priority_list"])
        files = sorted(f for f in os.listdir(folder) if f.endswith(".txt") and f != extra)
        current = os.path.basename(self.cfg["selected_list"])
        if files and current not in files:
            current = files[0]
            self.set("selected_list", f"lists/{current}")
        self.list_menu.configure(values=files or ["no lists yet"])
        self.list_menu.set(current if files else "no lists yet")
        self.fill(self.list_box, config.list_path(self.cfg))
        self.fill(self.priority_box, config.list_path(self.cfg, "priority_list"))
        self.count_list()

    def fill(self, box, path):
        try:
            with open(path, encoding="utf-8-sig") as f:
                text = f.read()
        except OSError:
            text = ""
        if text.rstrip() != box.get("1.0", "end").rstrip():
            box.delete("1.0", "end")
            box.insert("1.0", text)
        box.edit_modified(False)

    def rows(self, box):
        return [r.strip() for r in box.get("1.0", "end").splitlines() if r.strip()]

    def count_list(self):
        rows = [r for r in self.rows(self.list_box) if not r.startswith("#")]
        twins = len(rows) - len({r.lower() for r in rows})
        self.list_info.configure(text=f"{len(rows) - twins:,} names" + (f", {twins} duplicates" if twins else ""))
        book = self.backend.engine.book if hasattr(self, "backend") else None
        moved = sorted(book.entries[k].name for k in book.hot_keys() if k not in book.priority) if book else []
        self.learned.configure(text=f"Added by themselves because they changed hands in the last {HOT_DAYS} days: "
                                    + ", ".join(moved[:40]) if moved else "")

    def pick_list(self, name):
        if name.endswith(".txt"):
            self.set("selected_list", f"lists/{name}")
            self.load_lists()
            if self.snap and self.snap["running"]:
                self.log("the new list is used the next time you press Start")

    def save_list(self, rows=None):
        path = config.list_path(self.cfg) or storage.path_of("lists", "names.txt")
        if not self.cfg["selected_list"]:
            self.set("selected_list", "lists/names.txt")
        storage.write_text(path, "\n".join(rows if rows is not None else self.rows(self.list_box)) + "\n")
        self.load_lists()

    def dedup(self):
        seen, keep = set(), []
        for row in self.rows(self.list_box):
            if row.lower() not in seen:
                seen.add(row.lower())
                keep.append(row)
        self.save_list(keep)

    def save_priority(self):
        path = config.list_path(self.cfg, "priority_list")
        if path:
            storage.write_text(path, "\n".join(self.rows(self.priority_box)) + "\n")
            self.load_lists()

    # ---- settings page

    def build_settings(self, page):
        page.grid_columnconfigure((0, 1), weight=1, uniform="s")
        page.grid_rowconfigure(2, weight=1)
        box = self.panel(page, row=0, column=0, padx=(0, 6), pady=(0, 6))
        self.text(box, "Behaviour", 15, True).pack(anchor="w", padx=18, pady=(14, 8))
        for text, key in (("Keep going through the list until I press Stop", "loop_mode"),
                          ("Copy found names to the clipboard", "copy_clipboard"), ("Play a sound", "sound_alert")):
            self.switch(box, text, key).pack(anchor="w", padx=18, pady=6)

        box = self.panel(page, row=0, column=1, padx=(6, 0), pady=(0, 6))
        box.grid_columnconfigure(0, weight=1)
        self.text(box, "Speed", 15, True).grid(row=0, column=0, sticky="w", padx=18, pady=(14, 8))
        for i, (text, key) in enumerate((("Most checks at the same time", "concurrency"),
                                         ("Most checks per second", "max_per_second"),
                                         ("Answer timeout (seconds)", "timeout_total"),
                                         ("Connection timeout (seconds)", "timeout_connect")), 1):
            self.text(box, text).grid(row=i, column=0, sticky="w", padx=18, pady=5)
            self.number(box, key).grid(row=i, column=1, padx=18, pady=5)
        self.text(box, "The tool slows down by itself when it is being limited. Changes here count from the next Start.",
                  12, color="dim", wraplength=300).grid(row=5, column=0, columnspan=2, sticky="w", padx=18, pady=(8, 14))

        box = self.panel(page, row=1, column=0, padx=(0, 6), pady=(6, 0))
        box.grid_columnconfigure(0, weight=1)
        self.text(box, "Discord alerts", 15, True).grid(row=0, column=0, sticky="w", padx=18, pady=(14, 8))
        self.switch(box, "Send alerts", "webhook_enabled").grid(row=1, column=0, sticky="w", padx=18, pady=6)
        self.text(box, "Webhook URL (kept on this computer only)", 12, color="dim").grid(row=2, column=0, sticky="w", padx=18, pady=(8, 3))
        line = ctk.CTkFrame(box, fg_color="transparent")
        line.grid(row=3, column=0, sticky="ew", padx=18)
        line.grid_columnconfigure(0, weight=1)
        self.hook_url = self.entry(line, "https://discord.com/api/webhooks/\u2026", show="\u2022")
        self.hook_url.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.button(line, "Test", self.test_webhook).grid(row=0, column=1)
        self.text(box, "Extra text for \"available\" messages, {name} is filled in", 12, color="dim").grid(
            row=4, column=0, sticky="w", padx=18, pady=(12, 3))
        self.hook_text = self.entry(box, "optional")
        self.hook_text.grid(row=5, column=0, sticky="ew", padx=18, pady=(0, 16))
        for field, key in ((self.hook_url, "webhook_url"), (self.hook_text, "webhook_template")):
            if self.cfg[key]:
                field.insert(0, self.cfg[key])
            field.bind("<KeyRelease>", lambda _, f=field, k=key: self.set(k, f.get().strip()))

        box = self.panel(page, row=1, column=1, padx=(6, 0), pady=(6, 0))
        box.grid_columnconfigure(1, weight=1)
        self.text(box, "Theme", 15, True).grid(row=0, column=0, columnspan=2, sticky="w", padx=18, pady=(14, 8))
        swatches = ctk.CTkFrame(box, fg_color="transparent")
        swatches.grid(row=1, column=0, columnspan=2, sticky="w", padx=14, pady=(0, 10))
        for i, (name, (hue, sat)) in enumerate(PRESETS.items()):
            color = palette(hue, sat)["accent"]
            ctk.CTkButton(swatches, text="", width=34, height=34, corner_radius=17, fg_color=color, hover_color=color,
                          border_width=3, border_color="#ffffff" if self.cfg["preset"] == name else self.c["panel"],
                          command=lambda n=name, h=hue, s=sat: self.recolor(n, h, s)).grid(row=0, column=i, padx=3)
        for i, (text, key, low, high) in enumerate((("Hue", "theme_hue", 0, 359), ("Strength", "theme_sat", 0.1, 1.0),
                                                    ("Opacity", "opacity", 0.4, 1.0)), 2):
            self.text(box, text).grid(row=i, column=0, sticky="w", padx=(18, 12), pady=7)
            slider = ctk.CTkSlider(box, from_=low, to=high, command=lambda v, k=key: self.slide(k, v),
                                   fg_color=self.c["line"], progress_color=self.c["accent"], button_color="#ffffff",
                                   button_hover_color="#e8e6e7")
            slider.set(self.cfg[key])
            slider.grid(row=i, column=1, sticky="ew", padx=(0, 18), pady=7)
            if key != "opacity":
                slider.bind("<ButtonRelease-1>", lambda _: self.after(20, self.build))

    def number(self, parent, key):
        field = self.entry(parent, width=80, justify="right")
        field.insert(0, f"{self.cfg[key]:g}")

        def keep(_=None):
            old = self.cfg[key]
            checked = config.tidy({**self.cfg, key: field.get().replace(",", ".").strip()})[key]
            try:
                float(field.get().replace(",", "."))
            except ValueError:
                checked = old
            field.delete(0, "end")
            field.insert(0, f"{checked:g}")
            self.set(key, checked)
        field.bind("<FocusOut>", keep)
        field.bind("<Return>", keep)
        return field

    def recolor(self, preset, hue, sat):
        self.cfg.update(preset=preset, theme_hue=hue, theme_sat=sat)
        self.save_soon()
        self.build()

    def slide(self, key, value):
        if key == "opacity":
            self.attributes("-alpha", value)
            return self.set(key, round(value, 2))
        self.cfg.update({key: round(value) if key == "theme_hue" else round(value, 2), "preset": "Custom"})
        self.save_soon()

    def test_webhook(self):
        url = self.hook_url.get().strip()
        if not url:
            return messagebox.showwarning("Discord", "Paste a webhook URL first.")

        def done(result):
            if result and result[0]:
                messagebox.showinfo("Discord", "Sent. Check your channel.")
            else:
                messagebox.showwarning("Discord", f"Discord did not accept it ({result[1] if result else 'error'}).")
        self.backend.call(lambda: self.backend.engine.discord.test(url), done)

    # ---- running

    def toggle_run(self):
        engine = self.backend.engine
        self.start_button.configure(state="disabled")
        running = self.snap and self.snap["running"]
        if not running:
            self.rates.clear()
        self.backend.call(engine.stop if running else engine.start, lambda _: self.start_button.configure(state="normal"))

    def toggle_pause(self):
        engine = self.backend.engine

        async def flip():
            engine.pause(not engine.paused)
        self.backend.call(flip)

    def clean_up(self):
        """Python frees old fonts on whichever thread happens to tidy up. On the engine's thread that freezes
        the engine until the window answers, so tidying up is switched off there and done here."""
        self._polls += 1
        if self._polls % 750 == 0:
            gc.collect()
        elif self._polls % 12 == 0:
            gc.collect(1)

    def poll(self):
        self.after(80, self.poll)
        self.clean_up()
        for _ in range(500):
            if self.backend.events.empty():
                break
            self.handle(*self.backend.events.get())

    def handle(self, kind, info):
        if kind == "snapshot":
            self.snap = info
            if info["running"]:
                self.rates.append(info["per_second"])
            self.update_numbers()
        elif kind == "log":
            self.log(info["text"], info["tag"])
        elif kind == "login":
            self.log(f"{info['account']}: login expired, add it again with a fresh fs token", "err")
        elif kind == "found":
            self.add_found(info["name"], "available")
        elif kind == "claimed":
            self.add_found(info["name"], "claimed")
        elif kind == "renamed":
            if self.page == "Names" and not self.list_box.edit_modified() and not self.priority_box.edit_modified():
                self.load_lists()
        elif kind == "done":
            info["run"]()

    def update_numbers(self):
        s = self.snap
        running = s["running"]
        values = {"speed": f"{s['per_second']:.0f}" if running else "\u2014", "pass": duration(s["pass_seconds"]),
                  "hot": duration(s["hot_seconds"]), "claimed": str(s["claimed"])}
        captions = {"hot": f"for the {s['hot']} active names" if s["hot"] else "no active names yet",
                    "pass": f"for all {s['names']:,} names", "claimed": f"claimed, {s['found']} more found"}
        for key, (value, caption) in self.numbers.items():
            self.put(value, values[key])
            if key in captions:
                self.put(caption, captions[key])
        self.draw_graph()
        if s["paused"]:
            state, color = "Paused", "amber"
        elif not running:
            state, color = "Stopped", "dim"
        elif s["mode"] == LIMITED:
            state, color = "Running slower, because this connection is being limited", "amber"
        elif s["mode"] == BLOCKED:
            state, color = "Meta is blocking this connection. Waiting for it to clear", "red"
        else:
            state, color = "Running at full speed", "green"
        self.put(self.state_text, state, text_color=self.c[color])
        self.put(self.start_button, "Stop" if running else "Start", **self.button_colors(main=not running))
        self.put(self.pause_button, "Resume" if s["paused"] else "Pause")
        wanted = "normal" if running else "disabled"
        if self.pause_button.cget("state") != wanted:
            self.pause_button.configure(state=wanted)
        if running != getattr(self, "_awake", None):
            self._awake = running
            keep_awake(running)
        self.update_accounts()

    def put(self, widget, text, **more):
        if widget.cget("text") != text:
            widget.configure(text=text, **more)

    def quit_app(self):
        if self._save_job:
            self.after_cancel(self._save_job)
            self.save()
        self.withdraw()
        self.update()
        self.backend.close()
        self.destroy()


def run():
    try:
        cfg = config.load()
    except storage.DamagedFile as e:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Horizon", f"{e}\n\nFix or delete that file, then start again.")
        return
    App(cfg).mainloop()
