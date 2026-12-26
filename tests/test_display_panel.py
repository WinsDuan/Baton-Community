"""Exercise the native consent UI without opening a listener or reading the desktop."""
from functools import partial, update_wrapper
import gc
import subprocess
import sys
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import display_host as host


class DisplayPanelTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        # Collect any cycles between a Tk widget and its callbacks on the Tk thread.
        gc.collect()

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk desktop unavailable")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.display = SimpleNamespace(label="Display A")
        self.screens = Mock()
        self.screens.list_displays.return_value = [self.display]
        self.screens.exclude_panel_from_capture.return_value = 100
        self.screens.DisplayTarget.return_value.closed = False
        self.addresses = self.patch("local_addresses", return_value=["10.0.0.4", "127.0.0.1"])
        self.gateway_factory = self.patch("RemoteGateway")
        self.gateway = self.gateway_factory.return_value
        self.gateway.url = "https://10.0.0.4:43210"
        self.gateway.fingerprint = ":".join(["AB"] * 32)
        self.gateway.invite.return_value = "TEST-TEST-TEST"
        self.tasks = self.patch("TaskSlot")
        self.qr = self.patch("address_qr", return_value=None)
        self.panel = host.DisplayPanel(self.root, self.screens, "10.0.0.4")

    def patch(self, name, **kwargs):
        replacement = patch.object(host, name, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def test_chooser_requests_no_capture_input_or_listener(self):
        self.assertFalse(self.panel.control.get())
        self.assertFalse(self.panel.chat.get())
        self.screens.DisplayTarget.assert_not_called()
        self.screens.exclude_panel_from_capture.assert_not_called()
        self.gateway_factory.assert_not_called()
        self.tasks.assert_not_called()

    def test_old_address_is_retired_after_network_change(self):
        self.panel.start()
        self.addresses.return_value = ["10.0.1.5", "127.0.0.1"]
        self.panel.refresh()
        self.gateway.close.assert_called_once()
        self.assertIsNone(self.panel.gateway)
        self.assertEqual(self.panel.address.get(), "10.0.1.5")
        self.assertEqual(self.panel.code.get(), "")
        self.assertIn("Network changed", self.panel.status.get())

    def test_protection_failure_keeps_sharing_off(self):
        self.screens.exclude_panel_from_capture.side_effect = OSError()
        self.panel.start()
        self.screens.DisplayTarget.assert_not_called()
        self.gateway_factory.assert_not_called()
        self.assertFalse(self.panel.code.get())

    def test_changed_address_requires_local_choice(self):
        self.addresses.return_value = ["10.0.0.5", "127.0.0.1"]
        self.panel.start()
        self.gateway_factory.assert_not_called()
        self.assertEqual(self.panel.address.get(), "10.0.0.5")

    def test_explicit_share_opens_view_only_and_stop_erases_invite(self):
        self.panel.start()
        self.screens.DisplayTarget.assert_called_once_with(self.display, panel_hwnd=100, allow_control=False)
        self.tasks.assert_not_called()
        self.assertIsNone(self.gateway_factory.call_args.args[3])
        self.assertEqual(self.gateway_factory.call_args.kwargs["page"], host.ROOT / "web" / "display.html")
        self.qr.assert_called_once_with(self.root, self.gateway.url)
        self.assertEqual(self.panel.code.get(), self.gateway.invite.return_value)
        self.panel.stop()
        self.gateway.close.assert_called_once()
        self.screens.DisplayTarget.return_value.close.assert_called_once()
        self.assertFalse(self.panel.code.get())
        self.assertIsNone(self.panel.gateway)

    def test_optional_permissions_end_with_this_share(self):
        self.panel.control.set(True)
        self.panel.chat.set(True)
        self.panel.start()
        self.screens.DisplayTarget.assert_called_once_with(self.display, panel_hwnd=100, allow_control=True)
        self.assertIs(self.gateway_factory.call_args.args[3], self.tasks.return_value)
        self.gateway.local_status.return_value = dict(paired=True, draining=False, fault=False, invite_open=False)
        self.panel.refresh()
        self.assertEqual(self.panel.status.get(), "Phone connected")
        self.assertFalse(self.panel.code.get())
        self.panel.stop()
        self.tasks.return_value.close.assert_called_once()
        self.assertFalse(self.panel.control.get())
        self.assertFalse(self.panel.chat.get())


def run_panel_case(name):
    # The full suite later runs browser workers. Give each Tcl interpreter a
    # process whose only Python thread during interpreter teardown is its owner.
    result = subprocess.run([sys.executable, "-m", "tests.test_display_panel", f"DisplayPanelTest.{name}"],
                            cwd=host.ROOT, capture_output=True, text=True, timeout=35)
    if result.returncode or "Exception ignored" in result.stderr or "Tcl_AsyncDelete" in result.stderr:
        raise AssertionError(result.stderr or f"GUI test process exited {result.returncode}")
    if "skipped=1" in result.stderr:
        raise unittest.SkipTest("Tk desktop unavailable")


def load_tests(loader, suite, pattern):
    if __name__ == "__main__":
        return suite
    return unittest.TestSuite(
        unittest.FunctionTestCase(update_wrapper(partial(run_panel_case, name), getattr(DisplayPanelTest, name)))
        for name in loader.getTestCaseNames(DisplayPanelTest)
    )


if __name__ == "__main__":
    unittest.main()
