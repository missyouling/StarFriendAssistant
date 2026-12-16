"""No phone, real local registry; interactions are evidenced at screen boundaries."""
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
from PIL import Image
import pytest

import friend_harvest as fh
import friend_profile_ocr
import friend_search
from high_friend_list import HighFriendList


def harness(data):
    h = object.__new__(fh.FriendHarvester)
    h.runner = SimpleNamespace(data=data, device=SimpleNamespace(verified_fingerprint='a'*64,
                               recognize_private=Mock()), stop=Event(), log=Mock(), wait=Mock(),
                               live_setting=lambda key, default: fh.CUSTOM_FRIEND_CROP if key=='friend_crop' else default)
    h.crop_samples = Mock(return_value=[object()])
    h.markers = Mock(return_value=[(10,20)])
    h.target_crop_markers = Mock(return_value=([(10,20)],False))
    h.read_game_quota = Mock(return_value=(193,200))
    h.harvest_game_budget = Mock(return_value=('receipt',False))
    return h


def test_unique_planet_size_and_position():
    rng = np.random.default_rng(45)
    patch = rng.integers(0,255,(30,36,3),dtype=np.uint8)
    sample = Image.fromarray(patch[:,:,::-1])
    screen = np.zeros((1422,630,3),np.uint8)
    screen[520:550,130:166] = patch
    assert fh.planet_matches(screen,[sample])
    screen[180:210,90:126] = patch
    assert not fh.planet_matches(screen,[sample])
    assert not fh.planet_matches(screen,[Image.new('RGB',(40,40),'white')])
    screen[:] = 0
    scaled = cv2.resize(patch,(40,33))
    screen[690:723,482:522] = scaled
    assert fh.planet_matches(screen,[sample])


@pytest.mark.parametrize('read_id,changed,records',[
    ('0123456789', False, 1), (None, False, 0), ('123',False,0), ('0123456789',True,0)])
def test_record_after_original_garden_verified(tmp_path,monkeypatch,read_id,changed,records):
    h = harness(tmp_path)
    registry = HighFriendList(tmp_path)
    nav = Mock()
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    monkeypatch.setattr(fh,'planet_matches',lambda *a:True)
    monkeypatch.setattr(friend_profile_ocr,'read_profile_id',lambda *a:read_id)
    nav.open_current_profile.return_value = Image.new('RGB',(630,1422))
    nav.raw.return_value = nav.open_current_profile.return_value.copy()
    h.frame = Mock(return_value='fresh')
    h._same_plain_garden = lambda old,new: old=='initial' or not changed
    if changed:
        with pytest.raises(fh.FriendHarvestNeedsReview):
            h.record_planet_friend('initial',[object()],registry,lambda m:False)
    else:
        assert h.record_planet_friend('initial',[object()],registry,lambda m:False) is nav.close_current_profile.return_value
    assert len(registry.entries()) == records
    if records:
        assert registry.entries()==[('0123456789','')]


def test_high_harvest_runs_one_fresh_batch_for_newly_visible_scissors(tmp_path,monkeypatch):
    h,reg=harness(tmp_path),HighFriendList(tmp_path)
    reg.upsert('0123456789')
    nav=Mock()
    nav.visit_id.return_value='garden'
    first=np.zeros((60,60,3),np.uint8)
    h._same_plain_garden=Mock(return_value=True)
    h.markers.side_effect=[[(12,20)],[(13,21),(58,52)]]
    h.harvest_game_budget.side_effect=[(first,False),(first.copy(),False)]
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    assert h.run_high(float('inf')) is False
    a,b=h.harvest_game_budget.call_args_list
    assert a.args[1]==[(12,20)]
    assert b.args[0] is first and b.args[1]==[(58,52)] and b.kwargs['observed'] is None


def test_high_harvest_overflow_skips_only_affected_friend_after_return(tmp_path,monkeypatch):
    h,reg=harness(tmp_path),HighFriendList(tmp_path)
    accounts=['0123456789','1234567890']
    for account in accounts: reg.upsert(account)
    nav=Mock()
    nav.visit_id.side_effect=['garden','next']
    h.harvest_game_budget.side_effect=[fh.HighFriendReceiptOverflow((120,200),'不是本批'),('done',False)]
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    assert h.run_high(float('inf')) is False
    assert [c.args[0] for c in nav.visit_id.call_args_list]==accounts
    assert nav.return_home.call_count==2


