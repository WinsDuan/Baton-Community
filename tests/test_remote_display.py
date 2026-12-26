"""Selected-display tests. No test captures a real screen or dispatches OS input."""
import base64
import ctypes as ct
import io
import struct
import time
import unittest
from unittest.mock import patch

from PIL import Image
import win32gui as G

from baton import remote_display as d


class NativePixelTests(unittest.TestCase):
    def test_real_gdi_copy_known_memory_dc(self):
        width, height = 3, 2
        dc = G.CreateCompatibleDC(0)
        bitmap = old = None
        try:
            header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
            bits = ct.c_void_p()
            bitmap = d._create_dib(dc, header, 0, ct.byref(bits), None, 0)
            self.assertTrue(bitmap and bits.value)
            old = G.SelectObject(dc, bitmap)
            # Distinct top-left, top-right and bottom-left prove row order, offsets and BGR conversion.
            colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (5, 7, 11), (13, 17, 19), (23, 29, 31)]
            raw = b"".join(bytes((b, g, r, 0)) for r, g, b in colors)
            ct.memmove(bits.value, raw, len(raw))
            img = d._copy_pixels(dc, width, height)
            self.assertEqual([img.getpixel((i % width, i // width)) for i in range(6)], colors)
            # Exercise the real HALFTONE StretchBlt on an existing selected DIB.
            # A panel covering the full source must redact *before* resampling.
            screen = d.Display("memory", (-3, 0, 0, 2), False)
            with patch.object(d, "_MAX_EDGE", 2):
                compact = d._capture_surface(dc, screen, None)
                self.assertEqual(compact.size, (2, 1))
                self.assertNotEqual(compact.getpixel((0, 0)), compact.getpixel((1, 0)))
                masked = d._capture_surface(dc, screen, screen.bounds)
                self.assertEqual(masked.getextrema(), ((38, 38), (38, 38), (38, 38)))
                # A driver refusing StretchBlt still copies the same selected DC and redacts if required.
                with patch.object(d, "_stretch_blt", return_value=0):
                    recovered = d._capture_surface(dc, screen, None)
                self.assertEqual(recovered.size, masked.size)
                self.assertNotEqual(recovered.getpixel((0, 0)), recovered.getpixel((1, 0)))
        finally:
            if old:
                G.SelectObject(dc, old)
            if bitmap:
                G.DeleteObject(bitmap)
            G.DeleteDC(dc)

    def test_absolute_mapping_includes_left_monitor_and_last_pixel(self):
        layout = [d.Display("A", (-1920, -120, 0, 1080), False), d.Display("B", (0, 0, 2560, 1600), True)]
        for point in ((-1920, -120), (-1919, -119), (-1, 1079), (0, 0), (2559, 1599)):
            dx, dy = d._absolute(point, layout)
            self.assertEqual((dx*4480//65536-1920, dy*1720//65536-120), point)

    def test_compact_portrait_gdi_copy_and_mask_before_filtering(self):
        width, height = 1080, 1920
        screen = d.Display("memory", (-width, -120, 0, height-120), False)
        dc = G.CreateCompatibleDC(0)
        self.addCleanup(G.DeleteDC, dc)
        header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ct.c_void_p()
        bitmap = d._create_dib(dc, header, 0, ct.byref(bits), None, 0)
        self.assertTrue(bitmap and bits.value)
        self.addCleanup(G.DeleteObject, bitmap)
        self.addCleanup(G.SelectObject, dc, G.SelectObject(dc, bitmap))
        # Only the covered area differs from the redaction color. Any bleed
        # from the white pixels outside the scaled panel is observable.
        scene = Image.new("RGB", (width, height), (38, 38, 38))
        scene.paste((255, 255, 255), (17, 21, 93, 105))
        ct.memmove(bits.value, scene.tobytes("raw", "BGRX"), width * height * 4)
        with patch.object(d, "_bitblt", wraps=d._bitblt) as full_copy:
            image = d._capture_surface(dc, screen, None, max_edge=960)
            full_copy.assert_not_called()
        self.assertEqual(image.size, (540, 960))
        self.assertEqual(image.getpixel((20, 20)), (255, 255, 255))
        mask = (-width+17, -120+21, -width+93, -120+105)
        redacted = d._capture_surface(dc, screen, mask, max_edge=960)
        self.assertEqual(redacted.size, image.size)
        self.assertEqual(redacted.getextrema(), ((38, 38),) * 3)
        with patch.object(d, "_stretch_blt", return_value=0):
            fallback = d._capture_surface(dc, screen, None, max_edge=960)
        self.assertEqual(fallback.size, image.size)
        self.assertEqual(fallback.getpixel((20, 20)), (255, 255, 255))

    def test_hit_testing_rejects_clipped_panel_elevated_and_host_windows(self):
        def clip(pointer):
            rect = ct.cast(pointer, ct.POINTER(d.wt.RECT)).contents
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, 1000, 900
            return True
        self.enterContext(patch.object(d, "_get_clip", side_effect=clip))
        self.enterContext(patch.object(d.win32api, "GetAsyncKeyState", return_value=0))
        self.enterContext(patch.object(G, "WindowFromPoint", return_value=202))
        self.enterContext(patch.object(G, "GetAncestor", return_value=201))
        self.enterContext(patch.object(G, "IsWindowEnabled", return_value=True))
        self.enterContext(patch.object(G, "IsWindowVisible", return_value=True))
        self.enterContext(patch.object(d, "_on_current_desktop", return_value=True))
        identity = self.enterContext(patch.object(d.win32process, "GetWindowThreadProcessId", return_value=(8, 9)))
        standard = self.enterContext(patch.object(d, "_standard_process", return_value=True))
        focus = (10, d.os.getpid(), 20, 0, 0, 0, 35)  # Local panel is foreground; another app is tappable.
        panel = (10, 10, 90, 80)
        self.assertEqual(d._hit((300, 300), panel, focus), (202, 201, 8, 9))
        for point in ((30, 25), (1001, 300)):
            with self.assertRaises(d.WindowUnavailable):
                d._hit(point, panel, focus)
        standard.return_value = False
        with self.assertRaises(d.WindowUnavailable):
            d._hit((300, 300), panel, focus)
        standard.return_value = True
        identity.return_value = (8, d.os.getpid())
        with self.assertRaises(d.WindowUnavailable):
            d._hit((300, 300), panel, focus)

    def test_real_mouse_packet_format_without_system_injection(self):
        packets = []
        def record(count, events, size):
            self.assertEqual(size, 40 if ct.sizeof(ct.c_void_p) == 8 else 28)
            packets.extend((e.kind, e.mouse.dx, e.mouse.dy, e.mouse.flags) for e in events)
            return count
        layout = [d.Display("a", (-200, 0, 0, 100), False), d.Display("b", (0, 0, 200, 100), True)]
        with patch.object(d, "_send_input", side_effect=record):
            d._system_click((-190, 33), layout)
        dx, dy = d._absolute((-190, 33), layout)
        self.assertEqual(packets, [(0, dx, dy, 0xC001), (0, 0, 0, 2), (0, 0, 0, 4)])


class DisplayTargetTests(unittest.TestCase):
    def setUp(self):
        self.screen = d.Display("B", (-1920, -100, 0, 980), False)
        self.image = Image.new("RGB", (960, 540), (23, 45, 67))
        self.focus = (100, 123, 101, 0, 0, 0, 99)
        self.editor = (101, 100, 911, 123)
        self.layout = self.mock("list_displays", [self.screen])
        self.session = self.mock("_active_desktop", True)
        self.protected = self.mock("_protected", True)
        self.mock("_standard_process", True)
        self.current = self.mock("_focus", self.focus)
        self.mask = self.mock("_panel_rect", None)
        self.capture = self.mock("_capture", self.image)
        self.cursor = self.mock("G.GetCursorInfo", (0, 0, (0, 0)))
        self.dispatch = self.mock("_system_click", None)
        self.hit = self.mock("_hit", self.editor)
        self.mock("_editable", True)
        self.mock("G.GetClassName", "Edit")
        self.text = self.mock("_send", 0)
        self.target = d.DisplayTarget(self.screen, panel_hwnd=20, allow_control=True)

    def mock(self, name, result):
        return self.enterContext(patch("baton.remote_display." + name, return_value=result))

    def frame(self):
        return self.target.frame()["frame_id"]

    def test_capture_is_deferred_jpeg_from_one_selected_display(self):
        self.capture.assert_not_called()
        frame = self.target.frame()
        self.capture.assert_called_once_with(self.screen, None)
        self.assertEqual(frame["mime"], "image/jpeg")
        with Image.open(io.BytesIO(base64.b64decode(frame["image"]))) as image:
            self.assertEqual(image.size, self.image.size)
            self.assertEqual(image.format, "JPEG")

    def test_low_quality_preserves_input_coordinates_and_frame_authorization(self):
        self.image.paste(Image.effect_noise(self.image.size, 30).convert("RGB"))
        normal, low = self.target.frame_jpeg(), self.target.frame_jpeg(quality=55)
        self.assertEqual((normal["width"], normal["height"]), (low["width"], low["height"]))
        self.assertLess(len(low["image"]), len(normal["image"]))
        self.target.click(low["frame_id"], 16, 22)
        self.dispatch.assert_called_once_with((-1887, -55), [self.screen])
        with self.assertRaises(ValueError):
            self.target.frame_jpeg(quality=12)

    def test_patch_uses_previous_hashes_and_full_frame_click_coordinates(self):
        base = self.target.frame_jpeg(max_edge=960)
        self.image.paste("white", (890, 520, 930, 540))
        with patch.object(d, "_tile", wraps=d._tile) as tiles:
            patch_frame = self.target.frame_jpeg(max_edge=960, base_id=base["frame_id"])
            self.assertEqual(tiles.call_count, 15 * 9)
        self.assertEqual(patch_frame["base_id"], base["frame_id"])
        self.assertEqual((patch_frame["width"], patch_frame["height"]), (960, 540))
        self.assertEqual(patch_frame["rect"], [832, 512, 128, 28])
        with Image.open(io.BytesIO(patch_frame["image"])) as patch_image:
            self.assertEqual(patch_image.size, (128, 28))
            self.assertGreater(min(patch_image.getpixel((78, 18))), 220)
        still = self.target.frame_jpeg(max_edge=960, base_id=patch_frame["frame_id"])
        self.assertEqual((still["rect"], still["image"]), ([0, 0, 0, 0], b""))
        self.assertNotEqual(still["frame_id"], patch_frame["frame_id"])
        self.target.click(still["frame_id"], 910, 530)
        self.dispatch.assert_called_once_with((-99, 961), [self.screen])
        self.assertNotIn("rect", self.target.frame_jpeg(max_edge=960, base_id=still["frame_id"]))

    def test_cursor_patch_clears_old_pointer_and_never_changes_click_proof(self):
        self.cursor.return_value = (1, 50, (-1720, 0))  # (100, 50)
        base = self.target.frame_jpeg()
        self.assertEqual(self.target.frame_jpeg(base_id=base["frame_id"])["image"], b"")
        self.cursor.return_value = (1, 50, (-1620, 20))  # (150, 60)
        self.current.return_value = (*self.focus[:-1], 100)
        moved = self.target.frame_jpeg(base_id=base["frame_id"])
        self.assertEqual(moved["rect"], [96, 48, 80, 32])
        with Image.open(io.BytesIO(moved["image"])) as image:
            self.assertLess(max(image.getpixel((7, 10))), 100)
            self.assertGreater(min(image.getpixel((57, 20))), 200)
        self.assertEqual(self.image.getpixel((153, 68)), (23, 45, 67))
        self.target.click(moved["frame_id"], 153, 68)
        self.dispatch.assert_called_once_with((-1613, 37), [self.screen])

    def test_pointer_shape_clipping_hide_and_unavailable_info(self):
        self.cursor.return_value = (1, 50, (-8, 974))
        base = self.target.frame_jpeg()
        self.cursor.return_value = (1, 51, (-8, 974))
        changed = self.target.frame_jpeg(base_id=base["frame_id"])
        self.assertEqual(changed["rect"], [944, 528, 16, 12])
        self.cursor.return_value = (0, 0, (0, 0))
        hidden = self.target.frame_jpeg(base_id=changed["frame_id"])
        self.assertEqual(hidden["rect"], changed["rect"])
        with Image.open(io.BytesIO(hidden["image"])) as image:
            self.assertLess(max(image.getpixel((13, 11))), 100)
        self.cursor.side_effect = d.pywintypes.error(5, "GetCursorInfo", "unavailable")
        self.assertNotIn("rect", self.target.frame_jpeg(base_id=hidden["frame_id"]))

    def test_stationary_pointer_straddling_a_changed_tile_is_redrawn_in_full(self):
        self.cursor.return_value = (1, 50, (-1800, 20))  # (60, 60)
        base = self.target.frame_jpeg()
        self.image.putpixel((2, 2), (255, 0, 0))
        changed = self.target.frame_jpeg(base_id=base["frame_id"])
        self.assertEqual(changed["rect"], [0, 0, 80, 80])

    def test_incompatible_base_and_widespread_changes_fall_back_to_full_jpeg(self):
        def require_full(result):
            self.assertNotIn("rect", result)
            self.assertNotIn("base_id", result)
            with Image.open(io.BytesIO(result["image"])) as image:
                self.assertEqual(image.size, self.image.size)
        key = self.frame()
        require_full(self.target.frame_jpeg(base_id="unknown"))
        require_full(self.target.frame_jpeg(base_id=key, max_edge=960))
        require_full(self.target.frame_jpeg(base_id=key, quality=55))
        self.mask.return_value = (-1800, 0, -1700, 50)
        require_full(self.target.frame_jpeg(base_id=key))
        self.mask.return_value = None
        self.current.return_value = (100, 123, 201, 0, 0, 0, 99)
        require_full(self.target.frame_jpeg(base_id=key))
        self.current.return_value = self.focus
        self.image.paste("white", (0, 0, 960, 310))
        require_full(self.target.frame_jpeg(base_id=key))
        key = self.frame()
        self.target._frames[-1].at -= d._TTL
        require_full(self.target.frame_jpeg(base_id=key))
        key = self.frame()
        self.target.reset_input()
        require_full(self.target.frame_jpeg(base_id=key))

    def test_view_only_patch_opt_in_does_not_grant_control(self):
        view = d.DisplayTarget(self.screen, panel_hwnd=20)
        with patch.object(d, "_tile", wraps=d._tile) as tiles:
            first = view.frame_jpeg()
            tiles.assert_not_called()
        seed = view.frame_jpeg(base_id=first["frame_id"])
        self.assertNotIn("rect", seed)
        self.image.paste("white", (10, 10, 31, 31))
        changed = view.frame_jpeg(base_id=seed["frame_id"])
        self.assertEqual(changed["rect"], [0, 0, 64, 64])
        self.assertEqual(changed["base_id"], seed["frame_id"])
        still = view.frame_jpeg(base_id=changed["frame_id"])
        self.assertEqual((still["rect"], still["image"]), ([0, 0, 0, 0], b""))
        with self.assertRaises(d.WindowUnavailable):
            view.click(still["frame_id"], 10, 10)
        with self.assertRaises(d.WindowUnavailable):
            view.type_text(view.frame_jpeg(base_id=seed["frame_id"])["frame_id"], "x")
        self.dispatch.assert_not_called()
        self.text.assert_not_called()
        with patch.object(d, "_tile", wraps=d._tile) as tiles:
            view.frame_jpeg()
            tiles.assert_not_called()

    def test_partial_refresh_cannot_click_drifted_pixels_or_reuse_an_old_tick(self):
        base = self.target.frame_jpeg()
        self.current.return_value = (*self.focus[:-1], 100)
        refresh = self.target.frame_jpeg(base_id=base["frame_id"])
        self.assertEqual(refresh["image"], b"")
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(base["frame_id"], 12, 12)
        base = self.target.frame_jpeg()
        self.image.putpixel((11, 10), (255, 0, 0))
        changed = self.target.frame_jpeg(base_id=base["frame_id"])
        self.assertEqual(changed["rect"], [0, 0, 64, 64])
        self.image.putpixel((780, 450), (255, 0, 0))
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(changed["frame_id"], 780, 450)
        self.dispatch.assert_not_called()

    def test_tap_rechecks_its_own_scale_after_profile_switch(self):
        full = Image.new("RGB", (1440, 810), "blue")
        def render(display, mask, *, max_edge=None):
            return self.image if max_edge == 960 else full
        self.capture.side_effect = render
        compact = self.target.frame_jpeg(quality=55, max_edge=960)
        self.target.frame_jpeg()
        self.target.click(compact["frame_id"], 959, 539)
        self.dispatch.assert_called_once_with((-1, 979), [self.screen])
        self.capture.assert_called_with(self.screen, None, max_edge=960)
        large = self.target.frame_jpeg(max_edge=1440)
        self.target.frame_jpeg(max_edge=960)
        self.target.click(large["frame_id"], 1439, 809)
        self.capture.assert_called_with(self.screen, None, max_edge=1440)
        self.dispatch.assert_called_with((-1, 979), [self.screen])
        self.assertEqual(self.dispatch.call_count, 2)

    def test_compact_frames_reject_invalid_size_changed_pixels_and_revocation(self):
        for invalid in (0, -1, 959, 3840, 960.0, "960", True):
            with self.subTest(max_edge=invalid), self.assertRaises(ValueError):
                self.target.frame_jpeg(max_edge=invalid)
        self.capture.assert_not_called()
        key = self.target.frame_jpeg(max_edge=960)["frame_id"]
        self.image.putpixel((959, 539), (0, 0, 0))
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(key, 959, 539)
        key = self.target.frame_jpeg(max_edge=960)["frame_id"]
        self.target.reset_input()
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(key, 0, 0)
        self.dispatch.assert_not_called()

    def test_cursor_uses_physical_display_origin_and_does_not_invalidate_click(self):
        self.cursor.return_value = (1, 50, (-1720, 0))
        frame = self.target.frame()
        with Image.open(io.BytesIO(base64.b64decode(frame["image"]))) as received:
            # Point (100,50) is the hotspot after 2:1 downscaling of the left monitor.
            self.assertGreater(min(received.getpixel((103, 58))), 200)
        self.assertEqual(self.image.getpixel((103, 58)), (23, 45, 67))
        self.cursor.return_value = (1, 50, (-1680, 20))
        self.assertTrue(self.target.click(frame["frame_id"], 103, 58)["editable"])
        self.assertEqual(self.dispatch.call_count, 1)

    def test_cursor_hidden_suppressed_masked_or_off_display(self):
        unchanged = self.target.frame()["image"]
        self.mask.return_value = (-1730, -10, -1700, 30)
        for flags, handle, point in ((0, 50, (-1800, 10)), (2, 50, (-1800, 10)), (1, 0, (-1800, 10)),
                                     (1, 50, (-1720, 0)), (1, 50, (0, 0)), (1, 50, (-1921, 30)),
                                     (1, 50, (-1800, 980))):
            with self.subTest(flags=flags, handle=handle, point=point):
                self.cursor.return_value = flags, handle, point
                self.assertEqual(self.target.frame()["image"], unchanged)

    def test_permission_and_one_time_frame(self):
        view = d.DisplayTarget(self.screen, panel_hwnd=20)
        self.assertFalse(view.allow_control)
        with self.assertRaises(d.WindowUnavailable):
            view.click(view.frame()["frame_id"], 0, 0)
        key = self.frame()
        self.assertTrue(self.target.click(key, 16, 22)["editable"])
        self.dispatch.assert_called_once_with((-1887, -55), [self.screen])
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(key, 16, 22)
        self.assertEqual(self.dispatch.call_count, 1)

    def test_moving_mouse_and_transient_no_foreground_still_produce_view_only_frames(self):
        for before, after in ((self.focus, (*self.focus[:-1], 100)), (None, None)):
            self.current.side_effect = [before, after]
            frame = self.target.frame()
            self.assertEqual(frame["mime"], "image/jpeg")
            self.current.side_effect = None
            with self.assertRaises(d.WindowUnavailable):
                self.target.click(frame["frame_id"], 18, 22)
        self.dispatch.assert_not_called()

    def test_reject_changes_and_bounds_before_dispatch(self):
        key = self.frame()
        self.image.putpixel((20, 20), (0, 0, 0))
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(key, 20, 20)
        for x, y in ((-1, 0), (0, 540), (960, 0), (True, 4)):
            with self.assertRaises(d.WindowUnavailable):
                self.target.click(self.frame(), x, y)
        key = self.frame()
        self.current.return_value = (*self.focus[:-1], 100)
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(key, 1, 1)
        key = self.frame()
        self.mask.return_value = (-1800, -100, -1500, 300)
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(key, 1, 1)
        key = self.frame()
        self.target._frames[-1].at = time.monotonic() - d._TTL - 1
        with self.assertRaises(d.WindowUnavailable):
            self.target.click(key, 1, 1)
        self.dispatch.assert_not_called()

    def test_lease_stops_on_lock_topology_panel_loss(self):
        for attr, bad in ((self.session, False), (self.layout, []), (self.protected, False)):
            target = d.DisplayTarget(self.screen, panel_hwnd=20, allow_control=True)
            key = target.frame()["frame_id"]
            previous, attr.return_value = attr.return_value, bad
            self.assertTrue(target.closed)
            attr.return_value = previous
            with self.assertRaises(d.WindowUnavailable):
                target.click(key, 12, 34)
            with self.assertRaises(d.WindowUnavailable):
                target.frame()
        self.dispatch.assert_not_called()

    def test_printable_native_edit_requires_bound_focus(self):
        with self.assertRaises(d.WindowUnavailable):
            self.target.type_text(self.frame(), "x")
        self.target.click(self.frame(), 18, 22)
        for value in ("\t", "x\n", "\x7f", "\x85", "\ud800", "x"*1001):
            with self.assertRaises(d.WindowUnavailable):
                self.target.type_text(self.frame(), value)
        captured = []
        self.text.side_effect = lambda hwnd, msg, undo, buf: captured.append((hwnd, msg, ct.wstring_at(buf)))
        self.assertTrue(self.target.type_text(self.frame(), "你好🙂")["editable"])
        self.assertEqual(captured, [(self.editor[0], d._replace_sel, "你好🙂")])
        key = self.frame()
        self.current.return_value = (100, 123, 102, 0, 0, 0, 99)
        with self.assertRaises(d.WindowUnavailable):
            self.target.type_text(key, "wrong")
        self.assertEqual(len(captured), 1)
