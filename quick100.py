#!/usr/bin/env python3
"""Quick 100: a small control window for the Icom IC-9700."""
import json
import os
import queue
import threading
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:
    raise SystemExit("This Python has no Tk support. Install it with:\n"
                     "  macOS (Homebrew): brew install python-tk\n"
                     "  Debian/Ubuntu:    sudo apt install python3-tk")

from icom9700 import BAND_NAMES, MAIN, SUB, Radio, RadioError, Session, same_band

STEPS = (10, 25, 50, 100, 500)
POLL_SECONDS = 1.0
CONFIG = Path(__file__).resolve().parent / ".quick100.json"


def load_config():
    try:
        data = json.loads(CONFIG.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(data):
    fd = os.open(str(CONFIG), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)


def format_hz(hz):
    return "%d.%03d.%03d" % (hz // 1_000_000, hz // 1000 % 1000, hz % 1000) if hz else "---.---.---"


class Worker(threading.Thread):
    """Does all radio I/O. Reports back through the events queue."""

    def __init__(self, settings, events):
        super().__init__(daemon=True)
        self.settings, self.events = settings, events
        self.jobs = queue.Queue()  # callables taking (radio), or None to stop
        self.freqs = [0, 0]

    def emit(self, kind, value=None):
        self.events.put((self, kind, value))

    def show(self, band, hz):
        self.freqs[band] = hz
        self.emit("freqs", list(self.freqs))

    def refresh(self, radio):
        self.freqs = radio.read_both()
        self.emit("freqs", list(self.freqs))

    def step(self, radio, band, delta):
        self.show(band, radio.step(band, delta))

    def quick_data(self, radio):
        try:
            self.freqs = radio.quick_data()
        except RadioError:
            self.refresh(radio)  # It may have been partly applied.
            raise
        self.emit("freqs", list(self.freqs))
        return "Quick Data set"

    def poll(self, radio):
        reading = radio.read_selected()
        if reading:
            band, hz = reading
            if same_band(hz, self.freqs[1 - band]):
                self.refresh(radio)  # Main and Sub were exchanged on the radio.
            elif hz != self.freqs[band]:
                self.show(band, hz)

    def run(self):
        session = None
        error = "Disconnected"
        poll_failed = False
        try:
            session = Session(**self.settings)
            radio = Radio(session)
            self.emit("connected")
            self.jobs.put(self.refresh)
            while True:
                try:
                    job = self.jobs.get(timeout=POLL_SECONDS)
                except queue.Empty:
                    job = self.poll
                if job is None:
                    break
                polling = job == self.poll
                try:
                    message = job(radio)
                    if poll_failed or not polling:
                        self.emit("status", message or "Connected")
                    poll_failed = False
                except RadioError as e:
                    poll_failed = polling
                    self.emit("status", str(e))
        except (RadioError, OSError) as e:
            error = str(e)
        except Exception as e:
            error = "Unexpected error: %r" % e
        finally:
            if session:
                session.close()
            self.emit("disconnected", error)


class App:
    def __init__(self, root):
        self.root = root
        self.worker = None
        self.events = queue.Queue()
        self.config = load_config()
        step = self.config.get("step")
        self.step_index = STEPS.index(step) if step in STEPS else 0
        root.title("Quick 100")
        root.resizable(False, False)
        body = ttk.Frame(root, padding=12)
        body.grid()

        self.controls = []
        self.freq_labels = []
        for band in (MAIN, SUB):
            ttk.Label(body, text=BAND_NAMES[band].upper()).grid(row=band, column=0, sticky="w")
            label = ttk.Label(body, text=format_hz(0), font=("Courier", 28), width=12, anchor="e")
            label.grid(row=band, column=1, padx=10, pady=4)
            self.freq_labels.append(label)
            for column, text, sign in ((2, "\u2212", -1), (3, "+", 1)):
                self.button(body, text, lambda b=band, s=sign: self.on_step(b, s), 3).grid(
                    row=band, column=column, padx=2)

        bar = ttk.Frame(body)
        bar.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        self.button(bar, "Quick Data", lambda: self.submit("quick_data", "Setting up\u2026")).pack(side="left")
        self.step_button = ttk.Button(bar, command=self.next_step)
        self.step_button.pack(side="left", padx=6)
        self.button(bar, "Refresh", lambda: self.submit("refresh")).pack(side="left")
        self.connect_button = ttk.Button(bar, text="Connect", command=self.on_connect)
        self.connect_button.pack(side="right")

        self.form = ttk.Frame(body)
        self.form.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        self.form.columnconfigure(1, weight=1)
        self.fields = {}
        for row, (key, text) in enumerate((("host", "Radio address"), ("username", "Network user"),
                                           ("password", "Password"))):
            ttk.Label(self.form, text=text).grid(row=row, column=0, sticky="w", padx=(0, 8))
            entry = ttk.Entry(self.form, show="\u2022" if key == "password" else "")
            entry.insert(0, str(self.config.get(key, "")))
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            entry.bind("<Return>", lambda _e: self.on_connect())
            self.fields[key] = entry
        self.remember = tk.BooleanVar(value="password" in self.config)
        ttk.Checkbutton(self.form, text="Save password and connect at startup",
                        variable=self.remember).grid(row=3, column=1, sticky="w")

        self.status = ttk.Label(body, text="Not connected", wraplength=400)
        self.status.grid(row=4, column=0, columnspan=4, sticky="w", pady=(10, 0))

        self.show_step()
        self.set_connected(False)
        root.protocol("WM_DELETE_WINDOW", root.quit)
        root.after(50, self.drain_events)
        if self.config.get("password"):
            self.on_connect()

    def button(self, parent, text, command, width=None):
        """A button that works only while connected."""
        b = ttk.Button(parent, text=text, command=command)
        if width:
            b.configure(width=width)
        self.controls.append(b)
        return b

    def set_connected(self, connected):
        for b in self.controls:
            b.state(["!disabled" if connected else "disabled"])
        if connected:
            self.form.grid_remove()
        else:
            self.form.grid()

    def show_step(self):
        self.step_button.configure(text="Step: %d Hz" % STEPS[self.step_index])

    def next_step(self):
        self.step_index = (self.step_index + 1) % len(STEPS)
        self.show_step()
        self.config["step"] = STEPS[self.step_index]
        self.save_settings()

    def on_step(self, band, sign):
        delta = sign * STEPS[self.step_index]
        self.worker.jobs.put(lambda radio, w=self.worker: w.step(radio, band, delta))

    def submit(self, name, status=None):
        if status:
            self.status.configure(text=status)
        self.worker.jobs.put(getattr(self.worker, name))

    def on_connect(self):
        if self.worker:
            self.worker.jobs.put(None)
            return
        settings = {k: e.get() if k == "password" else e.get().strip() for k, e in self.fields.items()}
        if not all(settings.values()):
            self.status.configure(text="Enter the radio's address, network user and password.")
            return
        self.status.configure(text="Connecting\u2026")
        self.connect_button.configure(text="Cancel")
        self.worker = Worker(settings, self.events)
        self.worker.start()

    def drain_events(self):
        while not self.events.empty():
            worker, kind, value = self.events.get()
            if worker is not self.worker:
                continue
            if kind == "freqs":
                for label, hz in zip(self.freq_labels, value):
                    label.configure(text=format_hz(hz))
            elif kind == "status":
                self.status.configure(text=value)
            elif kind == "connected":
                self.set_connected(True)
                self.connect_button.configure(text="Disconnect")
                self.status.configure(text="Connected")
                self.remember_settings(worker.settings)
            elif kind == "disconnected":
                self.worker = None
                self.set_connected(False)
                self.connect_button.configure(text="Connect")
                self.status.configure(text=value)
                for label in self.freq_labels:
                    label.configure(text=format_hz(0))
        self.root.after(50, self.drain_events)

    def remember_settings(self, settings):
        self.config.update(settings)
        if not self.remember.get():
            del self.config["password"]
        self.save_settings()

    def save_settings(self):
        try:
            save_config(self.config)
        except OSError as e:
            self.status.configure(text="Settings were not saved: %s" % e)

    def shutdown(self):
        if self.worker:
            self.worker.jobs.put(None)
            self.worker.join(5)


def main():
    root = tk.Tk()
    app = App(root)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()


if __name__ == "__main__":
    main()
