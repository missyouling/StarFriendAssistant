"""服务端设备层：Linux 下的 hdc 客户端封装，接口与桌面版 app.Device 对齐。

桌面版的 tkinter / PySide6 / WOL 悬浮窗相关能力在这里不实现（网页端用不到），
FarmRunner 需要的截图、点击、滑动、OCR、前台窗口判断都保留。
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path

from PIL import Image

from page_positions import REFERENCE_SIZE, PagePositions, map_point

STAR_BUNDLE = "com.atomicservice.6917586830203553346"
VIRTUAL = (852, 1920)


class DeviceNotReady(RuntimeError):
    pass


class Device:
    def __init__(self, hdc: str, ocr: str, address: str, data_dir: Path, log=None,
                 bundle: str = STAR_BUNDLE):
        self.hdc = hdc
        self.ocr = ocr
        self.address = (address or "").strip()
        self.data = Path(data_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        self.log = log
        self.device = None
        self.screen_size = None
        self.bundle = bundle
        self.garden_capture = None
        self.last_screenshot_timing = None
        self._page_positions = {}

    # ---------- 基础 ----------
    def command(self, *args, timeout=25, check_output=True):
        cmd = [self.hdc]
        if self.device:
            cmd += ["-t", self.device]
        p = subprocess.run(cmd + list(args), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        output = "\n".join(x for x in (p.stdout, p.stderr) if x).strip()
        if check_output and re.search(r"\b(fail(?:ed)?|error)\b", re.sub("No Error", "", output, flags=re.I), re.I):
            raise RuntimeError(output or "HDC 命令失败")
        return output

    def connect(self):
        self.device = None
        self.screen_size = None
        self._page_positions.clear()
        if not self.address:
            raise DeviceNotReady("没有配置设备地址")
        if not re.fullmatch(r"[A-Za-z0-9._-]+:\d{1,5}", self.address):
            raise DeviceNotReady(f"设备地址格式不对：{self.address}")
        out = self.command("tconn", self.address, timeout=30)
        if "Connect OK" not in out and "connected" not in out.lower():
            raise DeviceNotReady(f"hdc tconn 失败：{out}")
        targets = [x.strip() for x in self.command("list", "targets").splitlines()
                   if x.strip() and "[Empty]" not in x]
        if self.address not in targets:
            raise DeviceNotReady(f"目标 {self.address} 不在设备列表：{targets}")
        self.device = self.address
        image = self.screenshot("connection", raw=True)
        self.set_screen_size(image.size)
        return self.device

    def set_screen_size(self, size):
        if size[0] >= size[1]:
            raise DeviceNotReady(f"截图 {size[0]}×{size[1]}，请保持手机竖屏")
        if self.screen_size is not None and self.screen_size != size:
            raise DeviceNotReady(f"屏幕尺寸变化 {self.screen_size} → {size}")
        self.screen_size = size

    def page_positions(self, page):
        if not self.device or not self.screen_size:
            raise DeviceNotReady("尚未连接设备")
        if page not in self._page_positions:
            self._page_positions[page] = PagePositions(
                self.data, self.device, self.screen_size, page,
                log=None if page == "farm_seedbar" else self.log)
        return self._page_positions[page]

    def phone_point(self, point):
        return map_point(point, VIRTUAL, self.screen_size or REFERENCE_SIZE)

    # ---------- 输入 ----------
    def click(self, x, y):
        self.command("shell", "uitest", "uiInput", "click", str(int(x)), str(int(y)))

    def swipe(self, start, end, speed, reference=None):
        self.command("shell", "uitest", "uiInput", "swipe",
                     str(int(start[0])), str(int(start[1])), str(int(end[0])), str(int(end[1])), str(int(speed)))

    def garden_input(self, points, *args, **kwargs):
        return self.command(*args, **kwargs)

    # ---------- 截图 / OCR ----------
    def screenshot(self, label="shot", *, raw=False):
        started = time.perf_counter()
        remote = "/data/local/tmp/sfa_shot.jpeg"
        local = self.data / (label + ".jpg")
        self.command("shell", "snapshot_display", "-f", remote, timeout=30)
        captured = time.perf_counter()
        self.command("file", "recv", remote, str(local), timeout=60)
        with Image.open(local) as im:
            self.set_screen_size(im.size)
            image = im.convert("RGB")
        self.last_screenshot_timing = (
            f"截图 {(captured - started) * 1000:.0f}ms / 传回 {(time.perf_counter() - captured) * 1000:.0f}ms")
        return image

    def recognize(self, im, name, language="eng", psm="6", whitelist=None, *, tsv=False):
        path = self.data / (name + ".png")
        im.save(path)
        args = [self.ocr, str(path), "stdout", "-l", language, "--psm", str(psm)]
        if whitelist:
            args += ["-c", "tessedit_char_whitelist=" + whitelist]
        if tsv:
            args.append("tsv")
        env = os.environ.copy()
        tessdata = Path(self.ocr).resolve().parent / "tessdata"
        if tessdata.is_dir():
            env["TESSDATA_PREFIX"] = str(tessdata)
        p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60, env=env)
        if p.returncode:
            raise RuntimeError("OCR 失败：" + (p.stderr or p.stdout or "无详情"))
        return p.stdout or ""

    # ---------- 前台窗口 ----------
    def window_layout(self):
        result = self.command("shell", "uitest", "dumpLayout")
        match = re.search(r"DumpLayout saved to:\s*(/[^\s]+\.json)", result)
        if not match:
            raise RuntimeError("无法获取前台窗口信息")
        raw = self.command("shell", "cat", match.group(1), check_output=False)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError("前台窗口信息格式不正确")
        return data

    @staticmethod
    def layout_nodes(node):
        if not isinstance(node, dict):
            return
        yield node
        for child in node.get("children") or []:
            yield from Device.layout_nodes(child)

    @staticmethod
    def node_box(attrs):
        match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", str(attrs.get("bounds", "")))
        return tuple(map(int, match.groups())) if match else None

    def foreground_bundles(self):
        data = self.window_layout()
        found = set()

        def visit(node):
            if not isinstance(node, dict):
                return
            attrs = node.get("attributes") or {}
            if (str(attrs.get("type", "")).lower() == "root"
                    and str(attrs.get("focused", "")).lower() == "true"
                    and str(attrs.get("visible", "true")).lower() != "false"
                    and attrs.get("bundleName")):
                found.add(str(attrs["bundleName"]))
            for child in node.get("children") or []:
                visit(child)

        visit(data)
        if not found:
            raise RuntimeError("无法确认前台应用，可能在锁屏或系统弹窗")
        return found

    def start_star_service(self):
        return self.command("shell", "aa", "start", "-a", "EntryAbility", "-b", self.bundle)

    def desktop_star_card(self):
        return None  # 网页端不做桌面卡片点击，交由元服务自身启动

    def set_overlay_visibility(self, visible):
        return "web-mode"  # 网页端不控制悬浮窗

    def reconnect_expected(self, expected):
        actual = self.connect()
        if actual != expected:
            raise ConnectionError(f"设备变化：期望 {expected}，实际 {actual}")
        return actual

    def check_connection(self, target, timeout=10):
        if not target:
            raise ValueError("未确认探测目标")
        old = self.device
        self.device = target
        try:
            out = self.command("shell", "echo", "sfa-online", timeout=timeout)
        finally:
            self.device = old
        if "sfa-online" not in out:
            raise ConnectionError(out or "设备未响应")
        return True



