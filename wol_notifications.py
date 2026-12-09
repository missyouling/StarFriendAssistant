"""Deliver the garden's current fault to WOL, with Push Kit as a transport fallback."""
import math
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from douyin_monitor import HdcClient, NO_WINDOW, PORT, WolTcp, parse_targets
from garden_alerts import GardenAlerts, is_connection_failure
from wol_push import PAIRING_KEY, Pairing, PairingStore, PublicPushConfig, PushSender


KINDS = {'种植受阻': 'planting_blocked', '种植连接异常': 'hdc_disconnected', '种植已暂停': 'task_paused'}
ACCEPTED = ('published', 'duplicate', 'stale', 'dismissed')
DISABLED = ('NOTIFICATION_DISABLED', 'NOTIFICATION_CHANNEL_DISABLED')
PAIR_AGAIN = ('PUSH_NOT_PAIRED', 'INVALID_PAIRING_KEY')
FAULT_TTL = 900
NOTIFICATION_FORWARD_PORT = 28766


class PhoneUnavailable(ConnectionError):
    pass


class PhoneRejected(RuntimeError):
    pass


def _require_loopback(port):
    """Check the actual Windows listener before using an existing HDC mapping."""
    if os.name != 'nt':
        return
    netstat = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'netstat.exe'
    output = subprocess.run([str(netstat), '-an'], capture_output=True, text=True,
                            errors='replace', check=True, timeout=3, creationflags=NO_WINDOW).stdout
    # The peer is an unspecified address with port 0 for a listening TCP socket.
    # Include IPv6/mapped listeners so a wildcard binding cannot pass this check.
    listeners = set()
    for row in output.splitlines():
        fields = row.split()
        if (len(fields) >= 4 and fields[0] == 'TCP' and fields[1].endswith(f':{port}') and
                fields[2] in ('0.0.0.0:0', '[::]:0', '*:*')):
            listeners.add(fields[1].rsplit(':', 1)[0].strip('[]').lower())
    if not listeners:
        raise PhoneUnavailable('HDC 转发未监听')
    if not listeners <= {'127.0.0.1', '::1', '::ffff:127.0.0.1'}:
        raise PhoneRejected('HDC 转发监听了非回环地址，请检查 HDC 服务配置。')


def ensure_wol_forward(hdc, target, *, port=NOTIFICATION_FORWARD_PORT, timeout=12):
    # 网页端本地端口由账号决定（31000+uid），远端端口必须显式给 28766，
    # 否则会套用 HDC 默认端口并和已有转发打架。
    local_port = f'tcp:{port}'
    remote_port = f'tcp:{PORT}'
    try:
        listing = hdc.run('fport', 'ls', timeout=timeout)
    except (OSError, RuntimeError):
        listing = ''
    for line in str(listing or '').splitlines():
        fields = line.split()
        if local_port in fields and remote_port in fields and (
                not target or target in fields):
            _require_loopback(port)
            return
    created = hdc.forward(target, timeout=timeout,
                          local_port=port, remote_port=PORT)
    try:
        _require_loopback(port)
    except PhoneRejected:
        if created:
            try:
                hdc.run('fport', 'rm', f'tcp:{port}', f'tcp:{PORT}', target=target, timeout=timeout)
            except (OSError, RuntimeError):
                raise PhoneRejected('HDC 转发监听了非回环地址，请移除该转发并检查 HDC 服务配置。') from None
        raise


