"""High-level MuMu / Android device operations used by the desktop studio."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from .mumu import MuMuLocationClient, discover_mumu

PACKAGE = "com.lptiyu.tanke"
WECHAT = "com.tencent.mm"
QQ = "com.tencent.mobileqq"


def _run(cmd, timeout=25, text=True):
    return subprocess.run(
        cmd, capture_output=True, text=text, timeout=timeout,
        encoding="utf-8" if text else None, errors="replace" if text else None,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class DeviceManager:
    def __init__(self, log=None):
        self.log = log or (lambda msg: None)
        self.disc = discover_mumu()
        self.root = self.disc.get("root")
        self.manager_path = self.disc.get("manager")
        self.adb_path = self.disc.get("adb")
        self.client: MuMuLocationClient | None = None
        self.vm: dict | None = None
        self.vms: list[dict] = []

    # ---------- discovery / instance management ----------
    def refresh(self):
        self.disc = discover_mumu()
        self.root = self.disc.get("root")
        self.manager_path = self.disc.get("manager")
        self.adb_path = self.disc.get("adb")
        self.vms = self.list_vms()
        return self.vms

    def manager(self, *args, timeout=25):
        if not self.manager_path:
            raise RuntimeError("未找到 MuMuManager.exe")
        out = _run([self.manager_path, *args], timeout=timeout)
        text = (out.stdout or "") + (out.stderr or "")
        if out.returncode != 0:
            raise RuntimeError("MuMuManager 执行失败：%s" % text.strip()[:300])
        return text

    def list_vms(self):
        if not self.manager_path:
            return []
        try:
            raw = self.manager("info", "-v", "all", timeout=20)
            data = json.loads(raw)
        except Exception:
            return []
        items = data if isinstance(data, list) else (list(data.values()) if isinstance(data, dict) and "index" not in data else [data])
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            idx = int(item.get("index", 0))
            gateway = None
            vm_config = None
            if self.root:
                candidates = list((Path(self.root) / "vms").glob(f"*-{idx}")) + list((Path(self.root) / "vms").glob(f"*15.0-{idx}"))
                for d in candidates:
                    cfg = d / "configs" / "vm_config.json"
                    if cfg.is_file():
                        vm_config = str(cfg)
                        try:
                            cfg_data = json.loads(cfg.read_text(encoding="utf-8"))
                            gateway = cfg_data.get("vm", {}).get("nat", {}).get("port_forward", {}).get("gateway", {}).get("host_port")
                        except Exception:
                            pass
                        break
            adb_port = item.get("adb_port")
            out.append({
                "index": idx,
                "name": item.get("name") or ("实例 #%d" % idx),
                "android": str(item.get("android_version") or ""),
                "started": bool(item.get("is_android_started")),
                "state": item.get("player_state") or "",
                "adb_serial": ("%s:%s" % (item.get("adb_host_ip", "127.0.0.1"), adb_port)) if adb_port else None,
                "gateway_port": int(gateway) if gateway else None,
                "vm_config": vm_config,
                "main_wnd": item.get("main_wnd"),
                "pid": item.get("pid"),
            })
        return sorted(out, key=lambda x: x["index"])

    def pick_vm(self, prefer_index=None):
        """Pick the best Android 12 instance; prefer a saved index when valid."""
        vms = self.list_vms()
        self.vms = vms
        if prefer_index is not None:
            for vm in vms:
                if vm["index"] == int(prefer_index):
                    return vm
        for vm in vms:
            if str(vm["android"]).startswith("12"):
                return vm
        return vms[0] if vms else None

    def launch_vm(self, vm):
        args = ["control", "-v", str(vm["index"])]
        if str(vm.get("android", "")).startswith("12"):
            args += ["-ver", "12"]
        args += ["launch"]
        self.manager(*args, timeout=30)

    def connect(self, prefer_index=None, wait_s=45, auto_launch=True):
        vm = self.pick_vm(prefer_index)
        if not vm:
            raise RuntimeError("没有发现可用的 MuMu 实例")
        self.vm = vm
        if not vm["started"] and auto_launch:
            self.log("正在启动模拟器实例 #%d（Android %s）…" % (vm["index"], vm["android"]))
            self.launch_vm(vm)
        deadline = time.monotonic() + wait_s
        last_err = None
        while time.monotonic() < deadline:
            vms = self.list_vms()
            cur = next((v for v in vms if v["index"] == vm["index"]), None)
            if cur and cur["started"] and cur["adb_serial"]:
                try:
                    client = MuMuLocationClient(
                        vm_index=cur["index"], manager_path=self.manager_path,
                        gateway_port=cur["gateway_port"] or self.disc.get("gateway_port"),
                        adb_path=self.adb_path,
                    )
                    client._adb_serial = cur["adb_serial"]
                    _run([self.adb_path, "connect", cur["adb_serial"]], timeout=8)
                    boot = client.adb_shell("getprop", "sys.boot_completed")
                    if boot.strip() == "1":
                        self.vm = cur
                        self.client = client
                        self.log("已连接实例 #%d · %s" % (cur["index"], cur["adb_serial"]))
                        return client
                except Exception as exc:
                    last_err = exc
            time.sleep(1.5)
        raise RuntimeError("等待模拟器启动超时：%s" % (last_err or "ADB 未就绪"))

    # ---------- ADB helpers ----------
    def _serial(self):
        if not self.client or not getattr(self.client, "_adb_serial", None):
            raise RuntimeError("尚未连接模拟器")
        return self.client._adb_serial

    def adb(self, *args, timeout=20, text=True, binary=False):
        return _run([self.adb_path, "-s", self._serial(), *args], timeout=timeout, text=text)

    def install_apk(self, path, timeout=300):
        if not Path(path).is_file():
            raise RuntimeError("安装包不存在：%s" % path)
        self.log("正在安装 %s（请稍候）…" % Path(path).name)
        out = self.adb("install", "-r", str(path), timeout=timeout)
        text = ((out.stdout or "") + (out.stderr or "")).strip()
        if out.returncode != 0 or "Success" not in text:
            raise RuntimeError("安装失败：%s" % text[-300:])
        return text

    def ensure_lepao_permissions(self):
        """Pre-grant the permissions 4.3.1 asks for so start-run dialogs are minimal."""
        if not self.client:
            return
        commands = [
            ("pm", "grant", PACKAGE, "android.permission.ACCESS_FINE_LOCATION"),
            ("pm", "grant", PACKAGE, "android.permission.ACCESS_COARSE_LOCATION"),
            ("pm", "grant", PACKAGE, "android.permission.ACCESS_BACKGROUND_LOCATION"),
            ("cmd", "appops", "set", PACKAGE, "SYSTEM_ALERT_WINDOW", "allow"),
            ("dumpsys", "deviceidle", "whitelist", "+" + PACKAGE),
        ]
        for cmd in commands:
            try:
                self.client.adb_shell(*cmd)
            except Exception:
                pass

    def package_installed(self, pkg):
        if not self.client:
            return False
        try:
            out = self.client.adb_shell("pm", "list", "packages", pkg)
            return ("package:" + pkg) in out
        except Exception:
            return False

    def package_version(self, pkg):
        if not self.client:
            return None
        try:
            out = self.client.adb_shell("dumpsys", "package", pkg)
            match = re.search(r"versionName=([^\s]+)", out)
            return match.group(1) if match else None
        except Exception:
            return None

    def screencap_png(self):
        if not self.adb_path:
            raise RuntimeError("未找到 adb")
        out = _run([self.adb_path, "-s", self._serial(), "exec-out", "screencap", "-p"], timeout=12, text=False)
        data = out.stdout or b""
        if len(data) < 100 or not data.startswith(b"\x89PNG"):
            raise RuntimeError("截图失败（返回 %d 字节）" % len(data))
        return data

    def wake(self):
        try:
            self.adb("shell", "input", "keyevent", "224", timeout=6)
        except Exception:
            pass

    # ---------- UI automator ----------
    def ui_xml(self, timeout=15):
        path = "/sdcard/lepao_studio_ui.xml"
        last = None
        for _ in range(2):
            try:
                out = self.client.adb_shell("uiautomator", "dump", "--compressed", path)
                if "dumped to" not in (out or ""):
                    last = RuntimeError("界面尚未稳定，无法读取控件")
                    time.sleep(0.7)
                    continue
                xml = self.client.adb_shell("cat", path)
                if xml and "<hierarchy" in xml:
                    return xml
            except Exception as exc:
                last = exc
                time.sleep(0.7)
        raise last or RuntimeError("无法读取界面控件")

    @staticmethod
    def parse_nodes(xml):
        nodes = []
        try:
            root = ET.fromstring(xml)
        except Exception:
            return nodes
        for n in root.iter("node"):
            bounds = n.get("bounds", "")
            m = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", bounds)
            if not m:
                continue
            x1, y1, x2, y2 = map(int, m.groups())
            nodes.append({
                "text": (n.get("text") or "").strip(),
                "desc": (n.get("content-desc") or "").strip(),
                "rid": n.get("resource-id") or "",
                "cls": n.get("class") or "",
                "package": n.get("package") or "",
                "clickable": n.get("clickable") == "true",
                "checked": n.get("checked") == "true",
                "bounds": (x1, y1, x2, y2),
                "center": ((x1 + x2) // 2, (y1 + y2) // 2),
            })
        return nodes

    def ui_nodes(self):
        return self.parse_nodes(self.ui_xml())

    def find_node(self, texts, nodes=None, exact=False, prefer_clickable=True):
        if isinstance(texts, str):
            texts = [texts]
        if nodes is None:
            nodes = self.ui_nodes()
        matches = []
        for n in nodes:
            for label in (n["text"], n["desc"]):
                if not label:
                    continue
                matched = label in texts if exact else any(t in label for t in texts)
                if matched:
                    matches.append(n)
                    break
        if not matches:
            return None
        if prefer_clickable:
            clickable = [n for n in matches if n["clickable"]]
            if clickable:
                return clickable[0]
            # Some Flutter/custom views only expose text leaves; choose the
            # smallest box, whose center is inside the visible label button.
            matches.sort(key=lambda n: (n["bounds"][2] - n["bounds"][0]) * (n["bounds"][3] - n["bounds"][1]))
        return matches[0]

    def find_by_rid(self, suffix, nodes=None):
        if nodes is None:
            nodes = self.ui_nodes()
        for n in nodes:
            if n["rid"].endswith(suffix):
                return n
        return None

    def tap(self, x, y):
        self.adb("shell", "input", "tap", str(int(x)), str(int(y)), timeout=8)

    def swipe(self, x1, y1, x2, y2, ms=350):
        self.adb("shell", "input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(int(ms)), timeout=10)

    def long_press(self, x, y, ms=2500):
        self.swipe(x, y, x, y, ms)

    def key_back(self):
        self.adb("shell", "input", "keyevent", "4", timeout=8)

    def screen_size(self):
        try:
            out = self.adb("shell", "wm", "size", timeout=8).stdout or ""
            m = re.search(r"Override size:\s*(\d+)x(\d+)", out) or re.search(r"Physical size:\s*(\d+)x(\d+)", out)
            return (int(m.group(1)), int(m.group(2))) if m else (1080, 1920)
        except Exception:
            return (1080, 1920)

    def tap_text(self, *texts, exact=False, timeout=15):
        nodes = self.ui_nodes()
        node = self.find_node(list(texts), nodes, exact=exact)
        if not node:
            return False
        x, y = node["center"]
        self.tap(x, y)
        return True

    # ---------- app control ----------
    def top_activity(self):
        try:
            out = self.client.adb_shell("dumpsys", "activity", "activities")
            m = re.search(r"topResumedActivity=ActivityRecord\{\S+\s+\S+\s+([^\s]+)", out)
            if m:
                return m.group(1)
            m = re.search(r"mResumedActivity: ActivityRecord\{\S+\s+\S+\s+([^\s]+)", out)
            return m.group(1) if m else ""
        except Exception:
            return ""

    def bring_lepao(self, log=None):
        log = log or self.log
        if not self.package_installed(PACKAGE):
            raise RuntimeError("目标实例尚未安装步道乐跑")
        if PACKAGE not in self.top_activity():
            self.adb("shell", "am", "start", "-n", PACKAGE + "/.activities.splash.SplashActivity", timeout=12)
            time.sleep(2.2)
        # First-run privacy consent, guide pages and possible splash skip.
        for _ in range(8):
            top = self.top_activity()
            if any(k in top for k in ("LoginHomeActivity", "MainActivity", "MapRunActivity", "GuideActivity")):
                break
            time.sleep(1.0)
        guide_swipes = 0
        for _ in range(10):
            top = self.top_activity()
            if "MainActivity" in top or "LoginHomeActivity" in top:
                break
            try:
                nodes = self.ui_nodes()
            except Exception:
                nodes = []
            if self.find_node(["同意并使用"], nodes, exact=True):
                self.tap_text("同意并使用", exact=True)
                time.sleep(1.5)
                continue
            if self.find_node(["立即体验"], nodes, exact=True):
                self.tap_text("立即体验", exact=True)
                time.sleep(2.0)
                continue
            if self.find_node(["同意"], nodes, exact=True):
                self.tap_text("同意", exact=True)
                time.sleep(1.2)
                continue
            if "GuideActivity" in top:
                w, h = self.screen_size()
                # GuideActivity is a custom view with no accessible text.
                # Swipe through the onboarding pages, then tap the bottom
                # "立即体验" button on the last page (verified 1080x1920 layout).
                if guide_swipes < 3:
                    self.swipe(int(w * 0.86), int(h * 0.74), int(w * 0.14), int(h * 0.74), 300)
                    guide_swipes += 1
                    time.sleep(0.8)
                else:
                    self.tap(int(w * 0.50), int(h * 0.885))
                    guide_swipes += 1
                    time.sleep(2.0)
                continue
            time.sleep(1.0)
        top = self.top_activity()
        if "LoginHomeActivity" in top:
            return "login"
        if "MainActivity" in top:
            return "main"
        if "MapRunActivity" in top:
            return "run"
        return top or "unknown"

    def open_lepao_login(self, log=None):
        """Navigate Lepao to its login sheet and open the login page."""
        log = log or self.log
        state = self.bring_lepao(log)
        if state == "login":
            return True
        if state == "run":
            raise RuntimeError("乐跑正在记录页，请先结束当前记录")
        if state == "main":
            # Logged-in users skip the login sheet; login was already completed.
            try:
                node = self.find_node(["点击登录"])
            except Exception:
                node = None
            if not node:
                return False
            self.tap(*node["center"])
            time.sleep(1.6)
            return "LoginHomeActivity" in self.top_activity()
        return False

    def tap_login_provider(self, provider):
        w, h = self.screen_size()
        checked = False
        cb = None
        for attempt in range(3):
            nodes = self.ui_nodes()
            cb = self.find_by_rid("cb_protocol", nodes)
            if cb and cb.get("checked"):
                checked = True
                break
            if cb:
                self.tap(*cb["center"])
            else:
                # Fallback for the 1080x1920 layout; the checkbox sits left of
                # the agreement label near the bottom edge.
                self.tap(int(round(w * 0.200)), int(round(h * 0.944)))
            time.sleep(0.75)
        nodes = self.ui_nodes()
        cb = self.find_by_rid("cb_protocol", nodes)
        if cb and cb.get("checked"):
            checked = True
        if not checked:
            raise RuntimeError("未能勾选登录页的用户协议与隐私政策，请在右侧画面手动勾选后重试")
        container = self.find_by_rid("rl_login_wx" if provider == "wechat" else "rl_login_qq", nodes)
        if container:
            self.tap(*container["center"])
        else:
            label = "微信登录" if provider == "wechat" else "QQ登录"
            node = self.find_node([label], nodes)
            if node:
                self.tap(*node["center"])
            else:
                self.tap(int(w * 0.5), int(h * (0.710 if provider == "wechat" else 0.782)))
        time.sleep(2.0)

    def wechat_to_qr(self, log=None, stop_event=None):
        """Walk from WeChat's welcome pages to the tablet QR login page."""
        log = log or self.log
        last = ""
        for _ in range(14):
            if stop_event is not None and stop_event.is_set():
                return "cancelled"
            top = self.top_activity()
            if "LoginAsExDeviceUI" in top:
                return "qr_ready"
            if "SimpleLoginUI" in top:
                # A password page belongs to an OAuth request. Leave it and
                # reopen WeChat directly (wechat_open_qr already force-stopped).
                self.key_back()
                time.sleep(1.0)
                continue
            if "LoginSelectUI" in top:
                if self.tap_text("作为平板使用", exact=True):
                    time.sleep(1.5)
                    continue
            try:
                nodes = self.ui_nodes()
            except Exception:
                nodes = []
            texts = [n["text"] for n in nodes if n["text"]]
            joined = " | ".join(texts)
            if any("扫码登录" in t for t in texts):
                return "qr_ready"
            if any("作为平板使用" in t for t in texts):
                self.tap_text("作为平板使用", exact=True)
                time.sleep(1.5)
                continue
            # WeChat welcome page: big 登录 button next to 注册.
            node_login = self.find_node(["登录"], nodes, exact=True)
            node_reg = self.find_node(["注册"], nodes, exact=True)
            if node_login and node_reg:
                self.tap(*node_login["center"])
                time.sleep(2.0)
                continue
            if "MobileInputUI" in top:
                self.key_back()
                time.sleep(1.0)
                continue
            if "LauncherUI" in top and not any("登录" in t for t in texts):
                return "wechat_logged_in"
            if top.startswith(WECHAT) and any(t in texts for t in ("通讯录", "发现")) and not any("注册" in t for t in texts):
                return "wechat_logged_in"
            if joined != last:
                last = joined
                log("微信页面：%s" % (top.split("/")[-1] or top))
            time.sleep(1.2)
        return "unknown"

    def wechat_open_qr(self, log=None, stop_event=None):
        """Launch Android WeChat directly and reach its tablet QR login page.

        WeChat OAuth started from Lepao shows a password page when WeChat is
        not logged in yet, so the reliable order is: log WeChat in first via
        its own QR page, then trigger Lepao's WeChat authorization.
        """
        log = log or self.log
        if not self.package_installed(WECHAT):
            raise RuntimeError("目标实例尚未安装微信，请先到总览页一键补齐环境")
        self.adb("shell", "am", "force-stop", WECHAT, timeout=8)
        time.sleep(0.8)
        self.adb("shell", "monkey", "-p", WECHAT, "-c", "android.intent.category.LAUNCHER", "1", timeout=12)
        time.sleep(2.8)
        return self.wechat_to_qr(log, stop_event)

    def oauth_wechat_lepao(self, log=None):
        """With WeChat already logged in, start Lepao's WeChat authorization."""
        log = log or self.log
        state = self.bring_lepao(log)
        if state == "run":
            raise RuntimeError("乐跑正在记录页，请先结束当前记录")
        if state == "main":
            try:
                node = self.find_node(["点击登录"])
            except Exception:
                node = None
            if not node:
                return "already_logged_in"
            self.tap(*node["center"])
            time.sleep(1.8)
        if "LoginHomeActivity" not in self.top_activity():
            raise RuntimeError("未能打开步道乐跑登录页（当前：%s）" % (self.top_activity() or "未知"))
        last_err = None
        for attempt in range(2):
            try:
                self.tap_login_provider("wechat")
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.0)
        if last_err:
            raise last_err
        # OAuth hand-off can take several seconds on a freshly installed
        # WeChat; poll instead of declaring failure after a fixed short wait.
        deadline = time.monotonic() + 9.0
        top = self.top_activity()
        while time.monotonic() < deadline and "LoginHomeActivity" in top:
            time.sleep(0.5)
            top = self.top_activity()
        if "LoginHomeActivity" in top:
            raise RuntimeError("微信登录按钮未跳转，请在右侧画面中手动点击")
        if WECHAT in top:
            return "oauth_opened"
        if "MainActivity" in top:
            return "authorized"
        return "app_page"

    def wechat_logged_in_top(self, top=None):
        """Return True when WeChat's foreground page looks like the logged-in main UI."""
        top = top if top is not None else self.top_activity()
        if not top.startswith(WECHAT):
            return False
        login_pages = ("LoginAsExDeviceUI", "LoginSelectUI", "WelcomeActivity", "MobileInputUI",
                       "SimpleLoginUI", "LoginUI", "AuthUI", "RegByMobile")
        if any(k in top for k in login_pages):
            return False
        if "LauncherUI" in top or "MMMsgUI" in top or "ChattingUI" in top or "FindMoreUI" in top:
            return True
        # Unknown WeChat sub-activity: verify the main tabs are present.
        try:
            texts = [n["text"] for n in self.ui_nodes() if n["text"]]
            if any(t in texts for t in ("通讯录", "发现")) and not any(t in texts for t in ("作为平板使用", "用手机微信扫码登录", "注册")):
                return True
        except Exception:
            pass
        return False

    def prepare_wechat_login(self, log=None, stop_event=None):
        """Compatibility alias: ensure WeChat QR login page is open."""
        return self.wechat_open_qr(log, stop_event)

    def prepare_qq_login(self, log=None):
        """Open Lepao's login sheet and choose QQ (requires Android QQ in the instance)."""
        log = log or self.log
        if not self.package_installed(QQ):
            raise RuntimeError("目标实例尚未安装 QQ。可先使用微信登录，或在模拟器中安装手机 QQ 后重试")
        state = self.bring_lepao(log)
        if state == "main":
            try:
                node = self.find_node(["点击登录"])
            except Exception:
                node = None
            if not node:
                return "already_logged_in"
            self.tap(*node["center"])
            time.sleep(1.6)
        if "LoginHomeActivity" not in self.top_activity():
            raise RuntimeError("未能打开步道乐跑登录页（当前：%s）" % (self.top_activity() or "未知"))
        self.tap_login_provider("qq")
        time.sleep(2.0)
        if QQ in self.top_activity():
            return "qq_opened"
        if "LoginHomeActivity" in self.top_activity():
            raise RuntimeError("QQ 登录按钮未跳转，请查看右侧画面后手动操作")
        return self.top_activity() or "unknown"

    def app_health(self):
        info = {"connected": bool(self.client), "vm_index": None, "android": None, "app_version": None,
                "wechat": False, "gps": False, "qq": False}
        if not self.client:
            return info
        try:
            d = self.client.device_info()
            info.update({
                "vm_index": self.client.vm_index, "android": d.get("android"),
                "app_version": d.get("app_version"), "gps": d.get("location_enabled"),
                "wechat": self.package_installed(WECHAT), "qq": self.package_installed(QQ),
            })
        except Exception:
            pass
        return info
