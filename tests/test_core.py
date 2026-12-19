import threading
import time
import unittest
from unittest import mock

from studio.geo import haversine, gcj02_to_wgs84, wgs84_to_gcj02, wgs84_to_bd09, bd09_to_wgs84
from studio.route import RouteData, default_route, stadium_points
from studio.runner import RunRequest, RunSession
from studio.sim import RunSimulator, SimConfig


class FakeClient:
    errors = 0

    def __init__(self):
        self.points = []
        self.shakes = 0
        self.correction = (0.0, 0.0)
        self.position_correction = (0.0, 0.0)
        self.last_transport = "http"

    def set_wgs84(self, lat, lon):
        self.points.append((lat, lon))
        return True

    def shake(self):
        self.shakes += 1
        return True

    def park_window(self):
        return True

    def unpark_window(self):
        return True

    def hide_window(self):
        return True

    def show_window(self):
        return True


class FakeDevice:
    def __init__(self):
        self.client = FakeClient()
        self.vm = {"index": 1, "android": "12.0"}
        self.top = "com.lptiyu.tanke/.activities.main.MainActivity"

    def top_activity(self):
        return self.top

    def screen_size(self):
        return (1080, 1920)


class CoreTests(unittest.TestCase):
    def test_coordinate_roundtrip(self):
        lat, lon = 31.63970, 118.89641
        glon, glat = wgs84_to_gcj02(lon, lat)
        wlon, wlat = gcj02_to_wgs84(glon, glat)
        self.assertAlmostEqual(lat, wlat, places=5)
        self.assertAlmostEqual(lon, wlon, places=5)
        blon, blat = wgs84_to_bd09(lon, lat)
        wlon, wlat = bd09_to_wgs84(blon, blat)
        self.assertAlmostEqual(lat, wlat, places=5)
        self.assertAlmostEqual(lon, wlon, places=5)

    def test_stadium_is_400m(self):
        r = default_route()
        self.assertEqual(r.kind, "stadium")
        length = r.build_track().length
        self.assertAlmostEqual(length, 400.0, delta=1.0)
        self.assertGreaterEqual(len(r.points()), 60)

    def test_free_route_and_gpx(self):
        c = (31.6397, 118.8964)
        r = RouteData(kind="free", name="free loop", nodes=stadium_points(*c, 400.0, 36.5))
        self.assertEqual(r.kind, "free")
        self.assertGreater(r.length_m(), 380)
        self.assertIn("<trkpt", r.to_gpx())
        r2 = RouteData.from_dict(r.to_dict())
        self.assertEqual(r2.kind, "free")
        self.assertAlmostEqual(r.length_m(), r2.length_m(), places=3)

    def test_sim_reaches_target_and_publishes_steps(self):
        r = RouteData(kind="free", name="test", nodes=stadium_points(31.6397, 118.8964, 160.0, 16.0))
        fake = FakeClient()
        cfg = SimConfig(pace_min_km=6.0, target_distance_m=12.0, enable_steps=True, cadence=84,
                        start_delay_s=0, update_hz=5, warmup_s=0, cooldown_s=0,
                        traffic_events=False, hide_window=False)
        sim = RunSimulator(r.build_track(), fake, cfg)
        stats = sim.run()
        self.assertTrue(stats.finished)
        self.assertAlmostEqual(stats.distance_m, 12.0, places=2)
        self.assertGreater(stats.points, 3)
        self.assertGreaterEqual(fake.shakes, 0)
        self.assertLess(haversine(*fake.points[0], *r.build_track().position_at(0)), 12.0)
        time.sleep(0.2)
        self.assertGreaterEqual(fake.shakes, 1)

    def test_runner_idle_then_running_then_finished(self):
        r = RouteData(kind="free", name="test", nodes=stadium_points(31.6397, 118.8964, 160.0, 16.0))
        dev = FakeDevice()

        class Observer:
            def __init__(self, client):
                self.n = 0

            def read(self):
                self.n += 1
                if self.n < 3:
                    return "idle"
                return "running"

        events = []
        with mock.patch("studio.runner.ScreenObserver", Observer):
            session = RunSession(dev, RunRequest(
                route=r, target_km=0.008, pace_min_km=6.0, enable_steps=False,
                hide_window=False, auto_finish=False, traffic_events=False,
                warmup_s=0.0, cooldown_s=0.0, start_delay_s=0.0,
            ), on_event=lambda k, p: events.append((k, p)))
            session._settle_start = lambda *a, **k: None
            session.start()
            session.join(timeout=25.0)
        kinds = [k for k, _ in events]
        self.assertIn("telemetry", kinds)
        self.assertIn("done", kinds)
        done = [p for k, p in events if k == "done"][-1]
        self.assertEqual(done["outcome"].reason, "finished")
        self.assertAlmostEqual(done["outcome"].distance_m, 8.0, places=1)
        states = [p["state"] for k, p in events if k == "state"]
        self.assertIn("arming", states)
        self.assertIn("running", states)

    def test_runner_stops_cleanly_while_arming(self):
        r = default_route()
        dev = FakeDevice()

        class Observer:
            def __init__(self, client):
                pass

            def read(self):
                return "idle"

        events = []
        with mock.patch("studio.runner.ScreenObserver", Observer):
            session = RunSession(dev, RunRequest(route=r, target_km=0.01, pace_min_km=6.0,
                                                enable_steps=False, hide_window=False), on_event=lambda k, p: events.append((k, p)))
            session._settle_start = lambda *a, **k: None
            session.start()
            time.sleep(0.5)
            session.stop()
            session.join(timeout=6.0)
        self.assertFalse(session.is_alive())
        done = [p for k, p in events if k == "done"][-1]
        self.assertEqual(done["outcome"].reason, "stopped")


if __name__ == "__main__":
    unittest.main(verbosity=2)
