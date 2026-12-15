"""服务端设备层：Linux 下的 hdc 客户端封装，接口与桌面版 app.Device 对齐。

桌面版的 tkinter / PySide6 / WOL 悬浮窗相关能力在这里不实现（网页端用不到），
FarmRunner 需要的截图、点击、滑动、OCR、前台窗口判断都保留。
"""
import contextlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image

from page_positions import REFERENCE_SIZE, PagePositions, map_point

STAR_BUNDLE = "com.atomicservice.6917586830203553346"
VIRTUAL = (852, 1920)

# OCR 是纯 CPU 活，几十个任务同时跑会互相抢核；正常情况下 4 个并发就够了。
OCR_SLOTS = threading.BoundedSemaphore(int(os.environ.get("SFA_OCR_WORKERS", "4")))


class DeviceNotReady(RuntimeError):
    pass


class Device:
    WOL_REMOTE_PORT = 18766  # 手机端 WOL 通知桥监听 127.0.0.1:18766，本机端口按用户错开

    def __init__(self, hdc: str, ocr: str, address: str, data_dir: Path, log=None,
                 bundle: str = STAR_BUNDLE, env: dict | None = None, lock=None, tag: str = "",
                 wol_port: int = 28766, endpoint=None):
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
        # 每个用户一个独立 hdc server：env 里带 OHOS_HDC_SERVER_PORT，lock 保证
        # 同一用户的命令串行（任务线程 + 保活线程 + 网页截图预览会并发调 hdc）
        self.env = env
        self.lock = lock or contextlib.nullcontext()
        self.tag = tag
        self.wol_port = wol_port
        self.endpoint = endpoint

    # ---------- 基础 ----------
    @staticmethod
    def _transport_lost(text: str) -> bool:
        """只认「目标/会话丢了」这类错误，别把普通业务报错当成断线。"""
        low = (text or "").lower()
        return any(key in low for key in (
            "need connect-key", "device not founded", "device not found",
            "connect failed", "send isdead", "[empty]"))

    def command(self, *args, timeout=25, check_output=True):
        cmd = [self.hdc]
        if self.device:
            cmd += ["-t", self.device]
        # hdc server 被空闲回收或异常退出时，命令会直接报 need connect-key。
        # 每次命令前做一次轻量探活，server 不在就原地拉起，避免整轮任务被拖死。
        if self.endpoint is not None:
            try:
                if not self.endpoint.alive():
                    self.endpoint.ensure_server()
            except Exception:
                pass
        with self.lock:
            try:
                p = subprocess.run(cmd + list(args), capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=timeout,
                                   env=self.env)
            except subprocess.TimeoutExpired:
                # 命令都超时了，目标大概率已经不健康；让上层走重连。
                self.device = None
                raise
        output = "\n".join(x for x in (p.stdout, p.stderr) if x).strip()
        if self._transport_lost(output):
            # 目标已经不可用：清掉 -t，下一次调用从 list targets 重新开始。
            # 不要在这里自动重连，交给上层决定重试节奏。
            self.device = None
        if check_output and re.search(r"\b(fail(?:ed)?|error)\b", re.sub("No Error", "", output, flags=re.I), re.I):
            raise RuntimeError(output or "HDC 命令失败")
        return output

    def connect(self, *, snapshot=True):
        self.device = None
        self.screen_size = None
        self._page_positions.clear()
        self.auto_wake_on_dark = False   # 熄屏托管时由截图自动纠偏
        self._dark_hits = 0
        if not self.address:
            raise DeviceNotReady("没有配置设备地址")
        if not re.fullmatch(r"[A-Za-z0-9._-]+:\d{1,5}", self.address):
            raise DeviceNotReady(f"设备地址格式不对：{self.address}")
        if self.endpoint is not None:
            try:
                self.endpoint.ensure_server()
            except Exception:
                pass
        last_out = ""
        for attempt in range(2):
            out = self.command("tconn", self.address, timeout=20, check_output=False)
            # 全新 hdc server 上的第一次 tconn 经常先回 [Fail]Connect failed，
            # 但连接其实正在建立（随后 shell 就通了），所以不能只看这一句。
            if "connect ok" not in out.lower() and "target is connected" not in out.lower():
                # 长等待后 hdc server 是冷的，握手要十几秒，8 秒不够会误报 [Empty]
                out = self._wait_target(12.0) or out
            targets = [x.strip() for x in self.command("list", "targets", check_output=False).splitlines()
                       if x.strip() and "[Empty]" not in x]
            if self.address in targets:
                self.device = self.address
                if snapshot:
                    try:
                        # 只查状态/建转发时不需要截图，省一次 300KB 级别的传输
                        image = self.screenshot("connection", raw=True)
                        self.set_screen_size(image.size)
                    except Exception:
                        self.device = None
                        raise
                return self.device
            last_out = out or "未发现设备"
            if attempt == 0 and self.endpoint is not None:
                # 旧 server 里可能留着半死的 target：重启一次通道再试，
                # 比重连十几次都回 [Empty] 有效。
                if self.log:
                    self.log("hdc 目标未就绪，重置本账号通道后重试。")
                self.endpoint.restart()
                continue
            break
        raise DeviceNotReady(f"hdc tconn 失败：{last_out}")

    def reset_link(self, *, restart_server: bool = False) -> None:
        """丢掉当前 target；需要时连本账号 hdc server 一起重启。"""
        self.device = None
        self.screen_size = None
        self._page_positions.clear()
        if restart_server and self.endpoint is not None:
            try:
                self.endpoint.restart()
            except Exception:
                pass

    def _wait_target(self, deadline_s: float) -> str:
        """反复看 list targets，等设备出现在本用户自己的 server 里。"""
        end = time.time() + deadline_s
        out = ""
        while time.time() < end:
            out = self.command("list", "targets", timeout=10, check_output=False)
            if self.address in out:
                return out
            time.sleep(0.4)
        return out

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
        remote = "/data/local/tmp/sfa_shot%s.jpeg" % (self.tag or "")
        local = self.data / (label + ".jpg")
        captured = time.perf_counter()
        image = None
        last_exc = None
        # file recv 偶发只拿到半截文件（设备忙/传输被掐），重拍一次即可，
        # 不能让一张坏图把整个连接和 WOL 状态打成异常。
        for attempt in range(3):
            self.command("shell", "snapshot_display", "-f", remote, timeout=30)
            captured = time.perf_counter()
            if local.exists():
                local.unlink()
            self.command("file", "recv", remote, str(local), timeout=60)
            try:
                with Image.open(local) as im:
                    self.set_screen_size(im.size)
                    image = im.convert("RGB")
                break
            except Exception as exc:
                last_exc = exc
                time.sleep(0.6 if attempt < 2 else 0)
        if image is None:
            raise RuntimeError(f"截图文件损坏：{last_exc}")
        # 熄屏托管下画面正常是亮的；连续两帧全黑说明系统真的睡了，自动唤醒兜底
        mean = sum(image.convert("L").resize((16, 16)).tobytes()) / 256
        self.last_dark = mean < 4
        self._dark_hits = self._dark_hits + 1 if self.last_dark else 0
        if self._dark_hits >= 2 and self.auto_wake_on_dark:
            self._dark_hits = 0
            try:
                self.command("shell", "power-shell", "wakeup", timeout=15, check_output=False)
                self.log("截图全黑，已自动唤醒屏幕（本次任务暂停熄屏托管）")
            except Exception:
                pass
            self.auto_wake_on_dark = False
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
        with OCR_SLOTS:
            p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=60, env=env)
        if p.returncode:
            raise RuntimeError("OCR 失败：" + (p.stderr or p.stdout or "无详情"))
        return p.stdout or ""
        # ---------- 前台窗口 ----------
    def window_layout(self):
        result = self.command("shell", "uitest", "dumpLayout")
        match = re.search(r"DumpLayout saved to:?\s*(/[^\s]+\.json)", result)
        if not match:
            raise RuntimeError("无法获取前台窗口信息")
        raw = self.command("shell", "cat", match.group(1), check_output=False)
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("前台窗口信息无法解析") from exc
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

    # 与桌面版 app.py 对齐：鸿蒙的焦点信息挂在 WindowScene 上，根节点本身可能
    # focused=false、也不带 bundleName，只看 root 节点会永远判不出前台。
    def focused_sceneboard_roots(self, data, marker):
        roots = []
        for node in data.get("children") or []:
            attrs = node.get("attributes") or {}
            if (attrs.get("type") != "WindowScene" or attrs.get("bundleName") != "com.ohos.sceneboard"
                    or str(attrs.get("focused", "")).lower() != "true"
                    or str(attrs.get("visible", "true")).lower() == "false"):
                continue
            if any(attrs2.get("id") == marker and str(attrs2.get("visible", "true")).lower() != "false"
                   for attrs2 in (n.get("attributes") or {} for n in Device.layout_nodes(node))):
                roots.append(node)
        return roots

    def focused_desktop_roots(self, data):
        return self.focused_sceneboard_roots(data, "SCBDesktop_Flex_Desktop")

    @staticmethod
    def _focused_scene_bundles(data):
        """取当前有焦点、且属于真实应用的 WindowScene 的 bundleName。"""
        found = set()
        for node in data.get("children") or []:
            attrs = node.get("attributes") or {}
            bundle = attrs.get("bundleName")
            if (attrs.get("type") == "WindowScene" and bundle
                    and bundle != "com.ohos.sceneboard"
                    and str(attrs.get("focused", "")).lower() == "true"
                    and str(attrs.get("visible", "true")).lower() != "false"):
                found.add(str(bundle))
        return found

    def foreground_bundles(self):
        from farm import FarmDeviceLocked

        try:
            return self._foreground_once()
        except FarmDeviceLocked:
            # 手机黑屏/锁屏时读不到前台：短暂点亮并上滑一次，未设锁屏密码时可直接进桌面。
            # 设了密码的话会停在密码界面，第二次仍判锁屏，由上层提示用户手动解锁。
            self._wake_and_unlock()
            return self._foreground_once()

    def is_locked(self):
        """锁屏判定：只返回真实结果；读不到界面时抛 DeviceNotReady。

        旧实现把任何异常都当成「锁屏」，链路一断 watchdog 就每 10 秒报一次
        「屏幕被系统关掉」，还会重复发无效的 wakeup。把「读不到」和「锁屏」
        分开，才不会在断线时制造假日志和无效唤醒。
        """
        try:
            data = self.window_layout()
        except Exception as exc:
            raise DeviceNotReady(f"无法读取手机界面：{exc}") from exc
        return bool(self.focused_sceneboard_roots(data, "ScreenLockRootComponent"))

    def ensure_awake(self):
        """执行期把屏幕保持在解锁状态。

        返回 True 仅表示这次真的检测到锁屏并执行了唤醒；断线、截图失败、
        无法读取界面都返回 False，让 watchdog 安静等待重连，而不是刷假日志。
        """
        try:
            if self.is_locked():
                return self._wake_and_unlock()
            # 没锁屏也要续一次息屏超时，并轻点一次 wakeup：部分鸿蒙机型
            # 只改 timeout 不会重置已经开始的息屏计时。
            self.command("shell", "power-shell", "wakeup", timeout=15, check_output=False)
            self.command("shell", "power-shell", "timeout", "-o", "1800000",
                         timeout=15, check_output=True)
        except Exception:
            return False
        return False

    def _wake_and_unlock(self) -> bool:
        """唤醒并上滑解锁；返回解锁后是否真的离开了锁屏。"""
        try:
            self.command("shell", "power-shell", "wakeup", timeout=15, check_output=False)
            time.sleep(0.8)
            width, height = self.screen_size or (1280, 2832)
            self.command("shell", "uitest", "uiInput", "swipe",
                         str(width // 2), str(int(height * 0.86)),
                         str(width // 2), str(int(height * 0.45)), "300",
                         timeout=20, check_output=False)
            time.sleep(0.8)
            try:
                return not self.is_locked()
            except Exception:
                return False
        except Exception:
            return False

    def _foreground_once(self):
        from farm import FarmDeviceLocked

        data = self.window_layout()
        if self.focused_sceneboard_roots(data, "ScreenLockRootComponent"):
            raise FarmDeviceLocked()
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
        found |= self._focused_scene_bundles(data)
        if self.focused_desktop_roots(data):
            found.add("com.ohos.sceneboard.desktop")
        if not found:
            raise RuntimeError("无法确认前台应用，可能在锁屏或系统弹窗")
        return found

    def start_star_service(self):
        from farm import FarmDeviceLocked

        try:
            return self.command("shell", "aa", "start", "-a", "EntryAbility", "-b", self.bundle)
        except RuntimeError as exc:
            # 与桌面版一致：10106102 表示设备锁屏，交给上层的补救流程处理。
            if re.search(r"\b10106102\b", str(exc)):
                raise FarmDeviceLocked(10106102) from exc
            raise

    def desktop_star_card(self):
        """桌面卡片兜底：元服务拉不起来时，点手机桌面上的星空卡片。

        与桌面版 app.Device.desktop_star_card 同一套判定：卡片节点 id 以
        FormStackView_<bundle>_ 开头，尺寸要够大，且只允许唯一一张。
        """
        data = self.window_layout()
        roots = self.focused_desktop_roots(data)
        if len(roots) != 1:
            raise RuntimeError("当前不是可确认的手机桌面，不能点击星空卡片")
        cards = []
        width, height = self.screen_size or VIRTUAL
        for node in self.layout_nodes(roots[0]):
            attrs = node.get("attributes") or {}
            if (not str(attrs.get("id", "")).startswith("FormStackView_" + self.bundle + "_")
                    or str(attrs.get("visible", "true")).lower() == "false"):
                continue
            box = self.node_box(attrs)
            if box is None:
                continue
            x1, y1, x2, y2 = box
            if (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height
                    and x2 - x1 >= width * .08 and y2 - y1 >= height * .035):
                cards.append(((x1 + x2) // 2, (y1 + y2) // 2))
        if len(cards) > 1:
            raise RuntimeError("桌面发现多个星空卡片，无法安全选择")
        return cards[0] if cards else None

    # ---------- 悬浮窗（手机端 WOL 通知桥） ----------
    def _forward_lines(self) -> str:
        return self.command("fport", "ls", timeout=15, check_output=False)

    def _port_alive(self, port: int) -> bool:
        import socket
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=0.6):
                return True
        except OSError:
            return False

    def _forward_rule(self, rule) -> bool:
        # hdc fport ls 每行是「目标设备 本地节点 远端节点 [Forward]」，
        # 目标列存在与否因版本而异，所以按字段成员判断，不按下标。
        for line in self._forward_lines().splitlines():
            fields = line.split()
            if rule[0] in fields and rule[1] in fields:
                return True
        return False

    def ensure_wol_forward(self, timeout=15) -> int:
        """把本机专属端口转发到手机端 WOL 通知桥（手机侧 127.0.0.1:18766）。

        每个用户一条独立 hdc server，但本机 TCP 端口是全局的：上一个 server
        没退干净时端口会被占着，fport 会直接失败。所以这里对候选端口逐个重试，
        实在抢不到就往后顺延一个端口（调用方一律用返回值，不写死端口号）。
        """
        remote = f"tcp:{self.WOL_REMOTE_PORT}"
        last_error = ""
        for offset in (0, 1000, 2000, 3000):
            local = int(self.wol_port) + offset
            rule = (f"tcp:{local}", remote)
            # 旧版本误把远端写成 28766，这里顺手清掉这类空壳规则
            if self._forward_rule((f"tcp:{local}", "tcp:28766")):
                self.command("fport", "rm", f"tcp:{local}", "tcp:28766",
                             timeout=timeout, check_output=False)
            for attempt in range(3):
                if self._forward_rule(rule):
                    if self._port_alive(local):
                        return local
                    # 规则还在但监听没了（服务端进程重启留下的空壳），删掉重建
                    self.command("fport", "rm", rule[0], remote, timeout=timeout, check_output=False)
                try:
                    self.command("fport", rule[0], remote, timeout=timeout)
                except Exception as exc:
                    last_error = str(exc)
                    time.sleep(0.8)
                    continue
                for _ in range(6):
                    if self._forward_rule(rule) and self._port_alive(local):
                        return local
                    time.sleep(0.3)
                last_error = "hdc fport 建立后未生效"
            time.sleep(0.5)
        raise RuntimeError(f"hdc 端口转发建立失败（已试 4 个端口）：{last_error or '端口被占用'}")

    def set_overlay_visibility(self, visible):
        """对应桌面版 app.Device.set_overlay_visibility：移开/恢复手机上的悬浮窗。

        协议来自 douyin_monitor.WolTcp（JSON 行协议 + prepare 租约 + setPlacement）。
        手机没装或没开 WOL 通知桥时会抛异常，由调用方记录后继续跑。
        """
        if type(visible) is not bool:
            raise ValueError("悬浮窗显示目标必须为布尔值")
        from douyin_monitor import (WolTcp, placement_label, placement_matches,
                                    require_placement_capabilities, validate_placement)

        port = self.ensure_wol_forward()
        tcp = WolTcp(threading.Event(), port=port, timeout=6)
        require_placement_capabilities(tcp.request("ping"))
        response = tcp.request("status")
        validate_placement(response)
        if not response["enabledCount"]:
            return placement_label(response)
        placement = "restored" if visible else "offscreen"
        if not placement_matches(response, placement):
            response = tcp.request("setPlacement", placement=placement)
        return placement_label(response)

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