def test_round_snapshot_deletion_and_later_additions(tmp_path,monkeypatch):
    h, reg = harness(tmp_path), HighFriendList(tmp_path)
    a,b,c = '0123456789','1234567890','2345678901'
    reg.upsert(a); reg.upsert(b)
    nav = Mock()
    seen=[]
    def visit(account):
        seen.append(account)
        reg.remove(b); reg.upsert(c)
        return 'frame'
    nav.visit_id.side_effect=visit
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    state=fh.HighFriendRound()
    assert h.run_high(float('inf'),round_state=state) is False
    assert seen==[a] and state.ids is None
    assert h.harvest_game_budget.call_args.kwargs['observed']==(193,200)
    assert h.run_high(float('inf'),round_state=state) is False
    assert seen==[a,a,c]


def test_round_skips_quota_ocr_on_non_target_after_initial_check(tmp_path,monkeypatch):
    h, reg = harness(tmp_path), HighFriendList(tmp_path)
    for account in ('0123456789','1234567890','2345678901'):
        reg.upsert(account)
    nav=Mock()
    nav.visit_id.side_effect=['empty','mismatch','target']
    h.markers.side_effect=[[],[(10,20)],[(10,20)]]
    h.target_crop_markers.side_effect=[([],False), ([(10,20)],False)]
    h.near_crop_matches=False
    h.prioritize_crop_probe=lambda frame, markers, probe:markers
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    assert h.run_high(float('inf')) is False
    h.read_game_quota.assert_called_once_with('empty')
    h.harvest_game_budget.assert_called_once()
    assert h.harvest_game_budget.call_args.kwargs['observed'] is None
    assert [c.kwargs['reuse_visited'] for c in nav.return_home.call_args_list]==[True,True,False]


def test_growth_due_first_and_long_wait_excluded_from_search(tmp_path, monkeypatch):
    from high_friend_visits import HighFriendVisits, set_growth_priority_minutes
    from high_friend_growth import save_growth_sample
    import time
    h = harness(tmp_path)
    crop = fh.CUSTOM_FRIEND_CROP
    a, b, c = '0123456789', '1234567890', '2345678901'
    reg = HighFriendList(tmp_path)
    for account in (a, b, c):
        reg.upsert(account)
    save_growth_sample(tmp_path, crop, Image.fromarray(
        np.random.default_rng(53).integers(0, 255, (24, 24, 3), dtype=np.uint8)))
    assert set_growth_priority_minutes(tmp_path, crop, 15)
    visits = HighFriendVisits(tmp_path, 'a'*64)
    for account, age in ((b, 1000), (c, 60)):
        assert visits.record_visit(account, requested_crop=crop, observed_crop=crop,
                                   scissors_known=True, crop_match='target', growth_stage='growing',
                                   growth_minutes=15, now=time.time()-age)
    nav = Mock()
    nav.visit_id.return_value = None
    monkeypatch.setattr(friend_search, 'HighFriendNavigator', lambda *a, **k: nav)
    assert h.run_high(float('inf')) is False
    assert [call.args[0] for call in nav.visit_id.call_args_list] == [b, a]
    h.harvest_game_budget.assert_not_called()
    assert visits.peek_next_visit(c, crop).source == 'growth_observation'
    assert set_growth_priority_minutes(tmp_path, crop, 0)
    nav.visit_id.reset_mock()
    assert h.run_high(float('inf')) is False
    assert [call.args[0] for call in nav.visit_id.call_args_list] == [a, b, c]


def test_positive_growth_on_reused_no_scissors_frame_only_records(tmp_path, monkeypatch):
    from high_friend_visits import HighFriendVisits, set_growth_priority_minutes
    from high_friend_growth import save_growth_sample
    h = harness(tmp_path)
    crop = fh.CUSTOM_FRIEND_CROP
    account = '0123456789'
    HighFriendList(tmp_path).upsert(account)
    stage = np.random.default_rng(55).integers(0, 255, (24, 24, 3), dtype=np.uint8)
    save_growth_sample(tmp_path, crop, Image.fromarray(stage[:, :, ::-1]))
    assert set_growth_priority_minutes(tmp_path, crop, 15)
    h.crop_samples.return_value = {crop: np.flip(stage, axis=0).copy()}
    h.markers.return_value = []
    nav = Mock()
    frame = np.zeros((1422,630,3), dtype=np.uint8)
    frame[560:584, 25:49] = stage
    frame[700:724, 180:204] = stage
    nav.visit_id.return_value = frame
    h.frame = Mock()
    monkeypatch.setattr(friend_search, 'HighFriendNavigator', lambda *a, **k: nav)
    assert h.run_high(float('inf')) is False
    visits = HighFriendVisits(tmp_path, 'a'*64)
    assert visits.observation(account)['growth_stage'] == 'growing'
    assert visits.peek_next_visit(account, crop).cycle_seconds == 900
    h.frame.assert_not_called()
    h.harvest_game_budget.assert_not_called()


