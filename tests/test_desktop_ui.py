import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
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
        self.enterContext(patch('desktop_support.public_supporters_urls', return_value=()))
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

    def test_classic_farm_and_notifications_scroll_in_a_short_window(self):
        self.root.geometry('900x550')
        self.root.update()
        c = self.controller
        for title in ('自动种植', '通知与推送'):
            selected = next(tab for tab in c.tabs.tabs() if c.tabs.tab(tab, 'text') == title)
            c.tabs.select(selected)
            self.root.update()
            canvas = c._classic_scroll[selected]
            self.assertLess(canvas.yview()[1], 1.0)
            canvas.yview_moveto(1.0)
            self.root.update()
            self.assertAlmostEqual(canvas.yview()[1], 1.0)
        self.assertTrue(c.notification_options['windows'].get())
        self.assertFalse(c.notification_options['phone'].get())
        self.assertFalse(c.notification_options['cloud'].get())

    def test_modern_notification_toggle_uses_shared_settings(self):
        from PySide6.QtWidgets import QCheckBox
        from notification_preferences import read_notification_preferences
        window = self.open_modern()
        check = window.findChild(QCheckBox, 'notification_手机本地通知')
        self.assertIsNotNone(check)
        check.click()
        self.wait_for(lambda: read_notification_preferences(self.folder)['phone'])
        self.assertTrue(self.controller.notification_options['phone'].get())
        self.assertFalse(read_notification_preferences(self.folder)['cloud'])

    def test_profile_regions_action_routes_to_shared_picker(self):
        from PySide6.QtWidgets import QPushButton

        window = self.open_modern()
        button, = [button for button in window.findChildren(QPushButton)
                   if button.property('actionName') == 'capture_profile_regions']
        self.assertEqual(button.text(), '框选资料识别区域')
        with patch.object(self.controller, 'capture_profile_regions') as capture:
            button.click()
            self.wait_for(lambda: capture.called)
            capture.assert_called_once_with()

    def test_manual_profile_import_action_routes_to_read_only_controller(self):
        from PySide6.QtWidgets import QPushButton

        window = self.open_modern()
        window.select(window.PAGES.index('好友采集'))
        button, = [item for item in window.findChildren(QPushButton)
                   if item.property('actionName') == 'capture_current_friend_profile']
        self.assertEqual(button.text(), '录入当前好友资料')
        with patch.object(self.controller, 'capture_current_friend_profile') as capture:
            button.click()
            self.wait_for(lambda: capture.called)
            capture.assert_called_once_with()

    def test_single_farm_entry_in_modern_view(self):
        from PySide6.QtWidgets import QPushButton
        window = self.open_modern()
        window.select(1)
        names = [button.property('actionName') for button in window.findChildren(QPushButton)]
        self.assertNotIn('resume_farm_from_garden', names)
        self.assertEqual(names.count('toggle_farm'), 1)

    def test_monitor_shared_nonmodal_and_frozen_while_real_frames_continue(self):
        import tkinter.ttk as ttk
        from PIL import Image
        from PySide6.QtWidgets import QPushButton
        import recognition_monitor as live

        old_monitor = self.controller.monitor
        classic, = [w for w in self.controller.farm_logs_button.master.winfo_children()
                    if isinstance(w, ttk.Button) and w.cget('text') == '实时识别监视器']
        with patch.object(self.controller, 'launch') as launch:
            classic.invoke()
            self.root.update()
            panel = self.controller.recognition_monitor
            self.assertTrue(panel.window.winfo_viewable())
            self.assertIsNone(self.root.grab_current())
            self.assertTrue(live.observing())
            # Let the normal UI timer disable switching while the popup exists.
            self.wait_for(lambda: self.controller.ui_switch_button.instate(['disabled']))
            with Image.open(Path(__file__).parent/'fixtures/first_seedbar.png') as source:
                shot = source.convert('RGB')
            panel.feed.push(shot, '采集')
            panel.update()
            panel.pause_button.invoke()
            panel.feed.push(shot.copy(), '新帧')
            self.assertEqual(panel.frozen.number, 1)
            panel.buttons[2].invoke()
            self.wait_for(lambda: panel.sample is not None and not panel.busy)
            self.assertEqual(panel.sample.number, 1)
            self.assertTrue(panel.sample.marks)
            panel.pause_button.invoke()
            panel.update()
            self.assertIn('#2', panel.status.cget('text'))
            panel.window.destroy()
            self.root.update()
            self.assertFalse(live.observing())
            # The polling timer reenables the button after closing the popup.
            self.wait_for(lambda: self.controller.ui_switch_button.instate(['!disabled']))
            window = self.open_modern()
            button, = [w for w in window.findChildren(QPushButton)
                       if w.property('actionName') == 'show_recognition_monitor']
            button.click()
            self.wait_for(lambda: self.controller.recognition_monitor is not None)
            panel = self.controller.recognition_monitor
            self.assertIs(panel, self.controller.show_recognition_monitor())
            panel.window.destroy()
            launch.assert_not_called()
        self.assertIs(old_monitor, self.controller.monitor)
        self.assertFalse(live.observing())

    def test_saved_preview_global_button_dispatches_read_only_viewer(self):
        from PySide6.QtWidgets import QPushButton
        window = self.open_modern()
        button, = [w for w in window.findChildren(QPushButton)
                   if w.property('actionName') == 'show_saved_previews']
        with patch.object(self.controller, 'show_saved_previews') as show:
            button.click()
            self.wait_for(lambda: show.called)
            show.assert_called_once_with()

    def test_modern_pages_fit_at_minimum_and_default_width(self):
        from PySide6.QtWidgets import QApplication, QBoxLayout, QFrame, QPushButton

        window = self.open_modern()
        for width, height, direction in (
            (940, 620, QBoxLayout.Direction.TopToBottom),
            (1160, 760, QBoxLayout.Direction.LeftToRight),
            (940, 620, QBoxLayout.Direction.TopToBottom),
        ):
            window.resize(width, height)
            for index, name in enumerate(window.PAGES):
                with self.subTest(width=width, page=name):
                    window.select(index)
                    QApplication.processEvents()
                    scroll = window.stack.currentWidget()
                    intro = scroll.widget().findChild(QFrame, 'pageIntro')
                    self.assertTrue(intro.isVisible())
                    self.assertEqual(intro.layout().direction(), direction)
                    self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
                    actions = [button for button in intro.findChildren(QPushButton)
                               if button.property('actionName')]
                    for button in actions:
                        self.assertGreaterEqual(button.x(), 0)
                        self.assertLessEqual(button.x() + button.width(), intro.width())

    def test_reorganized_controls_keep_existing_callbacks(self):
        from PySide6.QtWidgets import QPushButton

        window = self.open_modern()
        for page, method, caption in (
            (1, 'redetect_farm_grid', '重新检测地块'),
            (1, 'count_garden_orders', '清点订单'),
            (2, 'bind_extreme_phone', '绑定当前手机'),
            (2, 'count_extreme_orders', '只读清点订单'),
            (3, 'capture_friend_crop', '录入成熟作物样本'),
            (3, 'capture_friend_region', '框选识别范围'),
        ):
            with self.subTest(method=method):
                window.select(page)
                panel = window.stack.currentWidget().widget()
                button, = [control for control in panel.findChildren(QPushButton)
                           if control.property('actionName') == method]
                self.assertEqual(button.text(), caption)
                self.assertTrue(button.isVisibleTo(panel))
                with patch.object(self.controller, method) as action:
                    button.click()
                    self.wait_for(lambda: action.called)
                    action.assert_called_once_with()

    def test_support_page_shows_original_local_codes_without_mock_records(self):
        from PySide6.QtWidgets import QDialog, QLabel, QPushButton
        from desktop_ui import SUPPORT_CODES, support_docs_dir

        window = self.open_modern()
        window.nav[-1].click()
        self.wait_for(lambda: window.crumb.text() == '支持作者')
        panel = window.stack.currentWidget().widget()
        labels = panel.findChildren(QLabel)
        self.assertIn('支持榜单', [label.text() for label in labels])
        self.assertIn('谢谢已经支持项目的朋友，公开名单整理中。', [label.text() for label in labels])
        self.assertFalse(any('示例' in label.text() for label in labels))
        self.assertFalse(any(label.property('role') == 'supportAmount' for label in labels))
        self.assertIn('鸣谢', [label.text() for label in labels])
        package_script = (support_docs_dir().parent / 'package.ps1').read_text(encoding='utf-8')
        for title, filename in SUPPORT_CODES:
            with self.subTest(title=title):
                self.assertTrue((support_docs_dir() / filename).is_file())
                self.assertIn(filename, package_script)
                code, = [label for label in labels if label.accessibleName() == title]
                self.assertFalse(code.pixmap().isNull())
                button, = [control for control in panel.findChildren(QPushButton)
                           if control.toolTip() == f'放大{title}']
                with patch.object(self.session, 'invoke') as invoke:
                    button.click()
                    self.wait_for(lambda: any(dialog.isVisible() for dialog in window.findChildren(QDialog)))
                    dialog, = [dialog for dialog in window.findChildren(QDialog) if dialog.isVisible()]
                    self.assertEqual(dialog.windowTitle(), title)
                    large, = dialog.findChildren(QLabel)
                    self.assertGreater(large.pixmap().width(), code.pixmap().width())
                    dialog.close()
                    invoke.assert_not_called()

    def test_support_roll_moves_wraps_and_can_pause(self):
        from PySide6.QtWidgets import QLabel, QPushButton
        from desktop_support import SupportRoll

        # Fixtures exercise the layout only; the project ships no placeholder donations.
        (self.folder / 'supporters.json').write_text(json.dumps([
            {'name': 'B', 'amount': 5.50}, {'name': 'A', 'amount': 80},
            {'name': 'C', 'amount': '20.00'}, {'amount': '10.25'},
            {'name': 'invalid', 'amount': '-2'},
        ]), encoding='utf-8')
        window = self.open_modern()
        window.select(window.PAGES.index('支持作者'))
        panel = window.stack.currentWidget().widget()
        roll = panel.findChild(SupportRoll)
        self.assertTrue(roll.rotates)
        labels = roll.findChildren(QLabel)
        self.assertEqual([item.text() for item in labels if item.property('role') == 'supportAmount'][:4],
                         ['¥80', '¥20', '¥10.25', '¥5.50'])
        self.assertIn('匿名支持者', [item.text() for item in labels])
        self.assertEqual(roll.verticalScrollBar().maximum(), roll.count * roll.ROW_HEIGHT)
        toggle, = [button for button in panel.findChildren(QPushButton) if button.text() == '暂停轮动']
        toggle.click()
        self.assertFalse(roll.timer.isActive())
        self.assertEqual(toggle.text(), '继续轮动')
        roll.advance()
        self.assertEqual(roll.position, 0)
        toggle.click()
        with patch.object(roll, 'underMouse', return_value=False):
            roll.sync_timer()
            self.assertTrue(roll.timer.isActive())
            roll.timer.stop()  # Step deterministically without waiting for the interval.
            for position in (1, 2, 3, 0):
                roll.advance()
                self.wait_for(lambda: roll.position == position)
                self.assertEqual(roll.verticalScrollBar().value(), position * roll.ROW_HEIGHT)
        window.select(1)
        self.assertFalse(roll.timer.isActive())

    def test_support_page_handles_missing_images_without_external_links(self):
        from PySide6.QtWidgets import QLabel, QPushButton

        with patch('desktop_ui.support_docs_dir', return_value=self.folder):
            window = self.open_modern()
        window.select(window.PAGES.index('支持作者'))
        panel = window.stack.currentWidget().widget()
        labels = panel.findChildren(QLabel)
        self.assertEqual([label.text() for label in labels].count('二维码暂不可用'), 2)
        self.assertFalse(any(button.text() == '放大查看' for button in panel.findChildren(QPushButton)))
        window.select(1)
        self.assertEqual(window.crumb.text(), '自动种植')

    def test_public_supporters_load_only_on_entry_and_win_over_local(self):
        from decimal import Decimal
        from PySide6.QtWidgets import QLabel
        from desktop_support import SupportRoll

        (self.folder / 'supporters.json').write_text('[{"name":"local","amount":10}]', encoding='utf-8')
        arrived, release = threading.Event(), threading.Event()

        def load(_root, result):
            arrived.set()
            release.wait(2)
            result.put(('online', [('online', Decimal(42))]))

        with patch('desktop_ui.load_public_supporters', side_effect=load) as worker:
            try:
                window = self.open_modern()
                worker.assert_not_called()
                window.nav[-1].click()
                self.assertTrue(arrived.wait(1))
                self.assertIsInstance(window.support_content, SupportRoll)
                self.assertFalse(window.support_refresh.isEnabled())
                release.set()
                self.wait_for(lambda: window.support_status.text() == '来自公开在线名单')
                self.assertIn('online', [label.text() for label in window.support_content.findChildren(QLabel)])
                self.assertNotIn('local', [label.text() for label in window.support_content.findChildren(QLabel)])
            finally:
                release.set()

    def test_support_refresh_falls_back_and_empty_online_list_remains_authoritative(self):
        from PySide6.QtWidgets import QLabel

        (self.folder / 'supporters.json').write_text('[{"name":"local","amount":10}]', encoding='utf-8')
        states = iter((('offline', None), ('online', [])))
        with patch('desktop_ui.load_public_supporters', side_effect=lambda root, result: result.put(next(states))):
            window = self.open_modern()
            window.nav[-1].click()
            self.wait_for(lambda: window.support_status.text().startswith('在线名单暂不可用'))
            self.assertIn('local', [label.text() for label in window.support_content.findChildren(QLabel)])
            window.support_refresh.click()
            self.wait_for(lambda: window.support_status.text() == '来自公开在线名单')
            self.assertEqual(window.support_content.text(), '谢谢已经支持项目的朋友，公开名单整理中。')

    def test_save_named_friend_samples_then_switch_preview_and_restart(self):
        from PIL import Image
        import numpy as np
        from tkinter import ttk
        from PySide6.QtWidgets import QCheckBox, QLabel, QComboBox
        from crops import CUSTOM_FRIEND_CROP, friend_crop_sample_path
        from page_positions import PagePositions

        window = self.open_modern()
        window.select(window.PAGES.index('好友采集'))
        preview = window.findChild(QLabel, 'friend_crop_preview')
        choices = window.findChild(QComboBox, 'farm_friend_crop')
        rng = np.random.default_rng(51)

        def save_sample(crop, *, new):
            image = Image.new('RGB', (630, 1422))
            patch = rng.integers(20, 230, (32, 40, 3), dtype=np.uint8)
            self.controller.show_friend_crop_picker(image, crop, [((240, 675), patch)], new)
            picker = next(child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
            canvas = next(child for child in picker.winfo_children() if isinstance(child, ttk.Label) and getattr(child, 'image', None))
            self.root.update()
            if crop == CUSTOM_FRIEND_CROP:
                controls = next(child for child in picker.winfo_children() if isinstance(child, ttk.Frame))
                example_button = next(child for child in controls.winfo_children() if isinstance(child, ttk.Button))
                example_button.invoke()
                example = next(child for child in picker.winfo_children() if isinstance(child, tk.Toplevel))
                picture = next(child for child in example.winfo_children() if isinstance(child, ttk.Label))
                self.assertGreater(picture.image.width(), 200)
                example.destroy()
            canvas.event_generate('<Button-1>', x=240, y=165)
            self.wait_for(lambda: not picker.winfo_exists())
            return friend_crop_sample_path(self.folder, crop)

        legacy = save_sample(CUSTOM_FRIEND_CROP, new=False)
        self.assertTrue(legacy.is_file())
        legacy_bytes = legacy.read_bytes()
        first = save_sample('雨后铃兰', new=True)
        first_bytes = first.read_bytes()
        second = save_sample('橙色雏菊', new=True)
        self.wait_for(lambda: choices.currentText() == '橙色雏菊')
        self.assertGreaterEqual(choices.findText('雨后铃兰'), 0)
        self.assertGreaterEqual(choices.findText(CUSTOM_FRIEND_CROP), 0)
        self.assertFalse(preview.pixmap().isNull())
        second_color = preview.pixmap().toImage().pixelColor(36, 28)
        index = choices.findText('雨后铃兰')
        choices.setCurrentIndex(index)
        choices.activated.emit(index)
        self.wait_for(lambda: preview.pixmap().toImage().pixelColor(36, 28) != second_color)
        self.assertEqual(first.read_bytes(), first_bytes)
        second_bytes = second.read_bytes()
        save_sample('雨后铃兰', new=False)
        self.assertNotEqual(first.read_bytes(), first_bytes)
        self.assertEqual(second.read_bytes(), second_bytes)
        self.assertEqual(legacy.read_bytes(), legacy_bytes)

        recorded_sample = first.read_bytes()
        size = (1260, 2844)
        positions = PagePositions(self.folder, 'test-phone', size, 'friend_crop_probe')
        self.controller.show_friend_crop_picker(
            Image.new('RGB', (630, 1422)), '雨后铃兰', [((240, 675), np.zeros((32, 40, 3), dtype=np.uint8))],
            probe_context=(positions, (True, (8, -10))))
        picker = next(child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
        canvas = next(child for child in picker.winfo_children() if isinstance(child, ttk.Label) and getattr(child, 'image', None))
        self.root.update()
        canvas.event_generate('<Button-1>', x=240, y=165)
        self.wait_for(lambda: not picker.winfo_exists())
        self.assertEqual(PagePositions(self.folder, 'test-phone', size, 'friend_crop_probe').values,
                         {'雨后铃兰': [232, 685, 1]})
        self.assertEqual(first.read_bytes(), recorded_sample)
        toggle = window.findChild(QCheckBox, 'farm_friend_crop_probe')
        self.assertFalse(toggle.isChecked())
        toggle.click()
        self.wait_for(lambda: self.controller.farm_friend_crop_probe.get())

        window.close()
        self.wait_for(lambda: self.session.closed)
        self.open_app()
        self.assertEqual(self.controller.farm_friend_crop.get(), '雨后铃兰')
        self.assertEqual(self.controller.crop_preview('friend')[0], first)
        self.assertTrue(self.controller.farm_friend_crop_probe.get())

    def test_seed_preview_uses_current_device_then_base_icon(self):
        from types import SimpleNamespace
        from PIL import Image
        from page_positions import PagePositions
        from seedbar_calibration import save_device_seed, seed_template_path
        from PySide6.QtWidgets import QLabel

        window = self.open_modern()
        self.controller.farm_crop.set('黄色向日葵')
        address, size = '172.18.0.1:5252', (1260, 2844)
        self.controller.tcp_address.set(address)
        self.controller.preview_device = SimpleNamespace(device=address, screen_size=size, address=address,
                                                         hdc=self.controller.hdc.get())
        positions = PagePositions(self.folder, address, size, 'farm_seedbar')
        sample = seed_template_path(positions, '黄色向日葵')
        save_device_seed(Image.new('RGB', (80, 90), 'purple'), sample)
        self.assertEqual(self.controller.crop_preview('farm'), (sample, '当前设备图标'))
        preview = window.findChild(QLabel, 'farm_crop_preview')
        self.wait_for(lambda: preview.accessibleName() == '当前设备图标')
        self.assertFalse(preview.pixmap().isNull())
        self.controller.tcp_address.set('')
        self.wait_for(lambda: preview.accessibleName() == '基准图标')
        self.assertTrue(self.controller.crop_preview('farm')[0].is_file())

    def test_icon_editor_entry_is_shared_and_does_not_connect_before_capture(self):
        from PySide6.QtWidgets import QPushButton
        from tkinter import ttk
        window = self.open_modern()
        locate = next(item for item in window.findChildren(QPushButton) if item.property('actionName') == 'redetect_page')
        action = next(a for a in locate.menu().actions() if '图标模板管理' in a.text())
        with patch.object(self.controller, 'capture_friend_icon') as capture:
            action.trigger()
            self.wait_for(lambda: any(isinstance(w, tk.Toplevel) for w in self.root.winfo_children()))
            dialog = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
            panel, = dialog.winfo_children()
            chooser = next(w for w in panel.winfo_children() if isinstance(w, ttk.Combobox))
            from friend_icons import LABELS
            from recognition_tools import TOOLS
            self.assertEqual(tuple(chooser['values']), (*LABELS.values(), *(t[0] for t in TOOLS.values())))
            self.assertIn('花园订单 · 关闭按钮', chooser['values'])
            self.assertIn('好友花园 · 剪刀范围', chooser['values'])
            capture.assert_not_called()
            chooser.current(1)
            next(w for w in panel.winfo_children() if isinstance(w, ttk.Button)).invoke()
            capture.assert_called_once_with('friends_button')

    def test_page_redetect_menu_opens_all_annotated_examples_offline(self):
        from tkinter import ttk
        from PySide6.QtWidgets import QPushButton

        window = self.open_modern()
        locate = next(item for item in window.findChildren(QPushButton) if item.property('actionName') == 'redetect_page')
        help_action = locate.menu().actions()[0]
        self.assertIn('图文说明', help_action.text())
        with patch.object(self.controller, 'launch') as launch:
            help_action.trigger()
            self.wait_for(lambda: any(isinstance(widget, tk.Toplevel) for widget in self.root.winfo_children()))
            dialog = next(widget for widget in self.root.winfo_children() if isinstance(widget, tk.Toplevel))
            frame, = dialog.winfo_children()
            chooser = next(widget for widget in frame.winfo_children() if isinstance(widget, ttk.Combobox))
            preview = next(widget for widget in frame.winfo_children() if hasattr(widget, 'image'))
            self.assertEqual(tuple(chooser['values']), tuple(self.controller.PAGE_REDETECT_GUIDE))
            for index in range(len(chooser['values'])):
                chooser.current(index)
                chooser.event_generate('<<ComboboxSelected>>')
                self.assertGreater(preview.image.width(), 200)
            launch.assert_not_called()
            dialog.destroy()

    def test_local_model_diagnostics_toggle_is_independent_and_persists(self):
        from PySide6.QtWidgets import QCheckBox

        window = self.open_modern()
        window.select(1)
        check = window.findChild(QCheckBox, 'farm_local_model_diagnostics')
        self.assertIsNotNone(check)
        self.assertFalse(check.isChecked())
        control = self.controller.garden_control = app.GardenControl(self.controller.stop)
        check.click()
        self.wait_for(lambda: control.runtime_settings().get('local_model_diagnostics') is True)
        self.assertFalse(self.controller.farm_local_seedbar_model.get())
        self.assertTrue(app.local_model_logging_preference(self.folder)['local_model_diagnostics'])
        check.click()
        self.wait_for(lambda: control.runtime_settings().get('local_model_diagnostics') is False)
        self.assertFalse(app.local_model_logging_preference(self.folder)['local_model_diagnostics'])

    def test_friend_fast_toggle_and_comparison_in_modern_view(self):
        from PySide6.QtWidgets import QCheckBox, QPushButton
        window = self.open_modern()
        window.select(window.PAGES.index('好友采集'))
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
        window.select(window.PAGES.index('好友采集'))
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

    def test_order_toggle_and_interval_in_modern_view(self):
        from PySide6.QtWidgets import QCheckBox, QLineEdit
        window = self.open_modern()
        window.select(window.PAGES.index('自动种植'))
        checkbox = window.findChild(QCheckBox, 'orders_enabled')
        interval = window.findChild(QLineEdit, 'order_interval_ms')
        self.assertTrue(checkbox.isChecked())
        self.assertEqual(interval.text(), '600')
        checkbox.click()
        self.wait_for(lambda: not self.controller.orders_enabled.get())
        interval.selectAll()
        self.qt_test.keyClicks(interval, '450')
        self.qt_test.keyClick(interval, self.qt_keys.Key_Return)
        self.wait_for(lambda: not self.session.pending)
        saved = json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))
        self.assertFalse(saved['orders_enabled'])
        self.assertEqual(saved['order_interval_ms'], 450)

    def test_new_seed_and_daily_start_controls_in_modern_view(self):
        from PySide6.QtWidgets import QCheckBox, QComboBox, QLineEdit, QPushButton
        window = self.open_modern()
        window.select(window.PAGES.index('自动种植'))
        add = next(b for b in window.findChildren(QPushButton) if b.property('actionName') == 'add_farm_crop')
        name = window.findChild(QLineEdit, 'farm_custom_name')
        combo = window.findChild(QComboBox, 'farm_crop')
        self.assertFalse(name.isEnabled())
        add.click()
        self.wait_for(lambda: name.isEnabled() and add.text() == '保存新品种')
        self.controller.farm_custom_name.set('梅花')
        self.controller.farm_minutes.set('45')
        add.click()
        self.wait_for(lambda: combo.currentText() == '梅花' and not name.isEnabled())
        enabled = window.findChild(QCheckBox, 'farm_high_start_enabled')
        self.assertFalse(enabled.isChecked())
        self.assertEqual(window.findChild(QLineEdit, 'farm_high_start_time').text(), '03:00')
        enabled.click()
        self.wait_for(lambda: self.controller.farm_high_start_enabled.get())
        self.assertEqual(self.controller.high_start_settings()['high_start_time'], '03:00')

    def test_planting_wait_friend_switches_are_exclusive_in_modern_view(self):
        from PySide6.QtWidgets import QCheckBox
        window=self.open_modern()
        window.select(window.PAGES.index('自动种植'))
        ordinary=window.findChild(QCheckBox,'farm_friend_harvest')
        high=window.findChild(QCheckBox,'farm_friend_harvest_high')
        self.assertIsNotNone(ordinary)
        self.assertIsNotNone(high)
        self.assertFalse(high.isChecked())
        ordinary.click()
        self.wait_for(lambda: self.controller.farm_friend_harvest.get())
        high.click()
        self.wait_for(lambda: self.controller.farm_friend_harvest_high.get() and not ordinary.isChecked())
        ordinary.click()
        self.wait_for(lambda: self.controller.farm_friend_harvest.get() and not high.isChecked())

    def test_task_toggle_keeps_garden_state_when_switching_interfaces(self):
        from PySide6.QtWidgets import QPushButton
        controller = self.controller
        controller.running = True
        control = controller.garden_control = app.GardenControl(controller.stop)
        control.start_farm({})
        control.start_friends()
        controller.refresh_task_buttons()
        window = self.open_modern()
        window.select(window.PAGES.index('好友采集'))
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

    def test_friend_mode_buttons_own_their_pause_and_block_other_mode(self):
        from PySide6.QtWidgets import QPushButton
        controller = self.controller
        controller.running = True
        control = controller.garden_control = app.GardenControl(controller.stop)
        control.start_farm({})  # Keeps the shared worker alive after friend pause.
        window = self.open_modern()
        window.select(window.PAGES.index('好友采集'))
        buttons = {b.property('actionName'): b for b in window.findChildren(QPushButton)}
        for mode, own, other, caption in (
            ('high', 'high_friends', 'friends', '暂停搜索高阶好友采集'),
            ('normal', 'friends', 'high_friends', '暂停好友采集'),
        ):
            with self.subTest(mode=mode):
                with patch.object(controller, 'start_high_friend_loop' if mode == 'high' else 'start_friend_loop',
                                  side_effect=lambda: control.start_friends(mode=mode)) as start:
                    buttons['toggle_' + own].click()
                    self.wait_for(lambda: start.called)
                    start.assert_called_once_with()
                active, blocked = buttons['toggle_' + own], buttons['toggle_' + other]
                self.wait_for(lambda: active.text() == caption and not blocked.isEnabled())
                window.refresh(allow_switch=True)
                self.assertEqual(window.friend_status.text(), '高阶好友采集中' if mode == 'high' else '普通好友采集中')
                control.friend_limit_reached = True
                window.refresh(allow_switch=True)
                self.assertEqual(window.friend_status.text(), '今日采集已达限额，等待次日')
                self.assertFalse(window.recheck_limit.isHidden())
                window.recheck_limit.click()
                self.assertTrue(control.limit_recheck.is_set())
                control.friend_limit_from_list = True
                window.refresh(allow_switch=True)
                self.assertEqual(window.friend_status.text(), '首页无剪刀，按今日满额处理')
                control.friend_limit_from_list = False
                control.friend_limit_reached = False
                self.assertEqual(control.runtime_settings()['friend_mode'], mode)
                self.assertEqual(controller.task_buttons[own].cget('text'), caption)
                self.assertTrue(controller.task_buttons[other].instate(['disabled']))
                # A queued click from before the UI refresh cannot switch modes.
                controller.toggle_task(other, 'idle')
                self.assertEqual(control.runtime_settings()['friend_mode'], mode)
                active.click()
                self.wait_for(lambda: controller.task_button_state(own) == 'stopping')
                window.refresh(allow_switch=True)
                self.assertEqual(window.friend_status.text(), '正在暂停')
                self.assertFalse(blocked.isEnabled())
                self.assertTrue(controller.task_buttons[other].instate(['disabled']))
                self.assertFalse(control.friend_enabled.is_set())
                control.acknowledge_pauses()
                self.wait_for(lambda: active.isEnabled() and blocked.isEnabled())
                window.refresh(allow_switch=True)
                self.assertEqual(window.friend_status.text(), '未运行')
                self.assertEqual(controller.task_button_state(own), 'idle')
                self.assertEqual(controller.task_button_state(other), 'idle')
        self.assertTrue(control.farm_enabled.is_set())

    def test_new_controls_commit_old_settings_and_delegate_selected_account(self):
        from PySide6.QtWidgets import QLineEdit, QPushButton
        window = self.open_modern()
        window.select(window.PAGES.index('设备与设置'))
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
        window.select(window.PAGES.index('设备与设置'))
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

    @unittest.skipUnless(sys.platform == 'win32', 'Uses the Windows image opener')
    def test_log_image_links_preserve_text_selection_and_open_on_click(self):
        from PySide6.QtCore import QUrl

        window = self.open_modern()
        window.select(window.PAGES.index('运行日志'))
        folder = self.folder / '诊断 截图'
        folder.mkdir()
        image = folder / '原图 #1.png'
        image.touch()
        message = f'诊断原图：{image}（1260×2844）；非图片：{folder / "说明.txt"}'
        self.controller.log(message)
        self.controller.pump()
        window.refresh_log()
        box = window.log_box
        self.assertIn(message, box.toPlainText())
        self.assertIn(message, (self.folder / 'logs' / 'assistant.log').read_text(encoding='utf-8'))
        path_cursor = box.document().find(str(image))
        box.setTextCursor(path_cursor)
        start = path_cursor.selectionEnd() - len(image.name)
        path_cursor.setPosition(start + 1)
        click = box.cursorRect(path_cursor).center()
        self.assertEqual(QUrl(box.anchorAt(click)).toLocalFile(), image.as_posix())
        plain_cursor = box.document().find('1260×2844')
        self.assertFalse(box.anchorAt(box.cursorRect(plain_cursor).center()))
        box.setTextCursor(path_cursor)
        target = box.viewport()
        path_cursor.setPosition(start + len(image.name) - 1)
        drag_end = box.cursorRect(path_cursor).center()
        with patch('desktop_ui.os.startfile') as open_file, patch('desktop_ui.QMessageBox.warning') as warning:
            self.qt_test.mousePress(target, self.qt_left, pos=click)
            self.qt_test.mouseMove(target, pos=drag_end)
            self.qt_test.mouseRelease(target, self.qt_left, pos=drag_end)
            self.assertTrue(box.textCursor().hasSelection())
            open_file.assert_not_called()
            self.qt_test.mouseClick(target, self.qt_left, pos=click)
            open_file.assert_called_once_with(str(image.resolve()))
            warning.assert_not_called()
            image.unlink()
            self.qt_test.mouseClick(target, self.qt_left, pos=click)
            open_file.assert_called_once()
            self.assertIn('图片文件已找不到', warning.call_args.args[2])

    def test_clear_log_preview_survives_view_switch_and_keeps_audit_file(self):
        from PySide6.QtWidgets import QPushButton

        window = self.open_modern()
        self.controller.log('清空前的日志')
        self.controller.pump()
        window.select(window.PAGES.index('运行日志'))
        window.refresh(allow_switch=True)
        self.assertIn('清空前的日志', window.log_box.toPlainText())
        button, = (item for item in window.findChildren(QPushButton)
                   if item.property('actionName') == 'clear_log_preview')
        button.click()
        self.wait_for(lambda: not window.log_box.toPlainText())
        self.assertEqual(self.controller.logbox.get('1.0', 'end-1c'), '')
        self.controller.log('清空后收到的日志')
        self.controller.pump()
        window.select(window.PAGES.index('设备与设置'))
        window.select(window.PAGES.index('运行日志'))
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
        window.select(window.PAGES.index('运行日志'))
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
