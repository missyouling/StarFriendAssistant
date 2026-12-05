"""Schedule Windows harvest reminders and deliver them without HDC."""
import ctypes
import hashlib
import json
import math
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from scheduling import (HARVEST_REMINDER, LOCK_PAUSE_REMINDER, REMINDER_START_WINDOW, FarmRunLock, ScheduleError,
                        arm_job, read_job, write_job)
from wol_push import PairingStore, PushSender

HARVEST_TEST_DELAY = 12


@dataclass(frozen=True)
class ReminderPush:
    id: str
    revision: int = 1
    kind: str = HARVEST_REMINDER


def pairing_id(pairing):
    return hashlib.sha256(pairing.key.encode('ascii')).hexdigest()


def reminder_test_data(data, kind=HARVEST_REMINDER):
    folder = 'lock_pause_push_test' if kind == LOCK_PAUSE_REMINDER else 'harvest_push_test'
    return Path(data) / folder


def arm_harvest_reminder(data, root, selected_target, minutes, log, *, test=False):
    try:
        minutes = float(minutes)
        if not .1 <= minutes <= 1440:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ScheduleError('成熟时间须为 0.1 至 1440 分钟。') from exc
    return arm_reminder(data, root, selected_target, log, HARVEST_REMINDER, round(minutes * 60), test=test)


def arm_lock_pause_test(data, root, selected_target, log):
    return arm_reminder(data, root, selected_target, log, LOCK_PAUSE_REMINDER, None, test=True)


def arm_reminder(data, root, selected_target, log, kind, interval, *, test):
    job_data = reminder_test_data(data, kind) if test else Path(data)
    if test:
        job_data.mkdir(exist_ok=True)
    with FarmRunLock(job_data):
        prior = read_job(job_data) or {}
        if test and reminder_test_pending(prior, time.time()):
            raise ScheduleError('已有一次同类推送测试正在等候或发送。')
        if not test and prior.get('kind') == HARVEST_REMINDER and prior.get('status') != 'cancelled':
            raise ScheduleError('外出模式已启用。请先结束外出模式，再设置新提醒。')
        pairing = PairingStore(data).load()
        if not pairing or not pairing.token:
            raise ScheduleError('请先在手机 WOL 开启华为备用推送，并在电脑上完成配对。')
        if selected_target and selected_target != pairing.target:
            raise ScheduleError('当前选择的手机与 WOL 配对设备不一致。')
        sender = PushSender.for_pairing(data, pairing, log) if kind == HARVEST_REMINDER else PushSender.from_environment(log)
        if sender is None:
            raise ScheduleError('请先配置 WOL 发送服务。')
        if kind == HARVEST_REMINDER and not sender.harvest_subscription_enabled(pairing.token):
            raise ScheduleError('请在手机「电脑唤醒 → 通知设置」订阅外出收获提醒。')
        if test:
            due = time.time() + HARVEST_TEST_DELAY
        else:
            try:
                maturity = json.loads((Path(data) / 'farm_maturity.json').read_text(encoding='utf-8'))
                due = float(maturity['maturity_at'])
                if maturity['target'] != pairing.target or not math.isfinite(due) or due <= time.time():
                    raise ValueError
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise ScheduleError('暂无这台手机的可靠成熟时间。请在自动种植完成一轮检查后再设置。') from exc
        job = {'task_name': prior.get('task_name', ''), 'kind': kind,
               'target': pairing.target, 'pairing_id': pairing_id(pairing), 'event_id': uuid.uuid4().hex}
        if interval is not None:
            job['repeat_seconds'] = interval
        if test:
            job['test_once'] = True
        return arm_job(job_data, root, job, math.ceil(due))


def reminder_test_pending(job, now):
    return (job.get('status') in ('armed', 'arming', 'sending') and
            now < job['next_run_at'] + min(REMINDER_START_WINDOW, job.get('repeat_seconds', REMINDER_START_WINDOW)))


def next_harvest_at(job, now):
    first = float(job['next_run_at'])
    interval = job['repeat_seconds']
    cycle = max(0, job.get('last_cycle', -1) + 1, math.floor((now - first) / interval) + 1)
    return first + cycle * interval


