"""Authenticated WSGI bridge from StarFriendAssistant to Huawei Push Kit V3."""
import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


LOG = logging.getLogger('wol-push')
AUDIENCE = 'https://oauth-login.cloud.huawei.com/oauth2/v3/token'
KINDS = {
    'hdc_disconnected': ('星友助手连接异常', '检测到 HDC 连接异常，请在电脑上检查连接。'),
    'planting_blocked': ('星友助手种植异常', '种植受阻，请在电脑上查看星友助手。'),
    'task_paused': ('星友助手任务暂停', '任务已暂停，请在电脑上查看星友助手。'),
    'phone_locked_task_paused': ('手机锁屏，任务已暂停', '请手动解锁手机，然后在电脑端星友助手中重新启动任务。'),
    'harvest_reminder': ('【预约提醒】花园收获提醒', '您预约的鸿蒙星空作物预计已成熟，请打开游戏手动收取。'),
}
MAX_BODY = 16384
RETENTION = 7 * 86400
DEFAULT_CATEGORIES = 'hdc_disconnected:DEVICE_REMINDER'
PUBLIC_DEVICE_INTERVAL = 300
PUBLIC_DEVICE_DAILY_LIMIT = 8
ENROLLMENT_TTL = 3600
ENROLLMENT_PEER_LIMIT = 24
ENROLLMENT_GLOBAL_LIMIT = 240
ENROLLMENT_INTERVAL = 3600
DEVICE_ID = re.compile(r'[0-9a-f]{64}')
ENROLLMENT_CODE = re.compile(r'[A-Za-z0-9_-]{32}')
PUSH_CATEGORIES = frozenset((
    'IM', 'VOIP', 'MISS_CALL', 'SUBSCRIPTION', 'TRAVEL', 'HEALTH', 'WORK', 'ACCOUNT',
    'EXPRESS', 'FINANCE', 'DEVICE_REMINDER', 'MAIL', 'MARKETING',
))


