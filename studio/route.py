"""Route model: standard 400 m stadium or freely drawn closed loop."""
from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field

from .geo import meters_per_degree
from .track import Track

# Public example from the budao-lepao README (converted GCJ-02 -> WGS-84).
# It is only an initial map view; users should position the route on their own campus.
DEFAULT_CENTER_WGS = (31.63970, 118.89641)


def stadium_points(center_lat, center_lon, perimeter_m=400.0, radius_m=36.5,
                   rotation_deg=0.0, arc_segments=28, straight_segments=14):
    perimeter_m = float(perimeter_m)
    radius_m = float(radius_m)
    straight = perimeter_m / 2.0 - math.pi * radius_m
    if radius_m < 8.0 or straight < 10.0:
        raise ValueError("跑道参数不合理：周长需明显大于 2×π×弯道半径")
    if perimeter_m > 2000.0 or radius_m > 100.0:
        raise ValueError("跑道周长应在 120–2000 m，弯道半径应在 8–100 m")
    core = []
    half = straight / 2.0
    # Top straight, east bend, bottom straight, west bend (clockwise).
    for i in range(straight_segments):
        core.append((-half + straight * i / straight_segments, radius_m))
    for i in range(arc_segments):
        theta = math.pi / 2.0 - math.pi * i / arc_segments
        core.append((half + radius_m * math.cos(theta), radius_m * math.sin(theta)))
    for i in range(straight_segments):
        core.append((half - straight * i / straight_segments, -radius_m))
    for i in range(arc_segments):
        theta = -math.pi / 2.0 - math.pi * i / arc_segments
        core.append((-half + radius_m * math.cos(theta), radius_m * math.sin(theta)))
    theta = math.radians(float(rotation_deg))
    ct, st = math.cos(theta), math.sin(theta)
    mlat, mlon = meters_per_degree(center_lat)
    pts = []
    for x, y in core:
        xr = x * ct - y * st
        yr = x * st + y * ct
        pts.append((center_lat + yr / mlat, center_lon + xr / mlon))
    return pts


@dataclass
class RouteData:
    kind: str = "stadium"            # "stadium" | "free"
    name: str = "我的 400 米跑道"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    center: tuple = DEFAULT_CENTER_WGS
    perimeter_m: float = 400.0
    radius_m: float = 36.5
    rotation_deg: float = 0.0
    nodes: list = field(default_factory=list)     # [(lat, lon)] in WGS-84
    corner_radius_m: float = 3.0

    def stadium_center_gcj(self):
        from .geo import wgs84_to_gcj02
        lon, lat = wgs84_to_gcj02(self.center[1], self.center[0])
        return lat, lon

    def points(self):
        if self.kind == "stadium":
            return stadium_points(self.center[0], self.center[1], self.perimeter_m,
                                  self.radius_m, self.rotation_deg)
        pts = [(float(p[0]), float(p[1])) for p in self.nodes]
        if len(pts) > 1 and pts[0] == pts[-1]:
            pts.pop()
        return pts

    def build_track(self):
        pts = self.points()
        if self.kind == "stadium":
            if len(pts) < 3:
                raise ValueError("跑道至少需要 3 个点")
            return Track(pts, closed=True, corner_radius_m=0.0)
        if len(pts) < 3:
            raise ValueError("自由路线至少需要 3 个节点")
        return Track(pts, closed=True, corner_radius_m=max(0.0, min(6.0, self.corner_radius_m)))

    def display_path(self):
        """Dense WGS-84 polyline used by the map editor."""
        if self.kind == "stadium":
            return self.points()
        return self.build_track().path[:-1] if len(self.nodes) >= 3 else list(self.nodes)

    def length_m(self):
        try:
            return self.build_track().length
        except Exception:
            return 0.0

    def control_points(self):
        return self.points() if self.kind == "stadium" else list(self.nodes)

    def to_dict(self):
        return {
            "id": self.id, "kind": self.kind, "name": self.name,
            "center": [self.center[0], self.center[1]],
            "perimeter_m": self.perimeter_m, "radius_m": self.radius_m,
            "rotation_deg": self.rotation_deg,
            "nodes": [[float(p[0]), float(p[1])] for p in self.nodes],
            "corner_radius_m": self.corner_radius_m,
        }

    @classmethod
    def from_dict(cls, data):
        r = cls(kind=data.get("kind", "stadium"), name=data.get("name") or "未命名路线")
        if data.get("id"):
            r.id = str(data["id"])
        c = data.get("center") or DEFAULT_CENTER_WGS
        if len(c) >= 2:
            r.center = (float(c[0]), float(c[1]))
        r.perimeter_m = float(data.get("perimeter_m", 400.0))
        r.radius_m = float(data.get("radius_m", 36.5))
        r.rotation_deg = float(data.get("rotation_deg", 0.0))
        r.corner_radius_m = float(data.get("corner_radius_m", 3.0))
        r.nodes = [(float(p[0]), float(p[1])) for p in data.get("nodes", [])]
        return r

    def to_gpx(self):
        pts = self.display_path() or self.control_points()
        if not pts:
            pts = [self.center]
        body = ["<?xml version=\"1.0\" encoding=\"UTF-8\"?>",
                "<gpx version=\"1.1\" creator=\"LePao Studio\" xmlns=\"http://www.topografix.com/GPX/1/1\">",
                "<trk><name>%s</name><trkseg>" % (self.name.replace("&", "&amp;").replace("<", "&lt;"))]
        for lat, lon in pts + [pts[0]]:
            body.append("<trkpt lat=\"%.7f\" lon=\"%.7f\"></trkpt>" % (lat, lon))
        body.append("</trkseg></trk></gpx>")
        return "\n".join(body)


def default_route():
    return RouteData(name="400 米标准跑道 · 示例")
