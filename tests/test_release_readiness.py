import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

import cv2
import numpy as np
from PIL import Image
import pytest

from device_preflight import check_device_preflight
from farm import STAR_BUNDLE
from notification_preferences import DOWNLOAD_URL, DEFAULTS, read_notification_preferences, save_notification_preferences
from release_gate import PREFIX, REQUIRED, promote, sha256
from wol_notifications import WolGardenAlerts
from wol_qr_pairing import qr_image


def test_download_qr_is_appgallery_and_not_pairing():
    decoded, _, _ = cv2.QRCodeDetector().detectAndDecode(np.array(qr_image(DOWNLOAD_URL)))
    assert decoded == DOWNLOAD_URL
    assert decoded.startswith('https://appgallery.huawei.com/') and 'com.weiv.wol' in decoded


def test_default_notifications_do_not_probe_phone_or_cloud(tmp_path):
    assert read_notification_preferences(tmp_path) == DEFAULTS
    with patch('wol_notifications.WolPhone') as phone:
        alerts = WolGardenAlerts(tmp_path, Mock())
        alerts.local = Mock()
        try:
            alerts.bind('hdc', 'phone', connection_restored=True)
            assert alerts.worker is None
            alerts.warn('种植受阻', 'test')
            assert alerts.flush(2)
            alerts.local.warn.assert_called_once_with('种植受阻', 'test')
            phone.assert_not_called()
            save_notification_preferences(tmp_path, {'windows': False, 'phone': False, 'cloud': False})
            alerts.configure()
            assert alerts.flush(2) and alerts.fault is None
            alerts.warn('种植受阻', 'again')
            assert alerts.fault is None
            phone.assert_not_called()
        finally:
            alerts.close()


def test_cloud_only_does_not_open_hdc_phone_channel():
    import time
    from wol_notifications import Fault, FaultDelivery
    phone = Mock(target='chosen')
    store = Mock()
    store.load.return_value = SimpleNamespace(target='chosen', token='test')
    sender = Mock()
    sender.send.return_value = SimpleNamespace(outcome='accepted', huawei_code=None, request_id=None)
    fault = Fault('id', 1, 'planting_blocked', 'title', 'body', time.monotonic()+60)
    delivery = FaultDelivery(phone, store, sender, Mock(), phone_enabled=False, cloud_enabled=True)
    assert delivery.step(fault, lambda: True)[0]
    phone.connect.assert_not_called()
    phone.request.assert_not_called()
    sender.send.assert_called_once()


@pytest.mark.parametrize('case', ['pass', 'orientation', 'other', 'overlay', 'unclear'])
def test_preflight_is_read_only(case):
    device = Mock()
    device.connect.return_value = 'target'
    size = (20, 10) if case == 'orientation' else (10, 20)
    device.screenshot.return_value = Image.new('RGB', size)
    device.foreground_bundles.return_value = {STAR_BUNDLE} if case != 'other' else {'another.app'}
    runner = Mock()
    runner.garden_page.return_value = ('garden', 1, None)
    runner.vision.clear_garden_frame.return_value = case != 'overlay'
    runner.vision.detect_grid.return_value = ([(1, 2)], [(2, 2)] if case == 'unclear' else [])
    if case == 'pass':
        assert check_device_preflight(device, runner, Mock()) == {'target': 'target', 'width': 10, 'height': 20, 'plots': 1}
    else:
        with pytest.raises(RuntimeError, match='体检未通过'):
            check_device_preflight(device, runner, Mock())
    device.connect.assert_called_once_with(verify_screenshot=False)
    device.click.assert_not_called()
    device.garden_input.assert_not_called()
    device.command.assert_not_called()  # capture I/O itself is mocked.


def candidate(tmp_path, dirty=False):
    path = tmp_path / 'StarFriendAssistant-v1.0.0-Windows-x64-candidate.zip'
    parts = {'schema': 1, 'product': 'StarFriendAssistant', 'files': []}
    with ZipFile(path, 'w') as archive:
        for name in sorted(REQUIRED):
            content = name.encode()
            archive.writestr(PREFIX + name, content)
            parts['files'].append(dict(path=name, sha256=hashlib.sha256(content).hexdigest()))
        if dirty:
            archive.writestr(PREFIX + 'data/private.json', b'{}')
        archive.writestr(PREFIX + 'release-files.json', json.dumps(parts))
    return path


def write_proof(tmp_path, path, to_change=None):
    baseline = dict(clean_zip=True,empty_data=True,preflight=True,sow=True,game_countdown=True,harvest=True)
    proof = dict(schema=1,sha256=sha256(path), offline_replay=True,pending_empty_batch=True,
                 classic_1366x768_150pct=True,devices=[
        dict(baseline, device='A',model='Pura',size=[1260,2844],transport='usb',wol_installed=False),
        dict(baseline, device='B',model='Mate',size=[1316,2832],transport='tcp',wol_installed=True),
        dict(baseline, device='C',model='Nova',size=[1080,2400],transport='tcp',wol_installed=False),
    ])
    if to_change:
        to_change(proof)
    p = tmp_path/'proof.json'
    p.write_text(json.dumps(proof), encoding='utf-8')
    return p


@pytest.mark.parametrize('case', ['valid', 'bad_sha', 'dirty', 'duplicate', 'missing_receipt', 'all_wol', 'one_transport'])
def test_only_exact_clean_zip_with_device_matrix_can_promote(tmp_path, case):
    path=candidate(tmp_path, dirty=case=='dirty')
    def changes(doc):
        if case=='bad_sha':
            doc['sha256']='0'*64
        elif case=='duplicate':
            doc['devices'][2]['device']='A'
        elif case=='missing_receipt':
            doc['devices'][0]['game_countdown']=False
        elif case=='all_wol':
            for row in doc['devices']:
                row['wol_installed']=True
        elif case=='one_transport':
            for row in doc['devices']:
                row['transport']='usb'
    proof=write_proof(tmp_path,path,changes)
    if case=='valid':
        official = promote(path, proof)
        assert official.name == 'StarFriendAssistant-v1.0.0-Windows-x64.zip'
        assert sha256(official) == sha256(path)
        with pytest.raises(FileExistsError):
            promote(path, proof)
    else:
        with pytest.raises(ValueError):
            promote(path,proof)
        assert not (tmp_path/'StarFriendAssistant-v1.0.0-Windows-x64.zip').exists()
