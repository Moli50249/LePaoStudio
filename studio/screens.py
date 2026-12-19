"""Read-only LePao screen-state detection (from budao-lepao-assistant, MIT)."""
import re
import threading
import xml.etree.ElementTree as ET

PACKAGE = "com.lptiyu.tanke"


def resumed_activity(dump):
    """Accept short/full component names and lifecycle formatting variations."""
    found = (None, "")
    for block in re.split(r"(?m)^\s*ACTIVITY\s+", dump)[1:]:
        match = re.match(r"([^/\s]+)/(\S+)", block)
        resumed = re.search(r"\bmResumed\s*=\s*(true|false)", block)
        stopped = re.search(r"\bmStopped\s*=\s*(true|false)", block)
        if not match or not resumed or resumed[1] != "true" or not stopped or stopped[1] != "false":
            continue
        component = match[2]
        if component.startswith(PACKAGE + "."):
            component = component[len(PACKAGE):]
        found = (component, block) if match[1] == PACKAGE else (None, "")
    return found


def classify_run_views(block):
    """Running has a visible pause bar and a GONE stop bar; paused has both visible."""
    states = {}
    ancestors = []
    for line in block.splitlines():
        match = re.match(r"(\s*)[\w.$]+\{\S+ ([VIG])\S* .*", line)
        if not match:
            continue
        depth, visible = len(match[1]), match[2] == "V"
        while ancestors and ancestors[-1][0] >= depth:
            ancestors.pop()
        visible = visible and all(v for _, v in ancestors)
        ancestors.append((depth, visible))
        rid = re.search(r"(?:app|com\.lptiyu\.tanke):id/(\w+)", line)
        if rid:
            states[rid[1]] = (match[2], visible)
            if "countdown" in rid[1].lower().replace("_", "") and visible:
                return "unknown"
    control = states.get("tv_start_pause_continue_run")
    stop = states.get("tv_stoprun")
    if control and control[1] and stop:
        if stop[1]:
            return "paused"
        if stop[0] == "G":
            back = states.get("img_back")
            if back and back[1]:
                return "idle"
            return "running"
    return "unknown"


def classify_screen(xml, activity, services=""):
    if activity not in (".activities.main.MainActivity", ".activities.school_run.MapRunActivity"):
        return "unknown"
    root = ET.fromstring(xml)
    nodes = [n for n in root.iter("node") if n.get("package") == PACKAGE
             and n.get("enabled", "true") == "true"]
    if any("countdown" in n.get("resource-id", "").lower()
           and n.get("text", "").strip() in {"1", "2", "3", "GO", "Go"} for n in nodes):
        return "unknown"
    controls = [n for n in nodes if n.get("resource-id") == PACKAGE + ":id/tv_start_pause_continue_run"]
    labels = {re.sub(r"\s+", "", n.get(k, "")) for n in controls for k in ("text", "content-desc")}
    if labels & {"继续跑", "继续跑步", "继续运动", "继续乐跑", "继续"}:
        return "paused"
    if labels & {"长按暂停", "暂停", "暂停跑步", "暂停运动", "暂停乐跑"}:
        return "running"
    if any(n.get("resource-id") == PACKAGE + ":id/tv_enterRun"
           and n.get("text") == "开始乐跑" for n in nodes) and "com.lptiyu.tanke/.services.RunService" not in services and "com.lptiyu.tanke/com.lptiyu.tanke.services.RunService" not in services:
        return "idle"
    return "unknown"


class ScreenObserver:
    def __init__(self, client):
        self.client = client
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            dump = self.client.adb_shell("dumpsys", "activity", "top")
            activity, active_block = resumed_activity(dump)
            if activity not in (".activities.main.MainActivity", ".activities.school_run.MapRunActivity"):
                return "unknown"
            if activity == ".activities.school_run.MapRunActivity":
                state = classify_run_views(active_block)
                if state == "idle":
                    services = self.client.adb_shell("dumpsys", "activity", "services", PACKAGE)
                    if ".services.RunService" in services:
                        return "unknown"
                return state
            path = "/sdcard/lepao_studio_watch.xml"
            result = self.client.adb_shell("uiautomator", "dump", path)
            if "dumped to" not in result:
                raise RuntimeError("暂时无法读取乐跑界面")
            xml = self.client.adb_shell("cat", path)
            services = self.client.adb_shell("dumpsys", "activity", "services", PACKAGE)
            return classify_screen(xml, activity, services)
