"""Interactive satellite/grid map with route drawing for LePao Studio.

AMap satellite tiles use GCJ-02; the project stores every route in WGS-84.
OSM tiles are WGS-84.  Drawing a freehand loop or dragging nodes updates the
RouteData model directly.  Tiles are cached on disk under data/tiles.
"""
from __future__ import annotations

import io
import math
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageTk

from .geo import gcj02_to_wgs84, wgs84_to_gcj02, meters_per_degree, haversine
from .route import RouteData

TILE = 256
ACCENT = "#35E6A6"
ACCENT_2 = "#6CB6FF"
INK = "#08121F"
MUTED = "#88A0BD"

PROVIDERS = {
    "amap": {"label": "高德卫星", "crs": "gcj02", "attribution": "卫星影像 © 高德地图"},
    "grid": {"label": "离线网格", "crs": "wgs84", "attribution": "离线示意网格 · 不访问网络"},
}


def _tile_url(provider, style, x, y, z):
    if provider == "amap":
        host = "wprd0%d" % (1 + ((x + y) % 4))
        if style == "sat":
            return "https://%s.is.autonavi.com/appmaptile?style=6&x=%d&y=%d&z=%d" % (host, x, y, z)
        return "https://%s.is.autonavi.com/appmaptile?style=8&x=%d&y=%d&z=%d" % (host, x, y, z)
    if provider == "osm":
        return "https://tile.openstreetmap.org/%d/%d/%d.png" % (z, x, y)
    return None


