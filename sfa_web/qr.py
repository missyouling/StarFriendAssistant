"""二维码渲染：服务端直接出 SVG，不引前端库，也不落磁盘。"""
from __future__ import annotations

import io

import qrcode
from qrcode.image.svg import SvgPathImage


def svg(text: str, box_size: int = 8, border: int = 2) -> str:
    image = qrcode.make(text, image_factory=SvgPathImage, box_size=box_size, border=border)
    buffer = io.BytesIO()
    image.save(buffer)
    return buffer.getvalue().decode("utf-8")