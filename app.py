import csv
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import numpy as np
from PIL import Image, ImageChops, ImageStat, ImageTk
from farm import (FRIEND_REFRESH_SPEED, GARDEN_SWIPE_SPEED_RANGE, SEEDBAR_SCROLL_SPEED,
                  FarmDeviceLocked, FarmRunner, FarmStopped, FarmVision, STAR_BUNDLE, VIRTUAL,
                  next_check_seconds, runner_next_check_seconds, run_scheduled_cycle)
from diagnostics import AuditLog
from friend_search import FriendSearch
from page_positions import REFERENCE_SIZE, PagePositions, map_point
from local_model_install import install as install_local_model, installed as local_model_installed
from seedbar_calibration import seed_template_path
from crops import (PRESETS, CHOICES, CUSTOM, ALL_FRIEND_CROPS, FRIEND_CROP_CHOICES,
                   canonical_crop_name, template_path, save_template)
from scheduling import (HARVEST_REMINDER, LOCK_PAUSE_REMINDER, REMINDER_START_WINDOW, FarmRunLock, ScheduleError,
                        arm_job, cancel_job, read_job)
from scheduled_run import execute_scheduled
from harvest_reminder import (arm_harvest_reminder, arm_lock_pause_test, execute_harvest_reminder,
                              reminder_test_data, reminder_test_pending, next_harvest_at)
from version import __version__
from garden_control import (close_star_after_planting, GardenControl, GardenCoordinator,
                            RECOVERY_BACKOFF, RECOVERY_INTERVAL, run_scheduled_with_recovery)
from garden_capture import GardenCapture, HELPER_PATH
from garden_alerts import HDC_SERVER_HELP, HdcServerUnavailable, failure_help, is_connection_failure
from garden_orders import GardenOrders, ORDER_SCROLL_SPEED, ORDER_SCROLL_SPEED_RANGE, OrderVision
from screen_awake import ScreenAwake
from douyin_monitor import (DOUYIN, DouyinMonitor, HdcClient, WolTcp, WolResponseError,
                            require_placement_capabilities, validate_placement,
                            placement_matches, placement_label)
from wol_control import WolControlLock
from wol_notifications import (NOTIFICATION_FORWARD_PORT, PhoneRejected, PhoneUnavailable, WolGardenAlerts,
                               ensure_wol_forward, pair_phone, setup_harvest_subscription)
from wol_qr_pairing import pair_phone_with_qr, qr_image
from wol_push import PublicPushConfig, public_device_id

ROOT = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
DATA = ROOT / 'data'
DATA.mkdir(exist_ok=True)
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
PHONE_SIZE = REFERENCE_SIZE
BUNDLED_HDC = ROOT / 'tools' / 'hdc' / 'hdc.exe'
BUNDLED_OCR = ROOT / 'tools' / 'tesseract' / 'tesseract.exe'
HDC_DEFAULT = BUNDLED_HDC if BUNDLED_HDC.exists() else Path.home() / 'AppData/Local/OpenHarmony/Sdk/23/toolchains/hdc.exe'
OCR_DEFAULT = BUNDLED_OCR if BUNDLED_OCR.exists() else Path(r'D:\Program Files\Tesseract-OCR\tesseract.exe')

class AccountProblem(Exception):
    """The current account can be skipped; next account will re-check the page."""

class ConfirmationUncertain(AccountProblem):
    """An add click may have been sent; do not retry automatically."""

def load_history(path):
    history = {}
    if not path.exists():
        return history
    with path.open('r', encoding='utf-8-sig', newline='') as file:
        for row in csv.reader(file):
            if len(row) >= 3 and re.fullmatch(r'\d{10}', row[1]):
                history[row[1]] = row[2]
    return history


def load_tcp_history(path):
    """Keep only validated host:port strings; old or damaged data is ignored."""
    try:
        addresses = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(addresses, list):
        return []
    unique = []
    for address in addresses:
        if (isinstance(address, str) and re.fullmatch(r'[A-Za-z0-9._-]+:\d{1,5}', address)
                and address not in unique):
            unique.append(address)
        if len(unique) == 10:
            break
    return unique


def remember_tcp_address(path, address):
    if not isinstance(address, str) or not re.fullmatch(r'[A-Za-z0-9._-]+:\d{1,5}', address):
        return load_tcp_history(path)
    history = [address] + [item for item in load_tcp_history(path) if item != address]
    history = history[:10]
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)
    return history

def should_skip(status, retry_errors=False):
    if status is None:
        return False
    return not (retry_errors and status.startswith('异常跳过：'))

def write_result(path, account, result):
    with path.open('a', newline='', encoding='utf-8-sig') as file:
        csv.writer(file).writerow([time.strftime('%Y-%m-%d %H:%M:%S'), account, result])

def process_batch(device, accounts, history, retry_errors, stop, log, results_path, on_result=None):
    counts = {'已完成': 0, '异常': 0, '待确认': 0, '历史跳过': 0}
    for index, account in enumerate(accounts, 1):
        if stop.is_set():
            log('已暂停。')
            return
        if should_skip(history.get(account), retry_errors):
            counts['历史跳过'] += 1
            log(f'{account}：历史中已处理，跳过。')
            if on_result:
                on_result(account, history[account])
            continue
        log(f'正在处理 {index}/{len(accounts)}：{account}')
        try:
            result = device.add_one(account)
        except ConfirmationUncertain as exc:
            result = '结果待确认：' + str(exc)
        except AccountProblem as exc:
            result = '异常跳过：' + str(exc)
        if result.startswith('结果待确认：'):
            counts['待确认'] += 1
        elif result.startswith('异常跳过：'):
            counts['异常'] += 1
        else:
            counts['已完成'] += 1
        write_result(results_path, account, result)
        history[account] = result
        if on_result:
            on_result(account, result)
        log(f'{account}：{result}')
        if any(not should_skip(history.get(next_account), retry_errors)
               for next_account in accounts[index:]):
            time.sleep(1)
    log(f"本次结束：已完成 {counts['已完成']}，异常 {counts['异常']}，待确认 {counts['待确认']}，历史跳过 {counts['历史跳过']}。已发出的申请需要对方接受。")

def wake_selected_device(device, target):
    if not target: raise RuntimeError('未确认目标设备')
    pinned = Device(device.hdc, device.ocr)
    pinned.device = target
    result = pinned.command('shell', 'power-shell', 'wakeup', timeout=5)
    if re.search(r'need connect.key|\[Empty\]|not connected', result, re.I):
        raise RuntimeError(result)


class NoAuthorizedUsbPhone(RuntimeError):
    def __init__(self, message='需要恰好连接一台已授权手机，当前检测到 0 台。请检查 USB 调试和手机授权。'):
        super().__init__(message)


