"""Windows pairing storage and the authenticated business sender client."""
import ctypes
import hashlib
import hmac
import json
import os
import re
import ssl
import uuid
from ctypes import wintypes
from dataclasses import asdict, dataclass, replace
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

from wol_control import WolControlLock


PAIRING_KEY = re.compile(r'[0-9a-f]{32}')
DEVICE_CREDENTIAL = re.compile(r'[0-9a-f]{64}')
ENROLLMENT_CODE = re.compile(r'[A-Za-z0-9_-]{32}')


class EnrollmentRequired(RuntimeError):
    pass


def public_device_id(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _sender_setting(name):
    if name in os.environ:
        return os.environ[name]
    if os.name != 'nt':
        return ''
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
            value, kind = winreg.QueryValueEx(key, name)
    except OSError:
        return ''
    if not isinstance(value, str):
        return ''
    return os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value


@dataclass(frozen=True, repr=False)
class Pairing:
    target: str
    key: str
    token: str = ''
    public_send: str = ''
    public_subscription: str = ''
    public_version: int = 0

    def with_token(self, token):
        if self.token == token:
            return self
        return replace(self, token=token, public_send='', public_subscription='', public_version=0)


def _dpapi(data, decrypt=False):
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.c_void_p)]

    if os.name != 'nt':
        # 云主机没有 DPAPI：改用 0600 权限 + 明确前缀，别把它当成加密数据
        if decrypt:
            if not data.startswith(b'SFA1\n'):
                raise OSError('WOL 配对信息格式不支持')
            return data[5:]
        return b'SFA1\n' + data
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    result = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError('WOL 配对信息的 DPAPI 操作失败')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