@pytest.mark.parametrize('same_size',[True,False])
def test_recording_uses_only_verified_viewport_and_captures_optional_name(tmp_path, monkeypatch, same_size):
    import friend_profile_regions
    h = harness(tmp_path)
    registry = HighFriendList(tmp_path)
    registry.upsert('0123456789' if not same_size else '9876543210', '用户备注')
    frame = Image.new('RGB',(630,1422))
    fresh = frame.copy()
    nav = Mock()
    nav.open_current_profile.return_value = frame
    nav.raw.return_value = fresh
    h.frame = Mock(return_value='fresh garden')
    h._same_plain_garden = lambda old, new: True
    h.runner.device.farm_view_identity = lambda: ('a'*64, frame.size if same_size else (600,1400))
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    monkeypatch.setattr(fh,'planet_matches',lambda *a:True)
    result = SimpleNamespace(account='0123456789',name='清风' if same_size else '',
                             source='calibrated' if same_size else 'automatic')
    recognize = Mock(return_value=result)
    monkeypatch.setattr(friend_profile_regions,'read_profile_regions',recognize)
    assert h.record_planet_friend('initial',[object()],registry,lambda m:False) is nav.close_current_profile.return_value
    assert recognize.call_args.args[:2] == (frame,fresh)
    assert recognize.call_args.kwargs['fingerprint'] == ('a'*64 if same_size else None)
    expected = [('9876543210','用户备注'), ('0123456789','清风')] if same_size else [('0123456789','用户备注')]
    assert registry.entries() == expected
    if same_size:
        registry.upsert('0123456789','手工名称')
        h.record_planet_friend('initial',[object()],registry,lambda m:False)
        assert dict(registry.entries())['0123456789'] == '手工名称'

        result.account = '0000000123'
        with pytest.raises(friend_search.HighFriendInterrupted):
            h.record_planet_friend('initial',[object()],registry,lambda m:m == 0)
        assert '0000000123' not in dict(registry.entries())


@pytest.mark.parametrize('outcome', ['recovered','unknown','interrupted'])
def test_optional_recording_navigation_failure_recovery(tmp_path, monkeypatch, outcome):
    h = harness(tmp_path)
    registry = HighFriendList(tmp_path)
    nav = Mock()
    monkeypatch.setattr(friend_search, 'HighFriendNavigator', lambda *a,**k:nav)
    monkeypatch.setattr(fh, 'planet_matches', lambda *a:True)
    h.frame = Mock(return_value='fresh')
    h._same_plain_garden = lambda old,new: True
    nav.open_current_profile.side_effect = friend_search.HighFriendNavigationError('missing profile anchors')
    nav.recover_recording.return_value = 'recovered'
    if outcome == 'unknown':
        nav.recover_recording.side_effect = friend_search.HighFriendNavigationError('unknown')
        with pytest.raises(fh.FriendHarvestNeedsReview):
            h.record_planet_friend('initial',[object()],registry,lambda m:False)
    elif outcome == 'interrupted':
        nav.recover_recording.side_effect = friend_search.HighFriendInterrupted('stop')
        with pytest.raises(friend_search.HighFriendInterrupted):
            h.record_planet_friend('initial',[object()],registry,lambda m:False)
    else:
        assert h.record_planet_friend('initial',[object()],registry,lambda m:False) == 'recovered'
    assert registry.entries() == []
    nav.close_current_profile.assert_not_called()


