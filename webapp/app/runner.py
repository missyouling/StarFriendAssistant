"""服务端任务引擎：每个用户一条线程跑 FarmRunner，日志与状态留给网页轮询。"""
import json
import os
import re
import socket
import threading
import time
from collections import deque
from pathlib import Path

from farm import STAR_BUNDLE, FarmRunner, FarmStopped, runner_next_check_seconds

from .device import Device
print("[BOOT] runner v3 loaded", flush=True)

ROOT = Path(__file__).resolve().parents[2]  # ~/sfa
ASSETS = ROOT / "assets"
WOL_PORT_BASE = int(os.environ.get("SFA_WOL_PORT_BASE", "31000"))


class SettingsChanged(Exception):
    """网页上改了运行选项：这一轮结束就按新设置重建，不用手动停止再开始。"""


class WebFarmRunner(FarmRunner):
    """FarmRunner + 「等待时关闭星空」的关闭/拉起编排。

    桌面版的这段编排在 app.py 里（调度模式下一轮一进程），网页端是常驻循环，
    所以把同样的动作挂到每轮播种结束、进入等待之前：
    播种成功 → aa force-stop 元服务 →（可选）恢复悬浮窗 → 等成熟 → 下一轮
    prepare_garden 自动把元服务拉回来。
    """

    close_star = False
    harvest_first = False
    blink = False
    sleeping = False
    screen_off = False
    idle_released = False
    notify_hook = None
    session = None
    auto_orders = False
    orders = None
    order_retry_at = None
    order_failures = 0
    _last_order_status = None
    auto_tree = False
    tree = None
    auto_friends = False
    friends = None
    auto_dex = False
    dex = None
    auto_wish_once = False
    auto_wish_ten = False
    wish = None
    auto_fertilize = False
    fertilizer = None
    _prefs_sig = None

    def _emit_notify(self, event, title="", text="", **fields):
        """转发给会话层的推送实现；没有挂载时静默跳过。"""
        hook = self.notify_hook
        if hook is None:
            return
        hook(event, title, text, **fields)

    def _orders_enabled(self):
        return bool(self.live_setting("auto_orders", getattr(self, "auto_orders", False)))

    def _order_publish(self, text):
        if text == self._last_order_status:
            return
        self._last_order_status = text
        self.log(f"花园订单：{text}")

    def _ensure_orders(self):
        if self.orders is None:
            from garden_orders import GardenOrders

            self.orders = GardenOrders(self, ASSETS / "orders", self._order_publish)
            self.log("自动提交花园订单已启用：按订单气泡倒计时检查，到点进入订单面板提交。")
        return self.orders

    def _order_wake_at(self):
        if not self._orders_enabled():
            return None
        if self.order_retry_at is not None:
            return self.order_retry_at
        if self.orders is None:
            return time.monotonic()
        due = float(getattr(self.orders, "due", 0) or 0)
        return due if due > 0 else None

    def _order_retry(self, error):
        self.order_failures += 1
        delay = 10 if self.order_failures == 1 else 60 if self.order_failures <= 3 else 300
        self.order_retry_at = time.monotonic() + delay
        self.log(f"花园订单处理未完成：{error}；{delay} 秒后复查。")

    def _service_orders(self, image=None, started=None):
        if not self._orders_enabled():
            return False
        now = time.monotonic()
        if self.order_retry_at is not None and now < self.order_retry_at:
            return False
        due = float(getattr(self.orders, "due", 0) or 0) if self.orders is not None else 0
        if image is None and self.orders is not None and due > now + 1:
            return False
        try:
            orders = self._ensure_orders()
            if image is None:
                if getattr(self, "sleeping", False):
                    # 用户中途打开自动订单时可能正在休眠：先恢复本账号 hdc 和屏幕。
                    if getattr(self, "idle_released", False):
                        self._relink()
                    self._wake_cycle()
                image = self.prepare_garden()
                started = self.last_capture_started
            orders.step(
                image,
                started,
                can_submit=lambda: self._orders_enabled() and not self.stop.is_set(),
            )
        except FarmStopped as exc:
            if self.stop.is_set():
                raise
            self._order_retry(exc)
            return False
        except Exception as exc:
            self._order_retry(exc)
            return False
        self.order_retry_at = None
        self.order_failures = 0
        due = float(getattr(self.orders, "due", 0) or 0)
        if due > time.monotonic():
            scheduled = time.strftime("%H:%M:%S", time.localtime(time.time() + due - time.monotonic()))
            self.log(f"花园订单下次检查 {scheduled}。")
        return True

    def _tree_enabled(self):
        return bool(self.live_setting("auto_tree", getattr(self, "auto_tree", False)))

    def _ensure_tree(self):
        if self.tree is None:
            from tree_stars import TreeStars

            self.tree = TreeStars(self, ASSETS / "tree", self.log)
            self.log("自动收取蒙蒙果树星星已启用：每轮收菜和提交订单后检查。")
        return self.tree

    def _service_tree(self, image=None, started=None):
        """检查蒙蒙果树。失败只记日志，不能把种植和订单任务带走。"""
        if not self._tree_enabled():
            return False
        try:
            tree = self._ensure_tree()
            if image is None:
                if getattr(self, "sleeping", False):
                    if getattr(self, "idle_released", False):
                        self._relink()
                    self._wake_cycle()
                image = self.prepare_garden()
                started = self.last_capture_started
            return tree.check(image, started)
        except FarmStopped:
            if self.stop.is_set():
                raise
            self.log("蒙蒙果树检查时任务暂停，本轮跳过。")
            return False
        except Exception as exc:
            self.log(f"蒙蒙果树摘星未完成（不影响种植/订单）：{exc}")
            return False

    def _home_orders_vision(self):
        vision = getattr(self, "_home_orders", None)
        if vision is None:
            from garden_orders import OrderVision

            vision = self._home_orders = OrderVision(ASSETS / "orders")
        return vision

    def at_garden_home(self, image):
        """这一帧是不是自己的花园首页。

        只靠订单锚点，在好友／图鉴图标带红点或界面小改版时会整条失配
        （实测锚点分只有 0.32，三处后置步骤因此全被跳过），所以再用地块定位兜一次底。
        同一帧只判一次，反复调用不重复算。
        """
        cached = getattr(self, "_home_check", None)
        if cached is not None and cached[0] is image:
            return cached[1]
        ok = False
        try:
            if hasattr(image, "shape"):
                import cv2 as _cv2
                from PIL import Image as _Image

                frame = image
                pil = _Image.fromarray(_cv2.cvtColor(image, _cv2.COLOR_BGR2RGB))
            else:
                pil, frame = image, self.vision.bgr(image)
            # 订单面板盖在花园上也还能看到地块，所以要排除面板已经打开的情况。
            ok = (self.vision.board_layout(pil) is not None
                  and self._home_orders_vision().panel(frame) is None)
            if not ok:
                ok = self._home_orders_vision().home_layout(frame) is not None
        except Exception:
            ok = False
        self._home_check = (image, ok)
        return ok

    def orders_panel_open(self, image):
        """画面里是不是开着花园订单面板（模态弹窗，点空白关不掉）。"""
        try:
            frame = image if hasattr(image, "shape") else self.vision.bgr(image)
            return self._home_orders_vision().panel(frame) is not None
        except Exception:
            return False

    def close_orders_panel(self, image):
        """用面板自带的关闭按钮关掉花园订单面板，返回关闭后的一帧。"""
        orders = getattr(self, "orders", None)
        if orders is None:
            return image
        try:
            self.log("界面：花园订单面板还开着，先用关闭按钮收掉。")
            orders.close_panel(orders.vision.frame(image))
        except Exception as exc:
            self.log(f"界面：关闭花园订单面板失败（{exc}）。")
            return image
        self.wait(.6)
        try:
            return self.screenshot()
        except Exception:
            return image

    def ensure_home(self, image):
        """好友 / 图鉴 / 许愿三步之前的「回首页」兜底。

        已经在首页时零成本，直接用手里这一帧，不多拍一张。判断失败才依次
        重拍、点空白收面板、按返回键，三次都不行才放弃这一步。
        返回可用的帧；放弃时返回 None。
        """
        if image is not None:
            try:
                if self.at_garden_home(image):
                    return image
            except Exception:
                return image
        if image is not None and self.orders_panel_open(image):
            image = self.close_orders_panel(image)
            if self.at_garden_home(image):
                self.log("后置步骤：订单面板已关闭，回到花园首页。")
                return image
        self.log("后置步骤：当前不在花园首页，尝试自动回到首页。")
        for label, point in (("重拍一张再判断", None),
                             ("点空白处收面板", (790, 500)),
                             ("按一次返回键", (84, 251))):
            try:
                if point is not None:
                    self.click(point)
                self.log(f"后置步骤：{label}。")
                self.wait(1.0)
                frame = self.screenshot()
            except Exception as exc:
                self.log(f"后置步骤：{label}失败（{exc}），本轮跳过。")
                return None
            if self.at_garden_home(frame):
                self.log("后置步骤：已回到花园首页。")
                return frame
        self.log("后置步骤：多次尝试仍不在花园首页，本次跳过。")
        return None

    def _friends_enabled(self):
        return bool(self.live_setting("auto_friends", getattr(self, "auto_friends", False)))

    def _ensure_friends(self):
        if self.friends is None:
            from friend_approve import FriendApprovals

            self.friends = FriendApprovals(self, ASSETS / "friend_approve", self.log)
            self.friends.vision.home_hint = self.at_garden_home
            self.log("自动批准星空好友申请已启用（v3 面板守护）：每轮收菜和提交订单后检查好友红点。")
        return self.friends

    def _service_friends(self, image=None, started=None):
        """检查好友红点并批准申请。失败只记日志，不能把种植和订单任务带走。"""
        if not self._friends_enabled():
            return False
        try:
            friends = self._ensure_friends()
            self.log("好友：开始检查红点。")
            if image is None:
                if getattr(self, "sleeping", False):
                    if getattr(self, "idle_released", False):
                        self._relink()
                    self._wake_cycle()
                image = self.prepare_garden()
                started = self.last_capture_started
            image = self.ensure_home(image)
            if image is None:
                return False
            return friends.check(image, self.last_capture_started or started)
        except FarmStopped:
            if self.stop.is_set():
                raise
            self.log("星空好友检查时任务暂停，本轮跳过。")
            return False
        except Exception as exc:
            self.log(f"星空好友申请批准未完成（不影响种植/订单）：{exc}")
            return False

    def _dex_enabled(self):
        return bool(self.live_setting("auto_dex", getattr(self, "auto_dex", False)))

    def _ensure_dex(self):
        if self.dex is None:
            from dex_rewards import DexRewards

            self.dex = DexRewards(self, ASSETS / "dex", self.log)
            self.dex.vision.home_hint = self.at_garden_home
            self.log("自动领取图鉴等级奖励已启用：每轮收菜和提交订单后检查图鉴红点。")
        return self.dex

    def _service_dex(self, image=None, started=None):
        """检查图鉴红点并领取等级奖励。失败只记日志，不能把种植任务带走。"""
        if not self._dex_enabled():
            return False
        try:
            dex = self._ensure_dex()
            self.log("图鉴：开始检查红点。")
            if image is None:
                if getattr(self, "sleeping", False):
                    if getattr(self, "idle_released", False):
                        self._relink()
                    self._wake_cycle()
                image = self.prepare_garden()
                started = self.last_capture_started
            image = self.ensure_home(image)
            if image is None:
                return False
            return dex.check(image, self.last_capture_started or started)
        except FarmStopped:
            if self.stop.is_set():
                raise
            self.log("图鉴等级奖励检查时任务暂停，本轮跳过。")
            return False
        except Exception as exc:
            self.log(f"图鉴等级奖励领取未完成（不影响种植/订单）：{exc}")
            return False

    def _wish_enabled(self):
        once = bool(self.live_setting("auto_wish_once", getattr(self, "auto_wish_once", False)))
        ten = bool(self.live_setting("auto_wish_ten", getattr(self, "auto_wish_ten", False)))
        return once or ten

    def _ensure_wish(self):
        if self.wish is None:
            from wish import WishWisher

            self.wish = WishWisher(self, ASSETS / "wish", self.log)
            self.log("自动许愿已启用：每轮收菜和提交订单后读积分，满 888 / 7999 自动许愿。")
        return self.wish

    def _service_wish(self, image=None, started=None):
        """读积分并许愿。失败只记日志，不能把种植和订单任务带走。"""
        if not self._wish_enabled():
            return False
        try:
            wish = self._ensure_wish()
            self.log("许愿：开始检查积分。")
            if image is None:
                if getattr(self, "sleeping", False):
                    if getattr(self, "idle_released", False):
                        self._relink()
                    self._wake_cycle()
                image = self.prepare_garden()
                started = self.last_capture_started
            image = self.ensure_home(image)
            if image is None:
                return False
            return wish.check(image, self.last_capture_started or started)
        except FarmStopped:
            if self.stop.is_set():
                raise
            self.log("星空许愿检查时任务暂停，本轮跳过。")
            return False
        except Exception as exc:
            self.log(f"星空许愿未完成（不影响种植/订单）：{exc}")
            return False

    # ---------- 运行选项热更新 ----------
    def _fertilize_enabled(self):
        return bool(self.live_setting("auto_fertilize", getattr(self, "auto_fertilize", False)))

    def _ensure_fertilizer(self):
        if self.fertilizer is None:
            from fertilize import Fertilizer

            self.fertilizer = Fertilizer(self)
            self.log("自动施肥已启用：每轮播种后点作物打开肥料条，按余量扣减逐块施肥。")
        return self.fertilizer

    def fertilize_if_needed(self, image=None):
        """播种后施肥。失败只记日志，不能把种植和订单任务带走。"""
        if not self._fertilize_enabled():
            return False
        try:
            if image is None:
                image = self.screenshot()
            plots = self.planted_plots(image)
            if not plots:
                self.log("自动施肥：没找到刚播种的地块，本轮跳过。")
                return False
            return self._ensure_fertilizer().check(image, plots)
        except FarmStopped:
            if self.stop.is_set():
                raise
            self.log("自动施肥时任务暂停，本轮跳过。")
            return False
        except Exception as exc:
            self.log(f"自动施肥未完成（不影响后续）：{exc}")
            return False

    def planted_plots(self, image):
        grid = list(getattr(self.vision, "grid", []) or [])
        if not grid:
            return []
        try:
            return self.vision.plot_points(image, grid)
        except Exception:
            return []

    def _prefs_signature(self):
        path = (getattr(self, "paths", None) or {}).get("prefs")
        if not path:
            return None
        try:
            stat = os.stat(path)
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    def _check_settings_changed(self):
        """每轮开工前比对偏好文件的签名；改过就交给会话层重建。"""
        signature = self._prefs_signature()
        if signature is None:
            return
        if self._prefs_sig is None:
            self._prefs_sig = signature
            return
        if signature != self._prefs_sig:
            self._prefs_sig = signature
            self.log("检测到运行选项已在网页上修改，本轮结束后按新设置重启。")
            raise SettingsChanged()


    def _sleep_after_order(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not getattr(self, "close_star", False):
            return
        if getattr(self, "sleeping", False):
            return
        if self.order_retry_at is not None and self.order_retry_at - time.monotonic() < 90:
            return
        if remaining < 60:
            self.log(f"距下次种植检查仅 {remaining:.0f} 秒，暂不关闭元服务。")
            return
        self.close_star_while_waiting()

    def _wait_until(self, deadline):
        while not self.stop.is_set():
            now = time.monotonic()
            if now >= deadline:
                return
            order_at = self._order_wake_at()
            next_at = deadline if order_at is None else min(deadline, order_at)
            if next_at <= now:
                if order_at is not None:
                    self._service_orders()
                    self._service_tree(getattr(self, "last_image", None),
                                       getattr(self, "last_capture_started", None))
                    self._service_friends(getattr(self, "last_image", None),
                                          getattr(self, "last_capture_started", None))
                    self._service_dex(getattr(self, "last_image", None),
                                      getattr(self, "last_capture_started", None))
                    self._service_wish(getattr(self, "last_image", None),
                                       getattr(self, "last_capture_started", None))
                    self._sleep_after_order(deadline)
                    continue
                return
            self.wait(max(0.0, next_at - now))
            now = time.monotonic()
            if order_at is not None and order_at < deadline and now >= order_at - 0.5:
                self._service_orders()
                self._service_tree(getattr(self, "last_image", None),
                                   getattr(self, "last_capture_started", None))
                self._service_friends(getattr(self, "last_image", None),
                                      getattr(self, "last_capture_started", None))
                self._service_dex(getattr(self, "last_image", None),
                                  getattr(self, "last_capture_started", None))
                self._service_wish(getattr(self, "last_image", None),
                                   getattr(self, "last_capture_started", None))
                self._sleep_after_order(deadline)
                continue
            if now >= deadline:
                return

    def run(self):
        expected = getattr(self.device, "device", None)
        first = True
        while not self.stop.is_set():
            try:
                self._check_settings_changed()
                self._wake_cycle()
                if getattr(self, "keep_star_short", False) and not getattr(self, "_said_short", False):
                    self._said_short = True
                    self.log("1/3 分钟短周期作物：等待期留在后台常亮，不关闭元服务。")
                elif getattr(self, "close_star", False) and not getattr(self, "_said_sleep", False):
                    self._said_sleep = True
                    self.log("本轮作物成熟时间较长：播完即休眠（关元服务、关屏锁屏、等待期回收连接）。")
                if not first and expected and hasattr(self.device, "reconnect_expected"):
                    self.device.reconnect_expected(expected)
                    self.log("已确认手机连接。")
                first = False
                harvested, planted = self.run_cycle()
                seconds = 2 if self.retry_soon else runner_next_check_seconds(self, planted)
                if not self.retry_soon:
                    # 每轮种植结束后先读一次订单气泡：有倒计时就记下下次检查时间，
                    # 有绿勾就直接进入订单面板提交。订单失败不能把种植任务带走。
                    self._service_orders(self.last_image, self.last_capture_started)
                    # 收完作物再看一眼蒙蒙果树；订单提交后也会在 _wait_until 里复查。
                    self._service_tree(self.last_image, self.last_capture_started)
                    # 果树之后检查好友红点；同样只在有申请时才动手。
                    self._service_friends(self.last_image, self.last_capture_started)
                    # 最后查一次图鉴红点：有可领的等级奖励就领掉。
                    self._service_dex(self.last_image, self.last_capture_started)
                    # 图鉴之后再读一眼积分：够数就顺手许愿。
                    self._service_wish(self.last_image, self.last_capture_started)
                if not self.retry_soon:
                    if harvested and not planted:
                        self._emit_notify("harvest", kind="harvest", count=harvested,
                                          minutes=round(seconds / 60))
                    elif planted:
                        self._emit_notify("harvest", kind="sow",
                                          crop=getattr(self, "crop_name", "") or "作物",
                                          minutes=round(seconds / 60))
                deadline = time.monotonic() + seconds
                self.log(f"等待 {seconds:g} 秒后再次检查；可随时暂停。")
                # 采集与休眠的顺序：先采集（元服务还在前台），采集完再关星空；
                # 只开休眠时不采集，只开采集时不休眠。
                if self.friend_harvest and not self.retry_soon:
                    from friend_harvest import FriendHarvester

                    if self.harvest_first:
                        # 采集要按页面走十几步，别让很短的等待把它截断
                        deadline = max(deadline, time.monotonic() + 180)
                    try:
                        harvest_until = deadline
                        order_at = self._order_wake_at()
                        if order_at is not None:
                            harvest_until = min(harvest_until, max(time.monotonic(), order_at))
                        FriendHarvester(self).run(harvest_until)
                    except FarmStopped as exc:
                        if self.stop.is_set():
                            raise
                        # 采集自己停住（额度用完、找不到返回按钮等）：不能把任务一起带走
                        self.log(f"好友采集没跑完：{exc}")
                        self._reset_to_garden()
                    except Exception as exc:
                        self.log(f"好友采集异常：{exc}")
                        self._reset_to_garden()
                if self.close_star and not self.retry_soon:
                    if self.harvest_first and self.friend_harvest and deadline - time.monotonic() < 30:
                        # 采集把等待时间吃掉了：补一段休眠，否则关了立刻又拉起
                        deadline = time.monotonic() + 60
                        self.log("采集结束，补 1 分钟休眠缓冲。")
                    order_at = self._order_wake_at()
                    if order_at is not None and order_at - time.monotonic() < 60:
                        self.log("花园订单即将到点，等待期先不关闭元服务。")
                    else:
                        self.close_star_while_waiting()
                self._wait_until(deadline)
                self._blink_if_needed()
            except FarmStopped as exc:
                if not self.stop.is_set():
                    self.diagnostic(str(exc))
                raise
            except Exception as exc:
                self.diagnostic(str(exc))
                raise

    def _reset_to_garden(self) -> None:
        """采集停在好友页/好友花园时，关掉元服务让下一轮重新拉起，回到自己的花园首页。"""
        try:
            self.device.command("shell", "aa", "force-stop", STAR_BUNDLE, check_output=False)
            time.sleep(1)
            self.log("已重置元服务：下一轮会重新拉起并回到自己的花园。")
        except Exception as exc:
            self.log(f"重置元服务失败（不影响下一轮重试）：{exc}")

    def _enter_sleep(self) -> None:
        """元服务已退出、本轮不再需要屏幕：恢复系统息屏并主动关屏。

        之前只设了 2 小时息屏超时，元服务一退出手机就停在锁屏界面上长亮；
        watchdog 还每 45 秒补一次 wakeup。这里把两件事一起停掉。
        """
        self.sleeping = True
        device = self.device
        if device is None:
            return
        try:
            device.auto_wake_on_dark = False
        except Exception:
            pass
        try:
            device.command("shell", "power-shell", "timeout", "-r", timeout=15, check_output=False)
            device.command("shell", "power-shell", "suspend", timeout=15, check_output=False)
            self.log("已恢复系统息屏并关屏，等待期不会再点亮屏幕。")
        except Exception as exc:
            self.log(f"关屏未确认（不影响下一轮）：{exc}")
        # 关屏后立刻断开本账号 hdc：调试连接会让手机保持唤醒，屏幕一直亮着耗电。
        self._release_link()

    def _wake_cycle(self) -> None:
        """到点开工：唤醒屏幕并延长息屏时间。

        之前这里在熄屏策略下直接 return，屏幕仍是黑的，截图全黑后 device 层再兜底唤醒，
        等于「关了又开」；而 self._keep_awake 在这个类上根本不存在，被调用时直接抛
        AttributeError，把整轮任务打成异常并重连，于是出现反复唤醒 / 反复开关元服务。
        """
        if not getattr(self, "sleeping", False):
            return
        self.sleeping = False
        device = self.device
        if device is None:
            return
        try:
            device.auto_wake_on_dark = True
        except Exception:
            pass
        self.log("到点开工：唤醒屏幕，恢复本轮检查。")
        self._keep_awake(device)

    def _keep_awake(self, device) -> None:
        """唤醒屏幕并把息屏时间拉长，够跑完这一轮检查。"""
        try:
            device.command("shell", "power-shell", "wakeup", check_output=False)
            device.command("shell", "power-shell", "timeout", "-o", "1800000", check_output=False)
        except Exception as exc:
            self.log(f"保持亮屏失败（不影响继续）：{exc}")

    def _sleep_screen(self, device) -> None:
        try:
            device.command("shell", "power-shell", "suspend", timeout=15, check_output=False)
        except Exception as exc:
            self.log(f"息屏失败（不影响继续）：{exc}")

    def _release_link(self) -> None:
        """断开本账号 hdc：调试连接会让手机保持唤醒，屏幕一直亮着耗电。"""
        paths = getattr(self, "paths", None) or {}
        endpoint = paths.get("endpoint")
        if endpoint is None:
            return
        try:
            if endpoint.release():
                self.idle_released = True
                self.log("已断开本账号 hdc 通道，等待期手机不再被连接唤醒。")
        except Exception as exc:
            self.log(f"断开 hdc 通道失败（不影响下一轮）：{exc}")

    def _mark_waiting(self, flag: bool) -> None:
        """等待期把并发名额让出来：只留服务器上的计时器，不占后台并发。"""
        session = getattr(self, "session", None)
        if session is not None:
            session.waiting = bool(flag)

    def _tunnel_online(self) -> bool:
        """只对 frp 设备检查本地远程端口；其他接法不做这个判断。"""
        row = getattr(self, "device_row", None) or {}
        if row.get("node_name") != "frp":
            return True
        try:
            port = int(row.get("hdc_port") or 0)
        except (TypeError, ValueError):
            return False
        if port <= 0:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.8):
                return True
        except OSError:
            return False

    def _wait_for_tunnel(self, timeout: float | None) -> bool:
        """等 frp 隧道恢复；只记一次「离线/恢复」，不在里面反复 tconn。"""
        if self._tunnel_online():
            return True
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        offline = False
        while not self.stop.is_set():
            if self._tunnel_online():
                if offline:
                    self.log("手机穿透隧道已恢复。")
                return True
            if not offline:
                self.log("手机端 frp 隧道离线：先确认手机上的 frp 客户端还在后台运行。")
                offline = True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            remain = 3.0 if deadline is None else min(3.0, max(0.1, deadline - time.monotonic()))
            if self.stop.wait(remain):
                return False
        return False

    def _connect_hint(self, exc: BaseException) -> None:
        """隧道在线但 hdc 连不上时，给一次能直接照做的排查提示。"""
        if not self._tunnel_online():
            return
        text = str(exc).lower()
        if not any(key in text for key in ("connect failed", "[empty]", "tconn",
                                           "device not founded", "device not found")):
            return
        now = time.monotonic()
        if now - getattr(self, "_last_connect_hint", 0) < 120:
            return
        self._last_connect_hint = now
        self.log("穿透隧道在线，但手机 hdc 没有响应：检查手机「无线调试」是否开启，"
                 "以及 frp 客户端的本地端口是否等于无线调试页显示的端口。")

    def _connect_device(self, device, initial: bool = False) -> None:
        """连接手机；首次启动允许等隧道一会儿，重连由外层控制节奏。"""
        if not self._wait_for_tunnel(45 if initial else 20):
            if self.stop.is_set():
                raise FarmStopped("已暂停。")
            raise RuntimeError("手机端 frp 隧道未上线：请确认 frp 客户端在后台运行")
        if self.stop.is_set():
            raise FarmStopped("已暂停。")
        endpoint = (getattr(self, "paths", None) or {}).get("endpoint")
        try:
            if endpoint is not None:
                endpoint.ensure_server()
            device.connect()
        except Exception as exc:
            self.log(f"连接手机未成功：{exc}")
            self._connect_hint(exc)
            raise

    def _relink(self) -> None:
        """等待结束：先拉起本账号 hdc，再连回手机。"""
        self.idle_released = False
        self._connect_device(self.device, initial=False)
        self.log("等待结束，已重新连接手机")

    def wait(self, seconds):
        """等待期只有计时器：不连手机、不截图、不唤醒、不打开元服务。

        休眠（关元服务 + 关屏 + 断 hdc）之后如果还按普通 wait 走，下一轮会在通道已
        断开的状态下直接截图，报错→重连→整轮重跑，手机就被反复唤醒。
        """
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        if seconds <= 0:
            return super().wait(seconds)
        if not getattr(self, "sleeping", False):
            return super().wait(seconds)
        session = getattr(self, "session", None)
        save = getattr(session, "save_resume", None)
        if save is not None:
            # 先把「几点开工」落盘，再断链关屏：服务重启也能按原计划接上
            save(time.time() + max(0, seconds))
        if not getattr(self, "idle_released", False):
            # 收工那一步没断（例如这轮异常收场）时，等待前补一次，保证等待期没有连接
            self._release_link()
        self._mark_waiting(True)
        try:
            self.log(f"纯计时等待 {seconds:g} 秒：不连手机、不唤醒、不打开元服务。")
            if self.stop.wait(max(0, seconds)):
                raise FarmStopped('已暂停。')
        finally:
            self._mark_waiting(False)
        self._relink()
        self._wake_cycle()
        if save is not None:
            save(0)

    def _blink_if_needed(self) -> None:
        """短周期作物每轮短暂点亮：等待期是熄屏的，检查前把屏幕点亮一小会儿再读界面。"""
        if not self.blink or self.device is None or getattr(self, "sleeping", False):
            return
        try:
            self.device.command("shell", "power-shell", "wakeup", check_output=False)
            time.sleep(2)
            self.log("已点亮屏幕，准备本轮检查。")
        except Exception as exc:
            self.log(f"点亮屏幕失败（不影响继续）：{exc}")

    def close_star_while_waiting(self) -> None:
        try:
            self.device.command("shell", "aa", "force-stop", STAR_BUNDLE, check_output=False)
            self.log("已关闭鸿蒙星空（等待期间省电），下次检查前会自动拉起。")
        except Exception as exc:
            self.log(f"关闭鸿蒙星空失败（不影响继续）：{exc}")
            return
        if self.overlay_when_star_closed:
            try:
                state = self.device.set_overlay_visibility(True)
                self.log(f"星空关闭后悬浮窗：{state}。")
            except Exception as exc:
                self.log(f"悬浮窗恢复未确认：{exc}；种植任务仍会继续。")
        # 关屏必须放在最后：恢复悬浮窗还要用一次设备，先关屏再发指令会把它点亮。
        self._enter_sleep()


