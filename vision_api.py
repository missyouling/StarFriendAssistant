"""可配置的视觉模型 API：作物栏范围、地块补识别都由远端多模态模型给出。

本地 llama.cpp 模型在 2 核 ARM 上冷启动要 45~180 秒，一次校准比一整轮种植还慢，
所以这里改成「管理员配一个 OpenAI 兼容接口，不配就不校准」。
"""
import base64
import io
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from PIL import Image, ImageDraw, ImageFont

FIELDS = ("vision_base_url", "vision_api_key", "vision_model", "vision_timeout")
DEFAULTS = {"vision_base_url": "", "vision_api_key": "", "vision_model": "qwen-vl-max",
            "vision_timeout": "20"}
# 密钥只放服务端环境变量（systemd EnvironmentFile），数据库里不再留明文。
ENV_KEY = "SFA_VISION_API_KEY"

PROMPT = (
    'Find the horizontal scrollable seed selection tray in this garden screenshot. '
    'It contains a single row of large plant icons and their small inventory counts underneath. '
    'Return the full outer frame including the top and bottom edges, in (left, top, right, bottom) '
    'coordinates from 0 to 1000 relative to the image. If absent, obscured or uncertain, return an empty box. '
    'Return only a JSON object with the integer array field box.'
)

SCHEMA = {
    "type": "object",
    "properties": {"box": {"type": "array", "items": {"type": "integer"}}},
    "required": ["box"],
    "additionalProperties": False,
}

GRID_PROMPT = (
    'This image is a contact sheet of numbered tiles cut from a garden board in a mobile game. '
    'Numbers are printed in the top-left corner of each tile, 1 to 24, in rows of four. '
    'A tile is unlocked when its soil is visible and usable: bare soil, growing crops or ready-to-harvest crops. '
    'A tile is NOT unlocked when it shows clouds, fog, bushes, a lock, a sign, a gray hole, '
    'a flat empty background, or is mostly cut off by the screen edge. '
    'Return only a JSON object with the integer array field plots listing the numbers of unlocked tiles.'
)

GRID_SCHEMA = {
    "type": "object",
    "properties": {"plots": {"type": "array", "items": {"type": "integer"}}},
    "required": ["plots"],
    "additionalProperties": False,
}


def _env_key() -> str:
    return os.environ.get(ENV_KEY, "").strip()


def settings(with_secret: bool = False) -> dict:
    from webapp.app import db

    rows = {r["key"]: r["value"]
            for r in db.q("SELECT key, value FROM app_settings WHERE key LIKE 'vision_%'")}
    data = dict(DEFAULTS)
    data.update({k: v for k, v in rows.items() if k in FIELDS})
    env_key = _env_key()
    if env_key:
        data["vision_api_key"] = env_key
        data["vision_api_key_set"] = "1"
        data["vision_api_key_from_env"] = "1"
    if not with_secret and data["vision_api_key"]:
        data["vision_api_key"] = "••••••"
        data["vision_api_key_set"] = "1"
    return data


def save(patch: dict) -> dict:
    from webapp.app import db

    for key, value in patch.items():
        if key not in FIELDS:
            continue
        value = str(value or "").strip()
        if key == "vision_api_key":
            # 环境变量优先，页面上的密文/空值都不落库。
            if _env_key() or not value or value == "••••••":
                continue
        db.ex("INSERT INTO app_settings(key, value) VALUES (?, ?) "
              "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    return settings()


def configured() -> bool:
    cfg = settings(with_secret=True)
    return bool(cfg["vision_base_url"] and cfg["vision_model"])


def _payload(data_url: str, prompt: str = PROMPT, schema: dict | None = None,
             name: str = "seed_tray", max_tokens: int = 96) -> dict:
    return {
        "model": None,  # 调用时填
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": prompt},
        ]}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": name, "schema": schema or SCHEMA}},
    }


