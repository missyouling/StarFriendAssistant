import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk
import unittest
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, call, patch
from PIL import Image

import app


class InterfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.data_patch = patch.object(app, 'DATA', self.folder)
        self.data_patch.start()
        (self.folder / 'accounts.txt').write_text('4444444444', encoding='utf-8')
        app.write_result(self.folder / 'results.csv', '1111111111', '异常跳过：识别不一致')
        app.write_result(self.folder / 'results.csv', '2222222222', '异常跳过：识别不一致')
        self.root = tk.Tk()
        self.ui = app.App(self.root)
        self.root.update()

    def tearDown(self):
        for timer in self.root.tk.call('after', 'info'):
            self.root.after_cancel(timer)
        self.root.destroy()
        self.data_patch.stop()
        self.temp.cleanup()

    def test_saved_preview_panel_filters_and_renders_without_phone(self):
        from types import SimpleNamespace
        import saved_previews
        a = SimpleNamespace(key='a', group='好友样本', title='霞汐水晶莲 · 成长期', detail='已保存的原样本')
        b = SimpleNamespace(key='b', group='框选', title='资料页 ID 区域', detail='示意图（未保存原图）')
        def descendants(w):
            for child in w.winfo_children():
                yield child
                yield from descendants(child)
        with (patch.object(saved_previews, 'entries', return_value=[a, b]),
              patch.object(saved_previews, 'render', return_value=Image.new('RGB',(30,40))) as render,
              patch.object(app.Device, 'command') as hdc):
            self.ui.show_saved_previews('霞汐')
            win = next(w for w in self.root.winfo_children() if isinstance(w,tk.Toplevel))
            tree = next(w for w in descendants(win) if isinstance(w,ttk.Treeview))
            search = next(w for w in descendants(win) if isinstance(w,ttk.Entry))
            self.assertEqual(len(tree.get_children()), 1)
            render.assert_called_once_with(a)
            search.delete(0,'end'); search.insert(0,'资料页')
            self.root.update()
            self.assertEqual(len(tree.get_children()), 1)
            self.assertEqual(tree.item(tree.get_children()[0],'values'), (b.title,))
            render.assert_called_with(b)
            hdc.assert_not_called()
            win.destroy()

    def test_current_crop_preview_displays_existing_sample_without_phone(self):
        path = self.folder / 'sample.png'
        Image.new('RGB', (36, 28), '#f2577e').save(path)
        with (patch.object(self.ui, 'crop_preview_state', return_value=(path, '成熟作物样本', 1)),
              patch.object(app.Device, 'command') as hdc):
            self.ui.show_current_crop_preview('friend')
            win = next(w for w in self.root.winfo_children() if isinstance(w,tk.Toplevel))
            self.assertEqual(win.title(), '查看作物样本')
            panel, = win.winfo_children()
            self.assertTrue(any(getattr(child,'image',None) for child in panel.winfo_children()))
            hdc.assert_not_called()
            win.destroy()

    def test_high_friend_roster_shows_read_only_availability_sorted(self):
        from high_friend_list import HighFriendList
        from high_friend_visits import HighFriendVisits, set_cooldown_minutes
        from friend_harvest import high_friend_receipt_path

        roster = HighFriendList(self.folder)
        fp, crop = 'a' * 64, '芋泥毛绒绒'
        waiting, ready, pending = '0123456789', '1123456789', '2123456789'
        for account, name in ((waiting,'等一会'),(ready,'可以拜访'),(pending,'核验中')):
            roster.upsert(account, name)
        self.ui.farm_friend_crop.set(crop)
        self.assertTrue(set_cooldown_minutes(self.folder,crop,240))
        visits = HighFriendVisits(self.folder,fp)
        self.assertTrue(visits.record_visit(waiting, requested_crop=crop, observed_crop=crop,
                                          confirmed_collected=24, remaining_scissors=0, outcome='collected'))
        self.assertTrue(visits.defer_after_full_collection(waiting,crop,configured_minutes=240,
                                                          fresh_same_friend=True))
        receipt = high_friend_receipt_path(self.folder,fp,pending)
        receipt.parent.mkdir(parents=True)
        receipt.write_text('pending', encoding='utf8')
        before = visits.observation(waiting)
        with patch.object(self.ui,'high_friend_status_phone',return_value=(fp,'当前任务手机')), \
             patch.object(app.Device,'command') as command:
            self.ui.show_high_friends()
            window = next(w for w in self.root.winfo_children() if isinstance(w,tk.Toplevel))
            tree = next(w for f in window.winfo_children() for w in f.winfo_children()
                        if isinstance(w,ttk.Treeview))
            self.assertEqual(tree.get_children(), (ready,waiting,pending))
            self.assertEqual([tree.item(row,'values')[2] for row in tree.get_children()],
                             ['可列入下轮','等待复访','采集结果待确认'])
            self.assertNotEqual(tree.item(waiting,'values')[3], '—')
            tree.selection_set(ready)
            bar = next(f for f in window.winfo_children() if any(
                isinstance(w,ttk.Button) and w.cget('text')=='修改名称' for w in f.winfo_children()))
            with patch.object(app.simpledialog,'askstring',return_value='新名称'):
                next(w for w in bar.winfo_children() if w.cget('text')=='修改名称').invoke()
            self.assertEqual(tree.item(ready,'values')[1], '新名称')
            self.assertEqual(tree.selection(), (ready,))
            command.assert_not_called()
            window.destroy()
        self.assertEqual(visits.observation(waiting),before)

    def test_high_friend_roster_growth_policy_and_observation_are_explicit(self):
        from high_friend_list import HighFriendList
        from high_friend_visits import HighFriendVisits, growth_priority_minutes

        fp, crop, account = 'a' * 64, '芋泥毛绒绒', '0123456789'
        HighFriendList(self.folder).upsert(account, '测试好友')
        self.ui.farm_friend_crop.set(crop)
        visits = HighFriendVisits(self.folder, fp)
        self.assertTrue(visits.record_visit(account, requested_crop=crop))
        record = visits.observation(account)
        record.update(crop_match='target', growth_stage='growing',
                      scissors_known=True, visible_scissors=0)
        self.assertTrue(visits._write(account, record))
        def widgets(parent):
            for widget in parent.winfo_children():
                yield widget
                yield from widgets(widget)
        with patch.object(self.ui,'high_friend_status_phone',return_value=(fp,'当前任务手机')), \
             patch.object(self.ui,'capture_friend_growth') as capture, \
             patch.object(app.Device,'command') as command:
            self.ui.show_high_friends()
            window = next(w for w in self.root.winfo_children() if isinstance(w,tk.Toplevel))
            all_widgets = list(widgets(window))
            tree = next(w for w in all_widgets if isinstance(w,ttk.Treeview))
            self.assertEqual(tree.item(account,'values')[4], '目标作物 · 成长期 · 0 把剪刀')
            self.assertEqual(growth_priority_minutes(self.folder,crop), 0)
            check = next(w for w in all_widgets if isinstance(w,ttk.Checkbutton)
                         and w.cget('text') == '优先搜索待采集的成长期')
            check.invoke()
            self.assertEqual(growth_priority_minutes(self.folder,crop), 0)
            save = next(w for w in all_widgets if isinstance(w,ttk.Button)
                        and w.cget('text') == '保存优先策略')
            save.invoke()
            self.assertEqual(growth_priority_minutes(self.folder,crop), 15)
            next(w for w in all_widgets if isinstance(w,ttk.Button)
                 and w.cget('text') == '绑定成长期样本').invoke()
            capture.assert_called_once()
            check.invoke(); save.invoke()
            self.assertEqual(growth_priority_minutes(self.folder,crop), 0)
            self.assertEqual(visits.observation(account),record)
            command.assert_not_called()
            window.destroy()

    def test_wol_subscription_queues_during_crop_wait_and_interlocks_pairing_and_forget(self):
        from wol_push import Pairing

        self.ui.running = True
        control = self.ui.garden_control = app.GardenControl(self.ui.stop)
        control.start_farm({})
        control.accepts_wol_pairing = True
        pairing = Pairing('current-usb-device', '0' * 32, 'token')
        self.ui.garden_alerts.sender = Mock(url='https://push.example.test')
        with patch.object(self.ui.garden_alerts.store, 'load', return_value=pairing), \
             patch.object(self.ui.garden_alerts.store, 'forget') as forget, \
             patch('app.setup_harvest_subscription') as setup, \
             patch('app.threading.Thread') as status_thread:
            self.ui.refresh_wol_status()
            self.assertIn('已配对', self.ui.wol_pair_status.get())
            self.ui.connect_harvest_subscription()
            setup.assert_not_called()
            self.assertFalse(any(self.ui.wol_actions_enabled.values()))
            self.ui.forget_wol()
            forget.assert_not_called()
            work, _ = control.take_wol_pairing()
            work(Mock(hdc='active-hdc', device=pairing.target))
            self.ui.pump()
            setup.assert_called_once_with(self.folder, 'active-hdc', pairing.target, setup.call_args.args[3], self.ui.log)
            self.assertTrue(self.ui.running)
            self.assertTrue(control.farm_enabled.is_set())
            self.assertTrue(all(self.ui.wol_actions_enabled.values()))
            self.ui.garden_alerts.sender.harvest_subscription_enabled.return_value = True
            status_thread.call_args.kwargs['target']()
            self.ui.pump()
            self.assertIn('已开启', self.ui.wol_subscription_status.get())
            self.ui.tcp_address.set('192.168.1.2:12345')
            self.assertIn('不一致', self.ui.wol_pair_status.get())
            self.assertFalse(self.ui.wol_actions_enabled['connect_harvest_subscription'])

    def test_wol_pairing_displays_qr_before_allowing_fallback_to_manual(self):
        self.ui.hdc.set(app.sys.executable)

        def fake_pair(data, hdc, target, stop, on_ready):
            on_ready(f'wol-push-pair:v1:{"0" * 32}:{"1" * 32}', time.monotonic() + 10)
            stop.wait(3)
            raise InterruptedError('test cancelled')

        def wait_for(condition):
            deadline = time.monotonic() + 3
            while not condition() and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertTrue(condition())

        with patch('app.pair_phone_with_qr', side_effect=fake_pair), \
             patch.object(self.ui, 'pair_wol_manually') as manual:
            self.ui.pair_wol()
            window, = (child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
            panel, = window.winfo_children()
            wait_for(lambda: any(getattr(label, 'image', None) for label in panel.winfo_children()))
            manual.assert_not_called()
            buttons, = (child for child in panel.winfo_children() if isinstance(child, ttk.Frame))
            fallback, = (child for child in buttons.winfo_children() if child.cget('text') == '手动输入密钥')
            fallback.invoke()
            wait_for(lambda: manual.called)
            self.assertTrue(self.ui.stop.is_set())
            self.assertFalse(self.ui.running)
            manual.assert_called_once_with(app.sys.executable, '')

    def test_wol_pairing_success_closes_qr_and_releases_dialog_grab(self):
        self.ui.hdc.set(app.sys.executable)
        approved = threading.Event()
        pairing_stops = []

        def fake_pair(data, hdc, target, stop, on_ready):
            pairing_stops.append(stop)
            on_ready(f'wol-push-pair:v1:{"0" * 32}:{"1" * 32}', time.monotonic() + 10)
            if not approved.wait(5):
                raise InterruptedError('未收到测试确认')

        def wait_for(condition):
            deadline = time.monotonic() + 3
            while not condition() and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertTrue(condition())

        with patch('app.pair_phone_with_qr', side_effect=fake_pair):
            self.ui.pair_wol()
            window, = (child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
            panel, = window.winfo_children()
            try:
                wait_for(lambda: any(getattr(label, 'image', None) for label in panel.winfo_children()))
                self.assertEqual(self.root.grab_current(), window)
            finally:
                approved.set()
            wait_for(lambda: not window.winfo_exists())
        self.assertIsNone(self.root.grab_current())
        self.assertIsNone(self.ui.wol_pairing_stop)
        self.assertFalse(self.ui.running)
        self.assertFalse(pairing_stops[0].is_set())

    def test_public_wol_pairing_attempts_subscription_and_keeps_retry_available(self):
        from wol_push import Pairing, PublicPushConfig

        self.ui.hdc.set(app.sys.executable)
        self.ui.garden_alerts.sender = None
        self.ui.wol_public = PublicPushConfig('https://push.example.test/wol/notify')
        self.ui.tcp_address.set('')
        pairing = Pairing('device', 'a' * 32, 'phone-token')
        with patch.object(self.ui.garden_alerts.store, 'load', return_value=pairing), \
             patch('app.pair_phone_with_qr'), \
             patch('app.setup_harvest_subscription', side_effect=RuntimeError('测试登记故障')) as setup:
            self.ui.pair_wol()
            deadline = time.monotonic() + 3
            while self.ui.wol_pairing_stop is not None and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertIsNone(self.ui.wol_pairing_stop)
            setup.assert_called_once()
            self.assertTrue(self.ui.wol_actions_enabled['connect_harvest_subscription'])
            self.assertIn('重试', self.ui.wol_subscription_status.get())

    def test_wol_pairing_can_be_cancelled_during_garden_countdown(self):
        self.ui.running = True
        control = self.ui.garden_control = app.GardenControl(self.ui.stop)
        control.start_farm({})
        control.accepts_wol_pairing = True
        device = app.Device(app.sys.executable, '')
        device.device = 'expected-usb-device'
        calls = []

        def fake_pair(data, hdc, target, stop, on_ready):
            calls.append((hdc, target, stop))
            on_ready(f'wol-push-pair:v1:{"0" * 32}:{"1" * 32}', time.monotonic() + 5)
            self.assertTrue(stop.wait(3))
            raise InterruptedError('已取消配对。')

        def wait_for(condition):
            deadline = time.monotonic() + 3
            while not condition() and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertTrue(condition())

        with patch('app.pair_phone_with_qr', side_effect=fake_pair), patch.object(
                self.ui, 'connect_wol_pairing_target') as reconnect:
            self.ui.pair_wol()
            work, _ = control.take_wol_pairing()
            worker = threading.Thread(target=work, args=(device,), daemon=True)
            worker.start()
            window, = (child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
            panel, = window.winfo_children()
            wait_for(lambda: any(getattr(label, 'image', None) for label in panel.winfo_children()))
            stop = self.ui.wol_pairing_stop
            self.assertEqual(calls, [(app.sys.executable, device.device, stop)])
            buttons, = (child for child in panel.winfo_children() if isinstance(child, ttk.Frame))
            cancel, = (child for child in buttons.winfo_children() if child.cget('text') == '取消')
            cancel.invoke()
            wait_for(lambda: self.ui.wol_pairing_stop is None)
            worker.join(1)
            reconnect.assert_not_called()
        self.assertTrue(stop.is_set())
        self.assertTrue(self.ui.running)
        self.assertTrue(control.farm_enabled.is_set())
        self.assertFalse(self.ui.stop.is_set())

    def test_manual_completion_and_correction_are_recorded(self):
        self.ui.error_list.selection_set('1111111111')
        self.ui.resolve_error()
        self.assertFalse(self.ui.error_list.exists('1111111111'))
        self.assertTrue(self.ui.history_list.exists('1111111111'))
        self.ui.error_list.selection_set('2222222222')
        with patch('app.simpledialog.askstring', return_value='3333333333'):
            self.ui.correct_error()
        self.assertFalse(self.ui.error_list.exists('2222222222'))
        self.assertIn('3333333333', self.ui.ids.get('1.0', 'end'))
        self.assertEqual(app.load_history(self.folder / 'results.csv')['2222222222'], '人工修正为 3333333333')

    def test_successful_retry_moves_to_history(self):
        class Device:
            def add_one(self, account):
                return '已发出申请'
        with patch('app.time.sleep'):
            app.process_batch(Device(), ['1111111111'], app.load_history(self.folder / 'results.csv'), True,
                              threading.Event(), lambda _: None, self.folder / 'results.csv',
                              lambda account, result: self.ui.events.put(('result', (account, result))))
        self.ui.pump()
        self.assertFalse(self.ui.error_list.exists('1111111111'))
        self.assertEqual(self.ui.history_list.item('1111111111', 'values')[1], '已发出申请')

    def test_start_farm_resumes_pending_without_confirmation(self):
        pending = self.folder / 'farm_pending.json'
        pending.write_text('{}', encoding='utf-8')
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        with patch('app.messagebox.askyesno') as confirm, patch.object(self.ui, 'launch_garden') as launch:
            self.ui.start_farm()
        launch.assert_called_once()
        confirm.assert_not_called()
        self.assertNotIn('resume_current_garden', launch.call_args.args[0].farm_config)
        self.assertEqual(pending.read_text(encoding='utf-8'), '{}')

    def test_farm_interval_is_saved_and_restored(self):
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        self.ui.farm_interval_ms.set('850')
        with patch.object(self.ui, 'launch') as launch:
            self.ui.start_farm()
        launch.assert_called_once()
        settings = json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))
        self.assertEqual(settings['click_interval_ms'], 850)
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertEqual(restored.farm_interval_ms.get(), '850')
        window.destroy()

    def test_screen_awake_settings_are_saved_and_restored(self):
        self.ui.awake_enabled.set(True)
        self.ui.awake_interval.set('15')
        self.assertTrue(self.ui.update_screen_awake())
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertTrue(restored.awake_enabled.get())
        self.assertEqual(restored.awake_interval.get(), '15')
        window.destroy()

    def test_invalid_screen_awake_interval_keeps_previous_setting(self):
        self.ui.awake_enabled.set(True)
        self.ui.awake_interval.set('16')
        self.assertTrue(self.ui.update_screen_awake())
        self.ui.awake_interval.set('0')
        with patch('app.messagebox.showerror'):
            self.assertFalse(self.ui.update_screen_awake())
        self.assertEqual(self.ui.screen_awake.settings(), (True, 16))

    def test_named_farm_crops_restore_independent_minutes_and_icons(self):
        from crops import CUSTOM, save_template
        for name, minutes, color in [('小蓝花', '30', 'blue'), ('小红花', '60', 'red')]:
            self.ui.farm_crop.set(CUSTOM)
            self.ui.farm_crop_changed()
            self.ui.farm_custom_name.set(name)
            self.ui.farm_minutes.set(minutes)
            self.assertTrue(self.ui.add_farm_crop())
            save_template(Image.new('RGB', (900, 1800), color), self.folder, name, 400, 1685)
        self.ui.farm_minutes.set('90')
        self.assertTrue(self.ui.save_farm_preference('minutes'))
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            for name, minutes, rgb in [('小蓝花', '30', (0, 0, 255)), ('小红花', '90', (255, 0, 0))]:
                self.assertIn(name, restored.farm_crop_choices())
                restored.farm_crop.set(name)
                restored.farm_crop_changed()
                self.assertEqual(restored.farm_minutes.get(), minutes)
                with Image.open(restored.crop_preview('farm')[0]) as icon:
                    self.assertEqual(icon.getpixel((0, 0)), rgb)
        finally:
            window.destroy()

    def test_legacy_farm_custom_becomes_named_without_losing_icon(self):
        settings = {'crop': app.CUSTOM, 'custom_name': '旧花', 'minutes': 42}
        (self.folder / 'farm_settings.json').write_text(json.dumps(settings), encoding='utf-8')
        Image.new('RGB', (80, 90), 'blue').save(self.folder / 'farm_custom_seed.png')
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertEqual(restored.farm_crop.get(), '旧花')
            self.assertEqual(restored.farm_catalog, {'旧花': 42})
            self.assertTrue(restored.crop_preview('farm')[0].is_file())
        finally:
            window.destroy()

    def test_high_start_time_opt_in_restores_and_rejects_bad_time(self):
        self.assertFalse(self.ui.farm_high_start_enabled.get())
        self.assertEqual(self.ui.farm_high_start_time.get(), '03:00')
        self.ui.farm_high_start_enabled.set(True)
        self.ui.farm_high_start_time.set('05:15')
        self.assertTrue(self.ui.save_farm_preference('high_start_time'))
        self.ui.farm_high_start_time.set('24:00')
        self.assertFalse(self.ui.save_farm_preference('high_start_time'))
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertTrue(restored.farm_high_start_enabled.get())
            self.assertEqual(restored.farm_high_start_time.get(), '05:15')
        finally:
            window.destroy()

    def test_added_crop_defaults_and_restoration(self):
        for name, expected in [('白色初心蕊', '15'), ('粉色筑梦花', '30'),
                               ('蓝色听海铃', '60'), ('彩色星云球', '120')]:
            self.ui.farm_crop.set(name); self.ui.farm_crop_changed()
            self.assertEqual(self.ui.farm_minutes.get(), expected)
        (self.folder / 'farm_settings.json').write_text(json.dumps({'crop': '白色初心蕊', 'minutes': 15}), encoding='utf-8')
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertEqual(restored.farm_crop.get(), '白色初心蕊')
        self.assertEqual(restored.farm_minutes.get(), '15')
        window.destroy()

    def test_legacy_crop_selection_restores_formal_name_and_maturity(self):
        for saved_minutes, expected_minutes in (('', '240'), (235, '235')):
            settings = {'crop': '粉色猫脸花（暂名）', 'minutes': saved_minutes}
            (self.folder / 'farm_settings.json').write_text(json.dumps(settings), encoding='utf-8')
            window = tk.Toplevel(self.root)
            try:
                restored = app.App(window)
                self.assertEqual(restored.farm_crop.get(), '草莓毛绒绒')
                self.assertEqual(restored.farm_minutes.get(), expected_minutes)
            finally:
                window.destroy()

    def test_batch_default_and_legacy_configuration_are_safe(self):
        self.assertTrue(self.ui.farm_device_batch.get())
        self.assertFalse(self.ui.farm_grid_model_beta.get())
        settings = {'crop': '黄色向日葵', 'minutes': 1, 'fast_click': True}
        (self.folder / 'farm_settings.json').write_text(json.dumps(settings), encoding='utf-8')
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertFalse(restored.farm_device_batch.get())
        self.assertFalse(restored.farm_grid_model_beta.get())
        window.destroy()

    def test_slow_mode_defaults_off_and_is_saved_for_next_start(self):
        self.assertFalse(self.ui.farm_slow_mode.get())
        self.ui.farm_slow_mode.set(True)
        self.assertTrue(self.ui.save_farm_preference('slow_mode'))
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertTrue(restored.farm_slow_mode.get())
        finally:
            window.destroy()

    def test_local_model_defaults_off_and_updates_running_farm(self):
        self.assertFalse(self.ui.farm_local_seedbar_model.get())
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        with patch.object(self.ui, 'launch_garden'):
            self.ui.start_farm()
        self.ui.farm_local_seedbar_model.set(True)
        self.assertTrue(self.ui.save_farm_preference('local_seedbar_model'))
        self.assertTrue(self.ui.garden_control.runtime_settings()['local_seedbar_model'])
        window = tk.Toplevel(self.root)
        try:
            self.assertTrue(app.App(window).farm_local_seedbar_model.get())
        finally:
            window.destroy()

    def test_local_model_diagnostics_defaults_off_and_restores_from_settings(self):
        self.assertFalse(self.ui.farm_local_model_diagnostics.get())
        self.assertFalse(app.local_model_logging_preference(self.folder)['local_model_diagnostics'])
        self.ui.farm_local_model_diagnostics.set(True)
        self.assertTrue(self.ui.save_farm_preference('local_model_diagnostics'))
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertTrue(restored.farm_local_model_diagnostics.get())
            self.assertFalse(restored.farm_local_seedbar_model.get())
        finally:
            window.destroy()

    def test_invalid_interval_does_not_start_or_save(self):
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        self.ui.farm_interval_ms.set('49')
        with patch.object(self.ui, 'launch') as launch, patch('app.messagebox.showerror'):
            self.ui.start_farm()
        launch.assert_not_called()
        self.assertFalse((self.folder / 'farm_settings.json').exists())

    def test_friend_settings_persist_and_scheduled_mode_is_rejected(self):
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        self.assertFalse(self.ui.farm_friend_harvest.get())
        self.assertEqual(self.ui.farm_friend_interval_ms.get(), '100')
        self.ui.farm_friend_harvest.set(True)
        self.ui.farm_friend_interval_ms.set('80')
        self.ui.farm_schedule.set(True)
        with patch.object(self.ui, 'launch') as launch, patch('app.messagebox.showerror'):
            self.ui.start_farm()
        launch.assert_not_called()
        self.ui.farm_schedule.set(False)
        with patch.object(self.ui, 'launch') as launch:
            self.ui.start_farm()
        launch.assert_called_once()
        settings = json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))
        self.assertTrue(settings['friend_harvest'])
        self.assertNotIn('friend_clicks', settings)
        self.assertNotIn('friend_batch_size', settings)
        self.assertEqual(settings['friend_interval_ms'], 80)
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertTrue(restored.farm_friend_harvest.get())
        self.assertEqual(restored.farm_friend_interval_ms.get(), '80')
        window.destroy()

    def test_wait_high_friend_option_is_exclusive_persisted_and_used(self):
        self.assertFalse(self.ui.farm_friend_harvest_high.get())
        self.ui.farm_friend_harvest.set(True)
        self.assertTrue(self.ui.save_farm_preference('friend_harvest'))
        self.ui.farm_friend_harvest_high.set(True)
        self.assertTrue(self.ui.save_farm_preference('friend_harvest_high'))
        self.assertFalse(self.ui.farm_friend_harvest.get())
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertTrue(restored.farm_friend_harvest_high.get())
        self.assertFalse(restored.farm_friend_harvest.get())
        window.destroy()
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        self.ui.farm_schedule.set(True)
        with patch.object(self.ui,'launch_garden') as launch, patch('app.messagebox.showerror') as err:
            self.ui.start_farm()
            launch.assert_not_called()
        self.assertIn('定时模式会关闭程序', err.call_args.args[1])
        self.ui.farm_schedule.set(False)
        with patch.object(self.ui,'launch_garden') as launch, patch('app.messagebox.showinfo') as info:
            self.ui.start_farm()
            launch.assert_not_called()
        self.assertEqual(info.call_args.args[0],'名单为空')
        app.HighFriendList(self.folder).upsert('0123456789')
        with patch.object(self.ui,'launch_garden') as launch, patch('app.messagebox.showinfo') as info:
            self.ui.start_farm()
            launch.assert_not_called()
        self.assertEqual(info.call_args.args[0],'请选择作物')
        self.ui.farm_friend_crop.set('芋泥毛绒绒')
        with patch.object(self.ui,'launch_garden') as launch, patch.object(self.ui,'check_friend_crop_sample',return_value=True):
            self.ui.start_farm()
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0].runtime_settings()['friend_mode'],'high')
        self.ui.farm_friend_harvest.set(True)
        self.assertTrue(self.ui.save_farm_preference('friend_harvest'))
        self.assertFalse(self.ui.farm_friend_harvest_high.get())

    def test_friend_crop_is_saved_and_restored_independently(self):
        self.assertEqual(self.ui.farm_friend_crop.get(), '全部作物')
        self.ui.farm_friend_crop.set('红色时光珀')
        self.assertTrue(self.ui.save_farm_preference('friend_crop'))
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertEqual(restored.farm_friend_crop.get(), '红色时光珀')
            self.assertEqual(restored.farm_crop.get(), self.ui.farm_crop.get())
        finally:
            window.destroy()

    def test_fast_friend_mode_defaults_off_and_restores_with_two_comparison_tabs(self):
        self.assertFalse(self.ui.farm_friend_fast_mode.get())
        self.ui.farm_friend_fast_mode.set(True)
        self.assertTrue(self.ui.save_farm_preference('friend_fast_mode'))
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertTrue(restored.farm_friend_fast_mode.get())
            restored.show_friend_region_comparison()
            comparison = next(widget for widget in window.winfo_children() if isinstance(widget, tk.Toplevel))
            tabs = next(widget for widget in comparison.winfo_children() if isinstance(widget, app.ttk.Notebook))
            self.assertEqual([tabs.tab(tab, 'text') for tab in tabs.tabs()], ['普通模式', '快速模式'])
            for tab in tabs.tabs():
                self.assertTrue(tabs.nametowidget(tab).winfo_children()[0].cget('image'))
        finally:
            window.destroy()

    def test_friend_region_picker_prevents_clipping_and_can_restore_default(self):
        from friend_harvest import FAST_SCISSORS_REGION, FriendHarvester
        from page_positions import PagePositions
        from types import SimpleNamespace

        helper = FriendHarvester(SimpleNamespace(vision=SimpleNamespace(assets=app.ROOT / 'assets/farm')))
        image = app.Image.new('RGB', (1080, 2400))
        positions = PagePositions(self.folder, 'phone', image.size, 'friend_fast_region')
        positions.save(region=(80, 650, 610, 996))
        self.ui.show_friend_region_picker(image, helper, helper.image_frame(image), (560, 1088), positions,
                                         positions.box('region'), FAST_SCISSORS_REGION, [(36, 745)])
        picker = next(window for window in self.root.winfo_children()
                      if isinstance(window, tk.Toplevel) and window.title() == '框选好友花园识别范围')
        buttons = {item.cget('text'): item for parent in picker.winfo_children()
                   for item in parent.winfo_children() if isinstance(item, app.ttk.Button)}
        self.assertTrue(buttons['保存范围'].instate(['disabled']))
        buttons['恢复默认'].invoke()
        self.assertTrue(buttons['保存范围'].instate(['!disabled']))
        buttons['保存范围'].invoke()
        self.assertIsNone(positions.box('region'))

    def test_close_star_and_friend_options_are_compatible_and_restored(self):
        self.ui.farm_close_star.set(True)
        self.ui.farm_friend_harvest.set(True)
        self.assertTrue(self.ui.farm_close_star.get())
        self.assertNotIn('disabled', self.ui.close_star_check.state())
        self.ui.farm_crop.set('黄色向日葵'); self.ui.farm_minutes.set('1')
        with patch.object(self.ui, 'launch'):
            self.ui.start_farm()
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertTrue(restored.farm_close_star.get())
        self.assertTrue(restored.farm_friend_harvest.get())
        window.destroy()

    def test_friend_refresh_interval_persists_in_either_unit(self):
        for unit, value, seconds in [('秒', '75', 75), ('分钟', '1.25', 75)]:
            self.ui.farm_friend_refresh_unit.set(unit)
            self.ui.farm_friend_refresh_value.set(value)
            self.assertTrue(self.ui.save_farm_preference('friend_refresh_interval_seconds'))
            saved = json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['friend_refresh_interval_seconds'], seconds)
            window = tk.Toplevel(self.root)
            restored = app.App(window)
            self.assertEqual(restored.farm_friend_refresh_unit.get(), unit)
            self.assertEqual(restored.farm_friend_refresh_value.get(), value)
            window.destroy()

    def test_overlay_option_requires_close_star_and_persists(self):
        self.assertIn('disabled', self.ui.overlay_check.state())
        self.ui.farm_close_star.set(True)
        self.assertNotIn('disabled', self.ui.overlay_check.state())
        self.ui.farm_overlay_when_closed.set(True)
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        with patch.object(self.ui, 'launch'):
            self.ui.start_farm()
        saved = json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))
        self.assertTrue(saved['overlay_when_star_closed'])
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertTrue(restored.farm_overlay_when_closed.get())
        self.assertNotIn('disabled', restored.overlay_check.state())
        window.destroy()
        self.ui.farm_close_star.set(False)
        self.assertIn('disabled', self.ui.overlay_check.state())

    def test_tcp_enter_checks_the_address_in_the_classic_combobox(self):
        address = '192.168.1.5:15555'
        self.ui.tcp_box.set(address)
        self.ui.tcp_box.focus_force()
        self.root.update()
        checked = []
        with patch.object(self.ui, 'check', side_effect=lambda: checked.append(self.ui.tcp_address.get())):
            self.ui.tcp_box.event_generate('<Return>')
            self.root.update()
        self.assertEqual(checked, [address])

    def test_tcp_success_history_is_deduplicated_and_reloaded(self):
        history = self.folder / 'tcp_history.json'
        address = '192.168.1.5:15555'
        for candidate in [address, '127.0.0.1:12345', address]:
            app.remember_tcp_address(history, candidate)
        self.assertEqual(app.load_tcp_history(history), [address, '127.0.0.1:12345'])
        self.assertEqual(app.remember_tcp_address(history, 'invalid'), app.load_tcp_history(history))
        for port in range(11000, 11014):
            app.remember_tcp_address(history, f'127.0.0.1:{port}')
        self.assertEqual(len(app.load_tcp_history(history)), 10)
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertEqual(tuple(restored.tcp_box['values']), tuple(app.load_tcp_history(history)))
        window.destroy()
        history.write_text('{broken json', encoding='utf-8')
        self.assertEqual(app.load_tcp_history(history), [])

    def test_usb_recovery_button_appears_for_zero_targets_and_recovers_in_ui(self):
        self.ui.hdc.set(app.sys.executable)
        self.ui.ocr.set(app.sys.executable)
        button = self.ui.hdc_recovery_button

        def finish_worker():
            deadline = time.monotonic() + 3
            while self.ui.running and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertFalse(self.ui.running)

        self.assertFalse(button.winfo_ismapped())
        with patch.object(app.Device, 'command', side_effect=['[Empty]', '[Empty]', '', 'usb-phone']) as command, \
             patch.object(app.Device, 'running_hdc_executable', return_value='studio-hdc.exe'), \
             patch.object(app.Device, 'screenshot', return_value=Image.new('RGB', (1080, 2504))), \
             patch.object(app.Device, 'device_fingerprint', return_value='a' * 64) as fingerprint, \
             patch.object(self.ui.garden_alerts, 'bind') as bind:
            self.ui.check()
            finish_worker()
            self.assertTrue(button.winfo_ismapped())
            self.assertIn('当前检测到 0 台', self.ui.status.get())
            button.invoke()
            finish_worker()
            self.assertFalse(button.winfo_ismapped())
            self.assertIn('1080×2504', self.ui.status.get())
            bind.assert_called_once_with(app.sys.executable, 'usb-phone', connection_restored=True)
            fingerprint.assert_called_once_with()
            self.assertEqual(self.ui._manual_profile_connection[1:], ('usb-phone', 'a' * 64, (1080, 2504)))
        self.assertEqual(command.call_args_list, [
            call('list', 'targets'), call('list', 'targets'),
            call('start', '-r', timeout=12, executable='studio-hdc.exe'), call('list', 'targets'),
        ])

    def test_usb_recovery_does_not_restart_for_existing_or_multiple_targets(self):
        device = app.Device('hdc.exe', 'ocr.exe')
        with patch.object(device, 'command', return_value='usb-phone') as command, \
             patch.object(device, 'screenshot', return_value=Image.new('RGB', (1080, 2504))):
            self.assertEqual(device.recover_usb(threading.Event(), Mock()), 'usb-phone')
        command.assert_called_once_with('list', 'targets')
        with patch.object(device, 'command', return_value='phone-one\nphone-two') as command:
            with self.assertRaisesRegex(RuntimeError, '当前检测到 2 台'):
                device.recover_usb(threading.Event(), Mock())
        command.assert_called_once_with('list', 'targets')

    def test_usb_recovery_exhausts_bounded_polls_after_one_restart(self):
        device = app.Device('hdc.exe', 'ocr.exe')
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = False
        with patch.object(device, 'command', return_value='[Empty]') as command, \
             patch.object(device, 'running_hdc_executable', return_value='hdc.exe'):
            with self.assertRaisesRegex(app.NoAuthorizedUsbPhone, 'HDC 已重启'):
                device.recover_usb(stop, Mock())
        self.assertEqual(command.call_args_list.count(
            call('start', '-r', timeout=12, executable='hdc.exe')), 1)
        self.assertEqual(stop.wait.call_count, 5)

    def test_wireless_hdc_server_failure_stops_when_bounded_probe_times_out(self):
        address = '192.168.1.5:15555'
        messages = []
        device = app.Device('hdc.exe', 'ocr.exe', address, log=messages.append)
        failure = subprocess.CompletedProcess([], 0, stdout='', stderr='Connect server failed\n')
        probe_timeout = subprocess.TimeoutExpired(['hdc.exe', 'checkserver'], 5)
        with patch('app.subprocess.run', side_effect=[failure, probe_timeout]) as run, patch.dict(
                'app.os.environ', {'OHOS_HDC_SERVER_PORT': '8711'}):
            with self.assertRaisesRegex(app.HdcServerUnavailable, '电脑端 HDC 服务无响应'):
                device.connect()
        self.assertEqual([entry.args[0] for entry in run.call_args_list], [
            ['hdc.exe', 'tconn', address], ['hdc.exe', 'checkserver'],
        ])
        self.assertEqual(run.call_args.kwargs['timeout'], 5)
        self.assertIn(f'TCP {address}｜程序：hdc.exe｜OHOS_HDC_SERVER_PORT：8711', messages[0])
        self.assertRegex(messages[1], r'tconn 请求失败（[0-9.]+ 秒）｜Connect server failed$')
        self.assertIn('checkserver 探测电脑端服务失败', messages[2])

    def test_wireless_hdc_retries_only_explicit_server_failure_for_the_same_address(self):
        address = '192.168.1.5:15555'
        device = app.Device('hdc.exe', 'ocr.exe', address)
        with patch.object(device, 'command', side_effect=[
            app.HdcServerUnavailable('Connect server failed'),
            'Client version:Ver: 3.2.0d, server version:Ver: 3.2.0d', 'Connect OK', address,
        ]) as command, patch.object(device, 'screenshot', return_value=Image.new('RGB', app.PHONE_SIZE)):
            self.assertEqual(device.connect(), address)
        self.assertEqual(command.call_args_list, [call('tconn', address), call('checkserver', timeout=5),
                                                 call('tconn', address, timeout=10), call('list', 'targets')])
        with patch.object(device, 'command', side_effect=RuntimeError('[Fail]Connect failed')) as command:
            with self.assertRaisesRegex(RuntimeError, '无线 HDC 连接失败'):
                device.connect()
            command.assert_called_once_with('tconn', address)

    def test_manual_tcp_recovery_restarts_selected_server_then_verifies_same_target(self):
        address = '192.168.1.5:15555'
        device = app.Device('hdc.exe', 'ocr.exe', address)
        with patch.object(device, 'command', side_effect=['', 'Connect OK', address]) as command, patch.object(
                device, 'screenshot', return_value=Image.new('RGB', app.PHONE_SIZE)):
            self.assertEqual(device.recover_tcp(threading.Event(), Mock()), address)
        self.assertEqual(command.call_args_list, [call('start', '-r', timeout=12), call('tconn', address),
                                                 call('list', 'targets')])

    def test_multiple_hdcs_log_transport_status_and_selected_target(self):
        selected = '192.168.22.10:38987'
        messages = []
        device = app.Device('hdc.exe', 'ocr.exe', selected, log=messages.append)
        details = f'{selected} TCP Connected localhost hdc\nusb-device USB Connected localhost hdc\nother:1234 TCP Offline localhost hdc'
        with patch.object(device, 'command', side_effect=['connected', f'{selected}\nusb-device', details]), patch.object(
                device, 'screenshot', return_value=Mock(size=(1316, 2832))):
            self.assertEqual(device.connect(), selected)
        self.assertIn(f'HDC 设备｜{selected}｜TCP｜Connected｜当前目标', messages)
        self.assertIn('HDC 设备｜usb-device｜USB｜Connected', messages)
        self.assertIn('HDC 设备｜other:1234｜TCP｜Offline', messages)

    def test_wireless_hdc_logs_exact_target_check_and_screenshot_failure(self):
        address = '192.168.1.5:15555'
        messages = []
        device = app.Device('hdc.exe', 'ocr.exe', address, log=messages.append)
        with patch.object(device, 'command', side_effect=['connect OK', 'usb-serial']), patch.object(
                device, 'screenshot') as screenshot:
            with self.assertRaisesRegex(RuntimeError, '未切换到其他设备'):
                device.connect()
            screenshot.assert_not_called()
        self.assertIn('tconn 请求完成', messages[1])
        self.assertIn('list targets 查询设备完成', messages[2])
        self.assertIn('发现 1 台设备，指定 TCP 目标不在列表中', messages[3])
        self.assertFalse(any('usb-serial' in message for message in messages))

        messages.clear()
        with patch.object(device, 'command', side_effect=['connect OK', address]), patch.object(
                device, 'screenshot', side_effect=OSError('读不到截图')):
            with self.assertRaisesRegex(OSError, '读不到截图'):
                device.connect()
        self.assertIn('指定 TCP 目标在列表中', messages[3])
        self.assertRegex(messages[4], r'获取验证截图失败（[0-9.]+ 秒）｜读不到截图$')

    def test_tcp_history_records_only_verified_connection(self):
        address = '192.168.1.5:15555'
        device = app.Device('hdc.exe', 'ocr.exe', address,
                            on_connected=lambda value: self.ui.events.put(('tcp_connected', value)))
        with patch.object(device, 'command', side_effect=['connected', address]), \
             patch.object(device, 'screenshot', return_value=Image.new('RGB', app.PHONE_SIZE)):
            self.assertEqual(device.connect(), address)
        self.ui.pump()
        self.assertEqual(tuple(self.ui.tcp_box['values']), (address,))
        self.assertEqual(app.load_tcp_history(self.folder / 'tcp_history.json'), [address])
        failed = app.Device('hdc.exe', 'ocr.exe', '192.168.1.99:15555',
                            on_connected=lambda value: self.ui.events.put(('tcp_connected', value)))
        with patch.object(failed, 'command', side_effect=['connected', address]):
            with self.assertRaisesRegex(RuntimeError, '未连接'):
                failed.connect()
        self.ui.pump()
        self.assertEqual(app.load_tcp_history(self.folder / 'tcp_history.json'), [address])

    def test_overlay_panel_describes_temporary_hiding(self):
        self.assertIn('临时透明隐藏', self.ui.overlay_check.cget('text'))
        self.assertIn('保留用户开关', self.ui.overlay_check.cget('text'))
        self.assertNotIn('mode', self.ui.monitor_fields)
        self.assertFalse(hasattr(self.ui, 'use_aa_monitor'))

    def test_placement_owner_blocks_farm_visibility_control(self):
        device = app.Device('hdc.exe', 'ocr.exe')
        device.device = 'phone'
        with app.WolControlLock(self.folder), patch.object(app, 'HdcClient') as hdc:
            with self.assertRaisesRegex(RuntimeError, '暂停种植悬浮窗联动'):
                device.set_overlay_visibility(False)
            hdc.assert_not_called()

    def test_monitor_panel_has_separate_user_counts_and_actual_placement(self):
        self.ui.events.put(('monitor', {'windows': '2/3', 'instances': '2 遮罩 / 1 把手',
                                        'placement': '等待竖屏恢复'}))
        self.ui.pump()
        self.assertEqual(self.ui.monitor_fields['windows'].get(), '2/3')
        self.assertEqual(self.ui.monitor_fields['placement'].get(), '等待竖屏恢复')
        self.assertEqual(self.ui.monitor_fields['instances'].get(), '2 遮罩 / 1 把手')

    def test_manual_friend_loop_does_not_require_crop(self):
        class FakeDevice:
            hdc = 'test-hdc.exe'
            address = ''

            def connect(self): return 'device'
        self.ui.farm_friend_interval_ms.set('120')
        with patch.object(self.ui, 'launch') as launch, \
             patch('app.GardenCoordinator') as coordinator:
            self.ui.start_friend_loop()
            launch.assert_called_once()
            launch.call_args.args[0](FakeDevice())
        coordinator.assert_called_once()
        control = coordinator.call_args.args[1]
        self.assertEqual(control.runtime_settings()['friend_interval_ms'], 120)
        friend_runner = coordinator.call_args.args[3]()
        self.assertEqual(friend_runner.friend_interval_ms, 120)
        self.assertEqual(json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))['friend_interval_ms'], 120)
        self.ui.farm_friend_interval_ms.set('80')
        self.assertTrue(self.ui.save_farm_preference('friend_interval_ms'))
        self.assertEqual(friend_runner.live_setting('friend_interval_ms', 120), 80)
        self.ui.farm_friend_interval_ms.set('49')
        self.assertFalse(self.ui.save_farm_preference('friend_interval_ms'))
        self.assertEqual(friend_runner.live_setting('friend_interval_ms', 120), 80)
        window = tk.Toplevel(self.root)
        restored = app.App(window)
        self.assertEqual(restored.farm_friend_interval_ms.get(), '80')
        window.destroy()

    def test_crop_and_friend_swipe_settings_persist_and_update_independently(self):
        self.assertEqual(self.ui.seedbar_scroll_speed.get(), '600')
        self.assertEqual(self.ui.friend_refresh_speed.get(), '500')
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        self.ui.farm_friend_harvest.set(True)
        self.ui.seedbar_scroll_speed.set('800')
        self.ui.friend_refresh_speed.set('750')
        with patch.object(self.ui, 'launch'):
            self.ui.start_farm()
        control = self.ui.garden_control
        self.assertTrue(control.friend_enabled.is_set())
        self.assertEqual(control.runtime_settings()['seedbar_scroll_speed'], 800)
        self.assertEqual(control.runtime_settings()['friend_refresh_speed'], 750)
        self.ui.seedbar_scroll_speed.set('1001')
        self.assertFalse(self.ui.save_farm_preference('seedbar_scroll_speed'))
        self.ui.friend_refresh_speed.set('900')
        self.assertTrue(self.ui.save_farm_preference('friend_refresh_speed'))
        self.assertEqual(control.runtime_settings()['seedbar_scroll_speed'], 800)
        self.assertEqual(control.runtime_settings()['friend_refresh_speed'], 900)
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertEqual(restored.seedbar_scroll_speed.get(), '800')
            self.assertEqual(restored.friend_refresh_speed.get(), '900')
            with patch.object(restored, 'launch'):
                restored.start_friend_loop()
            self.assertEqual(restored.garden_control.runtime_settings()['friend_refresh_speed'], 900)
        finally:
            window.destroy()

    def test_order_switch_and_interval_are_independent_and_persist(self):
        self.assertTrue(self.ui.orders_enabled.get())
        self.assertEqual(self.ui.order_interval_ms.get(), '600')
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        self.ui.order_interval_ms.set('300')
        self.ui.orders_enabled.set(False)
        with patch.object(self.ui, 'launch'):
            self.ui.start_farm()
        control = self.ui.garden_control
        self.assertFalse(control.orders_enabled())
        self.assertEqual(control.runtime_settings()['order_interval_ms'], 300)
        self.ui.orders_enabled.set(True)
        self.assertTrue(self.ui.save_farm_preference('orders_enabled'))
        self.assertTrue(control.orders_enabled())
        for value in ('50', '3000', '720'):
            self.ui.order_interval_ms.set(value)
            self.assertTrue(self.ui.save_farm_preference('order_interval_ms'))
        for value in ('49', '3001', '0.5', ''):
            self.ui.order_interval_ms.set(value)
            self.assertFalse(self.ui.save_farm_preference('order_interval_ms'))
        self.assertEqual(control.runtime_settings()['order_interval_ms'], 720)
        self.assertEqual(self.ui.order_interval_ms.get(), '720')
        self.ui.last_order_status = '订单总数 6 · 下次检查 13:00:00'
        self.assertEqual(control.runtime_settings()['click_interval_ms'], 600)
        self.assertEqual(control.runtime_settings()['friend_interval_ms'], 100)
        self.ui.orders_enabled.set(False)
        self.assertTrue(self.ui.save_farm_preference('orders_enabled'))
        self.assertEqual(self.ui.garden_order_status.get(), '自动订单已关闭 · 订单总数 6')
        window = tk.Toplevel(self.root)
        try:
            restored = app.App(window)
            self.assertFalse(restored.orders_enabled.get())
            self.assertEqual(restored.order_interval_ms.get(), '720')
        finally:
            window.destroy()

    def test_order_scroll_speed_persists_and_updates_the_running_coordinator(self):
        self.assertEqual(self.ui.order_scroll_speed.get(), '500')
        self.ui.farm_crop.set('黄色向日葵')
        self.ui.farm_minutes.set('1')
        self.ui.order_scroll_speed.set('650')
        with patch.object(self.ui, 'launch'):
            self.ui.start_farm()
        control = self.ui.garden_control
        self.assertEqual(control.runtime_settings()['order_scroll_speed'], 650)
        self.ui.order_scroll_speed.set('750')
        self.assertTrue(self.ui.save_farm_preference('order_scroll_speed'))
        self.assertEqual(control.runtime_settings()['order_scroll_speed'], 750)
        self.ui.order_scroll_speed.set('1001')
        self.assertFalse(self.ui.save_farm_preference('order_scroll_speed'))
        self.assertEqual(control.runtime_settings()['order_scroll_speed'], 750)
        window = tk.Toplevel(self.root)
        try:
            self.assertEqual(app.App(window).order_scroll_speed.get(), '750')
        finally:
            window.destroy()

    def test_farm_focus_out_updates_active_settings_without_restart(self):
        self.ui.farm_crop.set('黄色向日葵'); self.ui.farm_minutes.set('1')
        with patch.object(self.ui, 'launch') as launch:
            self.ui.start_farm()
            control = self.ui.garden_control
            generation = control.farm_generation
            self.ui.farm_interval_ms.set('250')
            def walk(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from walk(child)
            entry = next(w for w in walk(self.root) if isinstance(w, ttk.Entry)
                         and str(w.cget('textvariable')) == str(self.ui.farm_interval_ms))
            entry.event_generate('<FocusOut>')
            self.root.update()
            self.assertEqual(control.runtime_settings()['click_interval_ms'], 250)
            self.assertEqual(control.farm_generation, generation)
            self.assertTrue(control.farm_enabled.is_set())
            self.assertEqual(json.loads((self.folder / 'farm_settings.json').read_text(encoding='utf-8'))['click_interval_ms'], 250)
            self.ui.farm_minutes.set('2')
            self.assertTrue(self.ui.save_farm_preference('minutes'))
            self.assertEqual(control.farm_config['minutes'], 2)
            self.assertEqual(control.farm_generation, generation)
            launch.assert_called_once()

    def test_classic_comment_and_add_buttons_follow_only_their_own_worker(self):
        self.ui.hdc.set(__file__)
        self.ui.ocr.set(__file__)
        comments = self.ui.task_buttons['comments']
        add = self.ui.task_buttons['add']
        with patch('app.threading.Thread') as thread, patch('app.messagebox.showinfo') as busy:
            comments.invoke()
            self.assertEqual(comments.cget('text'), '暂停评论采集')
            self.assertEqual(add.cget('text'), '开始添加')
            add.invoke()
            busy.assert_called_once()
            self.assertFalse(self.ui.stop.is_set())
            comments.invoke()
            self.assertTrue(comments.instate(['disabled']))
            self.assertTrue(self.ui.stop.is_set())
            self.ui.events.put(('done', None))
            self.ui.pump()
            self.assertEqual(comments.cget('text'), '采集评论')
            self.assertFalse(comments.instate(['disabled']))
            add.invoke()
            self.assertEqual(add.cget('text'), '暂停添加')
            self.assertFalse(self.ui.stop.is_set())
            self.assertEqual(thread.call_count, 2)
            with patch.object(app.Device, 'connect', side_effect=RuntimeError('测试任务异常')):
                thread.call_args.kwargs['target']()
            self.ui.pump()
            self.assertEqual(add.cget('text'), '开始添加')
        self.ui.ids.delete('1.0', 'end')
        with patch('app.messagebox.showerror') as invalid:
            add.invoke()
            invalid.assert_called_once()
        self.assertEqual(add.cget('text'), '开始添加')

    def test_monitor_toggle_waits_for_the_listener_to_finish_stopping(self):
        monitor = self.ui.monitor
        button = self.ui.task_buttons['monitor']
        worker = Mock()
        worker.is_alive.return_value = True

        def start():
            monitor.stop_event.clear()
            monitor._thread = worker
            return True

        with patch.object(self.ui, 'change_monitor_settings', return_value=True), patch.object(monitor, 'start', side_effect=start):
            button.invoke()
            self.assertEqual(button.cget('text'), '停止监听')
            button.invoke()
            self.assertEqual(button.cget('text'), '正在停止监听…')
            self.assertTrue(button.instate(['disabled']))
            worker.is_alive.return_value = False
            self.ui.pump()
            self.assertEqual(button.cget('text'), '开始监听')
            self.assertFalse(button.instate(['disabled']))

    def test_away_toggle_uses_saved_job_and_keeps_schedule_cancel_separate(self):
        button = self.ui.task_buttons['away']
        scheduled = {'kind': 'planting', 'status': 'armed', 'next_run_at': 2031}
        reminder = {'kind': app.HARVEST_REMINDER, 'status': 'armed', 'next_run_at': 2031, 'repeat_seconds': 1800}
        with patch('app.read_job', return_value=scheduled) as read_job, \
                patch('app.arm_harvest_reminder', side_effect=lambda *args: set_job(reminder)) as arm, \
                patch('app.cancel_job', side_effect=lambda *args: set_job({})) as cancel:
            def set_job(job):
                read_job.return_value = job
                return job

            button.invoke()
            arm.assert_called_once()
            self.assertEqual(button.cget('text'), '结束外出模式')
            self.assertFalse(self.ui.cancel_schedule_button.winfo_manager())
            self.ui.cancel_farm_schedule()
            cancel.assert_not_called()
            button.invoke()
            cancel.assert_called_once()
            self.assertEqual(button.cget('text'), '开启外出收获提醒')
            self.assertEqual(self.ui.cancel_schedule_button.winfo_manager(), 'pack')

    def test_farm_and_friends_can_be_enabled_and_paused_independently(self):
        self.ui.farm_crop.set('黄色向日葵'); self.ui.farm_minutes.set('1')
        with patch.object(self.ui, 'launch') as launch:
            self.ui.start_friend_loop()
            launch.assert_called_once()
            self.ui.running = True
            self.ui.start_farm()
        control = self.ui.garden_control
        self.assertTrue(control.farm_enabled.is_set())
        self.assertTrue(control.friend_enabled.is_set())
        self.ui.pause()
        self.assertFalse(self.ui.stop.is_set())
        self.assertTrue(control.farm_enabled.is_set())
        self.assertTrue(control.friend_enabled.is_set())
        self.ui.pause_friends()
        self.assertTrue(control.farm_enabled.is_set())
        self.assertFalse(control.friend_enabled.is_set())
        control.acknowledge_pauses()  # The mocked worker never acknowledges the pause.
        self.ui.start_friend_loop()
        self.ui.pause_farm()
        self.assertFalse(control.farm_enabled.is_set())
        self.assertTrue(control.friend_enabled.is_set())

    def test_friend_collection_cannot_conflict_with_armed_windows_task(self):
        job = {'task_name': 'StarGarden_' + 'a' * 24, 'status': 'armed'}
        (self.folder / 'scheduled_job.json').write_text(json.dumps(job), encoding='utf-8')
        with patch.object(self.ui, 'launch') as launch, patch('app.messagebox.showinfo') as info:
            self.ui.start_friend_loop()
        launch.assert_not_called()
        info.assert_called_once()

    def test_scheduled_farm_and_comment_pause_controls_are_separate(self):
        self.ui.running = True
        self.ui.scheduled_farm_running = True
        self.ui.pause()
        self.assertFalse(self.ui.stop.is_set())
        self.ui.pause_farm()
        self.assertTrue(self.ui.stop.is_set())
        self.ui.stop.clear()
        self.ui.scheduled_farm_running = False
        self.ui.pause_farm()
        self.assertFalse(self.ui.stop.is_set())

    def test_timestamped_log_is_visible_and_saved(self):
        self.ui.log('测试恢复流程')
        self.ui.pump()
        visible = self.ui.logbox.get('1.0', 'end')
        self.assertRegex(visible, r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}  测试恢复流程')
        contents = (self.folder / 'logs' / 'assistant.log').read_text(encoding='utf-8')
        self.assertIn('测试恢复流程', contents)

    def test_scheduled_harvest_logs_show_once_without_rewriting_audit(self):
        job = {'task_name': 'StarGarden_' + 'a' * 24, 'kind': 'harvest_reminder',
               'status': 'armed', 'event_id': 'harvest-1', 'next_run_at': 2031, 'repeat_seconds': 1800,
               'last_cycle': 0, 'last_cycle_status': 'sent',
               'reminder_logs': [[1, 2031, '正在发送外出收获提醒。'], [2, 2031.25, '华为已受理外出收获提醒。']]}
        (self.folder / 'scheduled_job.json').write_text(json.dumps(job), encoding='utf-8')
        self.ui.update_schedule_status()
        self.ui.update_schedule_status()
        self.ui.pump()
        visible = self.ui.logbox.get('1.0', 'end')
        self.assertEqual(visible.count('正在发送外出收获提醒。'), 1)
        self.assertEqual(visible.count('华为已受理外出收获提醒。'), 1)
        path = self.folder / 'logs' / 'assistant.log'
        if path.exists():
            self.assertNotIn('华为已受理外出收获提醒。', path.read_text(encoding='utf-8'))

    def test_harvest_test_button_uses_the_active_reminder_period(self):
        active = {'task_name': 'StarGarden_' + 'a' * 24, 'kind': 'harvest_reminder',
                  'status': 'armed', 'next_run_at': 2031, 'repeat_seconds': 1800}
        path = self.folder / 'scheduled_job.json'
        path.write_text(json.dumps(active), encoding='utf-8')
        self.ui.farm_minutes.set('60')
        with patch('app.arm_harvest_reminder', return_value={'next_run_at': 2043}) as arm:
            self.ui.harvest_test_button.invoke()
        arm.assert_called_once_with(self.folder, app.ROOT, '', 30, self.ui.log, test=True)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), active)

    def test_foreground_extraction_uses_focused_root(self):
        import json
        device = app.Device('hdc', 'ocr')
        tree = {'children': [{'attributes': {'type': 'root', 'focused': 'true', 'visible': 'true',
                                            'bundleName': app.STAR_BUNDLE}, 'children': []},
                             {'attributes': {'type': 'root', 'focused': 'false',
                                             'bundleName': 'unrelated'}, 'children': []}]}
        with patch.object(device, 'command', side_effect=['DumpLayout saved to:/data/local/tmp/layout.json', json.dumps(tree)]):
            self.assertEqual(device.foreground_bundles(), {app.STAR_BUNDLE})

    def test_hdc_command_accepts_missing_captured_streams(self):
        device = app.Device('hdc.exe', 'ocr.exe')
        with patch('app.subprocess.run', return_value=subprocess.CompletedProcess(
                ['hdc.exe'], 0, stdout='DumpLayout saved to:/data/local/tmp/layout.json', stderr=None)):
            self.assertIn('DumpLayout saved to:', device.command('shell', 'uitest', 'dumpLayout'))
        with patch('app.subprocess.run', return_value=subprocess.CompletedProcess(
                ['hdc.exe'], 1, stdout=None, stderr='device not connected')):
            with self.assertRaisesRegex(RuntimeError, 'device not connected'):
                device.command('shell', 'uitest', 'dumpLayout')
        with patch('app.subprocess.run', return_value=subprocess.CompletedProcess(
                ['hdc.exe'], 0, stdout=None, stderr=None)):
            with self.assertRaisesRegex(RuntimeError, '无法获取前台窗口信息'):
                device.window_layout()

    def test_window_layout_rejects_non_object_json(self):
        device = app.Device('hdc.exe', 'ocr.exe')
        with patch.object(device, 'command', side_effect=['DumpLayout saved to:/data/local/tmp/layout.json', 'null']):
            with self.assertRaisesRegex(RuntimeError, '信息格式不正确'):
                device.foreground_bundles()

    def test_focused_desktop_is_recognized_without_accepting_unknown_sceneboard(self):
        import json
        device = app.Device('hdc', 'ocr')
        desktop = {'attributes': {'type': 'WindowScene', 'bundleName': 'com.ohos.sceneboard',
                                  'focused': 'true', 'visible': 'true'},
                   'children': [{'attributes': {'id': 'SCBDesktop_Flex_Desktop'}, 'children': []}]}
        with patch.object(device, 'window_layout', return_value={'children': [desktop]}):
            self.assertEqual(device.foreground_bundles(), {'com.ohos.sceneboard.desktop'})
        desktop['children'] = []
        with patch.object(device, 'window_layout', return_value={'children': [desktop]}):
            with self.assertRaisesRegex(RuntimeError, '未能确认前台'):
                device.foreground_bundles()

    def test_foreground_recognizes_only_a_focused_visible_sceneboard_lock(self):
        device = app.Device('hdc', 'ocr')
        for focused, visible, lock_visible in (('true', 'true', 'true'), ('false', 'true', 'true'),
                                               ('true', 'false', 'true'), ('true', 'true', 'false')):
            with self.subTest(focused=focused, visible=visible, lock_visible=lock_visible):
                lock = {'attributes': {'type': 'WindowScene', 'bundleName': 'com.ohos.sceneboard',
                                       'focused': focused, 'visible': visible},
                        'children': [{'attributes': {'id': 'ScreenLockRootComponent', 'visible': lock_visible}}]}
                with patch.object(device, 'window_layout', return_value={'children': [lock]}):
                    if focused == visible == lock_visible == 'true':
                        with self.assertRaises(app.FarmDeviceLocked):
                            device.foreground_bundles()
                    else:
                        with self.assertRaisesRegex(RuntimeError, '未能确认前台'):
                            device.foreground_bundles()

    def test_desktop_card_uses_exact_bundle_and_visible_valid_bounds(self):
        device = app.Device('hdc', 'ocr')
        desktop = {'attributes': {'type': 'WindowScene', 'bundleName': 'com.ohos.sceneboard',
                                  'focused': 'true', 'visible': 'true'},
                   'children': [{'attributes': {'id': 'SCBDesktop_Flex_Desktop'}, 'children': []},
                                {'attributes': {'id': 'FormStackView_' + app.STAR_BUNDLE + '_123',
                                                'bounds': '[71,1463][591,1983]', 'visible': 'true'}, 'children': []}]}
        with patch.object(device, 'window_layout', return_value={'children': [desktop]}):
            self.assertEqual(device.desktop_star_card(), (331, 1723))
        desktop['attributes']['focused'] = 'false'
        with patch.object(device, 'window_layout', return_value={'children': [desktop]}):
            with self.assertRaisesRegex(RuntimeError, '不是可确认的手机桌面'):
                device.desktop_star_card()

    def test_first_scheduled_countdown_arms_next_cycle_and_closes(self):
        device = Mock(hdc='hdc', ocr='ocr', address='127.0.0.1:15555', device='127.0.0.1:15555')
        device.connect.return_value = device.device
        self.ui.farm_crop.set('彩色向日葵'); self.ui.farm_minutes.set('3')
        self.ui.farm_interval_ms.set('600'); self.ui.farm_auto_open.set(True); self.ui.farm_schedule.set(True)
        self.ui.farm_device_batch.set(True)
        self.ui.farm_grid_model_beta.set(True)
        self.ui.farm_close_star.set(True)
        self.assertTrue(self.ui.save_farm_preference('grid_model_beta'))
        with patch.object(self.ui, 'launch') as launch, patch('app.FarmRunner') as make_runner, \
             patch('app.arm_job') as arm:
            runner = make_runner.return_value
            runner.run_cycle.return_value = (0, 0)
            runner.retry_soon = False
            runner.observed_maturity_at = app.time.time() + 150
            runner.confirmed_countdown_frame = object()
            runner.stop = self.ui.stop
            runner.device = device
            arm.side_effect = lambda data, root, job, due: dict(job, task_name='StarGarden_'+'a'*24, next_run_at=due)
            self.ui.start_farm()
            launch.call_args.args[0](device)
            self.assertEqual(arm.call_args.args[2]['expected_device'], device.device)
            self.assertTrue(arm.call_args.args[2]['device_batch'])
            self.assertTrue(arm.call_args.args[2]['grid_model_beta'])
            self.assertTrue(make_runner.call_args.kwargs['grid_model_beta'])
        device.command.assert_called_once_with('shell', 'aa', 'force-stop', app.STAR_BUNDLE)
        self.assertTrue(any(item[0] == 'scheduled_close' for item in list(self.ui.events.queue)))

    def test_scheduled_legacy_fast_setting_does_not_enable_batch(self):
        job = {'crop': '黄色向日葵', 'name': '黄色向日葵', 'minutes': 1, 'interval_ms': 600,
               'hdc': 'hdc', 'ocr': 'ocr', 'address': '', 'expected_device': 'test', 'fast_click': True}
        with patch('app.Device') as device, patch('app.FarmRunner') as runner, \
             patch('app.execute_scheduled') as execute:
            device.return_value.connect.return_value = 'test'
            execute.side_effect = lambda data, root, make_runner, log, awake_context, **kwargs: bool(make_runner(job))
            self.assertTrue(app.scheduled_main())
            self.assertFalse(runner.call_args.kwargs['device_batch'])
            self.assertNotIn('fast_click', runner.call_args.kwargs)

    def test_scheduled_tcp_success_is_saved_without_undefined_callback(self):
        job = {'crop': '黄色向日葵', 'name': '黄色向日葵', 'minutes': 1, 'interval_ms': 600,
               'hdc': 'hdc', 'ocr': 'ocr', 'address': '192.168.1.5:15555',
               'expected_device': '192.168.1.5:15555'}
        def simulate(data, root, make_runner, log, awake_context, **kwargs):
            runner = make_runner(job)
            self.assertTrue(runner)
            return True
        with patch('app.Device') as device, patch('app.FarmRunner'), \
             patch('app.execute_scheduled', side_effect=simulate):
            device.return_value.connect.side_effect = lambda: (
                device.call_args.kwargs['on_connected'](job['address']) or job['address'])
            self.assertTrue(app.scheduled_main())
        self.assertEqual(app.load_tcp_history(self.folder / 'tcp_history.json'), [job['address']])

    def test_scheduled_preset_uses_its_own_template(self):
        job = {'crop': '粉色筑梦花', 'name': '粉色筑梦花', 'minutes': 30, 'interval_ms': 600,
               'hdc': 'hdc', 'ocr': 'ocr', 'address': '', 'expected_device': 'test', 'device_batch': True}
        with patch('app.Device') as device, patch('app.FarmRunner') as runner, \
             patch('app.execute_scheduled') as execute:
            device.return_value.connect.return_value = 'test'
            execute.side_effect = lambda data, root, make_runner, log, awake_context, **kwargs: bool(make_runner(job))
            self.assertTrue(app.scheduled_main())
            self.assertEqual(runner.call_args.args[5].name, 'pink_zhumeng.png')
            self.assertEqual(runner.call_args.args[4], 30)
            self.assertEqual(runner.call_args.kwargs['seedbar_scroll_speed'], 600)
            job['seedbar_scroll_speed'] = 900
            self.assertTrue(app.scheduled_main())
            self.assertEqual(runner.call_args.kwargs['seedbar_scroll_speed'], 900)
            job.update(crop='金色蝴蝶花（暂名）', name='金色蝴蝶花（暂名）', minutes=175)
            self.assertTrue(app.scheduled_main())
            self.assertEqual(runner.call_args.args[3:5], ('黄色时光珀', 175))
            self.assertEqual(runner.call_args.args[5].name, 'gold_butterfly.png')

    def test_scheduled_missing_template_stops_before_connection(self):
        job = {'crop': '紫色听海铃', 'name': '紫色听海铃', 'minutes': 60, 'interval_ms': 600,
               'hdc': 'hdc', 'ocr': 'ocr', 'address': '', 'expected_device': 'test'}
        missing_template = self.folder / 'missing.png'
        with patch('app.template_path', return_value=missing_template), \
             patch('app.Device') as device, patch('app.execute_scheduled') as execute:
            def run(data, root, make_runner, log, awake_context, **kwargs):
                with self.assertRaisesRegex(app.ScheduleError, '图标不存在'):
                    make_runner(job)
                return False
            execute.side_effect = run
            self.assertFalse(app.scheduled_main())
            device.assert_not_called()

    def test_details_support_source_search_and_missing_images(self):
        sources = self.folder / 'sources'
        sources.mkdir()
        Image.new('RGB', (1260, 2844), 'white').save(sources / '1111111111.jpg')
        Image.new('RGB', (1260, 2844), 'blue').save(self.folder / 'before_1111111111.jpg')
        self.ui.error_list.selection_set('1111111111')
        self.ui.show_detail(self.ui.error_list)
        detail = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
        self.assertIn('1111111111', detail.title())
        detail.update()
        detail.destroy()
        self.ui.error_list.selection_set('2222222222')
        self.ui.show_detail(self.ui.error_list)
        detail = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
        detail.update()
        detail.destroy()

    def test_collection_preserves_sources_for_new_and_historical_ids(self):
        folder = self.folder
        app.write_result(folder / 'results.csv', '5555555555', '已发出申请')
        class Device:
            def __init__(self, *args, **kwargs): pass
            def connect(self): pass
            def screenshot(self, label):
                image = Image.new('RGB', (1260, 2844), 'white')
                image.save(folder / (label + '.jpg'))
                return image
            def recognize(self, image, *args):
                if image.size != (1260, 2500):
                    raise AssertionError('account OCR must be confined to the verified list')
                return '5555555555 6666666666'
            def douyin_list(self, image, *, previous):
                return app.DouyinList('sheet', (0, 200, 1260, 2700))
            def swipe(self, box): pass
        with patch('app.Device', Device), patch('app.time.sleep'):
            self.ui.collect()
            deadline = time.monotonic() + 5
            while self.ui.running and time.monotonic() < deadline:
                self.root.update()
            self.assertFalse(self.ui.running)
        self.assertTrue((folder / 'sources' / '5555555555.jpg').exists())
        self.assertTrue((folder / 'sources' / '6666666666.jpg').exists())
        self.assertIn('6666666666', self.ui.ids.get('1.0', 'end'))
        self.assertNotIn('5555555555', self.ui.ids.get('1.0', 'end'))

if __name__ == '__main__':
    unittest.main()
