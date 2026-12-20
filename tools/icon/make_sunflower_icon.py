"""向日葵图标重制：从原黑底高清图精准抠出主体并柔化边缘抗锯齿。

产出三份：
  1. Web 端（完全透明背景）：sfa_web/static/app_icon.png
  2. 鸿蒙 App 端桌面图标（柔和半透明白底 rgba(255,255,255,0.86)）：sfa_harmony AppScope 与 entry 两份 app_icon.png
  3. Gate 12C 鸿蒙启动窗图标（完全透明背景）：entry 的 start_window_icon.png
     —— 冷启动瞬间不再出现半透明白底方块（startWindowIcon 若复用 app_icon 会在深色首屏上
     突兀地闪一个白色方块再渐变消失），与 Web 透明向日葵同源。

原理：
  - 原图背景是极暗的深蓝渐变（近似 #070B19 → #0A1020，中心略亮），先拟合二次曲面背景模型；
  - 逐像素计算与背景模型的最大通道差 d，用窄带线性斜坡得到 alpha，并做去预乘还原前景色，
    消除黑边；
  - 仅保留最大连通域并清理孤立噪点，按主体包围盒居中裁切并留白。
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "tools" / "icon" / "source_sunflower.png"

T0 = 3.5      # 背景残差上限（低于此值完全透明）
T1 = 14.0     # 完全前景阈值（高于此值完全不透明）
PAD_RATIO = 0.055  # 主体四周留白比例（相对画布边长）


def fit_background(rgb: np.ndarray) -> np.ndarray:
    """用暗色低饱和像素拟合二次曲面背景模型 B(x,y)。"""
    h, w, _ = rgb.shape
    mx = rgb.max(axis=2)
    mn = rgb.min(axis=2)
    mask = (mx < 60) & ((mx - mn) < 35)
    ys, xs = np.where(mask)
    rng = np.random.default_rng(0)
    take = rng.choice(len(ys), size=min(60000, len(ys)), replace=False)
    yy = ys[take] / float(h)
    xx = xs[take] / float(w)
    a = np.stack([np.ones_like(xx), xx, yy, xx * xx, xx * yy, yy * yy], axis=1)
    vals = rgb[ys[take], xs[take]].astype(np.float64)
    coef, *_ = np.linalg.lstsq(a, vals, rcond=None)
    # 第二轮剔除前景污染点
    resid = np.abs(a @ coef - vals).max(axis=1)
    keep = resid < 4.0
    if keep.sum() > 1000:
        coef, *_ = np.linalg.lstsq(a[keep], vals[keep], rcond=None)
    gy, gx = np.mgrid[0:h, 0:w]
    xf = gx / float(w)
    yf = gy / float(h)
    full = np.stack([np.ones_like(xf), xf, yf, xf * xf, xf * yf, yf * yf], axis=-1)
    return (full @ coef).astype(np.float32)


def largest_component(mask: np.ndarray) -> np.ndarray:
    """4 邻域最大连通域（纯 numpy BFS，避免额外依赖）。"""
    h, w = mask.shape
    labels = np.zeros((h, w), dtype=np.int32)
    cur = 0
    best_label = 0
    best_size = 0
    ys, xs = np.where(mask)
    for sy, sx in zip(ys.tolist(), xs.tolist()):
        if labels[sy, sx]:
            continue
        cur += 1
        stack = [(sy, sx)]
        labels[sy, sx] = cur
        size = 0
        while stack:
            y, x = stack.pop()
            size += 1
            if y > 0 and mask[y - 1, x] and not labels[y - 1, x]:
                labels[y - 1, x] = cur
                stack.append((y - 1, x))
            if y + 1 < h and mask[y + 1, x] and not labels[y + 1, x]:
                labels[y + 1, x] = cur
                stack.append((y + 1, x))
            if x > 0 and mask[y, x - 1] and not labels[y, x - 1]:
                labels[y, x - 1] = cur
                stack.append((y, x - 1))
            if x + 1 < w and mask[y, x + 1] and not labels[y, x + 1]:
                labels[y, x + 1] = cur
                stack.append((y, x + 1))
        if size > best_size:
            best_size = size
            best_label = cur
    return labels == best_label


def dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    out = mask.copy()
    for _ in range(radius):
        p = np.pad(out, 1, mode="constant", constant_values=False)
        out = (p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:] |
               p[:-2, :-2] | p[:-2, 2:] | p[2:, :-2] | p[2:, 2:] | out)
    return out


def erode(mask: np.ndarray, radius: int) -> np.ndarray:
    return ~dilate(~mask, radius)


def extract_foreground(src: Path) -> Image.Image:
    rgb = np.array(Image.open(src).convert("RGB")).astype(np.float32)
    bg = fit_background(rgb)
    d = np.abs(rgb - bg).max(axis=2)

    # 核心前景（高置信度），仅保留最大连通域，去掉背景噪点
    core = largest_component(d > T1)
    # 边缘窄带：核心向外扩 2px 的范围内才允许半透明过渡
    band = dilate(core, 2)
    alpha = np.clip((d - T0) / (T1 - T0), 0.0, 1.0)
    alpha = np.where(core, 1.0, np.where(band, alpha, 0.0)).astype(np.float32)
    # 去掉几乎不可见的毛边
    alpha[alpha < 0.04] = 0.0
    alpha[alpha > 0.96] = 1.0

    # 去预乘还原真实前景色，避免半透明边缘混入深蓝底色形成黑边
    safe = np.maximum(alpha, 1e-3)[..., None]
    fg = (rgb - (1.0 - alpha[..., None]) * bg) / safe
    fg = np.clip(fg, 0.0, 255.0)
    # 完全透明处颜色置 0，压缩体积
    fg[alpha <= 0.0] = 0.0

    rgba = np.dstack([fg, alpha * 255.0]).round().astype(np.uint8)
    img = Image.fromarray(rgba, "RGBA")
    # 按 alpha>16 的包围盒裁切
    ys, xs = np.where(rgba[:, :, 3] > 16)
    box = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
    return img.crop(box)


def resize_premultiplied(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """预乘 alpha 后再 LANCZOS 缩放，避免透明像素的黑色渗入边缘形成黑边。"""
    arr = np.asarray(img.convert("RGBA")).astype(np.float32)
    alpha = arr[..., 3:4] / 255.0
    premul = np.concatenate([arr[..., :3] * alpha, arr[..., 3:4]], axis=2)
    pm_img = Image.fromarray(np.clip(premul + 0.5, 0, 255).astype(np.uint8), "RGBA")
    resized = pm_img.resize(size, Image.LANCZOS)
    out = np.asarray(resized).astype(np.float32)
    a = np.maximum(out[..., 3:4], 1e-3) / 255.0
    rgb = np.where(out[..., 3:4] > 0.5, out[..., :3] / a, 0.0)
    alpha_out = out[..., 3:4]
    # 极低 alpha 的毛边（alpha<28）直接归零，避免残留暗色半透明噪点
    low = alpha_out < 28.0
    alpha_out = np.where(low, 0.0, alpha_out)
    rgb = np.where(low, 0.0, rgb)
    rgba = np.concatenate([np.clip(rgb, 0, 255), alpha_out], axis=2)
    return Image.fromarray(np.clip(rgba + 0.5, 0, 255).astype(np.uint8), "RGBA")


def compose(subject: Image.Image, size: int, background: tuple[int, int, int, int] | None) -> Image.Image:
    """把主体居中放入正方形画布；background=None 表示透明背景。"""
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0) if background is None else background)
    pad = int(round(size * PAD_RATIO))
    inner = size - pad * 2
    w, h = subject.size
    scale = min(inner / w, inner / h)
    nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    resized = resize_premultiplied(subject, (nw, nh))
    canvas.alpha_composite(resized, ((size - nw) // 2, (size - nh) // 2))
    return canvas


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(SRC))
    ap.add_argument("--web-size", type=int, default=512)
    ap.add_argument("--app-size", type=int, default=1024)
    args = ap.parse_args()

    subject = extract_foreground(Path(args.src))
    print("subject bbox size:", subject.size)

    web = compose(subject, args.web_size, None)
    web_path = ROOT / "sfa_web" / "static" / "app_icon.png"
    web.save(web_path, "PNG", optimize=True)
    print("web:", web_path, web.size, web_path.stat().st_size, "bytes")

    app_bg = (255, 255, 255, 219)  # rgba(255,255,255,0.86)
    app = compose(subject, args.app_size, app_bg)
    for rel in ("sfa_harmony/AppScope/resources/base/media/app_icon.png",
                "sfa_harmony/entry/src/main/resources/base/media/app_icon.png"):
        path = ROOT / rel
        app.save(path, "PNG", optimize=True)
        print("app:", rel, app.size, path.stat().st_size, "bytes")

    # Gate 12C：启动窗图标必须纯透明底（与 Web 透明向日葵同源），
    # 彻底去掉 startWindowIcon 复用桌面图标时的半透明白底方块渐变。
    start = compose(subject, args.app_size, None)
    start_path = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "resources" / "base" / "media" / "start_window_icon.png"
    start.save(start_path, "PNG", optimize=True)
    print("start:", start_path.relative_to(ROOT), start.size, start_path.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