class WolPhone:
    def __init__(self, hdc, selected, stop, timeout=4, env=None, local_port=NOTIFICATION_FORWARD_PORT):
        self.hdc_path, self.selected, self.stop = hdc, selected, stop
        self.timeout = timeout
        self.env = env
        # 网页端每个账号的本地转发端口是错开的（31000+uid），不能写死 28766
        self.tcp = WolTcp(stop, port=int(local_port), timeout=timeout)
        self.target = selected

    def connect(self, paired_target=''):
        # Retain a confirmed target during disconnection; never move a session
        # to another phone just because it is now the only visible device.
        if not self.hdc_path or not Path(str(self.hdc_path)).is_file():
            raise PhoneRejected('找不到任务配置的 HDC 工具。')
        hdc = HdcClient(self.hdc_path, self.stop, env=self.env)
        try:
            targets = parse_targets(hdc.run('list', 'targets', timeout=self.timeout))
            if not self.target and not targets:
                self.target = paired_target
                raise PhoneUnavailable('HDC 未连接')
            if not self.target:
                if len(targets) != 1:
                    raise PhoneRejected('请选择一台已授权的 HDC 手机。')
                self.target = targets[0]
            if self.target not in targets:
                raise PhoneUnavailable('指定的 HDC 手机未连接')
            ensure_wol_forward(hdc, self.target, port=self.tcp.port, timeout=self.timeout)
        except PhoneUnavailable:
            raise
        except (ConnectionError, TimeoutError) as exc:
            raise PhoneUnavailable('HDC 连接失败或超时') from exc
        except RuntimeError as exc:
            if isinstance(exc, PhoneRejected):
                raise
            if is_connection_failure(exc):
                raise PhoneUnavailable('HDC 连接失败') from exc
            raise PhoneRejected(f'HDC 转发验证失败：{exc}') from exc
        ping = self.request('ping')
        if (not ping['ok'] or ping.get('protocol') != 2 or
                not isinstance(ping.get('capabilities'), list)):
            raise PhoneRejected('手机端 WOL 通知协议不可用，请检查 WOL 版本。')
        return ping['capabilities']

    def request(self, op, **fields):
        try:
            reply = self.tcp.notification_request(op, **fields)
        except (TimeoutError, ConnectionError) as exc:
            raise PhoneUnavailable('WOL 应用未返回完整回执') from exc
        if not reply['ok'] and reply.get('errorCode') == 'REQUEST_CLOSED':
            raise PhoneUnavailable('WOL 请求已中断')
        return reply


@dataclass(frozen=True)
class Fault:
    id: str
    revision: int
    kind: str
    title: str
    body: str
    expires: float