def _post(cfg: dict, data_url: str, **kwargs) -> dict:
    url = cfg["vision_base_url"].rstrip("/") + "/chat/completions"
    body = _payload(data_url, **kwargs)
    body["model"] = cfg["vision_model"]
    request = Request(url, data=json.dumps(body).encode("utf-8"),
                      headers={"Content-Type": "application/json",
                               "Authorization": "Bearer " + cfg["vision_api_key"]})
    with urlopen(request, timeout=float(cfg.get("vision_timeout") or 20)) as reply:
        return json.loads(reply.read(65536))


def _data_url(image) -> str:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _reply_json(data: dict) -> dict:
    return json.loads(data["choices"][0]["message"]["content"])


def propose_seedbar(image, **_) -> tuple | None:
    """把模型给的 0~1000 归一化框换算成这张图上的像素 (left, top, right, bottom)。"""
    cfg = settings(with_secret=True)
    if not configured():
        return None
    data_url = _data_url(image)
    try:
        box = _reply_json(_post(cfg, data_url))["box"]
    except (HTTPError, URLError, OSError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError(f"视觉模型请求失败：{exc}") from exc
    if (not isinstance(box, list) or len(box) != 4 or
            any(type(edge) is not int or not 0 <= edge <= 1000 for edge in box)):
        return None
    width, height = image.size
    return tuple(round(edge * (width if index % 2 == 0 else height) / 1000)
                 for index, edge in enumerate(box))


def _sheet(image, points, columns: int = 4, cell: int = 150, margin: int = 6):
    """把每个点位附近的小块土面裁出来拼成一张对照表，编号写在左上角。

    整图数方块对多模态模型太难（遮挡边缘、UI 覆盖都会带偏），一格看一块地稳定得多。
    """
    rows = (len(points) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * (cell + margin) + margin,
                              rows * (cell + margin) + margin), (18, 20, 28))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 22)
    except OSError:
        font = ImageFont.load_default()
    half = 45
    for index, (x, y) in enumerate(points):
        tile = image.crop((x - half, y - half, x + half, y + half)).resize((cell, cell))
        left = margin + (index % columns) * (cell + margin)
        top = margin + (index // columns) * (cell + margin)
        sheet.paste(tile, (left, top))
        draw.rectangle((left, top, left + 30, top + 26), fill=(0, 0, 0))
        draw.text((left + 4, top + 1), str(index + 1), font=font, fill=(255, 214, 0))
    return sheet


def classify_plots(image, points) -> set[int] | None:
    """让视觉模型判断哪些点位是可用地块，返回 1 起的编号集合；不可用返回 None。

    点位顺序就是调用方给的行优先顺序，编号与返回的整数一一对应。
    """
    if not points or not configured():
        return None
    cfg = settings(with_secret=True)
    data_url = _data_url(_sheet(image.convert("RGB"), points))
    try:
        plots = _reply_json(_post(cfg, data_url, prompt=GRID_PROMPT, schema=GRID_SCHEMA,
                                  name="farm_plots", max_tokens=160))["plots"]
    except (HTTPError, URLError, OSError, KeyError, IndexError, TypeError, ValueError):
        return None
    if not isinstance(plots, list):
        return None
    return {int(index) for index in plots
            if isinstance(index, int) and 1 <= index <= len(points)}


def probe() -> tuple[bool, str]:
    """连通性自检：发一张纯色小图，只看接口是否能按约定回包。"""
    cfg = settings(with_secret=True)
    if not configured():
        return False, "还没配置接口地址和模型"
    image = Image.new("RGB", (64, 64), (20, 30, 40))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    started = time.monotonic()
    try:
        _post(cfg, data_url)
    except Exception as exc:  # noqa: BLE001 - 自检要把任何原因回报给管理员
        return False, f"调用失败：{exc}"
    return True, f"接口可用，耗时 {time.monotonic() - started:.1f} 秒"