class Device:
    def __init__(self, hdc, ocr, address='', on_connected=None, *, log=None):
        self.hdc, self.ocr = hdc, ocr
        self.address = address.strip()
        self.device = None
        self.screen_size = None
        self.on_connected = on_connected
        self.log = log
        self.garden_capture = None
        self._page_positions = {}
        self._friend_search = None

    def command(self, *args, timeout=25, check_output=True, executable=None):
        cmd = [executable or self.hdc]
        if self.device:
            cmd += ['-t', self.device]
        p = subprocess.run(cmd + list(args), capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=timeout, creationflags=NO_WINDOW)
        # On some Windows/PyInstaller setups a captured stream may be None.
        output = '\n'.join(part for part in (p.stdout, p.stderr) if part).strip()
        if check_output and re.search(r'\bConnect server failed\b', output, re.I):
            raise HdcServerUnavailable(output)
        if p.returncode or (check_output and re.search(r'\b(fail(?:ed)?|error)\b', re.sub('No Error', '', output, flags=re.I), re.I)):
            raise RuntimeError(output or 'HDC 命令失败')
        return output

    def _connection_step(self, label, action, *, show_output=False):
        if self.log is None:
            return action()
        started = time.monotonic()
        try:
            result = action()
        except Exception as exc:
            detail = ' '.join(str(exc).split())[:600] or type(exc).__name__
            self.log(f'HDC 连接检查｜{label}失败（{time.monotonic() - started:.2f} 秒）｜{detail}')
            raise
        detail = ''
        if show_output:
            output = ' '.join(result.split())[:600] or '无输出'
            detail = f'｜{output}'
        self.log(f'HDC 连接检查｜{label}完成（{time.monotonic() - started:.2f} 秒）{detail}')
        return result

    def _probe_hdc_server(self):
        def probe():
            output = self.command('checkserver', timeout=5)
            if not re.search(r'\bserver version:\s*\S', output, re.I):
                raise HdcServerUnavailable(f'未得到服务端版本：{output or "无输出"}')
            return output

        return self._connection_step('checkserver 探测电脑端服务', probe, show_output=True)

    def _connect_command(self, label, *args, show_output=False):
        try:
            return self._connection_step(label, lambda: self.command(*args), show_output=show_output)
        except HdcServerUnavailable:
            try:
                self._probe_hdc_server()
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                raise HdcServerUnavailable(HDC_SERVER_HELP) from exc
            return self._connection_step(label + '重试', lambda: self.command(*args, timeout=10),
                                         show_output=show_output)

    def log_target_details(self, targets):
        try:
            output = self.command('list', 'targets', '-v', timeout=4)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            output = ''
        details = {}
        for line in output.splitlines():
            parts = line.split(maxsplit=3)
            if len(parts) >= 3 and parts[1] in ('TCP', 'USB', 'UART', 'BT') and parts[2] in (
                    'Connected', 'Offline', 'Ready', 'Unauthorized', 'Unknown'):
                details[parts[0]] = parts[1], parts[2]
        selected = self.address or (targets[0] if len(targets) == 1 else '')
        for target in dict.fromkeys([*targets, *details]):
            transport, state = details.get(target, ('类型未知', '在目标列表中'))
            marker = '｜当前目标' if target == selected else ''
            self.log(f'HDC 设备｜{target}｜{transport}｜{state}{marker}')

    def connect(self):
        self.device = None
        self.screen_size = None
        self._page_positions.clear()
        self._friend_search = None
        if self.log is not None:
            mode = f'TCP {self.address}' if self.address else 'USB'
            server_port = os.environ.get('OHOS_HDC_SERVER_PORT') or '未设置（HDC 默认值）'
            self.log(f'HDC 连接检查｜{mode}｜程序：{self.hdc}｜OHOS_HDC_SERVER_PORT：{server_port}')
        if self.address:
            if not re.fullmatch(r'[A-Za-z0-9._-]+:\d{1,5}', self.address):
                raise RuntimeError('TCP 地址格式应为主机:端口，例如 127.0.0.1:15555。')
            try:
                self._connect_command('tconn 请求', 'tconn', self.address, show_output=True)
            except HdcServerUnavailable:
                raise
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(f'无线 HDC 连接失败：{exc}') from exc
        output = self._connect_command('list targets 查询设备', 'list', 'targets')
        targets = [x.strip() for x in output.splitlines() if x.strip() and '[Empty]' not in x]
        if self.log is not None:
            summary = f'发现 {len(targets)} 台设备'
            if self.address:
                target_status = '在' if self.address in targets else '不在'
                summary += f'，指定 TCP 目标{target_status}列表中'
            self.log(f'HDC 连接检查｜{summary}。')
            if len(targets) > 1:
                self.log_target_details(targets)
        if self.address:
            if self.address not in targets:
                raise RuntimeError(f'TCP 目标 {self.address} 未连接，未切换到其他设备。')
            targets = [self.address]
        if not targets:
            raise NoAuthorizedUsbPhone()
        if len(targets) != 1:
            raise RuntimeError(f'需要恰好连接一台已授权手机，当前检测到 {len(targets)} 台。请检查 USB 调试和手机授权。')
        self.device = targets[0]
        image = self._connection_step('获取验证截图', lambda: self.screenshot('connection', raw=True))
        self.set_screen_size(image.size)
        if self.address and self.on_connected:
            self.on_connected(self.address)
        return self.device

    def running_hdc_executable(self):
        # DevEco Studio can run a different HDC version from the selected client.
        # Preserve that server version when its executable is available.
        powershell = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        if os.name == 'nt' and powershell.is_file():
            try:
                process = subprocess.run(
                    [str(powershell), '-NoProfile', '-NonInteractive', '-Command',
                     '[Console]::OutputEncoding = [Text.Encoding]::UTF8; '
                     'Get-Process -Name hdc -ErrorAction SilentlyContinue | '
                     'Select-Object -ExpandProperty Path -Unique'],
                    capture_output=True, text=True, encoding='utf-8', errors='replace',
                    timeout=5, creationflags=NO_WINDOW)
                paths = {Path(line.strip().lstrip('\ufeff')) for line in process.stdout.splitlines()
                         if line.strip()}
                if process.returncode == 0 and len(paths) == 1:
                    path = paths.pop()
                    if path.name.lower() == 'hdc.exe' and path.is_file():
                        return str(path)
            except (OSError, subprocess.TimeoutExpired):
                pass
        return self.hdc

    def recover_tcp(self, stop, log):
        if not self.address:
            raise ValueError('请先填写要恢复的手机 TCP 地址。')
        if not re.fullmatch(r'[A-Za-z0-9._-]+:\d{1,5}', self.address):
            raise ValueError('TCP 地址格式应为主机:端口。')
        if stop.is_set():
            raise InterruptedError('已取消恢复无线 HDC。')
        self.device = None
        log(f'正在按当前 HDC 配置重启电脑端服务，随后重新连接 {self.address}。')
        self._connection_step('start -r 重启电脑端服务', lambda: self.command('start', '-r', timeout=12))
        if stop.is_set():
            raise InterruptedError('已取消恢复无线 HDC。')
        return self.connect()

    def recover_usb(self, stop, log):
        if self.address:
            raise RuntimeError('请清空 TCP 地址，再恢复 USB 连接。')
        try:
            return self.connect()
        except NoAuthorizedUsbPhone:
            pass
        if stop.is_set():
            raise InterruptedError('已取消恢复 USB 连接。')
        log('仍未发现已授权手机，正在重启电脑端 HDC。')
        self.command('start', '-r', timeout=12, executable=self.running_hdc_executable())
        for attempt in range(6):
            if stop.is_set():
                raise InterruptedError('已取消恢复 USB 连接。')
            try:
                return self.connect()
            except NoAuthorizedUsbPhone:
                if attempt < 5 and stop.wait(1):
                    raise InterruptedError('已取消恢复 USB 连接。')
        raise NoAuthorizedUsbPhone('HDC 已重启，仍检测到 0 台已授权手机。请解锁手机、重新插拔 USB，并确认调试授权。')

    def set_screen_size(self, size):
        if size[0] >= size[1]:
            raise RuntimeError(f'当前截图为 {size[0]}×{size[1]}，请切换到手机竖屏后重试。')
        if self.screen_size is not None and self.screen_size != size:
            raise RuntimeError(f'手机画面从 {self.screen_size} 变为 {size}，请重新连接并识别页面。')
        self.screen_size = size

    def page_positions(self, page):
        if not self.device or not self.screen_size:
            raise RuntimeError('请先连接手机并确认屏幕尺寸。')
        if page not in self._page_positions:
            self._page_positions[page] = PagePositions(DATA, self.device, self.screen_size, page,
                                                       log=None if page == 'farm_seedbar' else self.log)
        return self._page_positions[page]

    def phone_point(self, point):
        return map_point(point, PHONE_SIZE, self.screen_size or PHONE_SIZE)

    def click(self, x, y):
        self.garden_input(((x, y),), 'shell', 'uitest', 'uiInput', 'click', str(x), str(y))

    def garden_input(self, points, *args, **kwargs):
        if self.garden_capture is None:
            return self.command(*args, **kwargs)
        with self.garden_capture.input_guard(points):
            return self.command(*args, **kwargs)

    def reconnect_expected(self, expected):
        try:
            actual = self.connect()
            if actual != expected:
                raise ConnectionError(f'设备已变化：正在等待原设备 {expected}，当前设备 {actual}。')
        except Exception:
            self.device = expected
            self.screen_size = None
            self._page_positions.clear()
            self._friend_search = None
            raise
        return actual

    def check_connection(self, target, timeout):
        if not target:
            raise ValueError('未确认 HDC 探测目标。')
        pinned = Device(self.hdc, self.ocr)
        pinned.device = target
        result = pinned.command('shell', 'echo', 'star-friend-online', timeout=timeout)
        if 'star-friend-online' not in result.splitlines():
            raise ConnectionError(result or '指定设备未响应 HDC 探测。')

    def window_layout(self):
        result = self.command('shell', 'uitest', 'dumpLayout')
        match = re.search(r'DumpLayout saved to:\s*(/[^\s]+\.json)', result)
        if not match:
            raise RuntimeError('无法获取前台窗口信息。')
        raw = self.command('shell', 'cat', match.group(1), check_output=False)
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise RuntimeError('前台窗口信息无法解析。') from exc
        if not isinstance(data, dict):
            raise RuntimeError('前台窗口信息格式不正确。')
        return data

    @staticmethod
    def layout_nodes(node):
        if not isinstance(node, dict): return
        yield node
        for child in node.get('children') or []:
            yield from Device.layout_nodes(child)

    @staticmethod
    def focused_sceneboard_roots(data, marker):
        roots = []
        for node in data.get('children') or []:
            attrs = node.get('attributes') or {}
            if (attrs.get('type') != 'WindowScene' or attrs.get('bundleName') != 'com.ohos.sceneboard'
                or str(attrs.get('focused', '')).lower() != 'true'
                or str(attrs.get('visible', 'true')).lower() == 'false'):
                continue
            if any(attrs.get('id') == marker and str(attrs.get('visible', 'true')).lower() != 'false'
                   for attrs in (n.get('attributes') or {} for n in Device.layout_nodes(node))):
                roots.append(node)
        return roots

    @staticmethod
    def focused_desktop_roots(data):
        return Device.focused_sceneboard_roots(data, 'SCBDesktop_Flex_Desktop')

    def foreground_bundles(self):
        data = self.window_layout()
        if self.focused_sceneboard_roots(data, 'ScreenLockRootComponent'):
            raise FarmDeviceLocked()
        found = set()
        def visit(node):
            if not isinstance(node, dict): return
            attrs = node.get('attributes') or {}
            if (str(attrs.get('type', '')).lower() == 'root' and
                str(attrs.get('focused', '')).lower() == 'true' and
                str(attrs.get('visible', 'true')).lower() != 'false' and attrs.get('bundleName')):
                found.add(str(attrs['bundleName']))
            for child in node.get('children') or []: visit(child)
        visit(data)
        if self.focused_desktop_roots(data):
            found.add('com.ohos.sceneboard.desktop')
        if not found:
            raise RuntimeError('未能确认前台应用，可能处于锁屏或系统弹窗。')
        return found

    def start_star_service(self):
        try:
            return self.command('shell', 'aa', 'start', '-a', 'EntryAbility', '-b', STAR_BUNDLE)
        except RuntimeError as exc:
            if re.search(r'\b10106102\b', str(exc)):
                raise FarmDeviceLocked(10106102) from exc
            raise

    def set_overlay_visibility(self, visible):
        """Suppress/restore existing WOL windows without changing user switches."""
        if type(visible) is not bool:
            raise ValueError('悬浮窗显示目标必须为布尔值')
        target = self.device
        if not target:
            raise RuntimeError('未确认目标设备，不能控制悬浮窗')
        with WolControlLock(DATA):
            cancel = threading.Event()
            hdc, tcp = None, None
            try:
                hdc = HdcClient(self.hdc, cancel)
                hdc.target(target)
                ensure_wol_forward(hdc, target)
                tcp = WolTcp(cancel, port=NOTIFICATION_FORWARD_PORT)
                require_placement_capabilities(tcp.request('ping'))
                response = tcp.request('status')
                validate_placement(response)
                if not response['enabledCount']:
                    return placement_label(response)
                placement = 'restored' if visible else 'offscreen'
                if not placement_matches(response, placement):
                    def current():
                        if self.device != target:
                            raise InterruptedError('目标设备已变化，取消悬浮窗控制')
                        hdc.target(target)
                    response = tcp.request('setPlacement', placement=placement, before_write=current)
                return placement_label(response)
            except WolResponseError as exc:
                # Keep native evidence, including partial completion; never
                # replay the lease or fall back to setAll/aa start.
                folder = DATA / 'logs'
                folder.mkdir(parents=True, exist_ok=True)
                with (folder / 'wol_control_diagnostics.jsonl').open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(dict(event='star_overlay', device=target,
                                                 visible=visible, response=exc.response), ensure_ascii=False) + '\n')
                raise
            finally:
                if tcp: tcp.close()
                if hdc: hdc.close()

    def desktop_star_card(self):
        data = self.window_layout()
        roots = self.focused_desktop_roots(data)
        if len(roots) != 1:
            raise RuntimeError('当前不是可确认的手机桌面，不能点击星空卡片。')
        cards = []
        width, height = self.screen_size or PHONE_SIZE
        for node in self.layout_nodes(roots[0]):
            attrs = node.get('attributes') or {}
            if (not str(attrs.get('id', '')).startswith('FormStackView_' + STAR_BUNDLE + '_') or
                    str(attrs.get('visible', 'true')).lower() == 'false'):
                continue
            bounds = self.node_box(attrs)
            if bounds is None:
                continue
            x1, y1, x2, y2 = bounds
            if 0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height and x2-x1 >= width*.08 and y2-y1 >= height*.035:
                cards.append(((x1+x2)//2, (y1+y2)//2))
        if len(cards) > 1:
            raise RuntimeError('桌面发现多个星空卡片，无法安全选择。')
        return cards[0] if cards else None

    @staticmethod
    def node_box(attrs):
        match = re.fullmatch(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', str(attrs.get('bounds', '')))
        return tuple(map(int, match.groups())) if match else None

    def comment_region(self, image, force=False):
        positions = self.page_positions('douyin_comments')
        width, height = image.size
        candidates = set()
        for attrs in self.foreground_nodes(DOUYIN):
            if (str(attrs.get('scrollable', '')).lower() != 'true' or
                    str(attrs.get('visible', 'true')).lower() == 'false'):
                continue
            box = self.node_box(attrs)
            if box is None:
                continue
            left, top, right, bottom = box
            if (0 <= left < right <= width and 0 <= top < bottom <= height and
                    right - left >= width*.55 and height*.22 <= bottom - top <= height*.90
                    and bottom >= height*.68):
                candidates.add(box)
        if len(candidates) == 1:
            box = candidates.pop()
            positions.save(replace=force, scroll=box)
            return box
        if len(candidates) > 1:
            # A comment sheet and the covered video can both expose scrollable nodes.
            # Confirm the visible, centered comment count before choosing where to swipe.
            top = round(height * .07)
            header_image = image.crop((0, top, width, round(height * .75)))
            tsv = self.recognize(header_image, 'comment_header', 'chi_sim+eng', '11', tsv=True)
            header = self.comment_count_header(tsv, top, width, height)
            if header is not None:
                box = self.comment_box_below_header(candidates, header, width, height)
                if box is not None:
                    positions.save(replace=force, scroll=box)
                    return box
            raise RuntimeError('抖音页面有多个可能的滚动列表，未能确认评论区位置。请收起回复或其他面板后重试。')
        # Locate a visible header when the list is drawn without UiTest nodes.
        cached = None if force else positions.box('header')
        regions = [(0, round(height*.07), width, round(height*.75))]
        if cached and cached[2] <= width and cached[3] <= height:
            regions.insert(0, cached)
        for left, top, right, bottom in regions:
            header = image.crop((left, top, right, bottom))
            tsv = self.recognize(header, 'comment_header', 'chi_sim+eng', '11', tsv=True)
            headers = set()
            for row in tsv.splitlines():
                fields = row.split('\t', 11)
                if (len(fields) == 12 and fields[0] == '5' and
                        re.search('评论|消息|私信', fields[11]) and all(s.isdecimal() for s in fields[6:10])):
                    x, y, w, h = map(int, fields[6:10])
                    headers.add((left+x, top+y, left+x+w, top+y+h))
            if len(headers) == 1:
                _, y, _, y2 = headers.pop()
                box = (0, y2, width, round(height*.94))
                positions.save(replace=force, scroll=box,
                               header=(0, max(0, y-height//42), width, min(height, y2+height//42)))
                return box
        raise RuntimeError('未能唯一定位抖音评论或消息列表，请打开对应页面后重试。')

    @staticmethod
    def comment_count_header(tsv, top, width, height):
        lines = {}
        for row in tsv.splitlines():
            fields = row.split('\t', 11)
            if (len(fields) != 12 or fields[0] != '5' or not fields[11].strip()
                    or not all(part.isdecimal() for part in fields[6:10])):
                continue
            x, y, w, h = map(int, fields[6:10])
            lines.setdefault(tuple(fields[1:5]), []).append((x, top + y, x + w, top + y + h, fields[11]))
        headers = []
        for words in lines.values():
            words.sort(key=lambda word: word[0])
            caption = re.sub(r'\s+', '', ''.join(word[4] for word in words))
            if not re.fullmatch(r'[0-9]+(?:[.,][0-9]+)?[万亿]?条评论', caption):
                continue
            left = words[0][0]
            right = max(word[2] for word in words)
            y = min(word[1] for word in words)
            bottom = max(word[3] for word in words)
            if (abs((left + right) / 2 - width / 2) <= width * .12
                    and 0 < right - left <= width * .42 and 0 < bottom - y <= height * .04):
                headers.append((left, y, right, bottom))
        return headers[0] if len(headers) == 1 else None

    @staticmethod
    def comment_box_below_header(candidates, header, width, height):
        title_bottom = header[3]
        # Allow a small margin for lists whose outer bounds include the title.
        matches = [(left, max(top, title_bottom), right, min(bottom, round(height * .94)))
                   for left, top, right, bottom in candidates
                   if header[1] - height * .04 <= top <= title_bottom + height * .12
                   and left <= header[0] and right >= header[2]]
        if not matches:
            return None
        # Nested nodes can describe the same sheet. Swipe inside their shared area.
        left = max(box[0] for box in matches)
        top = max(box[1] for box in matches)
        right = min(box[2] for box in matches)
        bottom = min(box[3] for box in matches)
        if (right - left >= width * .55 and bottom - top >= height * .22
                and bottom - top >= .75 * max(box[3] - box[1] for box in matches)):
            return left, top, right, bottom
        return None

    def swipe(self, box):
        left, top, right, bottom = box
        x = (left + right) // 2
        span = bottom - top
        start = top + round(span*.78)
        end = top + round(span*.27)
        self.garden_input(((x, start), (x, end)),
                          'shell', 'uitest', 'uiInput', 'swipe', str(x), str(start), str(x), str(end), '600')

    def screenshot(self, label, *, raw=False):
        self.last_screenshot_timing = None
        started = time.perf_counter()
        if not raw and self.garden_capture is not None:
            image = self.garden_capture.screenshot()
            self.last_screenshot_timing = f'防烧屏取图链路 {(time.perf_counter() - started) * 1000:.0f} 毫秒'
            return image
        remote = '/data/local/tmp/star_friend_assistant.jpeg'
        local = DATA / (label + '.jpg')
        self.command('shell', 'snapshot_display', '-f', remote)
        captured = time.perf_counter()
        self.command('file', 'recv', remote, str(local))
        transferred = time.perf_counter()
        with Image.open(local) as im:
            self.set_screen_size(im.size)
            image = im.convert('RGB')
        self.last_screenshot_timing = (f'手机截图 {(captured-started)*1000:.0f}、传回 {(transferred-captured)*1000:.0f}、'
                                       f'解码 {(time.perf_counter()-transferred)*1000:.0f} 毫秒')
        return image

    def recognize(self, im, name, language='eng', psm='6', whitelist=None, *, tsv=False):
        path = DATA / (name + '.png')
        im.save(path)
        args = [self.ocr, str(path), 'stdout', '-l', language, '--psm', psm]
        if whitelist:
            args += ['-c', 'tessedit_char_whitelist=' + whitelist]
        if tsv:
            args.append('tsv')
        environment = os.environ.copy()
        tessdata = Path(self.ocr).resolve().parent / 'tessdata'
        if tessdata.is_dir():
            environment['TESSDATA_PREFIX'] = str(tessdata)
        p = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30, creationflags=NO_WINDOW, env=environment)
        if p.returncode:
            raise RuntimeError('OCR 失败：' + (p.stderr or p.stdout or '没有错误详情'))
        return p.stdout or ''

    def id_on_screen(self, im):
        region = im.crop((175, 780, 600, 880)).convert('L')
        binary = region.point(lambda pixel: 0 if pixel < 150 else 255).resize((1275, 300))
        line = region.resize((1275, 300))
        first = re.sub(r'\D', '', self.recognize(binary, 'input_binary', psm='7', whitelist='0123456789'))
        second = re.sub(r'\D', '', self.recognize(line, 'input_line', psm='13', whitelist='0123456789'))
        if first == second:
            return first
        # When the system input panel is visible it mirrors the field in black text.
        # Accept a complete value only if both reads of that separate region agree
        # with one read of the original field. Never select a value just because it
        # matches the account we intended to type.
        mirror = im.crop((170, 1550, 650, 1665)).convert('L')
        mirror_binary = mirror.point(lambda pixel: 0 if pixel < 150 else 255)
        size = (mirror.width * 3, mirror.height * 3)
        third = re.sub(r'\D', '', self.recognize(mirror_binary.resize(size), 'input_mirror_binary', psm='7', whitelist='0123456789'))
        fourth = re.sub(r'\D', '', self.recognize(mirror.resize(size), 'input_mirror_line', psm='13', whitelist='0123456789'))
        if len(third) == 10 and third == fourth and third in (first, second):
            return third
        raise AccountProblem(f'输入框识别结果不一致（{first or "空"} / {second or "空"}；输入法 {third or "空"} / {fourth or "空"}）')

    def result_text(self, im):
        region = im.crop((845, 1080, 1150, 1220)).resize((915, 420))
        return re.sub(r'\s+', '', self.recognize(region, 'result_ocr', 'chi_sim+eng', '6'))

    def blue_button_text(self, im):
        a = np.asarray(im)[1115:1195, 900:1110]
        spread = a.max(axis=2).astype(int) - a.min(axis=2).astype(int)
        white = (a[:, :, 0] > 175) & (a[:, :, 1] > 210) & (a[:, :, 2] > 210) & (spread < 45)
        region = Image.fromarray(np.where(white, 0, 255).astype('uint8')).resize((1050, 400))
        return re.sub(r'\s+', '', self.recognize(region, 'blue_ocr', 'chi_sim', '7'))

    def foreground_nodes(self, bundle):
        try:
            data = self.window_layout()
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            return
        # UiTest reports the bundle on focused roots, but some child nodes omit it.
        for node in self.layout_nodes(data):
            attrs = node.get('attributes') or {}
            if (str(attrs.get('type', '')).lower() == 'root' and attrs.get('bundleName') == bundle
                    and str(attrs.get('focused', '')).lower() == 'true'):
                for child in self.layout_nodes(node):
                    yield child.get('attributes') or {}

    def search_input_point(self, view):
        expected = self.phone_point(view.point((360, 840)))
        icon_x, icon_y = self.phone_point(view.point((1037, 840)))
        width, height = self.screen_size or PHONE_SIZE
        inputs = set()
        for attrs in self.foreground_nodes(STAR_BUNDLE):
            if (str(attrs.get('type', '')).lower() not in ('textinput', 'inputtext', 'textfield', 'edittext')
                    or str(attrs.get('visible', 'true')).lower() == 'false'
                    or str(attrs.get('enabled', 'true')).lower() == 'false'):
                continue
            box = self.node_box(attrs)
            if box is None:
                continue
            left, top, right, bottom = box
            if (0 <= left < right <= width and 0 <= top <= icon_y < bottom <= height
                    and right - left >= width*.25 and left <= expected[0] < right
                    and right <= icon_x + width*.09):
                # Prefer the left side of the field, away from the clear icon.
                inputs.add((left + (right-left)//3, (top+bottom)//2))
        if len(inputs) == 1:
            return inputs.pop()
        return expected

    def locate_friend_search(self, image, force=False):
        if self._friend_search is None:
            self._friend_search = FriendSearch(ROOT / 'assets', self.page_positions('star_search'))
        return self._friend_search.locate(image, force=force)

    def add_one(self, account):
        # The clear cross is present on a filled search field. A blank field needs no clearing.
        view = self.locate_friend_search(self.screenshot('current'))
        if view.state == 'filled':
            self.click(*self.phone_point(view.point((1037, 840))))
            time.sleep(0.6)
            view = self.locate_friend_search(self.screenshot('cleared'))
            if view.state != 'empty':
                raise RuntimeError('无法确认输入框已清空，已停止。')
            if view.result()[0] != 'unknown':
                raise RuntimeError('清空后仍显示搜索结果，无法确认页面已刷新，已停止。')
        x, y = self.search_input_point(view)
        self.garden_input(((x, y),), 'shell', 'uitest', 'uiInput', 'inputText', str(x), str(y), account)
        time.sleep(2.5)
        view = self.locate_friend_search(self.screenshot('before_' + account))
        seen = self.id_on_screen(view.image)
        if seen != account:
            raise AccountProblem(f'输入校验失败：期望 {account}，识别到 {seen or "空"}。')
        color, before, target = view.result()
        result = self.blue_button_text(before) if color == 'blue' else self.result_text(before)
        if color == 'orange' and ('添加' in result or '申请' in result):
            return '已添加或已申请'
        if color != 'blue' or '添加' not in result:
            raise AccountProblem(f'搜索结果不明确（{result or "未识别"}），请查看手机页面。')
        try:
            self.click(*self.phone_point(target))
            time.sleep(1.8)
            view = self.locate_friend_search(self.screenshot('after_' + account))
            color, after, _ = view.result()
            result = self.result_text(after)
            if color == 'orange' and '申请' in result:
                return '已发出申请'
            raise ConfirmationUncertain(f'点击添加后无法确认结果（{result or "未识别"}）')
        except ConfirmationUncertain:
            raise
        except Exception as exc:
            raise ConfirmationUncertain(f'点击添加后检查失败：{exc}') from exc

class App:
    WOL_ACTIONS = {
        'pair_wol': ('配对 WOL 推送', '首次使用或更换手机时扫码配对。请解锁手机并打开 WOL 的扫码绑定页面。普通循环运行中，此操作会排队。'),
        'connect_harvest_subscription': ('连接手机收获订阅', '配对后可用此按钮重试云登记或更新手机订阅连接。写入后，在手机 WOL 通知设置开启订阅。普通循环中，此操作会排队。'),
        'forget_wol': ('清除配对', '移除电脑保存的配对，备用推送和依赖此配对的外出提醒会受影响。配对或写入订阅完成后才能清除。'),
    }
    FARM_TIMING = {
        'crop': '选择后保存，下次启动种植时使用新作物。',
        'custom_name': '回车或离开输入框保存，下次启动种植时使用。',
        'minutes': '回车或离开输入框保存。同种作物在下一轮检查时读取新值，当前倒计时继续。',
        'click_interval_ms': '回车或离开输入框保存，后续单点或下一组批量点击生效。',
        'friend_interval_ms': '回车或离开输入框保存，后续好友点击生效。',
        'friend_crop': '下轮好友采集生效。指定作物需先录入成熟作物样本。',
        'friend_fast_mode': '下轮好友采集生效。优先在确认过的种植区寻找剪刀。点击查看普通和快速模式的范围。',
        'device_batch': '勾选后保存，下一组点击生效。',
        'auto_recover': '勾选后保存，后续异常处理生效。关闭时也会停止待执行的异常重试。',
        'grid_model_beta': '勾选后保存，下次检测地块生效。',
        'local_seedbar_model': '普通循环下次定位时生效。首次请下载本地模型。',
        'slow_mode': '勾选后保存，下次等待界面稳定时生效。',
        'friend_harvest': '下次启动种植时使用。运行中可单独启停好友采集，种植倒计时继续。',
        'auto_open': '下次启动种植时使用。',
        'scheduled': '下次启动种植时使用。已登记的 Windows 任务使用登记时的设置。',
        'close_star_after_planting': '下次启动种植时使用。',
        'overlay_when_star_closed': '下次启动种植时使用。抖音监听期间由监听接管悬浮窗。',
        'burn_in_capture': '下次启动普通循环时使用。每次启动需在手机授权一次。',
    }
    AWAKE_TIMING = '勾选、回车或离开输入框后保存。普通循环的下一次唤醒按新设置执行，作物倒计时继续。'
    LOCK_TEST_HELP = '点击后通过云发送服务发送一条真实的 WORK（工作事项）测试通知。无需锁屏。按正式额度还是测试额度计数，由发送服务的 testMessage 配置决定。华为受理后请查看手机通知。'
    HARVEST_TEST_HELP = '点击后通过云发送服务发送一条真实的外出收获测试通知，要求这台手机已订阅。按正式额度还是测试额度计数，由发送服务的 testMessage 配置决定。'
    SWIPE_SETTINGS = {
        'seedbar_scroll_speed': ('作物栏滑动速度', SEEDBAR_SCROLL_SPEED, GARDEN_SWIPE_SPEED_RANGE),
        'friend_refresh_speed': ('好友列表刷新速度', FRIEND_REFRESH_SPEED, GARDEN_SWIPE_SPEED_RANGE),
        'order_scroll_speed': ('订单滑动速度', ORDER_SCROLL_SPEED, ORDER_SCROLL_SPEED_RANGE),
    }
    TASK_BUTTONS = {
        'comments': ('采集评论', '暂停评论采集', '正在暂停评论采集…', 'collect', 'pause'),
        'add': ('开始添加', '暂停添加', '正在暂停添加…', 'start_add', 'pause'),
        'farm': ('开始种植', '暂停种植', '正在暂停种植…', 'start_farm', 'pause_farm'),
        'friends': ('开始好友采集', '暂停好友采集', '正在暂停好友采集…', 'start_friend_loop', 'pause_friends'),
        'monitor': ('开始监听', '停止监听', '正在停止监听…', 'start_monitor', 'stop_monitor'),
        'away': ('开启外出收获提醒', '结束外出模式', '', 'start_harvest_reminder', 'end_harvest_reminder'),
    }

    def __init__(self, root):
        self.root = root
        self.timers = set()
        self.list_revision = 0
        root.title(f'星空好友助手 v{__version__}')
        root.geometry('940x800')
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.running = False
        self.foreground_task = None
        self.harvest_reminder_active = False
        self.task_buttons = {}
        self.task_button_states = {}
        self.garden_control = None
        self.wol_pairing_stop = None
        self.scheduled_farm_running = False
        self.close_when_done = False
        self.harvest_log_cursors = {}
        self.screen_awake = ScreenAwake(self.log)
        self.hdc = tk.StringVar(value=str(HDC_DEFAULT) if HDC_DEFAULT.exists() else (shutil.which('hdc') or ''))
        self.ocr = tk.StringVar(value=str(OCR_DEFAULT) if OCR_DEFAULT.exists() else (shutil.which('tesseract') or ''))
        self.tcp_address = tk.StringVar(value='')
        self.tcp_history_path = DATA / 'tcp_history.json'
        self.status = tk.StringVar(value='请先连接手机并检查连接')
        self.audit = AuditLog(DATA / 'logs')
        self.garden_alerts = WolGardenAlerts(DATA, self.log)
        self.wol_pair_status = tk.StringVar()
        self.wol_sender_status = tk.StringVar()
        self.wol_subscription_status = tk.StringVar()
        self.wol_operation_status = tk.StringVar()
        self.wol_record = None
        self.wol_public_error = False
        try:
            self.wol_public = PublicPushConfig.load(DATA)
        except (OSError, ValueError, KeyError, TypeError):
            self.wol_public = None
            self.wol_public_error = True
            self.log('公开版 WOL 服务配置无法读取，请重新安装正确的发布包。')
        self.wol_subscription_result = None
        self.wol_status_checking = None
        self.wol_actions_enabled = {}
        self.classic_wol_buttons = {}
        root.protocol('WM_DELETE_WINDOW', self.on_close)
        root.bind('<Destroy>', self.close_resources, add='+')
        top = ttk.Frame(root, padding=12); top.pack(fill='both', expand=True)
        for label, var in [('HDC', self.hdc), ('OCR', self.ocr)]:
            row = ttk.Frame(top); row.pack(fill='x', pady=3)
            ttk.Label(row, text=label, width=7).pack(side='left')
            ttk.Entry(row, textvariable=var).pack(side='left', fill='x', expand=True)
            ttk.Button(row, text='选择', command=lambda v=var: self.choose(v)).pack(side='left', padx=4)
        tcp = ttk.Frame(top); tcp.pack(fill='x', pady=3)
        ttk.Label(tcp, text='TCP', width=7).pack(side='left')
        self.tcp_box = ttk.Combobox(tcp, textvariable=self.tcp_address, width=24,
                                    values=load_tcp_history(self.tcp_history_path))
        self.tcp_box.pack(side='left')
        self.tcp_box.bind('<Return>', self.check_tcp_on_enter)
        self.tcp_box.bind('<KP_Enter>', self.check_tcp_on_enter)
        ttk.Label(tcp, text='输入或选择地址后按回车检查连接，USB 留空').pack(side='left', padx=8)
        locate = ttk.Menubutton(tcp, text='重新识别页面位置')
        pages = tk.Menu(locate, tearoff=False)
        for page in ('星空寻友', '我的花园', '花园订单', '好友花园', '好友列表', '抖音评论或消息'):
            pages.add_command(label=page, command=lambda name=page: self.redetect_page(name))
        locate.configure(menu=pages)
        locate.pack(side='left', padx=8)
        buttons = ttk.Frame(top); buttons.pack(fill='x', pady=8)
        ttk.Button(buttons, text='检查连接', command=self.check).pack(side='left', padx=(0, 8))
        self.make_task_button(buttons, 'comments').pack(side='left', padx=(0, 8))
        self.make_task_button(buttons, 'add').pack(side='left', padx=(0, 8))
        connection_status = ttk.Frame(top)
        connection_status.pack(fill='x')
        ttk.Label(connection_status, textvariable=self.status, wraplength=700).pack(side='left')
        self.ui_switch_button = ttk.Button(connection_status, text='体验新版界面')
        self.hdc_recovery_button = ttk.Button(connection_status, text='重启 HDC 后恢复',
                                              command=self.recover_hdc)
        self.tabs = ttk.Notebook(top); self.tabs.pack(fill='both', expand=True, pady=(8, 3))
        pending = ttk.Frame(self.tabs, padding=6); self.tabs.add(pending, text='待处理')
        ttk.Label(pending, text='每行一个十位 ID；采集后请核对，可编辑。已处理账号会自动移出此列表。').pack(anchor='w')
        self.ids = tk.Text(pending, height=10, wrap='none'); self.ids.pack(fill='both', expand=True)
        self.ids.bind('<KeyRelease>', lambda event: self.refresh_lists())
        errors = ttk.Frame(self.tabs, padding=6); self.tabs.add(errors, text='异常待重试')
        ttk.Label(errors, text='选中账号后重试，也可重试全部异常账号。').pack(anchor='w')
        self.error_list = self.make_status_list(errors)
        row = ttk.Frame(errors); row.pack(fill='x', pady=5)
        ttk.Button(row, text='重试选中账号', command=lambda: self.retry_failed(False)).pack(side='left', padx=(0, 6))
        ttk.Button(row, text='重试全部异常', command=lambda: self.retry_failed(True)).pack(side='left', padx=(0, 6))
        ttk.Button(row, text='人工确认已处理', command=self.resolve_error).pack(side='left', padx=(0, 6))
        ttk.Button(row, text='修正账号', command=self.correct_error).pack(side='left', padx=(0, 6))
        ttk.Button(row, text='查看原因', command=lambda: self.show_detail(self.error_list)).pack(side='left')
        uncertain = ttk.Frame(self.tabs, padding=6); self.tabs.add(uncertain, text='结果待确认')
        ttk.Label(uncertain, text='可能已发出申请，请先在手机上检查结果，再选择相应操作。').pack(anchor='w')
        self.uncertain_list = self.make_status_list(uncertain)
        row = ttk.Frame(uncertain); row.pack(fill='x', pady=5)
        ttk.Button(row, text='已确认处理完成', command=lambda: self.resolve_uncertain(True)).pack(side='left', padx=(0, 6))
        ttk.Button(row, text='确认未发送，转为可重试', command=lambda: self.resolve_uncertain(False)).pack(side='left')
        ttk.Button(row, text='查看原因和截图', command=lambda: self.show_detail(self.uncertain_list)).pack(side='left', padx=6)
        completed = ttk.Frame(self.tabs, padding=6); self.tabs.add(completed, text='处理历史')
        ttk.Label(completed, text='已处理账号与修正记录；显示每个账号的最新状态。').pack(anchor='w')
        self.history_list = self.make_status_list(completed)
        ttk.Button(completed, text='查看详情', command=lambda: self.show_detail(self.history_list)).pack(anchor='w', pady=5)
        farm = ttk.Frame(self.tabs, padding=10); self.tabs.add(farm, text='自动种植')
        ttk.Label(farm, text='点击间隔、批量点击、自动恢复实时生效；成熟时间下轮检查生效。作物与启动模式在下次启动任务时生效。', wraplength=850).pack(anchor='w')
        crop_row = ttk.Frame(farm); crop_row.pack(fill='x', pady=8)
        ttk.Label(crop_row, text='循环作物：').pack(side='left')
        self.farm_crop = tk.StringVar(value='请选择作物')
        crop_box = ttk.Combobox(crop_row, textvariable=self.farm_crop, state='readonly', width=20,
                                values=CHOICES)
        crop_box.pack(side='left'); crop_box.bind('<<ComboboxSelected>>', self.farm_crop_changed)
        ttk.Label(crop_row, text='成熟时间（分钟）：').pack(side='left', padx=(14, 0))
        self.farm_minutes = tk.StringVar(value='')
        minutes_entry = ttk.Entry(crop_row, textvariable=self.farm_minutes, width=8)
        minutes_entry.pack(side='left')
        speed_row = ttk.Frame(farm); speed_row.pack(fill='x', pady=4)
        ttk.Label(speed_row, text='点击间隔（毫秒）：').pack(side='left')
        self.farm_interval_ms = tk.StringVar(value='600')
        speed_entry = ttk.Entry(speed_row, textvariable=self.farm_interval_ms, width=8)
        speed_entry.pack(side='left')
        ttk.Label(speed_row, text='可设 50～3000；低于 200 毫秒请先观察手机是否漏点。').pack(side='left', padx=8)
        self.farm_device_batch = tk.BooleanVar(value=True)
        self.farm_auto_open = tk.BooleanVar(value=True)
        self.farm_grid_model_beta = tk.BooleanVar(value=False)
        self.farm_local_seedbar_model = tk.BooleanVar(value=False)
        self.model_download_status = tk.StringVar(value='本地模型已安装' if local_model_installed(DATA) else '本地模型未安装')
        self.model_download_cancel = threading.Event()
        self.model_download_running = False
        self.farm_slow_mode = tk.BooleanVar(value=False)
        self.farm_schedule = tk.BooleanVar(value=False)
        self.farm_friend_harvest = tk.BooleanVar(value=False)
        self.farm_close_star = tk.BooleanVar(value=False)
        self.farm_burn_in_capture = tk.BooleanVar(value=False)
        self.farm_overlay_when_closed = tk.BooleanVar(value=False)
        self.farm_friend_interval_ms = tk.StringVar(value='100')
        self.farm_friend_crop = tk.StringVar(value=ALL_FRIEND_CROPS)
        self.farm_friend_fast_mode = tk.BooleanVar(value=False)
        for key, (_, default, _) in self.SWIPE_SETTINGS.items():
            setattr(self, key, tk.StringVar(value=str(default)))
        self.make_swipe_speed_entry(speed_row, 'seedbar_scroll_speed')
        self.farm_auto_recover = tk.BooleanVar(value=True)
        ttk.Checkbutton(farm, text='设备端批量点击（推荐：一条命令最多 24 次；暂停在本组结束后生效）', variable=self.farm_device_batch, command=lambda: self.save_farm_preference('device_batch')).pack(anchor='w')
        ttk.Checkbutton(farm, text='检查前台并尝试自动打开鸿蒙星空（需要手机解锁）', variable=self.farm_auto_open, command=lambda: self.save_farm_preference('auto_open')).pack(anchor='w')
        ttk.Checkbutton(farm, text='地块视觉补识别（Beta）', variable=self.farm_grid_model_beta,
                        command=lambda: self.save_farm_preference('grid_model_beta')).pack(anchor='w')
        ttk.Checkbutton(farm, text='定位失败时使用本地模型（作物栏）', variable=self.farm_local_seedbar_model,
                        command=lambda: self.save_farm_preference('local_seedbar_model')).pack(anchor='w')
        model_row = ttk.Frame(farm)
        model_row.pack(anchor='w')
        ttk.Button(model_row, text='下载本地模型', command=self.download_local_model).pack(side='left')
        ttk.Label(model_row, textvariable=self.model_download_status, wraplength=630).pack(side='left', padx=8)
        ttk.Checkbutton(farm, text='慢速兼容模式（等待手机画面稳定）', variable=self.farm_slow_mode,
                        command=lambda: self.save_farm_preference('slow_mode')).pack(anchor='w')
        ttk.Checkbutton(farm, text='本轮后关闭窗口，并由 Windows 到时启动下一轮（需已登录）', variable=self.farm_schedule, command=lambda: self.save_farm_preference('scheduled')).pack(anchor='w')
        ttk.Checkbutton(farm, text='异常后自动恢复（普通循环持续重试，Windows 定时种植最多 3 次）', variable=self.farm_auto_recover, command=lambda: self.save_farm_preference('auto_recover')).pack(anchor='w')
        friend_row = ttk.Frame(farm); friend_row.pack(fill='x', pady=4)
        ttk.Checkbutton(friend_row, text='种植等待时自动采集好友', variable=self.farm_friend_harvest, command=lambda: self.save_farm_preference('friend_harvest')).pack(side='left')
        self.make_swipe_speed_entry(friend_row, 'friend_refresh_speed')
        ttk.Checkbutton(farm, text='防烧屏兼容模式（手机授权后，种植识别排除 WOL 悬浮窗）',
                        variable=self.farm_burn_in_capture,
                        command=lambda: self.save_farm_preference('burn_in_capture')).pack(anchor='w')
        self.close_star_check = ttk.Checkbutton(farm, text='花园等待期间关闭鸿蒙星空元服务（下次检查时自动打开）', variable=self.farm_close_star, command=lambda: self.save_farm_preference('close_star_after_planting'))
        self.close_star_check.pack(anchor='w')
        self.overlay_check = ttk.Checkbutton(farm, text='关闭星空后恢复悬浮窗，重新打开星空前临时透明隐藏（保留用户开关）',
                                             variable=self.farm_overlay_when_closed, command=lambda: self.save_farm_preference('overlay_when_star_closed'))
        self.overlay_check.pack(anchor='w', padx=(22, 0))
        def sync_close_star(*_):
            if self.farm_friend_harvest.get():
                if self.farm_close_star.get():
                    self.farm_close_star.set(False)
                self.close_star_check.state(['disabled'])
            else:
                self.close_star_check.state(['!disabled'])
            monitoring = getattr(self, 'monitor', None)
            self.overlay_check.state(['!disabled'] if self.farm_close_star.get()
                                     and not (monitoring and monitoring.running) else ['disabled'])
        self.farm_friend_harvest.trace_add('write', sync_close_star)
        self.farm_close_star.trace_add('write', sync_close_star)
        ttk.Label(friend_row, text='自动识别数量').pack(side='left', padx=(12, 0))
        ttk.Label(friend_row, text='好友间隔（毫秒）：').pack(side='left', padx=(12, 0))
        friend_entry = ttk.Entry(friend_row, textvariable=self.farm_friend_interval_ms, width=6)
        friend_entry.pack(side='left')
        friend_crop_row = ttk.Frame(farm); friend_crop_row.pack(fill='x', pady=4)
        ttk.Label(friend_crop_row, text='采集作物：').pack(side='left')
        friend_crop = ttk.Combobox(friend_crop_row, textvariable=self.farm_friend_crop,
                                  values=FRIEND_CROP_CHOICES, state='readonly', width=14)
        friend_crop.pack(side='left')
        friend_crop.bind('<<ComboboxSelected>>', lambda _: self.save_farm_preference('friend_crop'))
        ttk.Button(friend_crop_row, text='录入成熟作物样本', command=self.capture_friend_crop).pack(side='left', padx=8)
        friend_mode_row = ttk.Frame(farm); friend_mode_row.pack(fill='x', pady=3)
        ttk.Checkbutton(friend_mode_row, text='快速模式', variable=self.farm_friend_fast_mode,
                        command=lambda: self.save_farm_preference('friend_fast_mode')).pack(side='left')
        self.make_help_icon(friend_mode_row, '好友采集识别范围', self.FARM_TIMING['friend_fast_mode'],
                            action=self.show_friend_region_comparison).pack(side='left', padx=(2, 5))
        ttk.Button(friend_mode_row, text='框选识别范围', command=self.capture_friend_region).pack(side='left')
        ttk.Label(farm, text='识别小剪刀数量，先单点确认，再按剩余数量连点（默认间隔 100 毫秒）。每组截图核验；组内仍可能误触，请先观察实机。间隔 50～3000 毫秒，失去焦点或回车即保存。', wraplength=850).pack(anchor='w')
        custom_row = ttk.Frame(farm); custom_row.pack(fill='x', pady=4)
        ttk.Label(custom_row, text='自定义名称：').pack(side='left')
        self.farm_custom_name = tk.StringVar(value='')
        name_entry = ttk.Entry(custom_row, textvariable=self.farm_custom_name, width=18)
        name_entry.pack(side='left')
        ttk.Button(custom_row, text='从手机作物栏采集图标', command=self.capture_farm_crop).pack(side='left', padx=8)
        ttk.Label(farm, text='如作物图标未配置或需要校准，先选择作物，再在手机打开作物栏并滑动到图标可见，点击“采集图标”。', wraplength=850).pack(anchor='w', pady=5)
        self.farm_icon_status = tk.StringVar(value='自定义作物图标：已保存' if (DATA / 'farm_custom_seed.png').exists() else '自定义作物图标：未设置')
        ttk.Label(farm, textvariable=self.farm_icon_status).pack(anchor='w')
        settings_path = DATA / 'farm_settings.json'
        settings = {}
        if settings_path.is_file():
            try:
                settings = json.loads(settings_path.read_text(encoding='utf-8'))
                if not isinstance(settings, dict): settings = {}
                saved_crop = settings.get('crop')
                crop = canonical_crop_name(saved_crop)
                if crop in CHOICES:
                    minutes = settings.get('minutes', '')
                    if crop != saved_crop and minutes in ('', None):
                        minutes = PRESETS[crop][0]
                    self.farm_crop.set(crop)
                    self.farm_minutes.set(str(minutes))
                    self.farm_custom_name.set(settings.get('custom_name', ''))
                self.farm_interval_ms.set(str(settings.get('click_interval_ms', 600)))
                self.farm_device_batch.set(bool(settings.get('device_batch', 'crop' not in settings)))
                self.farm_auto_open.set(bool(settings.get('auto_open', True)))
                self.farm_grid_model_beta.set(bool(settings.get('grid_model_beta', False)))
                self.farm_local_seedbar_model.set(bool(settings.get('local_seedbar_model', False)))
                self.farm_slow_mode.set(bool(settings.get('slow_mode', False)))
                self.farm_schedule.set(bool(settings.get('scheduled', False)))
                self.farm_friend_harvest.set(bool(settings.get('friend_harvest', False)))
                self.farm_friend_interval_ms.set(str(settings.get('friend_interval_ms', 100)))
                self.farm_friend_fast_mode.set(settings.get('friend_fast_mode') is True)
                friend_crop_name = settings.get('friend_crop', ALL_FRIEND_CROPS)
                if friend_crop_name in FRIEND_CROP_CHOICES:
                    self.farm_friend_crop.set(friend_crop_name)
                for key, (_, default, _) in self.SWIPE_SETTINGS.items():
                    getattr(self, key).set(str(settings.get(key, default)))
                self.farm_close_star.set(bool(settings.get('close_star_after_planting', False)) and not self.farm_friend_harvest.get())
                self.farm_overlay_when_closed.set(bool(settings.get('overlay_when_star_closed', False)))
                self.farm_burn_in_capture.set(bool(settings.get('burn_in_capture', False)))
                self.farm_auto_recover.set(bool(settings.get('auto_recover', True)))
            except (OSError, ValueError, TypeError):
                pass
        sync_close_star()
        self.update_farm_icon_status()
        self.farm_settings_status = tk.StringVar(value='参数修改后失去焦点或回车自动保存。')
        timing_row = ttk.Frame(farm)
        timing_row.pack(fill='x')
        ttk.Label(timing_row, textvariable=self.farm_settings_status, wraplength=690).pack(side='left')
        ttk.Button(timing_row, text='ⓘ 生效时机', command=self.show_farm_timing).pack(side='left', padx=8)
        for entry, key in ((minutes_entry, 'minutes'), (speed_entry, 'click_interval_ms'),
                           (friend_entry, 'friend_interval_ms'), (name_entry, 'custom_name')):
            entry.bind('<FocusOut>', lambda event, key=key: self.save_farm_preference(key))
            entry.bind('<Return>', lambda event, key=key: self.save_farm_preference(key))
        row = ttk.Frame(farm); row.pack(anchor='w', pady=12)
        self.make_task_button(row, 'farm').pack(side='left')
        ttk.Button(row, text='重新检测地块', command=self.redetect_farm_grid).pack(side='left', padx=8)
        ttk.Button(row, text='按当前花园状态继续', command=self.resume_farm_from_garden).pack(side='left', padx=8)
        self.cancel_schedule_button = ttk.Button(row, text='取消定时任务', command=self.cancel_farm_schedule)
        self.cancel_schedule_button.pack(side='left', padx=8)
        self.farm_logs_button = ttk.Button(row, text='打开日志目录', command=self.open_logs)
        self.farm_logs_button.pack(side='left')
        order_row = ttk.Frame(farm); order_row.pack(fill='x', pady=(0, 4))
        ttk.Button(order_row, text='手动清点订单', command=self.count_garden_orders).pack(side='left')
        self.make_swipe_speed_entry(order_row, 'order_scroll_speed')
        self.garden_order_status = tk.StringVar(value='订单数量尚未清点')
        ttk.Label(order_row, textvariable=self.garden_order_status, wraplength=660).pack(side='left', padx=8)
        harvest_row = ttk.Frame(farm); harvest_row.pack(fill='x')
        self.make_task_button(harvest_row, 'away').pack(side='left')
        self.harvest_test_button = ttk.Button(harvest_row, text='测试外出推送', command=self.start_harvest_test)
        self.harvest_test_button.pack(side='left', padx=8)
        self.harvest_test_status = tk.StringVar(value='')
        ttk.Label(harvest_row, textvariable=self.harvest_test_status, wraplength=470).pack(side='left')
        lock_test_row = ttk.Frame(farm); lock_test_row.pack(fill='x')
        self.lock_pause_test_button = ttk.Button(lock_test_row, text='测试锁屏任务暂停推送',
                                                command=self.start_lock_pause_test)
        self.lock_pause_test_button.pack(side='left')
        self.make_help_icon(lock_test_row, '锁屏暂停推送测试', self.LOCK_TEST_HELP).pack(side='left', padx=4)
        self.lock_pause_test_status = tk.StringVar(value='')
        ttk.Label(lock_test_row, textvariable=self.lock_pause_test_status, wraplength=620).pack(side='left', padx=8)
        awake_row = ttk.Frame(farm); awake_row.pack(anchor='w', pady=(0, 6))
        awake_settings = settings
        self.awake_enabled = tk.BooleanVar(value=bool(awake_settings.get('keep_screen_on', False)))
        self.awake_interval = tk.StringVar(value=str(awake_settings.get('wake_interval_seconds', 10)))
        self.awake_save_timer = None
        ttk.Checkbutton(awake_row, text='运行时保持屏幕常亮', variable=self.awake_enabled, command=self.update_screen_awake).pack(side='left')
        ttk.Label(awake_row, text='间隔（秒，1～3600）：').pack(side='left', padx=(12, 0))
        awake_entry = ttk.Entry(awake_row, textvariable=self.awake_interval, width=7)
        awake_entry.pack(side='left')
        awake_entry.bind('<FocusOut>', lambda event: self.update_screen_awake())
        awake_entry.bind('<Return>', lambda event: self.update_screen_awake())
        self.awake_interval.trace_add('write', self.screen_awake_interval_changed)
        self.update_screen_awake(save=False)
        friend_actions = ttk.Frame(farm); friend_actions.pack(anchor='w', pady=(0, 6))
        self.make_task_button(friend_actions, 'friends').pack(side='left')
        ttk.Label(friend_actions, text='可与种植同时启用；连续无可采集好友时等待 2 分钟。').pack(side='left', padx=8)
        self.schedule_status = tk.StringVar(value='')
        ttk.Label(farm, textvariable=self.schedule_status, wraplength=850).pack(anchor='w')
        self.refresh_schedule_status()
        ttk.Label(farm, text='运行中请保持手机解锁、画面不被遮挡，并避免同时手动操作。').pack(anchor='w')
        self.monitor = DouyinMonitor(DATA / 'monitor_settings.json', self.log,
                                     lambda data: self.events.put(('monitor', data)))
        monitor_tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(monitor_tab, text='抖音 / WOL 悬浮窗')
        ttk.Label(monitor_tab, text='先在手机手动开启悬浮窗：抖音前台解除外部隐藏，离开抖音临时隐藏',
                  font=('', 11, 'bold')).pack(anchor='w', pady=(0, 10))
        monitor_options = ttk.LabelFrame(monitor_tab, text='监听设置', padding=10)
        monitor_options.pack(fill='x')
        mode_row = ttk.Frame(monitor_options); mode_row.pack(fill='x', pady=3)
        ttk.Label(mode_row, text='悬浮窗控制方式：').pack(side='left')
        ttk.Label(mode_row, text='HDC TCP · 临时透明隐藏').pack(side='left', padx=(0, 12))
        setup_row = ttk.Frame(monitor_options)
        setup_row.pack(fill='x', pady=3)
        ttk.Label(setup_row, text='检测间隔：').pack(side='left')
        self.monitor_interval = tk.StringVar(value=str(self.monitor.interval))
        interval_box = ttk.Combobox(setup_row, textvariable=self.monitor_interval, state='readonly',
                                     width=5, values=['1', '2', '3', '4', '5'])
        interval_box.pack(side='left')
        interval_box.bind('<<ComboboxSelected>>', self.change_monitor_interval)
        ttk.Label(setup_row, text='秒       HDC 设备：').pack(side='left')
        self.monitor_target = tk.StringVar(value=self.monitor.selected)
        self.monitor_target_entry = target_box = ttk.Entry(setup_row, textvariable=self.monitor_target, width=28)
        target_box.pack(side='left')
        target_box.bind('<FocusOut>', self.change_monitor_settings)
        target_box.bind('<Return>', self.change_monitor_settings)
        ttk.Label(setup_row, text='留空自动选唯一设备，多设备时填写序列号').pack(side='left', padx=8)
        ttk.Label(monitor_options, text='TCP 临时隐藏：竖屏透明且不可触，横屏移出屏幕；保留用户开关和窗口实例。',
                  wraplength=840).pack(anchor='w', pady=(7, 2))
        ttk.Label(monitor_options, text='检测间隔保存后生效。设备需停止监听后更换。监听期间由监听接管悬浮窗。', wraplength=840).pack(anchor='w')
        controls = ttk.Frame(monitor_tab); controls.pack(fill='x', pady=12)
        self.make_task_button(controls, 'monitor').pack(side='left', padx=(0, 8))
        status_group = ttk.LabelFrame(monitor_tab, text='实时状态', padding=10)
        status_group.pack(fill='both', expand=True)
        self.monitor_fields = {}
        for key, label, initial in [
            ('running', '监听器', '未启动'), ('device', 'HDC 设备', '未检测'),
            ('focus', '焦点窗口', '未检测'), ('bundle', '当前前台应用', '未检测'),
            ('state', '抖音前台状态', 'UNKNOWN'),
            ('forward', 'HDC TCP 转发', '未检测'), ('tcp', 'WOL TCP 服务', '未检测'),
            ('windows', '用户开启/配置窗口', '未检测'),
            ('instances', '实际存活窗口', '未检测'), ('placement', '窗口位置', '未检测'),
            ('last_success', '最近成功目标状态', self.monitor.last_success or '无'),
            ('last_result', '最近控制结果', '无'), ('reason', '判断依据', '未检测')]:
            line = ttk.Frame(status_group); line.pack(fill='x', pady=3)
            ttk.Label(line, text=label + '：', width=20).pack(side='left')
            value = tk.StringVar(value=initial)
            ttk.Label(line, textvariable=value, wraplength=610).pack(side='left', fill='x', expand=True)
            self.monitor_fields[key] = value
        self.build_classic_wol_tab()
        self.accounts_file = DATA / 'accounts.txt'
        recovered = DATA / 'accounts_recovered.txt'
        source = self.accounts_file if self.accounts_file.exists() else recovered
        if source.exists():
            self.ids.insert('1.0', source.read_text(encoding='utf-8-sig'))
        self.last_saved = None
        log_header = ttk.Frame(top)
        log_header.pack(fill='x', pady=(10, 3))
        ttk.Label(log_header, text='处理记录').pack(side='left')
        ttk.Button(log_header, text='清空预览', command=self.clear_log_preview).pack(side='right')
        self.log_preview_revision = 0
        self.logbox = tk.Text(top, height=11, state='disabled', wrap='word'); self.logbox.pack(fill='both', expand=True)
        self.refresh_lists(prune=True)
        self.refresh_task_buttons()
        self.refresh_wol_status(query=True)
        self.tcp_address.trace_add('write', lambda *_: self.refresh_wol_status())
        self.after(150, self.pump)
        self.after(1000, self.save_accounts)

    def make_help_icon(self, parent, title, detail, *, action=None):
        button = ttk.Button(parent, text='ⓘ', width=3)
        bubble = None
        timer = None

        def show():
            nonlocal bubble, timer
            timer = None
            bubble = tk.Toplevel(button)
            bubble.withdraw()
            bubble.overrideredirect(True)
            ttk.Label(bubble, text=detail, wraplength=320, padding=8, relief='solid').pack()
            bubble.update_idletasks()
            x = min(button.winfo_rootx(), button.winfo_screenwidth() - bubble.winfo_reqwidth())
            y = button.winfo_rooty() + button.winfo_height() + 5
            if y + bubble.winfo_reqheight() > button.winfo_screenheight():
                y = button.winfo_rooty() - bubble.winfo_reqheight() - 5
            bubble.geometry(f'{x:+d}{y:+d}')
            bubble.deiconify()
            bubble.lift()

        def hide(_event=None):
            nonlocal bubble, timer
            if timer is not None:
                self.cancel_after(timer)
                timer = None
            if bubble is not None:
                bubble.destroy()
                bubble = None

        def enter(_event):
            nonlocal timer
            hide()
            timer = self.after(400, show)

        def open_help():
            hide()
            if action is not None:
                action()
            else:
                messagebox.showinfo(title, detail, parent=self.root)

        button.configure(command=open_help)
        button.bind('<Enter>', enter)
        button.bind('<Leave>', hide)
        button.bind('<Unmap>', hide)
        return button

    def show_farm_timing(self):
        messagebox.showinfo('种植设置何时生效',
            '可在倒计时时修改\n点击间隔、滑动速度、批量点击、慢速兼容、地块补识别、异常恢复和常亮。'
            '同种作物的成熟时间下一轮读取。\n\n'
            '下次启动种植时生效\n换作物、自动打开或关闭星空、悬浮窗联动、定时运行和等待时自动采集好友。\n\n'
            '连接检查、重新识别页面和采集作物图标需要等待当前手机任务结束。手动清点订单可排队。',
            parent=self.root)

    def make_swipe_speed_entry(self, parent, key):
        label, _, _ = self.SWIPE_SETTINGS[key]
        ttk.Label(parent, text=f'{label}（像素/秒）：').pack(side='left', padx=(8, 0))
        entry = ttk.Entry(parent, textvariable=getattr(self, key), width=6)
        entry.pack(side='left')
        for event in ('<FocusOut>', '<Return>'):
            entry.bind(event, lambda _: self.save_farm_preference(key))

    def make_task_button(self, parent, task):
        button = ttk.Button(parent, text=self.TASK_BUTTONS[task][0],
                            command=lambda: self.toggle_task(task, self.task_button_states[task]))
        self.task_buttons[task] = button
        return button

    def task_button_state(self, task):
        if task in ('comments', 'add'):
            active = self.running and self.foreground_task == task
        elif task == 'farm' and self.scheduled_farm_running:
            active = True
        elif task in ('farm', 'friends'):
            return self.garden_control.task_state(task) if self.garden_control else 'idle'
        elif task == 'monitor':
            if not self.monitor.running:
                return 'idle'
            return 'stopping' if self.monitor.stop_event.is_set() else 'active'
        elif task == 'away':
            return 'active' if self.harvest_reminder_active else 'idle'
        else:
            raise ValueError(f'Unknown task: {task}')
        if not active:
            return 'idle'
        return 'stopping' if self.stop.is_set() else 'active'

    def task_button_caption(self, task, state):
        return self.TASK_BUTTONS[task][{'idle': 0, 'active': 1, 'stopping': 2}[state]]

    def refresh_task_buttons(self):
        for task, button in self.task_buttons.items():
            state = self.task_button_state(task)
            if state != self.task_button_states.get(task):
                button.configure(text=self.task_button_caption(task, state))
                button.state(['disabled'] if state == 'stopping' else ['!disabled'])
                self.task_button_states[task] = state

    def toggle_task(self, task, displayed_state):
        if task == 'away':
            self.update_schedule_status()
        state = self.task_button_state(task)
        if state != displayed_state or state == 'stopping':
            self.refresh_task_buttons()
            return
        method = self.TASK_BUTTONS[task][4 if state == 'active' else 3]
        try:
            getattr(self, method)()
        finally:
            self.refresh_task_buttons()

    def after(self, delay, callback):
        def run():
            self.timers.discard(timer)
            callback()

        timer = self.root.after(delay, run)
        self.timers.add(timer)
        return timer

    def cancel_after(self, timer):
        self.timers.discard(timer)
        self.root.after_cancel(timer)

    @staticmethod
    def make_status_list(parent):
        tree = ttk.Treeview(parent, columns=('account', 'reason'), show='headings', selectmode='extended', height=8)
        tree.heading('account', text='账号'); tree.column('account', width=145, stretch=False)
        tree.heading('reason', text='原因'); tree.column('reason', width=600)
        tree.pack(fill='both', expand=True)
        return tree

    def refresh_lists(self, prune=False):
        self.list_revision += 1
        history = load_history(DATA / 'results.csv')
        for tree, prefix, tab, title in [(self.error_list, '异常跳过：', 1, '异常待重试'), (self.uncertain_list, '结果待确认：', 2, '结果待确认')]:
            selected = set(tree.selection())
            tree.delete(*tree.get_children())
            items = [(account, status[len(prefix):]) for account, status in history.items() if status.startswith(prefix)]
            for account, reason in items:
                tree.insert('', 'end', iid=account, values=(account, reason))
            for account in selected:
                if tree.exists(account): tree.selection_add(account)
            self.tabs.tab(tab, text=f'{title} ({len(items)})')
        selected = set(self.history_list.selection())
        self.history_list.delete(*self.history_list.get_children())
        finished = [(account, status) for account, status in history.items() if not status.startswith(('异常跳过：', '结果待确认：'))]
        for account, status in reversed(finished):
            self.history_list.insert('', 'end', iid=account, values=(account, status))
        for account in selected:
            if self.history_list.exists(account): self.history_list.selection_add(account)
        self.tabs.tab(3, text=f'处理历史 ({len(finished)})')
        if prune:
            original = self.ids.get('1.0', 'end-1c')
            lines = [line for line in original.splitlines() if not (re.fullmatch(r'\d{10}', line.strip()) and line.strip() in history)]
            updated = '\n'.join(lines)
            if updated != original.rstrip('\n'):
                self.ids.delete('1.0', 'end'); self.ids.insert('1.0', updated)
        count = sum(1 for line in self.ids.get('1.0', 'end').splitlines() if re.fullmatch(r'\d{10}', line.strip()))
        self.tabs.tab(0, text=f'待处理 ({count})')

    def retry_failed(self, all_accounts):
        accounts = list(self.error_list.get_children() if all_accounts else self.error_list.selection())
        if not accounts:
            messagebox.showinfo('提示', '没有选择可重试的异常账号。'); return
        self.run_accounts(accounts, True)

    def farm_crop_changed(self, event=None):
        crop = self.farm_crop.get()
        minutes = PRESETS[crop][0] if crop in PRESETS else None
        self.farm_minutes.set('' if minutes is None else str(minutes))
        self.update_farm_icon_status()
        self.save_farm_preference('crop')

    def update_farm_icon_status(self):
        crop = self.farm_crop.get()
        if crop not in CHOICES:
            self.farm_icon_status.set('请选择作物。'); return
        available = template_path(ROOT, DATA, crop).is_file()
        icon_status = '基准图标可用' if available else '请为当前设备采集图标'
        if crop in PRESETS and PRESETS[crop][0] is None and not self.farm_minutes.get().strip():
            icon_status += '。请填写游戏显示的成熟时间。'
        self.farm_icon_status.set(f'{crop} 图标：{icon_status}')

    def download_local_model(self):
        if self.model_download_running:
            self.model_download_cancel.set()
            self.model_download_status.set('正在暂停下载…')
            return
        if local_model_installed(DATA):
            self.farm_local_seedbar_model.set(True)
            self.save_farm_preference('local_seedbar_model')
            self.model_download_status.set('本地模型已安装，补定位已开启')
            return
        if not messagebox.askokcancel('下载本地模型',
                                     '首次下载约 3.1 GB。作物栏定位失败时，助手会在本机自动启动模型。\n\n'
                                     '下载期间再次点击「下载本地模型」可暂停，之后可以继续下载。'):
            return
        self.model_download_cancel.clear()
        self.model_download_running = True
        self.model_download_status.set('正在连接下载源…')

        def work():
            try:
                install_local_model(DATA, self.model_download_cancel,
                                    lambda value: self.events.put(('model_download_progress', value)))
            except (OSError, ValueError) as exc:
                self.events.put(('model_download_done', str(exc)))
            else:
                self.events.put(('model_download_done', None))
        threading.Thread(target=work, daemon=True, name='local-model-download').start()

    def capture_farm_crop(self):
        crop = self.farm_crop.get()
        if crop not in CHOICES:
            messagebox.showinfo('请选择作物', '请先选择需要采集图标的作物。'); return
        name = self.farm_custom_name.get().strip() if crop == CUSTOM else crop
        if not name:
            messagebox.showinfo('请填写作物名称', '先填写自定义作物名称，再采集图标。'); return
        enable_model = self.farm_local_seedbar_model.get()
        def work(device):
            device.connect()
            assets = ROOT / 'assets' / 'farm'
            runner = FarmRunner(device, assets, DATA, name, 1, assets / 'yellow.png', self.stop, self.log,
                                local_seedbar_model=enable_model)
            image = runner.screenshot()
            bar = runner.vision.seedbar_box(image)
            if bar is None:
                confirmed = runner.calibrate_seedbar(image)
                if confirmed is not None:
                    image = confirmed
                    bar = runner.vision.seedbar_box(image)
            if bar is None:
                raise FarmStopped(f'作物栏（{image.width}×{image.height}）：未确认定位。请在手机点击空地打开作物栏，关闭遮挡后重新采集。')
            path = seed_template_path(runner.vision.seedbar_positions, name)
            self.events.put(('crop_picker', (image, crop, bar, path)))
        self.launch(work)

    def check_friend_crop_sample(self):
        from friend_harvest import friend_crop_sample_path
        crop = self.farm_friend_crop.get()
        if crop == ALL_FRIEND_CROPS:
            return True
        if crop in FRIEND_CROP_CHOICES and friend_crop_sample_path(DATA, crop).is_file():
            return True
        messagebox.showinfo('请录入成熟作物样本', '在手机打开好友花园，找到带小剪刀的指定成熟作物，然后点击「录入成熟作物样本」。')
        return False

    def show_friend_region_comparison(self):
        window = self.dialog_window('好友采集识别范围')
        tabs = ttk.Notebook(window)
        tabs.pack(fill='both', expand=True, padx=12, pady=12)
        for title, filename in (('普通模式', 'friend-recognition-regions.png'),
                                ('快速模式', 'friend-recognition-fast.png')):
            panel = ttk.Frame(tabs)
            tabs.add(panel, text=title)
            try:
                with Image.open(ROOT / 'docs' / filename) as source:
                    source.thumbnail((min(840, window.winfo_screenwidth() - 80),
                                      min(740, window.winfo_screenheight() - 145)), Image.Resampling.LANCZOS)
                    photo = ImageTk.PhotoImage(source, master=window)
                preview = ttk.Label(panel, image=photo)
                preview.image = photo
                preview.pack(pady=5)
            except OSError:
                ttk.Label(panel, text='无法读取对比图，请完整解压安装包。').pack(padx=20, pady=15)
        ttk.Label(window, text='快速模式缩小电脑上的剪刀搜索区域。定位不稳或疑似切边时会扩大范围复查。',
                  wraplength=630).pack(padx=12, pady=(0, 10))

    def capture_friend_region(self):
        from types import SimpleNamespace
        from friend_harvest import FriendHarvester, friend_fallback_region

        def work(device):
            with FarmRunLock(DATA):
                device.connect()
                image = device.screenshot('friend_region_preview')
                helper = FriendHarvester(SimpleNamespace(device=device, vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
                frame = helper.image_frame(image)
                score, home = helper.match(frame, 'return_home')
                if score < .84 or helper.match(frame, 'large_scissors')[0] >= .80:
                    raise FarmStopped('请打开好友花园并关闭弹层，再框选识别范围。')
                positions = helper.region_positions()
                initial, _ = helper.region_selection(frame)
                default, _ = helper.region_selection(frame, default=True)
                markers = helper.scan_markers(frame, friend_fallback_region(initial))
                self.events.put(('friend_region_picker', (image, helper, frame, home, positions, initial, default, markers)))
        self.launch(work)

    def show_friend_region_picker(self, image, helper, frame, home, positions, initial, default, markers):
        from friend_harvest import SIZE, valid_friend_region

        window = self.dialog_window('框选好友花园识别范围')
        window.resizable(False, False)
        ttk.Label(window, text='拖动框边调整，或从框的空白处拖出新框。请覆盖整片种植地及外围剪刀气泡。',
                  wraplength=560).pack(padx=12, pady=(10, 5))
        top = max(0, min(430, initial[1] - 40, default[1] - 40))
        bottom = min(SIZE[1], max(1150, initial[3] + 40, default[3] + 40))
        preview = image.resize(SIZE, Image.Resampling.LANCZOS).crop((0, top, SIZE[0], bottom))
        preview.thumbnail((630, max(280, min(650, window.winfo_screenheight()-200))), Image.Resampling.LANCZOS)
        sx, sy = preview.width / SIZE[0], preview.height / (bottom - top)
        photo = ImageTk.PhotoImage(preview, master=window)
        canvas = tk.Canvas(window, width=preview.width, height=preview.height,
                           highlightthickness=0, cursor='crosshair')
        canvas.image = photo
        canvas.create_image(0, 0, image=photo, anchor='nw')
        canvas.pack(padx=10)
        status = tk.StringVar()
        ttk.Label(window, textvariable=status, wraplength=560).pack(padx=10, pady=5)
        buttons = ttk.Frame(window)
        buttons.pack(fill='x', padx=10, pady=(0, 10))
        box = initial
        restored = False
        drag = None

        def render():
            canvas.delete('region')
            left, upper, right, lower = box
            canvas.create_rectangle(left*sx, (upper-top)*sy, right*sx, (lower-top)*sy,
                                    outline='#72dfff', width=2, tags='region')
            outside = 0
            for marker in markers:
                within = not helper.near_region_edge(marker, box, margin=-1)
                outside += not within
                x, y = helper.crop_point(marker, 0)
                x, y = x*sx, (y-top)*sy
                canvas.create_oval(x-4, y-4, x+4, y+4, fill='#7af4ab' if within else '#ff988a',
                                   outline='#17202c', tags='region')
            status.set(f'{image.width}×{image.height}  ·  框内 {len(markers)-outside} 个  ·  框外或切边 {outside} 个' +
                       ('  ·  正在预览默认范围' if restored else '  ·  请扩大范围覆盖橙点' if outside else ''))
            save.configure(state='normal' if valid_friend_region(box) and (not outside or restored) else 'disabled')

        def cursor(event):
            return (max(0, min(SIZE[0], round(event.x/sx))),
                    max(top, min(bottom, top + round(event.y/sy))))

        def press(event):
            nonlocal drag
            x, y = cursor(event)
            left, upper, right, lower = box
            tolerance = 10 / min(sx, sy)
            horizontal = next((i for i in (0, 2) if abs(x-box[i]) <= tolerance and upper-tolerance <= y <= lower+tolerance), None)
            vertical = next((i for i in (1, 3) if abs(y-box[i]) <= tolerance and left-tolerance <= x <= right+tolerance), None)
            drag = (x, y, box, horizontal, vertical)

        def move(event):
            nonlocal box, restored
            if drag is None:
                return
            start_x, start_y, original, horizontal, vertical = drag
            x, y = cursor(event)
            if horizontal is None and vertical is None:
                box = (min(x, start_x), min(y, start_y), max(x, start_x), max(y, start_y))
            else:
                edited = list(original)
                if horizontal is not None:
                    edited[horizontal] = x
                if vertical is not None:
                    edited[vertical] = y
                box = (min(edited[0], edited[2]), min(edited[1], edited[3]),
                       max(edited[0], edited[2]), max(edited[1], edited[3]))
            restored = False
            render()

        def release(event):
            nonlocal drag
            if drag is not None and cursor(event) != drag[:2]:
                move(event)
            drag = None

        def restore():
            nonlocal box, restored
            box, restored = default, True
            render()

        def save_selection():
            try:
                with FarmRunLock(DATA):
                    if restored:
                        positions.save(replace=True)
                    else:
                        helper.save_region(positions, frame, box, home)
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showerror('识别范围未保存', str(exc), parent=window)
                return
            detail = '已恢复默认范围' if restored else f'已保存框选范围 {box}'
            self.log(f'好友花园（{image.width}×{image.height}）：{detail}。')
            window.destroy()

        ttk.Button(buttons, text='恢复默认', command=restore).pack(side='left')
        ttk.Button(buttons, text='取消', command=window.destroy).pack(side='right')
        save = ttk.Button(buttons, text='保存范围', command=save_selection)
        save.pack(side='right', padx=8)
        canvas.bind('<ButtonPress-1>', press)
        canvas.bind('<B1-Motion>', move)
        canvas.bind('<ButtonRelease-1>', release)
        render()

    def capture_friend_crop(self):
        from types import SimpleNamespace
        from friend_harvest import FriendHarvester
        crop = self.farm_friend_crop.get()
        if crop not in FRIEND_CROP_CHOICES or crop == ALL_FRIEND_CROPS:
            messagebox.showinfo('请选择作物', '请先在采集作物中选择一个品种或「自定义采集作物」。')
            return

        def work(device):
            with FarmRunLock(DATA):
                device.connect()
                helper = FriendHarvester(SimpleNamespace(device=device, vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
                image = device.screenshot('friend_crop_sample')
                frame = helper.image_frame(image)
                if helper.match(frame, 'return_home')[0] < .84 or helper.match(frame, 'large_scissors')[0] >= .80:
                    raise FarmStopped('请先打开好友花园并关闭剪刀等弹层，再录入成熟作物。')
                markers = helper.markers(frame)
                samples = [sample for marker in markers
                           if (sample := helper.crop_patch(frame, marker, markers)) is not None]
                if not samples:
                    raise FarmStopped('没有找到未遮挡的可采作物。请换一个有目标作物和小剪刀的好友花园。')
                self.events.put(('friend_crop_picker', (image, crop, samples)))
        self.launch(work)

    def show_friend_crop_picker(self, image, crop, samples):
        from PIL import ImageDraw
        from friend_harvest import SIZE, friend_crop_sample_path
        canvas = image.resize(SIZE, Image.Resampling.LANCZOS).crop((0, 510, SIZE[0], 1100))
        draw = ImageDraw.Draw(canvas)
        points = []
        for (x, y), patch in samples:
            y -= 510
            draw.rectangle((x-20, y-16, x+20, y+16), outline='#70ffe0', width=2)
            points.append((x, y, patch))
        window = self.dialog_window('录入好友成熟作物样本')
        ttk.Label(window, text=f'点击框内的一株「{crop}」。请选择花朵清晰可见的地块。').pack(pady=8)
        photo = ImageTk.PhotoImage(canvas, master=window)
        preview = ttk.Label(window, image=photo, cursor='crosshair'); preview.image = photo; preview.pack()

        def choose(event):
            hits = [patch for x, y, patch in points if abs(event.x-x) <= 20 and abs(event.y-y) <= 16]
            if len(hits) != 1:
                return
            patch = hits[0][2:-2, 2:-2, ::-1]
            path = friend_crop_sample_path(DATA, crop)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                Image.fromarray(patch).save(path)
            except OSError as exc:
                messagebox.showerror('保存样本失败', str(exc), parent=window)
                return
            self.log(f'已保存「{crop}」好友成熟作物样本。')
            window.destroy()
        preview.bind('<Button-1>', choose)

    def redetect_farm_grid(self):
        auto_open = self.farm_auto_open.get()
        def work(device):
            with FarmRunLock(DATA):
                device.connect()
                runner = FarmRunner(device, ROOT / 'assets' / 'farm', DATA, '检测', 1,
                                    ROOT / 'assets' / 'farm' / 'yellow.png', self.stop, self.log,
                                    auto_open=auto_open)
                try:
                    image = runner.prepare_garden()
                    runner.vision.board_position(image, force=True)
                    runner.detect_daily_grid(image, force=True)
                except Exception as exc:
                    runner.diagnostic(str(exc))
                    raise
        self.launch(work)

    def show_farm_crop_picker(self, image, crop, bar, path=None):
        window = self.dialog_window('点击要循环种植的作物图标')
        left, top, right, bottom = bar
        ratio = (bottom - top) / 130
        window.geometry(f'{right - left + 30}x240')
        ttk.Label(window, text=f'请点击“{crop}”图标的中心；自定义作物还需填写名称与成熟时间。').pack(pady=8)
        virtual = image.resize(VIRTUAL, Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(virtual.crop(bar), master=window)
        label = ttk.Label(window, image=photo); label.image = photo; label.pack()
        def choose(event):
            x, y = event.x + left, event.y + top
            if not 45 * ratio <= event.y <= 90 * ratio:
                messagebox.showinfo('提示', '请点击作物图片的中心，不要点击数量。', parent=window); return
            try:
                save_template(virtual, DATA, crop, x, y, bar=bar, path=path)
            except (OSError, ValueError) as exc:
                messagebox.showerror('无法采集图标', str(exc), parent=window); return
            self.farm_crop.set(crop)
            self.update_farm_icon_status()
            self.log(f'作物栏（{image.width}×{image.height}）：已保存当前设备的 {crop} 图标，范围 {bar}。请返回花园主页。')
            window.destroy()
        label.bind('<Button-1>', choose)

    def screen_awake_interval_changed(self, *_):
        if self.awake_save_timer is not None:
            self.cancel_after(self.awake_save_timer)
        self.awake_save_timer = self.after(600, lambda: self.update_screen_awake(quiet=True))

    def update_screen_awake(self, save=True, quiet=False):
        if self.awake_save_timer is not None:
            self.cancel_after(self.awake_save_timer)
            self.awake_save_timer = None
        try:
            interval = int(self.awake_interval.get().strip())
            if not 1 <= interval <= 3600: raise ValueError()
        except ValueError:
            if not quiet: messagebox.showerror('常亮间隔无效', '请输入 1 至 3600 之间的整数（秒）。保留上次有效设置。')
            return False
        enabled = self.awake_enabled.get()
        if save:
            path = DATA / 'farm_settings.json'
            try:
                settings = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
                if not isinstance(settings, dict): settings = {}
                settings.update(keep_screen_on=enabled, wake_interval_seconds=interval)
                path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
            except (OSError, ValueError) as exc:
                if not quiet: messagebox.showerror('保存设置失败', str(exc))
                else: self.log('常亮设置保存失败：' + str(exc))
                return False
        self.screen_awake.configure(enabled, interval)
        return True

    def start_screen_awake(self, device, target):
        self.screen_awake.start(lambda: wake_selected_device(device, target))

    def save_farm_preference(self, key):
        """Save the edited field independently; never publish an invalid value."""
        crop = self.farm_crop.get()
        name = self.farm_custom_name.get().strip() if crop == CUSTOM else crop
        try:
            if key == 'click_interval_ms':
                value = int(self.farm_interval_ms.get().strip())
                if not 50 <= value <= 3000: raise ValueError('种植间隔须为 50～3000 毫秒的整数。')
                changes = {key: value}
            elif key == 'friend_interval_ms':
                changes = {key: self.friend_click_settings()}
            elif key == 'friend_crop':
                value = self.farm_friend_crop.get()
                if value not in FRIEND_CROP_CHOICES:
                    return False
                changes = {key: value}
            elif key in self.SWIPE_SETTINGS:
                changes = {key: self.swipe_speed_setting(key)}
            elif key == 'minutes':
                value = float(self.farm_minutes.get().strip())
                if not .1 <= value <= 1440: raise ValueError('成熟时间须为 0.1～1440 分钟。')
                changes = {key: value}
            elif key == 'crop':
                if crop not in CHOICES: return False
                changes = {key: crop, 'minutes': self.farm_minutes.get()}
                if self.farm_minutes.get().strip():
                    changes['minutes'] = float(self.farm_minutes.get())
            elif key == 'custom_name':
                changes = {key: self.farm_custom_name.get().strip()}
            else:
                choices = {
                    'device_batch': self.farm_device_batch,
                    'auto_open': self.farm_auto_open,
                    'grid_model_beta': self.farm_grid_model_beta,
                    'local_seedbar_model': self.farm_local_seedbar_model,
                    'slow_mode': self.farm_slow_mode,
                    'scheduled': self.farm_schedule,
                    'burn_in_capture': self.farm_burn_in_capture,
                    'auto_recover': self.farm_auto_recover,
                    'friend_harvest': self.farm_friend_harvest,
                    'friend_fast_mode': self.farm_friend_fast_mode,
                    'close_star_after_planting': self.farm_close_star,
                    'overlay_when_star_closed': self.farm_overlay_when_closed,
                }
                changes = {key: choices[key].get()}
                if key in ('friend_harvest', 'close_star_after_planting', 'overlay_when_star_closed'):
                    changes.update(close_star_after_planting=self.farm_close_star.get(),
                                   overlay_when_star_closed=self.farm_close_star.get() and self.farm_overlay_when_closed.get())
        except ValueError as exc:
            if key in self.SWIPE_SETTINGS:
                self.farm_settings_status.set(str(exc) + ' 保留上次有效值。')
            else:
                self.farm_settings_status.set('参数无效：间隔须为 50～3000 毫秒整数，成熟时间须为 0.1～1440 分钟；保留上次有效值。')
            return False
        path = DATA / 'farm_settings.json'
        try:
            settings = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            if not isinstance(settings, dict): settings = {}
            settings.setdefault('device_batch', self.farm_device_batch.get())
            settings.update(changes)
            settings.pop('friend_clicks', None)
            settings.pop('friend_batch_size', None)
            path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
        except (OSError, ValueError) as exc:
            self.farm_settings_status.set('保存设置失败：' + str(exc))
            return False
        if key == 'minutes':
            self.update_farm_icon_status()
        control = self.garden_control
        if control is not None:
            live = dict(changes)
            if key != 'minutes': live.pop('minutes', None)
            control.configure_runtime(live, crop=crop, name=name)
        if self.scheduled_farm_running:
            status = '已保存。已启动或登记的 Windows 任务使用原有设置。'
        elif key in self.SWIPE_SETTINGS:
            status = '已保存。普通循环下次对应滑动生效，作物倒计时继续。'
        else:
            status = '已保存。' + self.FARM_TIMING.get(key, '下次启动任务时使用。')
        self.farm_settings_status.set(status)
        return True

    def start_friend_loop(self):
        if not self.update_screen_awake(): return
        if self.running and self.garden_control is None:
            messagebox.showinfo('提示', '当前任务仍在运行，请先暂停。'); return
        try:
            prior = read_job(DATA)
        except ScheduleError as exc:
            messagebox.showerror('计划任务', str(exc)); return
        if prior and prior.get('kind') == HARVEST_REMINDER and prior.get('status') != 'cancelled':
            messagebox.showinfo('外出模式已启用', '请先结束外出模式，再启动好友采集。'); return
        if prior and prior.get('status') in ('armed', 'arming', 'running'):
            messagebox.showinfo('计划任务仍启用', 'Windows 定时种植已启用；请先取消定时任务，再启动好友采集。'); return
        try:
            interval = self.friend_click_settings()
        except ValueError:
            messagebox.showerror('好友采集设置无效', '间隔须为 50～3000 毫秒的整数。'); return
        if not self.save_farm_preference('friend_interval_ms'): return
        if not self.save_farm_preference('friend_refresh_speed'): return
        if not self.save_farm_preference('friend_crop'): return
        if not self.check_friend_crop_sample(): return
        refresh_speed = self.swipe_speed_setting('friend_refresh_speed')
        already_running = self.running
        control = self.garden_control if already_running else GardenControl(self.stop)
        try:
            control.start_friends(interval, self.farm_auto_recover.get(), refresh_speed=refresh_speed,
                                  crop=self.farm_friend_crop.get(), fast_mode=self.farm_friend_fast_mode.get())
        except RuntimeError as exc:
            messagebox.showinfo('任务正在停止', str(exc)); return
        self.log(f'已启用好友采集，采集作物：{self.farm_friend_crop.get()}，间隔 {interval} 毫秒。')
        if not already_running:
            self.garden_control = control
            self.launch_garden(control)

    def make_garden_orders(self, device, *, slow_mode=False, settings_provider=None, scroll_speed=ORDER_SCROLL_SPEED):
        assets = ROOT / 'assets'
        runner = FarmRunner(device, assets / 'farm', DATA, '订单', 1, assets / 'farm' / 'yellow.png',
                            self.stop, self.log, slow_mode=slow_mode, settings_provider=settings_provider)
        return GardenOrders(runner, assets / 'orders',
                            lambda status: self.events.put(('garden_orders', status)), scroll_speed=scroll_speed)

    def count_garden_orders(self):
        if not self.save_farm_preference('order_scroll_speed'):
            return
        if self.garden_control is not None:
            if self.garden_control.request_order_count():
                self.garden_order_status.set('待清点订单，当前操作结束后执行')
            else:
                self.log('任务正在停止，请稍后重新清点订单。')
            return

        slow_mode = self.farm_slow_mode.get()
        scroll_speed = self.swipe_speed_setting('order_scroll_speed')

        def work(device):
            with FarmRunLock(DATA):
                device.connect()
                orders = self.make_garden_orders(device, slow_mode=slow_mode, scroll_speed=scroll_speed)
                try:
                    orders.step(manual=True, can_submit=lambda: False)
                except Exception as exc:
                    orders.diagnostic(str(exc))
                    orders.status('清点未完成')
                    raise
        self.launch(work)

    def launch_garden(self, control):
        alerts = self.garden_alerts
        def work(device):
            with FarmRunLock(DATA):
                self.require_garden_automation()
                alerts.clear(suspended=False)
                alerts.bind(device.hdc, device.address)
                attempt = 0
                while not self.stop.is_set() and (control.farm_enabled.is_set() or control.friend_enabled.is_set()):
                    attempt += 1
                    try:
                        target = device.connect()
                        alerts.bind(device.hdc, target, connection_restored=True)
                        break
                    except Exception as exc:
                        self.log(f'第 {attempt} 次手机连接失败：{exc}')
                        if isinstance(exc, HdcServerUnavailable):
                            self.events.put(('hdc_recovery', None))
                        if self.stop.is_set() or not (control.farm_enabled.is_set() or control.friend_enabled.is_set()):
                            return
                        if not control.auto_recover:
                            if isinstance(exc, (NoAuthorizedUsbPhone, HdcServerUnavailable)):
                                raise
                            self.log('手机未连接，任务已暂停，请检查连接与授权。')
                            if control.farm_enabled.is_set():
                                alerts.warn('种植已暂停', failure_help(exc, device.address))
                            return
                        if control.farm_enabled.is_set():
                            title = '种植连接异常' if is_connection_failure(exc) else '种植受阻'
                            alerts.warn(title, failure_help(exc, device.address))
                        delay = RECOVERY_INTERVAL if attempt <= 3 else RECOVERY_BACKOFF
                        self.log(f'{delay} 秒后重新检查手机连接；可随时暂停。')
                        retry_at = time.monotonic() + delay
                        while (time.monotonic() < retry_at and not self.stop.is_set() and
                               control.auto_recover and
                               (control.farm_enabled.is_set() or control.friend_enabled.is_set())):
                            control.acknowledge_pauses()
                            control.wait(retry_at - time.monotonic())
                        if not control.auto_recover:
                            self.log('已关闭自动恢复，停止重试手机连接。')
                            return
                else:
                    return
                if self.stop.is_set() or not (control.farm_enabled.is_set() or control.friend_enabled.is_set()):
                    return
                def make_farm(config, stop):
                    return FarmRunner(device, ROOT / 'assets' / 'farm', DATA, config['name'],
                                      config['minutes'], Path(config['template']), stop, self.log,
                                      click_interval=config['click_interval_ms'] / 1000,
                                      auto_open=config['auto_open'], device_batch=config['device_batch'],
                                      overlay_when_star_closed=config.get('overlay_when_star_closed', False),
                                      settings_provider=control.runtime_settings,
                                      resume_current_garden=config.get('resume_current_garden', False))
                def make_friend():
                    interval = control.runtime_settings().get('friend_interval_ms', 100)
                    return FarmRunner(device, ROOT / 'assets' / 'farm', DATA, '好友采集', 1,
                                      ROOT / 'assets' / 'farm' / 'yellow.png', self.stop, self.log,
                                      friend_interval_ms=interval, settings_provider=control.runtime_settings)
                self.start_screen_awake(device, target)
                try:
                    GardenCoordinator(device, control, make_farm, make_friend, self.log, alerts,
                                      make_orders=lambda: self.make_garden_orders(device, settings_provider=control.runtime_settings),
                                      make_capture=lambda stop: GardenCapture(device, ROOT, DATA, stop, self.log, STAR_BUNDLE)).run()
                finally:
                    self.screen_awake.stop()
        if self.launch(work) is False:
            self.garden_control = None

    def pause_farm(self):
        if self.garden_control is not None:
            self.garden_control.pause_farm()
            self.garden_alerts.clear(suspended=True)
            self.log('已请求暂停种植；好友采集状态不变。')
        elif self.scheduled_farm_running:
            self.stop.set()
            self.garden_alerts.clear(suspended=True)
            self.log('已请求暂停种植，当前步骤结束后停止。')
        else:
            self.log('种植当前未运行。')

    def pause_friends(self):
        if self.garden_control is not None:
            self.garden_control.pause_friends()
            self.log('已请求暂停好友采集；种植倒计时继续。')
        else:
            self.log('好友采集当前未运行。')

    def friend_click_settings(self):
        interval = int(self.farm_friend_interval_ms.get().strip())
        if not 50 <= interval <= 3000:
            raise ValueError('好友点击设置超出范围')
        return interval

    def swipe_speed_setting(self, key):
        label, _, (minimum, maximum) = self.SWIPE_SETTINGS[key]
        message = f'{label}须为 {minimum}～{maximum} 像素/秒的整数。'
        try:
            speed = int(getattr(self, key).get().strip())
        except ValueError as exc:
            raise ValueError(message) from exc
        if not minimum <= speed <= maximum:
            raise ValueError(message)
        return speed

    def resume_farm_from_garden(self):
        title = '按当前花园状态继续'
        if self.task_button_state('farm') != 'idle' or (self.running and self.garden_control is None):
            messagebox.showinfo(title, '请先暂停种植并等当前操作结束。')
            return
        if not (DATA / 'farm_pending.json').is_file():
            messagebox.showinfo(title, '没有待确认的种植批次。可直接启动种植。')
            return
        if messagebox.askyesno(title, '请结束手机上的手动操作，打开自己的花园并关闭遮挡。\n'
                               '请先确认地块处于同一批状态。助手将抽查当前地块，确认后按实际状态等待成熟、收获或播种。\n\n'
                               '确认接回自动种植吗？', default='no'):
            self.start_farm(resume_current_garden=True)

    def start_farm(self, *, resume_current_garden=False):
        if not self.update_screen_awake(save=False): return
        if self.running and self.garden_control is None:
            messagebox.showinfo('提示', '当前任务仍在运行，请先暂停。'); return
        crop = self.farm_crop.get()
        if crop not in CHOICES:
            messagebox.showerror('请选择作物', '请先选择本次循环要种植的作物。'); return
        name = self.farm_custom_name.get().strip() if crop == CUSTOM else crop
        template = template_path(ROOT, DATA, crop)
        if not name:
            messagebox.showerror('请设置作物', '请填写自定义作物名称。'); return
        try:
            minutes = float(self.farm_minutes.get())
            if not .1 <= minutes <= 1440: raise ValueError()
        except ValueError:
            messagebox.showerror('成熟时间无效', '请按游戏显示填写成熟时间，范围为 0.1 至 1440 分钟。'); return
        try:
            interval_ms = int(self.farm_interval_ms.get().strip())
            if not 50 <= interval_ms <= 3000: raise ValueError()
        except ValueError:
            messagebox.showerror('点击间隔无效', '请输入 50 至 3000 之间的整数（毫秒）。'); return
        device_batch = self.farm_device_batch.get()
        auto_open, scheduled = self.farm_auto_open.get(), self.farm_schedule.get()
        friend_harvest = self.farm_friend_harvest.get()
        if friend_harvest and not self.check_friend_crop_sample(): return
        try:
            friend_interval = self.friend_click_settings()
        except ValueError:
            messagebox.showerror('好友采集设置无效', '间隔须为 50～3000 毫秒的整数。'); return
        try:
            swipe_speeds = {key: self.swipe_speed_setting(key) for key in self.SWIPE_SETTINGS}
        except ValueError as exc:
            messagebox.showerror('滑动速度无效', str(exc)); return
        capture_setting = getattr(self, 'farm_burn_in_capture', None)
        burn_in_capture = capture_setting is not None and capture_setting.get()
        if burn_in_capture and (scheduled or not auto_open):
            messagebox.showerror('防烧屏兼容模式', '请使用普通循环并勾选自动打开鸿蒙星空。Windows 定时种植每轮会退出程序并结束手机采集会话。'); return
        if scheduled and friend_harvest:
            messagebox.showerror('模式不兼容', '定时模式会关闭程序，等待期间无法采集好友；请取消其中一个选项。'); return
        if self.farm_close_star.get() and (friend_harvest or not auto_open):
            messagebox.showerror('模式不兼容', '等待期间关闭元服务需要开启自动打开，且不能同时自动采集好友。'); return
        if scheduled and not auto_open:
            messagebox.showerror('需要自动打开', '定时启动模式需要勾选“检查前台并尝试自动打开鸿蒙星空”。'); return
        if scheduled and self.running:
            messagebox.showerror('当前任务仍在运行', '定时关闭模式需要先暂停当前好友采集。'); return
        try:
            prior = read_job(DATA)
        except ScheduleError as exc:
            messagebox.showerror('计划任务', str(exc)); return
        if prior and prior.get('kind') == HARVEST_REMINDER and prior.get('status') != 'cancelled':
            messagebox.showinfo('外出模式已启用', '请先结束外出模式，再启动自动种植。'); return
        if not scheduled and prior and prior.get('status') in ('armed', 'arming', 'running'):
            messagebox.showinfo('计划任务仍启用', '请先点击“取消定时任务”，再启动普通循环。'); return
        settings = {'crop': crop, 'minutes': minutes, 'custom_name': self.farm_custom_name.get().strip(),
                    'click_interval_ms': interval_ms, 'device_batch': device_batch, 'auto_open': auto_open,
                    'scheduled': scheduled, 'friend_harvest': friend_harvest, 'friend_interval_ms': friend_interval,
                    'friend_crop': self.farm_friend_crop.get(),
                    'friend_fast_mode': self.farm_friend_fast_mode.get(),
                    'burn_in_capture': burn_in_capture,
                    **swipe_speeds,
                    'auto_recover': self.farm_auto_recover.get(),
                    'grid_model_beta': self.farm_grid_model_beta.get(),
                    'local_seedbar_model': self.farm_local_seedbar_model.get(),
                    'slow_mode': self.farm_slow_mode.get(),
                    'close_star_after_planting': self.farm_close_star.get(),
                    'overlay_when_star_closed': self.farm_close_star.get() and self.farm_overlay_when_closed.get() and not burn_in_capture,
                    'keep_screen_on': self.screen_awake.settings()[0],
                    'wake_interval_seconds': self.screen_awake.settings()[1]}
        (DATA / 'farm_settings.json').write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
        if not scheduled:
            already_running = self.running
            control = self.garden_control if already_running else GardenControl(self.stop)
            config = dict(settings, name=name, template=str(template), resume_current_garden=resume_current_garden)
            try:
                control.start_farm(config)
            except RuntimeError as exc:
                messagebox.showinfo('任务正在停止', str(exc)); return
            if already_running:
                self.garden_alerts.clear(suspended=False)
            self.log(f'已启用自动种植：{name}，成熟时间 {minutes:g} 分钟。')
            if not already_running:
                self.garden_control = control
                self.launch_garden(control)
            return
        alerts = self.garden_alerts
        def work(device):
            with FarmRunLock(DATA):
                self.require_garden_automation()
                alerts.clear(suspended=False)
                alerts.bind(device.hdc, device.address)
                try:
                    target = device.connect()
                    alerts.bind(device.hdc, target, connection_restored=True)
                except Exception as exc:
                    if not self.stop.is_set():
                        alerts.warn('种植已暂停', failure_help(exc, device.address))
                    raise
                self.log(f'开始自动种植：{name}，成熟时间 {minutes:g} 分钟，目标点击间隔 {interval_ms} 毫秒。')
                runner = FarmRunner(device, ROOT / 'assets' / 'farm', DATA, name, minutes, template, self.stop,
                                    self.log, click_interval=interval_ms / 1000,
                                    auto_open=auto_open, device_batch=device_batch,
                                    grid_model_beta=settings['grid_model_beta'],
                                    local_seedbar_model=settings['local_seedbar_model'],
                                    slow_mode=settings['slow_mode'],
                                    seedbar_scroll_speed=settings['seedbar_scroll_speed'],
                                    friend_harvest=friend_harvest, friend_interval_ms=friend_interval,
                                    overlay_when_star_closed=settings['overlay_when_star_closed'],
                                    resume_current_garden=resume_current_garden)
                self.start_screen_awake(device, target)
                try:
                    if not scheduled:
                        runner.run(); return
                    _, planted = run_scheduled_with_recovery(runner, settings['auto_recover'], alerts)
                    if self.stop.is_set(): raise FarmStopped('已暂停。')
                    alerts.clear()
                    wait = runner_next_check_seconds(runner, planted)
                    if planted and settings['close_star_after_planting']:
                        close_star_after_planting(device, self.log, settings['overlay_when_star_closed'])
                    old = read_job(DATA) or {}
                    job = {'task_name': old.get('task_name', ''), 'crop': crop, 'name': name,
                           'minutes': minutes, 'interval_ms': interval_ms, 'device_batch': device_batch,
                           'auto_recover': settings['auto_recover'],
                           'grid_model_beta': settings['grid_model_beta'],
                           'local_seedbar_model': settings['local_seedbar_model'],
                           'slow_mode': settings['slow_mode'],
                           'seedbar_scroll_speed': settings['seedbar_scroll_speed'],
                           'close_star_after_planting': settings['close_star_after_planting'],
                           'overlay_when_star_closed': settings['overlay_when_star_closed'],
                           'keep_screen_on': self.screen_awake.settings()[0],
                           'wake_interval_seconds': self.screen_awake.settings()[1],
                           'hdc': device.hdc, 'ocr': device.ocr, 'address': device.address,
                           'expected_device': device.device}
                    if not template.is_file():
                        job['device_seed_size'] = device.screen_size
                    job = arm_job(DATA, ROOT, job, time.time() + wait)
                    if self.stop.is_set():
                        cancel_job(DATA); raise FarmStopped('已暂停并取消定时任务。')
                    self.log(f'定时任务已创建：{datetime.fromtimestamp(job["next_run_at"]).strftime("%Y-%m-%d %H:%M:%S")}；程序即将退出。')
                    self.events.put(('scheduled_close', None))
                except FarmStopped as exc:
                    if scheduled and not self.stop.is_set():
                        runner.diagnostic(str(exc))
                        alerts.warn('种植已暂停', failure_help(exc, device.address))
                    self.log('自动种植已暂停：' + str(exc))
                except Exception as exc:
                    if scheduled:
                        runner.diagnostic(str(exc))
                        if not self.stop.is_set():
                            alerts.warn('种植已暂停', failure_help(exc, device.address))
                    raise
                finally:
                    self.screen_awake.stop()
        self.scheduled_farm_running = True
        if self.launch(work) is False:
            self.scheduled_farm_running = False

    @staticmethod
    def require_garden_automation():
        job = read_job(DATA) or {}
        if job.get('kind') == HARVEST_REMINDER and job.get('status') != 'cancelled':
            raise ScheduleError('请先结束外出模式，再启动花园自动任务。')

    def start_harvest_reminder(self):
        if self.running:
            messagebox.showinfo('外出收获提醒', '请暂停种植和好友采集，等当前操作结束后再开启。')
            return
        try:
            job = arm_harvest_reminder(DATA, ROOT, self.tcp_address.get().strip(), self.farm_minutes.get(), self.log)
            due = datetime.fromtimestamp(job['next_run_at']).strftime('%Y-%m-%d %H:%M:%S')
            self.garden_alerts.clear(suspended=True)
            self.log(f'外出收获提醒已设置，首次预计 {due}，之后每 {job["repeat_seconds"] / 60:g} 分钟提醒。')
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            messagebox.showerror('设置外出收获提醒失败', str(exc))
        finally:
            self.update_schedule_status()

    def end_harvest_reminder(self):
        self.cancel_farm_schedule(away=True)

    def cancel_farm_schedule(self, *, away=False):
        if self.running:
            messagebox.showinfo('提示', '请先暂停并等待当前任务结束。'); return
        try:
            with FarmRunLock(DATA):
                job = read_job(DATA) or {}
                is_away = job.get('kind') == HARVEST_REMINDER and job.get('status') != 'cancelled'
                if is_away != away:
                    return
                removed = cancel_job(DATA)
            if away:
                self.log('外出模式已结束。可以重新启动自动种植。')
                return
            self.garden_alerts.clear()
            self.farm_schedule.set(False)
            settings_path = DATA / 'farm_settings.json'
            if settings_path.is_file():
                settings = json.loads(settings_path.read_text(encoding='utf-8'))
                settings['scheduled'] = False
                settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
            self.log('定时任务已取消。' if removed else '没有已保存的定时任务。')
        except Exception as exc:
            messagebox.showerror('取消定时任务失败', str(exc))
        finally:
            self.update_schedule_status()

    def start_harvest_test(self):
        try:
            active = read_job(DATA) or {}
            minutes = self.farm_minutes.get().strip() or '30'
            if active.get('kind') == HARVEST_REMINDER and active.get('status') == 'armed':
                if 'repeat_seconds' in active:
                    minutes = active['repeat_seconds'] / 60
            job = arm_harvest_reminder(DATA, ROOT, self.tcp_address.get().strip(), minutes, self.log, test=True)
            due = datetime.fromtimestamp(job['next_run_at']).strftime('%H:%M:%S')
            self.log(f'【外出推送测试】已登记 Windows 计划任务，预计 {due} 发送。')
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            messagebox.showerror('设置外出推送测试失败', str(exc))
        finally:
            self.update_reminder_test_status(HARVEST_REMINDER)

    def start_lock_pause_test(self):
        try:
            job = arm_lock_pause_test(DATA, ROOT, self.tcp_address.get().strip(), self.log)
            due = datetime.fromtimestamp(job['next_run_at']).strftime('%H:%M:%S')
            self.log(f'【锁屏暂停推送测试】已登记 Windows 计划任务，预计 {due} 发送。')
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            messagebox.showerror('设置锁屏暂停推送测试失败', str(exc))
        finally:
            self.update_reminder_test_status(LOCK_PAUSE_REMINDER)

    def update_reminder_test_status(self, kind):
        locked = kind == LOCK_PAUSE_REMINDER
        button = self.lock_pause_test_button if locked else self.harvest_test_button
        status = self.lock_pause_test_status if locked else self.harvest_test_status
        button.state(['!disabled'])
        try:
            job = read_job(reminder_test_data(DATA, kind))
            if not job:
                status.set('')
                return
            self.show_harvest_logs(job, test=True)
            state = job['status']
            if reminder_test_pending(job, time.time()):
                button.state(['disabled'])
                due = datetime.fromtimestamp(job['next_run_at']).strftime('%H:%M:%S')
                detail = '正在发送' if state == 'sending' else f'预计 {due} 发送'
            else:
                location = '锁屏或通知中心' if locked else '更多通知'
                details = {'armed': '未在有效期内启动，请重试', 'arming': '设置未完成，请重试',
                           'sending': '发送结果未确认', 'sent': f'华为已受理，请查看手机{location}',
                           'missed': '已错过发送时间', 'needs_attention': job.get('last_error', '请查看日志')}
                detail = details.get(state, state)
            status.set(detail)
        except (ScheduleError, KeyError, TypeError, ValueError, OSError, ArithmeticError) as exc:
            status.set('测试状态读取失败 ' + str(exc))

    def refresh_schedule_status(self):
        self.update_schedule_status()
        self.update_reminder_test_status(HARVEST_REMINDER)
        self.update_reminder_test_status(LOCK_PAUSE_REMINDER)
        if self.classic_wol_buttons:
            self.refresh_wol_status()
        self.after(5000, self.refresh_schedule_status)

    def show_harvest_logs(self, job, *, test=False):
        event_id = job.get('event_id')
        kind = job.get('kind', HARVEST_REMINDER)
        cursor = (test, kind)
        seen_event, seen_sequence = self.harvest_log_cursors.get(cursor, (None, 0))
        prefix = reminder_test_prefix(kind) if test else ''
        for sequence, recorded_at, message in job.get('reminder_logs', []):
            if event_id != seen_event or sequence > seen_sequence:
                stamp = datetime.fromtimestamp(recorded_at).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
                self.events.put(('log', f'{stamp}  {prefix}{message}'))
                self.harvest_log_cursors[cursor] = (event_id, sequence)

    def update_schedule_status(self):
        self.harvest_reminder_active = False
        try:
            job = read_job(DATA)
            if not job:
                self.schedule_status.set('定时任务：未设置'); return
            state = job.get('status', 'unknown')
            if job.get('kind') == HARVEST_REMINDER:
                self.show_harvest_logs(job)
                if state == 'cancelled':
                    self.schedule_status.set('外出收获提醒：已结束')
                    return
                self.harvest_reminder_active = True
                due = float(job['next_run_at'])
                if state == 'armed' and 'repeat_seconds' in job:
                    now = time.time()
                    interval = job['repeat_seconds']
                    next_due = datetime.fromtimestamp(next_harvest_at(job, now)).strftime('%Y-%m-%d %H:%M:%S')
                    last = job.get('last_cycle_status')
                    if last == 'sending' and now >= due + job['last_cycle'] * interval + min(interval, REMINDER_START_WINDOW):
                        last = 'unconfirmed'
                    results = {'sending': '正在发送', 'sent': '华为已受理', 'missed': '已错过',
                               'unconfirmed': '发送结果未确认', 'needs_attention': job.get('last_error', '请查看日志')}
                    detail = f'外出收获提醒：下次 {next_due}，每 {interval / 60:g} 分钟'
                    if last in results:
                        detail += '，最近一次尝试：' + results[last]
                    self.schedule_status.set(detail)
                    return
                expired = time.time() >= due + REMINDER_START_WINDOW
                if state in ('armed', 'arming') and expired:
                    state = 'missed'
                elif state == 'sending' and expired:
                    state = 'unconfirmed'
                details = {'armed': '预计 ' + datetime.fromtimestamp(due).strftime('%Y-%m-%d %H:%M:%S'),
                           'arming': '设置中', 'sending': '正在发送', 'sent': '华为已受理',
                           'missed': '已错过，本轮结束', 'unconfirmed': '发送结果未确认',
                           'needs_attention': job.get('last_error', '请查看日志')}
                self.schedule_status.set('外出收获提醒：' + details.get(state, state))
                return
            names = {'armed': '已启用', 'arming': '设置中', 'running': '执行中',
                     'cancelled': '已取消', 'needs_attention': '需要人工检查'}
            detail = names.get(state, state)
            if state == 'armed' and job.get('next_run_at'):
                detail += '，下次：' + datetime.fromtimestamp(job['next_run_at']).strftime('%Y-%m-%d %H:%M:%S')
            if state == 'needs_attention': detail += '：' + str(job.get('last_error', '请查看日志'))
            self.schedule_status.set('定时任务：' + detail)
        except (ScheduleError, KeyError, TypeError, ValueError, OSError, ArithmeticError) as exc:
            self.schedule_status.set('定时任务：读取失败 ' + str(exc))
        finally:
            if self.harvest_reminder_active:
                self.cancel_schedule_button.pack_forget()
            elif not self.cancel_schedule_button.winfo_manager():
                self.cancel_schedule_button.pack(side='left', padx=8, before=self.farm_logs_button)

    def on_close(self):
        if self.wol_pairing_stop is not None:
            self.wol_pairing_stop.set()
        self.monitor.stop(wait=False)
        if self.monitor.running:
            self.after(100, self.on_close)
            return
        self.update_screen_awake(quiet=True)
        if self.running:
            self.close_when_done = True
            self.stop.set()
            self.log('正在停止当前操作，结束后关闭窗口。')
        else:
            self.save_accounts(repeat=False)
            self.root.destroy()

    def close_resources(self, event):
        if event.widget == self.root:
            for timer in tuple(self.timers):
                self.cancel_after(timer)
            self.garden_alerts.close()
            self.audit.close()

    def dialog_window(self, title, *, transient=False):
        window = tk.Toplevel(self.root)
        window.title(title)
        if self.root.state() == 'withdrawn':
            # A Tk transient of a withdrawn window is hidden as well.
            def raise_dialog():
                if window.winfo_exists():
                    window.lift()
                    window.focus_force()
            window.after_idle(raise_dialog)
        elif transient:
            window.transient(self.root)
        return window

    def show_detail(self, tree):
        selected = tree.selection()
        if len(selected) != 1:
            messagebox.showinfo('提示', '请选择一条记录查看详情。'); return
        account, reason = tree.item(selected[0], 'values')
        window = self.dialog_window(f'账号详情 - {account}')
        window.geometry('880x760')
        frame = ttk.Frame(window, padding=10); frame.pack(fill='both', expand=True)
        ttk.Label(frame, text=f'账号：{account}', font=('', 12, 'bold')).pack(anchor='w')
        ttk.Label(frame, text=f'状态或原因：{reason}', wraplength=840, justify='left').pack(anchor='w', pady=(6, 8))
        notebook = ttk.Notebook(frame); notebook.pack(fill='both', expand=True)
        source = DATA / 'sources' / f'{account}.jpg'
        before = DATA / f'before_{account}.jpg'
        after = DATA / f'after_{account}.jpg'
        screenshots = [
            ('采集来源', source, '采集时 OCR 对应的原始屏幕；数字可能误识，请人工核对。', '旧记录可能没有保存来源图；可回到原页面重新采集。'),
            ('搜索截图', before, '最近一次搜索时的截图，可能来自较早一次尝试。', '没有找到该账号的搜索截图。'),
        ]
        # Older after-images can belong to a previous successful attempt.
        if after.exists() and (not before.exists() or after.stat().st_mtime >= before.stat().st_mtime):
            screenshots.append(('添加后截图', after, '最近保存的点击添加后截图，请核对实际状态。', '没有找到添加后截图。'))
        for title, path, description, missing in screenshots:
            page = ttk.Frame(notebook, padding=8); notebook.add(page, text=title)
            ttk.Label(page, text=description, wraplength=820).pack(anchor='w')
            if not path.is_file():
                ttk.Label(page, text=missing, foreground='#777777').pack(pady=30)
                continue
            try:
                with Image.open(path) as original:
                    preview = original.convert('RGB')
                    preview.thumbnail((780, 580), Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(preview, master=window)
                label = ttk.Label(page, image=photo); label.image = photo; label.pack(expand=True)
                ttk.Button(page, text='打开原图放大查看', command=lambda p=path: os.startfile(str(p))).pack(pady=5)
            except (OSError, ValueError) as exc:
                ttk.Label(page, text=f'截图无法读取：{exc}').pack(pady=30)

    def resolve_error(self):
        if self.running:
            messagebox.showinfo('提示', '请先暂停或等待当前任务完成。'); return
        accounts = self.error_list.selection()
        if not accounts:
            messagebox.showinfo('提示', '请先选择已在手机上确认处理完成的账号。'); return
        for account in accounts:
            write_result(DATA / 'results.csv', account, '人工确认已处理')
        self.refresh_lists(prune=True)
        self.log(f'已人工确认 {len(accounts)} 个账号处理完成，详情可在处理历史中查看。')

    def correct_error(self):
        if self.running:
            messagebox.showinfo('提示', '请先暂停或等待当前任务完成。'); return
        selected = self.error_list.selection()
        if len(selected) != 1:
            messagebox.showinfo('提示', '请选择一条异常账号进行修正。'); return
        original = selected[0]
        corrected = simpledialog.askstring('修正账号', f'原账号：{original}\n请输入核对后的十位账号：', initialvalue=original, parent=self.root)
        if corrected is None: return
        corrected = corrected.strip()
        if not re.fullmatch(r'\d{10}', corrected) or corrected == original:
            messagebox.showerror('账号无效', '请输入与原账号不同的十位数字。'); return
        history = load_history(DATA / 'results.csv')
        current = self.ids.get('1.0', 'end-1c')
        if corrected not in history and corrected not in current.split():
            self.ids.insert('end', ('\n' if current else '') + corrected)
        write_result(DATA / 'results.csv', original, f'人工修正为 {corrected}')
        self.refresh_lists(prune=True)
        if corrected in history:
            self.log(f'{original} 已修正为 {corrected}；新账号已有历史状态：{history[corrected]}。')
        else:
            self.log(f'{original} 已修正为 {corrected}；新账号已加入待处理。')

    def resolve_uncertain(self, completed):
        if self.running:
            messagebox.showinfo('提示', '请先暂停或等待当前任务完成。'); return
        accounts = self.uncertain_list.selection()
        if not accounts:
            messagebox.showinfo('提示', '请先选择已检查的账号。'); return
        result = '人工确认已处理' if completed else '异常跳过：人工确认未发送，可重试'
        for account in accounts:
            write_result(DATA / 'results.csv', account, result)
        self.refresh_lists(prune=True)
        self.log(f'已更新 {len(accounts)} 个账号的确认状态。')

    def save_accounts(self, *, repeat=True):
        try:
            current = self.ids.get('1.0', 'end-1c')
            if current != self.last_saved:
                temp = DATA / 'accounts.tmp'
                temp.write_text(current, encoding='utf-8')
                temp.replace(self.accounts_file)
                self.last_saved = current
        except OSError as exc:
            self.status.set('账号列表保存失败：' + str(exc))
        if repeat:
            self.after(1000, self.save_accounts)

    def open_logs(self):
        os.startfile(str(DATA / 'logs'))

    def clear_log_preview(self):
        self.logbox.configure(state='normal')
        self.logbox.delete('1.0', 'end')
        self.logbox.configure(state='disabled')
        self.log_preview_revision += 1

    def choose(self, var):
        p = filedialog.askopenfilename(filetypes=[('程序', '*.exe'), ('所有文件', '*.*')])
        if p: var.set(p)

    def log(self, text):
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
        try: self.audit.write(text)
        except OSError: pass
        self.events.put(('log', f'{stamp}  {text}'))

    def change_monitor_interval(self, event=None):
        try:
            self.monitor.configure(interval=int(self.monitor_interval.get()))
            return True
        except (ValueError, OSError) as exc:
            self.monitor_interval.set(str(self.monitor.interval))
            messagebox.showerror('监听设置错误', str(exc))
            return False

    def change_monitor_settings(self, event=None):
        try:
            self.monitor.configure(interval=int(self.monitor_interval.get()),
                                   target=self.monitor_target.get(), hdc=self.hdc.get().strip())
            self.monitor_fields['tcp'].set('待重连验证')
            self.monitor_fields['forward'].set('待重连验证')
            return True
        except (ValueError, OSError) as exc:
            self.monitor_target.set(self.monitor.selected)
            messagebox.showerror('监听设置错误', str(exc))
            return False

    def start_monitor(self):
        if not self.change_monitor_settings():
            return
        try:
            if self.monitor.start():
                self.monitor_fields['running'].set('正在监听')
                self.overlay_check.state(['disabled'])
                self.log('WOL 监听期间，种植的悬浮窗隐藏/恢复命令暂停；种植本身照常运行。')
        except (OSError, RuntimeError) as exc:
            self.log('无法启动抖音监听：' + str(exc))
            messagebox.showerror('监听启动失败', str(exc))

    def stop_monitor(self):
        self.monitor.stop(wait=False)
        self.monitor_fields['running'].set('正在停止' if self.monitor.running else '已停止')

    def pump(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == 'log':
                    self.logbox.configure(state='normal'); self.logbox.insert('end', value+'\n'); self.logbox.see('end'); self.logbox.configure(state='disabled')
                    self.status.set(value)
                elif kind == 'ids':
                    self.ids.delete('1.0', 'end'); self.ids.insert('1.0', '\n'.join(value)); self.refresh_lists()
                elif kind == 'result': self.refresh_lists(prune=True)
                elif kind == 'tcp_connected':
                    try:
                        self.tcp_box['values'] = remember_tcp_address(self.tcp_history_path, value)
                    except OSError as exc:
                        self.log('TCP 历史保存失败：' + str(exc))
                elif kind == 'hdc_recovery':
                    self.hdc_recovery_button.pack(side='left', padx=(8, 0))
                elif kind == 'crop_picker': self.show_farm_crop_picker(*value)
                elif kind == 'friend_crop_picker': self.show_friend_crop_picker(*value)
                elif kind == 'friend_region_picker': self.show_friend_region_picker(*value)
                elif kind == 'garden_orders': self.garden_order_status.set(value)
                elif kind == 'model_download_progress': self.model_download_status.set(value)
                elif kind == 'model_download_done':
                    self.model_download_running = False
                    if value is None:
                        self.farm_local_seedbar_model.set(True)
                        self.save_farm_preference('local_seedbar_model')
                        self.model_download_status.set('本地模型已安装，补定位已开启')
                    else:
                        self.model_download_status.set('下载未完成。可再次点击继续。')
                        self.log('本地模型：' + value)
                elif kind == 'monitor':
                    for field, val in value.items():
                        if field in self.monitor_fields:
                            if field == 'running':
                                val = '正在监听' if val else '已停止'
                                if not value[field] and not self.monitor.running:
                                    self.overlay_check.state(['!disabled'] if self.farm_close_star.get() else ['disabled'])
                            if field == 'focus' and val:
                                val = f'{val} / PID {value.get("pid") or "?"}'
                            self.monitor_fields[field].set(str(val) if val is not None else '未检测')
                elif kind == 'wol_pairing_done':
                    self.finish_wol_operation()
                elif kind == 'wol_operation_started':
                    if self.wol_pairing_stop is value[0]:
                        self.wol_operation_status.set(f'正在{value[1]}…')
                elif kind == 'wol_subscription_status':
                    self.wol_status_checking = None
                    self.wol_subscription_result = value
                    self.refresh_wol_status()
                elif kind == 'scheduled_close': self.close_when_done = True
                elif kind == 'done':
                    self.running = False
                    self.foreground_task = None
                    self.garden_control = None
                    self.scheduled_farm_running = False
                    self.finish_wol_operation()
                    self.refresh_lists(prune=True)
                    self.update_schedule_status()
                    if self.close_when_done:
                        self.save_accounts(repeat=False)
                        self.root.destroy(); return
        except queue.Empty: pass
        self.refresh_task_buttons()
        self.refresh_wol_actions()
        if self.monitor.running != self.monitor_target_entry.instate(['disabled']):
            self.monitor_target_entry.state(['disabled'] if self.monitor.running else ['!disabled'])
        self.after(150, self.pump)

    def launch(self, fn, *, task=None):
        if self.running:
            messagebox.showinfo('提示', '当前任务仍在运行。'); return False
        if not Path(self.hdc.get()).is_file() or not Path(self.ocr.get()).is_file():
            messagebox.showerror('缺少工具', '请选择有效的 hdc.exe 和 tesseract.exe。'); return False
        self.hdc_recovery_button.pack_forget()
        device = Device(self.hdc.get(), self.ocr.get(), self.tcp_address.get(),
                        on_connected=lambda address: self.events.put(('tcp_connected', address)), log=self.log)
        self.running = True
        self.foreground_task = task
        self.stop.clear()
        def worker():
            try:
                fn(device)
            except (NoAuthorizedUsbPhone, HdcServerUnavailable) as exc:
                reason = HDC_SERVER_HELP if isinstance(exc, HdcServerUnavailable) else str(exc)
                self.log(f'已停止：{reason}')
                self.events.put(('hdc_recovery', None))
            except Exception as exc:
                self.log(f'已停止：{exc}')
            finally:
                self.events.put(('done', None))
        try:
            threading.Thread(target=worker, daemon=True).start()
        except RuntimeError as exc:
            self.running = False
            self.foreground_task = None
            messagebox.showerror('任务启动失败', str(exc))
            return False
        return True

    def report_connected(self, device, target):
        self.garden_alerts.bind(device.hdc, target, connection_restored=True)
        width, height = device.screen_size
        self.log(f'手机已连接：{target}（{width}×{height} 竖屏）')

    def check_tcp_on_enter(self, _event):
        self.check()
        return 'break'

    def check(self):
        self.launch(lambda device: self.report_connected(device, device.connect()))

    def recover_hdc(self):
        if self.running:
            messagebox.showinfo('重启 HDC 后恢复', '请先暂停当前任务。')
            return
        if self.tcp_address.get().strip() and not messagebox.askyesno(
                '重启 HDC 后恢复', '重启电脑端 HDC 服务可能会中断共用该服务的调试任务。是否继续？'):
            return

        def work(device):
            with FarmRunLock(DATA):
                recover = device.recover_tcp if device.address else device.recover_usb
                self.report_connected(device, recover(self.stop, self.log))
        self.launch(work)

    def redetect_page(self, page):
        def work(device):
            with FarmRunLock(DATA):
                device.connect()
                width, height = device.screen_size
                self.log(f'{page}（{width}×{height}）：正在重新识别页面位置。')
                image = device.screenshot('page_redetect')
                if page == '星空寻友':
                    device.locate_friend_search(image, force=True)
                elif page == '我的花园':
                    vision = FarmVision(ROOT / 'assets' / 'farm', device.page_positions('farm'))
                    vision.board_position(image, force=True)
                elif page == '花园订单':
                    from garden_orders import OrderVision
                    vision = OrderVision(ROOT / 'assets' / 'orders')
                    frame = vision.frame(image)
                    layout = vision.panel_layout(frame)
                    if layout is None:
                        raise FarmStopped('请在手机上打开花园订单面板，再重新识别。')
                    device.page_positions('garden_orders').save(panel=layout.title, close=layout.close)
                elif page == '抖音评论或消息':
                    device.comment_region(image, force=True)
                else:
                    from friend_harvest import FriendHarvester
                    from types import SimpleNamespace
                    runner = SimpleNamespace(device=device, vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm'))
                    harvester = FriendHarvester(runner)
                    harvester.redetect(image, 'return_home' if page == '好友花园' else 'list_title')
                self.log(f'{page}（{width}×{height}）：已重新识别并保存页面位置。')
        self.launch(work)

    def build_classic_wol_tab(self):
        panel = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(panel, text='WOL 推送')
        for variable in (self.wol_pair_status, self.wol_sender_status, self.wol_subscription_status, self.wol_operation_status):
            ttk.Label(panel, textvariable=variable, wraplength=820).pack(anchor='w', pady=3)
        for method, (label, help_text) in self.WOL_ACTIONS.items():
            row = ttk.Frame(panel)
            row.pack(anchor='w', pady=4)
            button = ttk.Button(row, text=label, command=getattr(self, method), width=24)
            button.pack(side='left', padx=(0, 6))
            self.classic_wol_buttons[method] = button
            self.make_help_icon(row, label, help_text).pack(side='left')
        ttk.Button(panel, text='刷新推送状态', command=lambda: self.refresh_wol_status(query=True)).pack(anchor='w', pady=6)

    def refresh_wol_status(self, *, query=False):
        try:
            record = self.garden_alerts.store.load()
            stored = f'已配对 · {record.target}' if record else '未配对'
        except OSError:
            record = None
            stored = '配对信息无法读取，请重新配对或清除本机记录'
        selected = self.tcp_address.get().strip()
        self.wol_record = record
        matches = record and (not selected or selected == record.target)
        if record and not matches:
            stored += ' · 与当前选中的设备不一致'
        elif matches and not record.token:
            stored += ' · 缺少手机推送登记'
        self.wol_pair_status.set(f'电脑配对 · {stored}')
        sender = self.garden_alerts.sender
        public = self.wol_public if sender is None else None
        if public:
            try:
                sender = public.sender_for(record) if matches else None
                service = '当前手机已登记' if sender else '待授权 · 配对后联系运营方'
            except (OSError, ValueError):
                service = '公开版 HTTPS 配置异常'
        else:
            service = ('已配置 HTTPS' if sender and sender.url.startswith('https://') else
                       '公开版 HTTPS 配置异常' if self.wol_public_error else '未配置 HTTPS')
        self.wol_sender_status.set('云发送服务 · ' + service)
        ready = bool(matches and sender and sender.url.startswith('https://') and record.token)
        if not ready:
            if public and matches:
                result = '尚未连接 · 可点击「连接手机收获订阅」查看设备 ID 或重试'
            else:
                result = '需先完成当前手机配对、手机推送登记和 HTTPS 服务配置'
        elif self.wol_status_checking == record:
            result = '正在查询…'
        elif self.wol_subscription_result and self.wol_subscription_result[0] == record:
            result = self.wol_subscription_result[1]
        else:
            result = '待查询'
        self.wol_subscription_status.set(f'收获订阅 · {result}')
        self.refresh_wol_actions()
        if not (query and ready and self.wol_status_checking is None):
            return
        self.wol_status_checking = record
        self.wol_subscription_status.set('收获订阅 · 正在查询…')

        def work():
            try:
                enabled = sender.harvest_subscription_enabled(record.token)
                status = '已开启' if enabled else '未开启 · 请在手机 WOL 通知设置确认'
            except (OSError, RuntimeError, ValueError):
                status = '查询失败 · 请检查云发送服务'
            self.events.put(('wol_subscription_status', (record, status)))

        threading.Thread(target=work, daemon=True, name='wol-subscription-status').start()

    def refresh_wol_actions(self):
        busy = self.wol_pairing_stop is not None
        control = self.garden_control
        phone_available = not self.running or (control is not None and control.can_request_wol_operation())
        record = self.wol_record
        selected = self.tcp_address.get().strip()
        sender = self.garden_alerts.sender
        allow_subscription = sender.url.startswith('https://') if sender is not None else self.wol_public is not None
        self.wol_actions_enabled = {
            'pair_wol': not busy and phone_available,
            'connect_harvest_subscription': bool(not busy and phone_available and record
                                                  and (not selected or record.target == selected)
                                                  and allow_subscription
                                                  and (record.token or sender is None)),
            'forget_wol': not busy and (record is not None or self.garden_alerts.store.path.exists()),
        }
        for method, button in self.classic_wol_buttons.items():
            enabled = self.wol_actions_enabled[method]
            if enabled == button.instate(['disabled']):
                button.state(['!disabled'] if enabled else ['disabled'])

    def finish_wol_operation(self):
        if self.wol_pairing_stop is not None:
            self.wol_pairing_stop = None
            self.wol_operation_status.set('')
            self.refresh_wol_status(query=True)

    def connect_harvest_subscription(self):
        self.refresh_wol_status()
        if not self.wol_actions_enabled['connect_harvest_subscription']:
            return
        enrollment = {}
        if self.wol_public is not None and self.garden_alerts.sender is None:
            token = self.wol_record.token
            if token and messagebox.askyesno('收获订阅设备 ID',
                                           f'设备 ID\n{public_device_id(token)}\n\n复制设备 ID 并继续输入授权码？',
                                           parent=self.root):
                self.root.clipboard_clear()
                self.root.clipboard_append(public_device_id(token))
            code = simpledialog.askstring('连接收获订阅', '输入运营方提供的一次性授权码。',
                                          parent=self.root, show='*')
            if code is None:
                return
            enrollment['enrollment_code'] = code.strip()
        control = self.garden_control
        stop = threading.Event() if control else self.stop
        hdc, target = self.hdc.get().strip(), self.tcp_address.get().strip()

        def work(active_hdc, active_target):
            try:
                if control and (not active_target or (target and target != active_target)):
                    raise PhoneRejected('当前花园任务的手机与所选手机不一致，请核对连接目标。')
                if stop.is_set():
                    raise InterruptedError('已取消配置收获订阅。')
                setup_harvest_subscription(DATA, active_hdc or hdc, active_target or target, stop, self.log, **enrollment)
                self.log('收获订阅连接已写入手机，请在手机「电脑唤醒 → 通知设置」确认订阅。')
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                self.log(f'连接收获订阅失败：{exc}')
            finally:
                self.events.put(('wol_pairing_done' if control else 'done', None))

        def cancelled():
            self.log('花园任务已停止，请重新连接收获订阅。')
            self.events.put(('wol_pairing_done', None))

        self.start_wol_pairing(control, stop, work, cancelled, label='连接收获订阅')

    def start_wol_pairing(self, control, stop, work, cancelled, *, label='WOL 配对'):
        if self.wol_pairing_stop is not None:
            return False

        def queued(device):
            self.events.put(('wol_operation_started', (stop, label)))
            work(device.hdc, device.device)

        if control is not None and not control.request_wol_pairing(queued, cancelled):
            messagebox.showinfo(label, '请等手机连接成功、花园任务进入运行状态后再操作。')
            return False
        self.wol_pairing_stop = stop
        if control is not None:
            self.wol_operation_status.set(f'{label}已排队，等待当前手机操作结束')
            self.log(f'{label}已排队，将在当前手机操作结束后开始。')
        else:
            self.running = True
            self.stop.clear()
            self.wol_operation_status.set(f'正在{label}…')
            threading.Thread(target=lambda: work(None, None), daemon=True).start()
        self.refresh_wol_actions()
        return True

    def connect_public_subscription_after_pairing(self, hdc, target, stop):
        if self.wol_public is None or self.garden_alerts.sender is not None or stop.is_set():
            return
        try:
            setup_harvest_subscription(DATA, hdc, target, stop, self.log)
        except InterruptedError:
            return
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            self.log(f'已配对，收获订阅待连接：{exc}。可点击「连接手机收获订阅」重试。')
        else:
            self.log('公开版云服务已登记。请在手机「电脑唤醒 → 通知设置」确认订阅收获提醒。')

    def pair_wol(self):
        control = self.garden_control
        if self.wol_pairing_stop is not None:
            return
        if self.running and control is None:
            messagebox.showinfo('WOL 配对', '请等待当前任务结束后配对。')
            return
        stop = threading.Event() if control is not None else self.stop
        hdc = self.hdc.get().strip()
        if control is None and not Path(hdc).is_file():
            messagebox.showerror('WOL 配对', '请选择有效的 hdc.exe。')
            return
        target = self.tcp_address.get().strip()
        updates = queue.Queue()
        next_action = None
        finished = False
        deadline = None
        window = self.dialog_window('配对 WOL 推送', transient=True)
        window.resizable(False, False)
        panel = ttk.Frame(window, padding=18)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='在手机 WOL「工具 → 通知设置」选择「扫码绑定电脑」，扫码后在手机上确认。',
                  wraplength=340).pack(anchor='w')
        code = ttk.Label(panel, anchor='center')
        code.pack(fill='x', pady=12)
        status = ttk.Label(panel, text='等待当前手机操作结束…' if control is not None else '正在连接手机 WOL…',
                           wraplength=340)
        status.pack(anchor='w')
        buttons = ttk.Frame(panel)
        buttons.pack(fill='x', pady=(14, 0))

        def dismiss(action=None):
            nonlocal next_action
            next_action = action
            window.destroy()
            if finished:
                continue_after_close()
            else:
                stop.set()

        def continue_after_close():
            if self.close_when_done:
                if control is None:
                    self.save_accounts(repeat=False)
                    self.root.destroy()
            elif next_action == 'manual':
                self.pair_wol_manually(hdc, target)
            elif next_action == 'retry':
                self.pair_wol()

        manual = ttk.Button(buttons, text='手动输入密钥', command=lambda: dismiss('manual'))
        manual.pack(side='left')
        retry = ttk.Button(buttons, text='重新配对', command=lambda: dismiss('retry'))
        retry.pack(side='left', padx=6)
        close = ttk.Button(buttons, text='取消', command=dismiss)
        close.pack(side='right')
        window.protocol('WM_DELETE_WINDOW', dismiss)
        window.grab_set()

        def work(active_hdc, active_target):
            error = 'WOL 扫码配对失败，请检查 HDC 和手机 WOL。'
            try:
                if stop.is_set():
                    raise InterruptedError('已取消配对。')
                if control is None:
                    self.connect_wol_pairing_target(hdc, target)
                    active_hdc, active_target = hdc, target
                elif not active_target or (target and active_target != target):
                    raise PhoneUnavailable('当前花园任务的手机与所选手机不一致，请核对连接目标。')
                updates.put(('connecting', None))
                pair_phone_with_qr(DATA, active_hdc, active_target, stop,
                                   lambda payload, expires: updates.put(('qr', (qr_image(payload), expires))))
                self.log('WOL 备用推送扫码配对成功。')
                if self.wol_public is not None and self.garden_alerts.sender is None:
                    updates.put(('registering', None))
                    self.connect_public_subscription_after_pairing(active_hdc, active_target, stop)
                error = None
            except InterruptedError:
                error = '已取消配对。'
            except (PhoneRejected, PhoneUnavailable) as exc:
                error = str(exc)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                pass
            finally:
                updates.put(('finished', error))

        def update_dialog():
            nonlocal finished, deadline
            try:
                while True:
                    kind, value = updates.get_nowait()
                    if kind == 'connecting':
                        if window.winfo_exists():
                            status.configure(text='正在连接手机 WOL…')
                    elif kind == 'registering':
                        deadline = None
                        if window.winfo_exists():
                            code.configure(image='')
                            code.image = None
                            status.configure(text='已配对，正在连接收获订阅…')
                    elif kind == 'qr':
                        picture, deadline = value
                        if window.winfo_exists() and not stop.is_set():
                            code.image = ImageTk.PhotoImage(picture, master=window)
                            code.configure(image=code.image)
                    else:
                        finished = True
                        if control is None:
                            self.running = False
                        self.finish_wol_operation()
                        if self.close_when_done or not window.winfo_exists():
                            continue_after_close()
                        elif value is None:
                            dismiss()
                        else:
                            code.configure(image='')
                            code.image = None
                            status.configure(text=value)
                            close.configure(text='关闭')
                        return
            except queue.Empty:
                pass
            if deadline is not None and window.winfo_exists():
                seconds = max(0, math.ceil(deadline - time.monotonic()))
                status.configure(text=f'等待手机扫码并确认。二维码剩余 {seconds} 秒。' if seconds
                                 else '配对二维码已过期。')
                if not seconds:
                    code.configure(image='')
                    code.image = None
            self.after(150, update_dialog)

        if self.start_wol_pairing(control, stop, work,
                                  lambda: updates.put(('finished', '花园任务已停止，请重新发起配对。'))):
            self.after(150, update_dialog)
        else:
            window.destroy()

    def connect_wol_pairing_target(self, hdc, target):
        if target:
            if not re.fullmatch(r'[A-Za-z0-9._-]+:\d{1,5}', target):
                raise PhoneRejected('TCP 地址格式应为主机:端口。')
            HdcClient(hdc, self.stop).run('tconn', target, timeout=4)

    def pair_wol_manually(self, hdc, target):
        control = self.garden_control
        if self.wol_pairing_stop is not None or (self.running and control is None):
            return
        stop = threading.Event() if control is not None else self.stop
        key = simpledialog.askstring('WOL 配对', '请输入手机 WOL「工具 → 通知设置」显示的配对密钥。',
                                     show='*', parent=self.root)
        if key is None:
            return

        def work(active_hdc, active_target):
            try:
                if stop.is_set():
                    raise InterruptedError('已取消配对。')
                if control is None:
                    self.connect_wol_pairing_target(hdc, target)
                    active_hdc, active_target = hdc, target
                elif not active_target or (target and active_target != target):
                    raise PhoneUnavailable('当前花园任务的手机与所选手机不一致，请核对连接目标。')
                pair_phone(DATA, active_hdc, active_target, key.strip(), stop)
                self.log('WOL 备用推送配对成功。')
                self.connect_public_subscription_after_pairing(active_hdc, active_target, stop)
            except InterruptedError:
                self.log('已取消配对。')
            except (PhoneRejected, PhoneUnavailable) as exc:
                self.log(str(exc))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self.log('WOL 备用推送配对失败，请检查 HDC 和手机 WOL。')
            finally:
                self.events.put(('done' if control is None else 'wol_pairing_done', None))

        def cancelled():
            self.log('花园任务已停止，请重新发起 WOL 配对。')
            self.events.put(('wol_pairing_done', None))

        self.start_wol_pairing(control, stop, work, cancelled)

    def forget_wol(self):
        if self.wol_pairing_stop is not None:
            return
        try:
            self.garden_alerts.store.forget()
            self.log('已清除 Windows 上的 WOL 配对。')
        except (OSError, RuntimeError):
            self.log('WOL 配对暂时无法清除，请稍后重试。')
        self.wol_subscription_result = None
        self.refresh_wol_status()

    def pause(self):
        if self.garden_control is not None or self.scheduled_farm_running:
            self.log('种植与好友采集请使用各自的暂停按钮。'); return
        self.stop.set(); self.log('已请求暂停，当前步骤结束后停止。')

    def collect(self):
        initial = self.ids.get('1.0', 'end')
        def work(d):
            d.connect(); history = load_history(DATA / 'results.csv')
            found = [a for a in dict.fromkeys(re.findall(r'(?<!\d)\d{10}(?!\d)', initial)) if not should_skip(history.get(a))]
            historical = set()
            saved_sources = set()
            previous = None
            for page in range(1, 31):
                if self.stop.is_set(): break
                im = d.screenshot('comments_%02d' % page)
                # Ignore the clock and bottom gesture bar only for motion comparison.
                # OCR itself runs on the entire screen, including video and message text.
                box = d.comment_region(im)
                region = im.crop(box)
                if (previous is not None and previous.size == region.size and
                        sum(ImageStat.Stat(ImageChops.difference(previous, region)).mean)/3 < 1.5):
                    self.log('评论区已停止滚动，采集结束。'); break
                previous = region.copy()
                text = d.recognize(im, 'comment_ocr', 'chi_sim+eng', '6')
                for account in re.findall(r'(?<!\d)\d{10}(?!\d)', text):
                    if should_skip(history.get(account)): historical.add(account)
                    else:
                        if account not in found: found.append(account)
                    if account not in saved_sources:
                        source_dir = DATA / 'sources'; source_dir.mkdir(exist_ok=True)
                        shutil.copyfile(DATA / f'comments_{page:02d}.jpg', source_dir / f'{account}.jpg')
                        saved_sources.add(account)
                self.events.put(('ids', found.copy()))
                self.log(f'第 {page} 屏：待处理 {len(found)} 个，跳过历史 {len(historical)} 个，请核对。')
                if self.stop.is_set(): break
                d.swipe(box); time.sleep(1.2)
            self.log(f'采集结束：待处理 {len(found)} 个，跳过历史 {len(historical)} 个；请核对整屏识别结果。')
        self.launch(work, task='comments')

    def start_add(self):
        lines = [x.strip() for x in self.ids.get('1.0', 'end').splitlines() if x.strip()]
        invalid = [x for x in lines if not re.fullmatch(r'\d{10}', x)]
        if invalid or not lines:
            messagebox.showerror('账号列表', '请填写账号，每行必须是一个十位数字。'); return
        accounts = list(dict.fromkeys(lines))
        self.run_accounts(accounts, False)

    def run_accounts(self, accounts, retry_errors):
        def work(d):
            d.connect(); history = load_history(DATA / 'results.csv')
            process_batch(d, accounts, history, retry_errors, self.stop, self.log, DATA / 'results.csv',
                          lambda account, result: self.events.put(('result', (account, result))))
        self.launch(work, task='add')

def self_test(output_path, *, check_desktop=True):
    """Verify packaged components without connecting to or controlling a phone."""
    report = {'success': False, 'root': str(ROOT)}
    try:
        for file in (BUNDLED_HDC, BUNDLED_OCR, ROOT / 'assets' / 'title_reference.png',
                     ROOT / 'assets' / 'clear_icon.png', ROOT / 'assets' / 'search_icon.png',
                     ROOT / 'assets' / 'farm' / 'white_sprout.png', ROOT / 'assets' / 'farm' / 'white_bud.png', ROOT / 'assets' / 'farm' / 'white_mature.png',
                     ROOT / 'assets' / 'farm' / 'seedbar_top.png',
                     *(ROOT / 'assets' / 'farm' / filename for _, filename in PRESETS.values())):
            if not file.is_file():
                raise RuntimeError(f'缺少文件：{file}')
        vision = FarmVision(ROOT / 'assets' / 'farm')
        from farm_grid_model import PlotClassifier
        PlotClassifier(vision.assets)
        report['order_templates'] = sorted(OrderVision(ROOT / 'assets' / 'orders').templates)
        report['ground_edge_template'] = list(vision.ground_edge.shape[:2])
        if vision.ground_edge_mask.shape != vision.ground_edge.shape[:2]:
            raise RuntimeError('地块边界模板与遮罩尺寸不一致')
        from friend_harvest import BOARD_RIMS, FriendHarvester, SIZE
        from types import SimpleNamespace
        friend = FriendHarvester(SimpleNamespace(vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
        report['friend_templates'] = sorted(friend.templates)
        friend.board_offset(np.zeros((SIZE[1], SIZE[0], 3), dtype=np.uint8))
        if [rim.shape for rim in friend.board_rims] != [(b - t, r - l) for l, t, r, b in BOARD_RIMS]:
            raise RuntimeError('好友花圃边缘模板尺寸不匹配。')
        for filename in ('friend-recognition-regions.png', 'friend-recognition-fast.png'):
            with Image.open(ROOT / 'docs' / filename) as comparison:
                comparison.verify()
        d = Device(str(BUNDLED_HDC), str(BUNDLED_OCR))
        report['hdc'] = d.command('-v')
        if getattr(sys, 'frozen', False):
            from zipfile import ZipFile
            with ZipFile(ROOT / HELPER_PATH) as helper:
                if 'module.json' not in helper.namelist() or helper.testzip() is not None:
                    raise RuntimeError('星空采集助手 HAP 不完整。')
            report['phone_capture_helper'] = HELPER_PATH
        env = os.environ.copy()
        env['TESSDATA_PREFIX'] = str(BUNDLED_OCR.parent / 'tessdata')
        result = subprocess.run([str(BUNDLED_OCR), '--list-langs'], capture_output=True,
                                text=True, timeout=30, creationflags=NO_WINDOW, env=env)
        languages = (result.stdout or '').splitlines()
        if result.returncode or not all(lang in languages for lang in ('chi_sim', 'eng')):
            raise RuntimeError('OCR 语言包不可用：' + (result.stdout or '') + (result.stderr or ''))
        report['ocr_languages'] = languages
        example = f'wol-push-pair:v1:{"0" * 32}:{"1" * 32}'
        report['wol_pairing_qr_size'] = list(qr_image(example).size)
        report['desktop_views_skipped'] = not check_desktop
        if check_desktop:
            from desktop_session import DesktopSession, prepare_windows_dpi
            prepare_windows_dpi()
            root = tk.Tk()
            root.withdraw()
            try:
                session = DesktopSession(App(root), DATA)
                if not session.switch('modern', persist=False):
                    raise RuntimeError('新版界面无法启动')
                root.update()
                if not session.switch('classic', persist=False):
                    raise RuntimeError('无法切回旧版界面')
                root.update()
                report['desktop_views'] = ['classic', 'modern']
            finally:
                root.destroy()
        report['success'] = True
    except Exception as exc:
        report['error'] = str(exc)
    Path(output_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report['success']

def scheduled_main():
    audit = AuditLog(DATA / 'logs')
    def log(message):
        try: audit.write(message)
        except OSError: pass
    def save_scheduled_tcp_history(address):
        try:
            remember_tcp_address(DATA / 'tcp_history.json', address)
        except OSError as exc:
            log('TCP 历史保存失败：' + str(exc))
    def make_runner(job):
        alerts.bind(job['hdc'], job.get('expected_device') or job.get('address', ''))
        saved_crop = job.get('crop')
        crop = canonical_crop_name(saved_crop)
        if crop not in CHOICES:
            raise ScheduleError('定时作物不存在，请重新配置。')
        name = str(job.get('name') or crop)
        if crop != saved_crop and name == saved_crop:
            name = crop
        template = template_path(ROOT, DATA, crop)
        if not template.is_file():
            size = job.get('device_seed_size')
            if (not isinstance(size, (tuple, list)) or len(size) != 2 or
                    any(type(value) is not int for value in size) or not 0 < size[0] < size[1]):
                raise ScheduleError('定时作物图标不存在，请重新配置。')
            positions = PagePositions(DATA, job.get('expected_device'), tuple(size), 'farm_seedbar')
            if not seed_template_path(positions, name).is_file():
                raise ScheduleError('定时作物图标不存在，请重新配置。')
        minutes = float(job['minutes']); interval = int(job['interval_ms'])
        if not .1 <= minutes <= 1440 or not 50 <= interval <= 3000:
            raise ScheduleError('定时任务的成熟时间或点击间隔无效。')
        try:
            seedbar_scroll_speed = int(str(job.get('seedbar_scroll_speed', SEEDBAR_SCROLL_SPEED)))
        except ValueError as exc:
            raise ScheduleError('定时任务的作物栏滑动速度无效，请重新设置。') from exc
        minimum, maximum = GARDEN_SWIPE_SPEED_RANGE
        if not minimum <= seedbar_scroll_speed <= maximum:
            raise ScheduleError('定时任务的作物栏滑动速度无效，请重新设置。')
        device = Device(job['hdc'], job['ocr'], job.get('address', ''),
                        on_connected=save_scheduled_tcp_history, log=log)
        actual = device.connect()
        if actual != job.get('expected_device'):
            raise ScheduleError(f'设备不一致：原设备 {job.get("expected_device")}，当前设备 {actual}。')
        alerts.bind(device.hdc, actual, connection_restored=True)
        return FarmRunner(device, ROOT / 'assets' / 'farm', DATA, name,
                          minutes, template, threading.Event(), log, click_interval=interval/1000,
                           auto_open=True, device_batch=bool(job.get('device_batch', False)),
                           grid_model_beta=bool(job.get('grid_model_beta', False)),
                           local_seedbar_model=job.get('local_seedbar_model') is True,
                           slow_mode=bool(job.get('slow_mode', False)),
                           seedbar_scroll_speed=seedbar_scroll_speed,
                           overlay_when_star_closed=bool(job.get('overlay_when_star_closed', False)))
    @contextmanager
    def awake_context(runner, job):
        awake = ScreenAwake(log)
        try:
            interval = int(job.get('wake_interval_seconds', 10))
            if not 1 <= interval <= 3600: raise ValueError()
        except (TypeError, ValueError):
            raise ScheduleError('定时任务的屏幕常亮间隔无效。')
        awake.configure(bool(job.get('keep_screen_on', False)), interval)
        device = runner.device
        target = device.device
        awake.start(lambda: wake_selected_device(device, target))
        try:
            yield
        finally:
            awake.stop()
    alerts = WolGardenAlerts(DATA, log)
    try:
        result = execute_scheduled(DATA, ROOT, make_runner, log, awake_context, alerts=alerts)
        if not alerts.flush():
            log('WOL 通知处理超出定时任务等待时间。')
        return result
    finally:
        alerts.close()
        audit.close()

def reminder_test_prefix(kind):
    return '【锁屏暂停推送测试】' if kind == LOCK_PAUSE_REMINDER else '【外出推送测试】'


def harvest_reminder_main(*, test=False, kind=HARVEST_REMINDER):
    audit = AuditLog(DATA / 'logs')
    def log(message):
        try: audit.write((reminder_test_prefix(kind) if test else '') + message)
        except OSError: pass
    try:
        return execute_harvest_reminder(DATA, log, test=test, kind=kind)
    finally:
        audit.close()

if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] in ('--self-test', '--self-test-components'):
        sys.exit(0 if self_test(sys.argv[2], check_desktop=sys.argv[1] == '--self-test') else 1)
    if len(sys.argv) == 2 and sys.argv[1] == '--scheduled-run':
        sys.exit(0 if scheduled_main() else 1)
    if len(sys.argv) == 2 and sys.argv[1] in ('--harvest-reminder', '--harvest-reminder-test'):
        sys.exit(0 if harvest_reminder_main(test=sys.argv[1] == '--harvest-reminder-test') else 1)
    if len(sys.argv) == 2 and sys.argv[1] == '--lock-pause-push-test':
        sys.exit(0 if harvest_reminder_main(test=True, kind=LOCK_PAUSE_REMINDER) else 1)
    from desktop_session import DesktopSession, desktop_crash_log, prepare_windows_dpi
    with desktop_crash_log(DATA):
        prepare_windows_dpi()
        root = tk.Tk()
        root.withdraw()
        session = DesktopSession(App(root), DATA)
        session.start()
        root.mainloop()
