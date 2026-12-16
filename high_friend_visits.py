"""Local visit observations and explicit, device-scoped revisit estimates.

A crop's full growth duration is not a reading of its remaining time.  The
estimated-cycle policy below is only armed after a complete, game-confirmed
collection and a fresh empty-scissors view.  It never changes receipt journals.
"""
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import RLock
import time

_LOCK = RLock()
_MAX_DELAY = 7 * 86400


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def estimated_cycle_seconds(crop, configured_minutes=None):
    """Only exact catalog names or an explicit positive configured policy.

    A similarly named crop is not a duration match. None means unknown; zero
    explicitly disables the estimate rather than falling back to the catalog.
    """
    if configured_minutes is not None:
        if not _number(configured_minutes) or not 0 < configured_minutes <= _MAX_DELAY / 60:
            return None
        return float(configured_minutes) * 60
    from crops import PRESETS
    preset = PRESETS.get(crop) if isinstance(crop, str) else None
    return float(preset[0]) * 60 if preset else None


def _policy_entries(data, filename='revisit_policy.json'):
    path = Path(data) / 'high_friends' / filename
    try:
        if path.stat().st_size > 65536:
            return None
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('crops'), dict):
            return None
        entries = value['crops']
        if any(not _policy_crop(crop) or not isinstance(minutes, int) or isinstance(minutes, bool) or
               not 0 <= minutes <= _MAX_DELAY // 60 for crop, minutes in entries.items()):
            return None
        return entries
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError):
        return None


def _policy_crop(crop):
    return (isinstance(crop, str) and 0 < len(crop) <= 128 and crop == crop.strip() and
            all(c.isprintable() for c in crop))


def configured_cooldown_minutes(data, crop):
    """None = exact catalog default, 0 = disabled, integer = explicit minutes.

    Unreadable policy returns disabled, not the catalog default. This permits
    normal visits instead of silently imposing a delay the user cannot inspect.
    """
    if not _policy_crop(crop):
        return 0
    with _LOCK:
        entries = _policy_entries(data)
        return 0 if entries is None else entries.get(crop)


def set_cooldown_minutes(data, crop, minutes):
    """Persist only this exact crop's policy. None removes its override."""
    return _set_policy(data, crop, minutes, 'revisit_policy.json')


def growth_priority_minutes(data, crop):
    """Per-crop return interval from a positive growing observation; 0 is off."""
    if not _policy_crop(crop):
        return 0
    with _LOCK:
        entries = _policy_entries(data, 'growth_priority.json')
        return entries.get(crop, 0) if entries is not None else 0


def set_growth_priority_minutes(data, crop, minutes):
    return _set_policy(data, crop, minutes, 'growth_priority.json')


