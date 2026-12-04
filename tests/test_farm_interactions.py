"""Use click responses, independent of crop colour, for same-batch decisions."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from PIL import Image, ImageDraw
import farm
from garden_control import GardenControl, GardenCoordinator

ASSETS = Path(__file__).resolve().parents[1] / 'assets' / 'farm'


class Vision:
    def __init__(self, count):
        self.grid = [(i//4, i%4) for i in range(count)]
        self.plots = Mock(side_effect=AssertionError('crop appearance must not be used'))
        self.visibly_inconsistent_plants = self.plots
        self.go_space = object()

    def bgr(self, image): return image
    def match(self, frame, template): return (0, (0, 0))
    def plot_points(self, image): return [(300+i*5, 1050) for i in range(len(self.grid))]
    def seedbar_visible(self, image): return image == 'seedbar'
    def seed_position(self, image, template): return (180, 1685) if image == 'seedbar' else None
    def basket_position(self, image): return (430, 1730) if image in ('mature', 'both') else None
    def countdown_popup_score(self, image): return .99 if image in ('growing', 'both') else 0


class Device:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.clicks = []
    def screenshot(self, label): return next(self.frames)
    def click(self, x, y): self.clicks.append((x, y))


class FarmInteractionTests(unittest.TestCase):
    def make_runner(self, folder, frames, count=20):
        device = Device(frames)
        runner = farm.FarmRunner(device, ASSETS, folder, '粉色筑梦花', 30,
                                 ASSETS / 'pink_zhumeng.png', threading.Event(), lambda _: None)
        runner.vision = Vision(count)
        runner.prepare_garden = lambda: 'home'
        runner.detect_daily_grid = lambda image: image
        runner.close_overlay = Mock(return_value='home')
        runner.plots = Mock(side_effect=AssertionError('appearance classifier used'))
        runner.popup_text = lambda image: '黄色时光珀 成长期 00:38:52' if image in ('growing', 'both') else ''
        runner.popup_countdown_text = lambda image: ''
        runner.wait = lambda seconds: None
        return runner, device

    def test_crop_search_uses_live_swipe_speed_and_reconfirms_the_seed_bar(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, [])
            device.screen_size = (1316, 2832)
            device.command = Mock()
            runner.vision = Mock(spec=farm.FarmVision)
            runner.vision.seedbar_visible.return_value = True
            runner.vision.seedbar_offset.side_effect = [(20, -40), (-10, 20)]
            runner.vision.seed_position.side_effect = [None, None, (400, 1700)]
            runner.transition_screenshot = Mock(side_effect=['scrolled', 'found'])
            runner.settings_provider = Mock(side_effect=[{}, {'seedbar_scroll_speed': 900}])
            self.assertEqual(runner.crop_position('initial'), ((400, 1700), 'found'))
            first = (*runner.phone_point((570, 1670)), *runner.phone_point((370, 1670)))
            second = (*runner.phone_point((540, 1730)), *runner.phone_point((340, 1730)))
            self.assertEqual(device.command.call_args_list, [
                call('shell', 'uitest', 'uiInput', 'swipe', *map(str, first), '600'),
                call('shell', 'uitest', 'uiInput', 'swipe', *map(str, second), '900'),
            ])
            self.assertEqual(runner.transition_screenshot.call_args_list, [call(focus=farm.SEEDBAR_AREA)] * 2)

    def test_slow_mode_waits_for_stable_frame_and_default_reads_once(self):
        opening = Image.new('RGB', (216, 480), 'gray')
        settled = Image.new('RGB', (216, 480), 'black')
        ImageDraw.Draw(settled).rectangle((72, 175, 145, 270), fill='white')
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, [])
            runner.wait = Mock()
            runner.screenshot = Mock(side_effect=[opening, settled, settled])
            self.assertIs(runner.transition_screenshot(), opening)
            runner.wait.assert_not_called()
            runner.screenshot.side_effect = [opening, settled, settled]
            runner.settings_provider = lambda: {'slow_mode': True}
            self.assertIs(runner.transition_screenshot(), settled)
            self.assertEqual(runner.screenshot.call_count, 4)
            self.assertEqual(runner.wait.call_args_list, [call(1.), call(.5), call(.5)])
            runner.screenshot.side_effect = [opening, settled, opening, settled, opening]
            with self.assertRaisesRegex(farm.FarmNeedsReview, '明显变化'):
                runner.transition_screenshot()

    def test_slow_plot_response_ignores_animation_above_the_action_area(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, [])
            runner.slow_mode = True
            before = Image.new('RGB', (216, 480), 'gray')
            after = before.copy()
            ImageDraw.Draw(after).rectangle((0, 40, 215, 150), fill='white')
            runner.screenshot = Mock(side_effect=[before, after])
            result = runner.transition_screenshot(focus=farm.PLOT_RESPONSE_AREA)
            self.assertIs(result, after)
            self.assertEqual(runner.screenshot.call_count, 2)

    def test_slow_mode_checks_residual_overlay_without_repeating_close_touch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, [])
            runner.slow_mode = True
            runner.vision.overlay_scores = Mock(side_effect=[(.92, 0), (0, 0)])
            runner.transition_screenshot = Mock(side_effect=['mature', 'garden'])
            self.assertEqual(runner.dismiss_garden_overlay(), 'garden')
            self.assertEqual(len(device.clicks), 1)
            self.assertEqual(runner.transition_screenshot.call_count, 2)

    def test_post_batch_rechecks_first_bad_frame_before_any_touch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, ['settled'])
            runner.vision.board_position = Mock(side_effect=[
                farm.GardenPositionUnavailable('暂未确认地块'), (426, 1180), (426, 1180)])
            runner.vision.overlay_scores = Mock(return_value=(0, 0))
            runner.dismiss_garden_overlay = Mock(return_value='closed')
            runner.wait = Mock()
            self.assertEqual(farm.FarmRunner.close_overlay(runner, 'moving', force=True, batch='收获'), 'closed')
            self.assertEqual(runner.vision.board_position.call_args_list, [call('moving'), call('settled'), call('closed')])
            runner.vision.overlay_scores.assert_called_once_with('settled')
            runner.dismiss_garden_overlay.assert_called_once_with()
            runner.wait.assert_called_once_with(.75)

    def test_post_batch_keeps_pending_if_plots_stay_offscreen(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'shifted1', 'shifted2', 'shifted3'], count=3)
            runner.close_overlay = farm.FarmRunner.close_overlay.__get__(runner)
            runner.vision.board_position = Mock(side_effect=farm.GardenPositionUnavailable('地块太靠近边缘'))
            runner.dismiss_garden_overlay = Mock()
            runner.wait = Mock()
            with self.assertRaisesRegex(farm.PostBatchGardenUnavailable, '播种批量点击已发送.*不重放'):
                runner.run_cycle()
            self.assertEqual(runner.vision.board_position.call_args_list,
                             [call('shifted1'), call('shifted2'), call('shifted3')])
            self.assertEqual(runner.last_image, 'shifted3')
            runner.dismiss_garden_overlay.assert_not_called()
            self.assertEqual(len(device.clicks), 4)  # initial probe, then the original three seeds
            pending = json.loads((Path(folder) / 'farm_pending.json').read_text(encoding='utf-8'))
            self.assertEqual(pending['phase'], '播种')

    def test_countdown_waits_actual_time_without_sowing_or_harvesting(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing'])
            device.device = 'phone'
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
                self.assertEqual(farm.runner_next_check_seconds(runner, 0), 2334)
            maturity = Path(folder) / 'farm_maturity.json'
            self.assertEqual(json.loads(maturity.read_text(encoding='utf-8')),
                             {'target': 'phone', 'maturity_at': 3334})
            with patch.object(runner, '_run_cycle', side_effect=farm.FarmStopped):
                with self.assertRaises(farm.FarmStopped):
                    runner.run_cycle()
            self.assertFalse(maturity.exists())
            self.assertEqual(len(device.clicks), 1)
            self.assertFalse((Path(folder)/'farm_pending.json').exists())
            runner.vision.plots.assert_not_called()

    def test_countdown_takes_precedence_over_false_positive_basket(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['both'])
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 1)

    def test_probe_prefers_central_plot_instead_of_screen_edge(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing'])
            runner.vision.plot_points = lambda image: [(60,1100), (400,1100), (790,1100)]
            runner.run_cycle()
            self.assertEqual(device.clicks, [(round(400*1260/852), round(1100*2844/1920))])

    def test_slow_ocr_does_not_shift_the_observed_maturity_time(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, ['growing'])
            now = [1000]
            def text(image):
                now[0] += 40
                return '00:38:52'
            runner.popup_text = text
            with patch('farm.time.time', side_effect=lambda: now[0]):
                runner.run_cycle()
                self.assertEqual(runner.observed_maturity_at, 3334)
                self.assertEqual(farm.runner_next_check_seconds(runner, 0), 2294)

    def test_basket_harvests_known_count_then_empty_response_allows_sowing(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['mature', 'after_harvest', 'seedbar', 'after_sow', 'growing'])
            runner.popup_text = Mock(side_effect=lambda image: '00:29:50' if image == 'growing' else '')
            self.assertEqual(runner.run_cycle(), (20, 20))
            basket = (round(430*1260/852), round(1730*2844/1920))
            seed = (round(180*1260/852), round(1685*2844/1920))
            self.assertEqual(device.clicks.count(basket), 20)
            self.assertEqual(device.clicks.count(seed), 20)
            self.assertEqual(len(device.clicks), 43)  # three probes + two batches
            state = json.loads((Path(folder)/'farm_state.json').read_text(encoding='utf-8'))
            self.assertTrue(state['confirmed'])
            self.assertFalse((Path(folder)/'farm_pending.json').exists())

    def test_seedbar_is_required_before_first_sowing(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'after_sow', 'growing'], count=3)
            self.assertEqual(runner.run_cycle(), (0, 3))
            self.assertEqual(len(device.clicks), 5)
            runner.vision.plots.assert_not_called()

    def test_unknown_response_only_rescreens_then_requires_review(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['unknown']*3)
            with self.assertRaises(farm.FarmNeedsReview):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 1)

    def test_unreadable_countdown_is_not_treated_as_mature(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['both']*6)
            runner.popup_text = lambda image: ''
            with self.assertRaises(farm.FarmNeedsReview):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 2)
            self.assertNotEqual(*device.clicks)

    def test_sowing_verification_recovers_without_replaying_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(
                folder, ['seedbar', 'after_sow', 'unreadable', 'unreadable', 'unreadable', 'growing'], count=3)
            runner.vision.countdown_popup_score = lambda image: .99 if image in ('unreadable', 'growing') else 0
            self.assertEqual(runner.run_cycle(), (0, 3))
            self.assertEqual(len(device.clicks), 6)  # initial probe, 3 seeds, 2 verification probes
            self.assertNotEqual(*device.clicks[-2:])
            runner.close_overlay.assert_any_call('unreadable')
            self.assertFalse((Path(folder)/'farm_pending.json').exists())
            self.assertIsNotNone(runner.observed_maturity_at)

    def test_failed_harvest_never_repeats_or_sows(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['mature', 'after_harvest', 'mature'], count=3)
            with self.assertRaises(farm.FarmNeedsReview):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 5)
            self.assertTrue((Path(folder)/'farm_pending.json').exists())

    def test_failed_sowing_remains_unconfirmed_and_never_replays(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'after_sow', 'seedbar'], count=3)
            with self.assertRaises(farm.FarmNeedsReview):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 5)
            state = json.loads((Path(folder)/'farm_state.json').read_text(encoding='utf-8'))
            self.assertFalse(state['confirmed'])
            self.assertTrue((Path(folder)/'farm_pending.json').exists())

    def test_uncertain_sowing_restarts_until_countdown_confirms_original_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(
                folder, ['seedbar', 'after_sow', *(['seedbar'] * 4), 'growing'], count=3)
            device.device = 'phone'
            device.reconnect_expected = Mock(return_value='phone')
            device.command = Mock()
            runner.diagnostic = Mock()
            control = GardenControl(runner.stop)
            control.start_farm({'auto_recover': True})
            pending = Path(folder) / 'farm_pending.json'
            clock = [0]
            restarts = []

            def wait(seconds):
                clock[0] += min(seconds, 1)
                if clock[0] > 480:
                    runner.stop.set()

            def start_star():
                self.assertEqual(json.loads(pending.read_text(encoding='utf-8'))['phase'], '播种')
                restarts.append(clock[0])

            original_cycle = runner.run_cycle

            def run_cycle():
                result = original_cycle()
                runner.stop.set()
                return result

            control.wait = wait
            device.start_star_service = start_star
            worker = GardenCoordinator(device, control, lambda *args: runner, Mock(), Mock())
            with patch.object(runner, 'run_cycle', side_effect=run_cycle), patch.object(
                    runner.stop, 'wait', return_value=False), patch(
                    'garden_control.time.monotonic', side_effect=lambda: clock[0]):
                worker.run()

            self.assertEqual(restarts, [60, 120, 180, 480])
            self.assertEqual(device.command.call_count, 4)
            seed = (round(180*1260/852), round(1685*2844/1920))
            self.assertEqual(device.clicks.count(seed), 3)
            self.assertFalse(pending.exists())
            state = json.loads((Path(folder)/'farm_state.json').read_text(encoding='utf-8'))
            self.assertTrue(state['confirmed'])

    def test_pending_harvest_with_remaining_plants_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['mature'])
            runner.mark_pending('收获')
            with self.assertRaisesRegex(farm.FarmNeedsReview, '不会重复点击'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 1)

    def test_pending_sowing_confirmed_by_timer_without_replanting(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing'])
            runner.mark_pending('播种')
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 1)
            self.assertFalse((Path(folder)/'farm_pending.json').exists())

    def test_changed_grid_uses_current_plot_response(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing'])
            runner.mark_pending('收获')
            runner.vision.grid = [(0,0)]
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 1)
            self.assertFalse((Path(folder)/'farm_pending.json').exists())

    def test_changed_crop_can_sow_after_legacy_pending_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'after_sow', 'growing'], count=3)
            pending = Path(folder)/'farm_pending.json'
            pending.write_text(json.dumps({'phase': '播种', 'crop': '蓝色筑梦花'}), encoding='utf-8')
            self.assertEqual(runner.run_cycle(), (0, 3))
            self.assertEqual(len(device.clicks), 5)
            self.assertFalse(pending.exists())

    def test_changed_crop_preserves_pending_if_current_plot_cannot_be_confirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['unknown']*3)
            pending = Path(folder)/'farm_pending.json'
            old = json.dumps({'phase': '播种', 'crop': '蓝色筑梦花'})
            pending.write_text(old, encoding='utf-8')
            with self.assertRaisesRegex(farm.FarmNeedsReview, '点击地块后无法确认'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 1)
            self.assertEqual(pending.read_text(encoding='utf-8'), old)

    def test_failed_ocr_retries_within_the_same_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing']*2)
            runner.popup_text = Mock(side_effect=[RuntimeError('OCR 失败'), '00:38:52'])
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 1)

    def test_reward_popup_requires_review_without_repeating_click(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['unknown'])
            runner.is_reward_popup = lambda image: True
            with self.assertRaisesRegex(farm.FarmNeedsReview, '图鉴等级奖励'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 1)

    def test_game_timer_overrides_configured_duration_after_sowing(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, ['seedbar', 'after_sow', 'growing'])
            with patch('farm.time.time', return_value=1000):
                _, planted = runner.run_cycle()
                self.assertEqual(farm.runner_next_check_seconds(runner, planted), 2334)

    def test_real_golden_crop_screens_use_timer_without_appearance_checks(self):
        for name in ('gold_growing.jpg', 'gold_growing_shifted.jpg'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                with Image.open(Path(__file__).parent/'fixtures'/name) as source:
                    image = source.convert('RGB')
                runner, device = self.make_runner(folder, [image])
                runner.vision = farm.FarmVision(ASSETS)
                runner.vision.grid = [(r,c) for r in range(5) for c in range(4)]
                runner.vision.plots = Mock(side_effect=AssertionError('appearance used'))
                runner.prepare_garden = lambda: image
                runner.popup_text = lambda frame: '黄色时光珀 成长期 00:38:52'
                self.assertGreater(runner.vision.countdown_popup_score(image), .90)
                with patch('farm.time.time', return_value=1000):
                    self.assertEqual(runner.run_cycle(), (0, 0))
                    self.assertEqual(runner.observed_maturity_at, 3334)
                self.assertEqual(len(device.clicks), 1)
                runner.vision.plots.assert_not_called()

    def test_real_remaining_time_popup_is_closed_before_next_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            with Image.open(Path(__file__).parent/'fixtures'/'gold_growing_shifted.jpg') as source:
                selected = source.convert('RGB')
            closed = selected.resize(farm.VIRTUAL, Image.Resampling.LANCZOS)
            ImageDraw.Draw(closed).rectangle((80, 800, 790, 1250), fill='black')
            device = Device([closed])
            runner = farm.FarmRunner(device, ASSETS, folder, '粉色筑梦花', 30,
                                     ASSETS/'pink_zhumeng.png', threading.Event(), lambda _: None)
            runner.wait = lambda seconds: None
            self.assertGreater(runner.vision.countdown_popup_score(selected), .90)
            self.assertIs(runner.close_overlay(selected), closed)
            self.assertEqual(len(device.clicks), 1)
