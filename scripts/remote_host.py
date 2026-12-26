"""Local addresses, offline pairing QR and per-device chat sessions."""
import ipaddress
import socket
import tkinter as tk
from pathlib import Path

from baton.remote_tasks import RemoteTasks


ROOT = Path(__file__).resolve().parents[1]
PRIVATE_V4 = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def local_addresses():
    """Only list locally configured IPv4 addresses; no LAN discovery or external probe."""
    try:
        rows = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        rows = []
    addresses = sorted({row[4][0] for row in rows
                        if any(ipaddress.ip_address(row[4][0]) in block for block in PRIVATE_V4)})
    return [*addresses, "127.0.0.1"]


class TaskSlot:
    """Called under the gateway's admission lock. Replace the conversation when the device changes."""
    def __init__(self, root):
        self.root = root
        self.current = RemoteTasks(root)
        self.draining = None

    def state(self):
        return self.current.state()

    def start(self, text, *, expected_revision=None):
        if self.draining is not None and not self.draining.wait_closed(0):
            raise RuntimeError("The previous device's Codex connection is closing.")
        return self.current.start(text, expected_revision=expected_revision)

    def interrupt(self, *, expected_revision=None):
        return self.current.interrupt(expected_revision=expected_revision)

    def decline(self, approval_id, *, expected_revision):
        return self.current.decline(approval_id, expected_revision=expected_revision)

    def reset(self):
        self.current.close()
        if not self.current.wait_closed(0):
            self.draining = self.current
        self.current = RemoteTasks(self.root)

    def close(self):
        self.current.close()
        if self.draining:
            self.draining.close()


def address_qr(master, url):
    """Optional offline QR of the bare address. The invitation stays on the host."""
    try:
        from reportlab.graphics.barcode.qrencoder import QRCode, QRErrorCorrectLevel
    except ImportError:
        return None
    qr = QRCode(3, QRErrorCorrectLevel.M)
    qr.addData(url)
    qr.make()
    n = qr.getModuleCount()
    border = 4
    size = n + 2 * border
    bitmap = tk.PhotoImage(master=master, width=size, height=size)
    lines = []
    for y in range(-border, n + border):
        colors = ["#15372f" if 0 <= x < n and 0 <= y < n and qr.isDark(y, x) else "#ffffff"
                  for x in range(-border, n + border)]
        lines.append("{" + " ".join(colors) + "}")
    bitmap.put(" ".join(lines))
    return bitmap.zoom(4, 4)