class FaultDelivery:
    def __init__(self, phone, store, sender, log, *, cloud_blocked=None):
        self.phone, self.store, self.sender, self.log = phone, store, sender, log
        self.online = False
        self.registration_due = 0
        self.cloud_paused = False
        self.cloud_blocked = cloud_blocked
        self.last_status = ''

    def status(self, message):
        if message != self.last_status:
            self.last_status = message
            self.log(message)

    def update_pairing(self, record, token):
        if record.token != token and not self.store.save(record.with_token(token), previous=record):
            self.cloud_paused = True

    def register(self, record):
        answer = self.phone.request('pushRegistration', pairingKey=record.key)
        token = answer.get('pushToken')
        if answer['ok'] and isinstance(token, str) and token:
            self.cloud_paused = False
            self.update_pairing(record, token)
            self.registration_due = time.monotonic() + 300
            return
        self.cloud_paused = True
        self.update_pairing(record, '')
        self.registration_due = time.monotonic() + 30
        code = answer.get('errorCode')
        if code in PAIR_AGAIN:
            self.status('WOL 备用推送登记已失效，请重新配对。')
        elif code in DISABLED:
            self.permission_help()
        elif code in ('PUSH_NOT_PROVISIONED', 'PUSH_INVALID_APP_IDENTITY'):
            self.status('WOL 备用推送尚未开通，请检查 AGC 项目、应用身份和签名。')
        elif code in ('PUSH_REGION_UNSUPPORTED', 'PUSH_UNSUPPORTED'):
            self.status('当前手机环境不支持 WOL 备用推送。')
        else:
            self.status('WOL 备用推送登记暂未成功。')

    def permission_help(self):
        self.status('手机通知权限或渠道已关闭，请打开 WOL「工具 → 通知设置」。')

    def fallback(self, fault, is_current):
        if self.cloud_paused or self.cloud_blocked is fault or not is_current():
            return False
        if not self.sender:
            self.status('WOL 本地通道不可达，当前助手未配置云发送服务。')
            return False
        try:
            latest = self.store.load()
            if not latest or latest.target != self.phone.target or not latest.token:
                self.status('WOL 本地通道不可达，缺少这台手机的有效推送登记。请解锁手机重新配对。')
                return False
            ttl = math.ceil(fault.expires - time.monotonic())
            if ttl <= 0:
                return False
            result = self.sender.send(latest.token, fault, ttl, is_current)
            details = f'{fault.kind}，事件 {fault.id}，版本 {fault.revision}'
            huawei = f'，华为业务码 {result.huawei_code}' if result.huawei_code else ''
            request = f'，requestId={result.request_id}' if result.request_id else ''
            if result.outcome == 'accepted':
                self.log(f'WOL 云推送已受理（{details}{huawei}{request}）。')
                return True
            if result.outcome == 'token_invalid':
                self.cloud_paused = True
                self.update_pairing(latest, '')
                self.status(f'发送服务确认 Push Token 已失效，等待手机重连刷新登记（{details}{huawei}{request}）。')
            elif result.outcome == 'kind_not_enabled':
                self.cloud_blocked = fault
                self.log(f'发送服务未开放此故障类型（{details}，KIND_NOT_ENABLED）。保留 Windows 提醒。')
            elif result.outcome != 'cancelled':
                self.status(f'WOL 发送服务未确认受理（{details}，{result.reason}{huawei}{request}）。')
        except (OSError, RuntimeError, ValueError):
            self.status('WOL 备用推送服务或登记暂不可用。')
        return False

    def step(self, fault, is_current):
        """Return whether the version ended, and whether to show Windows fallback."""
        try:
            record = self.store.load()
        except OSError:
            self.status('WOL 配对信息无法读取，请重新配对。')
            record = None
        usb_pair = record.target if record and ':' not in record.target else ''
        try:
            # A detected USB device takes precedence when no task target is known.
            capabilities = self.phone.connect(usb_pair if fault and fault.kind in
                                              ('hdc_disconnected', 'task_paused') else '')
            if 'system-notification-v1' not in capabilities:
                self.cloud_paused = True
                raise PhoneRejected('手机端 WOL 缺少系统通知能力，请升级 WOL。')
            matched = record and record.target == self.phone.target
            if matched:
                if 'push-fallback-v1' not in capabilities:
                    self.cloud_paused = True
                    self.update_pairing(record, '')
                elif not self.online or time.monotonic() >= self.registration_due:
                    try:
                        self.register(record)
                    except PhoneUnavailable:
                        # A registration timeout is separate from the notify result.
                        self.registration_due = 0
            self.online = True
            if not fault or not is_current():
                return False, False
            answer = self.phone.request('notify', eventId=fault.id, revision=fault.revision,
                                        kind=fault.kind, before_write=is_current)
            if (answer.get('eventId') != fault.id or type(answer.get('revision')) is not int or
                    answer['revision'] != fault.revision):
                raise PhoneRejected('WOL 通知回执与当前故障版本不符。')
            code = answer.get('errorCode')
            details = f'{fault.kind}，事件 {fault.id}，版本 {fault.revision}'
            if not answer['ok'] and code in DISABLED:
                self.cloud_paused = True
                self.registration_due = 0
                if matched:
                    latest = self.store.load()
                    if latest and latest.target == record.target and latest.key == record.key:
                        self.update_pairing(latest, '')
                self.log(f'WOL 本地通知结果：{code}（{details}）。')
                self.permission_help()
                return False, True
            if answer['ok'] and answer.get('result') in ACCEPTED:
                self.log(f'WOL 本地通知结果：{answer["result"]}（{details}）。')
                return True, False
            if not answer['ok'] and code == 'INVALID_NOTIFICATION':
                self.status(f'WOL 本地通知结果：INVALID_NOTIFICATION（{details}）。')
                return True, True
            failure = 'PUBLISH_FAILED' if code == 'PUBLISH_FAILED' else 'UNCONFIRMED'
            self.status(f'WOL 本地通知结果：{failure}（{details}）。保留 Windows 提醒并重试。')
            return False, True
        except PhoneUnavailable as exc:
            self.online = False
            if not fault or not is_current():
                return False, False
            self.status(f'WOL 本地通知结果：{exc}（{fault.kind}，事件 {fault.id}，版本 {fault.revision}）。')
            return self.fallback(fault, is_current), True
        except InterruptedError:
            return False, False
        except PhoneRejected as exc:
            self.online = False
            if fault:
                self.status(str(exc))
            return False, bool(fault)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            self.online = False
            if fault:
                self.status('WOL 通知通道配置、登记或回执异常。')
            return False, bool(fault)