def _set_policy(data, crop, minutes, filename):
    if (not _policy_crop(crop) or minutes is not None and
            (not isinstance(minutes, int) or isinstance(minutes, bool) or not 0 <= minutes <= _MAX_DELAY // 60)):
        return False
    with _LOCK:
        entries = _policy_entries(data, filename)
        if entries is None:
            return False
        if minutes is None:
            entries.pop(crop, None)
        else:
            entries[crop] = minutes
        path = Path(data) / 'high_friends' / filename
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({'version': 1, 'crops': entries}, ensure_ascii=False, indent=2).encode('utf-8')
            with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            return True
        except OSError:
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


@dataclass(frozen=True)
class VisitDelay:
    until: float
    observed_at: float
    remaining_seconds: float
    source: str
    crop: str

    @property
    def cycle_seconds(self):
        return self.until - self.observed_at


def growth_revisit_schedule(record, crop, minutes, now):
    """Current policy applied to the latest observation, including expired due time.

    None means no eligible observation/policy, not 'due now'. This is a local
    estimate, never a claim that the crop has matured or permission to collect.
    """
    if (not isinstance(record, dict) or not _number(now) or
            not _number(minutes) or not 0 < minutes <= _MAX_DELAY / 60):
        return None
    seen, checked = record.get('observed_at'), record.get('last_checked_at')
    if not (record.get('requested_crop') == record.get('observed_crop') == crop
            and record.get('crop_match') == 'target'
            and record.get('growth_stage') == 'growing'
            and record.get('outcome') == 'observed'
            and record.get('scissors_known') is True
            and type(record.get('visible_scissors')) is int
            and record['visible_scissors'] == 0
            and all(_number(n) for n in (seen, checked))
            and 0 < seen <= checked <= now and now - seen <= _MAX_DELAY):
        return None
    until = seen + minutes * 60
    return VisitDelay(until, seen, max(0., until - now), 'growth_observation', crop)


def revisit_schedule(record, crop, growth_minutes, cycle_seconds, now):
    """Shared roster/ranking/execution policy; receipts remain a separate guard."""
    growth = growth_revisit_schedule(record, crop, growth_minutes, now)
    if growth is not None:
        return growth
    delay = HighFriendVisits._active_delay(record, crop, now)
    if (delay is not None and delay.source == 'estimated_cycle'
            and cycle_seconds is not None and abs(delay.cycle_seconds - cycle_seconds) < .01):
        return delay
    return None


class HighFriendVisits:
    """Fail-open optimization store; absent/corrupt/unwritable state never skips."""
    def __init__(self, data, verified_fingerprint):
        self.directory = Path(data) / 'high_friends' / 'visits'
        self.fingerprint = (verified_fingerprint.lower()
                            if isinstance(verified_fingerprint, str) and
                            re.fullmatch(r'[a-fA-F0-9]{64}', verified_fingerprint) else None)

    def _path(self, account):
        if self.fingerprint is None or not isinstance(account, str) or not re.fullmatch(r'[0-9]{10}', account):
            return None
        token = hashlib.sha256((self.fingerprint + ':' + account).encode('ascii')).hexdigest()
        return self.directory / (token + '.json')

    def _read(self, account):
        path = self._path(account)
        if path is None:
            return None
        try:
            if path.stat().st_size > 16384:
                return None
            record = json.loads(path.read_text(encoding='utf-8'))
            if (not isinstance(record, dict) or record.get('version') != 1 or
                    record.get('fingerprint') != self.fingerprint or record.get('account') != account):
                return None
            return record
        except (OSError, ValueError, TypeError):
            return None

    def _write(self, account, record):
        path = self._path(account)
        if path is None:
            return False
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2).encode('utf-8')
            with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            return True
        except (OSError, ValueError, TypeError):
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def record_visit(self, account, name='', *, requested_crop, observed_crop=None,
                     visible_scissors=0, confirmed_collected=0, remaining_scissors=None,
                     outcome='observed', scissors_known=False, crop_match='unknown',
                     growth_stage='unknown', growth_minutes=0, now=None):
        """Save a new visit and invalidate any old skip; no inferred maturity."""
        now = time.time() if now is None else now
        if (not _number(now) or now <= 0 or not isinstance(requested_crop, str) or not requested_crop or
                not isinstance(name, str) or len(name) > 128 or any(not c.isprintable() for c in name) or
                observed_crop is not None and (not isinstance(observed_crop, str) or not observed_crop) or
                any(not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= 1000
                    for n in (visible_scissors, confirmed_collected)) or
                remaining_scissors is not None and (not isinstance(remaining_scissors, int) or
                    isinstance(remaining_scissors, bool) or not 0 <= remaining_scissors <= 1000) or
                not isinstance(outcome, str) or len(outcome) > 128 or
                type(scissors_known) is not bool or crop_match not in ('target', 'other', 'unknown') or
                growth_stage not in ('growing', 'seedling', 'mature', 'unknown')):
            return False
        record = {'version': 1, 'fingerprint': self.fingerprint, 'account': account,
                  'name': name.strip(), 'requested_crop': requested_crop,
                  'observed_crop': observed_crop, 'observed_at': float(now),
                  'last_checked_at': float(now), 'visible_scissors': visible_scissors,
                  'confirmed_collected': confirmed_collected,
                  'remaining_scissors': remaining_scissors, 'outcome': outcome,
                  'next_visit_at': None, 'delay_source': None, 'scissors_known': scissors_known,
                  'crop_match': crop_match, 'growth_stage': growth_stage}
        if (crop_match == 'target' and observed_crop == requested_crop and scissors_known
                and visible_scissors == 0 and growth_stage == 'growing' and outcome == 'observed'
                and type(growth_minutes) is int and 0 < growth_minutes <= _MAX_DELAY // 60):
            record.update(next_visit_at=now + growth_minutes * 60, delay_seconds=growth_minutes * 60,
                          delay_source='growth_observation')
        with _LOCK:
            return self._write(account, record)

    def observation(self, account):
        with _LOCK:
            return self._read(account)

    @staticmethod
    def _active_delay(record, crop, now):
        if record is None or not _number(now):
            return None
        observed, checked, until, seconds = (record.get(k) for k in
            ('observed_at', 'last_checked_at', 'next_visit_at', 'delay_seconds'))
        source = record.get('delay_source')
        consistent = source == 'estimated_cycle' or (source == 'growth_observation'
            and record.get('crop_match') == 'target' and record.get('growth_stage') == 'growing'
            and record.get('scissors_known') is True and record.get('visible_scissors') == 0)
        if (record.get('requested_crop') == crop and record.get('observed_crop') == crop and consistent and
                all(_number(n) for n in (observed, checked, until, seconds)) and
                0 < seconds <= _MAX_DELAY and observed <= checked <= now < until and
                abs(until - observed - seconds) < .01):
            return VisitDelay(float(until), float(observed), float(until-now),
                              source, crop)
        return None

    def peek_next_visit(self, account, crop, *, now=None):
        """UI snapshot only; never update or invalidate the persisted record."""
        now = time.time() if now is None else now
        with _LOCK:
            return self._active_delay(self._read(account), crop, now)

    def priority_rank(self, account, crop, *, now=None):
        """Put overdue, recently confirmed growing targets ahead of unconfirmed rows."""
        now = time.time() if now is None else now
        return self._priority_rank(self.observation(account), crop, now)

    @staticmethod
    def _priority_rank(record, crop, now):
        if not record or not _number(now):
            return 1
        seen, checked = record.get('observed_at'), record.get('last_checked_at')
        until = record.get('next_visit_at')
        return 0 if (record.get('requested_crop') == record.get('observed_crop') == crop
                     and record.get('growth_stage') == 'growing' and record.get('crop_match') == 'target'
                     and record.get('scissors_known') is True and record.get('visible_scissors') == 0
                     and all(_number(n) for n in (seen, checked))
                     and seen <= checked <= now and now - seen <= _MAX_DELAY
                     and (until is None or (_number(until) and now >= until))) else 1

    def policy_snapshot(self, account, crop, *, growth_minutes=0, cycle_seconds=None, now=None,
                        touch=False):
        """One scoped read; preserve computed due times after expiry for display.

        Execution advances the clock high-water mark without changing the last
        observation or deleting its schedule. Read-only UI never writes state.
        """
        now = time.time() if now is None else now
        with _LOCK:
            record = self._read(account)
            schedule = revisit_schedule(record, crop, growth_minutes, cycle_seconds, now)
            if schedule is not None and touch:
                record['last_checked_at'] = float(now)
                if not self._write(account, record):
                    schedule = None
            rank = 0 if (schedule is not None and schedule.source == 'growth_observation'
                         and schedule.remaining_seconds == 0) else 1
            return record, schedule, rank

    def roster_snapshot(self, account, crop, *, now):
        """Use one read for all fields, even if a running visit updates the file."""
        with _LOCK:
            record = self._read(account)
            return record, self._active_delay(record, crop, now), self._priority_rank(record, crop, now)

    def defer_after_full_collection(self, account, crop, *, configured_minutes=None,
                                    expected_count=24, fresh_same_friend=False,
                                    pending=False, now=None):
        """Arm a *policy estimate*, not a claim of game-observed maturity.

        Call after record_visit with authoritative collected count and the fresh
        post-receipt frame's remaining_scissors. A partial/unknown result cannot
        create a delay, including when the game's daily quota capped the batch.
        """
        now = time.time() if now is None else now
        seconds = estimated_cycle_seconds(crop, configured_minutes)
        if (not _number(now) or seconds is None or fresh_same_friend is not True or pending or
                not isinstance(expected_count, int) or isinstance(expected_count, bool) or expected_count < 24):
            return False
        with _LOCK:
            record = self._read(account)
            if (record is None or record.get('requested_crop') != crop or record.get('observed_crop') != crop or
                    record.get('outcome') != 'collected' or record.get('remaining_scissors') != 0 or
                    not isinstance(record.get('confirmed_collected'), int) or
                    record['confirmed_collected'] < expected_count or
                    not _number(record.get('observed_at')) or not 0 <= now - record['observed_at'] <= 30):
                return False
            record.update(next_visit_at=record['observed_at'] + seconds,
                          delay_seconds=seconds, delay_source='estimated_cycle',
                          estimate_basis='configured' if configured_minutes is not None else 'exact_catalog',
                          last_checked_at=float(now))
            return self._write(account, record)

    def next_visit(self, account, crop, *, now=None):
        """Return a live same-crop delay; timezone/day changes do not reset it.

        Backward wall-clock movement invalidates it. Reads update a durable
        high-water time so a rollback across process restarts also fails open.
        A forward jump expires sooner, rather than extending a skip.
        """
        now = time.time() if now is None else now
        if not _number(now):
            return None
        with _LOCK:
            record = self._read(account)
            if record is None:
                return None
            delay = self._active_delay(record, crop, now)
            if delay is None:
                if record.get('next_visit_at') is not None:
                    record['next_visit_at'] = None
                    record['delay_source'] = None
                    self._write(account, record)
                return None
            record['last_checked_at'] = float(now)
            if not self._write(account, record):
                return None
            return delay
