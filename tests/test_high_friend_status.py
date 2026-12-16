from datetime import datetime, timezone
from unittest.mock import patch

from friend_harvest import ALL_FRIEND_CROPS, GAME_TZ, high_friend_receipt_path
from high_friend_status import friend_availability, growth_sample_ready
from high_friend_visits import HighFriendVisits, VisitDelay, set_cooldown_minutes, set_growth_priority_minutes


FP = 'a' * 64
CROP = '芋泥毛绒绒'
NOW = datetime(2026,12,11,2,tzinfo=timezone.utc).timestamp()


def entries():
    return [(f'{n:010}', f'好友{n}') for n in range(1,7)]


def visit(store, account, when):
    assert store.record_visit(account, requested_crop=CROP, observed_crop=CROP, visible_scissors=24,
                              confirmed_collected=24, remaining_scissors=0, outcome='collected', now=when)
    assert store.defer_after_full_collection(account, CROP, configured_minutes=240,
                                             fresh_same_friend=True, now=when)


def test_availability_orders_wait_and_prefers_pending_without_writing(tmp_path):
    roster = entries()
    ids = [account for account, _ in roster]
    store = HighFriendVisits(tmp_path, FP)
    assert set_cooldown_minutes(tmp_path,CROP,240)
    for account, age in ((ids[0],5),(ids[2],300),(ids[3],15),(ids[5],15000)):
        visit(store, account, NOW-age)
    day = datetime.fromtimestamp(NOW,GAME_TZ).date().isoformat()
    pending = high_friend_receipt_path(tmp_path,FP,ids[3],day)
    pending.parent.mkdir(parents=True)
    pending.write_text('pending', encoding='utf8')
    before = {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    rows = friend_availability(tmp_path,roster,FP,CROP,now=NOW)
    assert [(row.account,row.status) for row in rows] == [
        (ids[1],'ready'),(ids[4],'ready'),(ids[5],'ready'),
        (ids[2],'waiting'),(ids[0],'waiting'),(ids[3],'pending')]
    assert rows[3].available_at == NOW-300+14400
    assert {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


def test_availability_does_not_reuse_other_device_crop_or_changed_policy(tmp_path):
    roster = entries()[:1]
    store = HighFriendVisits(tmp_path,FP)
    assert set_cooldown_minutes(tmp_path,CROP,240)
    visit(store,roster[0][0],NOW-60)
    for fp, crop, expected in ((None,CROP,'unverified'),('b'*64,CROP,'ready'),
                                (FP,ALL_FRIEND_CROPS,'select_crop'),(FP,'其他作物','ready')):
        assert friend_availability(tmp_path,roster,fp,crop,now=NOW)[0].status == expected
    assert set_cooldown_minutes(tmp_path,CROP,60)
    assert friend_availability(tmp_path,roster,FP,CROP,now=NOW)[0].status == 'ready'
    assert store.observation(roster[0][0])['next_visit_at'] == NOW-60+14400


def test_read_only_view_does_not_invalidate_a_clock_rollback(tmp_path):
    roster = entries()[:1]
    store = HighFriendVisits(tmp_path,FP)
    assert set_cooldown_minutes(tmp_path,CROP,240)
    visit(store,roster[0][0],NOW)
    assert friend_availability(tmp_path,roster,FP,CROP,now=NOW-1)[0].status == 'ready'
    assert friend_availability(tmp_path,roster,FP,CROP,now=NOW+1)[0].status == 'waiting'


def test_recent_observation_distinguishes_relation_stage_and_unknown_scissors(tmp_path):
    roster = entries()
    store = HighFriendVisits(tmp_path, FP)
    cases = [('target', 'growing', True, 0), ('other', 'mature', True, 24),
             ('unknown', 'unknown', True, 0), ('target', 'mature', True, 0),
             ('target', 'growing', False, 0), ('unknown', 'unknown', True, 12)]
    for (account, _), (relation, stage, known, count) in zip(roster, cases):
        assert store.record_visit(account, requested_crop=CROP, now=NOW-10)
        record = store.observation(account)
        record.update(crop_match=relation, growth_stage=stage, scissors_known=known,
                      visible_scissors=count)
        if relation == 'other':
            record['observed_crop'] = '其他已知作物'
        assert store._write(account, record)
    rows = friend_availability(tmp_path,roster,FP,CROP,now=NOW)
    assert [(r.crop_match,r.growth_stage,r.visible_scissors) for r in rows] == [
        (relation, stage, count if known else None) for relation, stage, known, count in cases]
    assert all(row.observed_at == NOW-10 for row in rows)
    assert rows[1].observed_crop == '其他已知作物'


def test_old_or_other_crop_observation_does_not_claim_no_scissors(tmp_path):
    roster = entries()[:1]
    store = HighFriendVisits(tmp_path, FP)
    assert store.record_visit(roster[0][0], requested_crop=CROP, now=NOW-10)
    old = store.observation(roster[0][0])
    for field in ('crop_match', 'growth_stage', 'scissors_known'):
        old.pop(field, None)
    assert store._write(roster[0][0], old)
    row = friend_availability(tmp_path,roster,FP,CROP,now=NOW)[0]
    assert (row.crop_match,row.growth_stage,row.visible_scissors) == ('unknown','unknown',None)
    row = friend_availability(tmp_path,roster,FP,'另一种',now=NOW)[0]
    assert row.observed_at is None and row.visible_scissors is None
    row = friend_availability(tmp_path,roster,FP,CROP,now=NOW-20)[0]
    assert row.observed_at is None


def test_growth_wait_uses_own_policy_and_due_priority_not_full_cycle(tmp_path):
    roster = entries()[:3]
    ids = [account for account, _ in roster]
    assert set_cooldown_minutes(tmp_path, CROP, 240)
    assert set_growth_priority_minutes(tmp_path, CROP, 15)
    store = HighFriendVisits(tmp_path, FP)
    for account, age in [(ids[0], 300), (ids[2], 1000)]:
        assert store.record_visit(account, requested_crop=CROP, observed_crop=CROP,
                                  scissors_known=True, crop_match='target', growth_stage='growing',
                                  growth_minutes=15, now=NOW-age)
    with patch('high_friend_status.growth_sample_ready',return_value=True):
        rows = friend_availability(tmp_path,roster,FP,CROP,now=NOW)
        assert [(r.account,r.status) for r in rows] == [
            (ids[2],'priority'),(ids[1],'ready'),(ids[0],'waiting')]
        assert rows[-1].delay_source == 'growth_observation'
        assert set_growth_priority_minutes(tmp_path,CROP,30)
        changed = friend_availability(tmp_path,roster,FP,CROP,now=NOW)
        assert [(r.account,r.status) for r in changed] == [
            (ids[1],'ready'),(ids[2],'waiting'),(ids[0],'waiting')]
        assert changed[1].available_at == NOW + 800
        assert changed[2].available_at == NOW + 1500
        assert set_growth_priority_minutes(tmp_path,CROP,0)
        assert [r.status for r in friend_availability(tmp_path,roster,FP,CROP,now=NOW)] == ['ready'] * 3


def test_missing_or_broken_growth_sample_never_hides_friend(tmp_path):
    from high_friend_growth import growth_path, save_growth_sample
    from PIL import Image

    roster = entries()[:1]
    account = roster[0][0]
    assert set_growth_priority_minutes(tmp_path,CROP,15)
    store = HighFriendVisits(tmp_path,FP)
    assert store.record_visit(account, requested_crop=CROP, observed_crop=CROP,
                              scissors_known=True, crop_match='target', growth_stage='growing',
                              growth_minutes=15, now=NOW-30)
    assert not growth_sample_ready(tmp_path,CROP)
    assert friend_availability(tmp_path,roster,FP,CROP,now=NOW)[0].status == 'ready'
    path = growth_path(tmp_path,CROP)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'not a PNG')
    assert not growth_sample_ready(tmp_path,CROP)
    image = Image.frombytes('RGB',(20,20),bytes(range(240))*5)
    save_growth_sample(tmp_path,CROP,image)
    assert growth_sample_ready(tmp_path,CROP)
    before = {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    row = friend_availability(tmp_path,roster,FP,CROP,now=NOW)[0]
    assert row.status == 'waiting' and row.delay_source == 'growth_observation'
    assert {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before
