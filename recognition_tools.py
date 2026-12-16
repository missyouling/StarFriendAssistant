"""Read-only, single-capture inspection. No action, OCR or calibration writes here."""
from dataclasses import dataclass
from types import SimpleNamespace

from farm import FarmVision, FarmStopped, STAR_BUNDLE
from friend_harvest import FriendHarvester
from friend_icons import IconError, IconLibrary, LABELS, THRESHOLDS, companion
from garden_orders import OrderVision
from page_positions import PreviewPositions

PAGES = ('自动判断', '我的花园', '星空', '花园订单', '收获面板', '倒计时面板', '作物栏', '好友花园', '好友列表')
# Existing callbacks remain responsible for validation, user confirmation and locking.
TOOLS = {
    'grid': ('我的花园 · 地块', '露出整块花圃，关闭弹层，再重新检测地块。', 'redetect_farm_grid'),
    'seedbar': ('种植 · 作物栏和图标', '先在主界面选择作物，再在手机点击空地，露出作物栏。', 'capture_farm_crop'),
    'friend_crop': ('好友花园 · 成熟作物', '在主界面选择采集品种，露出带剪刀的成熟作物。', 'capture_friend_crop'),
    'scissors': ('好友花园 · 剪刀范围', '露出完整花圃和剪刀气泡，框选快速模式识别范围。', 'capture_friend_region'),
    'probe': ('好友花园 · 预筛位置', '打开好友花园，露出预筛作物。', 'capture_friend_probe'),
    'profile': ('好友资料 · 识别区域', '打开好友资料页，露出昵称和星空专属 ID。', 'capture_profile_regions'),
}
NAMES = {**LABELS, **{k: v[0] for k, v in TOOLS.items()}, 'page': '画面', 'connection': '设备连接'}


@dataclass(frozen=True)
class Check:
    key: str
    passed: bool
    detail: str

    @property
    def title(self):
        return NAMES[self.key]


@dataclass(frozen=True)
class Report:
    page: str
    checks: tuple

    @property
    def target(self):
        return next((c.key for c in self.checks if not c.passed), None)


def result(key, accepted, detail, reason=''):
    source = detail.get('source', '内置')
    score, minimum = detail.get('score'), detail.get('threshold', THRESHOLDS[key])
    values = f'{score:.3f} / {minimum:.2f}' if score is not None else '无有效分数'
    if accepted:
        return Check(key, True, f'{source} · {values}')
    why = reason or detail.get('error') or ('多处候选' if detail.get('ambiguous') else '未达阈值')
    return Check(key, False, f'{why} · {source} · {values}')


