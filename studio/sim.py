"""Closed-loop running simulation: route interpolation, GPS drift and step pulses.

The motion model is adapted from the MIT-licensed budao-lepao / LePaoRunner
projects (see NOTICE.md).  It runs in a worker thread and only touches the
emulator through MuMuLocationClient.
"""
from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass

from .geo import offset_meters
from .sensors import StepFeeder, cadence_for_speed


@dataclass
class SimConfig:
    pace_min_km: float = 6.5
    target_distance_m: float = 2000.0
    update_hz: float = 1.0
    gps_noise_m: float = 1.25
    lap_line_drift_m: float = 0.9
    start_delay_s: float = 1.5
    warmup_s: float = 22.0
    cooldown_s: float = 12.0
    traffic_events: bool = True
    enable_steps: bool = True
    cadence: int = 0
    hide_window: bool = True
    kick_every_s: float = 0.0
    loop_forever: bool = False

    @property
    def speed_kmh(self) -> float:
        return 60.0 / max(2.0, float(self.pace_min_km))


@dataclass
class RunStats:
    started_at: float = 0.0
    duration_s: float = 0.0
    distance_m: float = 0.0
    target_m: float = 0.0
    points: int = 0
    errors: int = 0
    steps: int = 0
    speed_mps: float = 0.0
    paused: bool = False
    finished: bool = False

    @property
    def progress(self) -> float:
        return 0.0 if self.target_m <= 0 else max(0.0, min(1.0, self.distance_m / self.target_m))

    @property
    def pace_min_km(self) -> float:
        if self.distance_m < 30:
            return 0.0
        return (self.duration_s / 60.0) / (self.distance_m / 1000.0)


