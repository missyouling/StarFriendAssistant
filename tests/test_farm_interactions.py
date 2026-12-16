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
    def board_position(self, image): return self.plot_points(image)[0]
    def detect_grid(self, image): return self.grid
    def overlay_scores(self, image):
        return (.95 if self.basket_position(image) else 0, .95 if self.seedbar_visible(image) else 0)
    def plot_points(self, image): return [(300+i*5, 1050) for i in range(len(self.grid))]
    def seedbar_visible(self, image): return image == 'seedbar'
    def seed_position(self, image, template): return (180, 1685) if image == 'seedbar' else None
    def basket_position(self, image): return (430, 1730) if image in ('mature', 'both') else None
    def harvest_label_score(self, image): return .99 if image == 'mature' else 0
    def countdown_popup_score(self, image): return .99 if image in ('growing', 'both') else 0


class Device:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.clicks = []
        self.garden_keys = []
    def foreground_bundles(self): return {farm.STAR_BUNDLE}
    def garden_input(self, points, *args, **kwargs):
        if args[-1] == 'Back': self.garden_keys.append('Back')
        else: return self.command(*args, **kwargs)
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
        runner.dismiss_garden_overlay = Mock(return_value='home')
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

    def test_crop_search_does_not_swipe_when_the_bar_range_is_uncertain(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, [])
            runner.vision = Mock(spec=farm.FarmVision)
            runner.vision.seedbar_visible.return_value = True
            runner.vision.seed_position.return_value = None
            runner.vision.seedbar_offset.return_value = None
            runner.swipe = Mock()
            with self.assertRaisesRegex(farm.SeedBarUnavailable, '滑动范围'):
                runner.crop_position('partially hidden')
            runner.swipe.assert_not_called()
            self.assertIsNone(runner.seedbar_before_slide)

    def test_crop_scroll_rechecks_an_unreadable_frame_before_another_swipe(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, [])
            runner.vision = Mock()
            runner.vision.seedbar_visible.side_effect = [True, False, True]
            runner.vision.seed_position.side_effect = [None, (400, 1700)]
            runner.swipe = Mock()
            runner.transition_screenshot = Mock(side_effect=['unreadable', 'recovered'])
            self.assertEqual(runner.crop_position('initial'), ((400, 1700), 'recovered'))
            runner.swipe.assert_called_once()
            self.assertEqual(runner.transition_screenshot.call_count, 2)

    def test_crop_scroll_preserves_previous_frame_when_the_bar_stays_unreadable(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, [])
            runner.vision = Mock()
            runner.vision.seedbar_visible.side_effect = [True, False, False, False]
            runner.vision.seed_position.return_value = None
            runner.swipe = Mock()
            runner.transition_screenshot = Mock(return_value='unreadable')
            with self.assertRaises(farm.SeedBarUnavailable):
                runner.crop_position('initial')
            self.assertEqual(runner.seedbar_before_slide, 'initial')
            runner.swipe.assert_called_once()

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
            frames = [Image.new('RGB', (1316, 2832)) for _ in range(4)]
            runner.vision.overlay_scores = Mock(side_effect=[(.92, 0)] * 3 + [(0, 0)])
            runner.vision.countdown_popup_score = Mock(return_value=0)
            runner.is_reward_popup = Mock(return_value=False)
            runner.garden_page = Mock(return_value=('garden', 1., (0, 0)))
            runner.transition_screenshot = Mock(side_effect=frames)
            self.assertIs(farm.FarmRunner.dismiss_garden_overlay(runner), frames[-1])
            self.assertEqual(device.clicks, [])
            self.assertEqual(device.garden_keys, ['Back'])
            self.assertEqual(runner.transition_screenshot.call_count, 4)

    def test_post_batch_uses_safe_frame_without_closing_or_recapturing(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, [], count=3)
            runner.vision.overlay_scores = Mock(return_value=(.447, .071))
            runner.vision.countdown_popup_score = Mock(return_value=.320)
            runner.transition_screenshot = Mock()
            self.assertEqual(runner.prepare_batch_probe('ready', '收获', runner.vision.grid),
                             runner.vision.plot_points('ready'))
            runner.dismiss_garden_overlay.assert_not_called()
            runner.transition_screenshot.assert_not_called()

    def test_post_batch_closes_detected_panel_and_uses_new_coordinates(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, [], count=3)
            runner.vision.board_position = Mock(return_value=(425, 1160))
            runner.vision.plot_points = Mock(return_value=[(429, 1253)] * 3)
            runner.dismiss_garden_overlay.return_value = 'repositioned'
            self.assertEqual(runner.prepare_batch_probe('seedbar', '收获', runner.vision.grid),
                             [(429, 1253)] * 3)
            runner.vision.board_position.assert_called_once_with('seedbar')
            runner.dismiss_garden_overlay.assert_called_once_with()
            runner.vision.plot_points.assert_called_once_with('repositioned')

    def test_post_batch_rechecks_first_bad_frame_before_any_touch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['settled'], count=3)
            runner.vision.plot_points = Mock(side_effect=[
                farm.GardenPositionUnavailable('暂未确认地块'), [(430, 1200)] * 3])
            runner.wait = Mock()
            result = runner.prepare_batch_probe('moving', '收获', runner.vision.grid)
            self.assertEqual(result, [(430, 1200)] * 3)
            self.assertEqual(runner.vision.plot_points.call_args_list, [call('moving'), call('settled')])
            runner.dismiss_garden_overlay.assert_not_called()
            runner.wait.assert_called_once_with(.75)
            self.assertEqual(device.clicks, [])

    def test_post_batch_resets_only_after_recheck_and_uses_reset_coordinates(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, ['still_shifted'], count=3)
            points = [(410, 1253), (429, 1253), (448, 1253)]
            runner.vision.plot_points = Mock(side_effect=[
                farm.GardenPositionUnavailable('地块太靠近边缘'),
                farm.GardenPositionUnavailable('地块太靠近边缘'), points])
            runner.navigation = Mock(return_value=(.96, (346, 602)))
            runner.reset_garden = Mock(return_value='reset')
            self.assertEqual(runner.prepare_batch_probe('shifted', '播种', list(runner.vision.grid)), points)
            self.assertEqual(runner.vision.plot_points.call_args_list,
                             [call('shifted'), call('still_shifted'), call('reset')])
            runner.navigation.assert_called_once_with('still_shifted', 'go_space')
            runner.reset_garden.assert_called_once_with('still_shifted')
            runner.dismiss_garden_overlay.assert_not_called()

    def test_post_batch_keeps_pending_if_plots_stay_offscreen(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'shifted1', 'shifted2'], count=3)
            points = runner.vision.plot_points('home')
            runner.vision.plot_points = Mock(side_effect=[points, *[
                farm.GardenPositionUnavailable('地块太靠近边缘') for _ in range(2)]])
            with self.assertRaisesRegex(farm.PostBatchGardenUnavailable, '播种批量点击已发送.*不重放'):
                runner.run_cycle()
            self.assertEqual(runner.vision.plot_points.call_args_list,
                             [call('home'), call('shifted1'), call('shifted2')])
            self.assertEqual(runner.last_image, 'shifted2')
            runner.dismiss_garden_overlay.assert_not_called()
            self.assertEqual(len(device.clicks), 4)
            pending = json.loads((Path(folder) / 'farm_pending.json').read_text(encoding='utf-8'))
            self.assertEqual(pending['phase'], '播种')

    def test_countdown_waits_actual_time_without_sowing_or_harvesting(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing'])
            device.device = 'phone'
            device.verified_fingerprint = 'a' * 64
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
                self.assertEqual(farm.runner_next_check_seconds(runner, 0), 2334)
            maturity = Path(folder) / 'farm_maturity.json'
            self.assertEqual(json.loads(maturity.read_text(encoding='utf-8')),
                             {'target': 'phone', 'maturity_at': 3334, 'fingerprint': 'a' * 64,
                              'crop': runner.crop_name})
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
            runner, device = self.make_runner(folder, ['mature', 'after_harvest', 'seedbar', 'seedbar', 'after_sow', 'growing', 'growing'])
            runner.popup_text = Mock(side_effect=lambda image: '00:29:50' if image == 'growing' else '')
            runner.log = Mock()
            self.assertEqual(runner.run_cycle(), (20, 20))
            runner.log.assert_any_call('收获触摸回执 20/20。')
            runner.log.assert_any_call('收获抽查 2/2 块为空地。')
            runner.log.assert_any_call('播种触摸回执 20/20。')
            runner.log.assert_any_call('播种抽查 2/2 块已有作物。')
            basket = (round(430*1260/852), round(1730*2844/1920))
            seed = (round(180*1260/852), round(1685*2844/1920))
            self.assertEqual(device.clicks.count(basket), 20)
            self.assertEqual(device.clicks.count(seed), 20)
            self.assertEqual(len(device.clicks), 45)  # initial probe, four verification probes, two batches
            self.assertNotEqual(*device.clicks[21:23])
            self.assertNotEqual(*device.clicks[-2:])
            self.assertEqual(runner.dismiss_garden_overlay.call_count, 2)
            state = json.loads((Path(folder)/'farm_state.json').read_text(encoding='utf-8'))
            self.assertTrue(state['confirmed'])
            self.assertFalse((Path(folder)/'farm_pending.json').exists())

    def test_seedbar_is_required_before_first_sowing(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'after_sow', 'growing', 'growing'], count=3)
            self.assertEqual(runner.run_cycle(), (0, 3))
            self.assertEqual(len(device.clicks), 6)
            runner.vision.plots.assert_not_called()

    def test_single_unlocked_plot_is_sampled_once_per_phase(self):
        with tempfile.TemporaryDirectory() as folder:
            frames = ['mature', 'after_harvest', 'seedbar', 'after_sow', 'growing']
            runner, device = self.make_runner(folder, frames, count=1)
            self.assertEqual(runner.run_cycle(), (1, 1))
            self.assertEqual(len(device.clicks), 5)
            runner.dismiss_garden_overlay.assert_not_called()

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
                folder, ['seedbar', 'after_sow', 'unreadable', 'unreadable', 'unreadable', 'growing', 'growing'], count=3)
            runner.vision.countdown_popup_score = lambda image: .99 if image in ('unreadable', 'growing') else 0
            self.assertEqual(runner.run_cycle(), (0, 3))
            self.assertEqual(len(device.clicks), 7)  # initial probe, 3 seeds, a probe retry and two successes
            self.assertEqual(*device.clicks[-3:-1])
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
                folder, ['seedbar', 'after_sow', *(['unknown'] * 12), 'growing', 'growing'], count=3)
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

    def test_second_harvest_sample_prevents_sowing_when_it_is_not_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            frames = ['mature', 'after_harvest', 'seedbar', 'mature', 'seedbar', 'mature']
            runner, device = self.make_runner(folder, frames, count=3)
            with self.assertRaisesRegex(farm.FarmNeedsReview, '收获后抽查未通过（1/2'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 6)
            pending = Path(folder) / 'farm_pending.json'
            self.assertEqual(json.loads(pending.read_text(encoding='utf-8'))['phase'], '收获')
            with self.assertRaisesRegex(farm.FarmNeedsReview, '状态不一致'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 8)  # recovery only rechecks the two plots
            self.assertTrue(pending.exists())

    def test_second_sowing_sample_is_blocked_by_an_ocr_only_timer_that_stays_open(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'after_sow', 'growing'], count=3)
            runner.vision.countdown_popup_score = Mock(return_value=.35)
            runner.dismiss_garden_overlay.return_value = 'growing'
            with self.assertRaisesRegex(farm.FarmNeedsReview, '倒计时仍未关闭'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 5)
            self.assertTrue((Path(folder) / 'farm_pending.json').exists())

    def test_second_sowing_sample_prevents_confirming_a_partial_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'after_sow', 'growing', 'seedbar'], count=3)
            with self.assertRaisesRegex(farm.FarmNeedsReview, '播种后抽查未通过（1/2'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 6)
            self.assertTrue((Path(folder) / 'farm_pending.json').exists())
            self.assertFalse(json.loads((Path(folder) / 'farm_state.json').read_text(encoding='utf-8'))['confirmed'])

    def test_pending_harvest_with_remaining_plants_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['mature', 'mature'])
            runner.mark_pending('收获')
            with self.assertRaisesRegex(farm.FarmNeedsReview, '不会重复点击'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 2)

    def test_auto_resume_uses_new_countdowns_and_closes_old_harvest(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing', 'growing'], count=3)
            runner.popup_text = Mock(side_effect=['00:29:50', '00:29:00'])
            runner.mark_pending('收获')
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(runner.observed_maturity_at, 2792)
            self.assertEqual(len(set(device.clicks)), 2)
            self.assertFalse((Path(folder) / 'farm_pending.json').exists())

    def test_auto_resume_harvests_or_sows_from_current_state(self):
        frames = {
            'mature': ['mature', 'mature', 'after_harvest', 'seedbar', 'seedbar'],
            'empty': ['seedbar', 'seedbar'],
        }
        for state, initial_frames in frames.items():
            with self.subTest(state=state), tempfile.TemporaryDirectory() as folder:
                runner, _ = self.make_runner(folder, initial_frames + ['after_sow', 'growing', 'growing'], count=3)
                runner.mark_pending('播种' if state == 'mature' else '收获')
                batches = []

                def click_batch(pos, count):
                    pending = json.loads((Path(folder) / 'farm_pending.json').read_text(encoding='utf-8'))
                    batches.append((pos, pending['phase']))
                    return count

                runner.click_batch = click_batch
                self.assertEqual(runner.run_cycle(), (3 if state == 'mature' else 0, 3))
                expected = [((430, 1730), '收获')] if state == 'mature' else []
                self.assertEqual(batches, expected + [((180, 1685), '播种')])
                self.assertFalse((Path(folder) / 'farm_pending.json').exists())

    def test_first_mature_probe_is_reused_and_mixed_state_recovers_without_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            frames = ['growing', 'mature', 'after_harvest', 'seedbar', 'seedbar', 'after_sow', 'growing', 'growing']
            runner, device = self.make_runner(folder, frames, count=24)
            runner.mark_pending('播种')
            path = Path(folder) / 'farm_pending.json'
            before = path.read_bytes()
            runner.click_batch = Mock(return_value=24)

            def center(image):
                runner.confirmed_harvest_frame = 'mature'
                return (2, 1), ('mature', runner.confirmed_harvest_frame, (430, 1730))

            runner.pending_sow_probe = center
            with self.assertRaisesRegex(farm.FarmBatchConflict, '状态不一致'):
                runner.run_cycle()
            runner.click_batch.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(len(device.clicks), 1)
            self.assertNotEqual(device.clicks[0], (round(345 * 1260 / 852), round(1050 * 2844 / 1920)))
            self.assertEqual(runner.run_cycle(), (24, 24))
            self.assertEqual([c.args for c in runner.click_batch.call_args_list],
                             [((430, 1730), 24), ((180, 1685), 24)])
            self.assertFalse(path.exists())

    def test_resume_failure_does_not_report_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, ['mature'], count=3)
            runner.mark_pending('播种')
            runner.click_batch = Mock()
            runner.wait = Mock()
            runner.vision.overlay_scores = Mock(return_value=(.975, .089))
            runner.vision.board_position = Mock(side_effect=farm.GardenPositionUnavailable('遮挡。'))
            runner.transition_screenshot = Mock(return_value='mature')
            with self.assertRaises(farm.FarmBatchConflict) as error:
                runner.run_cycle()
            self.assertNotIn('批量点击已发送', str(error.exception))
            self.assertEqual(str(error.exception).count('已保留待确认记录'), 1)
            runner.click_batch.assert_not_called()
            self.assertTrue((Path(folder) / 'farm_pending.json').exists())

    def test_auto_resume_preserves_old_batch_on_mixed_or_unconfirmed_state(self):
        cases = (
            (['mature', 'growing'], '状态不一致'),
            (['growing', 'seedbar'], '状态不一致'),
            (['unknown'] * 3, '点击地块后无法确认'),
        )
        for frames, message in cases:
            with self.subTest(frames=frames), tempfile.TemporaryDirectory() as folder:
                runner, _ = self.make_runner(folder, frames, count=3)
                runner.mark_pending('收获')
                pending = Path(folder) / 'farm_pending.json'
                before = pending.read_bytes()
                runner.click_batch = Mock()
                with self.assertRaisesRegex(farm.FarmNeedsReview, message):
                    runner.run_cycle()
                runner.click_batch.assert_not_called()
                self.assertEqual(pending.read_bytes(), before)

    def test_auto_resume_preserves_old_batch_when_garden_cannot_be_confirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, [], count=3)
            runner.mark_pending('收获')
            runner.prepare_garden = Mock(side_effect=farm.GardenPositionUnavailable('花园被遮挡。'))
            pending = Path(folder) / 'farm_pending.json'
            before = pending.read_bytes()
            with self.assertRaisesRegex(farm.GardenPositionUnavailable, '花园被遮挡'):
                runner.run_cycle()
            self.assertEqual(device.clicks, [])
            self.assertEqual(pending.read_bytes(), before)

    def test_pending_sowing_confirmed_by_timer_without_replanting(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing', 'growing'])
            runner.mark_pending('播种')
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 2)
            self.assertNotEqual(*device.clicks)
            self.assertFalse((Path(folder)/'farm_pending.json').exists())

    def test_wireless_reconnect_preserves_pending_batch_when_grid_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, [])
            runner.mark_pending('收获')
            pending = Path(folder) / 'farm_pending.json'
            original = pending.read_bytes()
            runner.vision.grid = [(0, 0)]
            runner.verify_pending_after_reconnect = True
            with self.assertRaises(farm.FarmBatchConflict):
                runner.run_cycle()
            self.assertEqual(device.clicks, [])
            self.assertEqual(pending.read_bytes(), original)

    def test_changed_grid_uses_current_plot_response(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['growing'])
            runner.mark_pending('收获')
            runner.vision.grid = [(0,0)]
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 1)
            self.assertFalse((Path(folder)/'farm_pending.json').exists())

    def test_changed_crop_does_not_replay_legacy_pending_sow(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(folder, ['seedbar', 'seedbar'], count=3)
            pending = Path(folder)/'farm_pending.json'
            pending.write_text(json.dumps({'phase': '播种', 'crop': '蓝色筑梦花'}), encoding='utf-8')
            runner.click_batch = Mock()
            with self.assertRaises(farm.FarmBatchConflict):
                runner.run_cycle()
            runner.click_batch.assert_not_called()
            self.assertTrue(pending.exists())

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
            runner, _ = self.make_runner(folder, ['seedbar', 'after_sow', 'growing', 'growing'])
            with patch('farm.time.time', return_value=1000):
                _, planted = runner.run_cycle()
                self.assertEqual(farm.runner_next_check_seconds(runner, planted), 2334)

    def test_sowing_uses_later_observed_maturity_across_samples(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(folder, ['seedbar', 'after_sow', 'growing', 'growing'], count=3)
            runner.popup_countdown_text = Mock(side_effect=['00:39:02', '00:38:52'])
            with patch('farm.time.time', return_value=1000):
                _, planted = runner.run_cycle()
                self.assertEqual(farm.runner_next_check_seconds(runner, planted), 2344)

    def test_post_batch_real_shifted_screen_rechecks_before_touching(self):
        fixtures = Path(__file__).parent / 'fixtures'
        with (Image.open(fixtures / 'reset_shifted_empty.png') as shifted,
              Image.open(fixtures / 'grid_empty.png') as ready):
            for size in (farm.VIRTUAL, (1260, 2844)):
                with self.subTest(size=size), tempfile.TemporaryDirectory() as folder:
                    runner, device = self.make_runner(folder, [ready.resize(size, Image.Resampling.LANCZOS)])
                    runner.vision = farm.FarmVision(ASSETS)
                    runner.vision.grid = [(row, col) for row in range(6) for col in range(4)]
                    points = runner.prepare_batch_probe(shifted.resize(size, Image.Resampling.LANCZOS),
                                                        '收获', runner.vision.grid)
                    self.assertEqual(len(set(points)), 24)
                    self.assertAlmostEqual(points[9][1], 1164, delta=3)
                    self.assertEqual(device.clicks, [])
                    runner.dismiss_garden_overlay.assert_not_called()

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
                runner.crop_name = '黄色时光珀'
                runner.popup_text = lambda frame: '黄色时光珀 成长期 00:38:52'
                self.assertGreater(runner.vision.countdown_popup_score(image), .90)
                with patch('farm.time.time', return_value=1000):
                    self.assertEqual(runner.run_cycle(), (0, 0))
                    self.assertEqual(runner.observed_maturity_at, 3334)
                self.assertEqual(len(device.clicks), 0)  # Do not tap through the open timer.
                runner.vision.plots.assert_not_called()

    def test_real_remaining_time_popup_is_closed_before_next_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            with Image.open(Path(__file__).parent/'fixtures'/'gold_growing_shifted.jpg') as source:
                selected = source.convert('RGB')
            with Image.open(Path(__file__).parent/'fixtures'/'garden_caravan.jpg') as source:
                closed = source.convert('RGB').resize(selected.size, Image.Resampling.LANCZOS)
            device = Device([selected.copy(), selected.copy(), closed])
            runner = farm.FarmRunner(device, ASSETS, folder, '粉色筑梦花', 30,
                                     ASSETS/'pink_zhumeng.png', threading.Event(), lambda _: None)
            runner.wait = lambda seconds: None
            self.assertGreater(runner.vision.countdown_popup_score(selected), .90)
            self.assertIs(runner.close_overlay(selected), closed)
            self.assertEqual(device.clicks, [])
            self.assertEqual(device.garden_keys, ['Back'])
