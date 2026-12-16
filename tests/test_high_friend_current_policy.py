"""Current interval drives both display and dispatch, without phone I/O."""
from unittest.mock import patch
import pytest

from high_friend_visits import HighFriendVisits, growth_revisit_schedule, set_growth_priority_minutes
from high_friend_status import friend_availability
from friend_harvest import high_friend_receipt_path

NOW = 1800000000.
FP = 'a' * 64
ACCOUNT = '0123456789'
CROP = '彩色向日葵'


def growing(data):
    store = HighFriendVisits(data, FP)
    assert store.record_visit(ACCOUNT, requested_crop=CROP, observed_crop=CROP,
        scissors_known=True, crop_match='target', growth_stage='growing',
        growth_minutes=10, now=NOW)
    return store


@pytest.mark.parametrize('minutes,elapsed,waiting', [(10,599,True),(10,600,False),
    (10,601,False),(20,700,True),(5,400,False)])
def test_current_interval_shared_boundary_and_timestamp(tmp_path, minutes, elapsed, waiting):
    store = growing(tmp_path)
    assert set_growth_priority_minutes(tmp_path,CROP,minutes)
    record, schedule, rank = store.policy_snapshot(ACCOUNT,CROP,growth_minutes=minutes,now=NOW+elapsed)
    assert schedule.until == NOW + minutes*60
    assert (schedule.remaining_seconds > 0) == waiting
    assert rank == (1 if waiting else 0)
    with patch('high_friend_status.growth_sample_ready',return_value=True):
        row = friend_availability(tmp_path,[(ACCOUNT,'')],FP,CROP,now=NOW+elapsed)[0]
    assert row.status == ('waiting' if waiting else 'priority')
    assert row.available_at == schedule.until
    assert row.delay_source == 'growth_observation'


def test_disabled_missing_new_observation_and_device_scope(tmp_path):
    store = growing(tmp_path)
    assert store.policy_snapshot(ACCOUNT,CROP,growth_minutes=0,now=NOW+1)[1] is None
    assert store.policy_snapshot(ACCOUNT,'other',growth_minutes=10,now=NOW+1)[1] is None
    assert HighFriendVisits(tmp_path,'b'*64).policy_snapshot(ACCOUNT,CROP,growth_minutes=10,now=NOW+1)[1] is None
    assert store.record_visit(ACCOUNT,requested_crop=CROP,now=NOW+2)
    assert store.policy_snapshot(ACCOUNT,CROP,growth_minutes=10,now=NOW+3)[1] is None


def test_expired_legacy_timestamp_missing_still_recomputed(tmp_path):
    store = growing(tmp_path)
    record = store.observation(ACCOUNT)
    record['next_visit_at'] = None
    record['delay_source'] = None
    assert store._write(ACCOUNT,record)
    assert store.policy_snapshot(ACCOUNT,CROP,growth_minutes=20,now=NOW+700)[1].until == NOW+1200


def test_due_dispatch_clock_highwater_survives_restart(tmp_path):
    store = growing(tmp_path)
    assert store.policy_snapshot(ACCOUNT,CROP,growth_minutes=10,now=NOW+700,touch=True)[2] == 0
    fresh = HighFriendVisits(tmp_path,FP)
    assert fresh.policy_snapshot(ACCOUNT,CROP,growth_minutes=10,now=NOW+500)[1] is None


def test_failed_write_does_not_impose_wait(tmp_path,monkeypatch):
    store = growing(tmp_path)
    monkeypatch.setattr(store,'_write',lambda *a:False)
    assert store.policy_snapshot(ACCOUNT,CROP,growth_minutes=10,now=NOW+1,touch=True)[1] is None


@pytest.mark.parametrize('change', [dict(visible_scissors=1),dict(scissors_known=False),
    dict(crop_match='unknown'),dict(growth_stage='seedling'),dict(outcome='collected'),
    dict(observed_at=NOW+1),dict(last_checked_at=NOW+1)])
def test_invalid_or_superseded_evidence_not_scheduled(tmp_path,change):
    store = growing(tmp_path)
    record = store.observation(ACCOUNT)
    record.update(change)
    assert growth_revisit_schedule(record,CROP,10,NOW) is None


def test_pending_receipt_overrides_due_policy(tmp_path):
    from datetime import datetime
    from friend_harvest import GAME_TZ
    growing(tmp_path)
    set_growth_priority_minutes(tmp_path,CROP,10)
    day = datetime.fromtimestamp(NOW+700,GAME_TZ).date().isoformat()
    path = high_friend_receipt_path(tmp_path,FP,ACCOUNT,day)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'pending\n')
    with patch('high_friend_status.growth_sample_ready',return_value=True):
        row = friend_availability(tmp_path,[(ACCOUNT,'')],FP,CROP,now=NOW+700)[0]
    assert row.status == 'pending' and path.exists()
