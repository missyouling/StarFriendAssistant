"""Publish a replaceable Windows notification for the current planting issue."""
import base64
import hashlib
import os
from pathlib import Path
import subprocess
from xml.etree import ElementTree as ET

from farm import FarmBatchConflict, FarmDeviceLocked, FarmForegroundUnavailable


class HdcServerUnavailable(ConnectionError):
    """The HDC client could not communicate with the local HDC service."""


HDC_SERVER_HELP = '电脑端 HDC 服务无响应。请停止相关调试任务后，点击「重启 HDC 后恢复」。'


def connection_help(address):
    if address:
        return f'无线 HDC 无法通信（{address}）。请检查手机无线调试和当前 IP:端口。'
    return 'HDC 无法通信。请检查手机调试连接和授权。'


def is_connection_failure(error):
    reason = str(error).lower()
    return isinstance(error, (ConnectionError, TimeoutError, subprocess.TimeoutExpired)) or any(text in reason for text in (
        'connect failed', 'connect server failed', 'device not found or connected', 'not connected', 'no target available',
        'need connect-key', 'send isdead',
        '无线 hdc 连接失败', '未连接，未切换到其他设备', '请检查 usb 调试和手机授权',
    ))


def failure_help(error, address):
    if isinstance(error, HdcServerUnavailable) or 'connect server failed' in str(error).lower():
        return HDC_SERVER_HELP
    if isinstance(error, (FarmBatchConflict, FarmDeviceLocked)):
        return str(error)
    if is_connection_failure(error):
        return connection_help(address)
    if isinstance(error, FarmForegroundUnavailable):
        return '无法确认手机前台。请解锁手机，关闭遮挡花园的系统弹窗。'
    return '请查看日志，检查手机上的鸿蒙星空和花园画面。'


class GardenAlerts:
    def __init__(self, log_path, log):
        self.log_path = Path(log_path).resolve()
        self.log = log
        suffix = hashlib.sha256(os.path.normcase(str(self.log_path)).encode()).hexdigest()[:16]
        self.app_id = f'StarFriendAssistant.Garden.{suffix}'
        self.protocol = f'starfriend-garden-{suffix}'
        self.title = None
        self.cleared = False

    def warn(self, title, body):
        if self.title == title:
            return
        self.title = title
        self.cleared = False
        self.log(f'种植提醒：{title}。{body}')
        uri = f'{self.protocol}:log'
        toast = ET.Element('toast', activationType='protocol', launch=uri)
        visual = ET.SubElement(toast, 'visual')
        binding = ET.SubElement(visual, 'binding', template='ToastGeneric')
        ET.SubElement(binding, 'text').text = title
        ET.SubElement(binding, 'text').text = body
        actions = ET.SubElement(toast, 'actions')
        ET.SubElement(actions, 'action', content='查看日志', activationType='protocol', arguments=uri)
        xml = self._quote(ET.tostring(toast, encoding='unicode'))
        windows = Path(os.environ.get('SystemRoot', r'C:\Windows'))
        notepad = windows / 'System32' / 'notepad.exe'
        command = self._quote(f'"{notepad}" "{self.log_path}"')
        self._run(f"""
$appKey = 'HKCU:\\Software\\Classes\\AppUserModelId\\{self.app_id}'
if (!(Test-Path -LiteralPath $appKey)) {{ New-Item -Path $appKey -Force | Out-Null }}
Set-ItemProperty -LiteralPath $appKey -Name DisplayName -Value '星友助手'
$protocolKey = 'HKCU:\\Software\\Classes\\{self.protocol}'
$commandKey = "$protocolKey\\shell\\open\\command"
if (!(Test-Path -LiteralPath $commandKey)) {{ New-Item -Path $commandKey -Force | Out-Null }}
Set-ItemProperty -LiteralPath $protocolKey -Name 'URL Protocol' -Value ''
Set-Item -LiteralPath $commandKey -Value {command}
$xml = [Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]::new()
$xml.LoadXml({xml})
$toast = [Windows.UI.Notifications.ToastNotification,Windows.UI.Notifications,ContentType=WindowsRuntime]::new($xml)
$toast.Tag = 'planting'
$toast.Group = 'garden'
$manager::CreateToastNotifier($id).Show($toast)
""")

    def clear(self):
        if self.cleared:
            return
        self.title = None
        self.cleared = True
        self._run('''
if (Test-Path -LiteralPath "HKCU:\\Software\\Classes\\AppUserModelId\\$id") {
    $manager::History.Remove('planting', 'garden', $id)
}
''')

    @staticmethod
    def _quote(value):
        return "'" + value.replace("'", "''") + "'"

    def _run(self, script):
        if os.name != 'nt':
            return
        setup = f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$id = '{self.app_id}'
$manager = [Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
"""
        command = setup + '\ntry {\n' + script + '''
} catch {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
'''
        encoded = base64.b64encode(command.encode('utf-16le')).decode('ascii')
        try:
            subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                           check=True, capture_output=True, timeout=8,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode('utf-8', errors='replace').strip()
            self.log(f'Windows 种植通知操作失败：{detail[:500]}')
        except subprocess.TimeoutExpired:
            self.log('Windows 种植通知操作超时。')
        except OSError as exc:
            self.log(f'Windows 种植通知操作失败：{exc}')