def inspect_page(device, image, assets, data, page='自动判断'):
    if page not in PAGES:
        raise ValueError('未知页面')
    if image.width >= image.height or image.size != device.screen_size:
        return Report(page, (Check('page', False, '请使用同一手机和竖屏尺寸重新检测。'),))
    icons = IconLibrary(data, device)
    farm = FarmVision(assets/'farm')
    farm.icons = icons
    farm.use_preview_positions(device)
    frame = farm.bgr(image)
    auto = page == PAGES[0]

    def farm_check(name):
        try:
            if name in ('go_space', 'return_garden'):
                farm.navigation(frame, name, *farm.match(frame, getattr(farm, name)))
            elif name == 'countdown_clock':
                farm.locate_countdown(frame)
            else:
                farm.overlay_icon(frame, name)
            info = farm.icon_evidence[name]
            return result(name, info['accepted'], info)
        except (FarmStopped, IconError, OSError) as exc:
            return Check(name, False, str(exc))

    # Overlay anchors take precedence over a still-visible background page.
    if auto or page == '花园订单':
        orders = OrderVision(assets/'orders', icons=icons)
        if callable(getattr(device, 'page_positions', None)):
            orders.positions = PreviewPositions(device.page_positions('garden_orders'))
        layout = orders.panel_layout(orders.frame(image))
        title = orders.evidence['panel'][-1]
        if not auto or orders.last_title or title.get('ambiguous'):
            checks = [result('panel', bool(orders.last_title), title)]
            if orders.last_title:
                close = orders.evidence.get('close', [{}])[-1]
                why = '标题、关闭按钮和列表相对位置不符' if close.get('accepted') and not layout else ''
                checks.append(result('close', bool(layout), close, why))
                if why:
                    checks[0] = result('panel', False, title, why)
            return Report('花园订单', tuple(checks))
    if auto or page in ('倒计时面板', '作物栏'):
        clock = farm_check('countdown_clock')
        score = farm.seedbar_score(frame)
        if clock.passed:
            review = farm.timer_tray_review(frame, score >= .72, farm.icon_evidence['countdown_clock']['score'])
            if review:
                rejected = review['cache_rejected']
                reason = rejected['reason'] if rejected else '两个面板同时命中'
                if review['tray_confirmed']:
                    advice = '排除缓存后仍冲突，请关闭遮挡后重测。'
                elif rejected:
                    advice = '已排除缓存候选，运行时还需核对倒计时数字。'
                else:
                    advice = '仅缓存命中，运行时需核对倒计时数字。可清除当前设备作物栏缓存后重测。'
                detail = f'识别冲突：{reason}。{advice}'
                # A preview never claims a successful countdown OCR or approves an action.
                ok = bool(rejected and not review['tray_confirmed'] and page != '作物栏')
                return Report('倒计时面板' if auto else page, (clock, Check('seedbar', ok, detail)))
    if auto or page == '收获面板':
        basket, label = farm_check('basket'), farm_check('harvest_label')
        if not auto or basket.passed or label.passed:
            return Report('收获面板', (basket, label))
    if page == '倒计时面板' or (auto and clock.passed):
        return Report('倒计时面板', (clock,))
    if page == '作物栏' or (auto and score >= .72):
        bar = farm.seedbar_box(image)
        ok = score >= .72 and bar is not None
        return Report('作物栏', (Check('seedbar', ok, f'已定位图标行 {bar}' if ok else '未确认作物栏边界和图标行'),))

    if auto or page in ('好友列表', '好友花园', '我的花园'):
        helper = FriendHarvester(SimpleNamespace(device=device, data=data, log=lambda _: None, vision=farm))
        helper.positions = {key: PreviewPositions(pos) for key, pos in helper.positions.items()}
        helper.save_icon_diagnostic = lambda *_: None
        friends = helper.image_frame(image)

        def friend_check(key):
            evidence = []
            try:
                score, _ = helper.match(friends, key, evidence=evidence)
            except (FarmStopped, IconError, OSError) as exc:
                return Check(key, False, str(exc))
            accepted = score >= THRESHOLDS[key]
            detail = max(evidence, key=lambda item: (item['accepted'], item['score'] or -1.), default={})
            return result(key, accepted, detail, helper.icon_errors.get(key, ''))

        if auto or page == '好友列表':
            title = friend_check('list_title')
            if not auto or title.passed:
                return Report('好友列表', (title,))
        if auto or page == '好友花园':
            home = friend_check('return_home')
            if not auto or home.passed or helper.return_home_row(friends):
                return Report('好友花园', (home,))

    if auto or page == '星空':
        back = farm_check('return_garden')
        if not auto or back.passed:
            return Report('星空', (back,))
    go = farm_check('go_space')
    button = friend_check('friends_button')
    try:
        hit = companion(helper, friends, 'backpack')
        pack = Check('backpack', bool(hit), f'已定位 · {hit[0]:.3f}' if hit else '未找到唯一背包图标')
    except (IconError, OSError) as exc:
        pack = Check('backpack', False, str(exc))
    if auto and not (go.passed or button.passed or pack.passed):
        return Report('未确定', (Check('page', False, '未确认页面。关闭遮挡，或选择实际页面后重测，逐项检查。'),))
    checks = [go, button, pack]
    if go.passed:
        try:
            visible, unclear = farm.detect_grid(image, allow_uncertain=True, normalized_frame=frame)
            checks.append(Check('grid', bool(visible) and not unclear,
                                f'确认 {len(visible)} 块，遮挡或不清楚 {len(unclear)} 块'))
        except (FarmStopped, RuntimeError, ValueError) as exc:
            checks.append(Check('grid', False, str(exc)))
    return Report('我的花园', tuple(checks))


def inspect_device(device, assets, data, page):
    """Only the currently visible game is in scope; never navigate the device."""
    device.connect(verify_screenshot=False)
    if device.foreground_bundles() != {STAR_BUNDLE}:
        return Report(page, (Check('page', False, '请解锁手机，让鸿蒙星空独占前台后重试。'),))
    image = device.screenshot('recognition_check', raw=True, timeout_for=lambda seconds: seconds)
    if device.foreground_bundles() != {STAR_BUNDLE}:
        return Report(page, (Check('page', False, '截图期间切换了应用，请回到鸿蒙星空后重试。'),))
    return inspect_page(device, image, assets, data, page)