def pair_phone(data, hdc, selected, key, stop, env=None, local_port=NOTIFICATION_FORWARD_PORT,
               timeout=30):
    if not PAIRING_KEY.fullmatch(key):
        raise PhoneRejected('配对密钥须为 32 位小写十六进制字符。')
    # 手机登记备用推送要等华为 Push Kit 回执，走 frp 隧道时 4 秒必然超时
    phone = WolPhone(hdc, selected, stop, timeout=timeout, env=env, local_port=local_port)
    capabilities = phone.connect()
    if 'push-fallback-v1' not in capabilities or 'system-notification-v1' not in capabilities:
        raise PhoneRejected('手机端 WOL 缺少备用推送能力，请升级 WOL。')
    reply = phone.request('pushRegistration', pairingKey=key)
    token = reply.get('pushToken')
    if reply['ok'] and isinstance(token, str) and token:
        PairingStore(data).save(Pairing(phone.target, key, token))
        return
    code = reply.get('errorCode')
    if code == 'INVALID_PAIRING_KEY':
        raise PhoneRejected('配对密钥与手机「通知设置」里显示的不一致，请重新复制当前密钥再试。')
    if code in PAIR_AGAIN:
        raise PhoneRejected('配对密钥无效，或手机尚未启用华为备用推送。')
    if code in DISABLED:
        raise PhoneRejected('请先打开 WOL「工具 → 通知设置」中的系统通知及渠道。')
    if code in ('PUSH_NOT_PROVISIONED', 'PUSH_INVALID_APP_IDENTITY'):
        raise PhoneRejected('备用推送尚未开通，请检查 AGC 项目、应用身份和签名。')
    raise PhoneRejected('手机暂未返回可用的备用推送登记。')


def setup_harvest_subscription(data, hdc, selected, stop, log, *, enrollment_code=None):
    store = PairingStore(data)
    pairing = store.load()
    if not pairing or (selected and selected != pairing.target):
        raise PhoneRejected('请先为当前手机配对 WOL 推送。')
    sender = PushSender.from_environment(log)
    public = PublicPushConfig.load(data) if sender is None else None
    if public is None and (sender is None or not sender.url.startswith('https://')):
        raise PhoneRejected('手机订阅需要已配置的 HTTPS 发送服务。')
    phone = WolPhone(hdc, pairing.target, stop, timeout=9)
    if 'harvest-subscription-v1' not in phone.connect():
        raise PhoneRejected('请升级手机「电脑唤醒」后再连接收获订阅。')
    registration = phone.request('pushRegistration', pairingKey=pairing.key)
    token = registration.get('pushToken')
    if not registration['ok'] or not isinstance(token, str) or not token:
        raise PhoneRejected('请在手机上启用备用推送，并重新配对。')
    updated = pairing.with_token(token)
    if public:
        if stop.is_set():
            raise InterruptedError('已取消连接收获订阅。')
        if not enrollment_code:
            existing = public.sender_for(updated)
            if existing:
                existing.harvest_subscription_enabled(token)
                return
            if updated != pairing and not store.save(updated, previous=pairing):
                raise PhoneRejected('电脑配对在配置期间发生变化，请重新连接收获订阅。')
        updated, phone_write = public.register(updated, enrollment_code)
        sender = public.sender_for(updated)
    sender.harvest_subscription_enabled(token)
    config = sender.harvest_subscription_config(token)
    if public:
        config['credential'] = phone_write
    certificate = Path(sender.ca_file).read_text(encoding='ascii') if sender.ca_file else ''
    if len(certificate) > 5000:
        raise PhoneRejected('发送服务的 CA 文件超过手机配置大小限制。')
    reply = phone.request('harvestSubscriptionSetup', pairingKey=pairing.key,
                          subscriptionUrl=config['url'], subscriptionDevice=config['device'],
                          subscriptionCredential=config['credential'], subscriptionCa=certificate)
    if not reply['ok']:
        raise PhoneRejected('手机未保存收获订阅连接，请在手机通知设置检查后重试。')
    if not store.save(updated, previous=pairing):
        raise PhoneRejected('电脑配对在配置期间发生变化，请重新连接收获订阅。')


