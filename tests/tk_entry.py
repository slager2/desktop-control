"""Tiny Tk window for live tests.

Prints one JSON line with the entry's real screen geometry once it is mapped, then
"VALUE:<text>" when Enter is pressed in the entry, and exits. Closes itself after 30 s.
"""
import json
import sys
import tkinter as tk

title = sys.argv[1] if len(sys.argv) > 1 else "dc-test-entry"
root = tk.Tk()
root.title(title)
root.geometry("480x140+200+200")
entry = tk.Entry(root, font=("TkDefaultFont", 16))
entry.pack(fill="x", padx=30, pady=40)


def done(_event=None):
    sys.stdout.write("VALUE:" + entry.get() + "\n")
    sys.stdout.flush()
    root.destroy()


def report():
    root.update_idletasks()
    sys.stdout.write(json.dumps({"x": entry.winfo_rootx(), "y": entry.winfo_rooty(),
                                 "w": entry.winfo_width(), "h": entry.winfo_height()}) + "\n")
    sys.stdout.flush()


entry.bind("<Return>", done)
root.after(400, report)
root.after(30000, root.destroy)
root.lift()
root.attributes("-topmost", True)
entry.focus_force()
root.mainloop()
