from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from high_friend_list import HighFriendList


class HighListTest(unittest.TestCase):
    def test_add_dedup_blank_name_and_delete(self):
        with TemporaryDirectory() as directory:
            a, b = HighFriendList(directory), HighFriendList(directory)
            self.assertEqual(a.entries(), [])
            self.assertTrue(a.upsert('0000000001', '花友'))
            self.assertFalse(b.upsert('0000000001', ''))
            self.assertEqual(b.entries(), [('0000000001', '花友')])
            self.assertTrue(a.upsert('0000000001', '', preserve_name=False))
            self.assertEqual(b.entries(), [('0000000001', '')])
            self.assertTrue(b.remove('0000000001'))
            self.assertFalse(b.remove('0000000001'))
            for account in ('123', '12345678901', '１２３４５６７８９０'):
                with self.assertRaises(ValueError):
                    a.upsert(account)
            self.assertEqual(a.entries(), [])

    def test_concurrent_instances_and_invalid_json(self):
        with TemporaryDirectory() as directory:
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda n: HighFriendList(directory).upsert(f'{n:010d}'), range(20)))
            store = HighFriendList(directory)
            self.assertEqual(len(store.entries()), 20)
            store.path.write_text('broken', encoding='utf-8')
            with self.assertRaises(ValueError):
                store.upsert('1234567890')
            self.assertEqual(store.path.read_text(encoding='utf-8'), 'broken')

    def test_store_only_cropped_sample(self):
        with TemporaryDirectory() as directory:
            store = HighFriendList(directory)
            crop = Image.new('RGB', (32, 32), 'blue')
            self.assertTrue(store.add_planet_sample(crop))
            self.assertFalse(store.add_planet_sample(crop))
            self.assertEqual([im.size for im in store.planet_samples()], [(32, 32)])
            with self.assertRaises(ValueError):
                store.add_planet_sample(Image.new('RGB', (630, 1422)))

    def test_ocr_inputs_never_use_an_image_path(self):
        from app import Device
        context = SimpleNamespace(ocr='tesseract.exe', manual_window=None)
        with patch('app.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=b'text')) as run:
            self.assertEqual(Device.recognize_private(context, Image.new('L', (20, 20)), tsv=True), 'text')
            self.assertEqual(run.call_args.args[0][1:3], ['stdin', 'stdout'])
            self.assertTrue(run.call_args.kwargs['input'].startswith(b'\x89PNG'))

    def test_high_mode_with_record_on_does_not_require_planet_sample(self):
        import app
        with TemporaryDirectory() as directory, patch.object(app, 'DATA', directory):
            HighFriendList(directory).upsert('0000000001')
            ui = Mock()
            ui.task_button_state.return_value = 'idle'
            ui.running = True
            ui.farm_friend_crop.get.return_value = '指定作物'
            ui.farm_friend_high_record.get.return_value = True
            ui.friend_refresh_settings.return_value = {'friend_refresh_interval_seconds': 60}
            with patch.object(app, 'read_job', return_value=None), patch.object(app.messagebox, 'showinfo') as info:
                app.App.start_friend_loop(ui, mode='high')
                info.assert_not_called()
            self.assertEqual(ui.garden_control.start_friends.call_args.kwargs['mode'], 'high')
            ui.launch_garden.assert_not_called()

    def test_normal_start_without_opt_in_does_not_read_private_list_or_samples(self):
        import app
        ui = Mock()
        ui.running = True
        ui.task_button_state.return_value = 'idle'
        ui.farm_friend_high_record.get.return_value = False
        ui.friend_refresh_settings.return_value = {'friend_refresh_interval_seconds': 60}
        with patch.object(app, 'read_job', return_value=None), patch.object(app, 'HighFriendList') as cls:
            app.App.start_friend_loop(ui)
            cls.return_value.entries.assert_not_called()
            cls.return_value.planet_samples.assert_not_called()
        self.assertFalse(ui.garden_control.start_friends.call_args.kwargs['record_high'])
        self.assertEqual(ui.garden_control.start_friends.call_args.kwargs['mode'], 'normal')

    def test_missing_optional_planet_does_not_block_ordinary_visits(self):
        import app
        ui = Mock()
        ui.running = True
        ui.task_button_state.return_value = 'idle'
        ui.farm_friend_high_record.get.return_value = True
        ui.friend_refresh_settings.return_value = {'friend_refresh_interval_seconds': 60}
        with patch.object(app, 'read_job', return_value=None), patch.object(app, 'HighFriendList') as cls:
            cls.return_value.planet_samples.side_effect = OSError('corrupt sample')
            app.App.start_friend_loop(ui)
            cls.return_value.planet_samples.assert_not_called()
        self.assertTrue(ui.garden_control.start_friends.call_args.kwargs['record_high'])