def json_bytes(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def jwt_segment(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class HuaweiResult:
    outcome: str
    code: str = ''
    request_id: str = ''


class HuaweiPush:
    def __init__(self, credentials, project, test_message=True, opener=None):
        if not re.fullmatch(r'[0-9]{1,32}', project):
            raise ValueError('Invalid Huawei project ID')
        if str(credentials.get('project_id', credentials.get('projectId', ''))) != project:
            raise ValueError('Huawei credentials do not match the configured project')
        self.key = serialization.load_pem_private_key(credentials['private_key'].encode(), password=None)
        if not isinstance(self.key, rsa.RSAPrivateKey):
            raise ValueError('Huawei credentials require an RSA key')
        self.key_id = credentials['key_id']
        self.account = credentials['sub_account']
        self.url = f'https://push-api.cloud.huawei.com/v3/{project}/messages:send'
        self.test_message = test_message
        self.opener = opener or build_opener(ProxyHandler({}), NoRedirect())
        self.jwt = ''
        self.renew_at = 0

    def authorization(self):
        now = int(time.time())
        if now >= self.renew_at:
            header = {'alg': 'PS256', 'typ': 'JWT', 'kid': self.key_id}
            claims = {'iss': self.account, 'aud': AUDIENCE, 'iat': now, 'exp': now + 3600}
            unsigned = jwt_segment(json_bytes(header)) + b'.' + jwt_segment(json_bytes(claims))
            digest = hashes.SHA256()
            scheme = padding.PSS(mgf=padding.MGF1(digest), salt_length=digest.digest_size)
            self.jwt = (unsigned + b'.' + jwt_segment(self.key.sign(unsigned, scheme, digest))).decode('ascii')
            self.renew_at = now + 3500
        return f'Bearer {self.jwt}'

    def send(self, event, notify_id, ttl, category):
        title, body = KINDS[event.kind]
        payload = {
            'payload': {'notification': {
                'category': category, 'title': title, 'body': body,
                'clickAction': {'actionType': 0}, 'foregroundShow': True,
                'notifyId': notify_id, 'appMessageId': event.message_id,
            }},
            'target': {'token': [event.token]},
            'pushOptions': {'testMessage': self.test_message, 'ttl': ttl},
        }
        request = Request(self.url, data=json_bytes(payload), method='POST', headers={
            'Authorization': self.authorization(), 'Content-Type': 'application/json', 'push-type': '0',
        })
        try:
            try:
                response = self.opener.open(request, timeout=3)
            except HTTPError as exc:
                response = exc
            with response:
                status = response.code
                reply = json.loads(response.read(65537))
        except (OSError, HTTPException, ValueError):
            LOG.warning('Huawei response unavailable kind=%s messageId=%s', event.kind, event.message_id)
            return HuaweiResult('unavailable')
        if not isinstance(reply, dict):
            return HuaweiResult('unavailable')
        raw_code = str(reply.get('code', ''))
        code = raw_code if re.fullmatch(r'[0-9]{8}', raw_code) and raw_code != event.token else ''
        request_id = reply.get('requestId')
        request_id = (request_id if isinstance(request_id, str) and re.fullmatch(r'[0-9]{10,40}', request_id)
                      and request_id != event.token else '')
        accepted = 200 <= status < 300 and raw_code == '80000000'
        LOG.info('Huawei %s kind=%s category=%s messageId=%s http=%d code=%s requestId=%s',
                 'accepted' if accepted else 'rejected', event.kind, category, event.message_id,
                 status, code or '-', request_id or '-')
        if accepted:
            return HuaweiResult('accepted', code, request_id)
        if status == 401 or raw_code == '80200005':
            self.renew_at = 0
        if raw_code in ('80100000', '80300007') and explicitly_invalid(reply.get('msg'), event.token):
            return HuaweiResult('token_invalid', code, request_id)
        outcome = 'unavailable' if status in (401, 429) or status >= 500 or raw_code == '80200005' else 'rejected'
        return HuaweiResult(outcome, code, request_id)


def explicitly_invalid(message, token):
    try:
        details = json.loads(message) if isinstance(message, str) else message
    except ValueError:
        return False
    if not isinstance(details, dict):
        return False
    reasons = details.get('illegalTokens')
    bad_tokens = reasons.get('tokenFormatError') if isinstance(reasons, dict) else None
    return isinstance(bad_tokens, list) and token in bad_tokens


@dataclass(frozen=True, repr=False)
class Event:
    token: str
    event_id: str
    revision: int
    kind: str
    message_id: str
    deadline: float

    @classmethod
    def parse(cls, data, now):
        token, event_id, kind, message_id = (
            data[key] for key in ('pushToken', 'eventId', 'kind', 'appMessageId'))
        revision, ttl = data['revision'], data['ttl']
        if (not isinstance(token, str) or not token.strip() or len(token) > 8192 or
                not isinstance(event_id, str) or not re.fullmatch(r'[0-9A-Za-z_-]{1,40}', event_id) or
                not isinstance(kind, str) or kind not in KINDS or type(revision) is not int or
                not 1 <= revision <= 9007199254740991 or type(ttl) is not int or not 1 <= ttl <= 900 or
                message_id != f'wol_{event_id}_{revision}'):
            raise ValueError('Invalid event')
        return cls(token, event_id, revision, kind, message_id, now + ttl)


class Delivery:
    def __init__(self, database, upstream):
        self.database, self.upstream = database, upstream
        with closing(sqlite3.connect(database, timeout=3)) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS public_device_approvals (
                    device TEXT PRIMARY KEY,
                    subscribed INTEGER NOT NULL DEFAULT 0 CHECK (subscribed IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS public_enrollment_codes (
                    device TEXT PRIMARY KEY,
                    code_hash TEXT NOT NULL,
                    expires INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS public_enrollment_attempts (
                    bucket INTEGER NOT NULL,
                    scope TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    PRIMARY KEY(bucket, scope)
                );
                CREATE TABLE IF NOT EXISTS events (
                    notify_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    touched_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    notify_id INTEGER REFERENCES events(notify_id) ON DELETE CASCADE,
                    device TEXT NOT NULL,
                    highest_revision INTEGER NOT NULL,
                    request_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(notify_id, device)
                );
                CREATE TABLE IF NOT EXISTS harvest_subscriptions (
                    device TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS public_push_limits (
                    day INTEGER NOT NULL,
                    scope TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    last_attempt INTEGER NOT NULL,
                    PRIMARY KEY(day, scope)
                );
            """)
            conn.execute('BEGIN IMMEDIATE')
            columns = {row[1] for row in conn.execute('PRAGMA table_info(deliveries)')}
            if 'request_id' not in columns:
                conn.execute("ALTER TABLE deliveries ADD COLUMN request_id TEXT NOT NULL DEFAULT ''")

    def issue_enrollment(self, device, now):
        code = secrets.token_urlsafe(24)
        digest = hashlib.sha256(code.encode('ascii')).hexdigest()
        with closing(sqlite3.connect(self.database, timeout=3)) as conn, conn:
            conn.execute('DELETE FROM public_enrollment_codes WHERE expires <= ?', (now,))
            conn.execute("""INSERT INTO public_enrollment_codes VALUES (?, ?, ?)
                ON CONFLICT(device) DO UPDATE SET code_hash=excluded.code_hash, expires=excluded.expires""",
                         (device, digest, now + ENROLLMENT_TTL))
        return code

    def redeem_enrollment(self, device, code, peer, now):
        bucket = now // ENROLLMENT_INTERVAL
        scopes = (('all', ENROLLMENT_GLOBAL_LIMIT), (peer, ENROLLMENT_PEER_LIMIT))
        with closing(sqlite3.connect(self.database, timeout=3)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM public_enrollment_attempts WHERE bucket < ?', (bucket,))
            for scope, limit in scopes:
                row = conn.execute('SELECT attempts FROM public_enrollment_attempts WHERE bucket=? AND scope=?',
                                   (bucket, scope)).fetchone()
                if row and row[0] >= limit:
                    return 'rate_limited'
            conn.executemany("""INSERT INTO public_enrollment_attempts VALUES (?, ?, 1)
                ON CONFLICT(bucket, scope) DO UPDATE SET attempts=attempts+1""",
                             ((bucket, scope) for scope, _ in scopes))
            digest = hashlib.sha256(code.encode('ascii')).hexdigest()
            redeemed = conn.execute('DELETE FROM public_enrollment_codes WHERE device=? AND code_hash=? AND expires>?',
                                    (device, digest, now)).rowcount
            if not redeemed:
                return 'unauthorized'
            conn.execute('INSERT OR IGNORE INTO public_device_approvals (device) VALUES (?)', (device,))
            return 'approved'

    def public_approved(self, device):
        with closing(sqlite3.connect(self.database, timeout=3)) as conn:
            return conn.execute('SELECT 1 FROM public_device_approvals WHERE device=?', (device,)).fetchone() is not None

    def public_subscription(self, device, enabled):
        with closing(sqlite3.connect(self.database, timeout=3)) as conn, conn:
            if enabled is not None:
                conn.execute('UPDATE public_device_approvals SET subscribed=? WHERE device=?', (enabled, device))
            row = conn.execute('SELECT subscribed FROM public_device_approvals WHERE device=?', (device,)).fetchone()
            return bool(row[0]) if row is not None else None

    def subscription(self, device, enabled=None):
        with closing(sqlite3.connect(self.database, timeout=3)) as conn, conn:
            if enabled is not None:
                conn.execute("""INSERT INTO harvest_subscriptions VALUES (?, ?)
                    ON CONFLICT(device) DO UPDATE SET enabled=excluded.enabled""", (device, enabled))
            return self.subscription_enabled(conn, device)

    @staticmethod
    def subscription_enabled(conn, device):
        row = conn.execute('SELECT enabled FROM harvest_subscriptions WHERE device = ?', (device,)).fetchone()
        return row is not None and bool(row[0])

    @staticmethod
    def reserve_public_push(conn, device, now, daily_limit):
        day = now // 86400
        conn.execute('DELETE FROM public_push_limits WHERE day < ?', (day - 1,))
        last = conn.execute('SELECT MAX(last_attempt) FROM public_push_limits WHERE scope = ? AND day >= ?',
                            (device, day - 1)).fetchone()[0]
        if last is not None and now - last < PUBLIC_DEVICE_INTERVAL:
            return False
        limits = ((device, PUBLIC_DEVICE_DAILY_LIMIT), ('all', daily_limit))
        for scope, limit in limits:
            row = conn.execute('SELECT attempts FROM public_push_limits WHERE day = ? AND scope = ?',
                               (day, scope)).fetchone()
            if row and row[0] >= limit:
                return False
        conn.executemany("""INSERT INTO public_push_limits VALUES (?, ?, 1, ?)
            ON CONFLICT(day, scope) DO UPDATE SET attempts=attempts+1, last_attempt=excluded.last_attempt""",
                         ((day, scope, now) for scope, _ in limits))
        return True

    def send(self, event, category, *, public_limit=0):
        now = int(time.time())
        device = hashlib.sha256(event.token.encode()).hexdigest()
        # A write transaction serializes acceptance across concurrent requests and survives restarts.
        with closing(sqlite3.connect(self.database, timeout=3)) as conn, conn:
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('BEGIN IMMEDIATE')
            if event.kind == 'harvest_reminder':
                if public_limit:
                    row = conn.execute('SELECT subscribed FROM public_device_approvals WHERE device=?', (device,)).fetchone()
                    subscribed = row is not None and bool(row[0])
                else:
                    subscribed = self.subscription_enabled(conn, device)
                if not subscribed:
                    return HuaweiResult('subscription_required')
            conn.execute('DELETE FROM events WHERE touched_at < ?', (now - RETENTION,))
            # Public clients choose event IDs. Namespace them by destination.
            event_key = f'{device}:{event.event_id}' if public_limit else event.event_id
            row = conn.execute('SELECT notify_id FROM events WHERE event_id = ?', (event_key,)).fetchone()
            if row:
                notify_id = row[0]
                accepted = conn.execute('SELECT highest_revision, request_id FROM deliveries WHERE notify_id = ? AND device = ?',
                                        (notify_id, device)).fetchone()
                if accepted and accepted[0] >= event.revision:
                    LOG.info('Sender duplicate kind=%s messageId=%s', event.kind, event.message_id)
                    return HuaweiResult('accepted', '80000000', accepted[1] if accepted[0] == event.revision else '')
            ttl = math.ceil(event.deadline - time.monotonic())
            if ttl <= 0:
                return HuaweiResult('expired')
            if public_limit and not self.reserve_public_push(conn, device, now, public_limit):
                return HuaweiResult('rate_limited')
            if row:
                conn.execute('UPDATE events SET touched_at = ? WHERE notify_id = ?', (now, notify_id))
            else:
                notify_id = conn.execute('INSERT INTO events(event_id, touched_at) VALUES(?, ?)',
                                         (event_key, now)).lastrowid
            result = self.upstream.send(event, notify_id, ttl, category)
            if result.outcome == 'accepted':
                conn.execute("""INSERT INTO deliveries (notify_id, device, highest_revision, request_id)
                    VALUES (?, ?, ?, ?) ON CONFLICT(notify_id, device) DO UPDATE
                    SET highest_revision=excluded.highest_revision, request_id=excluded.request_id""",
                             (notify_id, device, event.revision, result.request_id))
            return result


class Sender:
    def __init__(self, bearer, categories, delivery, *, public_limit=0):
        self.authorization = f'Bearer {bearer}'.encode('ascii')
        self.subscription_key = bearer.encode('ascii')
        self.categories, self.delivery = categories, delivery
        self.public_limit = public_limit

    def credential(self, purpose, device):
        return hmac.new(self.subscription_key, f'{purpose}:{device}'.encode('ascii'), hashlib.sha256).hexdigest()

    @staticmethod
    def authorized(supplied, credential):
        return hmac.compare_digest(supplied, f'Bearer {credential}'.encode('ascii'))

    def register(self, body, address):
        token = body['pushToken']
        if not isinstance(token, str) or not token.strip() or len(token) > 8192:
            return 400, {'errorCode': 'INVALID_EVENT'}
        if 'harvest_reminder' not in self.categories:
            return 422, {'errorCode': 'KIND_NOT_ENABLED'}
        device = hashlib.sha256(token.encode()).hexdigest()
        send = self.credential('public-harvest-send-v2', device)
        try:
            code = body.get('enrollmentCode')
            if not isinstance(code, str) or not ENROLLMENT_CODE.fullmatch(code):
                return 401, {'errorCode': 'ENROLLMENT_REQUIRED'}
            try:
                address = ipaddress.ip_address(address)
                mapped = getattr(address, 'ipv4_mapped', None)
                # Group IPv6 peers by /64. Use the socket peer and ignore forwarded headers.
                peer = str(mapped or (ipaddress.ip_network(f'{address}/64', strict=False)
                                      if address.version == 6 else address))
            except ValueError:
                peer = 'unknown'
            result = self.delivery.redeem_enrollment(device, code, peer, int(time.time()))
            if result == 'rate_limited':
                return 429, {'errorCode': 'ENROLLMENT_RATE_LIMITED'}
            if result != 'approved':
                return 401, {'errorCode': 'ENROLLMENT_REQUIRED'}
            return 200, {'device': device, 'sendCredential': send,
                         'readCredential': self.credential('public-harvest-read-v2', device),
                         'writeCredential': self.credential('public-harvest-write-v2', device)}
        except (OSError, sqlite3.Error):
            return 503, {'errorCode': 'PUSH_UNAVAILABLE'}

    def dispatch(self, env):
        method, path = env['REQUEST_METHOD'], env['PATH_INFO']
        if method == 'GET' and path == '/healthz':
            return 200, {'status': 'ok'}
        paths = ('/wol/notify', '/wol/harvest-subscription')
        if self.public_limit:
            paths += ('/wol/register-device',)
        if method != 'POST' or path not in paths:
            return 404, {'errorCode': 'NOT_FOUND'}
        supplied = env.get('HTTP_AUTHORIZATION', '').encode('latin-1')
        operator = hmac.compare_digest(supplied, self.authorization)
        if path == '/wol/notify' and not operator and not (self.public_limit and re.fullmatch(rb'Bearer [0-9a-f]{64}', supplied)):
            return 401, {'errorCode': 'UNAUTHORIZED'}
        if env.get('CONTENT_TYPE', '').partition(';')[0].strip().lower() != 'application/json':
            return 415, {'errorCode': 'JSON_REQUIRED'}
        now = time.monotonic()
        try:
            length = int(env.get('CONTENT_LENGTH') or 0)
            if not 1 <= length <= MAX_BODY:
                return 413, {'errorCode': 'INVALID_BODY_SIZE'}
            body = json.loads(env['wsgi.input'].read(length))
            if path == '/wol/register-device':
                return self.register(body, env.get('REMOTE_ADDR', ''))
            if path == '/wol/harvest-subscription':
                return self.harvest_subscription(body, supplied)
            event = Event.parse(body, now)
        except (KeyError, TypeError, ValueError, OSError):
            return 400, {'errorCode': 'INVALID_EVENT'}
        if not operator:
            device = hashlib.sha256(event.token.encode()).hexdigest()
            if event.kind != 'harvest_reminder' or not self.authorized(supplied, self.credential('public-harvest-send-v2', device)):
                return 401, {'errorCode': 'UNAUTHORIZED'}
        category = self.categories.get(event.kind)
        if not category:
            LOG.info('Sender rejected reason=KIND_NOT_ENABLED kind=%s messageId=%s', event.kind, event.message_id)
            return 422, {'errorCode': 'KIND_NOT_ENABLED'}
        try:
            if not operator and not self.delivery.public_approved(device):
                return 401, {'errorCode': 'UNAUTHORIZED'}
            result = self.delivery.send(event, category, public_limit=0 if operator else self.public_limit)
        except (OSError, sqlite3.Error):
            LOG.warning('Delivery database unavailable')
            result = HuaweiResult('unavailable')
        status, reply = {
            'accepted': (200, {'code': '80000000'}),
            'token_invalid': (200, {'errorCode': 'TOKEN_INVALID'}),
            'expired': (409, {'errorCode': 'EVENT_EXPIRED'}),
            'unavailable': (503, {'errorCode': 'PUSH_UNAVAILABLE'}),
            'rejected': (422, {'errorCode': 'PUSH_REJECTED'}),
            'subscription_required': (403, {'errorCode': 'SUBSCRIPTION_REQUIRED'}),
            'rate_limited': (429, {'errorCode': 'RATE_LIMITED'}),
        }[result.outcome]
        if result.code and result.outcome != 'accepted':
            reply['huaweiCode'] = result.code
        if result.request_id:
            reply['requestId'] = result.request_id
        return status, reply

    def harvest_subscription(self, body, supplied):
        device = body['device']
        enabled = body.get('enabled')
        if (not isinstance(device, str) or not re.fullmatch('[0-9a-f]{64}', device)
                or ('enabled' in body and type(enabled) is not bool)):
            return 400, {'errorCode': 'INVALID_EVENT'}
        legacy = self.authorized(supplied, self.credential('harvest-subscription', device))
        write = self.authorized(supplied, self.credential('public-harvest-write-v2', device))
        read = enabled is None and self.authorized(supplied, self.credential('public-harvest-read-v2', device))
        try:
            if legacy:
                return 200, {'enabled': self.delivery.subscription(device, enabled)}
            if self.public_limit and (write or read):
                subscribed = self.delivery.public_subscription(device, enabled)
                if subscribed is not None:
                    return 200, {'enabled': subscribed}
            return 401, {'errorCode': 'UNAUTHORIZED'}
        except (OSError, sqlite3.Error):
            return 503, {'errorCode': 'PUSH_UNAVAILABLE'}

    def __call__(self, env, start_response):
        status, reply = self.dispatch(env)
        body = json_bytes(reply)
        start_response(f'{status} {HTTPStatus(status).phrase}', [
            ('Content-Type', 'application/json'), ('Content-Length', str(len(body))),
            ('Cache-Control', 'no-store'),
        ])
        return [body]


def enabled_categories(kinds_config, categories_config):
    kinds = {name.strip() for name in kinds_config.split(',') if name.strip()}
    categories = {}
    for entry in categories_config.split(','):
        if not entry.strip():
            continue
        kind, _, category = (part.strip() for part in entry.partition(':'))
        if kind not in KINDS or kind in categories or category not in PUSH_CATEGORIES:
            raise ValueError('Invalid WOL notification category mapping')
        if kind == 'phone_locked_task_paused' and category != 'WORK':
            raise ValueError('The phone lock pause notification requires the WORK category')
        if kind == 'harvest_reminder' and category not in ('MARKETING', 'SUBSCRIPTION'):
            raise ValueError('Invalid harvest reminder category')
        categories[kind] = category
    if not kinds <= categories.keys():
        raise ValueError('Every enabled WOL notification kind requires an explicit category mapping')
    return {kind: categories[kind] for kind in sorted(kinds)}


def create_app():
    project = os.environ['WOL_PUSH_PROJECT']
    bearer = Path(os.environ['WOL_PUSH_BEARER_FILE']).read_text(encoding='ascii').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,}', bearer):
        raise ValueError('Invalid WOL sender bearer configuration')
    credentials = json.loads(Path(os.environ['WOL_PUSH_KEY_FILE']).read_text(encoding='utf-8-sig'))
    categories = enabled_categories(os.environ.get('WOL_PUSH_KINDS', 'hdc_disconnected'),
                                    os.environ.get('WOL_PUSH_CATEGORIES', DEFAULT_CATEGORIES))
    test_mode = os.environ.get('WOL_PUSH_TEST_MESSAGE', '1')
    if test_mode not in ('0', '1'):
        raise ValueError('Invalid WOL test message configuration')
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    LOG.info('Sender policy categories=%s testMessage=%s', categories, test_mode == '1')
    public_limit = int(os.environ.get('WOL_PUSH_PUBLIC_DAILY_LIMIT', '0'))
    if public_limit < 0:
        raise ValueError('Invalid public push daily limit')
    upstream = HuaweiPush(credentials, project, test_message=test_mode == '1')
    return Sender(bearer, categories, Delivery(os.environ['WOL_PUSH_DATABASE'], upstream), public_limit=public_limit)


def main():
    parser = argparse.ArgumentParser(description='Issue a one-hour, single-use WOL device enrollment code.')
    parser.add_argument('device', help='Device ID shown by the Windows assistant')
    args = parser.parse_args()
    if not DEVICE_ID.fullmatch(args.device):
        parser.error('Expected a 64-character lowercase hexadecimal device ID')
    if int(os.environ.get('WOL_PUSH_PUBLIC_DAILY_LIMIT', '0')) < 1:
        parser.error('Public push is disabled')
    delivery = Delivery(os.environ['WOL_PUSH_DATABASE'], None)
    print(delivery.issue_enrollment(args.device, int(time.time())))


if __name__ == '__main__':
    main()
