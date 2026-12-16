import csv
import io
import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageStat, ImageTk
from farm import (FRIEND_REFRESH_SPEED, GARDEN_SWIPE_SPEED_RANGE, SEEDBAR_SCROLL_SPEED,
                  FarmDeviceLocked, FarmRunner, FarmStopped, FarmVision, GardenPositionUnavailable, STAR_BUNDLE, VIRTUAL,
                  next_check_seconds, runner_next_check_seconds, run_scheduled_cycle)
from diagnostics import AuditLog
from friend_search import FriendSearch
from high_friend_list import HighFriendList
from page_positions import REFERENCE_SIZE, PagePositions, legacy_farm_calibration_records, map_point
from local_model_install import install as install_local_model, installed as local_model_installed
from seedbar_calibration import save_device_seed, seed_template_path
from crops import (PRESETS, CHOICES, CUSTOM, ALL_FRIEND_CROPS, canonical_crop_name, friend_crop_choices,
                   friend_crop_sample_path, named_friend_crop, farm_catalog, template_path, save_template)
from scheduling import (HARVEST_REMINDER, LOCK_PAUSE_REMINDER, REMINDER_START_WINDOW, FarmRunLock, ScheduleError,
                        arm_job, cancel_job, mark_job_cancelled, read_job, unregister_job)
from scheduled_run import execute_scheduled
from harvest_reminder import (arm_harvest_reminder, arm_lock_pause_test, execute_harvest_reminder,
                              reminder_test_data, reminder_test_pending, next_harvest_at, remember_maturity_identity,
                              active_automatic_reminder, arm_automatic_reminder, cancel_automatic_reminder,
                              HarvestMaturityUnconfirmed)
from version import __version__
from garden_control import (high_start_seconds, high_wait_text, GardenControl, GardenCoordinator, WirelessGardenRecovery,
                            FRIEND_REFRESH_INTERVAL_SECONDS, RECOVERY_BACKOFF, RECOVERY_INTERVAL,
                            ManualPhoneRequest, run_scheduled_with_recovery, finish_scheduled_star)
from garden_capture import GardenCapture, HELPER_PATH
from garden_alerts import HDC_SERVER_HELP, HdcServerUnavailable, failure_help, is_connection_failure
from garden_orders import GardenOrders, ORDER_CLICK_INTERVAL_MS, ORDER_SCROLL_SPEED, ORDER_SCROLL_SPEED_RANGE, OrderVision
from screen_awake import ScreenAwake
from extreme_farm import (ExtremeFarmEngine, ExtremeUnavailable, ExtremeConfigurationError,
                          bind_profile, assert_no_extreme_pending)
from douyin_monitor import (DOUYIN, DouyinMonitor, HdcClient, WolTcp, WolResponseError,
                            require_placement_capabilities, validate_placement,
                            placement_matches, placement_label, wol_process_state)
from wol_control import WolControlLock
from wol_notifications import (NOTIFICATION_FORWARD_PORT, PhoneRejected, PhoneUnavailable, WolGardenAlerts,
                               ensure_wol_forward, pair_phone, setup_harvest_subscription, sync_pairing_target)
from wol_qr_pairing import pair_phone_with_qr, qr_image
from notification_preferences import (DOWNLOAD_HELP, DOWNLOAD_URL, read_notification_preferences,
                                      save_notification_preferences)
from device_preflight import PreflightFailure, check_device_preflight
from friend_icons import EXTRA, IconLibrary, reference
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


@dataclass(frozen=True)
class DouyinList:
    kind: str
    box: tuple
    chrome: bytes = b''

    def continues(self, previous, size):
        if self.kind != previous.kind:
            return False
        w, h = size
        return (all(abs(a-b) <= tolerance for a, b, tolerance in
                    zip(self.box, previous.box, (w*.05, h*.06, w*.05, h*.06)))
                and (not previous.chrome or
                     (len(self.chrome) == len(previous.chrome) and
                      sum(abs(a-b) for a, b in zip(self.chrome, previous.chrome)) <= 8 * len(self.chrome))))

def load_history(path):
    history = {}
    if not path.exists():
        return history
    with path.open('r', encoding='utf-8-sig', newline='') as file:
        for row in csv.reader(file):
            if len(row) >= 3 and re.fullmatch(r'\d{10}', row[1]):
                history[row[1]] = row[2]
    return history


def valid_tcp_address(address):
    return (isinstance(address, str) and re.fullmatch(r'[A-Za-z0-9._-]+:\d{1,5}', address)
            and 0 < int(address.rsplit(':', 1)[1]) <= 65535)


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
        if valid_tcp_address(address) and address not in unique:
            unique.append(address)
        if len(unique) == 10:
            break
    return unique


def write_tcp_history(path, history):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)
    return history


def remember_tcp_address(path, address):
    history = load_tcp_history(path)
    if not valid_tcp_address(address):
        return history
    return write_tcp_history(path, ([address] + [item for item in history if item != address])[:10])


def forget_tcp_address(path, address):
    history = load_tcp_history(path)
    if address not in history:
        return history
    return write_tcp_history(path, [item for item in history if item != address])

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


class ManualPhoneWindow:
    def __init__(self, stop, deadline):
        self.stop, self.deadline = stop, deadline

    def is_set(self):
        return self.stop.is_set() or time.monotonic() >= self.deadline

    def timeout(self, maximum):
        remaining = self.deadline - time.monotonic()
        if self.stop.is_set() or remaining <= 0:
            raise FarmStopped('本次手机操作时间已结束，自动调度将继续。')
        return min(maximum, remaining)

    def wait(self, seconds):
        remaining = max(0, self.deadline - time.monotonic())
        return self.stop.wait(min(seconds, remaining)) or self.is_set()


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
        self.verified_fingerprint = None
        self._outfit_identity = None
        self._farm_outfit_key = None
        self._friend_search = None
        self.manual_window = None

    def reload_page_positions(self):
        changed = set()
        for page, positions in self._page_positions.items():
            previous = positions.values
            positions.reload()
            if positions.values != previous:
                changed.add('farm' if page == 'farm_outfits' else page)
        if 'star_search' in changed:
            self._friend_search = None
        return changed

    def command(self, *args, timeout=25, check_output=True, executable=None):
        if self.manual_window is not None:
            timeout = self.manual_window.timeout(timeout)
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

    def connect(self, *, verify_screenshot=True):
        self.device = None
        self.screen_size = None
        self._page_positions.clear()
        self.verified_fingerprint = None
        self._outfit_identity = None
        self._friend_search = None
        if self.log is not None:
            mode = f'TCP {self.address}' if self.address else '自动发现（USB / 已连接的 TCP）'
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
        if verify_screenshot:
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

    def farm_view_identity(self):
        """Verified phone and viewport; the transport address is not an identity."""
        target, size = self.device, self.screen_size
        if not target or not size:
            return None
        fingerprint = self.verified_fingerprint
        if not fingerprint:
            if self._outfit_identity is None or self._outfit_identity[0] != target:
                try:
                    fingerprint = self.device_fingerprint(timeout=2)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    fingerprint = None
                if (self.device, self.screen_size) != (target, size):
                    return None
                self._outfit_identity = (target, fingerprint)
            else:
                fingerprint = self._outfit_identity[1]
        if not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-f]{64}', fingerprint):
            return None
        return fingerprint, size

    def farm_outfit_positions(self):
        """Only the confirmed outfit profiles follow the verified phone."""
        identity = self.farm_view_identity()
        if identity is None:
            return None
        fingerprint, size = identity
        positions = self._page_positions.get('farm_outfits')
        if positions is None or self._farm_outfit_key != identity:
            positions = PagePositions(DATA, f'udid:{fingerprint}', size, 'farm_outfits')
            self._page_positions['farm_outfits'] = positions
            self._farm_outfit_key = identity
        return positions

    def legacy_farm_calibrations(self):
        if self.farm_outfit_positions() is None:
            return []
        fingerprint, size = self._farm_outfit_key
        return legacy_farm_calibration_records(DATA, fingerprint, size)

    def phone_point(self, point):
        return map_point(point, PHONE_SIZE, self.screen_size or PHONE_SIZE)

    def click(self, x, y):
        self.garden_input(((x, y),), 'shell', 'uitest', 'uiInput', 'click', str(x), str(y))

    def garden_input(self, points, *args, **kwargs):
        if self.garden_capture is None:
            return self.command(*args, **kwargs)
        with self.garden_capture.input_guard(points):
            return self.command(*args, **kwargs)

    def device_fingerprint(self, timeout=4):
        try:
            output = self.command('shell', 'bm', 'get', '--udid', timeout=timeout)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            # Failed shell output can contain identifiers too.
            detail = re.sub(r'(?i)[0-9a-f]{64}', '<UDID>', str(exc))
            raise ConnectionError(f'读取 UDID 失败：{detail}') from None
        matched = re.fullmatch(r'(?:udid of \w+ device is\s*:\s*)?([a-f0-9]{64})', output, re.I)
        if not matched or len(set(matched[1].lower())) == 1:
            raise ConnectionError('bm get --udid 未返回有效标识，请检查手机调试授权。')
        return hashlib.sha256(matched[1].lower().encode('ascii')).hexdigest()

    def connected_tcp_targets(self, timeout):
        server = Device(self.hdc, self.ocr)
        output = server.command('list', 'targets', '-v', timeout=timeout)
        return {parts[0] for line in output.splitlines() if len(parts := line.split()) >= 3 and
                parts[1:3] == ['TCP', 'Connected'] and valid_tcp_address(parts[0])}

    def probe_wireless_target(self, address, connected, fingerprint, deadline, cancelled, log):
        def command_timeout(limit):
            if cancelled():
                raise InterruptedError('用户暂停或关闭了自动恢复')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('候选验证达到时限')
            return min(remaining, limit)

        probe = Device(self.hdc, self.ocr, address)
        opened = accepted = False
        try:
            if not connected:
                result = probe.command('tconn', address, timeout=command_timeout(5.5))
                opened = 'connect ok' in result.lower()
                log('tconn 返回连接成功' if opened else '已发送 tconn，继续核验目标')
            else:
                log('HDC 列表已连接，直接核验目标')
            probe.device = address
            actual = probe.device_fingerprint(timeout=command_timeout(3))
            same = actual == fingerprint
            log(f'候选 UDID 指纹 {actual[:16]}｜原手机 {fingerprint[:16]}｜{"匹配" if same else "不匹配"}')
            if not same:
                raise ConnectionError('UDID 不匹配，跳过此地址')
            log('开始验证当前截图')
            probe.screenshot('connection', raw=True, timeout_for=command_timeout)
            command_timeout(1)
            probe.verified_fingerprint = actual
            accepted = True
            return probe
        finally:
            if opened and not accepted:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    try:
                        Device(self.hdc, self.ocr).command('tconn', address, '-remove', timeout=min(remaining, 1))
                    except (RuntimeError, OSError, subprocess.TimeoutExpired):
                        log('本轮新建的 HDC 连接清理未确认')

    def adopt_wireless_target(self, probe):
        self.screen_size = probe.screen_size
        self.last_screenshot_timing = None
        self._page_positions.clear()
        self.verified_fingerprint = getattr(probe, 'verified_fingerprint', None)
        self._outfit_identity = None
        self._friend_search = None
        self.address = self.device = probe.device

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

    def foreground_window_layout(self):
        """Fetch a fresh tree in one HDC request on a verified phone, or use the old protocol."""
        fingerprint = self.verified_fingerprint
        if not self.device or not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', fingerprint):
            return self.window_layout()
        scope = (self.hdc, self.device, fingerprint)
        if getattr(self, '_legacy_foreground_layout_scope', None) == scope:
            return self.window_layout()
        token = os.urandom(12).hex()
        path = f'/data/local/tmp/sfa_focus_{token}.json'
        begin, end = f'SFA_FOCUS_{token}_BEGIN', f'SFA_FOCUS_{token}_END'
        command = (f"uitest dumpLayout -p {path} && printf '\\n{begin}\\n' && "
                   f"cat {path} && printf '\\n{end}\\n'; result=$?; rm -f {path}; exit $result")
        try:
            output = self.command('shell',command,timeout=8,check_output=False)
            lines = output.splitlines()
            if lines.count(begin) != 1 or lines.count(end) != 1:
                if re.search(r'\bConnect server failed\b', output, re.I):
                    raise HdcServerUnavailable(output)
                raise ValueError('missing fresh foreground markers')
            first, last = lines.index(begin), lines.index(end)
            saved = [line for line in lines[:first]
                     if re.fullmatch(r'DumpLayout saved to:\s*'+re.escape(path),line.strip())]
            if first >= last or len(saved) != 1 or (self.hdc, self.device, self.verified_fingerprint) != scope:
                raise ValueError('uncertain foreground response')
            data = json.loads('\n'.join(lines[first+1:last]))
            if not isinstance(data,dict):
                raise ValueError('invalid foreground tree')
            return data
        except HdcServerUnavailable:
            raise
        except (OSError, RuntimeError, ValueError):
            # Never reuse a prior tree. Older HDC shells can reject this form.
            if (self.hdc, self.device, self.verified_fingerprint) != scope:
                raise RuntimeError('读取前台时手机连接已变化。') from None
            self._legacy_foreground_layout_scope = scope
            data = self.window_layout()
            if (self.hdc, self.device, self.verified_fingerprint) != scope:
                raise RuntimeError('读取前台时手机连接已变化。')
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
        data = self.foreground_window_layout()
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
                try:
                    ping = tcp.request('ping')
                except (ConnectionError, TimeoutError) as exc:
                    state = (wol_process_state(hdc, target, timeout=2)
                             if self.device == target else 'unknown')
                    detail = {
                        'absent': '未检测到手机端 WOL 主进程，请在手机手动打开「电脑唤醒」后再试',
                        'frozen': '系统已冻结手机端 WOL，请在手机打开「电脑唤醒」恢复运行后再试',
                        'visible': '手机端 WOL 进程可见，但没有回应 ping，请在手机打开「电脑唤醒」检查',
                        'unknown': '已核对回环转发，无法确认手机端 WOL 进程状态，请检查手机端应用',
                    }[state]
                    raise type(exc)(f'{exc}；{detail}。未发送悬浮窗控制。') from exc
                require_placement_capabilities(ping)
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
        return self.douyin_list(image, force=force).box

    def douyin_list(self, image, *, force=False, previous=None):
        positions = self.page_positions('douyin_comments')
        width, height = image.size
        nodes = list(self.foreground_nodes(DOUYIN))
        if not nodes:
            raise RuntimeError('未确认抖音在前台，请打开评论或消息列表后重试。')
        candidates = set()
        for attrs in nodes:
            if (str(attrs.get('scrollable', '')).lower() != 'true' or
                    str(attrs.get('visible', 'true')).lower() == 'false' or
                    str(attrs.get('enabled', 'true')).lower() == 'false'):
                continue
            box = self.node_box(attrs)
            if box is None:
                continue
            left, top, right, bottom = box
            if (0 <= left < right <= width and 0 <= top < bottom <= height and
                    right - left >= width*.55 and height*.22 <= bottom - top <= height*.90
                    and bottom >= height*.68):
                candidates.add(box)
        top = round(height*.035)
        tsv = self.recognize(image.crop((0, top, width, round(height*.75))),
                             'comment_header', 'chi_sim+eng', '11', tsv=True)
        rows = self.douyin_ocr_rows(tsv, y_offset=top)
        if any(re.fullmatch(r'(?:全部回复|回复详情|共\d+条回复)', label)
               and abs((box[0]+box[2])/2-width/2) <= width*.12 for label, box in rows):
            raise RuntimeError('检测到回复面板，请回到原评论列表后重试；未继续滑动。')
        headers = [(kind, box) for caption, box in rows
                   if (len(candidates) <= 1 or caption != '评论')
                   and (kind := self.douyin_header_kind(caption, box, width, height))]
        view = None
        if len(headers) == 1:
            kind, header = headers[0]
            bottom = round(height * (.88 if kind == 'messages' else .94))
            box = self.comment_box_below_header(candidates, header, width, height, limit=bottom)
            if not candidates:
                box = (0, header[3], width, bottom)
            if box:
                view = DouyinList(kind, box)
        elif not headers:
            view = self.douyin_detail_list(image, rows, candidates, previous)
        if view is None:
            raise RuntimeError('未能确认抖音的评论或消息列表。请关闭回复、键盘或其他面板后重试；未继续滑动。')
        if previous is not None and not view.continues(previous, image.size):
            raise RuntimeError('抖音列表已切换或位置变化过大，已停在当前屏，未继续滑动。')
        # Stored geometry is for preview only; it never authorizes the next swipe.
        positions.save(replace=force, scroll=view.box)
        return view

    def douyin_detail_list(self, image, rows, candidates, previous):
        width, height = image.size
        nav_left, nav_top = round(width*.64), round(height*.048)
        nav = image.crop((nav_left, nav_top, round(width*.90), round(height*.10)))
        nav_rows = self.douyin_ocr_rows(self.recognize(
            nav, 'comment_nav', 'chi_sim+eng', '11', tsv=True), nav_left, nav_top)
        follow = [box for label, box in nav_rows
                  if re.fullmatch(r'(?:已|互相|加)?关注', label.strip('|｜,，。·'))]
        if len(follow) != 1:
            return None
        # Check the fixed composer, not an occurrence of the same words in a comment.
        footer_top = round(height*.89)
        composer = image.crop((0, footer_top, round(width*.40), round(height*.94)))
        footer_rows = self.douyin_ocr_rows(self.recognize(
            composer, 'comment_composer', 'chi_sim+eng', '11', tsv=True), y_offset=footer_top)
        prompts = [box for label, box in footer_rows
                   if re.fullmatch(r'[\d@]*(?:说点什么|说点儿什么|写评论|写下你的评论)[.…。，!！]*', label)]
        if len(prompts) != 1:
            return None
        nav_bottom = follow[0][3]
        top = nav_bottom + round(height*.034)
        bottom = prompts[0][1] - round(height*.017)
        # An embedded comment list spans from below the author toolbar to above
        # the persistent composer. Smaller reply lists do not cover both edges.
        matches = {(l, max(t, top), r, min(b, bottom)) for l, t, r, b in candidates
                   if top-height*.060 <= t <= top+height*.050 and b >= bottom-height*.035
                   and l <= width*.12 and r >= width*.88}
        if candidates and not matches:
            return None
        box = self.douyin_shared_box(matches, width, height) if matches else (0, top, width, bottom)
        if box is None:
            return None
        signature = image.crop((round(width*.07), nav_top, round(width*.63), nav_bottom))
        chrome = signature.convert('L').resize((32, 8), Image.Resampling.BILINEAR).tobytes()
        view = DouyinList('detail', box, chrome)
        replies = any(re.fullmatch(r'(?:回复|\d+(?:秒钟?|分钟?|小时|天|周|月|年)前[·•]?回复)', label)
                      and .16*width <= bounds[0] <= .68*width
                      and box[1] <= bounds[1] < box[3] and bounds[3]-bounds[1] <= height*.025
                      for label, bounds in rows)
        if replies or (matches and previous is not None and view.continues(previous, image.size)):
            return view
        return None

    @staticmethod
    def douyin_ocr_rows(tsv, x_offset=0, y_offset=0):
        lines = {}
        for row in tsv.splitlines():
            fields = row.split('\t', 11)
            if (len(fields) != 12 or fields[0] != '5' or not fields[11].strip()
                    or not all(part.isdecimal() for part in fields[6:10])):
                continue
            x, y, w, h = map(int, fields[6:10])
            lines.setdefault(tuple(fields[1:5]), []).append(
                (x_offset+x, y_offset+y, x_offset+x+w, y_offset+y+h, fields[11]))
        rows = []
        for words in lines.values():
            words.sort(key=lambda word: word[0])
            caption = re.sub(r'\s+', '', ''.join(word[4] for word in words))
            left = words[0][0]
            right = max(word[2] for word in words)
            y = min(word[1] for word in words)
            bottom = max(word[3] for word in words)
            rows.append((caption, (left, y, right, bottom)))
        return rows

    @staticmethod
    def douyin_header_kind(caption, box, width, height):
        left, y, right, bottom = box
        if not (0 < right-left <= width*.42 and 0 < bottom-y <= height*.04):
            return None
        centered = abs((left+right)/2-width/2) <= width*.12
        if centered and re.fullmatch(r'(?:(?:[0-9]+(?:[.,][0-9]+)?[万亿]?)条)?评论', caption):
            return 'sheet'
        if y <= height*.13 and (centered or left <= width*.12) and re.fullmatch(
                r'(?:消息|私信)(?:[（(]\d+[）)])?', caption):
            return 'messages'
        return None

    @staticmethod
    def comment_box_below_header(candidates, header, width, height, *, limit=None):
        title_bottom = header[3]
        # Allow a small margin for lists whose outer bounds include the title.
        matches = [(left, max(top, title_bottom), right, min(bottom, limit or round(height * .94)))
                   for left, top, right, bottom in candidates
                   if header[1] - height * .04 <= top <= title_bottom + height * .12
                   and left <= header[0] and right >= header[2]]
        return Device.douyin_shared_box(matches, width, height)

    @staticmethod
    def douyin_shared_box(matches, width, height):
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

    def screenshot(self, label, *, raw=False, timeout_for=None):
        self.last_screenshot_timing = None
        started = time.perf_counter()
        if not raw and self.garden_capture is not None:
            image = self.garden_capture.screenshot()
            self.last_screenshot_timing = f'防烧屏取图链路 {(time.perf_counter() - started) * 1000:.0f} 毫秒'
            return image
        remote = '/data/local/tmp/star_friend_assistant.jpeg'
        local = DATA / (label + '.jpg')
        def fetch(destination):
            capture_limit = {'timeout': timeout_for(3)} if timeout_for else {}
            self.command('shell', 'snapshot_display', '-f', remote, **capture_limit)
            captured = time.perf_counter()
            receive_limit = {'timeout': timeout_for(3)} if timeout_for else {}
            self.command('file', 'recv', remote, str(destination), **receive_limit)
            transferred = time.perf_counter()
            with Image.open(destination) as im:
                self.set_screen_size(im.size)
                return im.convert('RGB'), captured, transferred

        if timeout_for is None:
            image, captured, transferred = fetch(local)
        else:
            with tempfile.TemporaryDirectory(dir=DATA) as temporary:
                image, captured, transferred = fetch(Path(temporary) / local.name)
        self.last_screenshot_timing = (f'手机截图 {(captured-started)*1000:.0f}、传回 {(transferred-captured)*1000:.0f}、'
                                       f'解码 {(time.perf_counter()-transferred)*1000:.0f} 毫秒')
        return image

    def recognize(self, im, name, language='eng', psm='6', whitelist=None, *, tsv=False, timeout=30):
        path = DATA / (name + '.png')
        im.save(path)
        args = [self.ocr, str(path), 'stdout', '-l', language, '--psm', psm]
        if whitelist:
            args += ['-c', 'tessedit_char_whitelist=' + whitelist]
        if tsv:
            args.extend(('-c', 'tessedit_create_tsv=1'))
        environment = os.environ.copy()
        tessdata = Path(self.ocr).resolve().parent / 'tessdata'
        if tessdata.is_dir():
            environment['TESSDATA_PREFIX'] = str(tessdata)
        if self.manual_window is not None:
            timeout = self.manual_window.timeout(timeout)
        p = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, creationflags=NO_WINDOW, env=environment)
        if p.returncode:
            raise RuntimeError('OCR 失败：' + (p.stderr or p.stdout or '没有错误详情'))
        return p.stdout or ''

    def recognize_private(self, image, *, language='eng', psm=7, whitelist=None, tsv=False):
        """Run OCR without publishing the input or OCR error text to diagnostics."""
        args = [self.ocr, 'stdin', 'stdout', '-l', language, '--psm', str(psm)]
        if whitelist:
            args.extend(('-c', 'tessedit_char_whitelist=' + whitelist))
        if tsv:
            args.extend(('-c', 'tessedit_create_tsv=1'))
        env = os.environ.copy()
        tessdata = Path(self.ocr).resolve().parent / 'tessdata'
        if tessdata.is_dir():
            env['TESSDATA_PREFIX'] = str(tessdata)
        data = io.BytesIO()
        image.save(data, format='PNG')
        timeout = self.manual_window.timeout(15) if self.manual_window is not None else 15
        result = subprocess.run(args, input=data.getvalue(), capture_output=True, env=env,
                                timeout=timeout, creationflags=NO_WINDOW)
        if result.returncode:
            raise RuntimeError('资料页 OCR 失败，未保存图像。')
        return result.stdout.decode('utf-8', errors='replace')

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

