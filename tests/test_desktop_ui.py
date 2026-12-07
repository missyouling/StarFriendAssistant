import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import app
from desktop_session import DesktopSession, desktop_crash_log, load_mode, prepare_windows_dpi


class DesktopPreferencesTest(unittest.TestCase):
    def test_invalid_preferences_start_in_classic(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'desktop_ui.json'
            self.assertEqual(load_mode(folder), 'classic')
            for content in ('[]', '{broken', '{"mode":"unknown"}'):
                path.write_text(content, encoding='utf-8')
                self.assertEqual(load_mode(folder), 'classic')


class DesktopIntegrationTest(unittest.TestCase):
    def setUp(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        self.qt_test = QTest
        self.qt_keys = Qt.Key
        self.qt_left = Qt.MouseButton.LeftButton
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(temporary)
        self.enterContext(patch.object(app, 'DATA', self.folder))
        try:
            self.open_app()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(self.close_app)

    def open_app(self):
        prepare_windows_dpi()
        self.root = tk.Tk()
        self.root.withdraw()
        self.controller = app.App(self.root)
        self.session = DesktopSession(self.controller, self.folder)
        self.session.start()
        self.root.update()

    def close_app(self):
        if not self.session.closed:
            self.root.destroy()

    def wait_for(self, condition):
        deadline = time.monotonic() + 2
        while not condition():
            self.assertLess(time.monotonic(), deadline, 'Timed out waiting for Tk to process a Qt action')
            self.root.update()
            time.sleep(0.005)

    def open_modern(self):
        self.controller.ui_switch_button.invoke()
        self.root.update()
        self.assertEqual(self.session.mode, 'modern')
        self.assertEqual(self.root.state(), 'withdrawn')
        self.assertTrue(self.session.window.isVisible())
        return self.session.window

    def test_switch_and_restart_restore_mode_and_keep_current_accounts(self):
        self.assertEqual(self.session.mode, 'classic')
        window = self.open_modern()
        window.accounts.setPlainText('1000000123')
        self.wait_for(lambda: not self.session.pending)
        self.assertEqual(self.controller.ids.get('1.0', 'end-1c'), '1000000123')
        self.qt_test.mouseClick(window.switch_button, self.qt_left)
        self.root.update()
        self.wait_for(lambda: self.session.mode == 'classic')
        self.assertEqual(load_mode(self.folder), 'classic')
        self.assertEqual(self.controller.ids.get('1.0', 'end-1c'), '1000000123')
        self.open_modern().close()
        self.wait_for(lambda: self.session.closed)
        self.assertEqual((self.folder / 'accounts.txt').read_text(encoding='utf-8'), '1000000123')
        self.open_app()
        self.assertEqual(self.session.mode, 'modern')
        self.assertEqual(self.session.window.accounts.toPlainText(), '1000000123')

    def test_manual_farm_resume_uses_controller_in_modern_view(self):
        from PySide6.QtWidgets import QPushButton

        window = self.open_modern()
        window.select(1)
        button, = [button for button in window.findChildren(QPushButton)
                   if button.property('actionName') == 'resume_farm_from_garden']
        self.assertEqual(button.text(), '按当前花园状态继续')
        with patch.object(self.controller, 'resume_farm_from_garden') as resume:
            button.click()
            self.wait_for(lambda: resume.called)
            resume.assert_called_once_with()

    def test_friend_fast_toggle_and_comparison_in_modern_view(self):
        from PySide6.QtWidgets import QCheckBox, QPushButton
        window = self.open_modern()
        window.select(2)
        check = window.findChild(QCheckBox, 'farm_friend_fast_mode')
        self.assertIsNotNone(check)
        self.assertFalse(check.isChecked())
        settings_file = self.folder / 'farm_settings.json'
        control = self.controller.garden_control = app.GardenControl(self.controller.stop)
        with patch.object(self.root, 'report_callback_exception') as callback_error:
            check.click()
            self.wait_for(self.controller.farm_friend_fast_mode.get)
            callback_error.assert_not_called()
        self.assertIs(json.loads(settings_file.read_text(encoding='utf-8'))['friend_fast_mode'], True)
        self.assertIs(control.runtime_settings()['friend_fast_mode'], True)

        window.close()
        self.wait_for(lambda: self.session.closed)
        self.open_app()
        self.assertEqual(self.session.mode, 'modern')
        window = self.session.window
        window.select(2)
        check = window.findChild(QCheckBox, 'farm_friend_fast_mode')
        self.assertTrue(check.isChecked())
        with patch.object(self.root, 'report_callback_exception') as callback_error:
            check.click()
            self.wait_for(lambda: not self.controller.farm_friend_fast_mode.get())
            callback_error.assert_not_called()
        self.assertIs(json.loads(settings_file.read_text(encoding='utf-8'))['friend_fast_mode'], False)

        tip = self.controller.FARM_TIMING['friend_fast_mode']
        info = next(button for button in window.findChildren(QPushButton) if button.toolTip() == tip)
        info.click()
        self.wait_for(lambda: any(isinstance(item, tk.Toplevel) for item in self.root.winfo_children()))
        self.assertIsNotNone(next(button for button in window.findChildren(QPushButton)
                                  if button.property('actionName') == 'capture_friend_region'))

    def test_task_toggle_keeps_garden_state_when_switching_interfaces(self):
        from PySide6.QtWidgets import QPushButton
        controller = self.controller
        controller.running = True
        control = controller.garden_control = app.GardenControl(controller.stop)
        control.start_farm({})
        control.start_friends()
        controller.refresh_task_buttons()
        window = self.open_modern()
        window.select(2)
        buttons = {b.property('actionName'): b for b in window.findChildren(QPushButton)}
        friends = buttons['toggle_friends']
        farm = buttons['toggle_farm']
        self.assertEqual(farm.text(), '暂停种植')
        self.assertEqual(friends.text(), '暂停好友采集')
        friends.click()
        friends.click()  # Both Qt clicks still show the pause action before Tk processes them.
        self.wait_for(lambda: not friends.isEnabled())
        self.assertEqual(friends.text(), '正在暂停好友采集…')
        self.assertTrue(control.farm_enabled.is_set())
        self.assertFalse(control.friend_enabled.is_set())
        self.assertTrue(controller.task_buttons['friends'].instate(['disabled']))
        self.assertFalse(control.finish_if_idle())
        self.wait_for(lambda: friends.isEnabled() and not controller.task_buttons['friends'].instate(['disabled']))
        self.assertEqual(friends.text(), '开始好友采集')
        self.assertTrue(self.session.switch('classic'))
        self.assertEqual(controller.task_buttons['farm'].cget('text'), '暂停种植')
        controller.task_buttons['friends'].invoke()
        self.assertTrue(control.friend_enabled.is_set())
        self.assertIs(self.open_modern(), window)
        self.assertEqual(friends.text(), '暂停好友采集')

    def test_new_controls_commit_old_settings_and_delegate_selected_account(self):
        from PySide6.QtWidgets import QLineEdit, QPushButton
        window = self.open_modern()
        window.select(5)
        seconds = window.findChild(QLineEdit, 'awake_interval')
        seconds.setFocus()
        seconds.selectAll()
        self.qt_test.keyClicks(seconds, '25')
        self.qt_test.keyClick(seconds, self.qt_keys.Key_Return)
        self.wait_for(lambda: not self.session.pending)
        self.assertEqual(self.controller.awake_interval.get(), '25')
        settings = json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))
        self.assertEqual(settings['wake_interval_seconds'], 25)

        app.write_result(self.folder / 'results.csv', '1000000321', '异常跳过：搜索结果未识别')
        self.controller.refresh_lists()
        self.session.window.refresh(allow_switch=True)
        window.select(0)
        self.qt_test.mouseClick(window.account_tabs.button(1), self.qt_left)
        tree, source = window.trees[0]
        tree.topLevelItem(0).setSelected(True)
        button = next(button for button in window.findChildren(QPushButton) if button.text() == '重试选中')
        with patch.object(self.controller, 'run_accounts') as run_accounts:
            self.qt_test.mouseClick(button, self.qt_left)
            self.wait_for(lambda: not self.session.pending)
            self.assertEqual(source.selection(), ('1000000321',))
            run_accounts.assert_called_once_with(['1000000321'], True)

    def test_tcp_enter_checks_edited_and_saved_addresses_in_modern_view(self):
        from PySide6.QtWidgets import QComboBox
        saved = '192.168.1.5:15555'
        edited = '192.168.1.6:15556'
        self.controller.tcp_box['values'] = (saved,)
        window = self.open_modern()
        window.select(5)
        address = window.findChild(QComboBox, 'tcp_address')
        entry = address.lineEdit()
        entry.setFocus()
        checked = []
        with patch.object(self.controller, 'check', side_effect=lambda: checked.append(self.controller.tcp_address.get())):
            self.qt_test.keyClicks(entry, edited)
            self.qt_test.keyClick(entry, self.qt_keys.Key_Return)
            self.wait_for(lambda: len(checked) == 1 and not self.session.pending)
            self.assertEqual(checked, [edited])
            self.assertEqual(address.count(), 1)
            address.setCurrentIndex(0)
            self.qt_test.keyClick(entry, self.qt_keys.Key_Enter)
            self.wait_for(lambda: len(checked) == 2 and not self.session.pending)
            self.assertEqual(checked, [edited, saved])

    def test_clear_log_preview_survives_view_switch_and_keeps_audit_file(self):
        from PySide6.QtWidgets import QPushButton

        window = self.open_modern()
        self.controller.log('清空前的日志')
        self.controller.pump()
        window.select(6)
        window.refresh(allow_switch=True)
        self.assertIn('清空前的日志', window.log_box.toPlainText())
        button, = (item for item in window.findChildren(QPushButton)
                   if item.property('actionName') == 'clear_log_preview')
        button.click()
        self.wait_for(lambda: not window.log_box.toPlainText())
        self.assertEqual(self.controller.logbox.get('1.0', 'end-1c'), '')
        self.controller.log('清空后收到的日志')
        self.controller.pump()
        window.select(5)
        window.select(6)
        window.refresh(allow_switch=True)
        self.assertIn('清空后收到的日志', window.log_box.toPlainText())
        self.assertNotIn('清空前的日志', window.log_box.toPlainText())
        log = (self.folder / 'logs' / 'assistant.log').read_text(encoding='utf-8')
        self.assertIn('清空前的日志', log)
        self.assertIn('清空后收到的日志', log)

    def test_switch_keeps_running_controller_and_event_updates(self):
        self.controller.running = True
        window = self.open_modern()
        self.assertTrue(self.controller.running)
        self.controller.events.put(('garden_orders', '花园订单：3 个'))
        self.controller.events.put(('log', '测试日志'))
        self.controller.pump()
        window.select(6)
        window.refresh(allow_switch=True)
        self.assertIn('测试日志', window.log_box.toPlainText())
        self.qt_test.mouseClick(window.switch_button, self.qt_left)
        self.root.update()
        self.wait_for(lambda: self.session.mode == 'classic')
        self.assertTrue(self.controller.running)
        self.assertEqual(self.controller.garden_order_status.get(), '花园订单：3 个')
        self.assertFalse(self.controller.stop.is_set())



