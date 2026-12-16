from unittest.mock import Mock, patch

import pytest

import app


@pytest.mark.parametrize('processes, freezer, expected, checks', [
    ('u0 17 1 0 12:00 ? 00:00:00 com.example.any', None, '未检测到手机端 WOL 主进程', 1),
    ('u0 17 1 0 12:00 ? 00:00:00 com.weiv.wol:remote', None, '未检测到手机端 WOL 主进程', 1),
    ('u0 17 1 0 12:00 ? 00:00:00 com.weiv.wol', '1:freezer:/Frozen', '系统已冻结手机端 WOL', 2),
    ('u0 17 1 0 12:00 ? 00:00:00 com.weiv.wol', '1:freezer:/Thawed', '进程可见，但没有回应', 2),
    ('unrecognized output', None, '无法确认手机端 WOL 进程状态', 1),
    (TimeoutError('读取进程超时'), None, '无法确认手机端 WOL 进程状态', 1),
])
def test_overlay_ping_failure_reports_read_only_process_evidence(tmp_path, processes, freezer, expected, checks):
    fake_hdc = Mock()
    fake_hdc.run.side_effect = [processes, freezer]
    original = ConnectionError('TCP ping 接收阶段失败：[WinError 10054]')
    tcp = Mock()
    tcp.request.side_effect = original
    device = app.Device('hdc.exe', 'ocr.exe')
    device.device = 'original-target'

    with (patch.object(app, 'DATA', tmp_path), patch.object(app, 'HdcClient', return_value=fake_hdc),
          patch.object(app, 'ensure_wol_forward') as forward, patch.object(app, 'WolTcp', return_value=tcp),
          patch.object(device, 'command') as command):
        with pytest.raises(ConnectionError, match=expected) as error:
            device.set_overlay_visibility(False)

    assert error.value.__cause__ is original
    assert '10054' in str(error.value) and '未发送悬浮窗控制' in str(error.value)
    assert fake_hdc.run.call_count == checks
    assert fake_hdc.run.call_args_list[0].args == ('shell', 'ps -ef')
    if checks == 2:
        assert fake_hdc.run.call_args_list[1].args == ('shell', 'cat /proc/17/cgroup')
    assert all(call.kwargs['target'] == 'original-target' and 0 < call.kwargs['timeout'] <= 2
               for call in fake_hdc.run.call_args_list)
    forward.assert_called_once_with(fake_hdc, 'original-target')
    tcp.request.assert_called_once_with('ping')
    command.assert_not_called()
    tcp.close.assert_called_once()
    fake_hdc.close.assert_called_once()
