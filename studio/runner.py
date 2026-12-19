"""Run session coordinator: arm at the Lepao home, follow the App, simulate, finish."""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field

from .screens import ScreenObserver
from .sim import RunSimulator, SimConfig


@dataclass
class RunRequest:
    route: object
    target_km: float = 2.0
    pace_min_km: float = 6.5
    enable_steps: bool = True
    hide_window: bool = True
    auto_finish: bool = False
    kick_every_s: float = 0.0
    cadence: int = 0
    gps_noise_m: float = 1.25
    lap_line_drift_m: float = 0.9
    traffic_events: bool = True
    warmup_s: float = 22.0
    cooldown_s: float = 12.0
    start_delay_s: float = 1.5


@dataclass
class RunOutcome:
    reason: str
    distance_m: float = 0.0
    duration_s: float = 0.0
    steps: int = 0
    points: int = 0
    errors: int = 0
    pace_min_km: float = 0.0
    started_at: float = 0.0
    finished_at: float = field(default_factory=time.time)
    route_name: str = ""
    target_km: float = 0.0
    auto_finish: str = ""


class RunSession(threading.Thread):
    """One interactive run. Emits events through ``on_event(kind, payload)``."""

    def __init__(self, device, request: RunRequest, on_event, log_file=None):
        super().__init__(daemon=True, name="lepao-run-session")
        self.device = device
        self.client = device.client
        self.req = request
        self.on_event = on_event or (lambda kind, payload: None)
        self.log_file = log_file
        self.stop_event = threading.Event()
        self._pause = threading.Event()
        self._paused_by_app = False
        self._unknown_count = 0
        self._sim = None
        self._sim_thread = None
        self._stats = None
        self._log_lines = []
        self._state = "idle"
        self._sim_error = None
        self._user_pause = threading.Event()
        self._observer = None

    # ---------- events ----------
    def _emit(self, kind, payload=None):
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    def log(self, message):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), message)
        self._log_lines.append(line)
        if len(self._log_lines) > 600:
            self._log_lines = self._log_lines[-500:]
        if self.log_file:
            try:
                with open(self.log_file, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except Exception:
                pass
        self._emit("log", line)

    def _set_state(self, state, text):
        self._state = state
        self._emit("state", {"state": state, "text": text})

    # ---------- control ----------
    def stop(self):
        self.stop_event.set()
        self._user_pause.clear()
        self._apply_pause()
        self.log("正在停止模拟…")

    def toggle_user_pause(self):
        if self._user_pause.is_set():
            self._user_pause.clear()
            self.log("已恢复模拟")
        else:
            self._user_pause.set()
            self.log("已手动暂停模拟")
        self._apply_pause()
        return self._user_pause.is_set()

    @property
    def user_paused(self):
        return self._user_pause.is_set()

    def _apply_pause(self):
        if self._user_pause.is_set() or self._paused_by_app:
            self._pause.set()
        else:
            self._pause.clear()

    # ---------- helpers ----------
    def _wait_while_checking(self, timeout=10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.stop_event.is_set():
            try:
                st = self._observer.read()
            except Exception as exc:
                self.log("读取乐跑页面失败：%s" % exc)
                st = "unknown"
            if st in ("running", "idle", "paused"):
                return st
            time.sleep(0.8)
        return "unknown"

    def _settle_start(self, start_point, seconds=3.0):
        """Pin the emulator to the route start before the record begins."""
        target = (float(start_point[0]), float(start_point[1]))
        for _ in range(2):
            try:
                self.client.set_wgs84(*target)
            except Exception as exc:
                self.log("起点定位置位失败：%s" % exc)
            time.sleep(min(1.3, seconds / 2.0))
        try:
            gps = self.client.gps_status()
            point = gps.get("location")
            if point:
                d = math.hypot((point[0] - target[0]) * 111320.0,
                               (point[1] - target[1]) * 111320.0 * math.cos(math.radians(target[0])))
                self.log("起点 GPS 回读：距目标约 %.1f m" % d)
                if 0.4 < d < 4.0:
                    self.client.position_correction = (
                        self.client.position_correction[0] + (target[0] - point[0]),
                        self.client.position_correction[1] + (target[1] - point[1]),
                    )
                    self.client.set_wgs84(*target)
                    time.sleep(0.6)
                    self.log("已应用 %.1f m 内的定位微调（仅本次运行）" % d)
        except Exception:
            pass

    def _top_activity(self):
        try:
            return self.device.top_activity()
        except Exception:
            return ""

    # ---------- main ----------
    def run(self):
        req = self.req
        started_wall = time.time()
        self._observer = ScreenObserver(self.client)
        try:
            self._set_state("checking", "正在检查设备与乐跑页面")
            self.log("=== 新模拟会话 · 路线「%s」 ===" % req.route.name)
            try:
                track = req.route.build_track()
            except Exception as exc:
                self._finish(RunOutcome("error", route_name=req.route.name, target_km=req.target_km),
                             "路线无效：%s" % exc)
                return
            if track.length < 25:
                self._finish(RunOutcome("error", route_name=req.route.name, target_km=req.target_km),
                             "路线周长仅 %.1f m，太短，请重新绘制或调整跑道参数" % track.length)
                return
            self.log("路线校验通过：周长 %.1f m，目标 %.2f km，配速 %.2f min/km" %
                     (track.length, req.target_km, req.pace_min_km))

            state = self._wait_while_checking(10.0)
            top = self._top_activity()
            if state == "paused":
                self._finish(RunOutcome("error", route_name=req.route.name, target_km=req.target_km),
                             "乐跑当前处于暂停状态：请先在 App 中点击「继续」，或结束上一条记录后再试")
                return
            if state == "unknown":
                hint = "尚未进入乐跑首页/跑步页" if any(k in top for k in ("LoginHomeActivity", "MainActivity")) else "当前不在步道乐跑页面"
                self._finish(RunOutcome("error", route_name=req.route.name, target_km=req.target_km),
                             "%s。请先在登录中心完成登录，再打开乐跑页并点击「开始模拟」。" % hint)
                return
            if self.stop_event.is_set():
                self._finish(RunOutcome("stopped", route_name=req.route.name, target_km=req.target_km), "已取消")
                return

            start_point = track.position_at(0.0)
            if state == "idle":
                self._set_state("arming", "已就位起点 · 请在 App 中点击「开始乐跑」")
                self._settle_start(start_point, 2.6)
                last_guard = time.monotonic()
                paused_logged = False
                while not self.stop_event.is_set():
                    try:
                        st = self._observer.read()
                    except Exception as exc:
                        st = "unknown"
                        self.log("等待起跑时读取界面失败：%s" % exc)
                    if st == "running":
                        break
                    if st == "paused":
                        if not paused_logged:
                            self.log("检测到乐跑已暂停，等待你点击继续…")
                            paused_logged = True
                    elif st == "idle":
                        paused_logged = False
                        if time.monotonic() - last_guard > 2.0:
                            try:
                                self.client.set_wgs84(*start_point)
                            except Exception:
                                pass
                            last_guard = time.monotonic()
                    time.sleep(0.75)
                if self.stop_event.is_set():
                    self._finish(RunOutcome("stopped", route_name=req.route.name, target_km=req.target_km),
                                 "已停止，未开始记录")
                    return
            else:
                self.log("检测到跑步已在进行中，直接接管当前记录。")
                try:
                    self.client.set_wgs84(*start_point)
                except Exception:
                    pass
                time.sleep(1.0)

            self._set_state("running", "模拟运行中 · 请保持乐跑在跑步页")
            cfg = SimConfig(
                pace_min_km=req.pace_min_km,
                target_distance_m=req.target_km * 1000.0,
                enable_steps=req.enable_steps,
                hide_window=req.hide_window,
                kick_every_s=req.kick_every_s,
                cadence=req.cadence,
                gps_noise_m=req.gps_noise_m,
                lap_line_drift_m=req.lap_line_drift_m,
                traffic_events=req.traffic_events,
                warmup_s=req.warmup_s,
                cooldown_s=req.cooldown_s,
                start_delay_s=req.start_delay_s,
            )
            self._sim = RunSimulator(track, self.client, cfg, logger=self.log)
            self._stats = self._sim.stats
            self._sim_thread = threading.Thread(target=self._sim_worker, daemon=True, name="lepao-sim")
            self._sim_thread.start()
            reason = self._monitor(track)
            try:
                self._sim_thread.join(timeout=8.0)
            except Exception:
                pass
            stats = self._stats
            outcome = RunOutcome(
                reason=reason,
                distance_m=stats.distance_m if stats else 0.0,
                duration_s=stats.duration_s if stats else 0.0,
                steps=stats.steps if stats else 0,
                points=stats.points if stats else 0,
                errors=stats.errors if stats else 0,
                pace_min_km=stats.pace_min_km if stats else 0.0,
                started_at=started_wall,
                finished_at=time.time(),
                route_name=req.route.name,
                target_km=req.target_km,
            )
            if reason == "finished":
                self.log("目标完成：%.2f km · 用时 %s · 步数 %d · 定位 %d 次（失败 %d）" %
                         (outcome.distance_m / 1000.0, _fmt_duration(outcome.duration_s),
                          outcome.steps, outcome.points, outcome.errors))
                if req.auto_finish:
                    self._set_state("finishing", "目标完成 · 正在自动结束并保存")
                    outcome.auto_finish = self._auto_finish()
                else:
                    self._set_state("reached", "目标完成 · 请在 App 中长按结束并上传成绩")
                self._finish(outcome, None)
            elif reason == "app_left":
                self._finish(outcome, "检测到已离开跑步页，模拟已停止。若为误触，请回到跑步页重新开始。")
            elif reason == "app_ended":
                self._finish(outcome, "乐跑已离开跑步页或结束记录，模拟已停止。")
            elif reason == "error":
                self._finish(outcome, "模拟线程出错：%s" % (self._sim_error or "未知错误"))
            else:
                self._finish(outcome, "已停止模拟。")
        except Exception as exc:
            self.log("模拟异常：%s" % exc)
            stats = self._stats
            outcome = RunOutcome(
                reason="error",
                distance_m=stats.distance_m if stats else 0.0,
                duration_s=stats.duration_s if stats else 0.0,
                steps=stats.steps if stats else 0,
                points=stats.points if stats else 0,
                errors=stats.errors if stats else 0,
                pace_min_km=stats.pace_min_km if stats else 0.0,
                started_at=started_wall, finished_at=time.time(),
                route_name=req.route.name, target_km=req.target_km,
            )
            self._finish(outcome, "运行出错：%s" % exc)

    def _sim_worker(self):
        try:
            self._sim.run(stop_flag=self.stop_event, pause_flag=self._pause)
        except Exception as exc:
            self._sim_error = str(exc)
            self.log("模拟线程异常：%s" % exc)

    def _monitor(self, track):
        reason = "stopped"
        unknown_logged = False
        last_emit = 0.0
        while True:
            if not self._sim_thread.is_alive():
                break
            now = time.monotonic()
            if now - last_emit >= 0.25:
                last_emit = now
                self._emit_telemetry(track)
            if self.stop_event.is_set():
                reason = "stopped"
                break
            try:
                st = self._observer.read()
            except Exception:
                st = "unknown"
            if st == "running":
                self._unknown_count = 0
                if self._paused_by_app:
                    self._paused_by_app = False
                    self._apply_pause()
                    unknown_logged = False
                    self.log("乐跑恢复运行，模拟已继续")
                    self._emit("state", {"state": "running", "text": "模拟运行中 · 请保持乐跑在跑步页"})
            elif st == "paused":
                self._unknown_count = 0
                if not self._paused_by_app:
                    self._paused_by_app = True
                    self._apply_pause()
                    self.log("检测到乐跑已暂停：模拟已同步暂停，请在 App 中点击继续")
                    self._emit("state", {"state": "paused", "text": "乐跑已暂停 · 点击继续后自动恢复"})
            elif st == "unknown":
                self._unknown_count += 1
                if self._unknown_count >= 4 and not unknown_logged:
                    unknown_logged = True
                    self._paused_by_app = True
                    self._apply_pause()
                    self.log("超过 3 秒无法确认跑步页，已暂时暂停轨迹与步数")
                    self._emit("state", {"state": "paused", "text": "无法确认乐跑页面 · 已暂停，回到跑步页后恢复"})
                if self._unknown_count >= 8 and "com.lptiyu.tanke" not in self._top_activity():
                    reason = "app_left"
                    self.stop_event.set()
                    self._pause.clear()
                    break
            elif st == "idle":
                reason = "app_ended"
                self.stop_event.set()
                self._pause.clear()
                break
            time.sleep(0.6)
        self._emit_telemetry(track)
        if self._sim_error and reason == "stopped":
            reason = "error"
        if not self.stop_event.is_set() and self._stats and self._stats.finished:
            reason = "finished"
        return reason

    def _emit_telemetry(self, track):
        s = self._stats
        if not s:
            return
        try:
            lat, lon = track.position_at(s.distance_m)
            heading = track.bearing_at(s.distance_m)
        except Exception:
            lat = lon = None
            heading = 0.0
        self._emit("telemetry", {
            "distance_m": s.distance_m, "target_m": s.target_m,
            "duration_s": s.duration_s, "steps": s.steps, "points": s.points,
            "errors": s.errors, "pace_min_km": s.pace_min_km,
            "speed_mps": s.speed_mps, "progress": s.progress,
            "paused": self._pause.is_set(), "lat": lat, "lon": lon,
            "heading": heading, "lap": int(s.distance_m // max(1.0, track.length)),
        })

    # ---------- experimental automatic finish ----------
    def _auto_finish(self):
        dev = self.device
        try:
            if "MapRunActivity" not in dev.top_activity():
                return "already_left"
            w, h = dev.screen_size()
            self.log("自动结束：长按暂停按钮")
            dev.long_press(int(w * 0.518), int(h * 0.944), 2600)
            time.sleep(1.6)
            try:
                state = self._observer.read()
            except Exception:
                state = "unknown"
            if state == "running":
                self.log("第一次长按未进入暂停，重试一次")
                dev.long_press(int(w * 0.518), int(h * 0.944), 2800)
                time.sleep(1.6)
            self.log("自动结束：长按结束按钮并确认")
            dev.long_press(int(w * 0.733), int(h * 0.944), 2800)
            time.sleep(1.8)
            # The 4.3.1 confirmation dialog exposes stable resource ids:
            # dialog_cancel / dialog_confirm. Prefer the positive action,
            # regardless of whether its label says 结束, 确定 or 保存.
            for attempt in range(3):
                try:
                    nodes = dev.ui_nodes()
                except Exception:
                    nodes = []
                confirm = dev.find_by_rid("dialog_confirm", nodes)
                if confirm:
                    dev.tap(*confirm["center"])
                    self.log("已点击结束确认按钮")
                    break
                label_node = dev.find_node(["确定", "确认结束", "保存并结束", "结束"], nodes)
                if label_node:
                    dev.tap(*label_node["center"])
                    self.log("已点击确认按钮：%s" % (label_node["text"] or label_node["desc"]))
                    break
                time.sleep(1.0)
            else:
                # Known 1080x1920 confirmation position as a final fallback.
                dev.tap(int(w * 0.681), int(h * 0.580))
                self.log("已在结束确认弹窗中点击默认确认位置")
            time.sleep(2.8)
            if "MapRunActivity" not in dev.top_activity():
                self.log("已退出跑步页。请在乐跑记录中核对本次成绩是否上传成功。")
                return "left_run_page"
            for label in ("确定", "保存", "完成"):
                try:
                    if dev.tap_text(label, exact=True):
                        time.sleep(2.0)
                        break
                except Exception:
                    pass
            if "MapRunActivity" not in dev.top_activity():
                return "left_run_page"
            self.log("自动结束未能确认退出跑步页，请手动在 App 中长按结束。")
            return "manual_required"
        except Exception as exc:
            self.log("自动结束异常，请手动结束：%s" % exc)
            return "error"

    # ---------- completion ----------
    def _finish(self, outcome: RunOutcome, message):
        self._emit("done", {"outcome": outcome, "message": message})


def _fmt_duration(seconds):
    seconds = max(0, int(seconds))
    return "%02d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)