def _dist_point_segment(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _rdp(points, eps):
    if len(points) < 3:
        return list(points)
    ax, ay = points[0]
    bx, by = points[-1]
    dmax, idx = 0.0, 0
    for i in range(1, len(points) - 1):
        d = _dist_point_segment(points[i][0], points[i][1], ax, ay, bx, by)
        if d > dmax:
            dmax, idx = d, i
    if dmax > eps:
        left = _rdp(points[:idx + 1], eps)
        right = _rdp(points[idx:], eps)
        return left[:-1] + right
    return [points[0], points[-1]]


class MapEditor(tk.Canvas):
    def __init__(self, master, route: RouteData, data_dir: Path, on_route_change=None,
                 on_status=None, **kwargs):
        kwargs.setdefault("bg", "#0B1524")
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("bd", 0)
        super().__init__(master, **kwargs)
        self.route = route
        self.data_dir = Path(data_dir)
        self.tile_dir = self.data_dir / "tiles"
        self.tile_dir.mkdir(parents=True, exist_ok=True)
        self.on_route_change = on_route_change or (lambda route, final=False: None)
        self.on_status = on_status or (lambda msg: None)
        self.provider = "amap"
        self.mode = "nodes"          # nodes | draw
        self.zoom = 17.35
        self.center_wgs = list(self._initial_center())
        self.runner_point = None
        self.runner_heading = 0.0
        self.show_runner_trail = []
        self._photos = {}
        self._placeholders = {}
        self._tile_lock = threading.Lock()
        self._pending = set()
        self._tiles_dirty = False
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="maptile")
        self._closed = False
        self._screen_path = []
        self._hover_node = None
        self._drag_node = None
        self._drag_moved = False
        self._drag_start = None
        self._pan_origin = None
        self._pan_center = None
        self._draw_points = []
        self._drawing = False
        self._drag_center = False
        self._rotate_handle = False
        self._right_rotating = False
        self._hover_rotate = False
        self._rotate_offset = 0.0
        self.locked = False
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<ButtonPress-1>", self._on_left_down)
        self.bind("<B1-Motion>", self._on_left_move)
        self.bind("<ButtonRelease-1>", self._on_left_up)
        self.bind("<ButtonPress-3>", self._on_right_down)
        self.bind("<B3-Motion>", self._on_pan_move)
        self.bind("<ButtonRelease-3>", self._on_right_up)
        self.bind("<ButtonPress-2>", self._on_mid_down)
        self.bind("<B2-Motion>", self._on_pan_move)
        self.bind("<ButtonRelease-2>", self._on_mid_up)
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Motion>", self._on_hover)
        self.bind("<Leave>", self._on_leave)
        self._poll_job = self.after(180, self._poll_tiles)

    # ---------- view state ----------
    def _initial_center(self):
        if self.route.kind == "stadium":
            return self.route.center
        if self.route.nodes:
            return (sum(p[0] for p in self.route.nodes) / len(self.route.nodes),
                    sum(p[1] for p in self.route.nodes) / len(self.route.nodes))
        return self.route.center

    def destroy(self):
        self._closed = True
        try:
            if getattr(self, "_poll_job", None):
                self.after_cancel(self._poll_job)
        except Exception:
            pass
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        super().destroy()

    def set_provider(self, provider):
        if provider not in PROVIDERS:
            return
        self.provider = provider
        self.redraw()

    def set_mode(self, mode):
        self.mode = mode
        self.config(cursor="crosshair" if mode == "draw" else "")
        self.redraw()

    def set_locked(self, locked):
        self.locked = bool(locked)
        if self.locked:
            self._drawing = False
            self._draw_points = []
            self._drag_node = None
            self._drag_center = False
            self._rotate_handle = False
            self._right_rotating = False
            self._hover_rotate = False
            self._pan_origin = None
            self.config(cursor="arrow")
        else:
            self.config(cursor="crosshair" if self.mode == "draw" else "")

    def set_route(self, route, focus=False):
        self.route = route
        self._rotate_handle = False
        self._right_rotating = False
        self._hover_rotate = False
        self.runner_point = None
        self.show_runner_trail = []
        if focus:
            self.focus_route()
        else:
            self.redraw()

    def set_runner_point(self, point, heading=0.0):
        self.runner_point = point
        self.runner_heading = heading
        if point is not None and (not self.show_runner_trail or
                                  haversine(*self.show_runner_trail[-1], *point) > 2.0):
            self.show_runner_trail.append(point)
            if len(self.show_runner_trail) > 900:
                self.show_runner_trail = self.show_runner_trail[-900:]
        self.redraw(overlay_only=True)

    def clear_trail(self):
        self.show_runner_trail = []
        self.redraw()

    def focus_route(self):
        pts = self.route.display_path() or self.route.control_points()
        if not pts:
            return
        if self.route.kind == "stadium":
            self.center_wgs = list(self.route.center)
            self.zoom = 17.35
            self.redraw()
            return
        self.center_wgs = [sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)]
        w, h = max(self.winfo_width(), 200), max(self.winfo_height(), 200)
        chosen = 17.6
        for z in (18.4, 18.0, 17.7, 17.4, 17.1, 16.8, 16.4, 16.0, 15.5):
            self.zoom = z
            xs, ys = [], []
            for lat, lon in pts:
                x, y = self.project(lat, lon)
                xs.append(x)
                ys.append(y)
            if max(xs) - min(xs) < w * 0.72 and max(ys) - min(ys) < h * 0.72:
                chosen = z
                break
        self.zoom = chosen
        self.redraw()

    # ---------- CRS / projection ----------
    def _to_display_crs(self, lat, lon):
        if PROVIDERS[self.provider]["crs"] == "gcj02":
            glon, glat = wgs84_to_gcj02(lon, lat)
            return glat, glon
        return lat, lon

    def _from_display_crs(self, lat, lon):
        if PROVIDERS[self.provider]["crs"] == "gcj02":
            wlon, wlat = gcj02_to_wgs84(lon, lat)
            return wlat, wlon
        return lat, lon

    def _tile_zoom(self):
        return int(round(self.zoom))

    def _scale(self):
        return 2.0 ** (self.zoom - self._tile_zoom())

    @staticmethod
    def _world_px(lat, lon, z):
        lat = max(-85.0511, min(85.0511, lat))
        size = TILE * (2 ** z)
        x = (lon + 180.0) / 360.0 * size
        rad = math.radians(lat)
        y = (1.0 - math.log(math.tan(rad) + 1.0 / math.cos(rad)) / math.pi) / 2.0 * size
        return x, y

    @staticmethod
    def _world_latlon(x, y, z):
        size = TILE * (2 ** z)
        lon = x / size * 360.0 - 180.0
        n = math.pi - 2.0 * math.pi * y / size
        lat = math.degrees(math.atan(math.sinh(n)))
        return lat, lon

    def project(self, lat, lon):
        dlat, dlon = self._to_display_crs(lat, lon)
        z = self._tile_zoom()
        scale = self._scale()
        cx, cy = self._world_px(*self._to_display_crs(self.center_wgs[0], self.center_wgs[1]), z)
        x, y = self._world_px(dlat, dlon, z)
        w, h = self.winfo_width(), self.winfo_height()
        return (x - cx) * scale + w / 2.0, (y - cy) * scale + h / 2.0

    def unproject(self, sx, sy):
        z = self._tile_zoom()
        scale = self._scale()
        cx, cy = self._world_px(*self._to_display_crs(self.center_wgs[0], self.center_wgs[1]), z)
        w, h = self.winfo_width(), self.winfo_height()
        wx = cx + (sx - w / 2.0) / scale
        wy = cy + (sy - h / 2.0) / scale
        dlat, dlon = self._world_latlon(wx, wy, z)
        return self._from_display_crs(dlat, dlon)

    # ---------- map tiles ----------
    def _load_tile_from_disk(self, tx, ty, z, provider, style, size):
        if provider == "grid":
            return None
        p = self.tile_dir / provider / style / str(z) / ("%d_%d.img" % (tx, ty))
        if not p.is_file():
            return None
        key = (str(p), p.stat().st_mtime_ns, size)
        if key in self._photos:
            return self._photos[key]
        try:
            data = p.read_bytes()
            if provider == "amap" and style == "sat":
                img = Image.open(io.BytesIO(data)).convert("RGB")
            else:
                img = Image.open(io.BytesIO(data)).convert("RGBA")
            if img.size != (size, size):
                img = img.resize((size, size), Image.BICUBIC)
            photo = ImageTk.PhotoImage(img)
            self._photos[key] = photo
            if len(self._photos) > 260:
                self._photos = {k: v for k, v in list(self._photos.items())[-160:]}
            return photo
        except Exception:
            try:
                p.unlink()
            except Exception:
                pass
            return None

    def _queue_tile(self, provider, style, tx, ty, z):
        key = (provider, style, tx, ty, z)
        with self._tile_lock:
            if key in self._pending:
                return
            self._pending.add(key)
        self._pool.submit(self._fetch_tile, key)

    def _fetch_tile(self, key):
        provider, style, tx, ty, z = key
        url = _tile_url(provider, style, tx, ty, z)
        if not url:
            return
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LePaoStudio/1.0",
                "Referer": "https://www.amap.com/" if provider == "amap" else "https://www.openstreetmap.org/",
            })
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read(800000)
                ctype = resp.headers.get("Content-Type", "")
            if not data or len(data) < 100:
                return
            if style == "sat" and provider == "amap" and not ctype.startswith("image"):
                return
            if (provider == "amap" and style == "labels" and not data.startswith(b"\x89PNG")):
                return
            if provider == "osm" and not data.startswith(b"\x89PNG"):
                return
            folder = self.tile_dir / provider / style / str(z)
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / ("%d_%d.img" % (tx, ty))
            tmp = folder / ("%d_%d.%d.tmp" % (tx, ty, threading.get_ident()))
            tmp.write_bytes(data)
            tmp.replace(path)
            self._tiles_dirty = True
        except Exception:
            pass
        finally:
            with self._tile_lock:
                self._pending.discard(key)

    def _poll_tiles(self):
        if self._closed:
            return
        if self._tiles_dirty:
            self._tiles_dirty = False
            self.redraw(overlay_only=False)
        try:
            self._poll_job = self.after(180, self._poll_tiles)
        except Exception:
            pass

    def _draw_grid(self, w, h):
        z = self._tile_zoom()
        scale = self._scale()
        cx, cy = self._world_px(*self._to_display_crs(self.center_wgs[0], self.center_wgs[1]), z)
        left_world = cx - (w / 2.0) / scale
        top_world = cy - (h / 2.0) / scale
        step = 96.0 * scale
        ox = (-left_world * scale) % step
        oy = (-top_world * scale) % step
        minor = 24.0 * scale
        oxm = (-left_world * scale) % minor
        oym = (-top_world * scale) % minor
        x = oxm
        while x < w:
            self.create_line(x, 0, x, h, fill="#12243B", width=1)
            x += minor
        y = oym
        while y < h:
            self.create_line(0, y, w, y, fill="#12243B", width=1)
            y += minor
        x = ox
        while x < w:
            self.create_line(x, 0, x, h, fill="#1D3855", width=1)
            x += step
        y = oy
        while y < h:
            self.create_line(0, y, w, y, fill="#1D3855", width=1)
            y += step
        # Compass
        self.create_oval(w - 58, 18, w - 22, 54, fill="#0C1A2B", outline="#274561")
        self.create_polygon(w - 40, 25, w - 34, 42, w - 40, 39, w - 46, 42, fill=ACCENT, outline="")
        self.create_text(w - 40, 46, text="N", fill="#D9E7F7", font=("Microsoft YaHei UI", 7, "bold"))

    def _redraw_tiles(self, w, h):
        self.delete("tile")
        if self.provider == "grid":
            self._draw_grid(w, h)
            return
        z = self._tile_zoom()
        scale = self._scale()
        cx, cy = self._world_px(*self._to_display_crs(self.center_wgs[0], self.center_wgs[1]), z)
        left_world = cx - (w / 2.0) / scale
        top_world = cy - (h / 2.0) / scale
        start_tx = int(math.floor(left_world / TILE))
        end_tx = int(math.floor((left_world + w / scale) / TILE))
        start_ty = int(math.floor(top_world / TILE))
        end_ty = int(math.floor((top_world + h / scale) / TILE))
        max_tile = 2 ** z - 1
        places = []
        for tx in range(start_tx, end_tx + 1):
            for ty in range(start_ty, end_ty + 1):
                if tx < 0 or ty < 0 or tx > max_tile or ty > max_tile:
                    continue
                sx = (tx * TILE - left_world) * scale
                sy = (ty * TILE - top_world) * scale
                size = max(1, int(round(TILE * scale)) + 1)
                places.append((tx, ty, sx, sy, size))
        labels = []
        for tx, ty, sx, sy, size in places:
            photo = self._load_tile_from_disk(tx, ty, z, self.provider, "sat", size)
            if photo is None:
                self.create_rectangle(sx, sy, sx + size, sy + size, fill="#0D1B2D", outline="#152A42", tags="tile")
                self.create_line(sx + 12, sy + 12, sx + size - 12, sy + size - 12, fill="#13273E", tags="tile")
                self._queue_tile(self.provider, "sat", tx, ty, z)
            else:
                self.create_image(sx, sy, anchor="nw", image=photo, tags="tile")
            if self.provider == "amap":
                label = self._load_tile_from_disk(tx, ty, z, self.provider, "labels", size)
                if label is not None:
                    labels.append((sx, sy, label))
                elif (self.provider, "labels", tx, ty, z) not in self._pending:
                    self._queue_tile(self.provider, "labels", tx, ty, z)
        for sx, sy, photo in labels:
            self.create_image(sx, sy, anchor="nw", image=photo, tags="tile")

    # ---------- drawing ----------
    def redraw(self, overlay_only=False):
        if self._closed:
            return
        w, h = self.winfo_width(), self.winfo_height()
        if w < 20 or h < 20:
            return
        if not overlay_only or not self.find_withtag("tile"):
            self.delete("all")
            self.create_rectangle(0, 0, w, h, fill="#0B1524", outline="")
            self._redraw_tiles(w, h)
        else:
            self.delete("overlay")
        self._draw_route(w, h)

    def _draw_route(self, w, h):
        tag = "overlay"
        pts = self.route.display_path() or self.route.control_points()
        screen = []
        if self.route.kind == "free" and len(pts) < 3:
            screen = [self.project(lat, lon) for lat, lon in pts]
        elif pts:
            screen = [self.project(lat, lon) for lat, lon in pts]
        # runner trail
        if len(self.show_runner_trail) >= 2:
            trail = [self.project(lat, lon) for lat, lon in self.show_runner_trail[-240:]]
            flat = [c for p in trail for c in p]
            self.create_line(*flat, fill="#FFE27A", width=2.2, smooth=True, capstyle=tk.ROUND, tags=tag)
        self._screen_path = screen
        if len(screen) >= 2:
            closed = list(screen) + ([screen[0]] if len(screen) > 2 else [])
            flat = [c for p in closed for c in p]
            self.create_line(*flat, fill="#05101B", width=11, joinstyle=tk.ROUND, capstyle=tk.ROUND, smooth=False, tags=tag)
            self.create_line(*flat, fill=ACCENT, width=5, joinstyle=tk.ROUND, capstyle=tk.ROUND, smooth=False, tags=tag)
            self.create_line(*flat, fill="#B9FFE5", width=1.2, joinstyle=tk.ROUND, capstyle=tk.ROUND, smooth=False, tags=tag)
            if len(screen) >= 8:
                self._draw_direction_arrows(screen, tag)
        # freehand in-progress stroke
        if self._drawing and len(self._draw_points) >= 2:
            flat = [c for p in self._draw_points for c in p]
            self.create_line(*flat, fill=ACCENT_2, width=4, smooth=True, capstyle=tk.ROUND, tags=tag)
        # nodes
        if self.route.kind == "free":
            for i, (lat, lon) in enumerate(self.route.nodes):
                x, y = self.project(lat, lon)
                r = 6 if i == self._hover_node or i == self._drag_node else 4.5
                self.create_oval(x - r - 2, y - r - 2, x + r + 2, y + r + 2, fill=INK, outline="", tags=tag)
                self.create_oval(x - r, y - r, x + r, y + r, fill="#F4FBFF", outline=ACCENT, width=2, tags=tag)
            if len(screen) >= 1:
                x, y = screen[0]
                self._draw_start_badge(x, y, tag)
        else:
            x, y = self.project(self.route.center[0], self.route.center[1])
            self.create_oval(x - 11, y - 11, x + 11, y + 11, fill="#07131F", outline="#FFB454", width=2, tags=tag)
            self.create_oval(x - 4, y - 4, x + 4, y + 4, fill="#FFB454", outline="", tags=tag)
            self.create_line(x - 17, y, x - 11, y, fill="#FFB454", width=2, tags=tag)
            self.create_line(x + 11, y, x + 17, y, fill="#FFB454", width=2, tags=tag)
            self.create_line(x, y - 17, x, y - 11, fill="#FFB454", width=2, tags=tag)
            self.create_line(x, y + 11, x, y + 17, fill="#FFB454", width=2, tags=tag)
            # Direct rotation handle: sits just beyond the east bend on the
            # stadium's long axis and follows the route when it is rotated.
            handle_ll = self.rotation_handle_latlon()
            if handle_ll is not None:
                hx, hy = self.project(*handle_ll)
                active = self._rotate_handle or self._hover_rotate or self._right_rotating
                self.create_line(x, y, hx, hy, fill="#6CB6FF" if active else "#3E78A8",
                                 width=2.0 if active else 1.6, dash=(4, 3), tags=tag)
                hr = 13 if active else 11
                self.create_oval(hx - hr, hy - hr, hx + hr, hy + hr,
                                 fill="#17446A" if active else "#0C263B",
                                 outline="#B8DEFF" if active else "#6CB6FF", width=2.4, tags=tag)
                self.create_text(hx, hy - 1, text="↻", fill="#E7F4FF",
                                 font=("Segoe UI Symbol", 10, "bold"), tags=tag)
                pill_w = 44
                if hx + hr + 10 + pill_w <= w - 8:
                    px0, tx, anchor = hx + hr + 8, hx + hr + 11, "w"
                else:
                    px0, tx, anchor = hx - hr - 8 - pill_w, hx - hr - 11, "e"
                self.create_rectangle(px0, hy - 12, px0 + pill_w, hy + 12, fill="#081421",
                                      outline="#2C5478", tags=tag)
                self.create_text(tx, hy, text="旋转", anchor=anchor, fill="#A8D4FF",
                                 font=("Microsoft YaHei UI", 8, "bold"), tags=tag)
            if screen:
                sxp, syp = screen[0]
                self._draw_start_badge(sxp, syp, tag)
        # runner marker
        if self.runner_point is not None:
            x, y = self.project(*self.runner_point)
            pulse = 17 + 2.0 * math.sin(time.time() * 3.4)
            self.create_oval(x - pulse, y - pulse, x + pulse, y + pulse, outline=ACCENT_2, width=2, tags=tag)
            self.create_oval(x - 8, y - 8, x + 8, y + 8, fill="#FFFFFF", outline=ACCENT_2, width=3, tags=tag)
            self.create_text(x, y + 27, text="当前位置", fill="#FFFFFF", font=("Microsoft YaHei UI", 8, "bold"),
                             tags=tag)
        # top-right map mode pill
        label = "手绘模式 · 按住左键画一圈" if self.mode == "draw" else "节点模式 · 拖动节点 / 点击空白加点 / 右键删点"
        if self.route.kind == "stadium" and self.mode == "nodes":
            label = "拖蓝柄或右键拖跑道旋转 · 右键空白平移"
        label_font = tkfont.Font(family="Microsoft YaHei UI", size=9)
        tw = label_font.measure(label) + 26
        self.create_rectangle(w - tw - 18, 18, w - 18, 52, fill="#081421", outline="#254562", tags=tag)
        self.create_text(w - tw - 5, 35, text=label, anchor="w", fill="#D6E5F6",
                         font=("Microsoft YaHei UI", 9), tags=tag)
        # zoom hint bottom-left
        self.create_text(14, h - 16, text="滚轮缩放 · 右键拖跑道旋转 / 空白平移 · z%.2f" % self.zoom,
                         anchor="w", fill="#B7CAE0", font=("Microsoft YaHei UI", 8), tags=tag)
        attribution = PROVIDERS[self.provider]["attribution"]
        af = tkfont.Font(family="Microsoft YaHei UI", size=8)
        aw = af.measure(attribution) + 16
        self.create_rectangle(w - aw - 10, h - 30, w - 10, h - 6, fill="#07111E", outline="#223A56", tags=tag)
        self.create_text(w - 18, h - 18, text=attribution, anchor="e", fill="#C9DAED",
                         font=("Microsoft YaHei UI", 8), tags=tag)

    def _draw_direction_arrows(self, screen, tag):
        n = len(screen)
        for frac in (0.16, 0.38, 0.62, 0.84):
            i = int(frac * n) % n
            x1, y1 = screen[i]
            x2, y2 = screen[(i + 1) % n]
            dx, dy = x2 - x1, y2 - y1
            ln = math.hypot(dx, dy)
            if ln < 0.5:
                continue
            ux, uy = dx / ln, dy / ln
            px, py = -uy, ux
            tip = (x1 + ux * 7, y1 + uy * 7)
            left = (x1 - ux * 5 + px * 5, y1 - uy * 5 + py * 5)
            right = (x1 - ux * 5 - px * 5, y1 - uy * 5 - py * 5)
            self.create_polygon(*tip, *left, *right, fill="#062018", outline="#B9FFE5", width=1, tags=tag)

    def _draw_start_badge(self, x, y, tag):
        self.create_oval(x - 10, y - 10, x + 10, y + 10, fill=ACCENT, outline=INK, width=2, tags=tag)
        self.create_text(x, y, text="起", fill=INK, font=("Microsoft YaHei UI", 8, "bold"), tags=tag)
        self.create_rectangle(x + 14, y - 11, x + 58, y + 11, fill="#07111F", outline="#2C4D69", tags=tag)
        self.create_text(x + 36, y, text="起点", fill="#D5E8F9", font=("Microsoft YaHei UI", 8), tags=tag)

    # ---------- interactions ----------
    def _near_node(self, sx, sy, radius=13):
        if self.route.kind != "free":
            return None
        best, bi = radius + 1, None
        for i, (lat, lon) in enumerate(self.route.nodes):
            x, y = self.project(lat, lon)
            d = math.hypot(x - sx, y - sy)
            if d < best:
                best, bi = d, i
        return bi

    def _near_center(self, sx, sy, radius=16):
        if self.route.kind != "stadium":
            return False
        x, y = self.project(self.route.center[0], self.route.center[1])
        return math.hypot(x - sx, y - sy) <= radius

    def rotation_handle_latlon(self):
        """WGS-84 location of the blue rotation handle for a stadium route."""
        if self.route.kind != "stadium":
            return None
        radius = float(self.route.radius_m)
        straight = max(10.0, float(self.route.perimeter_m) / 2.0 - math.pi * radius)
        dist = straight / 2.0 + radius + 16.0
        theta = math.radians(float(self.route.rotation_deg))
        east = dist * math.cos(theta)
        north = dist * math.sin(theta)
        mlat, mlon = meters_per_degree(self.route.center[0])
        return (self.route.center[0] + north / mlat, self.route.center[1] + east / mlon)

    def _near_rotate_handle(self, sx, sy, radius=18):
        handle_ll = self.rotation_handle_latlon()
        if handle_ll is None:
            return False
        hx, hy = self.project(*handle_ll)
        return math.hypot(hx - sx, hy - sy) <= radius

    def _hit_stadium_region(self, sx, sy, margin=20.0):
        """True when the pointer is on/inside the stadium oval or its handle."""
        if self.route.kind != "stadium" or self.mode != "nodes":
            return False
        # Include the small "旋转" pill next to the blue handle.
        if self._near_rotate_handle(sx, sy, radius=46):
            return True
        pts = self._screen_path
        if len(pts) < 3:
            pts = [self.project(lat, lon) for lat, lon in (self.route.display_path() or [])]
        if len(pts) < 3:
            return False
        inside = False
        j = len(pts) - 1
        for i in range(len(pts)):
            xi, yi = pts[i]
            xj, yj = pts[j]
            if ((yi > sy) != (yj > sy)) and (sx < (xj - xi) * (sy - yi) / (yj - yi) + xi):
                inside = not inside
            j = i
        if inside:
            return True
        for i in range(len(pts)):
            a, b = pts[i], pts[(i + 1) % len(pts)]
            if _dist_point_segment(sx, sy, a[0], a[1], b[0], b[1]) <= margin:
                return True
        return False

    def _set_hover(self, index):
        if index != self._hover_node:
            self._hover_node = index
            if not self._drag_moved and not self._drawing:
                self.redraw(overlay_only=True)

    def _on_leave(self, _event):
        changed = self._hover_rotate
        self._hover_rotate = False
        if changed or self._hover_node is not None:
            self._hover_node = None
            self.redraw(overlay_only=True)

    def _on_hover(self, event):
        if self.locked:
            return
        if self.route.kind == "stadium" and self.mode == "nodes":
            self._set_hover(None)
            over_rotate = self._near_rotate_handle(event.x, event.y)
            if over_rotate != self._hover_rotate:
                self._hover_rotate = over_rotate
                self.redraw(overlay_only=True)
            if over_rotate:
                self.config(cursor="hand2")
            elif self._near_center(event.x, event.y):
                self.config(cursor="fleur")
            else:
                self.config(cursor="")
            return
        if self.route.kind != "free":
            return
        idx = self._near_node(event.x, event.y)
        self._set_hover(idx)
        if self.mode == "nodes":
            if idx is not None:
                self.config(cursor="hand2")
            elif self._near_segment_index(event.x, event.y) is not None:
                self.config(cursor="crosshair")
            else:
                self.config(cursor="")
        elif self.mode == "draw":
            self.config(cursor="crosshair")

    def _on_left_down(self, event):
        if self.locked:
            return
        self._drag_moved = False
        self._drag_start = (event.x, event.y)
        if self.route.kind == "stadium":
            if self.mode == "nodes" and self._near_rotate_handle(event.x, event.y):
                self._rotate_handle = True
                cx, cy = self.project(self.route.center[0], self.route.center[1])
                pointer_angle = math.degrees(math.atan2(cy - event.y, event.x - cx))
                self._rotate_offset = float(self.route.rotation_deg) - pointer_angle
                self.config(cursor="hand2")
                self.redraw(overlay_only=True)
            elif self.mode == "nodes" and self._near_center(event.x, event.y):
                self._drag_center = True
                self.config(cursor="fleur")
            else:
                self._begin_pan(event.x, event.y)
            return
        # free route
        if self.mode == "draw":
            self._drawing = True
            self._draw_points = [(event.x, event.y)]
            return
        idx = self._near_node(event.x, event.y)
        if idx is not None:
            self._drag_node = idx
            return
        self._drag_node = None
        # Empty click without movement will insert a node on release.

    def _on_left_move(self, event):
        if self.locked:
            return
        if self._drag_start is not None and (abs(event.x - self._drag_start[0]) > 3 or abs(event.y - self._drag_start[1]) > 3):
            self._drag_moved = True
        if self._rotate_handle:
            cx, cy = self.project(self.route.center[0], self.route.center[1])
            if math.hypot(event.x - cx, event.y - cy) >= 4.0:
                pointer_angle = math.degrees(math.atan2(cy - event.y, event.x - cx))
                angle = ((pointer_angle + self._rotate_offset + 180.0) % 360.0) - 180.0
                if abs(angle) < 0.005:
                    angle = 0.0
                self.route.rotation_deg = round(angle, 2)
                self.on_route_change(self.route, False)
                self.redraw(overlay_only=True)
            return
        if self._drag_center:
            lat, lon = self.unproject(event.x, event.y)
            self.route.center = (lat, lon)
            self.on_route_change(self.route, False)
            self.redraw(overlay_only=True)
            return
        if self._drawing:
            if not self._draw_points or math.hypot(event.x - self._draw_points[-1][0], event.y - self._draw_points[-1][1]) >= 3.0:
                self._draw_points.append((event.x, event.y))
                self.redraw(overlay_only=True)
            return
        if self._drag_node is not None:
            lat, lon = self.unproject(event.x, event.y)
            nodes = list(self.route.nodes)
            nodes[self._drag_node] = (lat, lon)
            self.route.nodes = nodes
            self.on_route_change(self.route, False)
            self.redraw(overlay_only=True)
            return
        if self._pan_origin is not None:
            self._on_pan_move(event)

    def _on_left_up(self, event):
        if self.locked:
            return
        if self._rotate_handle:
            self._rotate_handle = False
            self._hover_rotate = True
            self.on_route_change(self.route, True)
            self.redraw(overlay_only=True)
            return
        if self._drag_center:
            self._drag_center = False
            self.on_route_change(self.route, True)
            self.redraw(overlay_only=True)
            return
        if self._drawing:
            self._drawing = False
            pts = self._draw_points
            self._draw_points = []
            if len(pts) >= 4:
                total = sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
                if total >= 40:
                    if math.dist(pts[0], pts[-1]) < 18:
                        pts = pts[:-1]
                    simp = _rdp(pts, 2.4)
                    if len(simp) > 60:
                        step = len(simp) / 60.0
                        simp = [simp[int(i * step)] for i in range(60)]
                    if len(simp) >= 3:
                        nodes = [self.unproject(x, y) for x, y in simp]
                        self.route.kind = "free"
                        self.route.nodes = nodes
                        self.on_route_change(self.route, True)
                        self.on_status("已生成自由路线：%d 个节点，周长 %.1f m" % (len(nodes), self.route.length_m()))
            self.redraw()
            return
        if self._drag_node is not None:
            if self._drag_moved:
                self.route.nodes = list(self.route.nodes)
                self.on_route_change(self.route, True)
                self.redraw(overlay_only=True)
            self._drag_node = None
            return
        if self.route.kind == "free" and self.mode == "nodes" and not self._drag_moved and self._pan_origin is None:
            # Insert node on the nearest route edge, or append if fewer than 3 nodes.
            if len(self.route.nodes) < 3:
                self.route.nodes.append(self.unproject(event.x, event.y))
                new_index = len(self.route.nodes) - 1
            else:
                idx = self._near_segment_index(event.x, event.y)
                if idx is None:
                    return
                lat, lon = self.unproject(event.x, event.y)
                self.route.nodes.insert(idx + 1, (lat, lon))
                new_index = idx + 1
            self.on_route_change(self.route, True)
            self.redraw()
            self.on_status("已添加节点 #%d · 周长 %.1f m" % (new_index + 1, self.route.length_m()))
            return
        self._end_pan()

    def _near_segment_index(self, sx, sy, max_dist=20):
        screen = self._screen_path
        n = len(screen)
        if n < 3:
            return None
        best, bi = max_dist + 1, None
        for i in range(n):
            a, b = screen[i], screen[(i + 1) % n]
            d = _dist_point_segment(sx, sy, a[0], a[1], b[0], b[1])
            if d < best:
                best, bi = d, i
        return bi

    def _on_right_down(self, event):
        if self.locked:
            return
        if self.route.kind == "stadium" and self._hit_stadium_region(event.x, event.y):
            self._begin_right_rotation(event.x, event.y)
            return
        if self.route.kind == "free" and self.mode == "nodes":
            idx = self._near_node(event.x, event.y)
            if idx is not None:
                if len(self.route.nodes) <= 3:
                    self.on_status("自由路线至少保留 3 个节点")
                    return
                self.route.nodes.pop(idx)
                self._hover_node = None
                self.on_route_change(self.route, True)
                self.redraw()
                self.on_status("已删除节点 · 剩余 %d 个，周长 %.1f m" % (len(self.route.nodes), self.route.length_m()))
                return
        self._begin_pan(event.x, event.y)

    def _on_right_up(self, event):
        if self._right_rotating:
            self._right_rotating = False
            if self._rotate_offset is not None:
                self.on_route_change(self.route, True)
            self._rotate_offset = 0.0
            self.config(cursor="")
            self.redraw(overlay_only=True)
            return
        self._end_pan()

    def _on_mid_down(self, event):
        if self.locked:
            return
        self._begin_pan(event.x, event.y)

    def _on_mid_up(self, event):
        self._end_pan()

    def _begin_pan(self, x, y):
        self._right_rotating = False
        self._pan_origin = (x, y)
        self._pan_center = tuple(self.center_wgs)
        self.config(cursor="fleur")

    def _begin_right_rotation(self, x, y):
        """Right-button drag on/inside the stadium rotates it around its centre."""
        cx, cy = self.project(self.route.center[0], self.route.center[1])
        dist = math.hypot(x - cx, y - cy)
        self._right_rotating = True
        self._rotate_handle = False
        self._pan_origin = None
        self._pan_center = None
        if dist >= 12.0:
            pointer_angle = math.degrees(math.atan2(cy - y, x - cx))
            self._rotate_offset = float(self.route.rotation_deg) - pointer_angle
        else:
            # Starting at the very centre: wait until the pointer has moved
            # away from the centre before locking the angular offset, so the
            # route never jumps by a large angle on the first few pixels.
            self._rotate_offset = None
        self.config(cursor="hand2")
        self.redraw(overlay_only=True)

    def _rotate_right_to_pointer(self, x, y):
        cx, cy = self.project(self.route.center[0], self.route.center[1])
        dist = math.hypot(x - cx, y - cy)
        if dist < 4.0:
            return
        pointer_angle = math.degrees(math.atan2(cy - y, x - cx))
        if self._rotate_offset is None:
            if dist < 12.0:
                return
            self._rotate_offset = float(self.route.rotation_deg) - pointer_angle
            return
        angle = ((pointer_angle + self._rotate_offset + 180.0) % 360.0) - 180.0
        if abs(angle) < 0.005:
            angle = 0.0
        self.route.rotation_deg = round(angle, 2)
        self.on_route_change(self.route, False)
        self.redraw(overlay_only=True)

    def _on_pan_move(self, event):
        if self.locked:
            return
        if self._right_rotating:
            self._rotate_right_to_pointer(event.x, event.y)
            return
        if self._pan_origin is None:
            return
        sx0, sy0 = self._pan_origin
        dx, dy = event.x - sx0, event.y - sy0
        z = self._tile_zoom()
        scale = self._scale()
        cx, cy = self._world_px(*self._to_display_crs(self._pan_center[0], self._pan_center[1]), z)
        dlat, dlon = self._world_latlon(cx - dx / scale, cy - dy / scale, z)
        wlat, wlon = self._from_display_crs(dlat, dlon)
        self.center_wgs = [max(-84.0, min(84.0, wlat)), wlon]
        self._drag_moved = True
        self.redraw()

    def _end_pan(self):
        self._pan_origin = None
        self._pan_center = None
        self.config(cursor="crosshair" if self.mode == "draw" else "")

    def _on_wheel(self, event):
        if self.locked:
            return
        delta = 1 if event.delta > 0 else -1
        new_zoom = max(15.2, min(19.0, self.zoom + 0.22 * delta))
        if abs(new_zoom - self.zoom) < 1e-6:
            return
        # Keep the geographic point under the mouse fixed while zooming.
        fixed = self.unproject(event.x, event.y)
        self.zoom = new_zoom
        z = self._tile_zoom()
        scale = self._scale()
        w, h = self.winfo_width(), self.winfo_height()
        fx, fy = self._world_px(*self._to_display_crs(*fixed), z)
        ncx = fx - (event.x - w / 2.0) / scale
        ncy = fy - (event.y - h / 2.0) / scale
        dlat, dlon = self._world_latlon(ncx, ncy, z)
        wlat, wlon = self._from_display_crs(dlat, dlon)
        self.center_wgs = [max(-84.0, min(84.0, wlat)), wlon]
        self.redraw()

    # ---------- public helpers for app toolbar ----------
    def move_stadium_to_view_center(self):
        if self.route.kind != "stadium":
            return False
        self.route.center = tuple(self.center_wgs)
        self.on_route_change(self.route, True)
        self.redraw()
        return True

    def move_view(self, lat, lon, zoom=None, recenter_route=False):
        self.center_wgs = [float(lat), float(lon)]
        if zoom is not None:
            self.zoom = max(15.2, min(19.0, float(zoom)))
        if recenter_route and self.route.kind == "stadium":
            self.route.center = (float(lat), float(lon))
            self.on_route_change(self.route, True)
        self.redraw()

    def switch_kind(self, kind):
        """Convert current route between stadium and freehand, preserving geometry."""
        if kind == self.route.kind:
            return
        if kind == "free":
            self._rotate_handle = False
            self._right_rotating = False
            self._hover_rotate = False
            pts = self.route.display_path() or self.route.points()
            # Keep the freehand node count manageable by using the generated
            # stadium geometry as 16 evenly spaced control points.
            if len(pts) > 18:
                step = len(pts) / 16.0
                pts = [pts[int(i * step) % len(pts)] for i in range(16)]
            self.route.kind = "free"
            self.route.nodes = [(float(p[0]), float(p[1])) for p in pts]
            self.route.corner_radius_m = 2.0
            self.center_wgs = [sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)]
            self.mode = "nodes"
            self.config(cursor="")
        else:
            self._rotate_handle = False
            self._right_rotating = False
            self._hover_rotate = False
            pts = self.route.nodes
            if pts:
                lats = [p[0] for p in pts]; lons = [p[1] for p in pts]
                c = (sum(lats) / len(lats), sum(lons) / len(lons))
                mlat, mlon = meters_per_degree(c[0])
                half_width = max(20.0, (max(lons) - min(lons)) * mlon / 2.0)
                half_height = max(15.0, (max(lats) - min(lats)) * mlat / 2.0)
                radius = max(15.0, min(50.0, half_height))
                straight = max(10.0, 2.0 * half_width - 2.0 * radius)
                perimeter = 2.0 * straight + 2.0 * math.pi * radius
                self.route.kind = "stadium"
                self.route.center = c
                self.route.radius_m = round(radius, 1)
                self.route.perimeter_m = round(perimeter / 5.0) * 5.0
                self.route.rotation_deg = 0.0
                self.route.nodes = []
                self.center_wgs = [c[0], c[1]]
                self.mode = "nodes"
        self.on_route_change(self.route, True)
        self.redraw(overlay_only=False)