def test_recording_stop_is_not_treated_as_optional_ocr_failure(tmp_path, monkeypatch):
    h = harness(tmp_path)
    registry = HighFriendList(tmp_path)
    nav = Mock()
    monkeypatch.setattr(friend_search, 'HighFriendNavigator', lambda *a,**k:nav)
    monkeypatch.setattr(fh, 'planet_matches', lambda *a:True)
    monkeypatch.setattr(friend_profile_ocr, 'read_profile_id',
                        Mock(side_effect=friend_search.HighFriendInterrupted('stop')))
    nav.open_current_profile.return_value = Image.new('RGB',(630,1422))
    nav.raw.return_value = nav.open_current_profile.return_value.copy()
    h.frame = Mock(return_value='fresh')
    h._same_plain_garden = lambda old,new: True
    with pytest.raises(friend_search.HighFriendInterrupted):
        h.record_planet_friend('initial',[object()],registry,lambda m:False)
    nav.recover_recording.assert_not_called()
    nav.close_current_profile.assert_not_called()
    assert registry.entries() == []


def test_recording_preemption_returns_to_scheduler_without_harvesting(tmp_path, monkeypatch):
    h = harness(tmp_path)
    h.runner.live_setting = lambda key, default: (fh.CUSTOM_FRIEND_CROP if key=='friend_crop'
                                                else True if key=='friend_high_record' else default)
    h.refresh_for_target = Mock(return_value='garden')
    h.record_planet_friend = Mock(side_effect=friend_search.HighFriendInterrupted('priority task'))
    monkeypatch.setattr(HighFriendList, 'planet_samples', lambda self:[object()])
    nav = Mock()
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    assert h.run(float('inf')) is None
    nav.return_home.assert_called_once()
    h.markers.assert_not_called()
    h.harvest_game_budget.assert_not_called()


def test_pending_batch_skipped_across_new_instances(tmp_path,monkeypatch):
    h = harness(tmp_path)
    reg = HighFriendList(tmp_path)
    reg.upsert('0123456789')
    guard = fh._HighReceiptGuard(tmp_path,h.runner.device,'0123456789')
    guard.begin()
    with pytest.raises(fh.FriendHarvestNeedsReview):
        guard.begin()
    nav = Mock()
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    assert h.run_high(float('inf'),round_state=fh.HighFriendRound()) is False
    nav.visit_id.assert_not_called()
    nav.return_home.assert_called_once()
    h.harvest_game_budget.assert_not_called()
    guard.confirm()
    assert not guard.pending()


def test_unknown_receipt_durable_and_quota_bounds(tmp_path):
    h = harness(tmp_path)
    guard = fh._HighReceiptGuard(tmp_path,h.runner.device,'0123456789')
    h._high_receipt=guard
    h.runner.friend_interval_ms=50
    h.runner.click_batch_on_device=Mock(side_effect=TimeoutError())
    h.open_scissors=Mock(return_value='overlay')
    h.match=Mock(return_value=(.96,(12,23)))
    with pytest.raises(fh.FriendHarvestNeedsReview):
        h.send_game_batch('frame',[()] * 24,(193,200),lambda c:False,deadline=float('inf'),should_stop=None)
    assert h.runner.click_batch_on_device.call_args.args[1]==7
    assert guard.pending()
    with pytest.raises(fh.FriendHarvestNeedsReview):
        h.send_game_batch('frame',[()] * 24,(193,200),lambda c:False,deadline=float('inf'),should_stop=None)
    assert h.runner.click_batch_on_device.call_count==1


def test_no_valid_crop_or_empty_list_does_not_navigate(tmp_path,monkeypatch):
    h = harness(tmp_path)
    nav=Mock()
    monkeypatch.setattr(friend_search,'HighFriendNavigator',nav)
    with pytest.raises(fh.FriendHarvestNeedsReview):
        h.run_high(float('inf'))
    h.runner.live_setting=lambda k,d:d
    with pytest.raises(fh.FriendHarvestNeedsReview):
        h.run_high(float('inf'))
    nav.assert_not_called()


