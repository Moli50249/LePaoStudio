#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LePao Studio — 步道乐跑 · 轨迹工坊

A local Windows desktop studio for drawing a track, mirroring MuMu, logging in
to the official Lepao app, and simulating a GPS + accelerometer run.
"""
from __future__ import annotations

import base64
import ctypes
import io
import json
import math
import os
import queue
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

APP_DIR = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parent)
DATA_DIR = APP_DIR / "data"
LOGS_DIR = DATA_DIR / "logs"
TILES_DIR = DATA_DIR / "tiles"
SETTINGS_FILE = DATA_DIR / "settings.json"
ROUTES_FILE = DATA_DIR / "routes.json"
HISTORY_FILE = DATA_DIR / "history.json"
DOWNLOADS_DIR = APP_DIR.parent / "_downloads"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Operator-controlled emergency stop switch. Set True to disable device
# connection, login and run controls; the GUI then shows STOPPED_MESSAGE.
SAFETY_STOPPED = False
STOPPED_MESSAGE = (
    "LePao Studio 已停用。\n\n"
    "SAFETY_STOPPED 已启用：连接模拟器、登录与模拟跑步功能已关闭。\n"
    "本项目涉及模拟器登录与自动化操作，存在平台风控风险；\n"
    "请仅用于隔离的学习研究环境。如需恢复，请先阅读 README.md 中的运行风险。"
)

try:
    from PIL import Image, ImageTk
except Exception as exc:  # pragma: no cover
    raise SystemExit("LePao Studio 需要 Pillow：python -m pip install pillow (%s)" % exc)

from studio import __version__
from studio import theme as T
from studio.device import DeviceManager, PACKAGE, WECHAT, QQ
from studio.route import RouteData, default_route
from studio.runner import RunRequest, RunSession, RunOutcome
from studio.mapview import MapEditor, PROVIDERS
from studio.widgets import (
    RoundedButton, Card, Segmented, ProgressBar, ScrollFrame, StatTile, Field,
    rounded_rect, divider, badge,
)
from studio.geo import wgs84_to_gcj02, gcj02_to_wgs84


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_duration(seconds):
    seconds = max(0, int(seconds or 0))
    h, r = divmod(seconds, 3600)
    m, s = divmod(r, 60)
    return ("%d:%02d:%02d" % (h, m, s)) if h else ("%02d:%02d" % (m, s))


def fmt_pace(pace):
    if not pace or pace <= 0:
        return "--'--\""
    m = int(pace)
    s = int(round((pace - m) * 60))
    if s >= 60:
        m, s = m + 1, 0
    return "%d'%02d\"" % (m, s)


def read_json(path, fallback):
    try:
        if Path(path).is_file():
            return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        pass
    return fallback


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class StudioApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.data_dir = DATA_DIR
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        TILES_DIR.mkdir(parents=True, exist_ok=True)
        self.settings = read_json(SETTINGS_FILE, {})
        self.presets = read_json(ROUTES_FILE, [])
        self.history = read_json(HISTORY_FILE, [])
        self.current_page = "studio"
        self.msgq: queue.Queue = queue.Queue()
        self.device = DeviceManager(log=self._device_log)
        self.health = {}
        self.connecting = False
        self.session: RunSession | None = None
        self._auto_start_request = None
        self.run_state = "idle"
        self.last_telemetry = {}
        self.last_outcome: RunOutcome | None = None
        self.mirror_pil = None
        self.mirror_photo = None
        self.mirror_busy = False
        self.mirror_fail_count = 0
        self.mirror_last_ok = 0.0
        self._mirror_last_bytes = None
        self.mirror_popup: tk.Toplevel | None = None
        self.mirror_popup_label: tk.Label | None = None
        self.mirror_popup_job = None
        self._closing = False
        self._login_busy = False
        self.login_phase = "start"       # start | await_scan | oauth_ready | oauth_wait
        self._scan_poll_busy = False
        self._last_scan_poll = 0.0
        self._auto_start_check = None
        self._tile_poll_job = None
        self.nav_buttons = {}
        self.pages = {}
        self._load_route()
        self._build_root()
        self._build_topbar()
        self._build_sidebar()
        self._build_pages()
        self._switch_page(self.settings.get("current_page", "studio") if self.settings.get("current_page") in ("studio", "login", "history") else "studio")
        self._apply_route_to_ui()
        self._update_plan_preview()
        self._refresh_history_page()
        self.root.after(60, self._drain_queue)
        self.root.after(700, self._mirror_tick)
        self.root.after(250, lambda: self._connect_device_async(initial=True))
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Control-1>", lambda e: self._switch_page("studio"))
        self.root.bind("<Control-2>", lambda e: self._switch_page("login"))

    # ==================================================================
    #  data / settings
    # ==================================================================
    def _load_route(self):
        data = self.settings.get("route")
        try:
            self.route = RouteData.from_dict(data) if data else default_route()
        except Exception:
            self.route = default_route()

    def _default_settings(self):
        return {
            "vm_index": None, "provider": self.settings.get("provider", "amap"),
            "map_center": list(self.settings.get("map_center", [self.route.center[0], self.route.center[1]])),
            "map_zoom": self.settings.get("map_zoom", 17.35),
            "target_km": 2.0, "pace_min_km": 6.5, "cadence": 0,
            "enable_steps": True, "hide_window": True, "auto_finish": False,
            "kick_every_s": 0.0, "noise_m": 1.25, "lap_drift_m": 0.9,
            "traffic_events": True,
        }

    def _save_settings(self, extra=None):
        if getattr(self, "map_editor", None) is not None:
            self.settings["provider"] = self.map_editor.provider
            self.settings["map_center"] = list(self.map_editor.center_wgs)
            self.settings["map_zoom"] = self.map_editor.zoom
        if getattr(self, "var_target", None) is not None:
            for key, var in (("target_km", self.var_target), ("pace_min_km", self.var_pace),
                             ("cadence", self.var_cadence)):
                try:
                    self.settings[key] = float(var.get())
                except Exception:
                    pass
            for key, var in (("enable_steps", self.var_steps), ("hide_window", self.var_hide),
                             ("auto_finish", self.var_auto_finish)):
                self.settings[key] = bool(var.get())
            try:
                self.settings["kick_every_s"] = float(self.var_kick.get())
            except Exception:
                pass
        if extra:
            self.settings.update(extra)
        self.settings["route"] = self.route.to_dict()
        self.settings["current_page"] = self.current_page
        # keep defaults for first-run
        merged = dict(self._default_settings_base())
        merged.update(self.settings)
        self.settings = merged
        try:
            write_json(SETTINGS_FILE, self.settings)
        except Exception:
            pass

    def _default_settings_base(self):
        return {
            "vm_index": None, "provider": "amap", "map_center": list(self.route.center),
            "map_zoom": 17.35, "target_km": 2.0, "pace_min_km": 6.5, "cadence": 0,
            "enable_steps": True, "hide_window": True, "auto_finish": False,
            "kick_every_s": 0.0, "noise_m": 1.25, "lap_drift_m": 0.9, "traffic_events": True,
        }

    # ==================================================================
    #  root / top bar / sidebar
    # ==================================================================
    def _build_root(self):
        self.root.title("LePao Studio · 步道乐跑轨迹工坊")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = min(1540, sw - 80), min(930, sh - 96)
        w, h = max(1240, w), max(780, h)
        x, y = max(0, (sw - w) // 2), max(0, (sh - h) // 2 - 8)
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.root.minsize(1240, 780)
        self.root.configure(bg=T.BG)
        self.root.grid_columnconfigure(0, weight=0)
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=0)
        self.root.grid_rowconfigure(1, weight=1)
        try:
            self.root.iconbitmap(str(APP_DIR / "assets" / "app.ico"))
        except Exception:
            pass

    def _logo(self, parent, size=42, bg=T.BG_DEEP):
        c = tk.Canvas(parent, width=size, height=size, bg=bg, highlightthickness=0, bd=0)
        rounded_rect(c, 1, 1, size - 1, size - 1, 12, fill=T.SURFACE_2, outline=T.BORDER)
        c.create_oval(9, 12, size - 9, size - 12, outline=T.ACCENT, width=2)
        c.create_oval(14, 16, size - 14, size - 16, outline="#2A6A60", width=1)
        c.create_oval(size - 17, size - 20, size - 11, size - 14, fill="#FFFFFF", outline="")
        c.create_oval(size - 26, 11, size - 21, 16, fill=T.AMBER, outline="")
        return c

    def _build_topbar(self):
        bar = tk.Frame(self.root, bg=T.BG_DEEP, height=68, highlightbackground=T.BORDER_SOFT,
                       highlightthickness=0, bd=0)
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")
        bar.grid_propagate(False)
        brand = tk.Frame(bar, bg=T.BG_DEEP)
        brand.pack(side="left", padx=(18, 0), fill="y")
        self._logo(brand, 42).pack(side="left", pady=13)
        bt = tk.Frame(brand, bg=T.BG_DEEP)
        bt.pack(side="left", padx=(11, 0), pady=10)
        tk.Label(bt, text="LePao Studio", bg=T.BG_DEEP, fg=T.TEXT,
                 font=(T.FONT_NUM, 16, "bold")).pack(anchor="w")
        tk.Label(bt, text="步道乐跑 · 轨迹工坊", bg=T.BG_DEEP, fg=T.MUTED,
                 font=T.font(8)).pack(anchor="w")

        tk.Frame(bar, bg=T.BORDER_SOFT, width=1, height=32).pack(side="left", padx=(22, 16))
        self.page_title = tk.Label(bar, text="轨迹工坊", bg=T.BG_DEEP, fg=T.TEXT,
                                   font=T.font(14, "bold"))
        self.page_title.pack(side="left")
        self.page_crumb = tk.Label(bar, text="DRAW  /  RUN  /  VERIFY", bg=T.BG_DEEP, fg=T.DIM,
                                   font=(T.FONT_NUM, 8))
        self.page_crumb.pack(side="left", padx=(14, 0), pady=(4, 0))

        right = tk.Frame(bar, bg=T.BG_DEEP)
        right.pack(side="right", padx=(0, 18), fill="y")
        self.top_status_dot = tk.Canvas(right, width=10, height=10, bg=T.SURFACE, highlightthickness=0, bd=0)
        self.status_pill = tk.Frame(right, bg=T.SURFACE, highlightbackground=T.BORDER_SOFT, highlightthickness=1)
        self.status_pill.pack(side="left", pady=16)
        self.top_status_dot = tk.Canvas(self.status_pill, width=9, height=9, bg=T.SURFACE, highlightthickness=0, bd=0)
        self.top_status_dot.pack(side="left", padx=(11, 6), pady=8)
        self.top_status_dot_id = self.top_status_dot.create_oval(1, 1, 8, 8, fill=T.AMBER, outline="")
        self.top_status_label = tk.Label(self.status_pill, text="正在检测模拟器…", bg=T.SURFACE, fg=T.TEXT_SOFT,
                                         font=T.font(9))
        self.top_status_label.pack(side="left", padx=(0, 11), pady=6)
        self.btn_show_emu_top = RoundedButton(right, text="显示模拟器", width=88, height=34, style="ghost",
                                               font=T.font(9), command=self._show_emulator)
        self.btn_show_emu_top.pack(side="left", padx=(10, 0), pady=16)
        self.btn_refresh_top = RoundedButton(right, text="刷新环境", width=84, height=34, style="ghost",
                                              font=T.font(9), command=lambda: self._connect_device_async(initial=False))
        self.btn_refresh_top.pack(side="left", padx=(6, 0), pady=16)

    def _build_sidebar(self):
        side = tk.Frame(self.root, bg=T.SIDEBAR, width=226, highlightbackground=T.BORDER_SOFT, highlightthickness=0)
        side.grid(row=1, column=0, sticky="nsew")
        side.grid_propagate(False)
        side.pack_propagate(False)
        tk.Label(side, text="工作台", bg=T.SIDEBAR, fg=T.DIM, font=T.font(8)).pack(anchor="w", padx=20, pady=(22, 8))
        nav_items = [
            ("studio", "01   轨迹工坊", "绘制跑道 · 模拟跑步"),
            ("login", "02   登录中心", "环境检查 · 微信扫码"),
            ("history", "03   运行记录", "历史成绩 · 路线库"),
        ]
        for key, label, sub in nav_items:
            wrap = tk.Frame(side, bg=T.SIDEBAR)
            wrap.pack(fill="x", padx=12, pady=3)
            btn = RoundedButton(wrap, text=label, width=198, height=44, style="ghost", radius=10,
                                font=T.font(10, "bold"), command=lambda k=key: self._switch_page(k))
            btn.pack(fill="x")
            btn._nav_sub = sub
            self.nav_buttons[key] = btn
        tk.Frame(side, bg=T.BORDER_SOFT, height=1).pack(fill="x", padx=20, pady=18)
        tk.Label(side, text="工具", bg=T.SIDEBAR, fg=T.DIM, font=T.font(8)).pack(anchor="w", padx=20, pady=(0, 6))
        for label, cmd in (("环境与参数设置", self._open_settings),
                           ("使用说明与来源", self._open_help)):
            b = RoundedButton(side, text=label, width=198, height=36, style="ghost", radius=9,
                              font=T.font(9), command=cmd)
            b.pack(padx=14, pady=3)
        bottom = tk.Frame(side, bg=T.SIDEBAR)
        bottom.pack(side="bottom", fill="x", padx=16, pady=16)
        card = tk.Frame(bottom, bg=T.SURFACE, highlightbackground=T.BORDER_SOFT, highlightthickness=1)
        card.pack(fill="x")
        tk.Label(card, text="本地优先", bg=T.SURFACE, fg=T.ACCENT, font=T.font(9, "bold")).pack(anchor="w", padx=12, pady=(11, 2))
        tk.Label(card, text="路线、设置与历史仅存本机\n不保存账号密码与登录凭证",
                 bg=T.SURFACE, fg=T.MUTED, font=T.font(8), justify="left").pack(anchor="w", padx=12, pady=(0, 10))
        tk.Label(side, text="v%s  ·  MuMu Android 12" % __version__, bg=T.SIDEBAR, fg=T.DIM,
                 font=(T.FONT_NUM, 8)).pack(side="bottom", pady=(0, 6))

    # ==================================================================
    #  pages container / navigation
    # ==================================================================
    def _build_pages(self):
        container = tk.Frame(self.root, bg=T.BG)
        container.grid(row=1, column=1, sticky="nsew")
        container.grid_rowconfigure(0, weight=1)
        container.grid_columnconfigure(0, weight=1)
        self.page_studio = tk.Frame(container, bg=T.BG)
        self.page_login = tk.Frame(container, bg=T.BG)
        self.page_history = tk.Frame(container, bg=T.BG)
        for f in (self.page_studio, self.page_login, self.page_history):
            f.grid(row=0, column=0, sticky="nsew")
        self._build_studio_page()
        self._build_login_page()
        self._build_history_page()
        self.pages = {"studio": self.page_studio, "login": self.page_login, "history": self.page_history}

    def _switch_page(self, key):
        if key not in self.pages:
            return
        old = self.current_page
        self.current_page = key
        for k, frame in self.pages.items():
            if k == key:
                frame.tkraise()
        titles = {"studio": ("轨迹工坊", "DRAW  /  RUN  /  VERIFY"),
                  "login": ("登录中心", "DEVICE  /  WECHAT  /  ACCOUNT"),
                  "history": ("运行记录", "HISTORY  /  ROUTES  /  LOGS")}
        self.page_title.configure(text=titles[key][0])
        self.page_crumb.configure(text=titles[key][1])
        for k, btn in self.nav_buttons.items():
            if k == key:
                btn.set_style("custom", (T.ACCENT_SOFT, T.ACCENT, "#124B3B", T.ACCENT))
            else:
                btn.set_style("ghost")
        if key == "login":
            self._refresh_login_health_widgets()
            if (self.health.get("connected") and not self._login_busy and self.login_phase == "start"
                    and self.health.get("app_version") == "4.3.1"):
                if self.health.get("account_logged_in"):
                    self._set_login_banner("环境就绪，乐跑 4.3.1 已处于登录状态。可直接到轨迹工坊开始模拟；如需切换账号再重新扫码授权。", "ok")
                elif self.health.get("wechat"):
                    self._set_login_banner("环境就绪：乐跑 4.3.1 与微信已安装。点击「打开微信扫码登录」开始授权。", "ok")
            self._kick_mirror()
        elif key == "history":
            self._refresh_history_page()
        self.settings["current_page"] = key
        if old != key:
            self._save_settings()

    # ==================================================================
    #  studio page
    # ==================================================================
    def _checkbox(self, parent, text, var, bg):
        return tk.Checkbutton(parent, text=text, variable=var, bg=bg, fg=T.TEXT_SOFT,
                              activebackground=bg, activeforeground=T.TEXT, selectcolor=T.BG_DEEP,
                              font=T.font(9), highlightthickness=0, bd=0, anchor="w",
                              padx=0, pady=2, cursor="hand2")

    def _build_studio_page(self):
        page = self.page_studio
        page.configure(bg=T.BG)
        page.grid_columnconfigure(0, weight=1, minsize=640)
        page.grid_columnconfigure(1, weight=0, minsize=384)
        page.grid_rowconfigure(1, weight=1)

        # Heading
        head = tk.Frame(page, bg=T.BG)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=22, pady=(18, 10))
        left = tk.Frame(head, bg=T.BG)
        left.pack(side="left")
        tk.Label(left, text="绘制跑道，然后交给它去跑", bg=T.BG, fg=T.TEXT, font=T.font(17, "bold")).pack(anchor="w")
        tk.Label(left, text="在地图上拖动节点或手绘一圈；轨迹以 WGS-84 保存，下发时自动补偿 MuMu 坐标转换。",
                 bg=T.BG, fg=T.MUTED, font=T.font(9)).pack(anchor="w", pady=(3, 0))
        tip = badge(head, "提示：请把跑道放在你学校允许乐跑的区域", fg=T.AMBER, bg=T.AMBER_SOFT, border="#5A4020",
                    font=T.font(8))
        tip.pack(side="right", pady=(10, 0))

        # Left: map + toolbar
        left_col = tk.Frame(page, bg=T.BG)
        left_col.grid(row=1, column=0, sticky="nsew", padx=(22, 0), pady=(0, 20))
        left_col.grid_rowconfigure(0, weight=1)
        left_col.grid_columnconfigure(0, weight=1)
        map_card = tk.Frame(left_col, bg=T.BG_DEEP, highlightbackground=T.BORDER, highlightthickness=1)
        map_card.grid(row=0, column=0, sticky="nsew")
        map_card.grid_rowconfigure(0, weight=1)
        map_card.grid_columnconfigure(0, weight=1)
        provider = self.settings.get("provider", "amap")
        if provider not in PROVIDERS:
            provider = "amap"
        self.map_editor = MapEditor(
            map_card, self.route, DATA_DIR, on_route_change=self._on_map_route_change,
            on_status=self._map_status, bg="#0B1524",
        )
        self.map_editor.grid(row=0, column=0, sticky="nsew")
        self.map_editor.set_provider(provider)
        saved_center = self.settings.get("map_center")
        saved_zoom = self.settings.get("map_zoom")
        if isinstance(saved_center, (list, tuple)) and len(saved_center) == 2:
            self.map_editor.center_wgs = [float(saved_center[0]), float(saved_center[1])]
        if saved_zoom:
            self.map_editor.zoom = max(15.2, min(19.0, float(saved_zoom)))
        self.map_editor.redraw()

        # Search overlay
        search = tk.Frame(map_card, bg="#081421", highlightbackground="#284866", highlightthickness=1)
        search.place(x=14, y=14, height=38, width=384)
        tk.Label(search, text="⌕", bg="#081421", fg=T.ACCENT, font=("Segoe UI Symbol", 13)).pack(side="left", padx=(9, 2))
        self.search_var = tk.StringVar()
        self.search_entry = tk.Entry(search, textvariable=self.search_var, bg="#081421", fg=T.TEXT,
                                     insertbackground=T.ACCENT, relief="flat", bd=0, font=T.font(9),
                                     highlightthickness=0, width=25)
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(2, 4), pady=8)
        self._search_placeholder_on = False
        self._show_search_placeholder()
        self.search_entry.bind("<FocusIn>", self._search_focus_in)
        self.search_entry.bind("<FocusOut>", self._search_focus_out)
        self.search_entry.bind("<Return>", lambda e: self._search_location())
        RoundedButton(search, text="定位", width=52, height=28, style="primary", radius=7,
                      font=T.font(8, "bold"), command=self._search_location).pack(side="right", padx=4)

        # Map toolbar
        toolbar = tk.Frame(left_col, bg=T.BG)
        toolbar.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        tk.Label(toolbar, text="跑道", bg=T.BG, fg=T.DIM, font=T.font(8)).pack(side="left", padx=(0, 7))
        self.kind_seg = Segmented(toolbar, [("标准操场", "stadium"), ("自由路线", "free")],
                                  value=self.route.kind, command=self._on_kind_selected, bg=T.BG, height=34, min_width=86)
        self.kind_seg.pack(side="left")
        tk.Frame(toolbar, bg=T.BORDER_SOFT, width=1, height=24).pack(side="left", padx=12)
        self.mode_frame = tk.Frame(toolbar, bg=T.BG)
        self.mode_seg = Segmented(self.mode_frame, [("节点编辑", "nodes"), ("手绘路线", "draw")],
                                  value="nodes", command=self._on_mode_selected, bg=T.BG, height=34, min_width=86)
        self.mode_seg.pack(side="left")
        self.rot_frame = tk.Frame(toolbar, bg=T.BG)
        self.btn_rotate_left = RoundedButton(self.rot_frame, text="↺ 逆时针 15°", width=102, height=34,
                                              style="ghost", radius=9, font=T.font(9),
                                              command=lambda: self._nudge_rotation(15), bg=T.BG)
        self.btn_rotate_left.pack(side="left", padx=(0, 6))
        self.lbl_rot_tool = tk.Label(self.rot_frame, text="0°", bg=T.SURFACE_2, fg=T.AMBER,
                                     font=T.font(10, "bold", numeric=True), width=5, anchor="center",
                                     padx=2, pady=7, highlightbackground=T.BORDER, highlightthickness=1)
        self.lbl_rot_tool.pack(side="left", padx=(0, 6))
        self.btn_rotate_right = RoundedButton(self.rot_frame, text="顺时针 15° ↻", width=102, height=34,
                                               style="ghost", radius=9, font=T.font(9),
                                               command=lambda: self._nudge_rotation(-15), bg=T.BG)
        self.btn_rotate_right.pack(side="left")
        RoundedButton(toolbar, text="回到路线", width=86, height=34, style="ghost", font=T.font(9),
                      command=self._focus_route).pack(side="right", padx=(6, 0))
        RoundedButton(toolbar, text="清除轨迹", width=86, height=34, style="ghost", font=T.font(9),
                      command=self._clear_runner_trail).pack(side="right", padx=(6, 0))

        # Right: scrollable inspector
        right = ScrollFrame(page, bg=T.BG)
        right.grid(row=1, column=1, sticky="nsew", padx=(14, 16), pady=(0, 16))
        self.studio_scroll = right
        inner = right.inner
        inner.configure(padx=2, pady=2)

        # ---------- plan card ----------
        plan = Card(inner)
        plan.pack(fill="x", padx=(4, 8), pady=(0, 12))
        pb = tk.Frame(plan, bg=plan.body_bg)
        pb.pack(fill="x", padx=16, pady=14)
        tr = tk.Frame(pb, bg=plan.body_bg)
        tr.pack(fill="x")
        tk.Label(tr, text="跑步计划", bg=plan.body_bg, fg=T.TEXT, font=T.font(12, "bold")).pack(side="left")
        badge(tr, "PLAN", fg=T.BLUE, bg=T.BLUE_SOFT, font=(T.FONT_NUM, 8)).pack(side="right")

        tk.Label(pb, text="目标里程", bg=plan.body_bg, fg=T.MUTED, font=T.font(9)).pack(anchor="w", pady=(12, 5))
        chips = tk.Frame(pb, bg=plan.body_bg)
        chips.pack(fill="x", pady=(0, 8))
        self.target_chips = {}
        for val in (1.5, 2.0, 3.0, 5.0):
            b = RoundedButton(chips, text="%.1f km" % val, width=70, height=30, style="chip", radius=8,
                              font=T.font(9, "bold"), command=lambda v=val: self._set_target_chip(v), bg=plan.body_bg)
            b.pack(side="left", padx=(0, 6))
            self.target_chips[val] = b
        fields = tk.Frame(pb, bg=plan.body_bg)
        fields.pack(fill="x")
        fields.grid_columnconfigure(0, weight=1)
        fields.grid_columnconfigure(1, weight=1)
        self.var_target = tk.StringVar(value=str(self.settings.get("target_km", 2.0)))
        self.var_pace = tk.StringVar(value=str(self.settings.get("pace_min_km", 6.5)))
        self.field_target = Field(fields, "目标里程（公里）", self.var_target.get(), width=10, suffix="km",
                                  bg=plan.body_bg, numeric=True)
        self.field_target.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.field_target.var = self.var_target
        self.field_pace = Field(fields, "目标配速（分钟/公里）", self.var_pace.get(), width=10, suffix="min/km",
                                bg=plan.body_bg, numeric=True)
        self.field_pace.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self.field_pace.var = self.var_pace
        self._bind_field(self.field_target)
        self._bind_field(self.field_pace)
        self.lbl_pace_hint = tk.Label(pb, text="", bg=plan.body_bg, fg=T.MUTED, font=T.font(8), anchor="w")
        self.lbl_pace_hint.pack(fill="x", pady=(7, 0))
        divider(pb, bg=plan.body_bg, pady=8)

        self.var_steps = tk.BooleanVar(value=bool(self.settings.get("enable_steps", True)))
        self.var_hide = tk.BooleanVar(value=bool(self.settings.get("hide_window", True)))
        self.var_auto_finish = tk.BooleanVar(value=bool(self.settings.get("auto_finish", False)))
        self.var_cadence = tk.StringVar(value=str(self.settings.get("cadence", 0) or 0))
        self.var_kick = tk.StringVar(value=str(self.settings.get("kick_every_s", 0) or 0))
        self._checkbox(pb, "同步发送步数脉冲（取决于 MuMu 版本）", self.var_steps, plan.body_bg).pack(fill="x")
        self._checkbox(pb, "后台运行：把模拟器窗口移到屏幕外", self.var_hide, plan.body_bg).pack(fill="x", pady=(2, 0))
        af_row = tk.Frame(pb, bg=plan.body_bg)
        af_row.pack(fill="x", pady=(2, 0))
        self._checkbox(af_row, "达标后自动结束并保存（实验性）", self.var_auto_finish, plan.body_bg).pack(side="left")
        self.btn_adv = RoundedButton(pb, text="高级设置  ▾", width=100, height=26, style="ghost", radius=7,
                                     font=T.font(8), command=self._toggle_advanced, bg=plan.body_bg)
        self.btn_adv.pack(anchor="w", pady=(4, 0))
        self.adv_frame = tk.Frame(pb, bg=plan.body_bg)
        af = tk.Frame(self.adv_frame, bg=plan.body_bg)
        af.pack(fill="x", pady=(6, 0))
        af.grid_columnconfigure(0, weight=1)
        af.grid_columnconfigure(1, weight=1)
        self.field_cadence = Field(af, "步频（0=自动，上限 84）", self.var_cadence.get(), width=8, suffix="步/分",
                                   bg=plan.body_bg, numeric=True)
        self.field_cadence.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.field_cadence.var = self.var_cadence
        self.field_kick = Field(af, "定位保底刷新间隔（0=关闭）", self.var_kick.get(), width=8, suffix="秒",
                                bg=plan.body_bg, numeric=True)
        self.field_kick.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self.field_kick.var = self.var_kick
        self._bind_field(self.field_cadence)
        self._bind_field(self.field_kick)
        self._plan_checks = [w for w in pb.winfo_children() if isinstance(w, tk.Checkbutton)]
        for child in pb.winfo_children():
            if isinstance(child, tk.Frame):
                self._plan_checks += [w for w in child.winfo_children() if isinstance(w, tk.Checkbutton)]

        self.lbl_run_notice = tk.Label(pb, text="登录后，在乐跑首页点击「开始模拟」，再在 App 中点击「开始乐跑」。",
                                       bg=plan.body_bg, fg=T.TEXT_SOFT, font=T.font(9), justify="left",
                                       anchor="w", wraplength=318)
        self.lbl_run_notice.pack(fill="x", pady=(10, 8))
        self.btn_start = RoundedButton(pb, text="▶   开始模拟", width=316, height=54, style="primary",
                                       radius=13, font=T.font(13, "bold"), command=self._on_start_clicked)
        self.btn_start.pack(fill="x")
        self.run_controls = tk.Frame(pb, bg=plan.body_bg)
        self.btn_pause = RoundedButton(self.run_controls, text="手动暂停", width=152, height=48, style="amber",
                                       radius=12, font=T.font(10, "bold"), command=self._on_pause_clicked)
        self.btn_pause.pack(side="left", padx=(0, 6))
        self.btn_stop = RoundedButton(self.run_controls, text="停止模拟", width=154, height=48, style="danger",
                                      radius=12, font=T.font(10, "bold"), command=self._on_stop_clicked)
        self.btn_stop.pack(side="left", padx=(6, 0))

        # ---------- geometry card ----------
        geo = Card(inner)
        geo.pack(fill="x", padx=(4, 8), pady=(0, 12))
        gb = tk.Frame(geo, bg=geo.body_bg)
        gb.pack(fill="x", padx=16, pady=14)
        tr = tk.Frame(gb, bg=geo.body_bg)
        tr.pack(fill="x")
        tk.Label(tr, text="跑道几何", bg=geo.body_bg, fg=T.TEXT, font=T.font(12, "bold")).pack(side="left")
        self.lbl_geo_len = tk.Label(tr, text="400.0 m", bg=geo.body_bg, fg=T.ACCENT,
                                    font=T.font(10, "bold", numeric=True))
        self.lbl_geo_len.pack(side="right")
        self.var_perimeter = tk.StringVar(value="400")
        self.var_radius = tk.StringVar(value="36.5")
        self.var_rotation = tk.StringVar(value="0")
        gr = tk.Frame(gb, bg=geo.body_bg)
        gr.pack(fill="x", pady=(10, 0))
        gr.grid_columnconfigure(0, weight=1)
        gr.grid_columnconfigure(1, weight=1)
        gr.grid_columnconfigure(2, weight=1)
        self.field_perimeter = Field(gr, "周长", "400", width=5, suffix="m", bg=geo.body_bg, numeric=True)
        self.field_perimeter.var = self.var_perimeter
        self.field_perimeter.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.field_radius = Field(gr, "弯道半径", "36.5", width=5, suffix="m", bg=geo.body_bg, numeric=True)
        self.field_radius.var = self.var_radius
        self.field_radius.grid(row=0, column=1, sticky="ew", padx=4)
        self.field_rotation = Field(gr, "旋转角", "0", width=5, suffix="°", bg=geo.body_bg, numeric=True)
        self.field_rotation.var = self.var_rotation
        self.field_rotation.grid(row=0, column=2, sticky="ew", padx=(4, 0))
        gbtns = tk.Frame(gb, bg=geo.body_bg)
        gbtns.pack(fill="x", pady=(8, 0))
        self.btn_apply_stadium = RoundedButton(gbtns, text="应用参数", width=92, height=30, style="primary",
                                                radius=8, font=T.font(8, "bold"),
                                                command=lambda: self._apply_stadium_params(False), bg=geo.body_bg)
        self.btn_apply_stadium.pack(side="left", padx=(0, 5))
        self.btn_center_stadium = RoundedButton(gbtns, text="以视野中心定位", width=126, height=30, style="blue",
                                                 radius=8, font=T.font(8, "bold"),
                                                 command=lambda: self._apply_stadium_params(True), bg=geo.body_bg)
        self.btn_center_stadium.pack(side="left", padx=(0, 5))
        self.btn_reset_stadium = RoundedButton(gbtns, text="恢复 400m", width=88, height=30, style="ghost",
                                                radius=8, font=T.font(8), command=self._reset_stadium, bg=geo.body_bg)
        self.btn_reset_stadium.pack(side="left")
        self.lbl_geo_hint = tk.Label(gb, text="标准操场：拖橙色圆心移动，拖蓝色旋转柄或点地图下方按钮调整朝向。",
                                     bg=geo.body_bg, fg=T.MUTED, font=T.font(8), justify="left",
                                     wraplength=318, anchor="w")
        self.lbl_geo_hint.pack(fill="x", pady=(8, 0))

        # ---------- telemetry card ----------
        tele = Card(inner)
        tele.pack(fill="x", padx=(4, 8), pady=(0, 12))
        tb = tk.Frame(tele, bg=tele.body_bg)
        tb.pack(fill="x", padx=16, pady=14)
        tr = tk.Frame(tb, bg=tele.body_bg)
        tr.pack(fill="x")
        tk.Label(tr, text="实时遥测", bg=tele.body_bg, fg=T.TEXT, font=T.font(12, "bold")).pack(side="left")
        self.run_badge = tk.Label(tr, text="待命", bg=T.SURFACE_2, fg=T.MUTED, font=T.font(8, "bold"),
                                  padx=9, pady=3)
        self.run_badge.pack(side="right")
        tiles = tk.Frame(tb, bg=tele.body_bg)
        tiles.pack(fill="x", pady=(12, 10))
        tiles.grid_columnconfigure(0, weight=1, uniform="stat")
        tiles.grid_columnconfigure(1, weight=1, uniform="stat")
        self.tile_dist = StatTile(tiles, "已跑里程", "0.000", "km", accent=T.ACCENT, bg=T.SURFACE_2)
        self.tile_dist.grid(row=0, column=0, sticky="ew", padx=(0, 5), pady=(0, 8))
        self.tile_time = StatTile(tiles, "用时", "00:00", "", accent=T.BLUE, bg=T.SURFACE_2)
        self.tile_time.grid(row=0, column=1, sticky="ew", padx=(5, 0), pady=(0, 8))
        self.tile_pace = StatTile(tiles, "当前/平均配速", "--'--\"", "/km", accent=T.AMBER, bg=T.SURFACE_2)
        self.tile_pace.grid(row=1, column=0, sticky="ew", padx=(0, 5))
        self.tile_steps = StatTile(tiles, "已发送步数脉冲", "0", "步", accent=T.PURPLE, bg=T.SURFACE_2)
        self.tile_steps.grid(row=1, column=1, sticky="ew", padx=(5, 0))
        pr = tk.Frame(tb, bg=tele.body_bg)
        pr.pack(fill="x", pady=(2, 0))
        self.lbl_progress_left = tk.Label(pr, text="0.00 / 2.00 km", bg=tele.body_bg, fg=T.TEXT_SOFT,
                                          font=T.font(8, "bold"))
        self.lbl_progress_left.pack(side="left")
        self.lbl_progress_right = tk.Label(pr, text="0%", bg=tele.body_bg, fg=T.ACCENT,
                                           font=T.font(8, "bold"))
        self.lbl_progress_right.pack(side="right")
        self.pb = ProgressBar(tb, height=9, bg=tele.body_bg)
        self.pb.pack(fill="x", pady=(6, 8))
        self.lbl_run_footer = tk.Label(tb, text="等待开始 · 定位 0 次 · 失败 0 次",
                                       bg=tele.body_bg, fg=T.MUTED, font=T.font(8), anchor="w")
        self.lbl_run_footer.pack(fill="x")

        # Put telemetry directly under the plan so it is visible while running;
        # geometry controls move below it.
        geo.pack_forget()
        geo.pack(fill="x", padx=(4, 8), pady=(0, 12), after=tele)

        # ---------- log card ----------
        logc = Card(inner)
        logc.pack(fill="x", padx=(4, 8), pady=(0, 10))
        lb = tk.Frame(logc, bg=logc.body_bg)
        lb.pack(fill="both", expand=True, padx=14, pady=12)
        tr = tk.Frame(lb, bg=logc.body_bg)
        tr.pack(fill="x", pady=(0, 8))
        tk.Label(tr, text="运行日志", bg=logc.body_bg, fg=T.TEXT, font=T.font(11, "bold")).pack(side="left")
        RoundedButton(tr, text="清空", width=52, height=24, style="ghost", radius=6, font=T.font(8),
                      command=lambda: self._clear_log(self.log_text), bg=logc.body_bg).pack(side="right")
        self.log_text = self._make_log_box(lb, height=9)
        self._append_log(self.log_text, "[%s] LePao Studio 已启动，等待环境连接…" % time.strftime("%H:%M:%S"))
        self.root.after(300, lambda: self.studio_scroll.canvas.yview_moveto(0.0))

    def _bind_field(self, field):
        field.var.trace_add("write", lambda *a: self._update_plan_preview())
        field.on_return(self._update_plan_preview)

    def _make_log_box(self, parent, height=9, bg=T.BG_DEEP):
        box = tk.Frame(parent, bg=bg, highlightbackground=T.BORDER_SOFT, highlightthickness=1)
        box.pack(fill="both", expand=True)
        txt = tk.Text(box, height=height, bg=bg, fg="#B8CCE3", insertbackground=T.ACCENT,
                      relief="flat", bd=0, wrap="word", font=("Consolas", 8),
                      padx=9, pady=7, highlightthickness=0, state="disabled")
        sb = tk.Scrollbar(box, orient="vertical", command=txt.yview, width=7, relief="flat", bd=0,
                          highlightthickness=0, troughcolor=bg, bg=T.SURFACE_3, activebackground=T.ACCENT)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.tag_configure("accent", foreground=T.ACCENT)
        txt.tag_configure("warn", foreground=T.AMBER)
        txt.tag_configure("err", foreground=T.RED)
        txt.tag_configure("muted", foreground=T.MUTED)
        return txt

    def _append_log(self, widget, text, tag=None):
        try:
            widget.configure(state="normal")
            widget.insert("end", text + "\n", tag or ())
            # Keep the widget bounded.
            lines = int(widget.index("end-1c").split(".")[0])
            if lines > 420:
                widget.delete("1.0", "%d.0" % (lines - 350))
            widget.see("end")
            widget.configure(state="disabled")
        except Exception:
            pass

    def _clear_log(self, widget):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.configure(state="disabled")

    def _toggle_advanced(self):
        if self.adv_frame.winfo_manager():
            self.adv_frame.pack_forget()
            self.btn_adv.set_text("高级设置  ▾")
        else:
            self.adv_frame.pack(fill="x", before=self.lbl_run_notice)
            self.btn_adv.set_text("高级设置  ▴")

    # ---------- studio helpers ----------
    def _show_search_placeholder(self):
        self._search_placeholder_on = True
        self.search_entry.configure(fg=T.DIM)
        self.search_var.set("搜索地点，或输入 纬度,经度")

    def _search_focus_in(self, _):
        if self._search_placeholder_on:
            self._search_placeholder_on = False
            self.search_var.set("")
            self.search_entry.configure(fg=T.TEXT)

    def _search_focus_out(self, _):
        if not self.search_var.get().strip():
            self._show_search_placeholder()

    def _map_status(self, text):
        self._run_notice(text, T.ACCENT)
        self._append_log(self.log_text, "[%s] %s" % (time.strftime("%H:%M:%S"), text), "muted")

    def _run_notice(self, text, color=T.TEXT_SOFT):
        try:
            self.lbl_run_notice.configure(text=text, fg=color)
        except Exception:
            pass

    def _device_log(self, text):
        self.msgq.put(("log", "[%s] %s" % (time.strftime("%H:%M:%S"), text)))

    def _on_map_route_change(self, route, final):
        self._sync_route_labels()
        if route.kind == "stadium":
            self.var_perimeter.set(("%.1f" % route.perimeter_m).rstrip("0").rstrip("."))
            self.var_radius.set(("%.1f" % route.radius_m).rstrip("0").rstrip("."))
            self.var_rotation.set(("%.1f" % route.rotation_deg).rstrip("0").rstrip("."))
        self._update_plan_preview()
        if final:
            self._save_settings()
        self.root.after(50, self._sync_controls_from_route)

    def _focus_route(self):
        self.map_editor.focus_route()
        self._save_settings()

    def _clear_runner_trail(self):
        self.map_editor.clear_trail()

    def _set_target_chip(self, val):
        self.var_target.set(str(val))
        self._update_plan_preview()

    def _on_kind_selected(self, kind):
        if kind == self.route.kind:
            return
        if kind == "free" and self.route.kind == "stadium":
            # User explicitly switches to a free route: keep the current
            # stadium geometry convertible, then switch to node mode.
            self.map_editor.switch_kind("free")
        elif kind == "stadium" and self.route.kind == "free":
            try:
                self.map_editor.switch_kind("stadium")
            except Exception as exc:
                self._run_notice("无法转换：%s" % exc, T.AMBER)
                self.kind_seg.set_value(self.route.kind)
                return
        self._sync_controls_from_route()
        self._apply_route_to_ui()
        self._save_settings()

    def _on_mode_selected(self, mode):
        if mode == "draw":
            if self.route.kind != "free":
                self.map_editor.switch_kind("free")
                self.kind_seg.set_value("free")
        self.map_editor.set_mode(mode)
        self._sync_controls_from_route()
        self._save_settings()

    def _apply_stadium_params(self, recenter=False):
        try:
            perimeter = float(self.var_perimeter.get())
            radius = float(self.var_radius.get())
            rotation = float(self.var_rotation.get())
        except Exception:
            self._run_notice("跑道参数不是有效数字", T.RED)
            return
        center = tuple(self.map_editor.center_wgs) if recenter else self.route.center
        try:
            # Validate before mutating UI state.
            from studio.route import RouteData
            test = RouteData(kind="stadium", center=center, perimeter_m=perimeter,
                             radius_m=radius, rotation_deg=rotation)
            test.build_track()
        except Exception as exc:
            self._run_notice("跑道参数无效：%s" % exc, T.RED)
            return
        self.route.kind = "stadium"
        self.route.center = center
        self.route.perimeter_m = perimeter
        self.route.radius_m = radius
        self.route.rotation_deg = rotation
        if recenter:
            self.map_editor.center_wgs = [center[0], center[1]]
        self.kind_seg.set_value("stadium")
        self.map_editor.mode = "nodes"
        self.mode_seg.set_value("nodes")
        self.map_editor.set_mode("nodes")
        self._sync_route_labels()
        self._update_plan_preview()
        self.map_editor.redraw()
        self._sync_controls_from_route()
        self._save_settings()
        self._run_notice("标准跑道已更新：周长 %.1f m · 朝向 %d°" %
                         (self.route.length_m(), round(self.route.rotation_deg)), T.TEXT_SOFT)

    def _nudge_rotation(self, delta):
        if self.route.kind != "stadium" or self.run_state not in ("idle", "done"):
            return
        angle = ((float(self.route.rotation_deg) + float(delta) + 180.0) % 360.0) - 180.0
        if abs(angle) < 0.005:
            angle = 0.0
        self.route.rotation_deg = round(angle, 2)
        self.var_rotation.set(("%.1f" % self.route.rotation_deg).rstrip("0").rstrip("."))
        self.map_editor.redraw(overlay_only=True)
        self._sync_route_labels()
        self._update_plan_preview()
        self._sync_controls_from_route()
        self._save_settings()
        self._run_notice("标准跑道已旋转至 %d°（也可直接拖动地图上的蓝色旋转柄）" %
                         round(self.route.rotation_deg), T.TEXT_SOFT)

    def _reset_stadium(self):
        self.var_perimeter.set("400")
        self.var_radius.set("36.5")
        self.var_rotation.set("0")
        self._apply_stadium_params(recenter=False)
        self.map_editor.focus_route()

    def _sync_route_labels(self):
        try:
            length = self.route.length_m()
        except Exception:
            length = 0.0
        self._route_length = length

    def _sync_controls_from_route(self):
        kind = self.route.kind
        self.kind_seg.set_value(kind)
        self.mode_seg.set_value(self.map_editor.mode if kind == "free" else "nodes")
        if hasattr(self, "rot_frame"):
            if kind == "stadium":
                if self.mode_frame.winfo_manager():
                    self.mode_frame.pack_forget()
                if not self.rot_frame.winfo_manager():
                    self.rot_frame.pack(side="left")
                angle_txt = "%d°" % round(float(self.route.rotation_deg))
                if angle_txt == "-0°":
                    angle_txt = "0°"
                self.lbl_rot_tool.configure(text=angle_txt)
            else:
                if self.rot_frame.winfo_manager():
                    self.rot_frame.pack_forget()
                if not self.mode_frame.winfo_manager():
                    self.mode_frame.pack(side="left")
        state = "normal" if kind == "stadium" and self.run_state in ("idle", "done") else "disabled"
        for f in (getattr(self, "field_perimeter", None), getattr(self, "field_radius", None),
                  getattr(self, "field_rotation", None)):
            if f is not None:
                f.set_enabled(state == "normal")
        if hasattr(self, "btn_apply_stadium"):
            self.btn_apply_stadium.set_enabled(state == "normal")
            self.btn_center_stadium.set_enabled(state == "normal")
            self.btn_reset_stadium.set_enabled(state == "normal")
        if hasattr(self, "btn_rotate_left"):
            self.btn_rotate_left.set_enabled(state == "normal")
            self.btn_rotate_right.set_enabled(state == "normal")
        if hasattr(self, "lbl_geo_len"):
            self.lbl_geo_len.configure(text="%.1f m" % (getattr(self, "_route_length", 0.0) or 0.0))
        if hasattr(self, "lbl_geo_hint"):
            if kind == "free":
                self.lbl_geo_hint.configure(
                    text="自由路线：拖动白色节点，单击线上空白加点，右键节点删除；手绘模式按住左键画一圈。")
            else:
                self.lbl_geo_hint.configure(
            text="标准操场：拖橙色圆心移动；拖蓝色旋转柄、右键按住跑道拖动，或点下方顺/逆时针按钮旋转；也可输入精确角度后点「应用参数」。")

    def _update_plan_preview(self):
        if not hasattr(self, "lbl_pace_hint"):
            return
        try:
            pace = float(self.var_pace.get())
            target = float(self.var_target.get())
        except Exception:
            self.lbl_pace_hint.configure(text="请输入有效的配速与目标里程")
            return
        if 3.0 <= pace <= 15.0:
            self.lbl_pace_hint.configure(text="配速 %s /km  ≈  %.1f km/h  ·  步频由配速自动估算" %
                                         (fmt_pace(pace), 60.0 / pace))
        else:
            self.lbl_pace_hint.configure(text="配速建议范围 4.0–10.0 分钟/公里")
        length = getattr(self, "_route_length", 0.0) or self.route.length_m()
        if length > 0 and target > 0 and pace > 0:
            self.lbl_progress_left.configure(text="0.00 / %.2f km · 跑道 %.1f m（约 %.1f 圈）" %
                                               (target, length, target * 1000.0 / length))
        for val, b in getattr(self, "target_chips", {}).items():
            try:
                active = abs(float(self.var_target.get()) - val) < 0.001
            except Exception:
                active = False
            if active:
                b.set_style("custom", (T.ACCENT_SOFT, T.ACCENT, "#124B3B", T.ACCENT))
            else:
                b.set_style("chip")

    def _apply_route_to_ui(self):
        self.var_perimeter.set(("%.1f" % self.route.perimeter_m).rstrip("0").rstrip("."))
        self.var_radius.set(("%.1f" % self.route.radius_m).rstrip("0").rstrip("."))
        self.var_rotation.set(("%.1f" % self.route.rotation_deg).rstrip("0").rstrip("."))
        self._sync_route_labels()
        self._sync_controls_from_route()

    def _set_field_value(self, var_name, value):
        if hasattr(self, var_name):
            getattr(self, var_name).set(str(value))

    def _search_location(self):
        if getattr(self, "_search_placeholder_on", False):
            return
        text = self.search_var.get().strip()
        if not text:
            return
        raw = text.replace("，", ",").replace("：", ":")
        prefix = "wgs"
        body = raw
        low = raw.lower()
        for p in ("gcj:", "wgs:", "gcj02:", "wgs84:"):
            if low.startswith(p):
                prefix = "gcj" if p.startswith("gcj") else "wgs"
                body = raw[len(p):].strip()
                break
        parts = [x for x in body.replace(" ", ",").split(",") if x.strip()]
        if len(parts) == 2:
            try:
                a, b = float(parts[0]), float(parts[1])
                lat = lon = None
                # Spec is 纬度,经度. Also tolerate lon,lat when the first
                # ordering is outside valid latitude bounds.
                for la, lo in ((a, b), (b, a)):
                    if -90 <= la <= 90 and -180 <= lo <= 180:
                        lat, lon = la, lo
                        break
                if lat is None:
                    raise ValueError
                if prefix == "gcj":
                    wlon, wlat = gcj02_to_wgs84(lon, lat)
                    lat, lon = wlat, wlon
                self.map_editor.move_view(lat, lon, zoom=None)
                self._save_settings()
                self._run_notice("地图已定位到 %.6f, %.6f（WGS-84）。标准跑道可点「以视野中心定位」。" % (lat, lon), T.ACCENT)
                return
            except Exception:
                pass
        self._run_notice("正在搜索地点「%s」…" % text, T.BLUE)

        def work():
            try:
                url = "https://nominatim.openstreetmap.org/search?format=json&limit=1&accept-language=zh-CN&q=" + \
                      urllib.parse.quote(text)
                req = urllib.request.Request(url, headers={"User-Agent": "LePaoStudio/1.0 (local desktop route editor)"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                if not data:
                    self.msgq.put(("search", {"ok": False, "text": text}))
                    return
                item = data[0]
                self.msgq.put(("search", {"ok": True, "lat": float(item["lat"]), "lon": float(item["lon"]),
                                           "name": item.get("display_name", text), "query": text}))
            except Exception as exc:
                self.msgq.put(("search", {"ok": False, "text": text, "error": str(exc)}))
        threading.Thread(target=work, daemon=True, name="place-search").start()

    # ==================================================================
    #  login page
    # ==================================================================
    def _build_login_page(self):
        page = self.page_login
        page.configure(bg=T.BG)
        page.grid_columnconfigure(0, weight=0, minsize=472)
        page.grid_columnconfigure(1, weight=1)
        page.grid_rowconfigure(0, weight=1)

        # Left: live mirror
        left = tk.Frame(page, bg=T.BG)
        left.grid(row=0, column=0, sticky="nsew", padx=(22, 0), pady=(18, 18))
        left.grid_rowconfigure(0, weight=1)
        left.grid_columnconfigure(0, weight=1)
        mirror_card = Card(left)
        mirror_card.grid(row=0, column=0, sticky="nsew")
        mirror_card.grid_rowconfigure(1, weight=1)
        mirror_card.grid_columnconfigure(0, weight=1)
        mh = tk.Frame(mirror_card, bg=mirror_card.body_bg)
        mh.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 10))
        tk.Label(mh, text="模拟器实时画面", bg=mirror_card.body_bg, fg=T.TEXT,
                 font=T.font(12, "bold")).pack(side="left")
        badge(mh, "LIVE · ADB", fg=T.ACCENT, bg=T.ACCENT_SOFT, font=(T.FONT_NUM, 8)).pack(side="right")
        self.mirror_frame = tk.Frame(mirror_card, bg="#050B12", highlightbackground=T.BORDER, highlightthickness=1)
        self.mirror_frame.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 4))
        self.mirror_frame.grid_rowconfigure(0, weight=1)
        self.mirror_frame.grid_columnconfigure(0, weight=1)
        self.mirror_label = tk.Label(self.mirror_frame, text="连接模拟器后\n这里会显示实时画面",
                                     bg="#050B12", fg=T.DIM, font=T.font(10), justify="center")
        self.mirror_label.grid(row=0, column=0, sticky="nsew")
        self.mirror_caption = tk.Label(mirror_card, text="画面仅在本机显示 · 自动刷新",
                                       bg=mirror_card.body_bg, fg=T.DIM, font=T.font(8))
        self.mirror_caption.grid(row=2, column=0, pady=(4, 8))

        mbtns = tk.Frame(mirror_card, bg=mirror_card.body_bg)
        mbtns.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 12))
        self.btn_wx_scan = RoundedButton(mbtns, text="打开微信扫码登录", width=164, height=42, style="primary",
                                          radius=10, font=T.font(10, "bold"),
                                          command=lambda: self._start_login_async("wechat"), bg=mirror_card.body_bg)
        self.btn_wx_scan.pack(side="left", padx=(0, 6))
        self.btn_qq_login = RoundedButton(mbtns, text="QQ 登录", width=84, height=42, style="secondary",
                                           radius=10, font=T.font(9, "bold"),
                                           command=lambda: self._start_login_async("qq"), bg=mirror_card.body_bg)
        self.btn_qq_login.pack(side="left", padx=(0, 6))
        RoundedButton(mbtns, text="打开乐跑页", width=98, height=42, style="ghost", radius=10,
                      font=T.font(9), command=self._open_lepao_login_async, bg=mirror_card.body_bg).pack(side="left")

        # Right: health + instructions
        right = ScrollFrame(page, bg=T.BG)
        right.grid(row=0, column=1, sticky="nsew", padx=(16, 18), pady=(18, 18))
        inner = right.inner
        inner.configure(padx=2, pady=2)
        hr = tk.Frame(inner, bg=T.BG)
        hr.pack(fill="x", padx=4, pady=(2, 10))
        tk.Label(hr, text="账号授权", bg=T.BG, fg=T.TEXT, font=T.font(17, "bold")).pack(anchor="w")
        tk.Label(hr, text="登录与授权由你本人在官方 App 中完成，本工具只负责把模拟器带到正确页面并实时显示。",
                 bg=T.BG, fg=T.MUTED, font=T.font(9)).pack(anchor="w", pady=(3, 0))
        self.login_banner = tk.Label(inner, text="正在检测环境…",
                                     bg=T.SURFACE_2, fg=T.TEXT_SOFT, font=T.font(9, "bold"),
                                     anchor="w", justify="left", wraplength=590, padx=14, pady=10,
                                     highlightbackground=T.BORDER_SOFT, highlightthickness=1)
        self.login_banner.pack(fill="x", padx=(4, 8), pady=(0, 12))

        # Environment card
        env = Card(inner)
        env.pack(fill="x", padx=(4, 8), pady=(0, 12))
        eb = tk.Frame(env, bg=env.body_bg)
        eb.pack(fill="x", padx=16, pady=14)
        tr = tk.Frame(eb, bg=env.body_bg)
        tr.pack(fill="x")
        tk.Label(tr, text="当前环境", bg=env.body_bg, fg=T.TEXT, font=T.font(12, "bold")).pack(side="left")
        badge(tr, "ANDROID 12 RECOMMENDED", fg=T.BLUE, bg=T.BLUE_SOFT, font=(T.FONT_NUM, 8)).pack(side="right")
        grid = tk.Frame(eb, bg=env.body_bg)
        grid.pack(fill="x", pady=(10, 0))
        grid.grid_columnconfigure(0, weight=1, uniform="h")
        grid.grid_columnconfigure(1, weight=1, uniform="h")
        self.health_widgets = {}
        specs = [("connection", "模拟器连接"), ("android", "Android 版本"), ("track", "步道乐跑"),
                 ("gps", "系统定位"), ("wechat", "微信（实例内）"), ("qq", "QQ（实例内）")]
        for i, (key, title) in enumerate(specs):
            cell = tk.Frame(grid, bg=T.SURFACE_2, highlightbackground=T.BORDER_SOFT, highlightthickness=1)
            cell.grid(row=i // 2, column=i % 2, sticky="ew", padx=(0, 6) if i % 2 == 0 else (6, 0), pady=(0, 8))
            dot = tk.Canvas(cell, width=9, height=9, bg=T.SURFACE_2, highlightthickness=0, bd=0)
            dot.pack(side="left", padx=(11, 7), pady=10)
            dot_id = dot.create_oval(1, 1, 8, 8, fill=T.DIM, outline="")
            tk.Label(cell, text=title, bg=T.SURFACE_2, fg=T.MUTED, font=T.font(8)).pack(side="left", pady=8)
            val = tk.Label(cell, text="—", bg=T.SURFACE_2, fg=T.TEXT_SOFT, font=T.font(8, "bold"))
            val.pack(side="right", padx=(6, 11), pady=8)
            self.health_widgets[key] = (dot, dot_id, val, cell)
        ab = tk.Frame(eb, bg=env.body_bg)
        ab.pack(fill="x", pady=(4, 0))
        RoundedButton(ab, text="检测登录状态", width=126, height=34, style="blue", radius=9, font=T.font(9, "bold"),
                      command=self._detect_login_async, bg=env.body_bg).pack(side="left", padx=(0, 6))
        RoundedButton(ab, text="补齐缺失环境", width=126, height=34, style="secondary", radius=9, font=T.font(9),
                      command=self._repair_env_async, bg=env.body_bg).pack(side="left", padx=(0, 6))
        RoundedButton(ab, text="放大画面", width=94, height=34, style="ghost", radius=9, font=T.font(9),
                      command=self._open_mirror_popup, bg=env.body_bg).pack(side="left", padx=(0, 6))
        RoundedButton(ab, text="显示模拟器窗口", width=122, height=34, style="ghost", radius=9, font=T.font(9),
                      command=self._show_emulator, bg=env.body_bg).pack(side="left")

        # Steps card
        steps = Card(inner)
        steps.pack(fill="x", padx=(4, 8), pady=(0, 12))
        sb = tk.Frame(steps, bg=steps.body_bg)
        sb.pack(fill="x", padx=16, pady=14)
        tk.Label(sb, text="首次登录 · 三步完成", bg=steps.body_bg, fg=T.TEXT, font=T.font(12, "bold")).pack(anchor="w")
        self._login_step(sb, "1", "打开微信扫码页",
                         "点击左侧按钮：脚本会直接打开实例内的 Android 微信，并自动进入「作为平板使用」的二维码页。若实例里的微信已经登录，会直接跳到第 3 步。", steps.body_bg)
        self._login_step(sb, "2", "用手机微信扫码并确认",
                         "用已登录你账号的手机微信「扫一扫」右侧画面里的二维码，并在手机上确认登录。工具识别到微信登录成功后，按钮会自动变为「继续授权步道乐跑」。", steps.body_bg)
        self._login_step(sb, "3", "授权乐跑并核对",
                         "点击「继续授权步道乐跑」，在右侧画面中由本人确认授权。回到乐跑后看到底部导航或「开始乐跑」即为登录成功；也可点「检测登录状态」。", steps.body_bg)

        # Notes
        note = Card(inner)
        note.pack(fill="x", padx=(4, 8), pady=(0, 10))
        nb = tk.Frame(note, bg=note.body_bg)
        nb.pack(fill="x", padx=16, pady=14)
        tk.Label(nb, text="说明与兼容性", bg=note.body_bg, fg=T.TEXT, font=T.font(11, "bold")).pack(anchor="w")
        notes = [
            "本工具不提供账号、密码、验证码或代过人脸；所有授权都在官方 App 内由本人完成。",
            "已验证组合：MuMu Android 12 + 官方步道乐跑 4.3.1（versionCode 231）+ Android 微信 8.x。",
            "微信需安装在同一个 Android 12 实例中；电脑端微信不能代替实例内的 Android 微信。",
            "乐跑 4.3.2 / 4.3.3 在实测实例中启动闪退；若你的实例已装新版，请先备份数据再降级到 4.3.1。",
            "QQ 登录入口已保留：实例内装有手机 QQ 时可在登录页选择；当前环境默认使用微信扫码路径。",
        ]
        for line in notes:
            row = tk.Frame(nb, bg=note.body_bg)
            row.pack(fill="x", pady=2)
            tk.Label(row, text="·", bg=note.body_bg, fg=T.ACCENT, font=T.font(10, "bold")).pack(side="left", anchor="n", padx=(0, 6))
            tk.Label(row, text=line, bg=note.body_bg, fg=T.MUTED, font=T.font(8), justify="left",
                     wraplength=555, anchor="w").pack(side="left", fill="x")

    def _login_step(self, parent, num, title, desc, bg):
        row = tk.Frame(parent, bg=bg)
        row.pack(fill="x", pady=(12, 0))
        c = tk.Canvas(row, width=28, height=28, bg=bg, highlightthickness=0, bd=0)
        c.pack(side="left", anchor="n", padx=(0, 10))
        c.create_oval(1, 1, 27, 27, fill=T.ACCENT_SOFT, outline=T.ACCENT, width=1)
        c.create_text(14, 14, text=num, fill=T.ACCENT, font=T.font(10, "bold", numeric=True))
        txt = tk.Frame(row, bg=bg)
        txt.pack(side="left", fill="x", expand=True)
        tk.Label(txt, text=title, bg=bg, fg=T.TEXT, font=T.font(10, "bold"), anchor="w").pack(fill="x")
        tk.Label(txt, text=desc, bg=bg, fg=T.MUTED, font=T.font(8), justify="left", anchor="w",
                 wraplength=520).pack(fill="x", pady=(2, 0))

    # ---------- login handlers ----------
    def _set_login_banner(self, text, tone="neutral"):
        styles = {
            "neutral": (T.SURFACE_2, T.TEXT_SOFT, T.BORDER_SOFT),
            "ok": (T.ACCENT_SOFT, T.ACCENT, "#1A5B49"),
            "warn": (T.AMBER_SOFT, T.AMBER, "#5A4020"),
            "err": (T.RED_SOFT, T.RED, "#5B2833"),
            "blue": (T.BLUE_SOFT, T.BLUE, "#24547F"),
        }
        bg, fg, border = styles.get(tone, styles["neutral"])
        try:
            self.login_banner.configure(text=text, bg=bg, fg=fg, highlightbackground=border)
        except Exception:
            pass

    def _health_color(self, key, value):
        if key == "connection":
            return {"在线": T.ACCENT, "未连接": T.RED, "连接中": T.AMBER}.get(value, T.DIM)
        if key == "android":
            return T.ACCENT if str(value).startswith("12") else (T.AMBER if value not in ("—", "未知") else T.DIM)
        if key == "track":
            return T.ACCENT if str(value).startswith("4.3.1") else (T.RED if value in ("未安装", "—") else T.AMBER)
        if key == "gps":
            return T.ACCENT if value == "已开启" else (T.AMBER if value == "已关闭" else T.DIM)
        if key in ("wechat", "qq"):
            return T.ACCENT if value == "已安装" else T.DIM
        return T.ACCENT

    def _refresh_login_health_widgets(self):
        if not hasattr(self, "health_widgets"):
            return
        h = self.health
        if self.connecting:
            conn = "连接中"
        elif h.get("connected"):
            conn = "在线"
        else:
            conn = "未连接"
        android = ("%s · 实例 #%s" % (h.get("android"), h.get("vm_index"))) if h.get("connected") and h.get("android") else "—"
        track = h.get("app_version") if h.get("connected") and h.get("app_version") else ("未安装" if h.get("connected") else "—")
        if h.get("account_logged_in") and track not in ("—", "未安装"):
            track = "%s · 已登录" % track
        gps = ("已开启" if h.get("gps") else "已关闭") if h.get("connected") else "—"
        wx = ("已安装" if h.get("wechat") else "未安装") if h.get("connected") else "—"
        qq = ("已安装" if h.get("qq") else "未安装") if h.get("connected") else "—"
        values = {"connection": conn, "android": android, "track": track, "gps": gps, "wechat": wx, "qq": qq}
        for key, value in values.items():
            dot, dot_id, label, cell = self.health_widgets[key]
            color = self._health_color(key, value)
            label.configure(text=value, fg=color if key != "connection" else T.TEXT)
            dot.itemconfigure(dot_id, fill=color)
        if hasattr(self, "btn_qq_login"):
            self.btn_qq_login.set_enabled(bool(h.get("qq")) and not self._login_busy)
        if hasattr(self, "btn_wx_scan"):
            can = bool(h.get("connected")) and bool(h.get("wechat")) and not self._login_busy
            self.btn_wx_scan.set_enabled(can)
            if not self._login_busy:
                self.btn_wx_scan.set_text({
                    "start": "打开微信扫码登录",
                    "await_scan": "刷新微信扫码二维码",
                    "oauth_ready": "继续授权步道乐跑",
                    "oauth_wait": "重新发起乐跑授权",
                }.get(self.login_phase, "打开微信扫码登录"))
        if hasattr(self, "top_status_dot_id"):
            color = T.AMBER if self.connecting else (T.ACCENT if h.get("connected") else T.RED)
            self.top_status_dot.itemconfigure(self.top_status_dot_id, fill=color)
            if self.connecting:
                text = "正在连接模拟器…"
            elif h.get("connected"):
                text = "实例 #%s · Android %s · 乐跑 %s" % (h.get("vm_index"), h.get("android"), h.get("app_version") or "未安装")
            else:
                text = "模拟器未连接"
            self.top_status_label.configure(text=text)

    def _kick_mirror(self):
        if self.mirror_busy or not self.device.client or self._closing:
            return
        self.mirror_busy = True

        def work():
            try:
                data = self.device.screencap_png()
                self.msgq.put(("mirror", {"ok": True, "data": data}))
            except Exception as exc:
                self.msgq.put(("mirror", {"ok": False, "error": str(exc)}))
            finally:
                self.mirror_busy = False
        threading.Thread(target=work, daemon=True, name="mirror-capture").start()

    def _mirror_tick(self):
        if self._closing:
            return
        if self.device.client and (self.current_page == "login" or self.mirror_popup is not None):
            self._kick_mirror()
        if (self.device.client and self.current_page == "login" and self.login_phase == "await_scan"
                and not self._login_busy and not self._scan_poll_busy
                and time.monotonic() - self._last_scan_poll > 2.0):
            self._last_scan_poll = time.monotonic()
            self._scan_poll_busy = True

            def poll():
                try:
                    top = self.device.top_activity()
                    if self.device.wechat_logged_in_top(top):
                        self.msgq.put(("scan_state", {"logged_in": True, "top": top}))
                except Exception:
                    pass
                finally:
                    self._scan_poll_busy = False
            threading.Thread(target=poll, daemon=True, name="scan-state-poll").start()
        try:
            self.root.after(1050, self._mirror_tick)
        except Exception:
            pass

    def _apply_mirror_image(self, data):
        self._mirror_last_bytes = data
        try:
            img = Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:
            return
        self.mirror_pil = img
        self.mirror_last_ok = time.time()
        self.mirror_fail_count = 0
        qr_crop = None
        if self.login_phase == "await_scan" and self.current_page == "login" and img.width >= 500:
            # WeChat's tablet QR login page: zoom the QR + caption so the phone
            # camera can scan it comfortably from the desktop screen.
            qr_crop = img.crop((int(img.width * 0.23), int(img.height * 0.115),
                                int(img.width * 0.77), int(img.height * 0.415)))
        display = qr_crop or img
        # Fit into the left card (keeps 9:16 aspect ratio).
        max_w, max_h = 406, 704
        scale = min(max_w / display.width, max_h / display.height)
        if qr_crop is not None:
            scale = max_w / display.width
        size = (max(80, int(display.width * scale)), max(100, int(display.height * scale)))
        small = display.resize(size, Image.LANCZOS)
        self.mirror_photo = ImageTk.PhotoImage(small)
        try:
            self.mirror_label.configure(image=self.mirror_photo, text="")
        except Exception:
            pass
        if qr_crop is not None:
            try:
                self.mirror_caption.configure(text="已放大二维码区域 · 扫码确认后自动恢复完整画面", fg=T.ACCENT)
            except Exception:
                pass
        if self.mirror_popup is not None and self.mirror_popup_label is not None:
            try:
                popup_src = qr_crop if qr_crop is not None else img
                pscale = min(552 / popup_src.width, 972 / popup_src.height)
                if qr_crop is not None:
                    pscale = 552 / popup_src.width
                ps = popup_src.resize((int(popup_src.width * pscale), int(popup_src.height * pscale)), Image.LANCZOS)
                self._popup_photo = ImageTk.PhotoImage(ps)
                self.mirror_popup_label.configure(image=self._popup_photo, text="")
            except Exception:
                pass

    def _bring_to_front(self):
        """Return focus to Studio after MuMu/WeChat launched their own windows."""
        try:
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(90, lambda: self.root.attributes("-topmost", False))
            frame = int(self.root.wm_frame(), 16)
            ctypes.windll.user32.ShowWindow(frame, 9)
            ctypes.windll.user32.SetForegroundWindow(frame)
        except Exception:
            pass

    def _open_mirror_popup(self):
        if self.mirror_popup is not None:
            try:
                self.mirror_popup.lift()
            except Exception:
                pass
            return
        if not self.device.client:
            self._set_login_banner("模拟器尚未连接，无法放大画面。", "warn")
            return
        top = tk.Toplevel(self.root)
        top.title("模拟器实时画面 · 放大预览")
        top.configure(bg=T.BG_DEEP)
        top.transient(self.root)
        try:
            top.geometry("600x1030")
        except Exception:
            pass
        self.mirror_popup = top
        self.mirror_popup_label = tk.Label(top, bg="#050B12", fg=T.MUTED, text="正在获取画面…", font=T.font(10))
        self.mirror_popup_label.pack(fill="both", expand=True, padx=12, pady=12)
        tk.Label(top, text="用手机微信扫一扫二维码 · 关闭本窗口返回", bg=T.BG_DEEP, fg=T.MUTED, font=T.font(8)).pack(pady=(0, 8))
        if self.mirror_pil is not None:
            self._apply_mirror_image(self._mirror_last_bytes)

        def on_close():
            self.mirror_popup = None
            self.mirror_popup_label = None
            try:
                top.destroy()
            except Exception:
                pass
        top.protocol("WM_DELETE_WINDOW", on_close)
        self._kick_mirror()

    def _set_login_busy(self, busy):
        self._login_busy = busy
        self._refresh_login_health_widgets()
        if hasattr(self, "btn_wx_scan"):
            if busy:
                self.btn_wx_scan.set_text("正在切换页面…")
            else:
                self._refresh_login_health_widgets()

    def _start_login_async(self, provider="wechat"):
        if SAFETY_STOPPED:
            self._set_login_banner(STOPPED_MESSAGE.replace("\n", " "), "err")
            return
        if self._login_busy:
            return
        if not self.device.client:
            self._set_login_banner("模拟器尚未连接，请稍候或点右上角「刷新环境」。", "warn")
            return
        if provider == "wechat" and not self.health.get("wechat"):
            self._set_login_banner("实例内尚未安装微信。请先点「补齐缺失环境」，装好后再扫码登录。", "warn")
            return
        if provider == "qq" and not self.health.get("qq"):
            self._set_login_banner("实例内尚未安装手机 QQ。推荐使用微信登录，或安装 QQ 后重试。", "warn")
            return
        self._set_login_busy(True)
        if provider == "wechat":
            if self.login_phase in ("oauth_ready", "oauth_wait"):
                self._set_login_banner("正在打开乐跑并发起微信授权，请稍候…", "blue")
            else:
                self._set_login_banner("正在打开 Android 微信并进入扫码登录页，请稍候…", "blue")
        else:
            self._set_login_banner("正在把模拟器切换到 QQ 登录页，请稍候…", "blue")
        phase_at_click = self.login_phase

        def work():
            try:
                if provider == "wechat":
                    if phase_at_click in ("oauth_ready", "oauth_wait"):
                        result = self.device.oauth_wechat_lepao(log=self._device_log)
                        p = "wechat_oauth"
                    else:
                        result = self.device.wechat_open_qr(log=self._device_log)
                        p = "wechat_qr"
                else:
                    result = self.device.prepare_qq_login(log=self._device_log)
                    p = provider
                self.msgq.put(("login_result", {"provider": p, "result": result}))
            except Exception as exc:
                p = ("wechat_oauth" if phase_at_click in ("oauth_ready", "oauth_wait") else "wechat_qr") if provider == "wechat" else provider
                self.msgq.put(("login_result", {"provider": p, "error": str(exc)}))
        threading.Thread(target=work, daemon=True, name="login-prepare").start()

    def _open_lepao_login_async(self):
        if not self.device.client:
            self._set_login_banner("模拟器尚未连接。", "warn")
            return
        self._set_login_banner("正在打开步道乐跑…", "blue")

        def work():
            try:
                state = self.device.bring_lepao(log=self._device_log)
                self.msgq.put(("login_result", {"provider": "open_app", "result": state}))
            except Exception as exc:
                self.msgq.put(("login_result", {"provider": "open_app", "error": str(exc)}))
        threading.Thread(target=work, daemon=True, name="open-lepao").start()

    def _detect_login_async(self):
        if not self.device.client:
            self._set_login_banner("模拟器尚未连接。", "warn")
            return
        self._set_login_banner("正在检测登录状态…", "blue")

        def work():
            try:
                top = self.device.top_activity()
                if "LoginAsExDeviceUI" in top or "LoginSelectUI" in top or "MobileInputUI" in top or "WelcomeActivity" in top or "SimpleLoginUI" in top:
                    res = ("pending", "还在微信登录流程：请用手机扫码并在手机上确认，按右侧画面提示操作。")
                elif self.device.wechat_logged_in_top(top):
                    self.msgq.put(("login_phase", "oauth_ready"))
                    res = ("ok", "实例内的微信已登录。请点击左侧「继续授权步道乐跑」，并在右侧画面中由本人确认授权。")
                elif "com.tencent.mm" in top:
                    res = ("pending", "当前在微信内：请完成扫码与授权，然后回到乐跑。")
                elif "LoginHomeActivity" in top:
                    res = ("pending", "还在乐跑登录页：请先完成微信授权，再点「微信登录」并确认。")
                elif "MapRunActivity" in top:
                    res = ("ok", "乐跑正在跑步记录页。若要重新登录，请先结束当前记录。")
                elif "MainActivity" in top:
                    nodes = self.device.ui_nodes()
                    texts = [n["text"] for n in nodes if n["text"]]
                    if any("点击登录" in t for t in texts):
                        res = ("pending", "已到乐跑主界面，但仍是未登录状态：请点「打开乐跑页」后按画面引导完成登录。")
                    else:
                        res = ("logged_in", "检测到乐跑主界面，看起来已登录。现在可以去「轨迹工坊」开始模拟。")
                else:
                    res = ("pending", "当前不在乐跑页面（%s）。点「打开乐跑页」切回乐跑。" % (top.split("/")[-1] or "其他页面"))
                self.msgq.put(("detect_result", res))
            except Exception as exc:
                self.msgq.put(("detect_result", ("error", "检测失败：%s" % exc)))
        threading.Thread(target=work, daemon=True, name="detect-login").start()

    def _repair_env_async(self):
        if not self.device.client:
            self._set_login_banner("模拟器尚未连接，无法补齐环境。", "warn")
            return
        app_ver = self.health.get("app_version")
        need_reinstall_lp = bool(app_ver and app_ver != "4.3.1")
        if need_reinstall_lp:
            ok = messagebox.askyesno(
                "修复步道乐跑版本",
                "当前实例内步道乐跑版本为 %s，已验证兼容的是官方 4.3.1。\n\n"
                "是否卸载当前版本并安装官方 4.3.1？这会清除该实例内步道乐跑的本地数据；"
                "如已有重要记录，请先备份。" % app_ver,
                parent=self.root,
            )
            if not ok:
                return
        self._set_login_banner("正在检查并补齐环境组件，请稍候…", "blue")
        self._set_login_busy(True)

        def work():
            try:
                messages = []
                lp_apk = DOWNLOADS_DIR / "com.lptiyu.tanke_4.3.1.apk"
                wx_apk = DOWNLOADS_DIR / "wechat_android_8.0.81_arm64.apk"
                if not self.device.package_installed(PACKAGE) or need_reinstall_lp:
                    if not lp_apk.is_file():
                        raise RuntimeError("缺少 4.3.1 安装包：%s" % lp_apk)
                    if self.device.package_installed(PACKAGE):
                        self.device.log("卸载不兼容的步道乐跑版本…")
                        self.device.adb("uninstall", PACKAGE, timeout=60)
                    self.device.install_apk(lp_apk)
                    messages.append("步道乐跑 4.3.1 已安装")
                if not self.device.package_installed(WECHAT) and wx_apk.is_file():
                    self.device.install_apk(wx_apk)
                    messages.append("微信已安装")
                self.device.ensure_lepao_permissions()
                self.msgq.put(("repair_done", {"ok": True, "message": "；".join(messages) or "环境组件齐全，无需安装"}))
            except Exception as exc:
                self.msgq.put(("repair_done", {"ok": False, "message": str(exc)}))
        threading.Thread(target=work, daemon=True, name="repair-env").start()

    # ==================================================================
    #  history page
    # ==================================================================
    def _build_history_page(self):
        page = self.page_history
        page.configure(bg=T.BG)
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        head = tk.Frame(page, bg=T.BG)
        head.grid(row=0, column=0, sticky="ew", padx=22, pady=(18, 10))
        hl = tk.Frame(head, bg=T.BG)
        hl.pack(side="left")
        tk.Label(hl, text="每一次模拟，都有据可查", bg=T.BG, fg=T.TEXT, font=T.font(17, "bold")).pack(anchor="w")
        tk.Label(hl, text="记录每次模拟的距离、用时、配速与步数，并管理常用跑道；数据仅保存在本机 data 目录。",
                 bg=T.BG, fg=T.MUTED, font=T.font(9)).pack(anchor="w", pady=(3, 0))
        RoundedButton(head, text="打开数据目录", width=112, height=36, style="secondary", font=T.font(9),
                      command=lambda: os.startfile(str(DATA_DIR))).pack(side="right", padx=(6, 0))
        RoundedButton(head, text="刷新", width=72, height=36, style="ghost", font=T.font(9),
                      command=self._refresh_history_page).pack(side="right")

        summary = tk.Frame(page, bg=T.BG)
        summary.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 14))
        for i in range(4):
            summary.grid_columnconfigure(i, weight=1, uniform="sum")
        self.hist_tiles = {}
        for i, (key, title, accent) in enumerate((
            ("total_km", "累计模拟里程", T.ACCENT), ("finished", "完成次数", T.BLUE),
            ("steps", "累计步数脉冲", T.PURPLE), ("recent_pace", "最近平均配速", T.AMBER),
        )):
            tile = StatTile(summary, title, "0", "", accent=accent, bg=T.SURFACE)
            tile.grid(row=0, column=i, sticky="ew", padx=(0, 8) if i < 3 else (0, 0))
            self.hist_tiles[key] = tile

        body = tk.Frame(page, bg=T.BG)
        body.grid(row=2, column=0, sticky="nsew", padx=22, pady=(0, 18))
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=0, minsize=356)

        # Records card
        rec = Card(body)
        rec.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        rec.grid_rowconfigure(1, weight=1)
        rec.grid_columnconfigure(0, weight=1)
        rh = tk.Frame(rec, bg=rec.body_bg)
        rh.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 10))
        tk.Label(rh, text="模拟记录", bg=rec.body_bg, fg=T.TEXT, font=T.font(12, "bold")).pack(side="left")
        self.lbl_hist_count = tk.Label(rh, text="0 条记录", bg=rec.body_bg, fg=T.MUTED, font=T.font(9))
        self.lbl_hist_count.pack(side="right")
        self.hist_scroll = ScrollFrame(rec, bg=rec.body_bg)
        self.hist_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.history_list = self.hist_scroll.inner
        self.history_list.configure(padx=2, pady=2)

        # Route library card
        routes = Card(body)
        routes.grid(row=0, column=1, sticky="nsew")
        routes.grid_rowconfigure(1, weight=1)
        routes.grid_columnconfigure(0, weight=1)
        rth = tk.Frame(routes, bg=routes.body_bg)
        rth.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 8))
        tk.Label(rth, text="路线库", bg=routes.body_bg, fg=T.TEXT, font=T.font(12, "bold")).pack(side="left")
        RoundedButton(rth, text="保存当前路线", width=108, height=30, style="primary", radius=8,
                      font=T.font(8, "bold"), command=self._save_current_route_preset, bg=routes.body_bg).pack(side="right")
        tk.Label(routes, text="在轨迹工坊画好后保存到路线库，随时一键切换。", bg=routes.body_bg, fg=T.MUTED,
                 font=T.font(8), anchor="w").grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 6))
        routes.grid_rowconfigure(1, weight=0)
        routes.grid_rowconfigure(2, weight=1)
        self.route_scroll = ScrollFrame(routes, bg=routes.body_bg)
        self.route_scroll.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.preset_list = self.route_scroll.inner
        self.preset_list.configure(padx=2, pady=2)

    def _history_status(self, reason):
        return {
            "finished": ("已完成", T.ACCENT, T.ACCENT_SOFT),
            "stopped": ("手动停止", T.AMBER, T.AMBER_SOFT),
            "app_ended": ("App 已结束", T.BLUE, T.BLUE_SOFT),
            "app_left": ("离开页面", T.AMBER, T.AMBER_SOFT),
            "error": ("异常", T.RED, T.RED_SOFT),
        }.get(reason, (reason or "已结束", T.MUTED, T.SURFACE_2))

    def _save_history(self):
        self.history = self.history[-120:]
        try:
            write_json(HISTORY_FILE, self.history)
        except Exception:
            pass

    def _refresh_history_page(self):
        if not hasattr(self, "history_list"):
            return
        for w in self.history_list.winfo_children():
            w.destroy()
        for w in self.preset_list.winfo_children():
            w.destroy()
        records = list(reversed(self.history))
        total_km = sum(float(r.get("distance_m", 0)) for r in self.history) / 1000.0
        finished = sum(1 for r in self.history if r.get("reason") == "finished")
        total_steps = sum(int(r.get("steps", 0)) for r in self.history)
        recent = next((r for r in records if r.get("pace_min_km")), None)
        self.hist_tiles["total_km"].set("%.2f" % total_km, "km")
        self.hist_tiles["finished"].set(str(finished), "次")
        self.hist_tiles["steps"].set("%d" % total_steps, "步")
        self.hist_tiles["recent_pace"].set(fmt_pace(recent.get("pace_min_km")) if recent else "--'--\"", "/km")
        self.lbl_hist_count.configure(text="%d 条记录" % len(self.history))
        bg = self.history_list.cget("bg")
        if not records:
            empty = tk.Frame(self.history_list, bg=bg)
            empty.pack(fill="both", expand=True, pady=60)
            c = tk.Canvas(empty, width=80, height=80, bg=bg, highlightthickness=0)
            c.pack()
            c.create_oval(10, 16, 70, 64, outline=T.BORDER, width=4)
            c.create_oval(26, 26, 54, 54, outline=T.SURFACE_3, width=2)
            c.create_oval(53, 53, 66, 66, fill=T.ACCENT, outline="")
            tk.Label(empty, text="还没有模拟记录", bg=bg, fg=T.TEXT_SOFT, font=T.font(11, "bold")).pack(pady=(12, 4))
            tk.Label(empty, text="在轨迹工坊完成一次模拟后，成绩会自动保存在这里。", bg=bg, fg=T.MUTED,
                     font=T.font(9)).pack()
            return
        # Header row
        hdr = tk.Frame(self.history_list, bg=bg)
        hdr.pack(fill="x", padx=8, pady=(2, 6))
        cols = [("时间", 15, 0), ("路线", 18, 1), ("里程", 9, 0), ("用时", 8, 0), ("配速", 8, 0), ("脉冲", 7, 0), ("状态", 9, 0)]
        for text, width, weight in cols:
            tk.Label(hdr, text=text, bg=bg, fg=T.DIM, font=T.font(8), width=width, anchor="w" if weight else "e").pack(
                side="left", fill="x", expand=bool(weight))
        for rec in records:
            row = tk.Frame(self.history_list, bg=T.SURFACE_2, highlightbackground=T.BORDER_SOFT, highlightthickness=1)
            row.pack(fill="x", padx=4, pady=(0, 7))
            inner = tk.Frame(row, bg=T.SURFACE_2)
            inner.pack(fill="x", padx=8, pady=8)
            t = rec.get("time") or rec.get("finished_at") or 0
            try:
                ts = datetime.fromtimestamp(float(t)).strftime("%m-%d %H:%M")
            except Exception:
                ts = "--"
            tk.Label(inner, text=ts, bg=T.SURFACE_2, fg=T.TEXT_SOFT, font=T.font(8), width=12, anchor="w").pack(side="left")
            tk.Label(inner, text=str(rec.get("route", "未命名路线"))[:20], bg=T.SURFACE_2, fg=T.TEXT,
                     font=T.font(9, "bold"), anchor="w").pack(side="left", fill="x", expand=True)
            tk.Label(inner, text="%.2f" % (float(rec.get("distance_m", 0)) / 1000.0), bg=T.SURFACE_2, fg=T.ACCENT,
                     font=T.font(9, "bold", numeric=True), width=6, anchor="e").pack(side="left", padx=(4, 0))
            tk.Label(inner, text=fmt_duration(rec.get("duration_s", 0)), bg=T.SURFACE_2, fg=T.TEXT_SOFT,
                     font=(T.FONT_NUM, 9), width=8, anchor="e").pack(side="left", padx=(4, 0))
            tk.Label(inner, text=fmt_pace(rec.get("pace_min_km")), bg=T.SURFACE_2, fg=T.TEXT_SOFT,
                     font=(T.FONT_NUM, 9), width=8, anchor="e").pack(side="left", padx=(4, 0))
            tk.Label(inner, text=str(int(rec.get("steps", 0))), bg=T.SURFACE_2, fg=T.TEXT_SOFT,
                     font=(T.FONT_NUM, 9), width=7, anchor="e").pack(side="left", padx=(4, 0))
            st, fg, sbg = self._history_status(rec.get("reason"))
            tk.Label(inner, text=st, bg=sbg, fg=fg, font=T.font(8, "bold"), padx=7, pady=2, width=7).pack(side="left", padx=(8, 0))

        # Route presets
        pbg = self.preset_list.cget("bg")
        if not self.presets:
            tk.Label(self.preset_list, text="路线库还是空的。\n在当前路线点击「保存当前路线」即可收藏。", bg=pbg, fg=T.MUTED,
                     font=T.font(9), justify="left").pack(anchor="w", padx=8, pady=18)
            return
        for idx, data in enumerate(self.presets):
            try:
                r = RouteData.from_dict(data)
                length = r.length_m()
            except Exception:
                continue
            card = tk.Frame(self.preset_list, bg=T.SURFACE_2, highlightbackground=T.BORDER_SOFT, highlightthickness=1)
            card.pack(fill="x", padx=4, pady=(0, 8))
            top = tk.Frame(card, bg=T.SURFACE_2)
            top.pack(fill="x", padx=10, pady=(9, 3))
            kind_text = "标准操场" if r.kind == "stadium" else "自由路线"
            tk.Label(top, text=r.name, bg=T.SURFACE_2, fg=T.TEXT, font=T.font(10, "bold")).pack(side="left")
            tk.Label(card, text="%s  ·  周长 %.1f m%s" % (kind_text, length,
                                                       ("  ·  半径 %.1f m" % r.radius_m) if r.kind == "stadium" else ""),
                     bg=T.SURFACE_2, fg=T.MUTED, font=T.font(8), anchor="w").pack(fill="x", padx=10)
            br = tk.Frame(card, bg=T.SURFACE_2)
            br.pack(fill="x", padx=10, pady=(6, 9))
            RoundedButton(br, text="加载到工坊", width=104, height=28, style="blue", radius=7, font=T.font(8, "bold"),
                          command=lambda i=idx: self._load_preset(i), bg=T.SURFACE_2).pack(side="left", padx=(0, 6))
            RoundedButton(br, text="删除", width=58, height=28, style="ghost", radius=7, font=T.font(8),
                          command=lambda i=idx: self._delete_preset(i), bg=T.SURFACE_2).pack(side="left")

    def _save_current_route_preset(self):
        default_name = self.route.name or "我的跑道"
        name = simpledialog.askstring("保存到路线库", "给这条路线起个名字：", initialvalue=default_name, parent=self.root)
        if not name:
            return
        name = name.strip()[:32]
        if not name:
            return
        self.route.name = name
        data = self.route.to_dict()
        data["saved_at"] = time.time()
        existing = [p for p in self.presets if p.get("name") == name]
        if existing:
            self.presets = [p for p in self.presets if p.get("name") != name]
        self.presets.append(data)
        self.presets = self.presets[-40:]
        try:
            write_json(ROUTES_FILE, self.presets)
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.root)
            return
        self._save_settings()
        self._refresh_history_page()
        self._run_notice("路线「%s」已保存到路线库" % name, T.ACCENT)

    def _load_preset(self, idx):
        try:
            route = RouteData.from_dict(self.presets[idx])
        except Exception as exc:
            messagebox.showerror("加载失败", str(exc), parent=self.root)
            return
        self.route = route
        self.map_editor.set_route(route, focus=True)
        self.kind_seg.set_value(route.kind)
        self.mode_seg.set_value("nodes")
        self.map_editor.set_mode("nodes")
        self._apply_route_to_ui()
        self._update_plan_preview()
        self._sync_controls_from_route()
        self._save_settings()
        self._switch_page("studio")
        self._run_notice("已加载路线「%s」，周长 %.1f m" % (route.name, route.length_m()), T.ACCENT)

    def _delete_preset(self, idx):
        if idx < 0 or idx >= len(self.presets):
            return
        name = self.presets[idx].get("name", "未命名路线")
        if not messagebox.askyesno("删除路线", "确定从路线库删除「%s」吗？" % name, parent=self.root):
            return
        self.presets.pop(idx)
        try:
            write_json(ROUTES_FILE, self.presets)
        except Exception:
            pass
        self._refresh_history_page()

    # ==================================================================
    #  run control
    # ==================================================================
    def _set_run_controls(self, state):
        self.run_state = state
        active = state in ("checking", "arming", "running", "paused", "finishing")
        try:
            self.run_controls.pack_forget()
            self.btn_start.pack_forget()
            if active:
                self.run_controls.pack(fill="x")
                self.btn_pause.set_enabled(state in ("running", "paused"))
                self.btn_stop.set_enabled(state not in ("finishing",))
                paused = bool(self.session and self.session.user_paused)
                self.btn_pause.set_text("手动继续" if paused else "手动暂停")
            else:
                self.btn_start.pack(fill="x")
        except Exception:
            pass
        # Lock editing while a run is active.
        editable = not active
        if hasattr(self, "field_target"):
            for f in (self.field_target, self.field_pace, self.field_cadence, self.field_kick):
                f.set_enabled(editable)
            for b in self.target_chips.values():
                b.set_enabled(editable)
            for cb in getattr(self, "_plan_checks", []):
                cb.configure(state="normal" if editable else "disabled")
            self.kind_seg.set_enabled(editable)
            self.mode_seg.set_enabled(editable)
            if hasattr(self, "map_editor"):
                self.map_editor.set_locked(not editable)
            self._sync_controls_from_route()
        # Badge
        if hasattr(self, "run_badge"):
            styles = {
                "idle": ("待命", T.SURFACE_2, T.MUTED),
                "checking": ("准备中", T.AMBER_SOFT, T.AMBER),
                "arming": ("等待起跑", T.AMBER_SOFT, T.AMBER),
                "running": ("运行中", T.ACCENT_SOFT, T.ACCENT),
                "paused": ("已暂停", T.AMBER_SOFT, T.AMBER),
                "finishing": ("收尾中", T.BLUE_SOFT, T.BLUE),
                "done": ("已完成", T.ACCENT_SOFT, T.ACCENT),
            }
            text, bg, fg = styles.get(state, ("待命", T.SURFACE_2, T.MUTED))
            self.run_badge.configure(text=text, bg=bg, fg=fg)

    def _read_plan(self):
        try:
            target = float(self.var_target.get())
            pace = float(self.var_pace.get())
            cadence_raw = float(self.var_cadence.get() or 0)
            kick = float(self.var_kick.get() or 0)
        except Exception:
            self._run_notice("目标里程、配速或高级设置不是有效数字，请检查后重试。", T.RED)
            return None
        if not (0.2 <= target <= 42.2):
            self._run_notice("目标里程应在 0.2–42.2 km 之间。", T.RED)
            return None
        if not (4.0 <= pace <= 10.0):
            self._run_notice("目标配速建议在 4.0–10.0 分钟/公里之间（4'00\"–10'00\"）。", T.RED)
            return None
        if not (0 <= cadence_raw <= 84):
            self._run_notice("步频请填 0（自动）或 45–84 之间的数值，MuMu 步数脉冲上限为 84 步/分。", T.RED)
            return None
        if not (0 <= kick <= 300):
            self._run_notice("定位保底刷新间隔应在 0–300 秒之间。", T.RED)
            return None
        if not (self.settings.get("traffic_events", True) in (True, False)):
            pass
        try:
            route_snapshot = RouteData.from_dict(self.route.to_dict())
            track = route_snapshot.build_track()
        except Exception as exc:
            self._run_notice("当前路线不可用：%s" % exc, T.RED)
            return None
        if track.length < 25:
            self._run_notice("当前路线太短（%.1f m），请绘制更长的闭合路线。" % track.length, T.RED)
            return None
        return RunRequest(
            route=route_snapshot, target_km=target, pace_min_km=pace,
            enable_steps=bool(self.var_steps.get()), hide_window=bool(self.var_hide.get()),
            auto_finish=bool(self.var_auto_finish.get()),
            kick_every_s=kick, cadence=int(round(cadence_raw)) if cadence_raw > 0 else 0,
            gps_noise_m=float(self.settings.get("noise_m", 1.25)),
            lap_line_drift_m=float(self.settings.get("lap_drift_m", 0.9)),
            traffic_events=bool(self.settings.get("traffic_events", True)),
        )

    def _on_start_clicked(self):
        if SAFETY_STOPPED:
            self._run_notice("工具已停用：为避免微信账号继续受风控，真实登录与模拟跑步已关闭。", T.RED)
            return
        if self.run_state in ("checking", "arming", "running", "paused", "finishing"):
            return
        req = self._read_plan()
        if req is None:
            return
        self._save_settings()
        if not self.device.client:
            self._auto_start_request = req
            self._run_notice("模拟器尚未连接，正在连接；成功后会自动开始模拟…", T.BLUE)
            self._connect_device_async(initial=False)
            return
        self._start_session(req)

    def _start_session(self, req: RunRequest):
        if self.device.client is None:
            self._run_notice("模拟器未连接，无法开始。", T.RED)
            return
        log_path = LOGS_DIR / ("run_%s.log" % datetime.now().strftime("%Y%m%d_%H%M%S"))
        self._append_log(self.log_text, "", None)
        self._append_log(self.log_text, "──────── 新会话 %s ────────" % time.strftime("%H:%M:%S"), "accent")
        self.map_editor.clear_trail()
        self.map_editor.set_runner_point(None)
        self.last_telemetry = {}
        self.pb.set(0.0)
        self.tile_dist.set("0.000", "km")
        self.tile_time.set("00:00", "")
        self.tile_pace.set("--'--\"", "/km")
        self.tile_steps.set("0", "步")
        self.lbl_progress_right.configure(text="0%")
        self.lbl_run_footer.configure(text="等待开始 · 定位 0 次 · 失败 0 次")
        self.lbl_progress_left.configure(text="0.00 / %.2f km · 跑道 %.1f m" % (req.target_km, req.route.length_m()))
        self.session = RunSession(
            self.device, req,
            on_event=lambda kind, payload: self.msgq.put(("run_event", (kind, payload))),
            log_file=str(log_path),
        )
        self._set_run_controls("checking")
        self._run_notice("正在检查乐跑页面并准备起点…", T.BLUE)
        self.session.start()

    def _on_pause_clicked(self):
        if not self.session or self.run_state not in ("running", "paused"):
            return
        paused = self.session.toggle_user_pause()
        self.btn_pause.set_text("手动继续" if paused else "手动暂停")
        if paused:
            self._run_notice("已手动暂停模拟。点击「手动继续」恢复；App 内的暂停需要回 App 点继续。", T.AMBER)
            self.run_badge.configure(text="已暂停", bg=T.AMBER_SOFT, fg=T.AMBER)
        else:
            if not self.session._paused_by_app:
                self._run_notice("模拟运行中 · 请保持乐跑在跑步页", T.ACCENT)
                self.run_badge.configure(text="运行中", bg=T.ACCENT_SOFT, fg=T.ACCENT)

    def _on_stop_clicked(self):
        if not self.session:
            return
        self.btn_stop.set_enabled(False)
        self.btn_pause.set_enabled(False)
        self._run_notice("正在停止模拟…", T.AMBER)
        self.session.stop()

    def _handle_run_event(self, kind, payload):
        if kind == "log":
            tag = None
            if any(k in payload for k in ("异常", "失败 #", "出错")):
                tag = "err"
            elif any(k in payload for k in ("暂停", "停止", "警告", "未能", "超时")):
                tag = "warn"
            self._append_log(self.log_text, payload, tag)
            return
        if kind == "state":
            state, text = payload.get("state"), payload.get("text", "")
            self._set_run_controls(state)
            colors = {"checking": T.BLUE, "arming": T.AMBER, "running": T.ACCENT,
                      "paused": T.AMBER, "finishing": T.BLUE, "reached": T.ACCENT}
            self._run_notice(text, colors.get(state, T.TEXT_SOFT))
            return
        if kind == "telemetry":
            self._update_telemetry(payload)
            return
        if kind == "done":
            self._on_run_done(payload.get("outcome"), payload.get("message"))
            return

    def _update_telemetry(self, tm):
        self.last_telemetry = tm
        dist_m = float(tm.get("distance_m", 0.0))
        target_m = max(1.0, float(tm.get("target_m", 1.0)))
        dur = float(tm.get("duration_s", 0.0))
        self.tile_dist.set("%.3f" % (dist_m / 1000.0), "km")
        self.tile_time.set(fmt_duration(dur), "")
        avg = tm.get("pace_min_km") or 0.0
        cur = (1000.0 / (60.0 * tm.get("speed_mps", 0.0))) if tm.get("speed_mps", 0) > 0.25 else 0.0
        self.tile_pace.set(fmt_pace(avg or cur), "/km")
        self.tile_steps.set("%d" % int(tm.get("steps", 0)), "步")
        prog = max(0.0, min(1.0, float(tm.get("progress", 0.0))))
        self.pb.set(prog)
        self.lbl_progress_left.configure(text="%.2f / %.2f km · 第 %d 圈" %
                                         (dist_m / 1000.0, target_m / 1000.0, max(1, int(tm.get("lap", 0)) + 1)))
        self.lbl_progress_right.configure(text="%d%%" % int(round(prog * 100)))
        prefix = "已暂停 · " if tm.get("paused") else ""
        self.lbl_run_footer.configure(text="%s定位 %d 次（失败 %d） · 当前 %.2f m/s" %
                                      (prefix, int(tm.get("points", 0)), int(tm.get("errors", 0)),
                                       float(tm.get("speed_mps", 0.0))))
        if tm.get("lat") is not None:
            self.map_editor.set_runner_point((tm["lat"], tm["lon"]), tm.get("heading", 0.0))

    def _on_run_done(self, outcome: RunOutcome | None, message):
        self.session = None
        if outcome is None:
            self._set_run_controls("idle")
            self._run_notice(message or "模拟已结束。", T.TEXT_SOFT)
            return
        self.last_outcome = outcome
        reason = outcome.reason
        self._set_run_controls("done" if reason == "finished" else "idle")
        if reason == "finished":
            self.run_badge.configure(text="已完成", bg=T.ACCENT_SOFT, fg=T.ACCENT)
            if outcome.auto_finish == "left_run_page":
                msg = "目标完成，已自动退出跑步页。请到乐跑记录中核对本次成绩是否上传成功。"
                tone = T.ACCENT
            elif outcome.auto_finish in ("manual_required", "error"):
                msg = "目标完成，但自动结束未能确认。请回到模拟器长按结束，并核对成绩上传。"
                tone = T.AMBER
            elif outcome.auto_finish == "already_left":
                msg = "目标完成，乐跑已经离开跑步页。请到乐跑记录中核对成绩。"
                tone = T.ACCENT
            else:
                msg = "目标完成！请回到乐跑长按结束，确认上传后在记录页核对新增公里数。"
                tone = T.ACCENT
        elif reason == "stopped":
            trial = "已停止模拟。"
            if outcome.distance_m >= 5:
                trial += " 已保留本次已完成的 %.2f km；如需计入成绩请在 App 中结束并上传。" % (outcome.distance_m / 1000.0)
            msg = trial
            tone = T.AMBER
        elif reason == "app_left":
            msg = "检测到已离开乐跑跑步页，模拟已停止。"
            tone = T.AMBER
        elif reason == "app_ended":
            msg = "乐跑已离开跑步页或结束记录，模拟已停止。请在乐跑记录中核对本次成绩。"
            tone = T.BLUE
        else:
            msg = message or "运行出错，请查看运行日志。"
            tone = T.RED
        if message and reason not in ("error",):
            # Keep the runner's more specific message for early errors.
            if outcome.distance_m < 1.0:
                msg = message
        self._run_notice(msg, tone)
        self._append_log(self.log_text, "会话结束：%s · %.2f km · %s · %d 步" %
                         (reason, outcome.distance_m / 1000.0, fmt_duration(outcome.duration_s), outcome.steps),
                         "accent" if reason == "finished" else "warn")
        self.map_editor.set_runner_point(None)
        self.root.after(120, self._bring_to_front)
        # Persist this session when any meaningful distance was produced.
        if outcome.distance_m >= 5.0:
            rec = {
                "time": outcome.finished_at, "started_at": outcome.started_at,
                "route": outcome.route_name, "distance_m": round(outcome.distance_m, 2),
                "duration_s": round(outcome.duration_s, 2),
                "pace_min_km": round(outcome.pace_min_km, 3), "steps": int(outcome.steps),
                "points": int(outcome.points), "errors": int(outcome.errors),
                "target_km": outcome.target_km, "reason": outcome.reason,
                "auto_finish": outcome.auto_finish,
            }
            self.history.append(rec)
            self._save_history()
            self._refresh_history_page()

    # ==================================================================
    #  device connection / background queue
    # ==================================================================
    def _connect_device_async(self, initial=False):
        if SAFETY_STOPPED:
            self.connecting = False
            self._append_log(self.log_text, "[已停用] 未连接模拟器：" + STOPPED_MESSAGE.replace("\n", " "), "err")
            self._set_login_banner(STOPPED_MESSAGE.replace("\n", " "), "err")
            return
        if self.connecting:
            return
        self.connecting = True
        self._refresh_login_health_widgets()
        self._append_log(self.log_text, "[%s] 正在探测 MuMu 环境并连接 Android 12 实例…" % time.strftime("%H:%M:%S"), "muted")
        prefer = self.settings.get("vm_index")

        def work():
            try:
                self.device.connect(prefer_index=prefer, wait_s=45, auto_launch=True)
                health = self.device.app_health()
                # Read-only account hint for the login center: don't touch or
                # log the nickname/UID, only check whether the account card
                # still says "点击登录" on the main page.
                try:
                    if health.get("connected") and health.get("app_version"):
                        top = self.device.top_activity()
                        if "MainActivity" in top:
                            nodes = self.device.ui_nodes()
                            texts = [n["text"] for n in nodes if n["text"]]
                            health["account_logged_in"] = not any("点击登录" in t for t in texts)
                        elif "MapRunActivity" in top:
                            health["account_logged_in"] = True
                except Exception:
                    pass
                self.msgq.put(("connected", {"health": health, "initial": initial}))
            except Exception as exc:
                self.msgq.put(("connect_failed", {"error": str(exc), "initial": initial}))
        threading.Thread(target=work, daemon=True, name="connect-device").start()

    def _on_connected(self, payload):
        self.connecting = False
        self.health = payload.get("health", {})
        try:
            self.device.client.set_not_topmost()
        except Exception:
            pass
        self._refresh_login_health_widgets()
        h = self.health
        self._append_log(self.log_text, "[%s] 环境就绪：实例 #%s · Android %s · 乐跑 %s · 微信 %s · GPS %s" %
                         (time.strftime("%H:%M:%S"), h.get("vm_index"), h.get("android"),
                          h.get("app_version") or "未安装", "已安装" if h.get("wechat") else "未安装",
                          "已开启" if h.get("gps") else "已关闭"), "accent")
        if h.get("app_version") == "4.3.1" and h.get("wechat") and str(h.get("android", "")).startswith("12"):
            if self.current_page == "login":
                if h.get("account_logged_in"):
                    self._set_login_banner("环境就绪，乐跑 4.3.1 已处于登录状态。可直接到轨迹工坊开始模拟；如需切换账号再重新扫码授权。", "ok")
                else:
                    self._set_login_banner("环境就绪：乐跑 4.3.1 与微信已安装。点击「打开微信扫码登录」开始授权。", "ok")
        elif h.get("android") and not str(h.get("android")).startswith("12"):
            self._set_login_banner("当前实例是 Android %s。为兼容乐跑 4.3.1，建议使用 Android 12 实例。" % h.get("android"), "warn")
        elif h.get("app_version") != "4.3.1":
            self._set_login_banner("实例内步道乐跑版本为 %s（需要官方 4.3.1）。可点击「补齐缺失环境」修复。" % (h.get("app_version") or "未安装"), "warn")
        elif not h.get("wechat"):
            self._set_login_banner("环境已连接，但实例内还没有微信。请点击「补齐缺失环境」安装 Android 微信。", "warn")
        if isinstance(self._auto_start_request, RunRequest):
            req = self._auto_start_request
            self._auto_start_request = None
            self.root.after(150, lambda: self._start_session(req))
        if self.current_page == "login":
            self._kick_mirror()
        if payload.get("initial"):
            self.root.after(80, self._bring_to_front)

    def _on_connect_failed(self, payload):
        self.connecting = False
        self.health = {}
        self._refresh_login_health_widgets()
        err = payload.get("error", "未知错误")
        self._append_log(self.log_text, "[%s] 模拟器连接失败：%s" % (time.strftime("%H:%M:%S"), err), "err")
        self._set_login_banner("模拟器连接失败：%s" % err, "err")
        if isinstance(getattr(self, "_auto_start_request", None), RunRequest):
            self._auto_start_request = None
            self._run_notice("模拟器连接失败，未能开始模拟：%s" % err, T.RED)

    def _drain_queue(self):
        if self._closing:
            return
        try:
            while True:
                kind, payload = self.msgq.get_nowait()
                try:
                    self._process_message(kind, payload)
                except Exception as exc:
                    try:
                        self._append_log(self.log_text, "界面处理异常：%s" % exc, "err")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        try:
            self.root.after(60, self._drain_queue)
        except Exception:
            pass

    def _process_message(self, kind, payload):
        if kind == "log":
            self._append_log(self.log_text, payload)
        elif kind == "connected":
            self._on_connected(payload)
        elif kind == "connect_failed":
            self._on_connect_failed(payload)
        elif kind == "mirror":
            if payload.get("ok"):
                self._apply_mirror_image(payload["data"])
                if self.login_phase != "await_scan":
                    try:
                        self.mirror_caption.configure(text="画面仅在本机显示 · 自动刷新 · %s" % time.strftime("%H:%M:%S"),
                                                      fg=T.DIM)
                    except Exception:
                        pass
            else:
                self.mirror_fail_count += 1
                try:
                    self.mirror_caption.configure(text="画面获取失败：%s" % payload.get("error", "")[:40], fg=T.AMBER)
                except Exception:
                    pass
        elif kind == "login_result":
            self._handle_login_result(payload)
        elif kind == "scan_state":
            if payload.get("logged_in") and self.login_phase == "await_scan":
                self.login_phase = "oauth_ready"
                self._refresh_login_health_widgets()
                self._set_login_banner("微信已登录成功！点击左侧「继续授权步道乐跑」，随后在右侧画面中由本人点确认授权。", "ok")
        elif kind == "login_phase":
            if payload in ("oauth_ready", "oauth_wait", "start", "await_scan"):
                self.login_phase = payload
                self._refresh_login_health_widgets()
        elif kind == "detect_result":
            tone, msg = payload
            self._set_login_banner(msg, {"ok": "ok", "logged_in": "ok", "pending": "warn", "error": "err"}.get(tone, "blue"))
        elif kind == "repair_done":
            self._set_login_busy(False)
            if payload.get("ok"):
                self._set_login_banner(payload.get("message", "环境组件已处理") + "。正在重新检测…", "ok")
                self._connect_device_async(initial=False)
            else:
                self._set_login_banner("补齐环境失败：%s" % payload.get("message"), "err")
        elif kind == "search":
            if payload.get("ok"):
                self.map_editor.move_view(payload["lat"], payload["lon"])
                self._save_settings()
                self._run_notice("已定位到「%s」" % payload.get("name", payload.get("query", ""))[:48], T.ACCENT)
            else:
                self._run_notice("没有找到「%s」。%s" % (payload.get("text", ""), "请尝试更具体的地名或直接输入纬度,经度。" if not payload.get("error") else "地名搜索暂不可用，请直接输入 纬度,经度。"),
                                 T.AMBER)
        elif kind == "run_event":
            self._handle_run_event(payload[0], payload[1])
        elif kind == "settings_saved":
            self.health = self.device.app_health() if self.device.client else {}
            self._refresh_login_health_widgets()
            if self.current_page == "login":
                self._kick_mirror()
            self._append_log(self.log_text, "[%s] 设置已保存" % time.strftime("%H:%M:%S"), "muted")

    def _handle_login_result(self, payload):
        self._set_login_busy(False)
        provider = payload.get("provider")
        if payload.get("error"):
            self._set_login_banner("未能自动进入登录页：%s\n可以看右侧实时画面，直接在模拟器里手动操作。" % payload["error"], "err")
            return
        result = payload.get("result")
        if provider == "wechat_qr":
            if result == "qr_ready":
                self.login_phase = "await_scan"
                self._refresh_login_health_widgets()
                self._set_login_banner("微信二维码已就绪：用手机微信扫一扫右侧实时画面中的二维码，并在手机上确认登录。登录成功后，按钮会变为「继续授权步道乐跑」。", "ok")
                self.mirror_caption.configure(text="扫码页已打开 · 二维码过期时重新点击左侧按钮", fg=T.ACCENT)
            elif result == "wechat_logged_in":
                self.login_phase = "oauth_ready"
                self._refresh_login_health_widgets()
                self._set_login_banner("这个实例里的微信已经登录。请点击左侧「继续授权步道乐跑」，完成乐跑账号授权。", "blue")
            elif result == "cancelled":
                self._set_login_banner("已取消打开登录页。", "warn")
            else:
                self._set_login_banner("微信登录流程已打开，请按右侧画面提示操作；也可以直接点「放大画面」或「显示模拟器窗口」扫码。", "blue")
        elif provider == "wechat_oauth":
            if result == "oauth_opened":
                self.login_phase = "oauth_wait"
                self._refresh_login_health_widgets()
                self._set_login_banner("已发起乐跑授权：请在右侧画面中由本人确认授权「步道乐跑」。授权后会自动回到乐跑，看到「开始乐跑」即完成登录。", "ok")
            elif result in ("already_logged_in", "authorized"):
                self.login_phase = "start"
                self._refresh_login_health_widgets()
                self._set_login_banner("乐跑已经处于登录状态！可以直接去「轨迹工坊」开始模拟。", "ok")
            elif result == "app_page":
                self.login_phase = "oauth_ready"
                self._refresh_login_health_widgets()
                self._set_login_banner("已尝试发起授权，请查看右侧画面并按提示操作。完成后点「检测登录状态」。", "blue")
            else:
                self.login_phase = "oauth_ready"
                self._refresh_login_health_widgets()
                self._set_login_banner("授权流程已打开，请按右侧画面提示操作。", "blue")
        elif provider == "qq":
            if result == "qq_opened":
                self._set_login_banner("已切换到 QQ 登录流程：请在右侧画面中由本人完成 QQ 授权，然后返回乐跑确认登录。", "blue")
            elif result == "already_logged_in":
                self._set_login_banner("乐跑已处于登录状态。", "ok")
            else:
                self._set_login_banner("QQ 登录页面已打开，请按右侧画面提示操作。", "blue")
        elif provider == "open_app":
            if result == "login":
                self._set_login_banner("已打开乐跑登录页：可在右侧画面选择微信/QQ 登录，或点左侧「打开微信扫码登录」让脚本自动完成前半段。", "blue")
            elif result == "main":
                self._set_login_banner("已切回乐跑主界面。若已看到底部导航/开始乐跑，可前往轨迹工坊；若仍显示「点击登录」，请继续完成授权。", "blue")
            elif result == "run":
                self._set_login_banner("乐跑当前在跑步记录页。", "warn")
            else:
                self._set_login_banner("已尝试打开乐跑，请查看右侧实时画面。", "blue")
        self.root.after(60, self._bring_to_front)
        self._kick_mirror()

    # ==================================================================
    #  dialogs / misc
    # ==================================================================
    def _show_emulator(self):
        if not self.device.client or not self.device.vm:
            self._run_notice("模拟器尚未连接。", T.AMBER)
            self._set_login_banner("模拟器尚未连接，无法显示窗口。", "warn")
            return
        try:
            args = ["control", "-v", str(self.device.vm["index"])]
            if str(self.device.vm.get("android", "")).startswith("12"):
                args += ["-ver", "12"]
            args += ["show_window"]
            self.device.manager(*args, timeout=15)
            try:
                self.device.client.unpark_window()
                self.device.client.set_not_topmost()
            except Exception:
                pass
            self._device_log("已显示模拟器窗口。扫码或核对界面时可直接使用 MuMu 窗口。")
        except Exception as exc:
            self._device_log("显示模拟器窗口失败：%s" % exc)

    def _styled_combobox(self, parent, values, width=38):
        style = ttk.Style(parent)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Studio.TCombobox", fieldbackground=T.BG_DEEP, background=T.SURFACE_2,
                        foreground=T.TEXT, arrowcolor=T.ACCENT, bordercolor=T.BORDER,
                        lightcolor=T.BORDER, darkcolor=T.BORDER, selectbackground=T.BG_DEEP,
                        selectforeground=T.TEXT, padding=6)
        parent.option_add("*TCombobox*Listbox.background", T.BG_DEEP)
        parent.option_add("*TCombobox*Listbox.foreground", T.TEXT)
        parent.option_add("*TCombobox*Listbox.selectBackground", T.ACCENT_SOFT)
        parent.option_add("*TCombobox*Listbox.selectForeground", T.ACCENT)
        cb = ttk.Combobox(parent, values=values, state="readonly", width=width, style="Studio.TCombobox",
                          font=T.font(9))
        return cb

    def _open_settings(self):
        top = tk.Toplevel(self.root)
        top.title("设置 · LePao Studio")
        top.configure(bg=T.BG)
        top.transient(self.root)
        top.grab_set()
        top.geometry("610x640")
        top.resizable(False, False)
        top.update_idletasks()
        try:
            x = self.root.winfo_rootx() + (self.root.winfo_width() - 610) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - 640) // 2
            top.geometry("+%d+%d" % (max(0, x), max(0, y)))
        except Exception:
            pass
        head = tk.Frame(top, bg=T.BG)
        head.pack(fill="x", padx=22, pady=(18, 8))
        tk.Label(head, text="环境与参数设置", bg=T.BG, fg=T.TEXT, font=T.font(15, "bold")).pack(anchor="w")
        tk.Label(head, text="修改后点击保存；切换实例会自动重新连接模拟器。", bg=T.BG, fg=T.MUTED,
                 font=T.font(9)).pack(anchor="w", pady=(3, 0))

        card = Card(top)
        card.pack(fill="x", padx=22, pady=8)
        body = tk.Frame(card, bg=card.body_bg)
        body.pack(fill="x", padx=16, pady=14)
        tk.Label(body, text="MuMu 实例", bg=card.body_bg, fg=T.MUTED, font=T.font(9)).pack(anchor="w")
        vms = self.device.list_vms() or []
        vm_values = ["自动选择（优先 Android 12）"]
        for vm in vms:
            vm_values.append("#%s · %s · Android %s" % (vm["index"], vm["name"], vm["android"]))
        vm_cb = self._styled_combobox(body, vm_values, width=56)
        vm_cb.pack(fill="x", pady=(4, 10))
        saved_idx = self.settings.get("vm_index")
        sel = 0
        if saved_idx is not None:
            for i, vm in enumerate(vms, start=1):
                if vm["index"] == int(saved_idx):
                    sel = i
                    break
        vm_cb.current(sel)

        row = tk.Frame(body, bg=card.body_bg)
        row.pack(fill="x")
        row.grid_columnconfigure(0, weight=1)
        row.grid_columnconfigure(1, weight=1)
        tk.Label(row, text="地图底图", bg=card.body_bg, fg=T.MUTED, font=T.font(9)).grid(row=0, column=0, sticky="w")
        tk.Label(row, text="定位高斯噪声（米）", bg=card.body_bg, fg=T.MUTED, font=T.font(9)).grid(row=0, column=1, sticky="w", padx=(12, 0))
        prov_labels = ["高德卫星（GCJ-02 自动换算）", "离线网格（不访问网络）"]
        prov_keys = ["amap", "grid"]
        prov_cb = self._styled_combobox(row, prov_labels, width=25)
        prov_cb.grid(row=1, column=0, sticky="ew", pady=(4, 10))
        prov_cb.current(0 if self.settings.get("provider", "amap") == "amap" else 1)
        var_noise = tk.StringVar(value=str(self.settings.get("noise_m", 1.25)))
        noise_row = tk.Frame(row, bg=T.BG_DEEP, highlightbackground=T.BORDER, highlightthickness=1)
        noise_row.grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=(4, 10))
        tk.Entry(noise_row, textvariable=var_noise, bg=T.BG_DEEP, fg=T.TEXT, insertbackground=T.ACCENT,
                 relief="flat", bd=0, font=T.font(10, "bold", numeric=True), width=10).pack(side="left", padx=10, pady=7)
        tk.Label(noise_row, text="m", bg=T.BG_DEEP, fg=T.DIM, font=T.font(8)).pack(side="right", padx=8)

        row2 = tk.Frame(body, bg=card.body_bg)
        row2.pack(fill="x")
        row2.grid_columnconfigure(0, weight=1)
        row2.grid_columnconfigure(1, weight=1)
        tk.Label(row2, text="每圈跑线漂移（米）", bg=card.body_bg, fg=T.MUTED, font=T.font(9)).grid(row=0, column=0, sticky="w")
        tk.Label(row2, text="随机减速事件", bg=card.body_bg, fg=T.MUTED, font=T.font(9)).grid(row=0, column=1, sticky="w", padx=(12, 0))
        var_drift = tk.StringVar(value=str(self.settings.get("lap_drift_m", 0.9)))
        drift_row = tk.Frame(row2, bg=T.BG_DEEP, highlightbackground=T.BORDER, highlightthickness=1)
        drift_row.grid(row=1, column=0, sticky="ew", pady=(4, 10), padx=(0, 0))
        tk.Entry(drift_row, textvariable=var_drift, bg=T.BG_DEEP, fg=T.TEXT, insertbackground=T.ACCENT,
                 relief="flat", bd=0, font=T.font(10, "bold", numeric=True), width=10).pack(side="left", padx=10, pady=7)
        tk.Label(drift_row, text="m", bg=T.BG_DEEP, fg=T.DIM, font=T.font(8)).pack(side="right", padx=8)
        var_traffic = tk.BooleanVar(value=bool(self.settings.get("traffic_events", True)))
        self._checkbox(row2, "模拟路口/人流时的短暂减速", var_traffic, card.body_bg).grid(row=1, column=1, sticky="w", padx=(12, 0), pady=(4, 10))
        tk.Label(body, text="噪声越小轨迹越直；漂移与减速让模拟更接近自然跑步，但不会改变目标里程。",
                 bg=card.body_bg, fg=T.DIM, font=T.font(8), wraplength=520, justify="left").pack(anchor="w", pady=(0, 2))

        card2 = Card(top)
        card2.pack(fill="x", padx=22, pady=8)
        b2 = tk.Frame(card2, bg=card2.body_bg)
        b2.pack(fill="x", padx=16, pady=14)
        tk.Label(b2, text="数据目录", bg=card2.body_bg, fg=T.MUTED, font=T.font(9)).pack(anchor="w")
        path_row = tk.Frame(b2, bg=card2.body_bg)
        path_row.pack(fill="x", pady=(4, 6))
        tk.Label(path_row, text=str(DATA_DIR), bg=card2.body_bg, fg=T.TEXT_SOFT, font=("Consolas", 9)).pack(side="left")
        RoundedButton(path_row, text="打开", width=62, height=28, style="ghost", radius=7, font=T.font(8),
                      command=lambda: os.startfile(str(DATA_DIR)), bg=card2.body_bg).pack(side="right")
        tk.Label(b2, text="settings.json · routes.json · history.json · tiles/ · logs/。全部仅保存在本机。",
                 bg=card2.body_bg, fg=T.DIM, font=T.font(8)).pack(anchor="w")
        if hasattr(self, "device") and self.device.root:
            tk.Label(b2, text="MuMu 目录：%s" % self.device.root, bg=card2.body_bg, fg=T.DIM,
                     font=T.font(8)).pack(anchor="w", pady=(8, 0))

        btns = tk.Frame(top, bg=T.BG)
        btns.pack(fill="x", padx=22, pady=(14, 0))

        def save():
            try:
                noise = float(var_noise.get())
                drift = float(var_drift.get())
                if not (0.0 <= noise <= 8.0 and 0.0 <= drift <= 6.0):
                    raise ValueError("噪声应在 0–8 m，跑线漂移应在 0–6 m")
            except Exception as exc:
                messagebox.showerror("参数无效", str(exc), parent=top)
                return
            idx = vm_cb.current()
            new_vm = None if idx <= 0 else int(vms[idx - 1]["index"])
            old_vm = self.settings.get("vm_index")
            provider = prov_keys[prov_cb.current()]
            self._save_settings({"vm_index": new_vm, "provider": provider, "noise_m": noise,
                                 "lap_drift_m": drift, "traffic_events": bool(var_traffic.get())})
            if self.map_editor.provider != provider:
                self.map_editor.set_provider(provider)
            self._save_settings({"provider": provider})
            self._append_log(self.log_text, "[%s] 设置已保存" % time.strftime("%H:%M:%S"), "muted")
            top.destroy()
            if old_vm != new_vm or self.device.vm is None:
                self._connect_device_async(initial=False)

        RoundedButton(btns, text="保存设置", width=128, height=42, style="primary", radius=10,
                      font=T.font(10, "bold"), command=save).pack(side="right")
        RoundedButton(btns, text="取消", width=86, height=42, style="ghost", radius=10, font=T.font(9),
                      command=top.destroy).pack(side="right", padx=(0, 8))

    def _open_help(self):
        top = tk.Toplevel(self.root)
        top.title("使用说明与来源 · LePao Studio")
        top.configure(bg=T.BG)
        top.transient(self.root)
        top.geometry("760x760")
        head = tk.Frame(top, bg=T.BG)
        head.pack(fill="x", padx=24, pady=(18, 8))
        tk.Label(head, text="使用说明与来源", bg=T.BG, fg=T.TEXT, font=T.font(15, "bold")).pack(anchor="w")
        tk.Label(head, text="高风险工具 · 仅供本地学习研究 · 先登录 → 画跑道 → 起跑 → 结束上传 → 核对记录", bg=T.BG, fg=T.MUTED,
                 font=T.font(9)).pack(anchor="w", pady=(3, 0))
        sf = ScrollFrame(top, bg=T.BG)
        sf.pack(fill="both", expand=True, padx=18, pady=(0, 12))
        inner = sf.inner
        inner.configure(padx=8, pady=4)
        sections = [
            ("01  账号登录", [
                "本工具不会收集账号密码、验证码或登录令牌。所有登录与授权必须在官方步道乐跑 App 内由本人完成。",
                "推荐组合：MuMu 模拟器 Android 12 实例 + 官方步道乐跑 4.3.1（versionCode 231）+ 同一实例内安装 Android 微信。",
                "进入「登录中心」→ 点击「打开微信扫码登录」→ 手机微信扫描实时画面里的二维码，并在手机上确认 → 按提示授权步道乐跑。",
                "登录成功后，乐跑底部会出现导航与「开始乐跑」。如已登录，直接去「轨迹工坊」。",
                "电脑端微信的登录态不能传递给模拟器内的 Android 微信；这一步需要手机扫码。",
            ]),
            ("02  绘制跑道", [
                "标准操场：在地图上找到你的学校操场，把视野中心对准操场后，在「跑道几何」点「以视野中心定位」，再按需修改周长/弯道半径/旋转角。拖动橙色圆心也能移动跑道。",
                "自由路线：点「自由路线」或「手绘路线」，按住鼠标左键画一圈即可生成闭合路线；节点模式下可拖动白色节点、单击线上空白添加节点、右键节点删除。",
                "搜索框可输入地名，或输入「纬度,经度」直接定位（默认 WGS-84；加 gcj: 前缀按高德 GCJ-02 解释）。滚轮缩放；标准操场内右键拖动可自由旋转，空白处右键或任意位置中键拖动平移。",
                "高德卫星底图为 GCJ-02，工具内部自动换算为 WGS-84 保存；MuMu 定位下发前会再做 WGS-84→BD-09 预补偿。",
                "请把跑道放在你学校允许乐跑的区域。默认示例操场只用于演示，不能代替你自己的校园位置。",
            ]),
            ("03  开始模拟与结束", [
                "在登录中心完成登录后，打开乐跑的「乐跑」页，确认能看到「开始乐跑」。",
                "回到「轨迹工坊」，设置目标里程与配速（建议 6'00\"–7'30\"/km），点击「开始模拟」。",
                "工具会先把虚拟位置落在起点（状态：等待起跑）。此时在 App 中点击「开始乐跑」，按提示进入自由跑；检测到跑步页后自动开始移动与步数脉冲。",
                "到达目标后，如未开启「达标后自动结束」，请回到模拟器长按结束并确认上传；开启实验性自动结束可让工具代按，但请在乐跑记录里核对成绩是否真的上传。",
                "App 中暂停时，轨迹与步数会同步暂停；回到跑步页继续后会从原地恢复。跑动中请保持乐跑在前台。",
            ]),
            ("04  运行风险与已知限制", [
                "高风险警告：在安卓模拟器中登录个人微信/QQ并由程序自动操作，可能触发平台风控，导致社交账号被临时限制或封禁；在模拟器中运行乐跑并注入模拟轨迹，也可能导致乐跑账号记录被判定无效、限制或封禁。",
                "强烈建议不要使用个人主账号或重要社交账号尝试；出现任何风控提示请立即停止并按官方渠道处理。本工具不保证账号安全、成绩有效或服务持续可用，也不提供绕过风控的方法。",
                "不同 MuMu 版本对 shake/gyro 的传感器支持不同，步数脉冲可能不会写入 App；请以官方 App 的实际显示为准，不要以本工具的脉冲计数当作已记步。",
                "官方 4.3.2 / 4.3.3 可能出现启动后立即退出的兼容问题，因此工具推荐 4.3.1 并校验其官方签名与 SHA-256；兼容性随官方更新可能变化。",
                "实际账号的成绩入库依赖官方服务端、学校规则（时段、打卡点、配速、步频、人脸/身份认证）与 App 最终上传结果；本工具不承诺成绩一定被学校认可。",
                "登录、实名认证、人脸验证与学校要求的其他核验需由本人按 App 提示完成。",
            ]),
            ("05  数据与隐私", [
                "路线、设置、历史与日志只保存在本机 data 目录：settings.json、routes.json、history.json、logs/、tiles/；该目录不会随仓库提供。",
                "地图瓦片只按当前视野请求高德或 Nominatim；选择「离线网格」后不会请求任何地图网络。",
                "不保存截图、账号信息或登录凭证；实时画面只存在于内存，用于在本机帮你看到二维码和操作页面。",
            ]),
            ("06  开源来源与许可", [
                "核心 MuMu 控制/坐标/传感器/轨迹模块基于 wmuj/budao-lepao（MIT）与 EdmundMad0309/budao-lepao-runner（MIT）。",
                "屏幕状态识别与自动联动思路参考 a28638296-hub/budao-lepao-assistant（MIT）；APK 版本校验信息也来自该项目的公开恢复记录。",
                "本项目以 MIT 许可证发布，详见 NOTICE.md 与 LICENSE；本仓库不包含第三方 APK 或模拟器安装包，请自行从官方渠道获取。",
            ]),
        ]
        bg = inner.cget("bg")
        for title, lines in sections:
            tk.Label(inner, text=title, bg=bg, fg=T.ACCENT, font=T.font(11, "bold"), anchor="w").pack(fill="x", pady=(14, 5))
            for line in lines:
                row = tk.Frame(inner, bg=bg)
                row.pack(fill="x", pady=2)
                tk.Label(row, text="•", bg=bg, fg=T.ACCENT, font=T.font(9, "bold")).pack(side="left", anchor="n", padx=(2, 7))
                tk.Label(row, text=line, bg=bg, fg=T.TEXT_SOFT, font=T.font(9), justify="left",
                         wraplength=660, anchor="w").pack(side="left", fill="x")
        foot = tk.Frame(top, bg=T.BG)
        foot.pack(fill="x", padx=24, pady=(0, 14))
        RoundedButton(foot, text="打开参考与数据目录", width=170, height=36, style="ghost", radius=9,
                      font=T.font(9), command=lambda: os.startfile(str(APP_DIR.parent))).pack(side="left")
        RoundedButton(foot, text="关闭", width=86, height=36, style="primary", radius=9, font=T.font(9, "bold"),
                      command=top.destroy).pack(side="right")

    def _on_close(self):
        if self._closing:
            return
        sess = self.session
        if sess is not None and sess.is_alive() and self.run_state in ("checking", "arming", "running", "paused", "finishing"):
            if not messagebox.askyesno("退出 LePao Studio", "模拟仍在进行中，退出会停止模拟。确定退出吗？", parent=self.root):
                return
            try:
                sess.stop()
                sess.join(timeout=4.0)
            except Exception:
                pass
        self._closing = True
        try:
            self._save_settings()
        except Exception:
            pass
        try:
            if self.mirror_popup is not None:
                self.mirror_popup.destroy()
        except Exception:
            pass
        try:
            self.map_editor.destroy()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass


_MUTEX_HANDLE = None


def acquire_single_instance():
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.CreateMutexW(None, False, r"Local\LePaoStudio_SingleInstance_v1")
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == 183:
            k32.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def set_dpi_awareness():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main():
    set_dpi_awareness()
    if SAFETY_STOPPED:
        try:
            r = tk.Tk()
            r.withdraw()
            messagebox.showwarning("LePao Studio 已停用", STOPPED_MESSAGE, parent=r)
            r.destroy()
        except Exception:
            print(STOPPED_MESSAGE)
        return
    if not acquire_single_instance():
        try:
            r = tk.Tk()
            r.withdraw()
            messagebox.showinfo("LePao Studio", "LePao Studio 已经在运行。请切换到已打开的窗口。", parent=r)
            r.destroy()
        except Exception:
            print("LePao Studio is already running.")
        return
    root = tk.Tk()
    app = StudioApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
