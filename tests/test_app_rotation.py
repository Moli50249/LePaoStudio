"""App-level tests for the standard-track rotation controls (offscreen Tk)."""
import tkinter as tk
import unittest
from unittest import mock

import app as A


class AppRotationTests(unittest.TestCase):
    def setUp(self):
        self.p1 = mock.patch.object(A.StudioApp, "_connect_device_async", lambda self, initial=False: None)
        self.p2 = mock.patch.object(A.StudioApp, "_save_settings", lambda self, extra=None: None)
        self.p3 = mock.patch.object(A.StudioApp, "_bring_to_front", lambda self: None)
        self.p1.start(); self.p2.start(); self.p3.start()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = A.StudioApp(self.root)
        self.root.update()

    def tearDown(self):
        try:
            self.app._closing = True
            self.app.map_editor.destroy()
            self.root.destroy()
        except Exception:
            pass
        self.p1.stop(); self.p2.stop(); self.p3.stop()

    def test_nudge_rotation_buttons_update_model_and_readout(self):
        a = self.app
        a.route.rotation_deg = 0.0
        a._sync_controls_from_route()
        self.assertEqual(a.lbl_rot_tool.cget("text"), "0°")
        a._nudge_rotation(15)
        self.assertAlmostEqual(a.route.rotation_deg, 15.0)
        self.assertEqual(a.var_rotation.get(), "15")
        self.assertEqual(a.lbl_rot_tool.cget("text"), "15°")
        a._nudge_rotation(15)
        self.assertAlmostEqual(a.route.rotation_deg, 30.0)
        a._nudge_rotation(-15)
        a._nudge_rotation(-15)
        a._nudge_rotation(-15)
        self.assertAlmostEqual(a.route.rotation_deg, -15.0)
        self.assertEqual(a.lbl_rot_tool.cget("text"), "-15°")
        # Normalize at the 180° boundary.
        a._nudge_rotation(195)
        self.assertAlmostEqual(a.route.rotation_deg, -180.0, delta=0.01)
        self.assertEqual(a.lbl_rot_tool.cget("text"), "-180°")
        a._nudge_rotation(180)
        self.assertAlmostEqual(a.route.rotation_deg, 0.0, delta=0.01)
        self.assertEqual(a.lbl_rot_tool.cget("text"), "0°")

    def test_apply_stadium_params_rotation_and_toolbar_visibility(self):
        a = self.app
        a.var_perimeter.set("400")
        a.var_radius.set("36.5")
        a.var_rotation.set("33")
        a._apply_stadium_params(False)
        self.assertAlmostEqual(a.route.rotation_deg, 33.0)
        self.assertEqual(a.lbl_rot_tool.cget("text"), "33°")
        self.assertTrue(a.rot_frame.winfo_manager())
        self.assertFalse(a.mode_frame.winfo_manager())
        a._on_kind_selected("free")
        self.root.update()
        self.assertFalse(a.rot_frame.winfo_manager())
        self.assertTrue(a.mode_frame.winfo_manager())
        a._on_kind_selected("stadium")
        self.root.update()
        self.assertTrue(a.rot_frame.winfo_manager())
        self.assertFalse(a.mode_frame.winfo_manager())

    def test_rotation_controls_locked_while_running(self):
        a = self.app
        a.run_state = "running"
        a._sync_controls_from_route()
        self.assertFalse(a.btn_rotate_left._enabled)
        self.assertFalse(a.btn_rotate_right._enabled)
        before = a.route.rotation_deg
        a._nudge_rotation(15)
        self.assertEqual(a.route.rotation_deg, before)

    def test_quick_button_directions_match_icons(self):
        a = self.app
        a.route.rotation_deg = 0.0
        a._sync_controls_from_route()
        a.btn_rotate_left._command()       # ↺ counter-clockwise => +15°
        self.assertAlmostEqual(a.route.rotation_deg, 15.0)
        a.btn_rotate_right._command()      # ↻ clockwise => back to 0°
        self.assertAlmostEqual(a.route.rotation_deg, 0.0)
        a.btn_rotate_right._command()
        self.assertAlmostEqual(a.route.rotation_deg, -15.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