class WolGardenAlerts:
    """One worker serializes versions and never blocks the garden on phone I/O."""
    def __init__(self, data, log, *, retry_interval=30):
        self.local = GardenAlerts(Path(data) / 'logs' / 'assistant.log', log)
        self.store = PairingStore(data)
        self.sender = PushSender.from_environment(log)
        self.log = log
        self.retry_interval = retry_interval
        self.stop = threading.Event()
        self.changed = threading.Condition()
        self.route = None
        self.fault = None
        self.accepted = None
        self.suspended = False
        self.sequence = self.completed = 0
        self.worker = None

    def _wake(self):
        self.sequence += 1
        if self.worker is None and not self.stop.is_set():
            self.worker = threading.Thread(target=self._run, daemon=True, name='wol-notifications')
            self.worker.start()
        self.changed.notify_all()

    def bind(self, hdc, target='', *, connection_restored=False):
        with self.changed:
            if self.route and self.route[1] and target and self.route[1] != target:
                self.fault = self.accepted = None
            self.route = (hdc, target)
            if connection_restored and self.fault and self.fault.kind == 'hdc_disconnected':
                self.fault = self.accepted = None
            self._wake()

    def warn(self, title, body):
        with self.changed:
            if self.suspended or self.stop.is_set():
                return
            now = time.monotonic()
            old = self.fault if self.fault and self.fault.expires > now else None
            if old and old.title == title:
                return
            self.fault = Fault(old.id if old else uuid.uuid4().hex, old.revision + 1 if old else 1,
                               KINDS[title], title, body, now + FAULT_TTL)
            self.accepted = None
            self._wake()

    def clear(self, *, suspended=None):
        with self.changed:
            if suspended is not None:
                self.suspended = suspended
            self.fault = self.accepted = None
            self._wake()

    def flush(self, timeout=55):
        """Give the final fault one delivery attempt in the one-shot scheduler."""
        with self.changed:
            wanted = self.sequence
            return self.changed.wait_for(lambda: self.completed >= wanted, timeout)

    def close(self):
        with self.changed:
            self.stop.set()
            self.changed.notify_all()

    def _run(self):
        last_route = delivery = None
        seen = -1
        while not self.stop.is_set():
            with self.changed:
                self.changed.wait_for(lambda: self.stop.is_set() or self.sequence != seen,
                                      self.retry_interval)
                if self.stop.is_set():
                    return
                route, seen, fault = self.route, self.sequence, self.fault
                if fault and fault.expires <= time.monotonic():
                    self.fault = self.accepted = fault = None
                pending = fault if self.accepted is not fault else None

            def current():
                with self.changed:
                    return (not self.stop.is_set() and pending is not None and self.fault is pending and
                            self.route == route and pending.expires > time.monotonic())

            if route != last_route:
                blocked = delivery.cloud_blocked if delivery else None
                delivery = (FaultDelivery(WolPhone(*route, self.stop), self.store, self.sender, self.log,
                                          cloud_blocked=blocked) if route else None)
                last_route = route
            if fault is None:
                self.local.clear()
            ended, fallback = delivery.step(pending, current) if delivery else (False, bool(pending))
            if fallback and current():
                self.local.warn(pending.title, pending.body)
            elif ended and current():
                self.local.clear()
            with self.changed:
                if ended and self.fault is pending:
                    self.accepted = pending
                self.completed = seen
                self.changed.notify_all()
