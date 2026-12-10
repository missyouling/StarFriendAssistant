"""网页端「好友添加」的手机流程。

桌面版把这段写在 app.py 的 App.add_one 里；网页端没有 Tk，就把同一套
定位 → 输入 → 校验 → 点添加 → 复核 搬到这里，供 FastAPI 同步调用。
"""
import re
import time
from pathlib import Path

import numpy as np
from PIL import Image

from friend_search import FriendSearch
from farm import STAR_BUNDLE

ROOT = Path(__file__).resolve().parents[2]


class AccountProblem(Exception):
    """这个账号可以跳过，不影响下一个。"""


class ConfirmationUncertain(AccountProblem):
    """点过「添加」但结果没确认，不能自动重试。"""


class FriendAdder:
    """一次性执行：把当前屏幕停在「星空寻友」页后调用 add(account)。"""

    def __init__(self, device, log=None):
        self.device = device
        self.log = log or (lambda text: None)
        self._search = None

    # ---------- 定位 ----------
    def locate(self, image, force=False):
        if self._search is None:
            self._search = FriendSearch(ROOT / "assets",
                                        self.device.page_positions("star_search"))
        return self._search.locate(image, force=force)

    def foreground_nodes(self, bundle):
        try:
            data = self.device.window_layout()
        except Exception:
            return
        for node in self.device.layout_nodes(data):
            attrs = node.get("attributes") or {}
            if (str(attrs.get("type", "")).lower() == "root"
                    and attrs.get("bundleName") == bundle
                    and str(attrs.get("focused", "")).lower() == "true"):
                for child in self.device.layout_nodes(node):
                    yield child.get("attributes") or {}

    def search_input_point(self, view):
        expected = self.device.phone_point(view.point((360, 840)))
        icon_x, icon_y = self.device.phone_point(view.point((1037, 840)))
        width, height = self.device.screen_size or (1280, 2832)
        inputs = set()
        for attrs in self.foreground_nodes(STAR_BUNDLE):
            if (str(attrs.get("type", "")).lower() not in
                    ("textinput", "inputtext", "textfield", "edittext")
                    or str(attrs.get("visible", "true")).lower() == "false"
                    or str(attrs.get("enabled", "true")).lower() == "false"):
                continue
            box = self.device.node_box(attrs)
            if box is None:
                continue
            left, top, right, bottom = box
            if (0 <= left < right <= width and 0 <= top <= icon_y < bottom <= height
                    and right - left >= width * .25 and left <= expected[0] < right
                    and right <= icon_x + width * .09):
                inputs.add((left + (right - left) // 3, (top + bottom) // 2))
        if inputs:
            return sorted(inputs, key=lambda p: (p[1], p[0]))[0]
        return expected

    # ---------- 读数 ----------
    def id_on_screen(self, im):
        region = im.crop((175, 780, 600, 880)).convert("L")
        binary = region.point(lambda pixel: 0 if pixel < 150 else 255).resize((1275, 300))
        line = region.resize((1275, 300))
        first = re.sub(r"\D", "", self.device.recognize(binary, "input_binary", psm="7",
                                                        whitelist="0123456789"))
        second = re.sub(r"\D", "", self.device.recognize(line, "input_line", psm="13",
                                                         whitelist="0123456789"))
        if first == second:
            return first
        mirror = im.crop((170, 1550, 650, 1665)).convert("L")
        mirror_binary = mirror.point(lambda pixel: 0 if pixel < 150 else 255)
        size = (mirror.width * 3, mirror.height * 3)
        third = re.sub(r"\D", "", self.device.recognize(mirror_binary.resize(size),
                                                        "input_mirror_binary", psm="7",
                                                        whitelist="0123456789"))
        fourth = re.sub(r"\D", "", self.device.recognize(mirror.resize(size),
                                                         "input_mirror_line", psm="13",
                                                         whitelist="0123456789"))
        if len(third) == 10 and third == fourth and third in (first, second):
            return third
        raise AccountProblem(
            f"输入框识别结果不一致（{first or '空'} / {second or '空'}；"
            f"输入法 {third or '空'} / {fourth or '空'}）")

    def result_text(self, im):
        region = im.crop((845, 1080, 1150, 1220)).resize((915, 420))
        return re.sub(r"\s+", "", self.device.recognize(region, "result_ocr", "chi_sim+eng", "6"))

    def blue_button_text(self, im):
        a = np.asarray(im)[1115:1195, 900:1110]
        spread = a.max(axis=2).astype(int) - a.min(axis=2).astype(int)
        white = ((a[:, :, 0] > 175) & (a[:, :, 1] > 210) & (a[:, :, 2] > 210) & (spread < 45))
        region = Image.fromarray(np.where(white, 0, 255).astype("uint8")).resize((1050, 400))
        return re.sub(r"\s+", "", self.device.recognize(region, "blue_ocr", "chi_sim", "7"))

    # ---------- 主流程 ----------
    def add(self, account):
        device = self.device
        view = self.locate(device.screenshot("current"))
        if view.state == "filled":
            device.click(*device.phone_point(view.point((1037, 840))))
            time.sleep(0.6)
            view = self.locate(device.screenshot("cleared"))
            if view.state != "empty":
                raise AccountProblem("无法确认输入框已清空")
            if view.result()[0] != "unknown":
                raise AccountProblem("清空后仍显示搜索结果，页面没刷新")
        x, y = self.search_input_point(view)
        device.garden_input(((x, y),), "shell", "uitest", "uiInput", "inputText",
                            str(x), str(y), account)
        time.sleep(2.5)
        view = self.locate(device.screenshot("before_" + account))
        seen = self.id_on_screen(view.image)
        if seen != account:
            raise AccountProblem(f"输入校验失败：期望 {account}，识别到 {seen or '空'}")
        color, before, target = view.result()
        text = self.blue_button_text(before) if color == "blue" else self.result_text(before)
        if color == "orange" and ("添加" in text or "申请" in text):
            return "已添加或已申请"
        if color != "blue" or "添加" not in text:
            raise AccountProblem(f"搜索结果不明确（{text or '未识别'}）")
        try:
            device.click(*device.phone_point(target))
            time.sleep(1.8)
            view = self.locate(device.screenshot("after_" + account))
            color, after, _ = view.result()
            text = self.result_text(after)
            if color == "orange" and "申请" in text:
                return "已发出申请"
            raise ConfirmationUncertain(f"点击添加后无法确认结果（{text or '未识别'}）")
        except ConfirmationUncertain:
            raise
        except Exception as exc:
            raise ConfirmationUncertain(f"点击添加后检查失败：{exc}") from exc