class RunSimulator:
    """Advance a WGS-84 position along a closed Track at a human-like pace."""

    def __init__(self, track, client, cfg: SimConfig, logger=None):
        self.track = track
        self.client = client
        self.cfg = cfg
        self.log = logger or (lambda msg: None)
        self.stats = RunStats(target_m=float(cfg.target_distance_m))
        self.feeder: StepFeeder | None = None
        self._speed_state = max(0.3, cfg.speed_kmh / 3.6)
        self._traffic_until = 0.0
        self._next_traffic = random.uniform(160.0, 360.0)
        self._parked = False
        self._stop_arm: threading.Event | None = None

    # ---------- speed profile ----------
    def _target_speed(self, elapsed: float, remaining: float) -> float:
        cfg = self.cfg
        base = cfg.speed_kmh / 3.6
        factor = 1.0
        if cfg.warmup_s > 0 and elapsed < cfg.warmup_s:
            factor *= 0.58 + 0.42 * (elapsed / cfg.warmup_s)
        if not cfg.loop_forever and cfg.cooldown_s > 0 and remaining < base * cfg.cooldown_s:
            factor *= 0.64 + 0.36 * max(0.0, remaining / max(0.1, base * cfg.cooldown_s))
        if cfg.traffic_events:
            if elapsed > self._next_traffic and elapsed > self._traffic_until:
                self._traffic_until = elapsed + random.uniform(4.0, 10.0)
                self._next_traffic = elapsed + random.uniform(180.0, 420.0)
                self.log("模拟路口/人流减速 %.0f 秒" % (self._traffic_until - elapsed))
            if elapsed < self._traffic_until:
                factor *= random.uniform(0.54, 0.74)
        if not cfg.loop_forever and remaining < 18.0:
            factor *= max(0.35, remaining / 18.0)
        return max(0.30, base * factor)

    def _next_speed(self, dt: float, elapsed: float, remaining: float) -> float:
        target = self._target_speed(elapsed, remaining)
        self._speed_state += (target - self._speed_state) * min(1.0, dt / 5.0)
        jitter = self.cfg.speed_kmh / 3.6 * 0.04
        return max(0.28, self._speed_state + random.uniform(-jitter, jitter))

    # ---------- main loop ----------
    def run(self, stop_flag=None, pause_flag=None):
        cfg, stats, track = self.cfg, self.stats, self.track
        target = float(cfg.target_distance_m)
        feeder = None
        self.log("路线周长 %.1f m · 目标 %.2f km · 配速 %.2f min/km" %
                 (track.length, target / 1000.0, cfg.pace_min_km))

        if cfg.hide_window:
            try:
                if self.client.park_window():
                    self._parked = True
                    self.log("模拟器窗口已移到屏幕外（后台运行）")
                elif self.client.hide_window():
                    self.log("模拟器窗口已隐藏")
            except Exception as exc:
                self.log("后台化失败，将保持窗口可见：%s" % exc)

        if cfg.enable_steps:
            cadence = cfg.cadence or cadence_for_speed(cfg.speed_kmh)
            feeder = StepFeeder(self.client, cadence=cadence, logger=self.log)
            self.feeder = feeder
            feeder.start()
            self.log("步数脉冲已开启：%d 步/分（MuMu 安全上限 84）" % cadence)

        if cfg.start_delay_s > 0:
            if stop_flag is not None:
                if stop_flag.wait(cfg.start_delay_s):
                    self._cleanup(feeder)
                    return stats
            else:
                time.sleep(cfg.start_delay_s)

        t0 = time.monotonic()
        wall0 = time.time()
        distance = 0.0
        dt_nominal = 1.0 / max(0.2, cfg.update_hz)
        next_tick = t0 + dt_nominal
        next_log = t0 + 10.0
        next_kick = t0 + cfg.kick_every_s if cfg.kick_every_s > 0 else None
        lap_index = -1
        drift_n = drift_e = 0.0
        last_paused = False
        completed = False

        try:
            while True:
                if stop_flag is not None and stop_flag.is_set():
                    self.log("收到停止信号")
                    break

                if pause_flag is not None and pause_flag.is_set():
                    if not last_paused:
                        last_paused = True
                        stats.paused = True
                        if feeder is not None:
                            feeder.pause()
                        self.log("乐跑已暂停，轨迹与步数同步暂停")
                    paused_at = time.monotonic()
                    while pause_flag.is_set():
                        if stop_flag is not None and stop_flag.is_set():
                            break
                        time.sleep(0.15)
                    paused_for = time.monotonic() - paused_at
                    t0 += paused_for
                    next_tick += paused_for
                    next_log += paused_for
                    if next_kick is not None:
                        next_kick += paused_for
                    last_paused = False
                    stats.paused = False
                    if feeder is not None:
                        feeder.resume()
                    if stop_flag is None or not stop_flag.is_set():
                        self.log("乐跑继续，轨迹从暂停位置恢复")
                    continue

                now = time.monotonic()
                elapsed = now - t0
                remaining = max(0.0, target - distance)
                dt = dt_nominal * (1.0 + random.uniform(-0.06, 0.06))
                speed = self._next_speed(dt, elapsed, remaining)
                distance = min(target, distance + speed * dt) if not cfg.loop_forever else distance + speed * dt

                lap_now = int(distance // track.length)
                if lap_now != lap_index:
                    lap_index = lap_now
                    angle = random.uniform(0, 2 * math.pi)
                    radius = random.uniform(0, cfg.lap_line_drift_m)
                    drift_n, drift_e = radius * math.cos(angle), radius * math.sin(angle)

                lat, lon = track.position_at(distance)
                bearing = math.radians(track.bearing_at(distance))
                # Along-track GPS noise and perpendicular lane drift.
                noise_along = random.gauss(0, cfg.gps_noise_m * 0.55)
                noise_cross = random.gauss(0, cfg.gps_noise_m * 0.45)
                de = drift_e + noise_cross * math.cos(bearing) + noise_along * math.sin(bearing)
                dn = drift_n - noise_cross * math.sin(bearing) + noise_along * math.cos(bearing)
                lat, lon = offset_meters(lat, lon, dn, de)

                try:
                    self.client.set_wgs84(lat, lon)
                    stats.points += 1
                    stats.errors = self.client.errors
                except Exception as exc:
                    stats.errors += 1
                    if stats.errors <= 3 or stats.errors % 20 == 0:
                        self.log("定位下发失败 #%d：%s" % (stats.errors, exc))

                stats.started_at = wall0
                stats.duration_s = max(0.0, elapsed)
                stats.distance_m = distance
                stats.speed_mps = speed
                if feeder is not None:
                    stats.steps = feeder.steps
                    if cfg.cadence == 0:
                        feeder.set_cadence(cadence_for_speed(speed * 3.6))

                if next_kick is not None and now >= next_kick:
                    try:
                        self.client.kick_location()
                    except Exception as exc:
                        self.log("保底刷新失败：%s" % exc)
                    next_kick = now + cfg.kick_every_s

                if now >= next_log:
                    eta = remaining / max(0.3, speed)
                    self.log("已跑 %.2f / %.2f km · 当前 %.2f · 平均 %.2f min/km · 步数 %d"
                             % (distance / 1000.0, target / 1000.0, 1000.0 / (60.0 * speed),
                                stats.pace_min_km, stats.steps))
                    next_log = now + 10.0

                if not cfg.loop_forever and distance >= target - 1e-6:
                    completed = True
                    break

                next_tick += dt
                wait = next_tick - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                else:
                    next_tick = time.monotonic()
        finally:
            if completed and (stop_flag is None or not stop_flag.is_set()):
                stats.finished = True
            stats.duration_s = max(0.0, time.monotonic() - t0)
            self._cleanup(feeder)
        return stats

    def _cleanup(self, feeder):
        if feeder is not None:
            feeder.stop()
        if self._parked:
            try:
                self.client.unpark_window()
            except Exception:
                pass
            self._parked = False
