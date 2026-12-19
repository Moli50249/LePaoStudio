"""Widget-level checks for route dragging and freehand drawing (needs a desktop)."""
import math
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace

from studio.mapview import MapEditor
from studio.route import RouteData, DEFAULT_CENTER_WGS


class MapEditorTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.geometry("900x700+40+40")
        self.route = RouteData()
        self.tmp = tempfile.TemporaryDirectory()
        self.changes = []
        self.editor = MapEditor(self.root, self.route, Path(self.tmp.name),
                                on_route_change=lambda r, final: self.changes.append(final))
        self.editor.pack(fill="both", expand=True)
        self.editor.set_provider("grid")
        self.root.update_idletasks()
        self.root.update()

    def tearDown(self):
        try:
            self.editor.destroy()
            self.root.destroy()
        except Exception:
            pass
        self.tmp.cleanup()

    def ev(self, x, y):
        return SimpleNamespace(x=int(x), y=int(y))

    def test_switch_stadium_to_free_preserves_geometry(self):
        self.assertAlmostEqual(self.route.length_m(), 400, delta=1.5)
        self.editor.switch_kind("free")
        self.assertEqual(self.route.kind, "free")
        self.assertEqual(len(self.route.nodes), 16)
        self.assertAlmostEqual(self.route.length_m(), 400, delta=12)

    def test_freehand_draw_produces_closed_route(self):
        self.editor.switch_kind("free")
        self.editor.set_mode("draw")
        cx, cy = 450, 350
        self.editor._on_left_down(self.ev(cx + 120, cy))
        for i in range(1, 80):
            a = 2 * math.pi * i / 80
            self.editor._on_left_move(self.ev(cx + 120 * math.cos(a), cy + 70 * math.sin(a)))
        self.editor._on_left_up(self.ev(cx + 120, cy))
        self.assertEqual(self.route.kind, "free")
        self.assertGreaterEqual(len(self.route.nodes), 6)
        self.assertGreater(self.route.length_m(), 120)
        self.assertTrue(self.changes[-1])

    def test_drag_add_and_delete_nodes(self):
        self.editor.switch_kind("free")
        self.editor.set_mode("nodes")
        self.root.update_idletasks()
        self.editor.redraw()
        n0 = self.route.nodes[0]
        x, y = self.editor.project(*n0)
        self.editor._on_left_down(self.ev(x, y))
        self.editor._on_left_move(self.ev(x + 18, y + 9))
        self.editor._on_left_up(self.ev(x + 18, y + 9))
        moved = self.route.nodes[0]
        self.assertNotEqual(n0, moved)
        count = len(self.route.nodes)
        # Click on the middle of the first screen-space segment.
        # Use an untouched edge on the opposite side of the loop so the click
        # is not within the node hit radius.
        p0 = self.editor.project(*self.route.nodes[8])
        p1 = self.editor.project(*self.route.nodes[9])
        mx, my = (p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2
        self.editor._on_left_down(self.ev(mx, my))
        self.editor._on_left_up(self.ev(mx, my))
        self.assertEqual(len(self.route.nodes), count + 1)
        x2, y2 = self.editor.project(*self.route.nodes[1])
        self.editor._on_right_down(self.ev(x2, y2))
        self.assertEqual(len(self.route.nodes), count)

    def test_drag_rotation_handle_rotates_stadium(self):
        self.root.update_idletasks()
        self.editor.redraw()
        self.assertEqual(self.route.kind, "stadium")
        start_angle = self.route.rotation_deg
        handle = self.editor.rotation_handle_latlon()
        self.assertIsNotNone(handle)
        hx, hy = self.editor.project(*handle)
        cx, cy = self.editor.project(*self.route.center)
        radius = math.hypot(hx - cx, hy - cy)
        self.assertGreater(radius, 30)
        self.editor._on_left_down(self.ev(hx, hy))
        self.assertTrue(self.editor._rotate_handle)
        # Drag the blue handle to the position straight above the centre,
        # which corresponds to a +90° math-angle rotation.
        self.editor._on_left_move(self.ev(cx, cy - radius))
        self.editor._on_left_up(self.ev(cx, cy - radius))
        self.assertFalse(self.editor._rotate_handle)
        self.assertAlmostEqual(self.route.rotation_deg, 90.0, delta=3.0)
        self.assertNotAlmostEqual(self.route.rotation_deg, start_angle, places=1)
        self.assertTrue(self.changes[-1])
        # The handle now points roughly north (screen up) as well.
        new_handle = self.editor.project(*self.editor.rotation_handle_latlon())
        self.assertLess(new_handle[1], cy - radius * 0.8)

    def test_right_drag_on_stadium_rotates_but_outside_pans(self):
        self.root.update_idletasks()
        self.editor.redraw()
        cx, cy = self.editor.project(*self.route.center)
        # Right-drag starting inside the stadium (away from the centre).
        start = (cx + 36, cy)
        end = (cx, cy - 36)
        self.editor._on_right_down(self.ev(*start))
        self.assertTrue(self.editor._right_rotating)
        self.editor._on_pan_move(self.ev(*end))
        self.editor._on_right_up(self.ev(*end))
        self.assertFalse(self.editor._right_rotating)
        self.assertAlmostEqual(self.route.rotation_deg, 90.0, delta=3.0)
        self.assertTrue(self.changes[-1])
        # Right-drag far outside the oval still pans the map, not rotate.
        rot_before = self.route.rotation_deg
        center_before = tuple(self.editor.center_wgs)
        self.editor._on_right_down(self.ev(12, 12))
        self.assertFalse(self.editor._right_rotating)
        self.editor._on_pan_move(self.ev(48, 36))
        self.editor._on_right_up(self.ev(48, 36))
        self.assertAlmostEqual(self.route.rotation_deg, rot_before)
        self.assertNotEqual(tuple(self.editor.center_wgs), center_before)

    def test_right_drag_from_centre_does_not_jump(self):
        self.root.update_idletasks()
        self.editor.redraw()
        cx, cy = self.editor.project(*self.route.center)
        self.editor._on_right_down(self.ev(cx, cy))
        self.editor._on_pan_move(self.ev(cx + 5, cy - 5))   # still pending
        self.assertAlmostEqual(self.route.rotation_deg, 0.0)
        self.editor._on_pan_move(self.ev(cx + 36, cy))
        self.assertAlmostEqual(self.route.rotation_deg, 0.0, delta=1.0)
        self.editor._on_pan_move(self.ev(cx, cy - 36))
        self.editor._on_right_up(self.ev(cx, cy - 36))
        self.assertAlmostEqual(self.route.rotation_deg, 90.0, delta=3.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