class PairingStore:
    def __init__(self, data):
        self.path = Path(data) / 'wol_pairing.bin'
        self.folder = self.path.parent

    def load(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            record = Pairing(**json.loads(_dpapi(raw, decrypt=True)))
            if (not isinstance(record.target, str) or not record.target or
                    not isinstance(record.token, str) or not PAIRING_KEY.fullmatch(record.key) or
                    record.public_version not in (0, 2) or
                    bool(record.public_send) != bool(record.public_subscription) or
                    any(not isinstance(value, str) or (value and not DEVICE_CREDENTIAL.fullmatch(value))
                        for value in (record.public_send, record.public_subscription))):
                raise ValueError
            return record
        except (TypeError, ValueError) as exc:
            raise OSError('WOL 配对信息无法读取') from exc

    def save(self, record, *, previous=None):
        lock = WolControlLock(self.folder)
        lock.path = self.folder / 'wol_pairing.lock'
        with lock:
            if previous is not None and self.load() != previous:
                return False
            temp = self.path.with_name(f'wol_pairing_{uuid.uuid4().hex}.tmp')
            try:
                temp.write_bytes(_dpapi(json.dumps(asdict(record)).encode('utf-8')))
                temp.replace(self.path)
                os.chmod(self.path, 0o600)
            finally:
                temp.unlink(missing_ok=True)
            return True

    def forget(self):
        lock = WolControlLock(self.folder)
        lock.path = self.folder / 'wol_pairing.lock'
        with lock:
            self.path.unlink(missing_ok=True)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class PushResult:
    outcome: str
    reason: str = ''
    huawei_code: str = ''
    request_id: str = ''


def _push_result(status, reply, token, bearer):
    reply = reply if isinstance(reply, dict) else {}
    reason = reply.get('errorCode')
    if reason not in ('KIND_NOT_ENABLED', 'PUSH_REJECTED', 'PUSH_UNAVAILABLE', 'TOKEN_INVALID',
                      'UNAUTHORIZED', 'INVALID_EVENT', 'EVENT_EXPIRED', 'INVALID_BODY_SIZE',
                      'JSON_REQUIRED', 'NOT_FOUND', 'SUBSCRIPTION_REQUIRED', 'RATE_LIMITED'):
        reason = f'HTTP_{status}'
    code = reply.get('huaweiCode', reply.get('code'))
    request_id = reply.get('requestId')
    secrets = (token, bearer)
    code = code if isinstance(code, str) and re.fullmatch(r'[0-9]{8}', code) and code not in secrets else ''
    request_id = (request_id if isinstance(request_id, str) and
                  re.fullmatch(r'[0-9]{10,40}', request_id) and request_id not in secrets else '')
    if 200 <= status < 300 and str(reply.get('code')) == '80000000':
        return PushResult('accepted', huawei_code=code, request_id=request_id)
    if 200 <= status < 300 and reason == 'TOKEN_INVALID':
        return PushResult('token_invalid', reason, code, request_id)
    if status == 422 and reason == 'KIND_NOT_ENABLED':
        return PushResult('kind_not_enabled', reason)
    outcome = 'unavailable' if status in (429, 500, 502, 503, 504) else 'rejected'
    return PushResult(outcome, reason, code, request_id)


class PushSender:
    """The business service forwards this request to Huawei and returns its business code."""
    def __init__(self, url, bearer, *, mock=False, timeout=5, ca_file=None):
        parsed = urlsplit(url)
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None or
                parsed.fragment or not bearer or not re.fullmatch(r'[!-~]+', bearer)):
            raise ValueError('WOL 发送服务配置无效')
        if mock:
            if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1':
                raise ValueError('模拟发送服务须使用 IPv4 回环 HTTP')
        elif parsed.scheme != 'https':
            raise ValueError('WOL 发送服务要求 HTTPS')
        self.url, self.bearer, self.timeout = url, bearer, timeout
        self.ca_file = ca_file
        self.opener = _sender_opener(ca_file if not mock else None)

    @classmethod
    def from_environment(cls, log):
        url = _sender_setting('STARFRIEND_WOL_PUSH_URL').strip()
        if not url:
            return None
        try:
            return cls(url, _sender_setting('STARFRIEND_WOL_PUSH_BEARER'),
                       mock=_sender_setting('STARFRIEND_WOL_PUSH_MOCK') == '1',
                       ca_file=_sender_setting('STARFRIEND_WOL_PUSH_CA_FILE') or None)
        except (OSError, ValueError):
            log('WOL 发送服务配置无效，请检查地址、模式、发送鉴权和 CA 文件。')
            return None

    @classmethod
    def for_pairing(cls, data, pairing, log):
        operator = cls.from_environment(log)
        if operator is not None:
            return operator
        public = PublicPushConfig.load(data)
        return public.sender_for(pairing) if public else None

    def harvest_subscription_config(self, token):
        parsed = urlsplit(self.url)
        device = hashlib.sha256(token.encode()).hexdigest()
        credential = hmac.new(self.bearer.encode('ascii'), f'harvest-subscription:{device}'.encode('ascii'),
                              hashlib.sha256).hexdigest()
        return dict(url=urlunsplit((parsed.scheme, parsed.netloc, '/wol/harvest-subscription', '', '')),
                    device=device, credential=credential)

    def harvest_subscription_enabled(self, token):
        config = self.harvest_subscription_config(token)
        request = Request(config['url'], json.dumps({'device': config['device']}).encode('ascii'),
                          headers={'Authorization': 'Bearer ' + config['credential'],
                                   'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                enabled = json.loads(response.read(2048))['enabled']
                if type(enabled) is bool:
                    return enabled
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            pass
        raise RuntimeError('无法查询收获提醒订阅，请检查发送服务是否已更新。')

    def send(self, token, event, ttl, is_current):
        payload = {
            'pushToken': token,
            'eventId': event.id,
            'revision': event.revision,
            'kind': event.kind,
            'appMessageId': f'wol_{event.id}_{event.revision}',
            'ttl': ttl,
        }
        try:
            request = Request(self.url, json.dumps(payload).encode('ascii'), method='POST',
                              headers={'Authorization': f'Bearer {self.bearer}',
                                       'Content-Type': 'application/json'})
            if not is_current():
                return PushResult('cancelled')
            with self.opener.open(request, timeout=self.timeout) as response:
                reply = json.loads(response.read(65537))
                return _push_result(response.status, reply, token, self.bearer)
        except HTTPError as exc:
            try:
                reply = json.loads(exc.read(65537))
            except (HTTPException, OSError, ValueError):
                reply = None
            finally:
                exc.close()
            return _push_result(exc.code, reply, token, self.bearer)
        except (URLError, HTTPException, OSError, ValueError):
            return PushResult('unavailable', 'TRANSPORT_OR_INVALID_RESPONSE')


def _sender_opener(ca_file):
    handlers = [ProxyHandler({}), _NoRedirect()]
    if ca_file:
        handlers.append(HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)))
    return build_opener(*handlers)


