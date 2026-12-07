## Why

横滑找种后，作物栏依然打开，但边框的垂直位置及间距与固定参考值不同，导致识别误判并暂停种植。

## What Changes

- 用当前画面中的上下边框辅助确认作物栏，并复用同一定位查找种子及确认滑动范围。
- 作物栏范围不明确时停止滑动并保留现有截图诊断。

## Capabilities

### Modified Capabilities

- `cycle-crop-catalog`: 规定自动找种时确认当前作物栏位置的行为。

## Impact

影响桌面种植识别与种子校准，共用 `FarmVision` 的作物栏定位。
