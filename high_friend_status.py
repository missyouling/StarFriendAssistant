"""Read-only high-friend availability for the local roster dialog."""
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import math
import time

from friend_harvest import ALL_FRIEND_CROPS, GAME_TZ, high_friend_receipt_path
from high_friend_visits import (HighFriendVisits, configured_cooldown_minutes,
                               estimated_cycle_seconds, growth_priority_minutes)
from high_friend_growth import growth_path, load_growth_sample


@dataclass(frozen=True)
class FriendAvailability:
    account: str
    name: str
    status: str
    available_at: float | None = None
    crop_match: str = 'unknown'
    growth_stage: str = 'unknown'
    visible_scissors: int | None = None
    observed_at: float | None = None
    delay_source: str | None = None
    outcome: str = ''
    observed_crop: str | None = None


@lru_cache(maxsize=32)
def _valid_growth_sample(data, crop, stamp, size):
    return load_growth_sample(data, crop) is not None


def growth_sample_ready(data, crop):
    """Decode once per file revision, not once per roster row or refresh."""
    try:
        path = growth_path(data, crop)
        stat = path.stat()
        return _valid_growth_sample(str(data), crop, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        return False


def _observation_fields(record, crop, now):
    """Old or unrelated records must not masquerade as a current observation."""
    if not isinstance(record, dict) or record.get('requested_crop') != crop:
        return {}
    observed = record.get('observed_at')
    if (type(observed) not in (int, float) or not math.isfinite(observed)
            or not 0 < observed <= now):
        return {}
    match = record.get('crop_match')
    stage = record.get('growth_stage')
    count = record.get('visible_scissors')
    name = record.get('observed_crop')
    valid_name = isinstance(name, str) and 0 < len(name) <= 128 and all(c.isprintable() for c in name)
    return dict(crop_match=match if match in ('target', 'other') else 'unknown',
                growth_stage=stage if stage in ('growing', 'seedling', 'mature') else 'unknown',
                visible_scissors=count if record.get('scissors_known') is True
                    and type(count) is int and 0 <= count <= 1000 else None,
                observed_at=float(observed),
                outcome=record.get('outcome') if isinstance(record.get('outcome'), str) else '',
                observed_crop=name if valid_name else None)


def friend_availability(data, entries, fingerprint, crop, *, now=None):
    """Available first, then waiting by time, finally today's pending receipts."""
    now = time.time() if now is None else now
    store = HighFriendVisits(data, fingerprint)
    if not store.fingerprint:
        return [FriendAvailability(account, name, 'unverified') for account, name in entries]
    has_crop = isinstance(crop, str) and bool(crop) and crop != ALL_FRIEND_CROPS
    cycle = estimated_cycle_seconds(crop, configured_cooldown_minutes(data, crop)) if has_crop else None
    growth_minutes = growth_priority_minutes(data, crop) if has_crop else 0
    if growth_minutes and not growth_sample_ready(data, crop):
        growth_minutes = 0
    game_date = datetime.fromtimestamp(now, GAME_TZ).date().isoformat()
    ready, waiting, pending = [], [], []
    for account, name in entries:
        record, delay, rank = store.policy_snapshot(
            account, crop, growth_minutes=growth_minutes, cycle_seconds=cycle, now=now
        ) if has_crop else (None, None, 1)
        observation = _observation_fields(record, crop, now)
        if high_friend_receipt_path(data, store.fingerprint, account, game_date).exists():
            pending.append(FriendAvailability(account, name, 'pending', **observation))
            continue
        valid_delay = delay is not None and delay.remaining_seconds > 0
        if valid_delay:
            waiting.append(FriendAvailability(account, name, 'waiting', delay.until,
                                               delay_source=delay.source, **observation))
        else:
            status = ('priority' if has_crop and growth_minutes > 0
                      and rank == 0
                      else 'ready' if has_crop else 'select_crop')
            ready.append(FriendAvailability(account, name, status,
                available_at=delay.until if delay else None,
                delay_source=delay.source if delay else None, **observation))
    ready.sort(key=lambda row: row.status != 'priority')
    waiting.sort(key=lambda row: row.available_at)
    return ready + waiting + pending
