# First-run compatibility check: never executes any game input.
from subprocess import TimeoutExpired

from .farm import STAR_BUNDLE, FarmStopped, FarmVision


class PreflightFailure(RuntimeError):
    def __init__(self, message, target):
        super().__init__(message)
        self.target = target


def check_device_preflight(device, runner, log):
    try:
        target = device.connect(verify_screenshot=False)
    except (OSError, RuntimeError, TimeoutExpired) as exc:
        raise PreflightFailure(f'设备体检未通过：请在手机开启 USB 或无线调试并授予权限，只选一台设备。{exc}', 'connection') from exc
    log(f'设备体检 1/4｜HDC 已授权并选中 {target}')
    try:
        image = device.screenshot('preflight', raw=True, timeout_for=lambda seconds: seconds)
        if image.width >= image.height:
            raise ValueError('当前不是竖屏')
    except (OSError, RuntimeError, ValueError, TimeoutExpired) as exc:
        raise PreflightFailure('设备体检未通过：无法读取竖屏画面，请解锁手机并保持竖屏，再重试。', 'page') from exc
    log(f'设备体检 2/4｜已取得竖屏画面 {image.width}×{image.height}')
    try:
        if device.foreground_bundles() != {STAR_BUNDLE}:
            raise PreflightFailure('设备体检未通过：请让鸿蒙星空独占前台，再回到自己的花园。', 'page')
        if isinstance(runner.vision, FarmVision):
            runner.vision.use_preview_positions(device)
        frame = runner.vision.bgr(image)
        current = runner.garden_page(image, normalized_frame=frame)[0]
        if current == 'space':
            raise PreflightFailure('设备体检未通过：当前在星空，请先回到自己的花园。', 'page')
        if (current != 'garden' and isinstance(runner.vision, FarmVision)
                and not runner.vision.clear_garden_frame(image, frame, anchor_confirmed=True)):
            raise PreflightFailure('设备体检未通过：请先关闭收获、作物栏或倒计时面板，再复测。', 'page')
        if current != 'garden':
            raise PreflightFailure('设备体检未通过：未确认自家花园入口。先关闭遮挡，若样式变了请重录「前往星空」。', 'go_space')
        if not runner.vision.clear_garden_frame(image, frame, anchor_confirmed=True):
            raise PreflightFailure('设备体检未通过：请先手动关闭作物栏、收获或倒计时面板。', 'page')
    except PreflightFailure:
        raise
    except (FarmStopped, OSError, RuntimeError, ValueError, TimeoutExpired) as exc:
        raise PreflightFailure(f'设备体检未通过：请检查自家花园页面。{exc}',
                               getattr(exc, 'icon_target', 'page')) from exc
    log('设备体检 3/4｜已确认自己的花园')
    try:
        visible, unclear = runner.vision.detect_grid(image, allow_uncertain=True, normalized_frame=frame)
        if not visible or unclear:
            raise RuntimeError(f'当前可确认 {len(visible)} 块，另有 {len(unclear)} 块被挡或不清楚')
    except (FarmStopped, OSError, RuntimeError, ValueError) as exc:
        raise PreflightFailure(f'设备体检未通过：请把地块移入屏幕、去掉遮挡；仍不行请用「重新检测地块」。{exc}', 'grid') from exc
    log(f'设备体检 4/4｜确认 {len(visible)} 块地；通过（未发送收种点击，未验证完整收种）')
    return {'target': target, 'width': image.width, 'height': image.height, 'plots': len(visible)}
