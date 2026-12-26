"""Open the local Windows consent panel for sharing one physical display."""
import argparse
import time
import tkinter as tk
from tkinter import ttk

from baton.remote_gateway import RemoteGateway
from scripts.remote_host import ROOT, TaskSlot, address_qr, local_addresses


BG, FG, MUTED, BUTTON = "#252525", "#f4f4f4", "#bcbcbc", "#393939"


class DisplayPanel:
    def __init__(self, root, screens, bind=None):
        self.root, self.screens = root, screens
        self.gateway = self.target = self.tasks = None
        self.next_address_check = 0
        self.qr = None
        self.displays = {}
        root.title("Baton · Share display")
        root.configure(bg=BG)
        root.resizable(False, False)
        self.body = tk.Frame(root, bg=BG, padx=24, pady=18)
        self.body.pack(fill="both", expand=True)
        self.address = tk.StringVar(root, value=bind or "")
        self.display = tk.StringVar(root)
        self.control = tk.BooleanVar(root, value=False)
        self.chat = tk.BooleanVar(root, value=False)
        self.status = tk.StringVar(root)
        self.code = tk.StringVar(root)
        self.chooser()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(500, self.refresh)

    def clear(self):
        for child in self.body.winfo_children():
            child.destroy()
        self.qr = None

    def label(self, parent, text="", *, variable=None, font=("Segoe UI", 10), color=FG):
        return tk.Label(parent, text=text, textvariable=variable, font=font, bg=BG, fg=color,
                        anchor="w", justify="left", wraplength=480)

    def button(self, parent, title, command, primary=False):
        return tk.Button(parent, text=title, command=command, font=("Segoe UI", 10),
                         fg=BG if primary else FG, bg=FG if primary else BUTTON, relief="flat",
                         padx=14, pady=5, bd=0)

    def chooser(self, message=""):
        self.clear()
        self.label(self.body, "Share display", font=("Segoe UI", 20, "bold")).pack(anchor="w")
        choices = tk.Frame(self.body, bg=BG)
        choices.pack(fill="x", pady=(14, 7))
        choices.columnconfigure(1, weight=1)
        try:
            self.displays = {screen.label: screen for screen in self.screens.list_displays()}
        except (OSError, RuntimeError):
            self.displays = {}
        addresses = [ip for ip in local_addresses() if ip != "127.0.0.1"]
        for row, (title, variable, values) in enumerate((
                ("Display", self.display, list(self.displays)), ("Local address", self.address, addresses))):
            if variable.get() not in values:
                variable.set(values[0] if values else "")
            self.label(choices, title).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
            ttk.Combobox(choices, textvariable=variable, values=values, width=36, state="readonly").grid(
                row=row, column=1, sticky="ew", pady=3)
        self.control.set(False)
        self.chat.set(False)
        for variable, title in ((self.control, "Allow mouse clicks and typing"),
                                (self.chat, "Allow Codex chat with my account")):
            tk.Checkbutton(self.body, text=title, variable=variable, bg=BG, fg=FG, selectcolor=BUTTON,
                           activebackground=BG, activeforeground=FG, font=("Segoe UI", 10),
                           highlightthickness=0).pack(anchor="w")
        self.label(self.body, "The paired device will see everything on this display. "
                   "You can stop sharing here.", color=MUTED).pack(anchor="w", pady=(10, 5))
        self.status.set(message)
        if not self.displays:
            self.status.set("No display found. Connect one and reopen this panel.")
        elif not addresses:
            self.status.set("Connect this computer to a private Wi-Fi or Ethernet network, then reopen.")
        self.label(self.body, variable=self.status, color=MUTED).pack(anchor="w")
        start = self.button(self.body, "Share this display", self.start, primary=True)
        start.pack(anchor="w", pady=(3, 0))
        if not (addresses and self.displays):
            start.configure(state="disabled")

    def start(self):
        if self.gateway is not None:
            return
        if (self.address.get() == "127.0.0.1" or self.address.get() not in local_addresses()
                or self.display.get() not in self.displays):
            self.chooser("Check the display and network, then choose Share this display again.")
            return
        stage = "protect this panel from capture"
        try:
            hwnd = self.screens.exclude_panel_from_capture(self.root.winfo_id())
            stage = "open the selected display"
            self.target = self.screens.DisplayTarget(self.displays[self.display.get()], panel_hwnd=hwnd,
                                                     allow_control=self.control.get())
            if self.chat.get():
                stage = "prepare Codex chat"
                self.tasks = TaskSlot(ROOT / "sandbox" / "remote-tasks")
            stage = "start the private HTTPS listener"
            self.gateway = RemoteGateway(self.address.get(), 0, self.target, self.tasks,
                                         page=ROOT / "web" / "display.html",
                                         on_session_end=self.tasks.reset if self.tasks else None)
            self.gateway.__enter__()
            stage = "create the pairing code"
            self.code.set(self.gateway.invite())
            self.pairing()
        except Exception:
            self.stop(f"Could not {stage}. Sharing is off.")

    def pairing(self):
        self.clear()
        self.label(self.body, "Pair phone", font=("Segoe UI", 20, "bold")).pack(anchor="w")
        mode = "Control enabled" if self.control.get() else "View only"
        self.label(self.body, f"{self.display.get()}  ·  {mode}", color=MUTED).pack(anchor="w")
        self.label(self.body, "Use the same Wi-Fi. Scan or open this address on your phone.",
                   color=MUTED).pack(anchor="w", pady=(10, 0))
        row = tk.Frame(self.body, bg=BG)
        row.pack(fill="x", pady=(8, 4))
        details = tk.Frame(row, bg=BG)
        details.pack(side="left")
        self.label(details, self.gateway.url, font=("Consolas", 12)).pack(anchor="w")
        self.label(details, "Pairing code", color=MUTED).pack(anchor="w", pady=(10, 0))
        self.label(details, variable=self.code, font=("Consolas", 17, "bold")).pack(anchor="w")
        self.status.set("Waiting for phone")
        self.label(details, variable=self.status, color=MUTED).pack(anchor="w")
        self.qr = address_qr(self.root, self.gateway.url)
        if self.qr is not None:
            tk.Label(row, image=self.qr, bg="white", bd=0).pack(side="right", padx=(10, 0))
        self.label(self.body, "Match the certificate SHA-256 before entering the code.",
                   color=MUTED).pack(anchor="w", pady=(6, 0))
        digest = self.gateway.fingerprint.split(":")
        fingerprint = "\n".join(":".join(digest[i:i+16]) for i in range(0, len(digest), 16))
        self.label(self.body, fingerprint, font=("Consolas", 10)).pack(anchor="w")
        if self.control.get():
            self.label(self.body, "After pairing, switch to the app you want to control.",
                       color=MUTED).pack(anchor="w", pady=(8, 0))
        actions = tk.Frame(self.body, bg=BG)
        actions.pack(anchor="w", pady=(15, 0))
        self.button(actions, "Stop sharing", self.stop, primary=True).pack(side="left", padx=(0, 8))
        self.renew_button = self.button(actions, "New code", self.renew)
        self.renew_button.pack(side="left")
        self.button(actions, "Minimize", self.root.iconify).pack(side="left", padx=(8, 0))

    def renew(self):
        try:
            self.code.set(self.gateway.invite())
        except RuntimeError:
            self.stop("Could not renew the code. Sharing stopped.")

    def refresh(self):
        if self.gateway is not None:
            try:
                now = time.monotonic()
                if now >= self.next_address_check:
                    self.next_address_check = now + 3
                    if self.address.get() not in local_addresses():
                        self.stop("Network changed. Choose Share this display for a new address and code.")
                        self.root.after(500, self.refresh)
                        return
                status = self.gateway.local_status()
                if self.target.closed or status["fault"]:
                    self.stop("The display session ended.")
                else:
                    if not status["invite_open"]:
                        self.code.set("")
                    text = ("Phone connected" if status["paired"] else "Disconnecting" if status["draining"]
                            else "Waiting for phone" if status["invite_open"] else "Select New code to pair.")
                    self.status.set(text)
                    self.renew_button.configure(state="disabled" if status["paired"] or status["draining"]
                                                else "normal")
            except Exception:
                self.stop("The display session ended.")
        self.root.after(500, self.refresh)

    def end_session(self):
        self.code.set("")
        failure = False
        for resource in (self.gateway, self.target, self.tasks):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    failure = True
        self.gateway = self.target = self.tasks = None
        return failure

    def stop(self, message="Sharing stopped."):
        if self.end_session():
            message = "Session cleanup failed. Close and reopen Baton."
            self.clear()
            self.label(self.body, message).pack()
        else:
            self.chooser(message)

    def close(self):
        self.end_session()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", help="preselect an assigned private IPv4 address")
    args = parser.parse_args()
    from baton import remote_display
    root = tk.Tk()
    panel = DisplayPanel(root, remote_display, bind=args.bind)
    try:
        root.mainloop()
    finally:
        if panel.gateway is not None:
            panel.end_session()


if __name__ == "__main__":
    main()
