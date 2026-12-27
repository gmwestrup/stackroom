#!/usr/bin/env python3
"""Stackroom for Windows: double-click to start. Close the small window to stop."""
import importlib.util
import os
import sys
import threading
import time
import urllib.request
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "app"))
PORT = int(os.environ.get("PORT", "8790"))
URL = f"http://127.0.0.1:{PORT}"


def message(text, error=False):
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        (messagebox.showerror if error else messagebox.showinfo)("Stackroom", text)
        r.destroy()
    except Exception:
        print(text)


try:                                               # already running? just open it
    if b"Stackroom" in urllib.request.urlopen(URL, timeout=1).read(3000):
        webbrowser.open(URL)
        sys.exit()
except OSError:
    pass
missing = [m for m in ("flask", "waitress", "mutagen", "PIL", "rapidfuzz") if importlib.util.find_spec(m) is None]
if missing:
    message("One step first: double-click \u201cInstall (run once).bat\u201d in this folder, then start Stackroom again.", True)
    sys.exit(1)
import web  # noqa: E402

fault = []


def run():
    try:
        web.serve(host=os.environ.get("HOST", "127.0.0.1"), port=PORT)
    except Exception as e:
        fault.append(str(e))


threading.Thread(target=run, daemon=True).start()
for _ in range(40):
    time.sleep(0.25)
    if fault:
        message(f"Stackroom couldn't start: {fault[0]}", True)
        sys.exit(1)
    try:
        urllib.request.urlopen(URL, timeout=1)
        break
    except OSError:
        continue
if os.environ.get("STACKROOM_NO_BROWSER") != "1":
    webbrowser.open(URL)
try:
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("Stackroom")
    root.geometry("400x140")
    root.resizable(False, False)
    ttk.Label(root, text="Stackroom is running", font=("Segoe UI", 12, "bold")).pack(pady=(18, 2))
    ttk.Label(root, text="Close this window to stop it.").pack()
    ttk.Button(root, text="Open Stackroom", command=lambda: webbrowser.open(URL)).pack(pady=12)
    root.mainloop()
except Exception:
    while True:
        time.sleep(3600)
