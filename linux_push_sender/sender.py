"""Authenticated WSGI bridge from StarFriendAssistant to Huawei Push Kit V3."""
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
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
            """)
            conn.execute('BEGIN IMMEDIATE')
            columns = {row[1] for row in conn.execute('PRAGMA table_info(deliveries)')}
            if 'request_id' not in columns:
                conn.execute("ALTER TABLE deliveries ADD COLUMN request_id TEXT NOT NULL DEFAULT ''")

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

    def send(self, event, category):
        now = int(time.time())
        device = hashlib.sha256(event.token.encode()).hexdigest()
        # A write transaction serializes acceptance across concurrent requests and survives restarts.
        with closing(sqlite3.connect(self.database, timeout=3)) as conn, conn:
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('BEGIN IMMEDIATE')
            if event.kind == 'harvest_reminder' and not self.subscription_enabled(conn, device):
                return HuaweiResult('subscription_required')
            conn.execute('DELETE FROM events WHERE touched_at < ?', (now - RETENTION,))
            row = conn.execute('SELECT notify_id FROM events WHERE event_id = ?', (event.event_id,)).fetchone()
            if row:
                notify_id = row[0]
                conn.execute('UPDATE events SET touched_at = ? WHERE notify_id = ?', (now, notify_id))
            else:
                notify_id = conn.execute('INSERT INTO events(event_id, touched_at) VALUES(?, ?)',
                                         (event.event_id, now)).lastrowid
            accepted = conn.execute('SELECT highest_revision, request_id FROM deliveries WHERE notify_id = ? AND device = ?',
                                    (notify_id, device)).fetchone()
            if accepted and accepted[0] >= event.revision:
                LOG.info('Sender duplicate kind=%s messageId=%s', event.kind, event.message_id)
                return HuaweiResult('accepted', '80000000', accepted[1] if accepted[0] == event.revision else '')
            ttl = math.ceil(event.deadline - time.monotonic())
            if ttl <= 0:
                return HuaweiResult('expired')
            result = self.upstream.send(event, notify_id, ttl, category)
            if result.outcome == 'accepted':
                conn.execute("""INSERT INTO deliveries (notify_id, device, highest_revision, request_id)
                    VALUES (?, ?, ?, ?) ON CONFLICT(notify_id, device) DO UPDATE
                    SET highest_revision=excluded.highest_revision, request_id=excluded.request_id""",
                             (notify_id, device, event.revision, result.request_id))
            return result


class Sender:
    def __init__(self, bearer, categories, delivery):
        self.authorization = f'Bearer {bearer}'.encode('ascii')
        self.subscription_key = bearer.encode('ascii')
        self.categories, self.delivery = categories, delivery

    def dispatch(self, env):
        method, path = env['REQUEST_METHOD'], env['PATH_INFO']
        if method == 'GET' and path == '/healthz':
            return 200, {'status': 'ok'}
        if method != 'POST' or path not in ('/wol/notify', '/wol/harvest-subscription'):
            return 404, {'errorCode': 'NOT_FOUND'}
        supplied = env.get('HTTP_AUTHORIZATION', '').encode('latin-1')
        if path == '/wol/notify' and not hmac.compare_digest(supplied, self.authorization):
            return 401, {'errorCode': 'UNAUTHORIZED'}
        if env.get('CONTENT_TYPE', '').partition(';')[0].strip().lower() != 'application/json':
            return 415, {'errorCode': 'JSON_REQUIRED'}
        now = time.monotonic()
        try:
            length = int(env.get('CONTENT_LENGTH') or 0)
            if not 1 <= length <= MAX_BODY:
                return 413, {'errorCode': 'INVALID_BODY_SIZE'}
            body = json.loads(env['wsgi.input'].read(length))
            if path == '/wol/harvest-subscription':
                return self.harvest_subscription(body, supplied)
            event = Event.parse(body, now)
        except (KeyError, TypeError, ValueError, OSError):
            return 400, {'errorCode': 'INVALID_EVENT'}
        category = self.categories.get(event.kind)
        if not category:
            LOG.info('Sender rejected reason=KIND_NOT_ENABLED kind=%s messageId=%s', event.kind, event.message_id)
            return 422, {'errorCode': 'KIND_NOT_ENABLED'}
        try:
            result = self.delivery.send(event, category)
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
        credential = hmac.new(self.subscription_key, f'harvest-subscription:{device}'.encode('ascii'),
                              hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, f'Bearer {credential}'.encode('ascii')):
            return 401, {'errorCode': 'UNAUTHORIZED'}
        try:
            return 200, {'enabled': self.delivery.subscription(device, enabled)}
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
    upstream = HuaweiPush(credentials, project, test_message=test_mode == '1')
    return Sender(bearer, categories, Delivery(os.environ['WOL_PUSH_DATABASE'], upstream))
