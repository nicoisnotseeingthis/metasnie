import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def install(missing):
    """Someone who just updated may not have the new packages yet."""
    import tkinter as tk
    from tkinter import messagebox
    needs = os.path.join(HERE, "requirements.txt")
    root = tk.Tk()
    root.withdraw()
    if not messagebox.askyesno("Horizon", f"This version needs a few Python packages ({missing} is missing).\n\nInstall them now?"):
        return
    root.title("Horizon")
    root.geometry("320x90")
    tk.Label(root, text="Installing, this takes a minute\u2026").pack(expand=True)
    root.deiconify()
    root.update()
    failed = subprocess.call([sys.executable, "-m", "pip", "install", "-r", needs])
    root.withdraw()
    if failed:
        messagebox.showerror("Horizon", f"That didn't work. Run this in a terminal and try again:\n\n{sys.executable} -m pip install -r \"{needs}\"")
    else:
        subprocess.Popen([sys.executable, os.path.abspath(__file__)])


if __name__ == "__main__":
    sys.path.insert(0, HERE)
    try:
        from ui.app import run
    except ModuleNotFoundError as e:
        if e.name in ("tkinter", "_tkinter"):
            sys.exit("Python was installed without tkinter. On Debian/Ubuntu: sudo apt install python3-tk")
        install(e.name)
    else:
        run()