@dataclass(frozen=True)
class PublicPushConfig:
    url: str
    ca_file: Path | None = None

    @classmethod
    def load(cls, data):
        folder = Path(data).parent
        try:
            config = json.loads((folder / 'wol-public.json').read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            return None
        url = config['url']
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or
                parsed.path != '/wol/notify' or parsed.query or parsed.fragment or
                config.get('ca') not in (None, 'wol-public-ca.crt')):
            raise ValueError('公开版 WOL HTTPS 配置无效。')
        if config.get('ca'):
            ca = folder / config['ca']
            if not ca.is_file() or ca.stat().st_size > 5000:
                raise ValueError('公开版 WOL CA 文件缺失或超出手机限制。')
            return cls(url, ca)
        return cls(url)

    def sender_for(self, pairing):
        if pairing and pairing.token and pairing.public_send and pairing.public_subscription and pairing.public_version == 2:
            return PublicPushSender(self, pairing)
        return None

    def register(self, pairing, code):
        device = public_device_id(pairing.token)
        if not code or not ENROLLMENT_CODE.fullmatch(code):
            raise EnrollmentRequired(f'请将设备 ID {device} 提供给运营方，再使用一次性授权码连接收获订阅。')
        url = urlsplit(self.url)._replace(path='/wol/register-device').geturl()
        request = Request(url, json.dumps({'pushToken': pairing.token, 'enrollmentCode': code}).encode('ascii'),
                          headers={'Content-Type': 'application/json'})
        try:
            with _sender_opener(self.ca_file).open(request, timeout=5) as response:
                result = json.loads(response.read(2048))
            send, read, write = (result[key] for key in ('sendCredential', 'readCredential', 'writeCredential'))
            if (result['device'] != device or not all(DEVICE_CREDENTIAL.fullmatch(key) for key in (send, read, write))
                    or len({send, read, write}) != 3):
                raise ValueError
            return replace(pairing, public_send=send, public_subscription=read, public_version=2), write
        except HTTPError as exc:
            with exc:
                if exc.code == 401:
                    raise EnrollmentRequired('授权码无效、过期或已使用，请向运营方获取新的授权码。') from None
                if exc.code == 429:
                    raise RuntimeError('云服务登记次数已达上限，请稍后重试。') from None
            raise RuntimeError('公开版云服务登记失败，请稍后重试。') from None
        except (OSError, HTTPException, KeyError, TypeError, ValueError):
            raise RuntimeError('公开版云服务登记失败，请检查网络或联系运营方。') from None


class PublicPushSender(PushSender):
    def __init__(self, config, pairing):
        super().__init__(config.url, pairing.public_send, ca_file=config.ca_file)
        self.device = hashlib.sha256(pairing.token.encode()).hexdigest()
        self.subscription_credential = pairing.public_subscription

    def harvest_subscription_config(self, token):
        if hashlib.sha256(token.encode()).hexdigest() != self.device:
            raise ValueError('手机推送登记已变化，请重新连接收获订阅。')
        url = urlsplit(self.url)._replace(path='/wol/harvest-subscription').geturl()
        return dict(url=url, device=self.device, credential=self.subscription_credential)

    def send(self, token, event, ttl, is_current):
        if event.kind != 'harvest_reminder' or hashlib.sha256(token.encode()).hexdigest() != self.device:
            return PushResult('rejected', 'UNAUTHORIZED')
        return super().send(token, event, ttl, is_current)