@pytest.mark.parametrize('receipt,remaining,expected_skip', [(24,0,True), (23,0,False), (24,1,False)])
def test_high_revisit_estimate_only_after_complete_current_game_receipt(tmp_path, monkeypatch,
                                                                 receipt, remaining, expected_skip):
    from high_friend_visits import HighFriendVisits, set_cooldown_minutes
    h = harness(tmp_path)
    account = '0123456789'
    crop = fh.CUSTOM_FRIEND_CROP
    HighFriendList(tmp_path).upsert(account, '名单姓名')
    assert set_cooldown_minutes(tmp_path, crop, 240)
    nav = Mock()
    first = np.zeros((60,60,3), np.uint8)
    after = first.copy()
    nav.visit_id.return_value = first
    h._same_plain_garden = Mock(return_value=True)
    h.prioritize_crop_probe = lambda frame, markers, probe: markers
    h.markers.side_effect = lambda frame: ([(10,20)] * 24 if frame is first else [(10,20)] * remaining)
    h.read_game_quota.return_value = (100,200)
    def harvest(*args, **kwargs):
        h._high_audit.confirm((100,200), (100+receipt,200), after)
        return after, False
    h.harvest_game_budget.side_effect = harvest
    monkeypatch.setattr(friend_search, 'HighFriendNavigator', lambda *a, **k: nav)
    assert h.run_high(float('inf')) is False
    store = HighFriendVisits(tmp_path, 'a'*64)
    assert bool(store.next_visit(account, crop)) is expected_skip
    if expected_skip:
        nav.visit_id.reset_mock()
        assert h.run_high(float('inf')) is False
        nav.visit_id.assert_not_called()
        assert store.next_visit(account, crop).cycle_seconds == 4 * 3600
        assert set_cooldown_minutes(tmp_path, crop, 0)
        assert h.run_high(float('inf')) is False
        nav.visit_id.assert_called_once_with(account)


@pytest.mark.parametrize('initial,changed,expected', [(10,20,1),(20,5,2)])
def test_dispatch_rechecks_live_interval_without_reordering_round(tmp_path,monkeypatch,initial,changed,expected):
    import high_friend_growth
    from high_friend_visits import HighFriendVisits, set_growth_priority_minutes
    h = harness(tmp_path)
    a,b = '0123456789','1234567890'
    crop, now = fh.CUSTOM_FRIEND_CROP, 1800000000.
    registry = HighFriendList(tmp_path)
    registry.upsert(a)
    registry.upsert(b)
    store = HighFriendVisits(tmp_path,'a'*64)
    store.record_visit(b,requested_crop=crop,observed_crop=crop,scissors_known=True,
        crop_match='target',growth_stage='growing',growth_minutes=initial,now=now-700)
    set_growth_priority_minutes(tmp_path,crop,initial)
    monkeypatch.setattr(fh.time,'time',lambda:now)
    monkeypatch.setattr(high_friend_growth,'load_growth_sample',lambda *a:object())
    state = fh.HighFriendRound()
    state.ids = (a,b)
    nav = Mock()
    seen = []
    def visit(account):
        assert state.current_id == account
        seen.append(account)
        if account == a:
            set_growth_priority_minutes(tmp_path,crop,changed)
        return None
    nav.visit_id.side_effect = visit
    monkeypatch.setattr(friend_search,'HighFriendNavigator',lambda *a,**k:nav)
    assert h.run_high(float('inf'),round_state=state) is False
    assert seen == [a,b][:expected]
    assert state.current_id is None
    h.harvest_game_budget.assert_not_called()


def test_missing_add_friend_entry_keeps_current_visit_for_retry(tmp_path, monkeypatch):
    h = harness(tmp_path)
    HighFriendList(tmp_path).upsert('0123456789')
    nav = Mock()
    nav.visit_id.side_effect = friend_search.HighFriendNavigationError('添加好友')
    monkeypatch.setattr(friend_search, 'HighFriendNavigator', lambda *a, **k: nav)
    state = fh.HighFriendRound()
    with pytest.raises(friend_search.HighFriendNavigationError):
        h.run_high(float('inf'), round_state=state)
    assert state.ids == ('0123456789',) and state.cursor == 0
    h.harvest_game_budget.assert_not_called()


def test_changed_garden_before_harvest_retries_without_sending(tmp_path, monkeypatch):
    h = harness(tmp_path)
    HighFriendList(tmp_path).upsert('0123456789')
    nav = Mock()
    nav.visit_id.return_value = 'original'
    h.target_crop_markers.return_value = ([], False)
    h.near_crop_matches = True
    h.frame = Mock(return_value='different')
    h._same_plain_garden = Mock(return_value=False)
    monkeypatch.setattr(friend_search, 'HighFriendNavigator', lambda *a, **k: nav)
    with pytest.raises(friend_search.HighFriendNavigationError, match='未发送采集'):
        h.run_high(float('inf'))
    h.harvest_game_budget.assert_not_called()
