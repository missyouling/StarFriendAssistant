"""Windows side of the one-time WOL Push Kit pairing handshake."""

import hashlib
import re
import secrets
import socket
import threading
import time

import cv2
from PIL import Image, ImageOps

from wol_notifications import PhoneRejected, PhoneUnavailable, WolPhone
from wol_push import PAIRING_KEY, Pairing, PairingStore


CAPABILITY = 'push-pairing-qr-v1'
TTL_SECONDS = 120
QR_PREFIX = 'wol-push-pair:v1'
ERROR_MESSAGES = {
    'PAIRING_BUSY': '手机上已有扫码配对请求，请先完成或取消上一次配对。',
    'PAIRING_EXPIRED': '配对二维码已过期，请关闭窗口后重新打开。',
    'PAIRING_DENIED': '已在手机上拒绝配对。',
    'PAIRING_NOT_FOUND': '手机上的配对申请已失效，请重新开始。',
    'PAIRING_INVALID_PROOF': '手机未能验证本次配对请求，请重新开始。',
    'NOTIFICATION_DISABLED': '请先在手机 WOL「工具 → 通知设置」开启通知授权。',
    'NOTIFICATION_CHANNEL_DISABLED': '请先在手机上开启 WOL 的通知渠道。',
    'PUSH_NOT_PAIRED': '请先在手机 WOL「工具 → 通知设置」启用华为备用推送。',
    'PUSH_NOT_PROVISIONED': '手机的华为备用推送登记尚不可用，请检查 WOL 设置。',
}


def qr_image(payload):
    try:
        modules = Image.fromarray(cv2.QRCodeEncoder_create().encode(payload))
    except (AttributeError, cv2.error) as exc:
        raise PhoneRejected('当前助手无法生成二维码，请使用手动输入。') from exc
    quiet = ImageOps.expand(modules, border=4, fill=255)
    scale = max(1, 280 // quiet.width)
    return quiet.resize((quiet.width * scale, quiet.height * scale), Image.Resampling.NEAREST)


def _check_reply(reply, session_id):
    if reply.get('sessionId') != session_id:
        raise PhoneRejected('手机返回了不匹配的配对会话，请重新开始。')
    if not reply['ok']:
        code = reply.get('errorCode')
        message = ERROR_MESSAGES.get(code) if isinstance(code, str) else None
        raise PhoneRejected(message or '手机未能完成扫码配对，请检查 WOL 的通知设置。')


def pair_phone_with_qr(data, hdc, selected, stop, on_ready, *,
                       env=None, local_port=28766, timeout=10):
    """Notify the UI when the QR is ready. Complete only after credentials are saved."""
    # Keep I/O cancellation separate so closing the dialog can still send a bounded cancel.
    # 网页端点每个账号的本地转发端口不同，必须显式传入，否则连不上隧道。
    phone = WolPhone(hdc, selected, threading.Event(), timeout=timeout,
                     env=env, local_port=local_port)
    if stop.is_set():
        raise InterruptedError('已取消配对。')
    capabilities = phone.connect()
    if CAPABILITY not in capabilities:
        raise PhoneRejected('当前手机 WOL 版本不支持扫码配对。请升级 WOL，或使用手动输入。')
    if not all(capability in capabilities for capability in ('system-notification-v1', 'push-fallback-v1')):
        raise PhoneRejected('当前手机 WOL 缺少备用推送能力，请升级 WOL。')

    session_id = secrets.token_hex(16)
    scan_code = secrets.token_hex(16)
    claim_secret = secrets.token_hex(32)
    computer = re.sub(r'[^A-Za-z0-9._-]', '-', socket.gethostname())[:32].strip('-') or 'Windows'
    deadline = time.monotonic() + TTL_SECONDS
    phone.tcp.deadline = deadline

    def current():
        return not stop.is_set() and time.monotonic() < deadline

    proof = {'sessionId': session_id, 'claimSecret': claim_secret}
    saved = False
    try:
        reply = phone.request('pushPairingBegin', before_write=current, sessionId=session_id,
                              scanHash=hashlib.sha256(scan_code.encode('ascii')).hexdigest(),
                              claimHash=hashlib.sha256(claim_secret.encode('ascii')).hexdigest(),
                              computerName=computer, ttlSeconds=TTL_SECONDS)
        _check_reply(reply, session_id)
        if current():
            on_ready(f'{QR_PREFIX}:{session_id}:{scan_code}', deadline)

        reconnect = False
        while current():
            try:
                if reconnect:
                    # WolPhone retains the first verified HDC target.
                    if CAPABILITY not in phone.connect():
                        raise PhoneRejected('手机 WOL 已停止支持本次扫码配对，请重新开始。')
                    reconnect = False
                reply = phone.request('pushPairingClaim', before_write=current, **proof)
            except PhoneUnavailable:
                reconnect = True
            else:
                _check_reply(reply, session_id)
                state = reply.get('state')
                if state == 'approved':
                    key, token = reply.get('pairingKey'), reply.get('pushToken')
                    if (not isinstance(key, str) or not PAIRING_KEY.fullmatch(key) or
                            not isinstance(token, str) or not token.strip()):
                        raise PhoneRejected('WOL 未返回有效配对凭据，请重新开始。')
                    if not current():
                        break
                    PairingStore(data).save(Pairing(phone.target, key, token))
                    saved = True
                    return
                if state != 'pending':
                    raise PhoneRejected('WOL 返回了未知的配对状态，请重新开始。')
            stop.wait(max(0, min(1, deadline - time.monotonic())))

        if stop.is_set():
            raise InterruptedError('已取消配对。')
        raise PhoneRejected(ERROR_MESSAGES['PAIRING_EXPIRED'])
    finally:
        if time.monotonic() < deadline:
            # 取消/确认要留足往返时间，否则手机侧会留下“配对中”把下一次挡住
            phone.tcp.deadline = max(deadline, time.monotonic() + 6)
            try:
                phone.request('pushPairingAck' if saved else 'pushPairingCancel', **proof)
            except (OSError, RuntimeError, ValueError):
                # The phone expires a stranded session even if HDC is unavailable.
                pass