def windows_uptime():
    ticks = ctypes.windll.kernel32.GetTickCount64
    ticks.restype = ctypes.c_ulonglong
    return ticks() / 1000


def execute_harvest_reminder(data, log, *, test=False, kind=HARVEST_REMINDER):
    job_data = reminder_test_data(data, kind) if test else Path(data)
    label = '手机锁屏暂停提醒' if kind == LOCK_PAUSE_REMINDER else '外出收获提醒'
    try:
        with FarmRunLock(job_data):
            job = read_job(job_data)
            if not job or job.get('kind') != kind or job.get('status') != 'armed':
                return False
            if bool(job.get('test_once')) != test:
                return False
            due = float(job['next_run_at'])
            now = time.time()
            if not math.isfinite(due) or now < due:
                return False
            interval = job.get('repeat_seconds')
            repeating = interval is not None and not test
            cycle = 0
            window = REMINDER_START_WINDOW
            if interval is not None:
                window = min(window, interval)
                if repeating:
                    cycle = math.floor((now - due) / interval)
                    if cycle <= job.get('last_cycle', -1):
                        return False
                    due += cycle * interval

            def on_time():
                age = time.time() - due
                return 0 <= age < window and age < windows_uptime()

            def finish(status, message):
                job['last_cycle_status' if repeating else 'status'] = status
                if status == 'needs_attention':
                    job['last_error'] = message
                else:
                    job.pop('last_error', None)
                entries = job.get('reminder_logs', [])
                sequence = entries[-1][0] + 1 if entries else 1
                job['reminder_logs'] = [*entries[-9:], [sequence, time.time(), message]]
                write_job(job_data, job)
                log(message)
                return status == 'sent'

            if repeating:
                job['last_cycle'] = cycle
            if not on_time():
                return finish('missed', f'已错过{label}，本轮结束。')
            # Claim before sending so a killed process never replays a request.
            finish('sending', f'正在发送{label}。')
            try:
                store = PairingStore(data)
                pairing = store.load()
                if (not pairing or not pairing.token or pairing.target != job['target']
                        or pairing_id(pairing) != job['pairing_id']):
                    return finish('needs_attention', f'{label}发送失败，原手机的 WOL 配对已变更或失效。')
                sender = PushSender.for_pairing(data, pairing, log) if kind == HARVEST_REMINDER else PushSender.from_environment(log)
                if sender is None:
                    return finish('needs_attention', f'{label}发送失败，WOL 发送服务配置不可用。')
                event_id = job['event_id']
                if cycle:
                    event_id = uuid.uuid5(uuid.UUID(hex=event_id), str(cycle)).hex
                result = sender.send(pairing.token, ReminderPush(event_id, kind=kind), 900, on_time)
                if result.outcome == 'accepted':
                    receipt = f'（requestId={result.request_id}）' if result.request_id else ''
                    return finish('sent', f'华为已受理{label}{receipt}。')
                if result.outcome == 'cancelled':
                    return finish('missed', f'已错过{label}，本轮结束。')
                if result.outcome == 'token_invalid':
                    store.save(pairing.with_token(''), previous=pairing)
                    return finish('needs_attention', f'{label}发送失败，手机推送登记已失效。')
                if result.outcome == 'kind_not_enabled':
                    return finish('needs_attention', f'发送服务尚未启用{label}。')
                if result.reason == 'RATE_LIMITED':
                    return finish('needs_attention', '公开版收获提醒达到发送频率或当日额度，本轮已跳过。')
                if result.reason == 'SUBSCRIPTION_REQUIRED':
                    return finish('needs_attention', '手机未订阅外出收获提醒，本轮已跳过。')
                return finish('needs_attention', f'{label}未获华为受理确认（{result.reason}）。')
            except (OSError, ValueError, KeyError, RuntimeError):
                return finish('needs_attention', f'{label}发送失败，推送服务或配对信息不可用。')
    except (ScheduleError, KeyError, ValueError, TypeError, OSError, ArithmeticError) as exc:
        log(f'{label}无法执行：{exc}')
        return False