@unittest.skipUnless(sys.platform == 'win32' and not os.environ.get('QT_QPA_PLATFORM'),
                     'Requires the native Windows platform')
class NativeDesktopSwitchTest(unittest.TestCase):
    def test_native_click_with_tk_mainloop(self):
        # QTest.mouseClick bypasses the Win32 dispatch path that crashed.
        # Isolate the interpreter so a native abort reports a test failure.
        probe = ('import runpy, sys; runpy.run_path(sys.argv[1])'
                 '["exercise_native_switch"](sys.argv[2] == "system")')
        for dpi in ('default', 'system'):
            with self.subTest(dpi=dpi):
                result = subprocess.run([sys.executable, '-u', '-c', probe, __file__, dpi],
                                        capture_output=True, text=True, encoding='utf-8', errors='replace',
                                        timeout=25, env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn('NATIVE_SWITCH_OK=12', output)
                self.assertNotIn('SetProcessDpiAwarenessContext() failed', output)


def exercise_native_switch(system_dpi):
    from ctypes import wintypes
    from PySide6.QtCore import qInstallMessageHandler

    qt_diagnostics = []
    qInstallMessageHandler(lambda _level, _context, message: qt_diagnostics.append(message))
    user32 = ctypes.windll.user32
    prepare_windows_dpi()
    if system_dpi:
        # Exercise a second active context even if this Python host has already
        # locked its process default through a manifest or compatibility setting.
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        assert user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-2))
    post = user32.PostMessageW
    post.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    dpi_for_window = user32.GetDpiForWindow
    dpi_for_window.argtypes = (wintypes.HWND,)
    cycles = 0
    with tempfile.TemporaryDirectory() as folder, patch.object(app, 'DATA', Path(folder)):
        with desktop_crash_log(folder):
            root = tk.Tk()
            root.withdraw()

            def fail_callback(exc_type, exc, tb):
                root.destroy()
                raise exc.with_traceback(tb)

            root.report_callback_exception = fail_callback
            controller = app.App(root)
            session = DesktopSession(controller, folder)
            session.start()
            controller.ids.insert('1.0', '1000000123')

            def enter_modern():
                controller.ui_switch_button.invoke()
                assert session.mode == 'modern'
                root.after(25, click_return)

            def click_return():
                window = session.window
                button = window.switch_button
                point = button.mapTo(window, button.rect().center())
                scale = window.devicePixelRatioF()
                hwnd = int(window.winId())
                scale_override = os.environ.get('QT_SCALE_FACTOR') or os.environ.get('QT_SCREEN_SCALE_FACTORS')
                if not scale_override and dpi_for_window(hwnd) == 120:
                    assert scale == 1.25, scale
                position = (round(point.y() * scale) << 16) | round(point.x() * scale)
                for message, flags in ((0x0200, 0), (0x0201, 1), (0x0202, 0)):
                    assert post(hwnd, message, flags, position)
                root.after(20, verify_classic, time.monotonic() + 1)

            def verify_classic(deadline):
                nonlocal cycles
                if session.mode != 'classic':
                    assert time.monotonic() < deadline, 'Win32 click did not switch back to classic'
                    root.after(20, verify_classic, deadline)
                    return
                cycles += 1
                assert root.state() == 'normal'
                assert not session.window.isVisible()
                assert controller.ids.get('1.0', 'end-1c') == '1000000123'
                if cycles == 12:
                    root.destroy()
                else:
                    root.after(25, enter_modern)

            root.after(25, enter_modern)
            root.mainloop()
        assert cycles == 12
        assert load_mode(folder) == 'classic'
        log_path = Path(folder) / 'logs' / 'assistant.log'
        log = log_path.read_text(encoding='utf-8')
        for direction in ('classic → modern', 'modern → classic'):
            for stage in ('开始', '完成'):
                assert log.count(f'界面切换 {direction}（进程 {os.getpid()}） {stage}') == cycles
        assert f'pid={os.getpid()}' in (log_path.parent / 'desktop-crash.log').read_text(encoding='utf-8')
    assert not any('SetProcessDpiAwarenessContext() failed' in message for message in qt_diagnostics), qt_diagnostics
    qInstallMessageHandler(None)
    print(f'NATIVE_SWITCH_OK={cycles}')