HDC_ZH = (
    ("need connect-key? please confirm a device by help info", "命令未绑定设备（hdc 连接已断开）"),
    ("target is connected, repeat operation", "设备已在连接状态"),
    ("executecommand need connect-key", "命令未绑定设备（hdc 连接已断开）"),
    ("execute command need connect-key", "命令未绑定设备（hdc 连接已断开）"),
    ("connect failed", "连接失败"),
    ("send isdead", "连接已失效"),
    ("device not found or connected", "设备已断开"),
    ("executecommand", ""),
    ("[fail]", ""),
    ("no error", ""),
)


def _humanize(text: str) -> str:
    """把异常里残留的 hdc 英文回显换成中文。"""
    out = str(text)
    low = out.lower()
    for key, zh in HDC_ZH:
        if key in low:
            out = re.sub(re.escape(key), zh, out, flags=re.I)
    return out


class TaskSession:
    # 复用 WebFarmRunner 的隧道/重连实现：两边都只用 self.device_row / stop / log / paths，
    # 避免各写一份后行为逐渐分叉。
    _tunnel_online = WebFarmRunner._tunnel_online
    _wait_for_tunnel = WebFarmRunner._wait_for_tunnel
    _connect_hint = WebFarmRunner._connect_hint
    _connect_device = WebFarmRunner._connect_device

    def __init__(self, user_id: int, device_row: dict, settings: dict, paths: dict,
                 resumed: bool = False, resume_at: float = 0.0):
        self.user_id = user_id
        self.device_row = device_row
        self.settings = settings
        self.paths = paths
        self.resumed = resumed
        self.resume_at = float(resume_at or 0)
        self.stop = threading.Event()
        self.logs = deque(maxlen=800)
        self.state = "starting"
        self.idle_released = False
        self.screen_off = False
        self.blink = False
        self.waiting = False
        self.error = ""
        self.started = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True)

    # 给 FarmRunner 的 log 回调
    LOG_MAX_BYTES = 5 * 1024 * 1024
    LOG_KEEP_LINES = 2000

    def log(self, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.logs.append(f"[{ts}] {message}")
        path = self.paths["data"] / "task.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
            self._trim_log(path)

    def _trim_log(self, path) -> None:
        """日志涨到 5MB 就只留最后 2000 行，长时间挂机不会把磁盘写满。"""
        try:
            if path.stat().st_size <= self.LOG_MAX_BYTES:
                return
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = lines[-self.LOG_KEEP_LINES:]
            tmp = path.with_suffix(".log.tmp")
            tmp.write_text("\n".join(tail) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def start(self) -> None:
        self.thread.start()

    # ---------- 断点续跑 ----------
    # 服务重启会带走内存里的任务。这里把「下次该开工的绝对时间」写到用户目录，
    # 启动时读回来：到点了立刻接着跑，没到点只留服务器计时器。
    RESUME_FILE = "resume.json"

    def _resume_path(self) -> Path:
        return self.paths["data"] / self.RESUME_FILE

    def save_resume(self, next_ts: float) -> None:
        try:
            self._resume_path().write_text(
                json.dumps({"next_ts": float(next_ts), "saved_at": time.time()}),
                encoding="utf-8")
        except OSError:
            pass

    def clear_resume(self) -> None:
        try:
            self._resume_path().unlink(missing_ok=True)
        except OSError:
            pass

    def _live_settings(self) -> dict:
        """每轮都重新读一次偏好文件：好友作物/快速模式/间隔改完立刻生效。"""
        data = {}
        path = self.paths.get("prefs")
        if path:
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
            except Exception:
                data = {}
        s = self.settings
        friend_crop = data.get("friend_crop") or "全部作物"
        if friend_crop != "全部作物":
            # 网页端没有录样本的入口：样本缺失就按「全部作物」跑，别整轮停住
            try:
                from friend_harvest import friend_crop_sample_path

                if not friend_crop_sample_path(self.paths["data"], friend_crop).is_file():
                    friend_crop = "全部作物"
            except Exception:
                friend_crop = "全部作物"
        return {
            "click_interval_ms": float(data.get("interval_ms", s.get("interval", 0.6) * 1000)),
            "device_batch": bool(data.get("device_batch", s.get("device_batch", True))),
            "grid_model_beta": bool(data.get("grid_model_beta", s.get("grid_model_beta", False))),
            "slow_mode": bool(data.get("slow", s.get("slow", False))),
            "auto_orders": bool(data.get("auto_orders", s.get("auto_orders", False))),
            "auto_tree": bool(data.get("auto_tree", s.get("auto_tree", False))),
            "auto_friends": bool(data.get("auto_friends", s.get("auto_friends", False))),
            "auto_dex": bool(data.get("auto_dex", s.get("auto_dex", False))),
            "auto_wish_once": bool(data.get("auto_wish_once", s.get("auto_wish_once", False))),
            "auto_wish_ten": bool(data.get("auto_wish_ten", s.get("auto_wish_ten", False))),
            "auto_fertilize": bool(data.get("auto_fertilize", s.get("auto_fertilize", False))),
            "seedbar_scroll_speed": int(data.get("seedbar_scroll_speed", s.get("seedbar_scroll_speed", 600))),
            "friend_interval_ms": int(data.get("friend_interval_ms", s.get("friend_interval_ms", 100))),
            "friend_fast_mode": bool(data.get("friend_fast_mode", False)),
            "friend_crop": friend_crop,
            "friend_refresh_speed": int(data.get("friend_refresh_speed", 500)),
        }

    def _build(self, device):
        s = self.settings
        runner = WebFarmRunner(
            device,
            ASSETS / "farm",
            self.paths["data"],
            s["crop"],
            float(s["minutes"]),
            self.paths["seed_template"],
            self.stop,
            self.log,
            click_interval=float(s.get("interval", 0.6)),
            auto_open=bool(s.get("auto_open", True) or s.get("close_star")),
            device_batch=bool(s.get("device_batch", True)),
            friend_harvest=bool(s.get("friend", False)),
            overlay_when_star_closed=bool(s.get("overlay_when_closed", False)),
            friend_interval_ms=int(s.get("friend_interval_ms", 100)),
            grid_model_beta=bool(s.get("grid_model_beta", False)),
            slow_mode=bool(s.get("slow", False)),
            seedbar_scroll_speed=int(s.get("seedbar_scroll_speed", 600)),
            settings_provider=self._live_settings,
        )
        runner.paths = self.paths  # 休眠时要拿 endpoint 断 hdc 通道
        runner.session = self      # 等待期把并发名额让出来
        runner.device_row = self.device_row  # frp 隧道判断要用 hdc_port/node_name
        runner.screen_off = bool(self.screen_off)
        runner.blink = bool(self.blink)
        runner.harvest_first = bool(s.get("harvest_first", False))
        runner.auto_orders = bool(s.get("auto_orders", False))
        runner.auto_tree = bool(s.get("auto_tree", False))
        runner.auto_friends = bool(s.get("auto_friends", False))
        runner.auto_dex = bool(s.get("auto_dex", False))
        runner.auto_wish_once = bool(s.get("auto_wish_once", False))
        runner.auto_wish_ten = bool(s.get("auto_wish_ten", False))
        runner.auto_fertilize = bool(s.get("auto_fertilize", False))
        runner.keep_star_short = False
        # 只有 1 / 3 分钟的向日葵值得留在后台常亮；其它作物播完就休眠：
        # 关元服务 → 关屏锁屏 → 等待期回收 hdc 通道，到点自动拉起再种。
        try:
            minutes = float(s.get("minutes", 0) or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        short = 0 < minutes <= 3
        runner.close_star = (not short) or bool(s.get("close_star", False))
        runner.keep_star_short = short
        runner.notify_hook = self._notify
        return runner

    def _keep_awake(self, device) -> None:
        """云端没人守着手机：唤醒屏幕并把息屏时间拉长，否则一轮跑完就锁屏。"""
        try:
            device.command("shell", "power-shell", "wakeup", check_output=False)
            device.command("shell", "power-shell", "timeout", "-o", "1800000", check_output=False)
            self.log("已唤醒屏幕并把息屏时间临时设为 30 分钟（watchdog 每 45 秒续）。")
        except Exception as exc:
            self.log(f"保持亮屏失败（不影响继续）：{exc}")

    def _reload_settings(self) -> None:
        """把网页上改过的偏好合并回启动参数，供下一次 _build 使用。"""
        path = self.paths.get("prefs")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        merged = dict(self.settings or {})
        merged.update({k: v for k, v in data.items() if not str(k).startswith("_")})
        try:
            merged["interval"] = max(0.05, min(3.0, float(data.get("interval_ms", 600)) / 1000.0))
        except (TypeError, ValueError):
            pass
        mode = str(data.get("screen_mode") or "").strip().lower()
        if mode not in ("awake", "off", "blink"):
            mode = "off" if data.get("screen_off") else "awake"
        merged["screen_mode"] = mode
        self.settings = merged
        self.screen_off = mode in ("off", "blink")
        self.blink = mode == "blink"

    def _awake_watchdog(self, device) -> None:
        """每 45 秒续一次亮屏，只在「常亮」模式下工作。

        等待期（waiting）或休眠（sleeping）时一条命令都不发：连 hdc 调试连接本身都会
        让手机保持唤醒，反复下发 wakeup/suspend 正是屏幕「关了又亮」的来源。
        """
        endpoint = self.paths.get("endpoint")
        last_wake_log = 0.0
        while not self.stop.is_set() and self.state in ("running", "starting", "stopping"):
            # 用 stop.wait 代替 sleep：用户按暂停后立刻退出，不再拖 10 秒。
            if self.stop.wait(10):
                break
            if self.state not in ("running", "starting", "stopping"):
                break
            if getattr(self, "sleeping", False) or getattr(self, "waiting", False):
                continue
            # 连接已经断了：读不到界面时不要再判断「锁屏」，否则只会刷假日志。
            if not getattr(device, "device", None):
                continue
            try:
                # 执行期屏幕必须一直亮着且解锁：系统息屏只有十几秒，批次中途一黑，
                # 后面每次点击都落在锁屏上，就成了「点击响应未确认」连环失败。
                ensure = getattr(device, "ensure_awake", None)
                if ensure is not None:
                    woke = ensure()
                    if woke:
                        now = time.monotonic()
                        if now - last_wake_log >= 60:
                            last_wake_log = now
                            self.log("检测到手机锁屏，已自动唤醒并解锁。")
                    continue
                device.command("shell", "power-shell", "wakeup", timeout=15, check_output=False)
                device.command("shell", "power-shell", "timeout", "-o", "1800000", timeout=15,
                               check_output=False)
                if endpoint is not None:
                    endpoint.touch()
            except Exception:
                pass

    def wait(self, seconds):
        """兜底等待：只在非休眠路径被调用（休眠路径见 WebFarmRunner.wait）。"""
        return super().wait(seconds)

    EVENT_SWITCH = {
        "blocked": "notify_planting_blocked",
        "disconnect": "notify_disconnect",
        "paused": "notify_paused",
        "harvest": "notify_harvest",
    }

    # 偏好文件里没有这个键时的缺省：只报异常，播种/收获默认不打扰。
    EVENT_DEFAULT = {
        "notify_planting_blocked": True,
        "notify_disconnect": True,
        "notify_paused": True,
        "notify_harvest": False,
    }

    def _notify_enabled(self, switch: str) -> bool:
        """开关在用户偏好里，不在启动任务的种植参数里；每次现读，改完立刻生效。"""
        prefs = {}
        path = self.paths.get("prefs")
        if path:
            try:
                prefs = json.loads(Path(path).read_text(encoding="utf-8"))
            except Exception:
                prefs = {}
        return bool(prefs.get(switch, self.EVENT_DEFAULT.get(switch, False)))

    def _notify(self, event: str, title: str = "", text: str = "", **fields) -> None:
        """按事件推送到用户配置的外部渠道；失败只记日志，不影响任务。"""
        switch = self.EVENT_SWITCH.get(event)
        if switch and not self._notify_enabled(switch):
            return
        try:
            from app.notify_hub import compose, emit

            title, text = compose(event, title, text, **fields)
            for item in emit(self.user_id, event, title, text):
                state = "成功" if item["ok"] else item["msg"]
                self.log(f"推送 {item['kind']}：{state}")
        except Exception as exc:
            self.log(f"推送失败（不影响任务）：{exc}")

    def _sleep_screen(self, device) -> None:
        try:
            device.command("shell", "power-shell", "suspend", timeout=15, check_output=False)
        except Exception as exc:
            self.log(f"息屏失败（不影响继续）：{exc}")

    def _restore_awake(self, device) -> None:
        try:
            device.command("shell", "power-shell", "timeout", "-r", check_output=False)
        except Exception:
            pass

    def _hold_until_resume(self) -> bool:
        """重启后还没到开工时间：只等服务器上的计时器，不碰手机。返回 True 表示被停掉。"""
        delay = self.resume_at - time.time()
        if delay <= 5:
            return False
        self.state = "waiting"
        self.waiting = True
        self.log(f"距下次检查还有 {delay / 60:.0f} 分钟，只保留服务器计时器，不连手机。")
        stopped = self.stop.wait(delay)
        self.waiting = False
        if stopped:
            return True
        self.state = "starting"
        self.log("等待结束，开始本轮检查。")
        return False

    def _run(self) -> None:
        attempt = 0
        if self.resumed:
            self.log("服务重启后自动恢复上次任务")
        if self._hold_until_resume():
            self.clear_resume()
            self.state = "stopped"
            return
        # 任务活着就留一个「随时可达」的记录：进程在某一轮里被杀，下次开机立刻接着跑；
        # 进入等待后再把记录改成具体的开工时间。
        self.save_resume(0)
        auto_recover = bool(self.settings.get("auto_recover"))
        # 云端任务要扛住手机断网：给一个时间窗持续重连，而不是失败 3 次就退出。
        # 白天 30 分钟，凌晨 0-7 点按 2 小时算（夜里手机断网往往更久）。
        night = time.localtime().tm_hour < 7
        default_window = "120" if night else "30"
        recover_window = float(os.environ.get("SFA_RECONNECT_MINUTES", default_window)) * 60
        recover_deadline = None
        device = None
        endpoint = self.paths.get("endpoint")
        try:
            address = f"{self.paths['ip']}:{self.device_row['hdc_port']}"
            if endpoint is not None:
                endpoint.ensure_server()
                self.log(f"已为本账号启动独立 hdc 通道（端口 {endpoint.port}）")
            self.log(f"连接设备 {address}")
            device = Device(self.paths["hdc"], self.paths["ocr"], address, self.paths["data"], self.log,
                            env=endpoint.env if endpoint else None,
                            lock=endpoint.lock if endpoint else None,
                            tag=f"-{self.user_id}",
                            wol_port=WOL_PORT_BASE + self.user_id % 500,
                            endpoint=endpoint)
            self._connect_device(device, initial=True)
            self.log(f"连接成功，屏幕 {device.screen_size}")
            mode = str(self.settings.get("screen_mode") or "").lower()
            if mode not in ("awake", "off", "blink"):
                mode = "off" if self.settings.get("screen_off") else "awake"
            self.screen_off = mode in ("off", "blink")
            self.blink = mode == "blink"
            if self.screen_off:
                # 开工这一轮屏幕必须是亮的：这里只登记策略，不主动关屏。
                # 之前启动就 suspend，第一轮截图全黑 → device 兜底唤醒 → 每轮重复一遍。
                device.auto_wake_on_dark = True
                self._keep_awake(device)
                self.log("屏幕策略：等待期熄屏，元服务照常截图与点击。"
                         if mode == "off" else "屏幕策略：等待期熄屏，每轮检查前短暂点亮。")
            else:
                self._keep_awake(device)
            threading.Thread(target=self._awake_watchdog, args=(device,), daemon=True).start()

            while True:
                attempt += 1
                self.log(f"第 {attempt} 轮")
                runner = self._build(device)
                self.state = "running"
                try:
                    runner.run()
                    self.state = "stopped"
                    self.clear_resume()
                    self.log("任务已停止")
                    return
                except SettingsChanged:
                    # 不改手机状态：直接换新设置重建，下一轮立刻按新选项跑。
                    self.log("运行选项已更新：按新设置重新开始，下一轮立即生效。")
                    self._reload_settings()
                    attempt -= 1
                    continue
                except Exception as exc:
                    if self.stop.is_set() or not auto_recover:
                        raise
                    now = time.monotonic()
                    if recover_deadline is None:
                        recover_deadline = now + recover_window
                    left = int(recover_deadline - now)
                    if left <= 0:
                        self.state = "stopped"
                        self.clear_resume()
                        self.log(f"已连续重连 {recover_window / 60:.0f} 分钟仍未恢复，任务已暂停；"
                                 "手机恢复后在「自动种植」页点一次开始就能续跑")
                        self._notify("paused", minutes=round(recover_window / 60))
                        return
                    delay = retry_delay_seconds(exc, attempt)
                    self.log(f"本轮异常：{type(exc).__name__}: {exc}；{delay} 秒后重连（恢复窗口剩 {left} 秒）")
                    if self.stop.wait(delay):
                        raise FarmStopped("已暂停。")
                    # frp 客户端退出时，tconn 只会一直回 [Empty]。先等隧道回来，
                    # 最多等到恢复窗口耗尽；不要在断链期间反复唤醒手机。
                    if not self._wait_for_tunnel(max(1, left)):
                        if self.stop.is_set():
                            raise FarmStopped("已暂停。")
                        continue
                    try:
                        device.reset_link(restart_server=True)
                        self._connect_device(device, initial=False)
                        self.log("已重新连接手机，继续本轮任务")
                        recover_deadline = None
                    except Exception as conn_exc:
                        self.log(f"重连失败：{conn_exc}")
        except Exception as exc:
            if self.stop.is_set():
                # 用户自己按的暂停不算故障：不报错、不发邮件、不留断点。
                self.state = "stopped"
                self.error = ""
                self.clear_resume()
                self.log("任务已停止（手动）")
                return
            self.state = "error"
            self.clear_resume()
            self.error = _humanize(f"{type(exc).__name__}：{exc}")
            self.log(f"任务异常：{self.error}")
            text = str(exc)
            offline = any(key in text for key in (
                "连接", "connect", "HDC", "hdc", "超时", "timeout", "frp", "隧道"))
            self._notify("disconnect" if offline else "blocked", reason=self.error)
        finally:
            if self.stop.is_set():
                # 手动停止后手机保持原样：不再唤醒、不再关屏、不再续亮屏。
                self.state = "stopped"
                self.error = ""
                endpoint = (self.paths or {}).get("endpoint")
                try:
                    if endpoint is not None and endpoint.release():
                        self.log("已断开本账号 hdc 通道，任务停止后手机不再被连接唤醒。")
                except Exception as exc:
                    self.log(f"断开 hdc 通道失败（不影响停止）：{exc}")
            else:
                try:
                    if device is not None:
                        if getattr(self, "screen_off", False):
                            self._sleep_screen(device)
                        else:
                            self._restore_awake(device)
                except Exception:
                    pass

    def snapshot(self) -> dict:
        return {
            "user_id": self.user_id,
            "state": self.state,
            "waiting": bool(getattr(self, "waiting", False)),
            "error": self.error,
            "started": self.started,
            "settings": self.settings,
            "logs": list(self.logs)[-300:],
        }


class ServerBusy(RuntimeError):
    """并发任务已满：直接告诉用户排队，而不是全部一起跑拖死机器。"""


def pending_resumes(root) -> list[tuple[int, float]]:
    """扫描所有用户的 resume.json，返回 (user_id, 下次开工时间)；坏文件顺手删掉。"""
    items = []
    for path in sorted(Path(root).glob("*/resume.json")):
        try:
            uid = int(path.parent.name)
            next_ts = float(json.loads(path.read_text(encoding="utf-8")).get("next_ts") or 0)
        except Exception:
            path.unlink(missing_ok=True)
            continue
        items.append((uid, next_ts))
    return items


# 画面/批次类异常：重开一轮只会重复「拉起元服务→截图→失败→关元服务」，
# 手机被反复唤醒。这类错误最少等 1 分钟，让画面和花园状态稳定下来。
CONTENT_ERRORS = {
    "GardenPositionUnavailable",
    "PostBatchGardenUnavailable",
    "PlotResponseUnconfirmed",
    "SeedBarUnavailable",
    "FarmNeedsReview",
    "CaptureUnavailable",
    "FarmForegroundUnavailable",
}


def retry_delay_seconds(exc: BaseException, attempt: int) -> float:
    """两轮之间的重试间隔：连接类逐步退避，画面类给足稳定时间。"""
    if type(exc).__name__ in CONTENT_ERRORS:
        return 60.0
    return float(min(60, 5 * max(1, attempt)))


class TaskManager:
    ACTIVE = ("starting", "running", "stopping")
    def __init__(self) -> None:
        self.sessions: dict[int, TaskSession] = {}
        self._lock = threading.Lock()

    # ---------- 名额 ----------
    @staticmethod
    def _active_of(session: TaskSession) -> bool:
        """等待期（只留计时器）不占并发名额。"""
        if getattr(session, "waiting", False):
            return False
        return session.state in TaskManager.ACTIVE

    def active_count(self) -> int:
        return sum(1 for s in self.sessions.values() if self._active_of(s))

    def capacity(self) -> dict:
        from . import limits

        running = self.active_count()
        waiting = sum(1 for s in self.sessions.values() if getattr(s, "waiting", False))
        return {"max": limits.MAX_TASKS, "running": running, "waiting": waiting,
                "left": max(0, limits.MAX_TASKS - running)}

    def get(self, user_id: int) -> TaskSession | None:
        return self.sessions.get(user_id)

    def start(self, user_id: int, device_row: dict, settings: dict, paths: dict,
              resumed: bool = False, resume_at: float = 0.0) -> "TaskSession":
        from . import limits

        with self._lock:
            old = self.sessions.get(user_id)
            if old and old.state in TaskManager.ACTIVE:
                alive = old.thread.is_alive()
                if alive and not old.stop.is_set() and old.state != "stopping":
                    raise RuntimeError("任务已在运行，请先停止")
                # 用户刚按过暂停：等旧线程真正退出再启动，避免两个线程抢同一台手机。
                # 旧线程可能在执行一条 hdc 批量命令，最多给它 20 秒。
                if alive:
                    join = getattr(old.thread, "join", None)
                    if join is not None:
                        join(timeout=20)
                if old.thread.is_alive():
                    raise RuntimeError("上一个任务正在停止，请稍候再试")
                # 线程退了、状态没落地：按已停止处理，别把用户永久挡在门外
                old.state = "stopped"
                old.error = ""
            if old is not None:
                # 等待中的旧计时器作废，避免重启后两个线程抢同一台手机
                old.stop.set()
                if old.thread.is_alive():
                    join = getattr(old.thread, "join", None)
                    if join is not None:
                        join(timeout=5)
            # 顺手清理早就结束的会话，避免几十个用户的日志一直挂在内存里
            for uid, s in list(self.sessions.items()):
                if not self._active_of(s) and time.time() - s.started > 3600:
                    self.sessions.pop(uid, None)
            running = sum(1 for s in self.sessions.values() if self._active_of(s))
            if running >= limits.MAX_TASKS:
                raise ServerBusy(
                    f"服务器繁忙：同时最多 {limits.MAX_TASKS} 个任务在跑（当前 {running} 个），"
                    "请过几分钟再启动")
            session = TaskSession(user_id, device_row, settings, paths,
                                  resumed=resumed, resume_at=resume_at)
            self.sessions[user_id] = session
            session.start()
            return session

    def stop(self, user_id: int) -> bool:
        session = self.sessions.get(user_id)
        if not session:
            return False
        session.stop.set()
        session.clear_resume()
        if session.thread.is_alive():
            session.state = "stopping"
            session.log("收到停止指令")
            # 等待期只是计时器，通常立刻退出；执行期最多等一条 hdc 命令跑完。
            session.thread.join(timeout=10)
        if not session.thread.is_alive() and session.state != "stopped":
            # 线程已退出但状态没落地（例如刚好停在异常分支）：这里收尾，别占并发名额
            session.state = "stopped"
            session.error = ""
            session.log("任务已停止（手动）")
        return True


manager = TaskManager()