def local_model_logging_preference(directory):
    """A scheduled job must not retain an old opt-in to saving screenshots."""
    try:
        saved = json.loads((Path(directory) / 'farm_settings.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        saved = None
    return {'local_model_diagnostics': isinstance(saved, dict) and saved.get('local_model_diagnostics') is True}


class App:
    WOL_ACTIONS = {
        'pair_wol': ('配对 WOL 推送', '首次使用或更换手机时扫码配对。请解锁手机并打开 WOL 的扫码绑定页面。普通循环运行中，此操作会排队。'),
        'connect_harvest_subscription': ('连接手机收获订阅', '配对后可用此按钮重试云登记或更新手机订阅连接。写入后，在手机 WOL 通知设置开启订阅。普通循环中，此操作会排队。'),
        'forget_wol': ('清除配对', '移除电脑保存的配对，备用推送和依赖此配对的外出提醒会受影响。配对或写入订阅完成后才能清除。'),
    }
    FARM_TIMING = {
        'crop': '选择后保存，下次启动种植时使用新作物。',
        'custom_name': '选择「自定义作物」，填写名称和成熟时间，点击「保存新品种」，再采集播种图标。',
        'high_start_time': '仅用于等待时采集高阶好友。按北京时间每天生效，关闭后直接在空档运行。下次启动种植生效。',
        'minutes': '回车或离开输入框保存。同种作物在下一轮检查时读取新值，当前倒计时继续。',
        'click_interval_ms': '回车或离开输入框保存，后续单点或下一组批量点击生效。',
        'orders_enabled': '普通循环中自动检查并提交订单。关闭后不再派发新批次，仍可手动清点。',
        'order_interval_ms': '可设 50～3000 毫秒，默认 600。回车或离开输入框保存，下一组订单连点生效。',
        'friend_interval_ms': '回车或离开输入框保存，后续好友点击生效。',
        'friend_refresh_interval_seconds': '回车、离开输入框或切换单位时保存。本轮结束时用新值计时。',
        'friend_crop': '下轮好友采集生效。指定作物需先录入成熟样本，并假设整园是同一品种。命中一株后按剪刀数量和游戏剩余额度采集。',
        'friend_crop_probe': '下轮好友采集生效。优先识别已校准地块的样本；不匹配或不可读时仍检查其他地块。',
        'friend_fast_mode': '下轮好友采集生效。全部作物优先在确认过的种植区寻找剪刀；指定品种仍在全园数剪刀。',
        'device_batch': '勾选后保存，下一组点击生效。',
        'auto_recover': '勾选后保存，后续异常处理生效。关闭时也会停止待执行的异常重试。',
        'grid_model_beta': '勾选后保存，下次检测地块生效。',
        'local_seedbar_model': '普通循环下次定位时生效。首次请下载本地模型。',
        'local_model_diagnostics': '保存后仅记录后续实际调用的本地模型，文件只留在本机。',
        'slow_mode': '勾选后保存，下次等待界面稳定时生效。',
        'friend_harvest': '下次启动种植时使用。运行中可单独启停好友采集，种植倒计时继续。',
        'friend_harvest_high': '下次启动种植时使用，按高阶名单搜索；与普通等待采集互斥。',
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
        'extreme': ('开始极限种植', '停止极限种植', '正在停止极限种植…', 'start_extreme_farm', 'pause'),
        'friends': ('开始好友采集', '暂停好友采集', '正在暂停好友采集…', 'start_friend_loop', 'pause_friends'),
        'high_friends': ('开始搜索高阶好友并采集', '暂停搜索高阶好友采集', '正在暂停高阶好友采集…', 'start_high_friend_loop', 'pause_friends'),
        'monitor': ('开始监听', '停止监听', '正在停止监听…', 'start_monitor', 'stop_monitor'),
        'away': ('开启外出收获提醒', '结束外出模式', '', 'start_harvest_reminder', 'end_harvest_reminder'),
    }

    def __init__(self, root):
        self.root = root
        self.preview_device = None
        self._manual_profile_connection = None
        self.crop_preview_labels = []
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
        self.notification_options = {
            key: tk.BooleanVar(value=value) for key, value in read_notification_preferences(DATA).items()}
        self._classic_scroll = {}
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
        locate = ttk.Menubutton(tcp, text='重新识别页面位置')
        pages = tk.Menu(locate, tearoff=False)
        pages.add_command(label='识别范围图文说明…', command=self.show_page_redetect_guide)
        pages.add_command(label='查看已保存位置与框选…', command=self.show_saved_previews)
        pages.add_command(label='识别与定位管理（图标模板管理）…', command=self.show_friend_icons)
        pages.add_separator()
        for page in self.PAGE_REDETECT_GUIDE:
            pages.add_command(label=page, command=lambda name=page: self.redetect_page(name))
        locate.configure(menu=pages)
        locate.pack(side='right', padx=4)
        buttons = ttk.Frame(top); buttons.pack(fill='x', pady=8)
        ttk.Button(tcp, text='查看已保存样本与框选', command=self.show_saved_previews).pack(side='right', padx=4)
        ttk.Button(buttons, text='检查连接', command=self.check).pack(side='left', padx=(0, 8))
        ttk.Button(buttons, text='新设备体检', command=self.device_preflight).pack(side='left', padx=(0, 8))
        ttk.Button(buttons, text='立即重连', command=self.reconnect_garden).pack(side='left', padx=(0, 8))
        ttk.Button(buttons, text='删除 TCP 历史', command=self.delete_tcp_history).pack(side='left', padx=(0, 8))
        extra_buttons = ttk.Frame(top); extra_buttons.pack(fill='x')
        self.make_task_button(extra_buttons, 'comments').pack(side='left', padx=(0, 8))
        self.make_task_button(extra_buttons, 'add').pack(side='left', padx=(0, 8))
        connection_status = ttk.Frame(top)
        connection_status.pack(fill='x')
        ttk.Label(connection_status, textvariable=self.status, wraplength=700).pack(side='left')
        self.ui_switch_button = ttk.Button(connection_status, text='体验新版界面')
        self.hdc_recovery_button = ttk.Button(connection_status, text='重启 HDC 后恢复',
                                              command=self.recover_hdc)
        self.tabs = ttk.Notebook(top); self.tabs.pack(fill='both', expand=True, pady=(8, 3))
        root.bind('<MouseWheel>', self.scroll_classic_tab, add='+')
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
        farm = self.classic_scroll_tab('自动种植', padding=10)
        self.build_extreme_tab()
        ttk.Label(farm, text='点击间隔、批量点击、自动恢复实时生效；成熟时间下轮检查生效。作物与启动模式在下次启动任务时生效。', wraplength=850).pack(anchor='w')
        crop_row = ttk.Frame(farm); crop_row.pack(fill='x', pady=8)
        ttk.Label(crop_row, text='循环作物：').pack(side='left')
        self.farm_crop = tk.StringVar(value='请选择作物')
        self.farm_catalog = {}
        self.farm_crop_box = crop_box = ttk.Combobox(crop_row, textvariable=self.farm_crop, state='readonly', width=20,
                                values=CHOICES)
        crop_box.pack(side='left'); crop_box.bind('<<ComboboxSelected>>', self.farm_crop_changed)
        ttk.Label(crop_row, text='成熟时间（分钟）：').pack(side='left', padx=(14, 0))
        self.farm_minutes = tk.StringVar(value='')
        minutes_entry = ttk.Entry(crop_row, textvariable=self.farm_minutes, width=8)
        minutes_entry.pack(side='left')
        self.add_crop_preview(crop_row, 'farm')
        custom_row = ttk.Frame(farm); custom_row.pack(fill='x', pady=4)
        ttk.Label(custom_row, text='自定义名称：').pack(side='left')
        self.farm_custom_name = tk.StringVar(value='')
        self.farm_name_entry = name_entry = ttk.Entry(custom_row, textvariable=self.farm_custom_name, width=18)
        name_entry.pack(side='left')
        self.farm_add_label = tk.StringVar(value='新增品种')
        ttk.Button(custom_row, textvariable=self.farm_add_label, command=self.add_farm_crop).pack(side='left')
        ttk.Button(custom_row, text='从手机作物栏采集图标', command=self.capture_farm_crop).pack(side='left', padx=8)
        ttk.Label(farm, text='新增品种时填写名称和成熟时间，保存后在手机打开作物栏，滑动到对应图标可见，再采集图标。', wraplength=850).pack(anchor='w', pady=5)
        self.farm_icon_status = tk.StringVar(value='自定义作物图标：已保存' if (DATA / 'farm_custom_seed.png').exists() else '自定义作物图标：未设置')
        ttk.Label(farm, textvariable=self.farm_icon_status).pack(anchor='w')
        speed_row = ttk.Frame(farm); speed_row.pack(fill='x', pady=4)
        ttk.Label(speed_row, text='点击间隔（毫秒）：').pack(side='left')
        self.orders_enabled = tk.BooleanVar(value=True)
        self.saved_order_interval = ORDER_CLICK_INTERVAL_MS
        self.order_interval_ms = tk.StringVar(value=str(self.saved_order_interval))
        self.farm_interval_ms = tk.StringVar(value='600')
        speed_entry = ttk.Entry(speed_row, textvariable=self.farm_interval_ms, width=8)
        speed_entry.pack(side='left')
        ttk.Label(speed_row, text='可设 50～3000；低于 200 毫秒请先观察手机是否漏点。').pack(side='left', padx=8)
        self.farm_device_batch = tk.BooleanVar(value=True)
        self.farm_auto_open = tk.BooleanVar(value=True)
        self.farm_grid_model_beta = tk.BooleanVar(value=False)
        self.farm_local_seedbar_model = tk.BooleanVar(value=False)
        self.farm_local_model_diagnostics = tk.BooleanVar(value=False)
        self.model_download_status = tk.StringVar(value='本地模型已安装' if local_model_installed(DATA) else '本地模型未安装')
        self.model_download_cancel = threading.Event()
        self.model_download_running = False
        self.farm_slow_mode = tk.BooleanVar(value=False)
        self.farm_schedule = tk.BooleanVar(value=False)
        self.farm_friend_harvest = tk.BooleanVar(value=False)
        self.farm_friend_harvest_high = tk.BooleanVar(value=False)
        self.farm_high_start_enabled = tk.BooleanVar(value=False)
        self.farm_high_start_time = tk.StringVar(value='03:00')
        self.high_wait_status = tk.StringVar(value='')
        self.farm_close_star = tk.BooleanVar(value=False)
        self.farm_burn_in_capture = tk.BooleanVar(value=False)
        self.farm_overlay_when_closed = tk.BooleanVar(value=False)
        self.farm_friend_interval_ms = tk.StringVar(value='100')
        self.farm_friend_refresh_value = tk.StringVar(value=f'{FRIEND_REFRESH_INTERVAL_SECONDS / 60:g}')
        self.farm_friend_refresh_unit = tk.StringVar(value='分钟')
        self.farm_friend_crop = tk.StringVar(value=ALL_FRIEND_CROPS)
        self.farm_friend_fast_mode = tk.BooleanVar(value=False)
        self.farm_friend_high_record = tk.BooleanVar(value=False)
        self.farm_friend_crop_probe = tk.BooleanVar(value=False)
        for key, (_, default, _) in self.SWIPE_SETTINGS.items():
            setattr(self, key, tk.StringVar(value=str(default)))
        self.make_swipe_speed_entry(speed_row, 'seedbar_scroll_speed')
        self.farm_auto_recover = tk.BooleanVar(value=True)
        ttk.Checkbutton(farm, text='设备端批量点击（推荐：一条命令最多 24 次；暂停在本组结束后生效）', variable=self.farm_device_batch, command=lambda: self.save_farm_preference('device_batch')).pack(anchor='w')
        ttk.Checkbutton(farm, text='检查前台并尝试自动打开鸿蒙星空（需要手机解锁）', variable=self.farm_auto_open, command=lambda: self.save_farm_preference('auto_open')).pack(anchor='w')
        ttk.Checkbutton(farm, text='地块视觉补识别（Beta）', variable=self.farm_grid_model_beta,
                        command=lambda: self.save_farm_preference('grid_model_beta')).pack(anchor='w')
        ttk.Checkbutton(farm, text='本地模型辅助定位作物栏与地块', variable=self.farm_local_seedbar_model,
                        command=lambda: self.save_farm_preference('local_seedbar_model')).pack(anchor='w')
        ttk.Checkbutton(farm, text='保存本地模型诊断（仅本机）', variable=self.farm_local_model_diagnostics,
                        command=lambda: self.save_farm_preference('local_model_diagnostics')).pack(anchor='w')
        model_row = ttk.Frame(farm)
        model_row.pack(anchor='w')
        ttk.Button(model_row, text='下载本地模型', command=self.download_local_model).pack(side='left')
        ttk.Label(model_row, textvariable=self.model_download_status, wraplength=630).pack(side='left', padx=8)
        ttk.Checkbutton(farm, text='慢速兼容模式（等待手机画面稳定）', variable=self.farm_slow_mode,
                        command=lambda: self.save_farm_preference('slow_mode')).pack(anchor='w')
        ttk.Checkbutton(farm, text='本轮后关闭窗口，并由 Windows 到时启动下一轮（需已登录）', variable=self.farm_schedule, command=lambda: self.save_farm_preference('scheduled')).pack(anchor='w')
        ttk.Checkbutton(farm, text='异常后自动恢复（批次冲突持续复查，定时种植其他异常最多恢复 3 次）', variable=self.farm_auto_recover, command=lambda: self.save_farm_preference('auto_recover')).pack(anchor='w')
        friend_row = ttk.Frame(farm); friend_row.pack(fill='x', pady=4)
        ttk.Checkbutton(friend_row, text='种植等待时自动采集好友', variable=self.farm_friend_harvest, command=lambda: self.save_farm_preference('friend_harvest')).pack(side='left')
        self.make_swipe_speed_entry(friend_row, 'friend_refresh_speed')
        ttk.Checkbutton(farm, text='等待时采集高阶好友', variable=self.farm_friend_harvest_high,
                        command=lambda: self.save_farm_preference('friend_harvest_high')).pack(anchor='w')
        start_row = ttk.Frame(farm)
        start_row.pack(anchor='w', padx=20)
        ttk.Checkbutton(start_row, text='高阶好友每日开始（北京时间）', variable=self.farm_high_start_enabled,
                        command=lambda: self.save_farm_preference('high_start_time')).pack(side='left')
        high_time = ttk.Entry(start_row, textvariable=self.farm_high_start_time, width=7)
        high_time.pack(side='left')
        ttk.Label(start_row, textvariable=self.high_wait_status).pack(side='left', padx=10)
        ttk.Checkbutton(farm, text='防烧屏兼容模式（手机授权后，种植识别排除 WOL 悬浮窗）',
                        variable=self.farm_burn_in_capture,
                        command=lambda: self.save_farm_preference('burn_in_capture')).pack(anchor='w')
        self.close_star_check = ttk.Checkbutton(farm, text='花园等待期间关闭鸿蒙星空元服务（下次检查时自动打开）', variable=self.farm_close_star, command=lambda: self.save_farm_preference('close_star_after_planting'))
        self.close_star_check.pack(anchor='w')
        self.overlay_check = ttk.Checkbutton(farm, text='关闭星空后恢复悬浮窗，重新打开星空前临时透明隐藏（保留用户开关）',
                                             variable=self.farm_overlay_when_closed, command=lambda: self.save_farm_preference('overlay_when_star_closed'))
        self.overlay_check.pack(anchor='w', padx=(22, 0))
        def sync_close_star(*_):
            monitoring = getattr(self, 'monitor', None)
            self.overlay_check.state(['!disabled'] if self.farm_close_star.get()
                                     and not (monitoring and monitoring.running) else ['disabled'])
        self.farm_close_star.trace_add('write', sync_close_star)
        ttk.Label(friend_row, text='自动识别数量').pack(side='left', padx=(12, 0))
        ttk.Label(friend_row, text='好友间隔（毫秒）：').pack(side='left', padx=(12, 0))
        friend_entry = ttk.Entry(friend_row, textvariable=self.farm_friend_interval_ms, width=6)
        friend_entry.pack(side='left')
        refresh_row = ttk.Frame(farm); refresh_row.pack(fill='x', pady=3)
        ttk.Label(refresh_row, text='刷新好友间隔：').pack(side='left')
        refresh_entry = ttk.Entry(refresh_row, textvariable=self.farm_friend_refresh_value, width=7)
        refresh_entry.pack(side='left')
        refresh_unit = ttk.Combobox(refresh_row, textvariable=self.farm_friend_refresh_unit,
                                    values=('秒', '分钟'), state='readonly', width=5)
        refresh_unit.pack(side='left', padx=4)
        refresh_unit.bind('<<ComboboxSelected>>', lambda _: self.save_farm_preference('friend_refresh_interval_seconds'))
        friend_crop_row = ttk.Frame(farm); friend_crop_row.pack(fill='x', pady=4)
        ttk.Label(friend_crop_row, text='采集作物：').pack(side='left')
        self.friend_crop_box = ttk.Combobox(friend_crop_row, textvariable=self.farm_friend_crop,
                                           postcommand=self.refresh_friend_crop_choices, state='readonly', width=18)
        self.friend_crop_box.pack(side='left')
        self.friend_crop_box.bind('<<ComboboxSelected>>', lambda _: self.save_farm_preference('friend_crop'))
        ttk.Button(friend_crop_row, text='录入成熟作物样本', command=self.capture_friend_crop).pack(side='left', padx=8)
        ttk.Button(friend_crop_row, text='新增采集作物', command=self.add_friend_crop).pack(side='left')
        self.add_crop_preview(friend_crop_row, 'friend')
        ttk.Button(friend_crop_row, text='查看已保存样本与框选', command=self.show_saved_previews).pack(side='left', padx=4)
        friend_mode_row = ttk.Frame(farm); friend_mode_row.pack(fill='x', pady=3)
        ttk.Checkbutton(friend_mode_row, text='快速模式', variable=self.farm_friend_fast_mode,
                        command=lambda: self.save_farm_preference('friend_fast_mode')).pack(side='left')
        self.make_help_icon(friend_mode_row, '好友采集识别范围', self.FARM_TIMING['friend_fast_mode'],
                            action=self.show_friend_region_comparison).pack(side='left', padx=(2, 5))
        ttk.Button(friend_mode_row, text='框选识别范围', command=self.capture_friend_region).pack(side='left')
        ttk.Checkbutton(friend_mode_row, text='固定一株预筛', variable=self.farm_friend_crop_probe,
                        command=lambda: self.save_farm_preference('friend_crop_probe')).pack(side='left', padx=(10, 4))
        self.make_help_icon(friend_mode_row, '固定一株预筛', self.FARM_TIMING['friend_crop_probe']).pack(side='left')
        ttk.Button(friend_mode_row, text='设置预筛位置', command=self.capture_friend_probe).pack(side='left', padx=4)
        high_row = ttk.Frame(farm); high_row.pack(fill='x')
        ttk.Checkbutton(high_row, text='拜访过程中记录高阶用户ID', variable=self.farm_friend_high_record,
                        command=lambda: self.save_farm_preference('friend_high_record')).pack(side='left')
        ttk.Button(high_row, text='框选星球样式', command=self.capture_high_planet).pack(side='left', padx=4)
        ttk.Button(high_row, text='框选资料识别区域', command=self.capture_profile_regions).pack(side='left', padx=4)
        ttk.Button(high_row, text='管理高阶好友名单', command=self.show_high_friends).pack(side='left')
        ttk.Button(high_row, text='设置采后复访间隔', command=self.configure_high_friend_cooldown).pack(side='left', padx=4)
        manual_profile_row = ttk.Frame(farm); manual_profile_row.pack(fill='x', pady=3)
        ttk.Button(manual_profile_row, text='录入当前好友资料', command=self.capture_current_friend_profile).pack(side='left')
        ttk.Label(manual_profile_row, text='先在手机打开个人资料页；只读取 ID 和名称，不点击或退出页面。').pack(side='left', padx=6)
        ttk.Label(farm, text='识别小剪刀数量，先单点确认，再按剩余数量连点（默认间隔 100 毫秒）。每组截图核验；组内仍可能误触，请先观察实机。间隔 50～3000 毫秒，失去焦点或回车即保存。', wraplength=850).pack(anchor='w')
        settings_path = DATA / 'farm_settings.json'
        settings = {}
        if settings_path.is_file():
            try:
                settings = json.loads(settings_path.read_text(encoding='utf-8'))
                if not isinstance(settings, dict): settings = {}
                self.farm_catalog = farm_catalog(settings)
                saved_crop = settings.get('crop')
                crop = canonical_crop_name(saved_crop)
                if crop == CUSTOM and 'farm_catalog' not in settings:
                    crop = self.restore_legacy_farm_crop(settings)
                self.farm_crop_box['values'] = self.farm_crop_choices()
                if crop in self.farm_crop_choices():
                    minutes = self.farm_catalog.get(crop, settings.get('minutes', ''))
                    if crop in PRESETS and crop != saved_crop and minutes in ('', None):
                        minutes = PRESETS[crop][0]
                    self.farm_crop.set(crop)
                    self.farm_minutes.set(str(minutes))
                    if crop == CUSTOM:
                        self.farm_custom_name.set(settings.get('custom_name', ''))
                self.farm_interval_ms.set(str(settings.get('click_interval_ms', 600)))
                self.orders_enabled.set(settings.get('orders_enabled', True) is True)
                order_interval = settings.get('order_interval_ms')
                if type(order_interval) is int and 50 <= order_interval <= 3000:
                    self.saved_order_interval = order_interval
                    self.order_interval_ms.set(str(order_interval))
                self.farm_device_batch.set(bool(settings.get('device_batch', 'crop' not in settings)))
                self.farm_auto_open.set(bool(settings.get('auto_open', True)))
                self.farm_grid_model_beta.set(bool(settings.get('grid_model_beta', False)))
                self.farm_local_seedbar_model.set(bool(settings.get('local_seedbar_model', False)))
                self.farm_local_model_diagnostics.set(settings.get('local_model_diagnostics') is True)
                self.farm_slow_mode.set(bool(settings.get('slow_mode', False)))
                self.farm_schedule.set(bool(settings.get('scheduled', False)))
                self.farm_friend_harvest_high.set(settings.get('friend_harvest_high') is True)
                start_time = settings.get('high_start_time')
                self.farm_high_start_enabled.set(bool(start_time))
                self.farm_high_start_time.set(start_time or settings.get('high_start_input') or '03:00')
                self.farm_friend_harvest.set(bool(settings.get('friend_harvest', False))
                                             and not self.farm_friend_harvest_high.get())
                self.farm_friend_interval_ms.set(str(settings.get('friend_interval_ms', 100)))
                seconds = settings.get('friend_refresh_interval_seconds', FRIEND_REFRESH_INTERVAL_SECONDS)
                unit = settings.get('friend_refresh_unit', '分钟')
                if (isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and
                        1 <= seconds <= 86400 and unit in ('秒', '分钟')):
                    self.farm_friend_refresh_unit.set(unit)
                    self.farm_friend_refresh_value.set(f'{seconds / (60 if unit == "分钟" else 1):.12g}')
                self.farm_friend_fast_mode.set(settings.get('friend_fast_mode') is True)
                self.farm_friend_high_record.set(settings.get('friend_high_record') is True)
                self.farm_friend_crop_probe.set(settings.get('friend_crop_probe') is True)
                friend_crop_name = settings.get('friend_crop', ALL_FRIEND_CROPS)
                try:
                    if friend_crop_name != ALL_FRIEND_CROPS:
                        friend_crop_sample_path(DATA, friend_crop_name)
                    self.farm_friend_crop.set(friend_crop_name)
                except (TypeError, ValueError):
                    pass
                for key, (_, default, _) in self.SWIPE_SETTINGS.items():
                    getattr(self, key).set(str(settings.get(key, default)))
                self.farm_close_star.set(bool(settings.get('close_star_after_planting', False)))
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
                           (friend_entry, 'friend_interval_ms'), (name_entry, 'custom_name'),
                           (high_time, 'high_start_time'), (refresh_entry, 'friend_refresh_interval_seconds')):
            entry.bind('<FocusOut>', lambda event, key=key: self.save_farm_preference(key))
            entry.bind('<Return>', lambda event, key=key: self.save_farm_preference(key))
        row = ttk.Frame(farm); row.pack(anchor='w', pady=12)
        self.make_task_button(row, 'farm').pack(side='left')
        ttk.Button(row, text='重新检测地块', command=self.redetect_farm_grid).pack(side='left', padx=8)

        self.cancel_schedule_button = ttk.Button(row, text='取消定时任务', command=self.cancel_farm_schedule)
        self.cancel_schedule_button.pack(side='left', padx=8)
        self.farm_logs_button = ttk.Button(row, text='打开日志目录', command=self.open_logs)
        self.farm_logs_button.pack(side='left')
        ttk.Button(row, text='实时识别监视器', command=self.show_recognition_monitor).pack(side='left', padx=8)
        order_row = ttk.Frame(farm); order_row.pack(fill='x', pady=(0, 4))
        ttk.Checkbutton(order_row, text='自动提交订单', variable=self.orders_enabled,
                        command=lambda: self.save_farm_preference('orders_enabled')).pack(side='left')
        ttk.Label(order_row, text='订单点击间隔（毫秒）：').pack(side='left', padx=(8, 0))
        order_interval_entry = ttk.Entry(order_row, textvariable=self.order_interval_ms, width=6)
        order_interval_entry.pack(side='left', padx=(0, 8))
        for event in ('<FocusOut>', '<Return>'):
            order_interval_entry.bind(event, lambda _: self.save_farm_preference('order_interval_ms'))
        ttk.Button(order_row, text='手动清点订单', command=self.count_garden_orders).pack(side='left')
        self.make_swipe_speed_entry(order_row, 'order_scroll_speed')
        self.last_order_status = '订单数量尚未清点'
        self.garden_order_status = tk.StringVar()
        self.refresh_order_status()
        ttk.Label(farm, textvariable=self.garden_order_status, wraplength=850).pack(anchor='w')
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
        self.make_task_button(friend_actions, 'high_friends').pack(side='left', padx=4)
        ttk.Label(friend_actions, text='可与种植同时启用；连续无可采集好友时等待 2 分钟。').pack(side='left', padx=8)
        self.schedule_status = tk.StringVar(value='')
        ttk.Label(farm, textvariable=self.schedule_status, wraplength=850).pack(anchor='w')
        self.refresh_schedule_status()
        ttk.Label(farm, text='运行中请保持手机解锁、画面不被遮挡，并避免同时手动操作。').pack(anchor='w')
        self.monitor = DouyinMonitor(DATA / 'monitor_settings.json', self.log,
                                     lambda data: self.events.put(('monitor', data)))
        monitor_tab = self.classic_scroll_tab('抖音 / WOL 悬浮窗')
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
        control = self.garden_control
        wait_text = high_wait_text(control.high_friend_runtime_snapshot()) if control else ''
        if self.high_wait_status.get() != wait_text:
            self.high_wait_status.set(wait_text)
        self.after(150, self.pump)
        self.after(1000, self.save_accounts)

    def classic_scroll_tab(self, title, *, padding=12):
        page = ttk.Frame(self.tabs)
        self.tabs.add(page, text=title)
        canvas = tk.Canvas(page, highlightthickness=0, borderwidth=0)
        bar = ttk.Scrollbar(page, orient='vertical', command=canvas.yview)
        bar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        canvas.configure(yscrollcommand=bar.set)
        body = ttk.Frame(canvas, padding=padding)
        window = canvas.create_window(0, 0, window=body, anchor='nw')
        body.bind('<Configure>', lambda _event: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(window, width=event.width))
        self._classic_scroll[str(page)] = canvas
        return body

    def scroll_classic_tab(self, event):
        widget = event.widget
        selected = self.tabs.select()
        canvas = self._classic_scroll.get(selected)
        if canvas is None:
            return None
        while widget is not None:
            if widget.winfo_class() in ('Text', 'Listbox', 'Treeview', 'TCombobox', 'TEntry', 'Spinbox', 'TSpinbox'):
                return None
            if str(widget) == selected:
                if canvas.yview() != (0.0, 1.0) and event.delta:
                    canvas.yview_scroll(-1 if event.delta > 0 else 1, 'units')
                    return 'break'
                return None
            widget = getattr(widget, 'master', None)
        return None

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

    def build_extreme_tab(self):
        panel = self.classic_scroll_tab('极限种植', padding=10)
        self.extreme_crop = tk.StringVar(value='彩色向日葵')
        self.extreme_interval_ms = tk.StringVar(value='50')
        self.extreme_status = tk.StringVar(value='未运行。先绑定当前手机；绑定只保存在本机，不随发布包分发。')
        try:
            settings = json.loads((DATA / 'extreme_ui.json').read_text(encoding='utf-8'))
            if settings.get('crop') in PRESETS:
                self.extreme_crop.set(settings['crop'])
            self.extreme_interval_ms.set(str(settings.get('interval_ms', 50)))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        ttk.Label(panel, text='独立实验流程，仅适配已绑定的这台手机、24 块土地及当前布局。与普通种植、好友采集互斥。', wraplength=800).pack(anchor='w')
        ttk.Label(panel, text='先在自己的花园居中显示地块，再绑定手机。固定点加游戏结果回执，异常才恢复；停止在已发送的一组触摸结束后生效。', wraplength=800).pack(anchor='w', pady=8)
        options = ttk.Frame(panel); options.pack(fill='x', pady=8)
        ttk.Label(options, text='循环作物：').pack(side='left')
        ttk.Combobox(options, textvariable=self.extreme_crop, values=tuple(PRESETS), state='readonly', width=20).pack(side='left')
        ttk.Label(options, text='点击间隔（毫秒）：').pack(side='left', padx=8)
        ttk.Entry(options, textvariable=self.extreme_interval_ms, width=8).pack(side='left')
        actions = ttk.Frame(panel); actions.pack(fill='x', pady=8)
        ttk.Button(actions, text='绑定当前手机', command=self.bind_extreme_phone).pack(side='left', padx=(0, 8))
        self.make_task_button(actions, 'extreme').pack(side='left')
        ttk.Button(actions, text='只读清点订单', command=self.count_extreme_orders).pack(side='left', padx=8)
        ttk.Label(panel, textvariable=self.extreme_status, wraplength=800).pack(anchor='w', pady=8)

    def bind_extreme_phone(self):
        if self.running or self.scheduled_farm_running or self.harvest_reminder_active:
            messagebox.showinfo('极限种植', '请先停止当前任务和外出模式，再绑定手机。'); return False
        if not messagebox.askyesno('绑定极限种植手机', '只为当前手机保存固定点配置。请确认当前是自己的花园，24 块土地、默认居中视角；以后换手机或布局需要重新绑定。继续？', default='no'):
            return False
        def work(device):
            with FarmRunLock(DATA):
                self.require_garden_automation()
                device.connect()
                bind_profile(DATA, device, probe_point=(425, 1179), plot_count=24)
                self.events.put(('extreme_status', '已绑定当前手机。固定点配置仅保存在本机。'))
                self.log('极限种植：已保存当前手机的独立绑定。')
        return self.launch(work, task='extreme')

    def extreme_worker(self, device, crop, interval_ms, *, run_once=False, orders_only=False):
        """The real UI worker, also used for a controlled single-cycle acceptance test."""
        with FarmRunLock(DATA):
            self.require_garden_automation()
            target = device.connect()
            engine = ExtremeFarmEngine(device, ROOT / 'assets' / 'farm', DATA, crop,
                PRESETS[crop][0], template_path(ROOT, DATA, crop), self.stop, self.log,
                seedbar_scroll_speed=800, click_interval=interval_ms / 1000)
            self.start_screen_awake(device, target)
            try:
                def count_orders():
                    count = engine.check_orders()
                    self.events.put(('extreme_status', f'订单总数 {count["total"]}，可完成 {count["ready"]}，刷新中 {count["refreshing"]}；只读，未提交订单。'))
                if orders_only:
                    count_orders()
                    return
                failures = 0
                while not self.stop.is_set():
                    try:
                        result = engine.run_cycle()
                    except ExtremeConfigurationError:
                        raise
                    except (ExtremeUnavailable, OSError, subprocess.SubprocessError) as exc:
                        if run_once or self.stop.is_set():
                            raise
                        failures += 1
                        delay = min(60, 5 * failures)
                        status = f'本轮未完成：{exc}；保留待确认记录，{delay} 秒后自动复查。'
                        self.events.put(('extreme_status', status))
                        self.log('极限种植：' + status)
                        if self.stop.wait(delay):
                            break
                        continue
                    failures = 0
                    crop_due = time.monotonic() + result.next_check_seconds
                    order_first = (result.order_seconds is not None
                                   and 0 < result.order_seconds < result.next_check_seconds)
                    wait = result.order_seconds if order_first else result.next_check_seconds
                    status = (f'本轮 {result.elapsed_seconds:.1f} 秒，截图 {result.screenshots} 张；'
                              f'{result.state}；下次检查 {wait:.1f} 秒后；'
                              f'订单刷新：{result.order_seconds if result.order_seconds is not None else "未读清"} 秒。')
                    self.events.put(('extreme_status', status))
                    if run_once or self.stop.wait(max(1, wait)):
                        break
                    if order_first and not self.stop.is_set():
                        # This wake is for the read-only list, not a second crop probe.
                        try:
                            count_orders()
                        except ExtremeConfigurationError:
                            raise
                        except (FarmStopped, OSError, subprocess.SubprocessError) as exc:
                            self.log(f'极限种植：本次订单清点未确认，不提交；保留作物计划：{exc}')
                        if self.stop.wait(max(0, crop_due - time.monotonic())):
                            break
            except Exception as exc:
                self.events.put(('extreme_status', f'极限种植未完成：{exc}'))
                raise
            finally:
                self.screen_awake.stop()

    def count_extreme_orders(self):
        return self.start_extreme_farm(run_once=True, orders_only=True)

    def start_extreme_farm(self, *, run_once=False, orders_only=False):
        if self.running or self.scheduled_farm_running or self.harvest_reminder_active:
            messagebox.showinfo('极限种植', '请先停止普通种植、好友采集或其他任务，并结束外出模式。'); return False
        crop = self.extreme_crop.get()
        try:
            interval = int(self.extreme_interval_ms.get())
            if crop not in PRESETS or not 50 <= interval <= 3000:
                raise ValueError('请选择内置作物，点击间隔设置为 50～3000 毫秒。')
            if not template_path(ROOT, DATA, crop).is_file():
                raise ValueError('缺少作物图标，请先在普通种植页面采集该作物图标。')
            if not self.update_screen_awake(save=False):
                return False
            DATA.mkdir(parents=True, exist_ok=True)
            (DATA / 'extreme_ui.json').write_text(json.dumps({'crop': crop, 'interval_ms': interval}, ensure_ascii=False), encoding='utf-8')
        except (OSError, ValueError) as exc:
            messagebox.showerror('极限种植', str(exc)); return False
        return self.launch(lambda device: self.extreme_worker(device, crop, interval, run_once=run_once, orders_only=orders_only), task='extreme')

    def show_farm_timing(self):
        messagebox.showinfo('种植设置何时生效',
            '可在倒计时时修改\n点击间隔、滑动速度、批量点击、慢速兼容、地块补识别、异常恢复和常亮。'
            '同种作物的成熟时间下一轮读取。\n\n'
            '下次启动种植时生效\n换作物、自动打开或关闭星空、悬浮窗联动、定时运行和等待时自动采集好友。\n\n'
            '手机识别与连接检查可在普通花园循环的空档执行。手动清点订单可排队。',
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
        if task in ('comments', 'add', 'extreme'):
            active = self.running and self.foreground_task == task
        elif task == 'farm' and self.scheduled_farm_running:
            active = True
        elif task in ('friends', 'high_friends'):
            if self.garden_control is None:
                return 'idle'
            state = self.garden_control.task_state('friends')
            mode = self.garden_control.runtime_settings().get('friend_mode', 'normal')
            own_mode = 'high' if task == 'high_friends' else 'normal'
            return 'blocked' if state != 'idle' and mode != own_mode else state
        elif task == 'farm':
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
        return self.TASK_BUTTONS[task][{'idle': 0, 'blocked': 0, 'active': 1, 'stopping': 2}[state]]

    def refresh_task_buttons(self):
        for task, button in self.task_buttons.items():
            state = self.task_button_state(task)
            if state != self.task_button_states.get(task):
                button.configure(text=self.task_button_caption(task, state))
                button.state(['disabled'] if state in ('stopping', 'blocked') else ['!disabled'])
                self.task_button_states[task] = state

    def toggle_task(self, task, displayed_state):
        if task == 'away':
            self.update_schedule_status()
        state = self.task_button_state(task)
        if state != displayed_state or state in ('stopping', 'blocked'):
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

    def restore_legacy_farm_crop(self, settings):
        try:
            name = named_friend_crop(settings.get('custom_name'))
            minutes = float(settings.get('minutes'))
            if not .1 <= minutes <= 1440:
                return CUSTOM
            legacy = template_path(ROOT, DATA, CUSTOM)
            target = template_path(ROOT, DATA, name)
            if legacy.is_file() and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(legacy, target)
        except (ValueError, TypeError, OSError):
            return CUSTOM
        self.farm_catalog[name] = minutes
        return name

    def farm_crop_choices(self):
        return (*PRESETS, *self.farm_catalog, CUSTOM)

    def add_farm_crop(self):
        if self.farm_crop.get() != CUSTOM:
            self.farm_crop.set(CUSTOM)
            self.farm_crop_changed()
            self.farm_settings_status.set('请填写新品种名称和成熟时间，再点击「保存新品种」。')
            return False
        try:
            name = named_friend_crop(self.farm_custom_name.get().strip())
            if any(saved.casefold() == name.casefold() for saved in self.farm_catalog):
                raise ValueError('已有同名品种，请在循环作物中选择后修改。')
            minutes = float(self.farm_minutes.get().strip() or '0')
            if not .1 <= minutes <= 1440:
                raise ValueError('请填写成熟时间（0.1～1440 分钟）。')
        except ValueError as exc:
            messagebox.showerror('无法保存新品种', str(exc), parent=self.root)
            return False
        self.farm_catalog[name] = minutes
        previous = self.farm_crop.get()
        self.farm_crop.set(name)
        if not self.save_farm_preference('crop'):
            del self.farm_catalog[name]
            self.farm_crop.set(previous)
            return False
        self.farm_crop_box['values'] = self.farm_crop_choices()
        self.farm_custom_name.set('')
        self.update_farm_icon_status()
        self.farm_settings_status.set(f'已保存「{name}」，请打开手机作物栏采集播种图标。')
        return True

    def farm_crop_changed(self, event=None):
        crop = self.farm_crop.get()
        minutes = PRESETS[crop][0] if crop in PRESETS else self.farm_catalog.get(crop)
        self.farm_minutes.set('' if minutes is None else f'{minutes:g}')
        self.farm_custom_name.set('')
        self.update_farm_icon_status()
        self.save_farm_preference('crop')

    def friend_crop_choices(self):
        return friend_crop_choices(DATA)

    def refresh_friend_crop_choices(self):
        choices = self.friend_crop_choices()
        selected = self.farm_friend_crop.get()
        self.friend_crop_box['values'] = choices if selected in choices else (*choices, selected)

    def crop_preview(self, kind):
        if kind == 'friend':
            crop = self.farm_friend_crop.get()
            if crop == ALL_FRIEND_CROPS:
                return None, '全部作物'
            path = friend_crop_sample_path(DATA, crop)
            return (path, '成熟作物样本') if path.is_file() else (None, '未录入成熟样本')

        crop = self.farm_crop.get()
        if crop not in self.farm_crop_choices():
            return None, '请选择作物'
        if crop == CUSTOM:
            return None, '请先保存新品种'
        name = crop
        device = self.preview_device
        if (name and device is not None and device.device and device.screen_size and
                device.address == self.tcp_address.get().strip() and device.hdc == self.hdc.get()):
            path = seed_template_path(PagePositions(DATA, device.device, device.screen_size, 'farm_seedbar'), name)
            if path.is_file():
                return path, '当前设备图标'
        path = template_path(ROOT, DATA, crop)
        return (path, '基准图标') if path.is_file() else (None, '未采集种子图标')

    def crop_preview_state(self, kind):
        try:
            path, caption = self.crop_preview(kind)
            return path, caption, path.stat().st_mtime_ns if path is not None else None
        except (OSError, ValueError):
            return None, '识别图片无法读取', None

    def add_crop_preview(self, parent, kind):
        label = ttk.Label(parent, compound='left', cursor='hand2', takefocus=True)
        label.bind('<Button-1>', lambda _: self.show_current_crop_preview(kind))
        label.bind('<Return>', lambda _: self.show_current_crop_preview(kind))
        label.pack(side='left', padx=8)
        self.crop_preview_labels.append((label, kind))

    def refresh_crop_previews(self):
        for label, kind in self.crop_preview_labels:
            state = self.crop_preview_state(kind)
            if state == getattr(label, 'preview_state', None):
                continue
            path, caption, _ = state
            photo = None
            if path is not None:
                try:
                    with Image.open(path) as image:
                        image = image.convert('RGBA')
                        if kind == 'friend':
                            image = image.resize((72, 56), Image.Resampling.NEAREST)
                        else:
                            image.thumbnail((72, 56), Image.Resampling.LANCZOS)
                        photo = ImageTk.PhotoImage(image, master=label)
                except OSError:
                    caption = '识别图片无法读取'
            label.configure(image=photo or '', text='  ' + caption)
            label.image = photo
            label.preview_state = state

    def update_farm_icon_status(self):
        crop = self.farm_crop.get()
        editing = crop == CUSTOM
        if self.farm_name_entry.instate(['disabled']) == editing:
            self.farm_name_entry.configure(state='normal' if editing else 'disabled')
        label = '保存新品种' if editing else '新增品种'
        if self.farm_add_label.get() != label:
            self.farm_add_label.set(label)
        if crop not in self.farm_crop_choices():
            self.farm_icon_status.set('请选择作物。'); return
        path, icon_status = self.crop_preview('farm')
        if path is None and crop != CUSTOM:
            icon_status = '请为当前设备采集图标'
        if crop in PRESETS and PRESETS[crop][0] is None and not self.farm_minutes.get().strip():
            icon_status += '。请填写游戏显示的成熟时间。'
        status = f'{crop} 图标：{icon_status}'
        if status != self.farm_icon_status.get():
            self.farm_icon_status.set(status)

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

    def launch_garden_tool(self, title, work, *, prepare=None, seconds=12, return_from=None, repair_garden=False,
                           connect_standalone=True):
        control = self.garden_control
        if control is None:
            def standalone(device):
                with FarmRunLock(DATA):
                    if connect_standalone:
                        device.connect()
                    work(device)
            return self.launch(standalone)

        def pinned_view(device, deadline):
            # Limit these commands without affecting the active device or wake worker.
            pinned = Device(device.hdc, device.ocr, log=self.log)
            pinned.device, pinned.screen_size = device.device, device.screen_size
            pinned.verified_fingerprint = getattr(device, 'verified_fingerprint', None)
            identity = getattr(device, '_outfit_identity', None)
            if identity and identity[0] == device.device and identity[1]:
                pinned._outfit_identity = identity
            pinned.manual_window = ManualPhoneWindow(self.stop, deadline)
            return pinned

        def on_phone(device, deadline):
            try:
                return work(pinned_view(device, deadline))
            finally:
                if prepare:
                    control.position_refresh_requested.set()

        def restore(device, deadline):
            if device.garden_capture is not None:
                self.log('防烧屏兼容模式下，请回到自己的花园，避免悬浮窗挡住返回按钮。')
            else:
                self.return_from_manual_page(pinned_view(device, deadline), return_from)

        def request_preparation(request, until):
            self.events.put(('manual_phone_prepare', (title, prepare, request, until)))

        def report(message):
            self.events.put(('manual_phone_result', (title, message)))

        request = ManualPhoneRequest(on_phone, report, seconds, request_preparation if prepare else None,
                                     restore if return_from else None, repair_garden=repair_garden)
        if not control.request_manual_phone(request):
            messagebox.showinfo(title, '手机尚未就绪，或已有手动操作在等待，请稍后重试。')
            return False
        self.log(f'{title}已排队，等待当前手机步骤结束。')
        return True

    def show_manual_phone_prepare(self, title, instructions, request, deadline):
        if request.ready.is_set() or time.monotonic() >= deadline:
            return
        window = self.dialog_window(title, transient=True)
        ttk.Label(window, text=instructions, wraplength=395).pack(padx=20, pady=(16, 8))
        status = ttk.Label(window)
        status.pack(padx=20)
        buttons = ttk.Frame(window)
        buttons.pack(pady=14)

        def answer(confirmed):
            if not request.ready.is_set():
                request.answer(confirmed and time.monotonic() < deadline)
            window.destroy()

        ttk.Button(buttons, text='页面已就绪，继续', command=lambda: answer(True)).pack(side='left', padx=6)
        ttk.Button(buttons, text='取消', command=lambda: answer(False)).pack(side='left', padx=6)
        window.protocol('WM_DELETE_WINDOW', lambda: answer(False))

        def tick():
            seconds = math.ceil(deadline - time.monotonic())
            if request.ready.is_set():
                window.destroy()
                return
            if seconds <= 0:
                # The coordinator reports expiration and resumes scheduling.
                window.destroy()
                return
            status.configure(text=f'剩余 {seconds} 秒，完成后恢复自动调度。')
            window.after(200, tick)

        tick()

    def return_from_manual_page(self, device, page):
        if page in ('好友花园', '好友列表', '作物栏'):
            runner = FarmRunner(device, ROOT / 'assets/farm', DATA, '手动识别', 1,
                                ROOT / 'assets/farm/yellow.png', device.manual_window, self.log)
            if page == '作物栏':
                runner.prepare_garden()
            else:
                from friend_harvest import FriendHarvester
                FriendHarvester(runner).ensure_home()
        elif page == '花园订单':
            orders = self.make_garden_orders(device)
            orders.close_panel(orders.vision.frame(device.screenshot('manual_order_close')))
        elif page in ('星空寻友', '抖音评论或消息'):
            self.log('页面定位完成，请在下次自动检查前回到自己的花园。')

    @contextmanager
    def save_garden_selection(self, source=None):
        control = self.garden_control
        if control is not None:
            with control.lock:
                active = control.manual_phone_device
                if active is not None:
                    if source is not None and (active.device, active.screen_size) != source:
                        raise FarmStopped('当前连接设备或画面尺寸已变化，请重新获取截图。')
                    yield
                    if source is not None:
                        control.position_refresh_requested.set()
                        control.wake.set()
                    return
        with FarmRunLock(DATA):
            yield

    def capture_farm_crop(self):
        if self.farm_crop.get() == CUSTOM and not self.add_farm_crop():
            return
        crop = self.farm_crop.get()
        if crop not in self.farm_crop_choices():
            messagebox.showinfo('请选择作物', '请先选择需要采集图标的作物。'); return
        name = crop
        enable_model = self.farm_local_seedbar_model.get()
        model_diagnostics = self.farm_local_model_diagnostics.get()
        def work(device):
            assets = ROOT / 'assets' / 'farm'
            runner = FarmRunner(device, assets, DATA, name, 1, assets / 'yellow.png',
                                device.manual_window or self.stop, self.log,
                                local_seedbar_model=enable_model, local_model_diagnostics=model_diagnostics)
            image = runner.screenshot()
            bar = runner.vision.seedbar_box(image)
            if bar is None:
                confirmed = runner.calibrate_seedbar(image, fallback=True)
                if confirmed is not None:
                    image = confirmed
                    bar = runner.vision.seedbar_box(image)
            if bar is None:
                raise FarmStopped(f'作物栏（{image.width}×{image.height}）：未确认定位。请在手机点击空地打开作物栏，关闭遮挡后重新采集。')
            path = seed_template_path(runner.vision.seedbar_positions, name)
            self.events.put(('crop_picker', (image, crop, bar, path, (device.device, image.size))))
        self.launch_garden_tool('采集种植作物图标', work,
                                prepare='在手机打开自己的花园，点击空地打开作物栏，让作物图标完整显示。',
                                seconds=85 if enable_model else 12, return_from='作物栏')

    def check_friend_crop_sample(self):
        crop = self.farm_friend_crop.get()
        if crop == ALL_FRIEND_CROPS:
            return True
        if friend_crop_sample_path(DATA, crop).is_file():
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

    def configure_high_friend_cooldown(self):
        from high_friend_visits import configured_cooldown_minutes, set_cooldown_minutes, estimated_cycle_seconds
        crop = self.farm_friend_crop.get()
        if crop == ALL_FRIEND_CROPS:
            messagebox.showinfo('高阶好友', '请先选择要设置的具体采集作物。', parent=self.root)
            return
        current = configured_cooldown_minutes(DATA, crop)
        fallback = estimated_cycle_seconds(crop)
        default = f'系统预设 {fallback / 60:g} 分钟' if fallback is not None else '没有同名预设，不自动跳过'
        value = simpledialog.askstring(
            '设置采后复访间隔',
            f'「{crop}」\n采满 24 次、游戏回执确认且没有剩余剪刀后，才按此间隔跳过该好友。\n'
            f'输入 240 表示 4 小时；输入 0 关闭。留空使用{default}。\n'
            '这只是估算，不会读取好友的实际成熟倒计时。',
            initialvalue='' if current is None else str(current), parent=self.root)
        if value is None:
            return
        try:
            minutes = int(value.strip()) if value.strip() else None
            if minutes is not None and not 0 <= minutes <= 10080:
                raise ValueError
            saved = set_cooldown_minutes(DATA, crop, minutes)
        except ValueError:
            messagebox.showerror('间隔无效', '请输入 0～10080 的整数分钟，或留空恢复默认。', parent=self.root)
            return
        if not saved:
            messagebox.showerror('保存失败', '未能保存高阶好友复访间隔。', parent=self.root)
            return
        rule = default if minutes is None else '已关闭' if minutes == 0 else f'{minutes} 分钟'
        self.log(f'高阶好友：「{crop}」采后估算间隔：{rule}。')

    def high_friend_status_phone(self):
        """Use an active or previously validated phone; never query HDC from the list."""
        from types import SimpleNamespace

        control = self.garden_control
        active = None
        if control is not None:
            with control.lock:
                active = control.manual_phone_device
                fingerprint = getattr(active, 'verified_fingerprint', None)
                if isinstance(fingerprint, str) and re.fullmatch(r'[a-fA-F0-9]{64}', fingerprint):
                    return fingerprint, '当前任务手机'
        cached = self._manual_profile_connection
        if cached is not None:
            selected = SimpleNamespace(hdc=self.hdc.get().strip(), address=self.tcp_address.get().strip())
            key, target, fingerprint, _ = cached
            if key == self.manual_profile_connection_key(selected) and (
                    active is None or getattr(active, 'device', None) == target):
                return fingerprint, '最近已验证手机'
        return None, ''

    def show_high_friends(self):
        from high_friend_status import friend_availability, growth_sample_ready
        from high_friend_roster_view import roster_view
        from high_friend_visits import growth_priority_minutes, set_growth_priority_minutes
        window = self.dialog_window('高阶好友名单', transient=True)
        store = HighFriendList(DATA)
        policy = ttk.Frame(window)
        policy.pack(fill='x', padx=12, pady=(8, 0))
        policy_crop = None
        priority_enabled = tk.BooleanVar(master=window, value=False)
        priority_minutes = tk.StringVar(master=window, value='15')
        policy_title = tk.StringVar(master=window)
        ttk.Label(policy, textvariable=policy_title).pack(anchor='w')
        controls = ttk.Frame(policy); controls.pack(fill='x')
        def save_priority():
            crop = self.farm_friend_crop.get()
            if crop != policy_crop or not crop or crop == ALL_FRIEND_CROPS:
                messagebox.showinfo('成长期优先', '请先选择具体的待采集成熟作物。', parent=window)
                refresh(); return
            try:
                minutes = int(priority_minutes.get()) if priority_enabled.get() else 0
                if priority_enabled.get() and not 1 <= minutes <= 10080:
                    raise ValueError
            except ValueError:
                messagebox.showerror('未保存', '复访间隔请输入 1～10080 的整数分钟。', parent=window)
                return
            if not set_growth_priority_minutes(DATA, crop, minutes):
                messagebox.showerror('未保存', '无法保存成长期优先设置，请检查本机配置文件。', parent=window)
                return
            self.log(f'高阶好友：「{crop}」成长期优先：' +
                     (f'观察后 {minutes} 分钟再搜索（策略估算，不是游戏倒计时）。' if minutes else '已关闭。'))
            refresh()
        priority_check = ttk.Checkbutton(controls, text='优先搜索待采集的成长期', variable=priority_enabled)
        priority_check.pack(side='left')
        ttk.Label(controls, text='观察后复访间隔（分钟）').pack(side='left', padx=(10, 3))
        priority_entry = ttk.Entry(controls, textvariable=priority_minutes, width=7)
        priority_entry.pack(side='left')
        priority_save = ttk.Button(controls, text='保存优先策略', command=save_priority)
        priority_save.pack(side='left', padx=6)
        ttk.Button(controls, text='绑定成长期样本', command=self.capture_friend_growth).pack(side='left')
        ttk.Button(controls, text='查看已绑定样本',
                   command=lambda: self.show_saved_previews(self.farm_friend_crop.get())).pack(side='left', padx=4)
        ttk.Label(policy, text='设置绑定当前成熟作物；需录入对应成长期样本。间隔是复访策略，不是成熟剩余时间；未到时间不进入本轮搜索。',
                  wraplength=1000).pack(anchor='w', pady=(3, 0))
        status = tk.StringVar(master=window)
        ttk.Label(window, textvariable=status, wraplength=1000, justify='left').pack(anchor='w', padx=12, pady=8)
        ttk.Label(window, text='作物信息来自最近拜访；访问安排每 2 秒更新，不读取手机。成熟样本不等于可采集；时间为电脑本地时间。').pack(anchor='w', padx=12)
        filters = ttk.Frame(window); filters.pack(fill='x', padx=12, pady=4)
        selected_filter = tk.StringVar(master=window, value='all')
        for key, title in (('actual', '本轮实际队列'), ('preview', '下轮候选预览'),
                           ('waiting', '等待复访'), ('pending', '采集结果待确认'), ('all', '全部')):
            ttk.Radiobutton(filters, text=title, value=key, variable=selected_filter,
                            command=lambda: refresh(quiet=True)).pack(side='left', padx=4)
        listing = ttk.Frame(window)
        listing.pack(fill='both', expand=True, padx=12, pady=(5, 0))
        rows = ttk.Treeview(listing, columns=('account','name','state','available','observation','observed','reason'),
                            displaycolumns=('name','state','available','observation','observed','account','reason'),
                            show='headings', height=13, selectmode='browse')
        for col, title, width in (('account','星空专属 ID',115), ('name','名称',130),
                                  ('state','访问安排',150), ('available','最早可复访（非执行时间）',225),
                                  ('observation','上次观察结果',250), ('observed','上次观察时间',145),
                                  ('reason','安排原因 / 结果说明',270)):
            rows.heading(col, text=title)
            rows.column(col, width=width, minwidth=85, stretch=col in ('name','available'), anchor='w')
        scroll = ttk.Scrollbar(listing, orient='vertical', command=rows.yview)
        rows.configure(yscrollcommand=scroll.set)
        rows.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        horizontal = ttk.Scrollbar(window, orient='horizontal', command=rows.xview)
        rows.configure(xscrollcommand=horizontal.set)
        horizontal.pack(fill='x', padx=12)
        names = {}
        rendered = None
        timer = None

        def refresh(*, quiet=False):
            nonlocal rendered, policy_crop
            try:
                entries = store.entries()
                fingerprint, source = self.high_friend_status_phone()
                crop = self.farm_friend_crop.get()
                snapshot = friend_availability(DATA, entries, fingerprint, crop)
            except (OSError, ValueError) as exc:
                status.set('名单状态暂不可读，请刷新重试。')
                if not quiet:
                    messagebox.showerror('读取名单失败', str(exc), parent=window)
                return
            if crop != policy_crop:
                policy_crop = crop
                configured = growth_priority_minutes(DATA, crop) if crop and crop != ALL_FRIEND_CROPS else 0
                priority_enabled.set(configured > 0)
                priority_minutes.set(str(configured or 15))
                policy_title.set(f'优先策略绑定：{crop}' if crop and crop != ALL_FRIEND_CROPS else '优先策略：请先选择具体待采集成熟作物')
                for widget in (priority_check, priority_entry, priority_save):
                    widget.configure(state='normal' if crop and crop != ALL_FRIEND_CROPS else 'disabled')
            control = self.garden_control
            runtime = control.high_friend_runtime_snapshot() if control is not None else {}
            visible, summary = roster_view(snapshot, runtime, selected_filter.get(), now=time.time())
            if not fingerprint:
                summary = '请先使用「检查连接」确认当前手机。名单可编辑，不显示其他设备的复访状态。'
            elif crop == ALL_FRIEND_CROPS or not crop:
                summary = '请先在「好友采集」选择具体作物。\n' + summary
            elif growth_priority_minutes(DATA, crop) and not growth_sample_ready(DATA, crop):
                summary += '\n成长期样本未录入或失效，优先和延后暂不生效。'
            status.set(f'{source} · {crop}\n{summary}')
            names.clear()
            names.update(entries)
            if visible == rendered:
                return
            rendered = visible
            selected = rows.selection()
            offset = rows.yview()[0]
            children = rows.get_children()
            if children:
                rows.delete(*children)
            for values in visible:
                rows.insert('', 'end', iid=values[0], values=values)
            if selected and rows.exists(selected[0]):
                rows.selection_set(selected[0])
                rows.focus(selected[0])
            if snapshot:
                rows.yview_moveto(offset)

        def auto_refresh():
            nonlocal timer
            refresh(quiet=True)
            timer = window.after(2000, auto_refresh)

        def close():
            window.destroy()

        def cancel_refresh(event):
            if event.widget is window and timer is not None:
                window.after_cancel(timer)

        window.protocol('WM_DELETE_WINDOW', close)
        window.bind('<Destroy>', cancel_refresh, add='+')

        def edit(update=False):
            if update and not rows.selection():
                return
            if update:
                account = rows.selection()[0]
                old = names[account]
            else:
                account = simpledialog.askstring('添加好友', '完整的 10 位星空专属 ID：', parent=window)
                if account is None:
                    return
                account, old = account.strip(), ''
            name = simpledialog.askstring('好友名称', '名称（可留空）：', initialvalue=old, parent=window)
            if name is None:
                return
            try:
                store.upsert(account, name, preserve_name=not update)
            except (ValueError, OSError) as exc:
                messagebox.showerror('未保存', str(exc), parent=window); return
            refresh()
        def remove():
            if not rows.selection():
                return
            account = rows.selection()[0]
            if not messagebox.askyesno('移除好友', '从本机名单移除所选 ID？不会删除游戏好友。', parent=window):
                return
            try:
                store.remove(account)
            except (ValueError, OSError) as exc:
                messagebox.showerror('未移除', str(exc), parent=window); return
            refresh()
        bar = ttk.Frame(window); bar.pack(pady=8)
        for label, cb in [('添加', edit), ('修改名称', lambda: edit(True)), ('移除', remove), ('刷新', refresh)]:
            ttk.Button(bar, text=label, command=cb).pack(side='left', padx=2)
        def clear_samples():
            if messagebox.askyesno('清除星球样式', '移除本机所有已框选的星球样式？不会删除任何好友 ID。',
                                   parent=window):
                try:
                    store.clear_planet_samples()
                except OSError as exc:
                    messagebox.showerror('清除未完成', str(exc), parent=window); return
                self.log('已清除本机星球样式，重新框选后才能自动记录。')
        planet_actions = ttk.Frame(window)
        planet_actions.pack(pady=(0, 6))
        ttk.Button(planet_actions, text='查看已录入的星球样式',
                   command=lambda: self.show_saved_previews('星球')).pack(side='left', padx=3)
        ttk.Button(planet_actions, text='清除已录入的星球样式', command=clear_samples).pack(side='left', padx=3)
        refresh()
        timer = window.after(2000, auto_refresh)

    @staticmethod
    def manual_profile_connection_key(device):
        address = getattr(device, 'address', None)
        hdc = getattr(device, 'hdc', None)
        if not isinstance(hdc, (str, os.PathLike)) or (address != '' and not valid_tcp_address(address)):
            return None
        return (os.path.normcase(os.path.abspath(hdc)), address,
                os.environ.get('OHOS_HDC_SERVER_PORT') or '')

    def capture_current_friend_profile(self):
        from friend_profile_regions import read_manual_profile
        from diagnostics import save_diagnostic

        def capture_pair(device, frames, timing, expected=None, size=None):
            frames.clear()
            target = device.device
            fingerprint = device.device_fingerprint()
            if not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', fingerprint):
                raise FarmStopped('未取得可验证的手机身份，请检查连接后重试。')
            if expected is not None and fingerprint != expected:
                raise FarmStopped('同一 TCP 地址的手机身份已变化，未录入资料。请先检查连接。')
            start = time.perf_counter()
            first = device.screenshot('manual_profile_first', timeout_for=lambda _: 15)
            frames.append(first)
            timing.append(('第一张图',time.perf_counter()-start))
            if size is not None and first.size != size:
                raise RuntimeError('手机截图尺寸已变化。')
            if device.device != target:
                raise FarmStopped('连接的手机已变化，未录入资料。')
            start = time.perf_counter()
            fresh = device.screenshot('manual_profile_fresh', timeout_for=lambda _: 15)
            if fresh is not first:
                frames.append(fresh)
            timing.append(('第二张图',time.perf_counter()-start))
            if first is fresh:
                raise FarmStopped('未能在两张截图确认同一个完整 ID；请保持好友资料页打开，必要时先框选资料识别区域。')
            if first.size != fresh.size or device.device != target or device.device_fingerprint() != fingerprint:
                raise FarmStopped('手机或截图尺寸已变化，未录入资料。')
            return target, fingerprint, first, fresh

        def read_current(device, frames, timing):
            def connect():
                start = time.perf_counter()
                try:
                    device.connect(verify_screenshot=False)
                finally:
                    timing.append(('连接检查',time.perf_counter()-start))
            def pair(*args):
                return capture_pair(device,frames,timing,*args)

            key = App.manual_profile_connection_key(device)
            cached = getattr(self, '_manual_profile_connection', None)
            newly_connected = False
            if device.device is not None:
                target, fingerprint, first, fresh = pair()
            elif key is not None and cached is not None and cached[0] == key:
                _, device.device, expected, device.screen_size = cached
                try:
                    if not key[1]:
                        start = time.perf_counter()
                        try:
                            listed = device.command('list','targets',timeout=4)
                        finally:
                            timing.append(('自动发现核对',time.perf_counter()-start))
                        targets = [line.strip() for line in listed.splitlines()
                                   if line.strip() and '[Empty]' not in line]
                        if targets != [device.device]:
                            raise RuntimeError('自动发现的目标列表已变化。')
                    target, fingerprint, first, fresh = pair(expected,device.screen_size)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    self._manual_profile_connection = None
                    self.log('手动录入：连接复用未通过，重新检查连接并重新取两张资料图。')
                    connect()
                    newly_connected = True
                    target, fingerprint, first, fresh = pair(expected)
                else:
                    route = 'TCP 连接' if key[1] else '自动发现设备'
                    self.log(f'手动录入：复用已验证的{route}，首张资料图兼作验证。')
            else:
                connect()
                newly_connected = True
                target, fingerprint, first, fresh = pair()
            if newly_connected and device.address and device.on_connected:
                device.on_connected(device.address)
            if key is not None and (not key[1] or target == key[1]):
                self._manual_profile_connection = (key, target, fingerprint, first.size)
            start = time.perf_counter()
            try:
                result = read_manual_profile(first, fresh, device.recognize_private,
                                             data=DATA, fingerprint=fingerprint)
            finally:
                timing.append(('资料识别',time.perf_counter()-start))
            if not isinstance(result.account, str) or not re.fullmatch(r'[0-9]{10}', result.account):
                raise FarmStopped('未能在两张截图确认同一个完整 ID；请保持好友资料页打开，必要时先框选资料识别区域。')
            if device.device != target or device.device_fingerprint() != fingerprint:
                self._manual_profile_connection = None
                raise FarmStopped('连接的手机已变化，未录入资料。')
            store = HighFriendList(DATA)
            previous = dict(store.entries()).get(result.account)
            changed = store.upsert(result.account, result.name, preserve_name=True, keep_existing_name=True)
            if previous is None:
                status = '已新增到高阶好友名单。' + ('名称未确认，已留空。' if not result.name else '')
            elif changed:
                status = '名单已有该 ID，已补充名称，未重复添加。'
            else:
                status = '名单已有该 ID，保留原名称，未重复添加。'
            self.log('手动录入好友资料：' + status + '可在「管理高阶好友名单」查看。')

        def work(device):
            frames, timing = [], []
            try:
                read_current(device,frames,timing)
            except Exception:
                if not frames:
                    self.log('手动录入失败：还没取得资料截图，无图可保存。')
                for i,image in enumerate(frames,1):
                    try:
                        path = save_diagnostic(image,DATA,f'manual_profile_frame_{i}').resolve()
                        self.log(f'手动录入诊断图（第 {i} 张）：{path}')
                    except (OSError,ValueError) as exc:
                        self.log(f'手动录入诊断图保存失败：{exc}')
                raise
            finally:
                if timing:
                    self.log('手动录入耗时｜' + '，'.join(f'{stage} {seconds:.2f} 秒' for stage,seconds in timing))
        prepare = ('请确认手机当前仍是要录入的好友个人资料页，完整显示星空专属 ID。'
                   '本次只读取资料，不点击或退出页面。') if self.garden_control is not None else None
        return self.launch_garden_tool('录入当前好友资料', work, seconds=45, prepare=prepare,
                                       connect_standalone=False)

    def capture_profile_regions(self):
        from friend_profile_ocr import profile_page
        def work(device):
            fingerprint = device.device_fingerprint()
            if not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', fingerprint):
                raise FarmStopped('未取得可验证的手机身份，请检查连接后重试。')
            image = device.screenshot('profile_regions_preview', timeout_for=lambda _: 15)
            if device.device_fingerprint() != fingerprint:
                raise FarmStopped('连接的手机已变化，请重新框选。')
            if profile_page(image, device.recognize_private) is None:
                raise FarmStopped('未确认个人资料页。请先在手机打开好友的个人资料，让标题和星空专属 ID 完整显示。')
            self.events.put(('profile_regions_picker', (image, fingerprint, device.device)))
        return self.launch_garden_tool('框选资料识别区域', work, seconds=25,
            prepare='在手机手动打开好友个人资料，显示完整的星空专属 ID。本操作只截图，不采集、不自动退出资料页。框选期间若自动任务会切换页面，请先暂停种植和好友采集。')

    def save_profile_regions(self, image, fingerprint, target, id_box, name_box, window=None, *, clear=False):
        from friend_profile_ocr import profile_page
        from friend_profile_regions import ProfileRegions
        def work(device):
            if not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', fingerprint):
                raise FarmStopped('校准来源缺少可验证的手机身份，请重新框选。')
            if device.device != target or device.device_fingerprint() != fingerprint:
                raise FarmStopped('连接的手机已变化，请重新获取资料页截图。')
            fresh = device.screenshot('profile_regions_confirm', timeout_for=lambda _: 15)
            if fresh.size != image.size or device.device_fingerprint() != fingerprint:
                raise FarmStopped('手机或截图尺寸已变化，请重新框选。')
            store = ProfileRegions(DATA)
            if clear:
                store.clear(fingerprint, image.size)
            else:
                if profile_page(fresh, device.recognize_private) is None:
                    raise FarmStopped('当前不再是已确认的个人资料页，请重新打开后保存。')
                store.save(fingerprint, image, device.recognize_private, id_box, name_box)
            self.events.put(('profile_regions_saved', (window, clear)))
        return self.launch_garden_tool('清除资料识别区域' if clear else '保存资料识别区域', work, seconds=25)

    def show_profile_regions_picker(self, image, fingerprint, target):
        window = self.dialog_window('框选资料识别区域', transient=True)
        ttk.Label(window, text='先框完整的 10 位 ID 数字，不含标签和复制按钮；用户名可选。\n保存时请保持手机资料页打开；自动任务会切页时先暂停种植和采集。\n只保存本机、当前手机的区域配置，不保存这张截图。',
                  wraplength=560).pack(padx=10, pady=5)
        mode = tk.StringVar(master=window, value='id')
        bar = ttk.Frame(window); bar.pack(fill='x', padx=10)
        ttk.Radiobutton(bar, text='ID 数字（必选）', variable=mode, value='id').pack(side='left')
        ttk.Radiobutton(bar, text='用户名（可选）', variable=mode, value='name').pack(side='left')
        preview = image.copy()
        preview.thumbnail((600, max(260, window.winfo_screenheight()-260)), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(preview, master=window)
        canvas = tk.Canvas(window, width=preview.width, height=preview.height, cursor='crosshair', highlightthickness=0)
        canvas.pack(padx=10); canvas.image = photo
        canvas.create_image(0, 0, image=photo, anchor='nw')
        boxes, drag = {}, []
        status = tk.StringVar(master=window, value='请拖动框选 ID 的全部数字。')
        ttk.Label(window, textvariable=status).pack(padx=10, pady=4)
        def draw():
            canvas.delete('regions')
            for key, box in boxes.items():
                coords = tuple(v*(preview.width/image.width if i%2 == 0 else preview.height/image.height)
                               for i,v in enumerate(box))
                canvas.create_rectangle(*coords, outline='#49e6a1' if key == 'id' else '#ffce65', width=2, tags='regions')
            status.set('ID 已框选；可选框用户名，或直接保存。' if 'id' in boxes else '请拖动框选 ID 的全部数字。')
            save.configure(state='normal' if 'id' in boxes else 'disabled')
        def point(e):
            return max(0,min(preview.width,e.x)), max(0,min(preview.height,e.y))
        def begin(e):
            drag[:] = [mode.get(), point(e)]
        def move(e):
            if not drag: return
            key,(x,y) = drag; a,b = point(e)
            box = (round(min(x,a)*image.width/preview.width), round(min(y,b)*image.height/preview.height),
                   round(max(x,a)*image.width/preview.width), round(max(y,b)*image.height/preview.height))
            if box[2]-box[0] >= 8 and box[3]-box[1] >= 8:
                boxes[key] = box
            else:
                boxes.pop(key, None)
            draw()
        def release(e):
            move(e); drag.clear()
        def clear_name():
            boxes.pop('name',None); draw()
        def persist():
            if 'id' in boxes:
                self.save_profile_regions(image, fingerprint, target, boxes['id'], boxes.get('name'), window)
        def remove():
            if messagebox.askyesno('清除资料区域', '清除这台手机当前尺寸的资料区域？之后恢复自动识别，好友名单不变。', parent=window):
                self.save_profile_regions(image, fingerprint, target, None, None, window, clear=True)
        canvas.bind('<ButtonPress-1>', begin); canvas.bind('<B1-Motion>', move); canvas.bind('<ButtonRelease-1>', release)
        buttons = ttk.Frame(window); buttons.pack(pady=6)
        save = ttk.Button(buttons, text='保存区域', command=persist, state='disabled'); save.pack(side='left', padx=3)
        ttk.Button(buttons, text='不识别用户名', command=clear_name).pack(side='left', padx=3)
        ttk.Button(buttons, text='清除此设备校准', command=remove).pack(side='left', padx=3)
        ttk.Button(buttons, text='取消', command=window.destroy).pack(side='left', padx=3)

    def capture_high_planet(self):
        from types import SimpleNamespace
        from friend_harvest import FriendHarvester
        def work(device):
            image = device.screenshot('planet_preview', timeout_for=lambda _: 15)
            helper = FriendHarvester(SimpleNamespace(device=device, data=DATA, log=self.log,
                                                   vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
            frame = helper.image_frame(image)
            helper.require_return_home(frame)
            if helper.match(frame, 'large_scissors')[0] >= .80:
                raise FarmStopped('请关闭好友花园中的弹层再框选。')
            self.events.put(('high_planet_picker', (image, (device.device, image.size))))
        self.launch_garden_tool('框选星球样式', work, return_from='好友花园',
                                prepare='请打开目标好友的花园，关闭资料卡和其他弹层，让星球完整显示。')

    def show_high_planet_picker(self, image, source):
        from friend_harvest import SIZE
        window = self.dialog_window('框选星球样式', transient=True)
        ttk.Label(window, text='拖动框紧贴星球本体，不包含昵称、头像或按钮。').pack(padx=10, pady=5)
        norm = image.resize(SIZE, Image.Resampling.LANCZOS)
        preview = norm.copy()
        preview.thumbnail((600, max(300, window.winfo_screenheight()-190)), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(preview, master=window)
        canvas = tk.Canvas(window, width=preview.width, height=preview.height, cursor='crosshair', highlightthickness=0)
        canvas.pack(); canvas.image = photo
        canvas.create_image(0, 0, image=photo, anchor='nw')
        points = []
        def xy(e):
            return min(preview.width, max(0, e.x)), min(preview.height, max(0, e.y))
        def begin(e):
            points[:] = [xy(e), xy(e)]
            canvas.delete('selection')
        def drag(e):
            if not points: return
            points[1] = xy(e)
            canvas.delete('selection')
            canvas.create_rectangle(*points[0], *points[1], outline='lime', width=2, tags='selection')
        def save():
            if len(points) != 2: return
            (x1, y1), (x2, y2) = points
            box = (round(min(x1,x2)*norm.width/preview.width), round(min(y1,y2)*norm.height/preview.height),
                   round(max(x1,x2)*norm.width/preview.width), round(max(y1,y2)*norm.height/preview.height))
            try:
                with self.save_garden_selection(source):
                    HighFriendList(DATA).add_planet_sample(norm.crop(box))
            except (OSError, RuntimeError, ValueError, FarmStopped) as exc:
                messagebox.showerror('未保存样式', str(exc), parent=window); return
            self.log('已保存高阶好友星球样式。')
            window.destroy()
        canvas.bind('<ButtonPress-1>', begin); canvas.bind('<B1-Motion>', drag); canvas.bind('<ButtonRelease-1>', drag)
        ttk.Button(window, text='确认并保存框选样式', command=save).pack(pady=6)

    def capture_friend_region(self):
        from types import SimpleNamespace
        from friend_harvest import FriendHarvester, friend_fallback_region

        def work(device):
            image = device.screenshot('friend_region_preview')
            helper = FriendHarvester(SimpleNamespace(device=device, data=DATA, log=self.log,
                                                   vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
            frame = helper.image_frame(image)
            _, home = helper.require_return_home(frame)
            if helper.match(frame, 'large_scissors')[0] >= .80:
                raise FarmStopped('请打开好友花园并关闭弹层，再框选识别范围。')
            positions = helper.region_positions()
            initial, _ = helper.region_selection(frame)
            default, _ = helper.region_selection(frame, default=True)
            markers = helper.scan_markers(frame, friend_fallback_region(initial))
            self.events.put(('friend_region_picker', (image, helper, frame, home, positions, initial, default, markers,
                                                      (device.device, image.size))))
        self.launch_garden_tool('框选识别范围', work, return_from='好友花园',
                                prepare='在手机打开好友花园，关闭弹层，让花圃和「回家」按钮完整显示。')

    def show_friend_region_picker(self, image, helper, frame, home, positions, initial, default, markers, source=None):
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
                with self.save_garden_selection(source):
                    positions.reload()
                    if restored:
                        positions.save(replace=True)
                    else:
                        helper.save_region(positions, frame, box, home)
            except (OSError, RuntimeError, ValueError, FarmStopped) as exc:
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

    def add_friend_crop(self):
        name = simpledialog.askstring('新增采集作物', '输入新品种名称。随后在好友花园截图中选一株带小剪刀的成熟作物。',
                                      parent=self.root)
        if name is None:
            return
        try:
            crop = named_friend_crop(name.strip())
            if any(existing.casefold() == crop.casefold() for existing in self.friend_crop_choices()):
                raise ValueError('该品种已在列表中。选中该品种即可重新录入样本。')
        except ValueError as exc:
            messagebox.showerror('无法新增采集作物', str(exc))
            return
        self.capture_friend_crop(crop, new=True)

    def capture_friend_probe(self):
        if self.farm_friend_crop.get() == ALL_FRIEND_CROPS:
            messagebox.showinfo('请选择作物', '请选定需要预筛的采集品种。')
        elif self.check_friend_crop_sample():
            self.capture_friend_crop(probe=True)

    def capture_friend_growth(self):
        from types import SimpleNamespace
        from friend_harvest import FriendHarvester, WIDE_SCISSORS_REGION
        crop = self.farm_friend_crop.get()
        if crop == ALL_FRIEND_CROPS or not friend_crop_sample_path(DATA, crop).is_file():
            messagebox.showinfo('录入成长期样本', '请先选择作物并录入它的成熟样本。成长期样本会绑定在该作物下。')
            return

        def work(device):
            helper = FriendHarvester(SimpleNamespace(device=device, data=DATA, log=self.log,
                                     vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
            image = device.screenshot('friend_growth_sample')
            frame = helper.image_frame(image)
            helper.require_return_home(frame)
            if helper.match(frame, 'large_scissors')[0] >= .80:
                raise FarmStopped('请先关闭好友花园的剪刀弹层。')
            x, y, right, bottom = WIDE_SCISSORS_REGION
            preview = Image.fromarray(frame[y:bottom, x:right, ::-1])
            self.events.put(('friend_growth_picker', (preview, crop, (device.device, image.size))))

        self.launch_garden_tool('录入成长期样本', work, return_from='好友花园',
                                prepare='在好友花园打开目标作物的成长期画面。不要选幼苗或已成熟作物。')

    def show_friend_growth_picker(self, image, crop, source):
        from high_friend_growth import save_growth_sample
        window = self.dialog_window('录入成长期样本')
        ttk.Label(window, text=f'绑定作物：{crop}。拖框选一株成长期作物最有辨识度的部分，不含土地、其他植株或剪刀。',
                  wraplength=580).pack(padx=8, pady=6)
        preview = image.copy()
        preview.thumbnail((630, max(250, window.winfo_screenheight()-180)), Image.Resampling.LANCZOS)
        canvas = tk.Canvas(window, width=preview.width, height=preview.height, cursor='crosshair', highlightthickness=0)
        photo = ImageTk.PhotoImage(preview, master=window)
        canvas.image = photo
        canvas.create_image(0, 0, image=photo, anchor='nw')
        canvas.pack(padx=8)
        points = []
        def begin(event):
            points[:] = [event.x, event.y, event.x, event.y]
        def update(event):
            if not points:
                return
            points[2:] = [event.x, event.y]
            canvas.delete('growth_box')
            canvas.create_rectangle(*points, outline='#49e6a1', width=2, tags='growth_box')
        def save():
            if not points:
                return
            x1, x2 = sorted(max(0, min(preview.width, p)) for p in points[::2])
            y1, y2 = sorted(max(0, min(preview.height, p)) for p in points[1::2])
            box = (round(x1*image.width/preview.width), round(y1*image.height/preview.height),
                   round(x2*image.width/preview.width), round(y2*image.height/preview.height))
            try:
                with self.save_garden_selection(source):
                    save_growth_sample(DATA, crop, image.crop(box))
            except (OSError, RuntimeError, ValueError, FarmStopped) as exc:
                messagebox.showerror('保存成长期样本失败', str(exc), parent=window)
                return
            self.log(f'已绑定「{crop}」成长期样本，仅用于高阶好友复访，不作为采集凭证。')
            window.destroy()
        canvas.bind('<ButtonPress-1>', begin)
        canvas.bind('<B1-Motion>', update)
        canvas.bind('<ButtonRelease-1>', update)
        ttk.Button(window, text='保存成长期样本', command=save).pack(pady=7)

    def capture_friend_crop(self, crop=None, *, new=False, probe=False):
        from types import SimpleNamespace
        from friend_harvest import SIZE, SMALL_SCISSORS_REGION, WIDE_SCISSORS_REGION, FriendHarvester
        if crop is None:
            crop = self.farm_friend_crop.get()
        if crop == ALL_FRIEND_CROPS:
            messagebox.showinfo('请选择作物', '请先选择一个品种，或点击「新增采集作物」。')
            return

        def work(device):
            helper = FriendHarvester(SimpleNamespace(device=device, data=DATA, log=self.log,
                                                   vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
            started = time.perf_counter()
            image = device.screenshot('friend_crop_sample')
            frame = helper.image_frame(image)
            self.log(f'好友作物录入诊断｜目标：{crop}｜截图 {image.width}×{image.height}，'
                     f'归一化 {SIZE[0]}×{SIZE[1]}，取图及归一化 {(time.perf_counter() - started) * 1000:.0f} 毫秒。')
            overlay_score, _ = helper.match(frame, 'large_scissors')
            overlay_result = '检测到' if overlay_score >= .80 else '未检测到'
            self.log(f'好友作物录入诊断｜大剪刀弹层：{overlay_result}（{overlay_score:.3f}，阈值 0.80）。')
            if overlay_score >= .80:
                helper.harvest_diagnostic(frame,'friend_crop_scissors_overlay')
                raise FarmStopped('大剪刀弹层遮住了好友花园。请先关闭大剪刀，保留地块上的小剪刀，再录入成熟作物。')
            home_score, home = helper.require_return_home(frame)
            self.log(f'好友作物录入诊断｜回家按钮：{home_score:.3f}，中心 {home}（阈值 0.84）。')
            probe_context = None
            if probe:
                positions = helper.probe_positions()
                calibration = helper.probe_calibration(frame)
                if positions is None or calibration is None:
                    raise FarmStopped('无法确认预筛所需的花圃下沿。请打开花圃完整可见的好友花园，关闭弹层后重新设置预筛位置。')
                probe_context = positions, calibration
            started = time.perf_counter()
            region = WIDE_SCISSORS_REGION if probe else SMALL_SCISSORS_REGION
            markers = helper.scan_markers(frame, region)
            samples = [sample for marker in markers
                       if (sample := helper.crop_patch(frame, marker, markers)) is not None]
            self.log(f'好友作物录入诊断｜小剪刀扫描范围 {region}（归一化坐标），'
                     f'识别到 {len(markers)} 个，可用取样框 {len(samples)} 个，'
                     f'因遮挡或越界排除 {len(markers) - len(samples)} 个，'
                     f'耗时 {(time.perf_counter() - started) * 1000:.0f} 毫秒。')
            if not samples:
                raise FarmStopped('没有找到未遮挡的可采作物。请换一个有目标作物和小剪刀的好友花园。')
            self.events.put(('friend_crop_picker', (image, crop, samples, new, probe_context,
                                                 (device.device, image.size))))
        title = '设置预筛位置' if probe else '新增采集作物' if new else '录入成熟作物样本'
        self.launch_garden_tool(title, work, return_from='好友花园',
                                prepare='在手机打开好友花园，关闭弹层，让目标作物和小剪刀清晰可见。')

    def show_friend_crop_picker(self, image, crop, samples, new=False, probe_context=None, source=None):
        from PIL import ImageDraw
        from friend_harvest import SIZE
        half_width, half_height = 20, 16
        default_top, default_bottom = 510, 1100
        top = max(0, min(default_top, min((y - half_height for (_, y), _ in samples), default=default_top)))
        bottom = min(SIZE[1], max(default_bottom,
                                  max((y + half_height + 1 for (_, y), _ in samples), default=default_bottom)))
        canvas = image.resize(SIZE, Image.Resampling.LANCZOS).crop((0, top, SIZE[0], bottom))
        draw = ImageDraw.Draw(canvas)
        for (x, y), _ in samples:
            draw.rectangle((x-half_width, y-top-half_height, x+half_width, y-top+half_height),
                           outline='#70ffe0', width=2)
        window = self.dialog_window('设置预筛位置' if probe_context else '录入好友成熟作物样本')
        preview_width, preview_height = canvas.size
        if top != default_top or bottom != default_bottom:
            canvas.thumbnail((preview_width, max(280, window.winfo_screenheight() - 145)), Image.Resampling.LANCZOS)
        x_scale, y_scale = preview_width / canvas.width, preview_height / canvas.height

        def show_example():
            try:
                with Image.open(ROOT / 'docs' / 'friend-crop-selection-example.png') as image:
                    example_photo = ImageTk.PhotoImage(image, master=window)
            except OSError:
                messagebox.showerror('无法打开选株示例', '请检查安装包是否已完整解压。', parent=window)
                return
            example = tk.Toplevel(window)
            example.title('怎样选一株成熟作物')
            example.transient(window)
            picture = ttk.Label(example, image=example_photo)
            picture.image = example_photo
            picture.pack(padx=8, pady=8)
            ttk.Button(example, text='返回选株', command=example.destroy).pack(pady=(0, 8))

        instructions = ttk.Frame(window)
        instructions.pack(fill='x', padx=10, pady=8)
        text = f'找到带小剪刀的「{crop}」，点击花朵上的绿色框。'
        if probe_context:
            text += '这次保存的是该地块的位置，预筛会使用已录入的作物样本。'
        prompt = ttk.Label(instructions, text=text, wraplength=460)
        prompt.pack(side='left', fill='x', expand=True)
        ttk.Button(instructions, text='查看选株示例', command=show_example).pack(side='right', padx=(8, 0))
        photo = ImageTk.PhotoImage(canvas, master=window)
        preview = ttk.Label(window, image=photo, cursor='crosshair'); preview.image = photo; preview.pack()

        def choose(event):
            click_x, click_y = event.x * x_scale, event.y * y_scale + top
            hits = [(x, y, patch) for (x, y), patch in samples
                    if abs(click_x-x) <= half_width and abs(click_y-y) <= half_height]
            if len(hits) != 1:
                return
            x, y, selected = hits[0]
            if probe_context:
                positions, (wide, (dx, dy)) = probe_context
                try:
                    with self.save_garden_selection(source):
                        positions.reload()
                        positions.save(**{crop: (x - dx, y - dy, int(wide))})
                except (OSError, RuntimeError, ValueError, FarmStopped) as exc:
                    messagebox.showerror('保存预筛位置失败', str(exc), parent=window)
                    return
                self.log(f'{positions.context}已保存「{crop}」的预筛位置。启用「固定一株预筛」后生效。')
                window.destroy()
                return
            patch = selected[2:-2, 2:-2, ::-1]
            path = friend_crop_sample_path(DATA, crop)
            try:
                with self.save_garden_selection(source):
                    if new and (path.exists() or any(name.casefold() == crop.casefold()
                                                      for name in friend_crop_choices(DATA))):
                        raise ValueError('该品种已有样本，请从列表选中后重新录入。')
                    save_device_seed(Image.fromarray(patch), path)
            except (OSError, RuntimeError, ValueError, FarmStopped) as exc:
                messagebox.showerror('保存样本失败', str(exc), parent=window)
                return
            if new:
                self.farm_friend_crop.set(crop)
                self.refresh_friend_crop_choices()
                self.save_farm_preference('friend_crop')
            self.log(f'已保存「{crop}」好友成熟作物样本。')
            window.destroy()
        preview.bind('<Button-1>', choose)

    def redetect_farm_grid(self, *, title='重新检测地块'):
        use_model = self.farm_local_seedbar_model.get()
        model_diagnostics = self.farm_local_model_diagnostics.get()
        auto_open = self.farm_auto_open.get()
        control = self.garden_control

        def work(device):
            stop = device.manual_window or self.stop
            runner = FarmRunner(device, ROOT / 'assets' / 'farm', DATA, '检测', 1,
                                ROOT / 'assets' / 'farm' / 'yellow.png', stop, self.log,
                                auto_open=auto_open and device.manual_window is None,
                                local_model_diagnostics=model_diagnostics)

            def ask_on_ui(kind, payload):
                answered = threading.Event()
                selected = []
                self.events.put((kind, (payload, stop, answered, selected)))
                while not stop.is_set() and not answered.wait(.2):
                    pass
                return selected[0] if selected and not stop.is_set() else None

            try:
                image = runner.screenshot()
                if auto_open and device.manual_window is None and not runner.vision.is_garden_frame(runner.vision.bgr(image)):
                    try:
                        image = runner.prepare_garden()
                    except GardenPositionUnavailable:
                        image = runner.screenshot()
                runner.require_calibration_frame(image)
                try:
                    runner.vision.board_position(image, force=True)
                except GardenPositionUnavailable:
                    saved = runner.calibrate_decorated_board(
                        image, use_model, lambda previews: ask_on_ui('farm_grid_preview', previews),
                        choose_outline=lambda screenshot: ask_on_ui('farm_grid_outline', screenshot),
                        choose_corners=lambda screenshot: ask_on_ui('farm_grid_corners', screenshot), fallback=True)
                else:
                    runner.detect_daily_grid(image, force=True)
                    saved = True
                if saved and control is not None and self.garden_control is control:
                    control.farm_calibration_confirmed.set()
                    control.wake.set()
                return saved
            except Exception as exc:
                runner.diagnostic(str(exc))
                raise

        self.launch_garden_tool(title, work, seconds=105 if use_model else 45, repair_garden=True,
                                prepare='在手机打开自己的花园，关闭遮挡地块的面板。')

    def show_farm_grid_outline(self, image, stop, answered, selected):
        if stop.is_set():
            answered.set()
            return
        window = self.dialog_window('框选整片花园地块', transient=True)
        ttk.Label(window, text='拖一个矩形框住整片地块的外缘，不用逐格框选。框选只用来缩小候选，下一步仍要确认编号。',
                  wraplength=480).pack(padx=12, pady=8)
        preview = image.copy()
        preview.thumbnail((500, max(260, min(680, window.winfo_screenheight() - 240))), Image.Resampling.LANCZOS)
        width, height = preview.size
        canvas = tk.Canvas(window, width=width, height=height, highlightthickness=0)
        canvas.image = ImageTk.PhotoImage(preview, master=window)
        canvas.create_image(0, 0, anchor='nw', image=canvas.image)
        canvas.pack(padx=12)
        start = None
        box = None

        def close(use_box=False):
            if use_box and box is not None and not stop.is_set():
                selected.append(tuple(round(value * image.size[i % 2] / preview.size[i % 2])
                                      for i, value in enumerate(box)))
            answered.set()
            window.destroy()

        row = ttk.Frame(window)
        row.pack(pady=10)
        use = ttk.Button(row, text='查看编号预览', state='disabled', command=lambda: close(True))
        use.pack(side='left', padx=6)
        ttk.Button(row, text='跳过框选', command=close).pack(side='left', padx=6)

        def point(event):
            return min(width, max(0, event.x)), min(height, max(0, event.y))

        def begin(event):
            nonlocal start, box
            start, box = point(event), None
            canvas.delete('outline')
            use.configure(state='disabled')

        def drag(event):
            nonlocal box
            if start is None:
                return
            x, y = point(event)
            left, right = sorted((start[0], x))
            top, bottom = sorted((start[1], y))
            canvas.delete('outline')
            canvas.create_rectangle(left, top, right, bottom, outline='#ffdc49', width=3, tags='outline')
            box = (left, top, right, bottom) if right-left >= width*.15 and bottom-top >= height*.05 else None
            use.configure(state='normal' if box else 'disabled')

        def check_expired():
            if stop.is_set():
                close()
            else:
                window.after(300, check_expired)

        canvas.bind('<Button-1>', begin)
        canvas.bind('<B1-Motion>', drag)
        canvas.bind('<ButtonRelease-1>', drag)
        window.protocol('WM_DELETE_WINDOW', close)
        window.after(300, check_expired)

    def show_farm_grid_corners(self, image, stop, answered, selected):
        if stop.is_set():
            answered.set()
            return
        window = self.dialog_window('手动标记四角地块中心', transient=True)
        names = ('最上方', '最右侧', '最下方', '最左侧')
        ttk.Label(window, text='在电脑截图上按「上 → 右 → 下 → 左」点击四个角落地块的土面中心。'
                               '有作物时标在根部，不点花顶或底座外边；底座贴边不影响校准。',
                  wraplength=470).pack(padx=12, pady=6)
        prompt = ttk.Label(window, text='')
        prompt.pack(pady=(0, 6))
        preview = image.copy()
        preview.thumbnail((560, max(240, min(705, window.winfo_screenheight()-220))), Image.Resampling.LANCZOS)
        width, height = preview.size
        canvas = tk.Canvas(window, width=width, height=height, highlightthickness=0)
        canvas.image = ImageTk.PhotoImage(preview, master=window)
        canvas.create_image(0, 0, anchor='nw', image=canvas.image)
        canvas.pack(padx=12)
        points = []
        row = ttk.Frame(window)
        row.pack(pady=10)

        def close(use_points=False):
            if use_points and len(points) == 4 and not stop.is_set():
                selected.append(tuple((min(image.width-1, round(x*image.width/width)),
                                       min(image.height-1, round(y*image.height/height))) for x, y in points))
            answered.set()
            window.destroy()

        use = ttk.Button(row, text='查看编号预览', command=lambda: close(True))
        use.pack(side='left', padx=5)
        def undo_point():
            if points:
                points.pop()
                redraw()

        undo = ttk.Button(row, text='撤销上一步', command=undo_point)
        undo.pack(side='left', padx=5)
        ttk.Button(row, text='取消', command=close).pack(side='left', padx=5)

        def redraw():
            canvas.delete('corners')
            for i, (x, y) in enumerate(points, 1):
                canvas.create_oval(x-8, y-8, x+8, y+8, outline='#ffdc49', width=2, tags='corners')
                canvas.create_text(x, max(9, y-17), text=str(i), fill='#ffdc49', tags='corners')
            prompt.configure(text=(f'第 {len(points)+1}/4 步：点击{names[len(points)]}地块的中心'
                                   if len(points) < 4 else '已标选四角；下一步请核对每块地的编号。'))
            use.configure(state='normal' if len(points) == 4 else 'disabled')
            undo.configure(state='normal' if points else 'disabled')

        def select(event):
            if len(points) < 4 and 0 <= event.x < width and 0 <= event.y < height and not stop.is_set():
                points.append((event.x, event.y))
                redraw()

        def check_expired():
            if stop.is_set():
                close()
            else:
                window.after(300, check_expired)

        redraw()
        canvas.bind('<Button-1>', select)
        window.protocol('WM_DELETE_WINDOW', close)
        window.after(300, check_expired)

    def show_farm_grid_preview(self, previews, stop, answered, selected):
        if stop.is_set():
            answered.set()
            return
        window = self.dialog_window('确认花园地块位置', transient=True)
        ttk.Label(window, text='请核对编号是否都在对应的地块内。确认前请保持手机花园视角不动。',
                  wraplength=520).pack(padx=12, pady=8)
        canvas = ttk.Label(window)
        canvas.pack(padx=12)
        choice = tk.IntVar(window, value=1)
        candidate_note = ttk.Label(window, wraplength=520)
        candidate_note.pack(padx=12, pady=(4, 0))

        def update_preview(*_):
            image = previews[choice.get() - 1].copy()
            candidate_note.configure(text=(
                '旧校准候选（同机历史记录，已用当前画面复核；确认后才保存）。'
                if image.info.get('legacy_outfit') else '按当前画面生成的网格候选。'
            ))
            image.thumbnail((600, max(280, min(680, window.winfo_screenheight() - 240))),
                            Image.Resampling.LANCZOS)
            canvas.image = ImageTk.PhotoImage(image)
            canvas.configure(image=canvas.image)

        if len(previews) > 1:
            selector = ttk.Combobox(window, textvariable=choice, state='readonly',
                                    values=list(range(1, len(previews) + 1)), width=8)
            selector.pack(pady=6)
            selector.bind('<<ComboboxSelected>>', update_preview)
        update_preview()

        def close(save):
            if save and not stop.is_set():
                selected.append(choice.get() - 1)
            answered.set()
            window.destroy()

        def check_expired():
            if stop.is_set():
                close(False)
            else:
                window.after(300, check_expired)

        row = ttk.Frame(window)
        row.pack(pady=10)
        ttk.Button(row, text='确认并复核', command=lambda: close(True)).pack(side='left', padx=6)
        ttk.Button(row, text='取消', command=lambda: close(False)).pack(side='left', padx=6)
        window.protocol('WM_DELETE_WINDOW', lambda: close(False))
        window.after(300, check_expired)

    def show_farm_crop_picker(self, image, crop, bar, path=None, source=None):
        window = self.dialog_window('点击要循环种植的作物图标')
        left, top, right, bottom = bar
        ratio = (bottom - top) / 130
        window.geometry(f'{right - left + 30}x240')
        ttk.Label(window, text=f'请点击“{crop}”图标的中心，避开下方的数量。').pack(pady=8)
        virtual = image.resize(VIRTUAL, Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(virtual.crop(bar), master=window)
        label = ttk.Label(window, image=photo); label.image = photo; label.pack()
        def choose(event):
            x, y = event.x + left, event.y + top
            if not 45 * ratio <= event.y <= 90 * ratio:
                messagebox.showinfo('提示', '请点击作物图片的中心，不要点击数量。', parent=window); return
            try:
                with self.save_garden_selection(source):
                    save_template(virtual, DATA, crop, x, y, bar=bar, path=path)
            except (OSError, RuntimeError, ValueError, FarmStopped) as exc:
                messagebox.showerror('无法采集图标', str(exc), parent=window); return
            if self.farm_crop.get() != crop:
                self.farm_crop.set(crop)
                self.farm_crop_changed()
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

    def start_screen_awake(self, device, target, wireless=None):
        if wireless is None:
            self.screen_awake.start(lambda: wake_selected_device(device, target))
            return

        def wake():
            if wireless.next_round is not None:
                raise ConnectionError('正在等待同一台手机通过无线重连验证')
            wake_selected_device(device, device.device)

        self.screen_awake.start(wake)

    def high_start_settings(self):
        value = self.farm_high_start_time.get().strip()
        if not value:
            self.farm_high_start_enabled.set(False)
            value = '03:00'
            self.farm_high_start_time.set(value)
        if self.farm_high_start_enabled.get():
            high_start_seconds(value)
        return {'high_start_time': value if self.farm_high_start_enabled.get() else '',
                'high_start_input': value}

    def save_farm_preference(self, key):
        """Save the edited field independently; never publish an invalid value."""
        crop = self.farm_crop.get()
        name = self.farm_custom_name.get().strip() if crop == CUSTOM else crop
        try:
            if key == 'click_interval_ms':
                value = int(self.farm_interval_ms.get().strip())
                if not 50 <= value <= 3000: raise ValueError('种植间隔须为 50～3000 毫秒的整数。')
                changes = {key: value}
            elif key == 'order_interval_ms':
                changes = {key: self.order_click_settings()}
            elif key == 'friend_interval_ms':
                changes = {key: self.friend_click_settings()}
            elif key == 'high_start_time':
                changes = self.high_start_settings()
            elif key == 'friend_refresh_interval_seconds':
                changes = self.friend_refresh_settings()
            elif key == 'friend_crop':
                value = self.farm_friend_crop.get()
                if value != ALL_FRIEND_CROPS:
                    friend_crop_sample_path(DATA, value)
                changes = {key: value}
            elif key in self.SWIPE_SETTINGS:
                changes = {key: self.swipe_speed_setting(key)}
            elif key == 'minutes':
                value = float(self.farm_minutes.get().strip())
                if not .1 <= value <= 1440: raise ValueError('成熟时间须为 0.1～1440 分钟。')
                changes = {key: value}
                if crop in self.farm_catalog:
                    changes['farm_catalog'] = {**self.farm_catalog, crop: value}
            elif key == 'crop':
                if crop not in self.farm_crop_choices(): return False
                changes = {key: crop, 'minutes': self.farm_minutes.get(), 'farm_catalog': self.farm_catalog,
                           'custom_name': self.farm_custom_name.get().strip() if crop == CUSTOM else ''}
                if self.farm_minutes.get().strip():
                    changes['minutes'] = float(self.farm_minutes.get())
            elif key == 'custom_name':
                changes = {key: self.farm_custom_name.get().strip()}
            else:
                choices = {
                    'orders_enabled': self.orders_enabled,
                    'device_batch': self.farm_device_batch,
                    'auto_open': self.farm_auto_open,
                    'grid_model_beta': self.farm_grid_model_beta,
                    'local_seedbar_model': self.farm_local_seedbar_model,
                    'local_model_diagnostics': self.farm_local_model_diagnostics,
                    'slow_mode': self.farm_slow_mode,
                    'scheduled': self.farm_schedule,
                    'burn_in_capture': self.farm_burn_in_capture,
                    'auto_recover': self.farm_auto_recover,
                    'friend_harvest': self.farm_friend_harvest,
                    'friend_harvest_high': self.farm_friend_harvest_high,
                    'friend_fast_mode': self.farm_friend_fast_mode,
                    'friend_high_record': self.farm_friend_high_record,
                    'friend_crop_probe': self.farm_friend_crop_probe,
                    'close_star_after_planting': self.farm_close_star,
                    'overlay_when_star_closed': self.farm_overlay_when_closed,
                }
                changes = {key: choices[key].get()}
                if key in ('friend_harvest','friend_harvest_high') and changes[key]:
                    other = 'friend_harvest_high' if key == 'friend_harvest' else 'friend_harvest'
                    changes[other] = False
                if key in ('friend_harvest', 'friend_harvest_high', 'close_star_after_planting', 'overlay_when_star_closed'):
                    changes.update(close_star_after_planting=self.farm_close_star.get(),
                                   overlay_when_star_closed=self.farm_close_star.get() and self.farm_overlay_when_closed.get())
        except ValueError as exc:
            if key == 'order_interval_ms':
                self.order_interval_ms.set(str(self.saved_order_interval))
            if key in self.SWIPE_SETTINGS or key in ('friend_refresh_interval_seconds', 'high_start_time', 'order_interval_ms'):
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
        if key == 'order_interval_ms':
            self.saved_order_interval = changes[key]
        if key == 'orders_enabled':
            self.refresh_order_status()
        if key in ('friend_harvest','friend_harvest_high'):
            for field,var in (('friend_harvest',self.farm_friend_harvest),
                              ('friend_harvest_high',self.farm_friend_harvest_high)):
                if field in changes and var.get() != changes[field]:
                    var.set(changes[field])
        if key == 'minutes':
            if 'farm_catalog' in changes:
                self.farm_catalog = changes['farm_catalog']
            self.update_farm_icon_status()
        control = self.garden_control
        if control is not None:
            live = dict(changes)
            if key != 'minutes': live.pop('minutes', None)
            control.configure_runtime(live, crop=crop, name=name)
        if key == 'local_model_diagnostics':
            status = '已保存。后续实际调用本地模型时生效。'
        elif self.scheduled_farm_running:
            status = '已保存。已启动或登记的 Windows 任务使用原有设置。'
        elif key in self.SWIPE_SETTINGS:
            status = '已保存。普通循环下次对应滑动生效，作物倒计时继续。'
        else:
            status = '已保存。' + self.FARM_TIMING.get(key, '下次启动任务时使用。')
        self.farm_settings_status.set(status)
        return True

    def start_high_friend_loop(self):
        self.start_friend_loop(mode='high')

    def check_high_friend_settings(self):
        try:
            if not HighFriendList(DATA).entries():
                messagebox.showinfo('名单为空', '请先添加要搜索的星空专属 ID。')
                return False
        except (OSError, ValueError) as exc:
            messagebox.showerror('高阶好友设置不可用', str(exc))
            return False
        if self.farm_friend_crop.get() == ALL_FRIEND_CROPS:
            messagebox.showinfo('请选择作物', '高阶好友搜索须指定一种要采集的作物。')
            return False
        return True

    def start_friend_loop(self, mode='normal'):
        if self.task_button_state('high_friends' if mode == 'high' else 'friends') != 'idle':
            messagebox.showinfo('好友采集运行中', '请先暂停当前好友采集，再切换模式。'); return
        if mode == 'high' and not self.check_high_friend_settings(): return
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
        if not self.save_farm_preference('friend_refresh_interval_seconds'): return
        if not self.save_farm_preference('friend_crop'): return
        if not self.check_friend_crop_sample(): return
        refresh_speed = self.swipe_speed_setting('friend_refresh_speed')
        already_running = self.running
        control = self.garden_control if already_running else GardenControl(self.stop)
        try:
            control.start_friends(interval, self.farm_auto_recover.get(), refresh_speed=refresh_speed,
                                  mode=mode, record_high=self.farm_friend_high_record.get(),
                                  crop=self.farm_friend_crop.get(), fast_mode=self.farm_friend_fast_mode.get(),
                                  crop_probe=self.farm_friend_crop_probe.get(),
                                  refresh_interval=self.friend_refresh_settings()['friend_refresh_interval_seconds'])
        except RuntimeError as exc:
            messagebox.showinfo('任务正在停止', str(exc)); return
        task = '搜索高阶好友并采集' if mode == 'high' else '好友采集'
        self.log(f'已启用{task}，采集作物：{self.farm_friend_crop.get()}，间隔 {interval} 毫秒。')
        if not already_running:
            self.garden_control = control
            self.launch_garden(control)

    def make_garden_orders(self, device, *, slow_mode=False, settings_provider=None, scroll_speed=ORDER_SCROLL_SPEED):
        assets = ROOT / 'assets'
        runner = FarmRunner(device, assets / 'farm', DATA, '订单', 1, assets / 'farm' / 'yellow.png',
                            self.stop, self.log, slow_mode=slow_mode, settings_provider=settings_provider)
        return GardenOrders(runner, assets / 'orders',
                            lambda status: self.events.put(('garden_orders', status)), scroll_speed=scroll_speed)

    def refresh_order_status(self):
        value = self.last_order_status
        if not self.orders_enabled.get():
            summary, _, detail = value.rpartition(' · ')
            if detail.startswith('下次检查') or detail.endswith('秒后复查'):
                value = summary
            value = '自动订单已关闭 · ' + value
        self.garden_order_status.set(value)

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
                assert_no_extreme_pending(DATA)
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
                                      settings_provider=control.runtime_settings)
                def make_friend():
                    interval = control.runtime_settings().get('friend_interval_ms', 100)
                    return FarmRunner(device, ROOT / 'assets' / 'farm', DATA, '好友采集', 1,
                                      ROOT / 'assets' / 'farm' / 'yellow.png', self.stop, self.log,
                                      friend_interval_ms=interval, settings_provider=control.runtime_settings)
                if not device.address and valid_tcp_address(target):
                    device.address = target
                    self.log(f'无线重连｜自动识别已连接的 TCP 目标 {target}')
                    self.events.put(('wireless_target_changed', ('', target)))
                wireless = None
                if device.address:
                    def reconnected(old, current):
                        self.sync_wol_connection(device.hdc, current, wireless.fingerprint, self.stop)
                        alerts.bind(device.hdc, current, connection_restored=True)
                        if old != current:
                            self.events.put(('wireless_target_changed', (old, current)))

                    wireless = WirelessGardenRecovery(device, control, lambda: load_tcp_history(self.tcp_history_path),
                                                       self.log, reconnected)
                    device.verified_fingerprint = wireless.fingerprint
                    self.sync_wol_connection(device.hdc, target, wireless.fingerprint, self.stop)
                    self.start_screen_awake(device, target, wireless)
                else:
                    self.start_screen_awake(device, target)
                def restore_reminder(target):
                    if not control.farm_enabled.is_set():
                        return
                    try:
                        if cancel_automatic_reminder(DATA, target, getattr(device, 'verified_fingerprint', None),
                                                     defer_if_busy=True):
                            self.log('原手机通信已恢复，已请求结束自动开启的外出收获提醒。')
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        self.log(f'撤销自动外出收获提醒失败：{exc}。可点击「结束外出模式」。')

                restore_reminder(target)

                def offline_reminder(target, minutes):
                    if not read_notification_preferences(DATA)['cloud']:
                        return
                    try:
                        job = arm_automatic_reminder(DATA, ROOT, target, minutes, self.log,
                                                     getattr(device, 'verified_fingerprint', None))
                        at = job.get('catch_up_at', job['trigger_at'])
                        due = datetime.fromtimestamp(at).strftime('%Y-%m-%d %H:%M:%S')
                        self.log(f'HDC 断线持续到业务检查前 10 秒，已自动开启外出收获提醒。首次触发预计 {due}。')
                    except HarvestMaturityUnconfirmed:
                        self.log('未开启自动外出收获提醒：没有这台手机已确认的成熟时间。设备恢复后先完成一次种植检查。')
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        self.log(f'自动开启外出收获提醒失败：{str(exc).rstrip("。！.!")}。请在设备在线时检查「测试外出推送」。')

                try:
                    GardenCoordinator(device, control, make_farm, make_friend, self.log, alerts,
                                      make_orders=lambda: self.make_garden_orders(device, settings_provider=control.runtime_settings),
                                      make_capture=lambda stop: GardenCapture(device, ROOT, DATA, stop, self.log, STAR_BUNDLE),
                                      wireless=wireless, offline_reminder=offline_reminder, limit_data=DATA,
                                      connection_restored=restore_reminder).run()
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

    def friend_refresh_settings(self):
        unit = self.farm_friend_refresh_unit.get()
        try:
            value = float(self.farm_friend_refresh_value.get().strip())
            seconds = round(value * (60 if unit == '分钟' else 1), 6)
            if unit not in ('秒', '分钟') or not 1 <= seconds <= 86400:
                raise ValueError
        except ValueError as exc:
            raise ValueError('刷新好友间隔须为 1 秒至 24 小时。') from exc
        return {'friend_refresh_interval_seconds': seconds, 'friend_refresh_unit': unit}

    def order_click_settings(self):
        raw = self.order_interval_ms.get().strip()
        if not raw.isdecimal() or len(raw) > 4 or not 50 <= int(raw) <= 3000:
            raise ValueError('订单点击间隔须为 50～3000 毫秒的整数。')
        return int(raw)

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

    def start_farm(self):
        if not self.update_screen_awake(save=False): return
        if self.running and self.garden_control is None:
            messagebox.showinfo('提示', '当前任务仍在运行，请先暂停。'); return
        if self.farm_crop.get() == CUSTOM and not self.add_farm_crop():
            return
        crop = self.farm_crop.get()
        if crop not in self.farm_crop_choices():
            messagebox.showerror('请选择作物', '请先选择本次循环要种植的作物。'); return
        name = crop
        template = template_path(ROOT, DATA, crop)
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
        try:
            order_interval = self.order_click_settings()
        except ValueError as exc:
            if self.orders_enabled.get():
                messagebox.showerror('订单点击间隔无效', str(exc)); return
            order_interval = self.saved_order_interval
            self.order_interval_ms.set(str(order_interval))
        device_batch = self.farm_device_batch.get()
        auto_open, scheduled = self.farm_auto_open.get(), self.farm_schedule.get()
        friend_harvest_high = self.farm_friend_harvest_high.get()
        friend_harvest = self.farm_friend_harvest.get() and not friend_harvest_high
        if scheduled and (friend_harvest or friend_harvest_high):
            messagebox.showerror('模式不兼容', '定时模式会关闭程序，等待期间无法采集好友；请取消其中一个选项。'); return
        if friend_harvest_high and not self.check_high_friend_settings(): return
        if (friend_harvest or friend_harvest_high) and not self.check_friend_crop_sample(): return
        try:
            friend_interval = self.friend_click_settings()
        except ValueError:
            messagebox.showerror('好友采集设置无效', '间隔须为 50～3000 毫秒的整数。'); return
        try:
            refresh_settings = self.friend_refresh_settings()
            refresh_settings.update(self.high_start_settings())
        except ValueError as exc:
            messagebox.showerror('好友时间设置无效', str(exc)); return
        try:
            swipe_speeds = {key: self.swipe_speed_setting(key) for key in self.SWIPE_SETTINGS}
        except ValueError as exc:
            messagebox.showerror('滑动速度无效', str(exc)); return
        capture_setting = getattr(self, 'farm_burn_in_capture', None)
        burn_in_capture = capture_setting is not None and capture_setting.get()
        if burn_in_capture and (scheduled or not auto_open):
            messagebox.showerror('防烧屏兼容模式', '请使用普通循环并勾选自动打开鸿蒙星空。Windows 定时种植每轮会退出程序并结束手机采集会话。'); return
        if self.farm_close_star.get() and not auto_open:
            messagebox.showerror('需要自动打开', '等待期间关闭元服务需要开启自动打开。'); return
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
        if crop in self.farm_catalog:
            self.farm_catalog[crop] = minutes
        settings = {'farm_catalog': self.farm_catalog, 'crop': crop, 'minutes': minutes, 'custom_name': self.farm_custom_name.get().strip(),
                    'click_interval_ms': interval_ms, 'device_batch': device_batch, 'auto_open': auto_open,
                    'orders_enabled': self.orders_enabled.get(), 'order_interval_ms': order_interval,
                    'scheduled': scheduled, 'friend_harvest': friend_harvest,
                    'friend_harvest_high': friend_harvest_high, 'friend_interval_ms': friend_interval,
                    'friend_crop': self.farm_friend_crop.get(),
                    'friend_fast_mode': self.farm_friend_fast_mode.get(),
                    'friend_high_record': self.farm_friend_high_record.get(),
                    'friend_crop_probe': self.farm_friend_crop_probe.get(),
                    'burn_in_capture': burn_in_capture,
                    **swipe_speeds, **refresh_settings,
                    'auto_recover': self.farm_auto_recover.get(),
                    'grid_model_beta': self.farm_grid_model_beta.get(),
                    'local_seedbar_model': self.farm_local_seedbar_model.get(),
                    'local_model_diagnostics': self.farm_local_model_diagnostics.get(),
                    'slow_mode': self.farm_slow_mode.get(),
                    'close_star_after_planting': self.farm_close_star.get(),
                    'overlay_when_star_closed': self.farm_close_star.get() and self.farm_overlay_when_closed.get() and not burn_in_capture,
                    'keep_screen_on': self.screen_awake.settings()[0],
                    'wake_interval_seconds': self.screen_awake.settings()[1]}
        (DATA / 'farm_settings.json').write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
        self.saved_order_interval = order_interval
        if not scheduled:
            already_running = self.running
            control = self.garden_control if already_running else GardenControl(self.stop)
            config = dict(settings, name=name, template=str(template))
            try:
                control.start_farm(config)
            except RuntimeError as exc:
                messagebox.showinfo('任务正在停止', str(exc)); return
            if already_running:
                self.garden_alerts.clear(suspended=False)
            self.log(f'已启用自动种植：{name}，成熟时间 {minutes:g} 分钟。')
            if friend_harvest_high:
                start = settings['high_start_time']
                when = f'每天北京时间 {start} 起，' if start else ''
                self.log(f'{when}等待期间将按高阶好友名单搜索采集；种植与订单检查优先。')
            if not already_running:
                self.garden_control = control
                self.launch_garden(control)
            return
        alerts = self.garden_alerts
        def work(device):
            with FarmRunLock(DATA):
                assert_no_extreme_pending(DATA)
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
                                    local_model_diagnostics=settings['local_model_diagnostics'],
                                    settings_provider=lambda: local_model_logging_preference(DATA),
                                    slow_mode=settings['slow_mode'],
                                    seedbar_scroll_speed=settings['seedbar_scroll_speed'],
                                    friend_harvest=friend_harvest, friend_interval_ms=friend_interval,
                                    overlay_when_star_closed=settings['overlay_when_star_closed'])
                self.start_screen_awake(device, target)
                try:
                    if not scheduled:
                        runner.run(); return
                    _, planted = run_scheduled_with_recovery(runner, settings['auto_recover'], alerts)
                    if self.stop.is_set(): raise FarmStopped('已暂停。')
                    alerts.clear()
                    wait = runner_next_check_seconds(runner, planted)
                    if settings['close_star_after_planting']:
                        finish_scheduled_star(runner, planted, self.log, settings['overlay_when_star_closed'])
                    old = read_job(DATA) or {}
                    job = {'task_name': old.get('task_name', ''), 'status': old.get('status'),
                           'crop': crop, 'name': name,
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
        if not self.require_cloud_notifications():
            return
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
        try:
            if cancel_automatic_reminder(DATA):
                self.log('已结束自动开启的外出收获提醒。')
                self.update_schedule_status()
                return
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            messagebox.showerror('结束外出收获提醒失败', str(exc))
            return
        self.cancel_farm_schedule(away=True)

    def cancel_farm_schedule(self, *, away=False):
        if not away and self.scheduled_farm_running:
            messagebox.showinfo('提示', '请等待本次 Windows 定时种植操作结束。'); return
        try:
            shared_lock = self.garden_control is not None
            plan_name = None
            with self.save_garden_selection():
                job = read_job(DATA) or {}
                is_away = job.get('kind') == HARVEST_REMINDER and job.get('status') != 'cancelled'
                if is_away != away:
                    return
                if shared_lock:
                    # Keep slow Windows Task Scheduler work outside the coordinator lock.
                    plan_name = mark_job_cancelled(DATA)
                    removed = plan_name is not None
                else:
                    removed = cancel_job(DATA)
            if plan_name is not None:
                unregister_job(plan_name)
            if away:
                self.log('外出模式已结束。可以重新启动自动种植。')
                return
            if self.garden_control is None:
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
        if not self.require_cloud_notifications():
            return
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
        if not self.require_cloud_notifications():
            return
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
            job = active_automatic_reminder(DATA) or read_job(DATA)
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
                    mode = '外出收获提醒（自动开启）' if job.get('automatic') else '外出收获提醒'
                    detail = f'{mode}：下次 {next_due}，每 {interval / 60:g} 分钟'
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

    @staticmethod
    def _saved_preview_photo(image, master):
        image = image.convert('RGBA')
        if max(image.size) < 160:
            scale = min(6, 360 // max(image.size))
            image = image.resize(tuple(n * scale for n in image.size), Image.Resampling.NEAREST)
        image.thumbnail((490, max(220, master.winfo_screenheight() - 235)), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(image, master=master)

    def show_current_crop_preview(self, kind):
        path, caption, _ = self.crop_preview_state(kind)
        if path is None:
            messagebox.showinfo('查看作物样本', caption)
            return
        try:
            with Image.open(path) as source:
                if source.width * source.height > 12_000_000:
                    raise ValueError('图片过大')
                image = source.convert('RGBA')
        except (OSError, ValueError, Image.DecompressionBombError):
            messagebox.showerror('查看作物样本', '已保存图片无法读取。')
            return
        window = self.dialog_window('查看作物样本', transient=True)
        panel = ttk.Frame(window, padding=12); panel.pack(fill='both', expand=True)
        name = self.farm_friend_crop.get() if kind == 'friend' else self.farm_crop.get()
        ttk.Label(panel, text=f'{name} · {caption}（{image.width}×{image.height}）').pack(pady=(0, 8))
        photo = self._saved_preview_photo(image, window)
        label = ttk.Label(panel, image=photo); label.image = photo; label.pack()
        ttk.Button(panel, text='查看全部样本与框选', command=self.show_saved_previews).pack(pady=(8, 0))

    def show_saved_previews(self, query=''):
        from saved_previews import entries, render
        window = self.dialog_window('已保存样本与框选', transient=True)
        window.geometry(f'{min(1000, max(580, window.winfo_screenwidth()-70))}x'
                        f'{min(680, max(420, window.winfo_screenheight()-120))}')
        panel = ttk.Frame(window, padding=12); panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='只查看本机已保存内容，不连接手机。未保存原图的框选只展示位置示意。').pack(anchor='w')
        toolbar = ttk.Frame(panel); toolbar.pack(fill='x', pady=7)
        ttk.Label(toolbar, text='按名称或分类查找').pack(side='left')
        search = tk.StringVar(master=window, value=query if query != ALL_FRIEND_CROPS else '')
        ttk.Entry(toolbar, textvariable=search).pack(side='left', fill='x', expand=True, padx=6)
        panes = ttk.Panedwindow(panel, orient='horizontal'); panes.pack(fill='both', expand=True)
        left = ttk.Frame(panes); right = ttk.Frame(panes, padding=(10, 0))
        panes.add(left, weight=2); panes.add(right, weight=3)
        tree = ttk.Treeview(left, columns=('title',), show='tree headings', selectmode='browse')
        tree.heading('#0', text='分类'); tree.column('#0', width=120)
        tree.heading('title', text='已保存内容'); tree.column('title', width=190)
        scroll = ttk.Scrollbar(left, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side='left', fill='both', expand=True); scroll.pack(side='right', fill='y')
        name = ttk.Label(right, font=('', 11, 'bold'), wraplength=480)
        details = ttk.Label(right, wraplength=480, justify='left')
        picture = ttk.Label(right, anchor='center')
        name.pack(anchor='w'); details.pack(anchor='w', pady=(4, 8)); picture.pack(fill='both', expand=True)
        catalog, visible = [], {}
        shown = None

        def select(_event=None):
            nonlocal shown
            selected = tree.selection()
            item = visible.get(selected[0]) if selected else None
            if item is not None and item is shown:
                return
            shown = item
            picture.configure(image='', text=''); picture.image = None
            if item is None:
                name.configure(text='没有符合条件的记录')
                details.configure(text='可清除筛选，或保存样本和框选后点击「刷新」。')
                return
            name.configure(text=item.title)
            details.configure(text=item.detail)
            try:
                image = render(item)
                if image is not None:
                    photo = self._saved_preview_photo(image, window)
                    picture.configure(image=photo); picture.image = photo
                else:
                    picture.configure(text='此项没有可显示的图片')
            except (OSError, ValueError, Image.DecompressionBombError):
                picture.configure(text='保存内容已损坏或找不到，其他条目仍可查看。')

        def filter_rows(*_):
            selected = tree.selection()
            key = getattr(visible.get(selected[0]), 'key', None) if selected else None
            children = tree.get_children()
            if children: tree.delete(*children)
            visible.clear()
            tokens = search.get().casefold().split()
            chosen = None
            for item in catalog:
                haystack = f'{item.group} {item.title} {item.detail}'.casefold()
                if not all(token in haystack for token in tokens):
                    continue
                iid = tree.insert('', 'end', text=item.group, values=(item.title,))
                visible[iid] = item
                if item.key == key:
                    chosen = iid
            chosen = chosen or next(iter(visible), None)
            if chosen:
                tree.selection_set(chosen)
                tree.see(chosen)
            select()

        def refresh():
            catalog[:] = entries(DATA, ROOT)
            filter_rows()

        ttk.Button(toolbar, text='刷新', command=refresh).pack(side='left')
        tree.bind('<<TreeviewSelect>>', select)
        search.trace_add('write', filter_rows)
        refresh()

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
        if self.foreground_task in ('comments', 'add'):
            messagebox.showinfo('提示', '请先暂停或等待当前任务完成。'); return
        accounts = self.error_list.selection()
        if not accounts:
            messagebox.showinfo('提示', '请先选择已在手机上确认处理完成的账号。'); return
        for account in accounts:
            write_result(DATA / 'results.csv', account, '人工确认已处理')
        self.refresh_lists(prune=True)
        self.log(f'已人工确认 {len(accounts)} 个账号处理完成，详情可在处理历史中查看。')

    def correct_error(self):
        if self.foreground_task in ('comments', 'add'):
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
        if self.foreground_task in ('comments', 'add'):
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

    def append_log_preview(self, value):
        text = self.logbox
        root = DATA.resolve()
        paths = re.compile(rf'{re.escape(str(root))}[\\/][^\r\n<>:"|?*]+?\.(?:jpe?g|png)(?=$|[\s；（），。！？;(),])',
                           re.IGNORECASE)
        start = text.index('end-1c')
        text.configure(state='normal')
        text.insert('end',value+'\n')
        for match in paths.finditer(value):
            try:
                path = Path(match.group()).resolve()
            except (OSError,RuntimeError,ValueError):
                continue
            if not path.is_relative_to(root) or not path.is_file():
                continue
            tag = f'log_image_{start}_{match.start()}'
            text.tag_add(tag,f'{start}+{match.start()}c',f'{start}+{match.end()}c')
            text.tag_configure(tag,foreground='#246fc1',underline=True)
            def open_image(_event, image=path):
                try:
                    if image.is_file():
                        os.startfile(str(image))
                except OSError as exc:
                    messagebox.showerror('无法打开诊断图',str(exc))
                return 'break'
            text.tag_bind(tag,'<Button-1>',open_image)
        text.see('end')
        text.configure(state='disabled')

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
                    self.append_log_preview(value)
                    self.status.set(value)
                elif kind == 'ids':
                    self.ids.delete('1.0', 'end'); self.ids.insert('1.0', '\n'.join(value)); self.refresh_lists()
                elif kind == 'result': self.refresh_lists(prune=True)
                elif kind in ('tcp_connected', 'wireless_target_changed'):
                    if kind == 'wireless_target_changed':
                        old, current = value
                        if self.tcp_address.get().strip() in (old, current, ''):
                            self.tcp_address.set(current)
                        value = current
                    try:
                        self.tcp_box['values'] = remember_tcp_address(self.tcp_history_path, value)
                    except OSError as exc:
                        self.log('TCP 历史保存失败：' + str(exc))
                elif kind == 'refresh_wol_pairing':
                    self.refresh_wol_status()
                elif kind == 'hdc_recovery':
                    self.hdc_recovery_button.pack(side='left', padx=(8, 0))
                elif kind == 'farm_grid_outline': self.show_farm_grid_outline(*value)
                elif kind == 'farm_grid_corners': self.show_farm_grid_corners(*value)
                elif kind == 'farm_grid_preview': self.show_farm_grid_preview(*value)
                elif kind == 'crop_picker': self.show_farm_crop_picker(*value)
                elif kind == 'friend_crop_picker': self.show_friend_crop_picker(*value)
                elif kind == 'friend_growth_picker': self.show_friend_growth_picker(*value)
                elif kind == 'friend_region_picker': self.show_friend_region_picker(*value)
                elif kind == 'recognition_report':
                    if not self.close_when_done:
                        self.show_friend_icons(value)
                elif kind == 'friend_icon_editor':
                    from friend_icon_dialog import IconEditor
                    IconEditor(self, *value)
                elif kind == 'high_planet_picker': self.show_high_planet_picker(*value)
                elif kind == 'profile_regions_picker': self.show_profile_regions_picker(*value)
                elif kind == 'profile_regions_saved':
                    window, cleared = value
                    self.log('已清除此设备的资料识别区域，恢复自动识别。' if cleared else '已保存此设备的资料识别区域，识别失败时仍会自动定位。')
                    if window is not None and window.winfo_exists():
                        window.destroy()
                elif kind == 'manual_phone_prepare': self.show_manual_phone_prepare(*value)
                elif kind == 'manual_phone_result':
                    title, message = value
                    self.log(f'{title}：{message}')
                    if not self.close_when_done:
                        messagebox.showinfo(title, message)
                elif kind == 'garden_orders':
                    self.last_order_status = value
                    self.refresh_order_status()
                elif kind == 'extreme_status': self.extreme_status.set(value)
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
        self.update_farm_icon_status()
        if self.root.state() != 'withdrawn':
            self.refresh_crop_previews()
        if self.monitor.running != self.monitor_target_entry.instate(['disabled']):
            self.monitor_target_entry.state(['disabled'] if self.monitor.running else ['!disabled'])
        control = self.garden_control
        wait_text = high_wait_text(control.high_friend_runtime_snapshot()) if control else ''
        if self.high_wait_status.get() != wait_text:
            self.high_wait_status.set(wait_text)
        self.after(150, self.pump)

    def launch(self, fn, *, task=None):
        if self.running:
            messagebox.showinfo('提示', '当前任务仍在运行。'); return False
        if not Path(self.hdc.get()).is_file() or not Path(self.ocr.get()).is_file():
            messagebox.showerror('缺少工具', '请选择有效的 hdc.exe 和 tesseract.exe。'); return False
        self.hdc_recovery_button.pack_forget()
        device = Device(self.hdc.get(), self.ocr.get(), self.tcp_address.get(),
                        on_connected=lambda address: self.events.put(('tcp_connected', address)), log=self.log)
        self.preview_device = device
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

    def sync_wol_connection(self, hdc, target, fingerprint, stop, *, explicit=False):
        options = read_notification_preferences(DATA)
        if not explicit and not (options['phone'] or options['cloud']):
            return
        try:
            original = (sync_pairing_target(DATA, hdc, target, fingerprint, stop)
                        if explicit or options['phone'] else
                        sync_pairing_target(DATA, hdc, target, fingerprint, stop, allow_handshake=False))
            if original is not None:
                remember_maturity_identity(DATA, original, fingerprint)
                if original.target != target:
                    self.log(f'电脑配对已同步同一台手机的 TCP 地址：{original.target} → {target}。')
                self.events.put(('refresh_wol_pairing', None))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            self.log(f'电脑配对地址复核失败：{exc}。可在设备设置中重新配对。')

    def record_wol_pairing_identity(self, hdc, target, stop):
        if not target or not valid_tcp_address(target):
            return
        device = Device(hdc, None, log=self.log)
        device.device = target
        try:
            fingerprint = device.device_fingerprint()
        except (OSError, RuntimeError) as exc:
            self.log(f'电脑配对已完成，设备指纹会在下次验证连接时补录：{exc}')
            return
        self.sync_wol_connection(hdc, target, fingerprint, stop, explicit=True)

    def report_connected(self, device, target):
        self.garden_alerts.bind(device.hdc, target, connection_restored=True)
        try:
            fingerprint = device.device_fingerprint()
            key = App.manual_profile_connection_key(device)
            if (key is not None and (not key[1] or target == key[1]) and isinstance(fingerprint, str)
                    and re.fullmatch(r'[0-9a-fA-F]{64}', fingerprint)):
                self._manual_profile_connection = (key, target, fingerprint, device.screen_size)
            if device.address:
                self.log(f'无线重连｜手动检查 {target}｜UDID 指纹 {fingerprint[:16]}')
                self.sync_wol_connection(device.hdc, target, fingerprint, self.stop)
        except (OSError, RuntimeError) as exc:
            if device.address:
                self.log(f'无线重连｜手动检查 {target}｜{exc}')
        width, height = device.screen_size
        self.log(f'手机已连接：{target}（{width}×{height} 竖屏）')

    def check_tcp_on_enter(self, _event):
        self.check()
        return 'break'

    def check(self):
        if self.garden_control is None:
            return self.launch(lambda device: self.report_connected(device, device.connect()))

        def work(device):
            device.check_connection(device.device, timeout=device.manual_window.timeout(5))
            width, height = device.screen_size
            self.log(f'当前花园手机连接正常：{device.device}（{width}×{height}）。')
        return self.launch_garden_tool('检查连接', work, seconds=5)

    def device_preflight(self):
        if self.running or self.garden_control is not None:
            messagebox.showinfo('新设备体检', '请先暂停正在运行的手机任务。')
            return False

        def work(device):
            with tempfile.TemporaryDirectory() as temporary:
                runner = FarmRunner(device, ROOT / 'assets' / 'farm', Path(temporary), '黄色向日葵', 1,
                                    ROOT / 'assets' / 'farm' / 'yellow.png', self.stop, self.log)
                # Read the actual templates, keeping transient runner state isolated.
                runner.vision.icons = IconLibrary(DATA, device)
                try:
                    check_device_preflight(device, runner, self.log)
                except PreflightFailure as exc:
                    from recognition_tools import Check, Report
                    self.log(str(exc))
                    self.events.put(('recognition_report', Report('新设备体检', (Check(exc.target, False, str(exc)),))))
        return self.launch(work)

    def reconnect_garden(self):
        address = self.tcp_address.get().strip()
        if address and not valid_tcp_address(address):
            messagebox.showinfo('立即重连', 'TCP 地址格式应为主机:端口，端口范围为 1–65535。')
            return
        control = self.garden_control
        if control is None or not control.request_wireless_reconnect(address):
            messagebox.showinfo('立即重连', '请先让无线花园任务连接成功。未启动任务时可用「检查连接」。')
            return
        self.log(f'无线重连｜已请求立即重连｜{address or "当前地址和历史"}')

    def delete_tcp_history(self):
        address = self.tcp_address.get().strip()
        if address not in load_tcp_history(self.tcp_history_path):
            messagebox.showinfo('删除 TCP 历史', '请先从下拉列表选择要删除的地址。')
            return
        try:
            self.tcp_box['values'] = forget_tcp_address(self.tcp_history_path, address)
        except OSError as exc:
            self.log(f'TCP 历史删除失败：{exc}')
            messagebox.showerror('删除 TCP 历史', str(exc))
            return
        self.log(f'TCP 历史已删除：{address}，当前连接继续使用。')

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

    PAGE_REDETECT_GUIDE = {
        '星空寻友': ('star-search.jpg', '在手机上打开「星空寻友」，让页面标题和输入框右侧的图标可见。',
                 '① 寻友标题。② 搜索或清除图标，用于定位输入框。'),
        '我的花园': ('own-garden.jpg', '打开自己的花园并关闭弹层，让花圃下沿完整可见。',
                 '① 花圃下沿，用于定位地块。换装饰后可在网格预览中核对地块编号。作物栏图标用相机按钮重录。'),
        '花园订单': ('garden-orders.jpg', '在自己的花园打开「花园订单」面板，等待动画结束。',
                 '① 订单标题。② 关闭按钮。软件用这两处定位 ③ 订单列表。'),
        '好友花园': ('friend-garden.jpg', '打开一位好友的花园，关闭剪刀弹层，保留右下「回家」和底部好友栏。',
                 '① 回家按钮。② 好友栏。③ 普通模式的小剪刀搜索示例。要调整快速模式的搜索区，使用「好友采集 → 框选识别范围」。'),
        '好友列表': ('friend-list.jpg', '在手机上打开好友列表，让面板的「好友列表」标题清晰可见。',
                 '① 好友列表标题。软件据此定位列表面板。'),
        '抖音评论或消息': ('douyin-comments.jpg', '打开抖音的评论面板或消息列表，让可滚动的列表可见。',
                    '① 评论面板标题。② 可滚动区域示例。软件通过控件树确认列表，有多个候选时会用评论数标题辅助判断。'),
    }

    def show_page_redetect_guide(self):
        window = self.dialog_window('重新识别页面位置 · 图文说明')
        panel = ttk.Frame(window, padding=12)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='暂停当前任务，在手机打开对应页面，再从「重新识别页面位置」选择同名菜单项。',
                  wraplength=600).pack(anchor='w')
        page = ttk.Combobox(panel, values=tuple(self.PAGE_REDETECT_GUIDE), state='readonly', width=20)
        page.current(0)
        page.pack(anchor='w', pady=8)
        preview = ttk.Label(panel, anchor='center')
        preview.pack(fill='both', expand=True, pady=8)
        detail = ttk.Label(panel, wraplength=600, justify='left')
        detail.pack(fill='x', pady=(0, 8))
        ttk.Button(panel, text='关闭', command=window.destroy).pack(anchor='e')

        def render(_event=None):
            filename, step, legend = self.PAGE_REDETECT_GUIDE[page.get()]
            detail.configure(text=step + '\n' + legend)
            try:
                with Image.open(ROOT / 'assets' / 'page_redetect' / filename) as image:
                    photo = ImageTk.PhotoImage(image, master=window)
            except OSError:
                preview.image = None
                preview.configure(image='', text='示例图片无法读取')
                return
            preview.image = photo
            preview.configure(image=photo, text='')

        page.bind('<<ComboboxSelected>>', render)
        render()

    ICON_GUIDE = {
        'return_home': ('好友花园', '打开好友花园，关闭剪刀弹层，露出回家按钮和底部好友栏。'),
        'friends_button': ('我的花园', '打开自己的花园，关闭面板，露出背包和好友按钮。'),
        'list_title': ('好友列表', '打开好友列表顶部，露出完整标题和至少两行拜访按钮。'),
        **{name: spec[1:3] for name, spec in EXTRA.items()},
    }

    def show_recognition_monitor(self):
        from monitor_window import show_monitor
        return show_monitor(self, ROOT / 'assets' / 'farm', DATA)

    def show_friend_icons(self, report=None):
        from friend_icon_dialog import show_recognition
        return show_recognition(self, report)

    def clear_runtime_tray(self):
        title = '清除当前设备作物栏缓存'
        if self.running or self.garden_control is not None:
            messagebox.showinfo(title, '请先暂停正在运行的手机任务。')
            return False
        if not messagebox.askyesno(title, '将连接当前手机并临时截图核对尺寸，只清除该尺寸的自动定位缓存。'
                                   '保留已校准的作物栏、图标、地块和其他设备数据。继续？', default='no'):
            return False

        def work(device):
            with FarmRunLock(DATA):
                device.connect(verify_screenshot=False)
                device.screenshot('tray_cache_check', raw=True, timeout_for=lambda seconds: seconds)
                if self.stop.is_set():
                    return
                positions = device.page_positions('farm_seedbar')
                cleared = positions.clear_runtime_tray()
                result = ('已清除自动定位缓存，下次将按当前画面重新定位。' if cleared
                          else '没有自动定位缓存，无需清除。')
                self.events.put(('manual_phone_result', (title, f'{positions.context}：{result}请重新检测当前页面。')))

        return self.launch(work)

    def inspect_current_page(self, page):
        if self.running or self.garden_control is not None:
            messagebox.showinfo('检测当前页面', '请先暂停正在运行的手机任务。')
            return False

        def work(device):
            from recognition_tools import Check, Report, inspect_device
            try:
                with FarmRunLock(DATA):
                    report = inspect_device(device, ROOT / 'assets', DATA, page)
            except (FarmStopped, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                report = Report(page, (Check('connection', False, f'{exc} 请检查 HDC 连接和前台页面。'),))
            for check in report.checks:
                status = '通过' if check.passed else '未通过'
                self.log(f'当前页面检测｜{report.page}｜{check.title}：{status}，{check.detail}')
            self.events.put(('recognition_report', report))

        return self.launch(work)

    def capture_friend_icon(self, name):
        page, guide = self.ICON_GUIDE[name]
        def capture(device):
            if device.foreground_bundles() != {STAR_BUNDLE}:
                raise FarmStopped('请让鸿蒙星空独占前台，打开目标页面后重新截图。')
            first = device.screenshot('friend_icon', timeout_for=lambda _: 8)
            self.queue_icon_editor(device, name, first)
        # New templates don't request automated navigation after capture.
        restore = page if name not in EXTRA and page != '我的花园' else None
        return self.launch_garden_tool('图标模板管理', capture, prepare=guide,
                                       return_from=restore, seconds=20)

    def queue_icon_editor(self, device, name, first):
        from types import SimpleNamespace
        from friend_harvest import FriendHarvester
        from friend_icons import LABELS
        helper = FriendHarvester(SimpleNamespace(device=device, data=DATA, log=self.log,
                                                vision=SimpleNamespace(assets=ROOT / 'assets/farm')))
        store = helper.icon_store(name)
        source = device.device, first.size
        second = device.screenshot('friend_icon_check', timeout_for=lambda _: 8)
        if source != (device.device, second.size) or first.size != store.size:
            raise FarmStopped('设备或截图尺寸变化，请重新打开图标模板管理。')
        if device.farm_view_identity() != store.identity:
            raise FarmStopped('手机身份已变化，请重新截图。')
        frames = tuple(cv2.cvtColor(np.asarray(im.convert('RGB').resize(reference(name), Image.Resampling.LANCZOS)),
                                    cv2.COLOR_RGB2BGR) for im in (first, second))
        self.events.put(('friend_icon_editor', (helper, store, frames, source)))
        self.log(f'{LABELS[name]}（{first.width}×{first.height}）：已获取双帧，请在电脑上核对模板。')

    def redetect_page(self, page):
        if page == '我的花园':
            return self.redetect_farm_grid(title='重新识别页面位置 · 我的花园')

        def work(device):
            width, height = device.screen_size
            self.log(f'{page}（{width}×{height}）：正在重新识别页面位置。')
            image = device.screenshot('page_redetect')
            if page == '星空寻友':
                device.locate_friend_search(image, force=True)
            elif page == '花园订单':
                from garden_orders import OrderVision
                vision = OrderVision(ROOT / 'assets' / 'orders', icons=IconLibrary(DATA, device))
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
                runner = SimpleNamespace(device=device, data=DATA, log=self.log,
                                         vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm'))
                harvester = FriendHarvester(runner)
                name = 'return_home' if page == '好友花园' else 'list_title'
                try:
                    harvester.redetect(image, name)
                except FarmStopped as exc:
                    if name == 'list_title':
                        harvester.save_icon_diagnostic(harvester.image_frame(image), name)
                    self.log(f'{page}（{width}×{height}）：{exc} 可在「图标模板管理」手动框选新图标。')
                    self.queue_icon_editor(device, name, image)
                    return
            self.log(f'{page}（{width}×{height}）：已重新识别并保存页面位置。')
        self.launch_garden_tool(f'重新识别页面位置 · {page}', work, prepare=self.PAGE_REDETECT_GUIDE[page][1],
                                return_from=page, seconds=18)

    def save_notification_options(self):
        try:
            save_notification_preferences(DATA, {key: variable.get()
                                                 for key, variable in self.notification_options.items()})
        except OSError as exc:
            for key, value in read_notification_preferences(DATA).items():
                self.notification_options[key].set(value)
            messagebox.showerror('保存通知设置失败', str(exc))
            return
        self.garden_alerts.configure()
        self.refresh_wol_status()

    def open_wol_download(self):
        import webbrowser
        webbrowser.open(DOWNLOAD_URL)

    def refresh_notifications_explicitly(self):
        self.garden_alerts.retry_transport()
        self.refresh_wol_status(query=True)

    def require_cloud_notifications(self):
        if read_notification_preferences(DATA)['cloud']:
            return True
        messagebox.showinfo('云推送未开启', '请在「通知与推送」开启华为云推送后再试。')
        return False

    def build_classic_wol_tab(self):
        panel = self.classic_scroll_tab('通知与推送')
        ttk.Label(panel, text=DOWNLOAD_HELP, wraplength=600).pack(anchor='w', pady=4)
        links = ttk.Frame(panel)
        links.pack(anchor='w')
        ttk.Button(links, text='华为应用市场下载「电脑唤醒」', command=self.open_wol_download).pack(anchor='w')
        self.wol_download_qr = ImageTk.PhotoImage(qr_image(DOWNLOAD_URL), master=panel)
        ttk.Label(links, image=self.wol_download_qr, text='下载二维码', compound='top').pack(anchor='w')
        for key, label in (('windows', 'Windows 本机提醒'), ('phone', '手机本地通知'), ('cloud', '华为云推送')):
            ttk.Checkbutton(panel, text=label, variable=self.notification_options[key],
                            command=self.save_notification_options).pack(anchor='w', pady=2)
        for variable in (self.wol_pair_status, self.wol_sender_status, self.wol_subscription_status, self.wol_operation_status):
            ttk.Label(panel, textvariable=variable, wraplength=820).pack(anchor='w', pady=3)
        for method, (label, help_text) in self.WOL_ACTIONS.items():
            row = ttk.Frame(panel)
            row.pack(anchor='w', pady=4)
            button = ttk.Button(row, text=label, command=getattr(self, method), width=24)
            button.pack(side='left', padx=(0, 6))
            self.classic_wol_buttons[method] = button
            self.make_help_icon(row, label, help_text).pack(side='left')
        ttk.Button(panel, text='刷新推送状态', command=self.refresh_notifications_explicitly).pack(anchor='w', pady=6)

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
        if not (query and read_notification_preferences(DATA)['cloud'] and ready and self.wol_status_checking is None):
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
                self.record_wol_pairing_identity(active_hdc, active_target, stop)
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
                self.record_wol_pairing_identity(active_hdc, active_target, stop)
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
            previous_list = None
            for page in range(1, 31):
                if self.stop.is_set(): break
                im = d.screenshot('comments_%02d' % page)
                view = d.douyin_list(im, previous=previous_list)
                previous_list = view
                box = view.box
                region = im.crop(box)
                if (previous is not None and previous.size == region.size and
                        sum(ImageStat.Stat(ImageChops.difference(previous, region)).mean)/3 < 1.5):
                    self.log('评论区已停止滚动，采集结束。'); break
                previous = region.copy()
                text = d.recognize(region, 'comment_ocr', 'chi_sim+eng', '6')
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
            self.log(f'采集结束：待处理 {len(found)} 个，跳过历史 {len(historical)} 个；请核对列表识别结果。')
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
        from friend_harvest import BOARD_RIMS, WIDE_BOARD_RIMS, FriendHarvester, SIZE
        from types import SimpleNamespace
        friend = FriendHarvester(SimpleNamespace(vision=SimpleNamespace(assets=ROOT / 'assets' / 'farm')))
        report['friend_templates'] = sorted(friend.templates)
        for wide, boxes in ((False, BOARD_RIMS), (True, WIDE_BOARD_RIMS)):
            friend.board_offset(np.zeros((SIZE[1], SIZE[0], 3), dtype=np.uint8), wide=wide)
            if [rim.shape for rim in friend.rim_templates[wide]] != [(b - t, r - l) for l, t, r, b in boxes]:
                raise RuntimeError('好友花圃边缘模板尺寸不匹配。')
        for filename in ('friend-recognition-regions.png', 'friend-recognition-fast.png',
                         'friend-crop-selection-example.png'):
            with Image.open(ROOT / 'docs' / filename) as comparison:
                comparison.verify()
        for filename, _, _ in App.PAGE_REDETECT_GUIDE.values():
            with Image.open(ROOT / 'assets' / 'page_redetect' / filename) as example:
                example.verify()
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
                controller = App(root)
                session = DesktopSession(controller, DATA)

                def check_monitor(action, name, pump=None):
                    action()
                    if pump:
                        pump()
                    root.update()
                    panel = getattr(controller, 'recognition_monitor', None)
                    if panel is None or not panel.window.winfo_exists():
                        raise RuntimeError(f'{name}界面无法打开实时识别监视器')
                    panel.window.destroy()
                    root.update()
                    if getattr(controller, 'recognition_monitor', None) is not None:
                        raise RuntimeError(f'{name}界面的实时识别监视器未关闭')

                classic_buttons = [widget for widget in controller.farm_logs_button.master.winfo_children()
                                   if isinstance(widget, ttk.Button) and widget.cget('text') == '实时识别监视器']
                if len(classic_buttons) != 1:
                    raise RuntimeError('经典版缺少实时识别监视器入口')
                check_monitor(classic_buttons[0].invoke, '经典版')
                if not session.switch('modern', persist=False):
                    raise RuntimeError('新版界面无法启动')
                root.update()
                from PySide6.QtWidgets import QPushButton
                modern_buttons = [widget for widget in session.window.findChildren(QPushButton)
                                  if widget.property('actionName') == 'show_recognition_monitor']
                if len(modern_buttons) != 1:
                    raise RuntimeError('新版缺少实时识别监视器入口')
                check_monitor(modern_buttons[0].click, '新版', session.pump_qt)
                report['recognition_monitor_views'] = ['classic', 'modern']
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
        assert_no_extreme_pending(DATA)
        alerts.bind(job['hdc'], job.get('expected_device') or job.get('address', ''))
        saved_crop = job.get('crop')
        crop = canonical_crop_name(saved_crop)
        if crop not in CHOICES:
            try:
                named_friend_crop(crop)
            except ValueError as exc:
                raise ScheduleError('定时作物不存在，请重新配置。') from exc
            if job.get('name') != crop:
                raise ScheduleError('定时品种名称不一致，请重新配置。')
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
                           settings_provider=lambda: local_model_logging_preference(DATA),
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


def harvest_reminder_main(*, test=False, kind=HARVEST_REMINDER, automatic=False):
    audit = AuditLog(DATA / 'logs')
    def log(message):
        try: audit.write((reminder_test_prefix(kind) if test else '') + message)
        except OSError: pass
    try:
        if not read_notification_preferences(DATA)['cloud']:
            return True  # No network or recurring error log when the user opts out.
        return execute_harvest_reminder(DATA, log, test=test, kind=kind, automatic=automatic,
                                        allowed=lambda: read_notification_preferences(DATA)['cloud'])
    finally:
        audit.close()

if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] in ('--self-test', '--self-test-components'):
        sys.exit(0 if self_test(sys.argv[2], check_desktop=sys.argv[1] == '--self-test') else 1)
    if len(sys.argv) == 2 and sys.argv[1] == '--scheduled-run':
        sys.exit(0 if scheduled_main() else 1)
    if len(sys.argv) == 2 and sys.argv[1] in ('--harvest-reminder', '--harvest-reminder-test'):
        sys.exit(0 if harvest_reminder_main(test=sys.argv[1] == '--harvest-reminder-test') else 1)
    if len(sys.argv) == 2 and sys.argv[1] == '--auto-harvest-reminder':
        sys.exit(0 if harvest_reminder_main(automatic=True) else 1)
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
