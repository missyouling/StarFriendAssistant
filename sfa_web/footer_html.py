"""Gate 14I：站点自定义页脚 HTML/CSS 安全清洗。

仅管理员可写；允许安全排版标签（div/span/p/a/br/small/strong/em/svg/path/style 等）
与内联 style / <style> CSS；**强制剥离** <script>、<iframe>、javascript: 协议与 on*=
内联事件属性；CSS 仅保留白名单属性并拒绝 expression()/url()/@import 等危险写法。

实现：html.parser 重建 —— 白名单标签与属性逐项重建，其余标签丢弃（内容保留转义）；
属性值统一 HTML 转义；style 属性按声明白名单过滤；<style> 文本按正则剥离危险片段。
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser

MAX_FOOTER_HTML = 8000

# 允许的排版标签（小写）
_ALLOWED_TAGS = {
    "div", "span", "p", "a", "br", "small", "strong", "em", "b", "i", "u", "s",
    "ul", "ol", "li", "hr", "code", "sub", "sup", "style",
    # SVG 图标（致敬/装饰）
    "svg", "path", "circle", "rect", "g", "line", "polyline", "polygon", "ellipse",
    "defs", "lineargradient", "stop", "title",
}
# 空元素（无闭合标签）
_VOID_TAGS = {"br", "hr"}
_SVG_SELF_TAGS = {"path", "circle", "rect", "line", "polyline", "polygon", "ellipse", "stop"}
# 这些标签整体丢弃（含标签内部文本 / 嵌套内容），避免脚本与嵌入内容以文本形式泄漏
_SKIP_CONTENT_TAGS = {"script", "iframe", "object", "embed", "noscript", "template", "form",
                      "textarea", "title", "link", "meta", "base", "canvas", "video", "audio"}

# 允许的属性（小写；on* 一律拒绝）
_GLOBAL_ATTRS = {"class", "title", "style", "aria-hidden", "aria-label", "role"}
_ATTRS_BY_TAG: dict[str, set[str]] = {
    "a": {"href", "target", "rel", "data-open-donate"},
    "svg": {"viewbox", "width", "height", "fill", "stroke", "stroke-width", "stroke-linecap",
            "stroke-linejoin", "stroke-opacity", "fill-opacity", "xmlns", "aria-hidden",
            "preserveaspectratio", "focusable"},
    "path": {"d", "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin",
             "fill-rule", "clip-rule", "opacity", "fill-opacity", "stroke-opacity", "transform"},
    "circle": {"cx", "cy", "r", "fill", "stroke", "stroke-width", "opacity", "fill-opacity"},
    "ellipse": {"cx", "cy", "rx", "ry", "fill", "stroke", "stroke-width", "opacity"},
    "rect": {"x", "y", "width", "height", "rx", "ry", "fill", "stroke", "stroke-width",
             "opacity", "fill-opacity"},
    "line": {"x1", "y1", "x2", "y2", "stroke", "stroke-width", "stroke-linecap", "opacity"},
    "polyline": {"points", "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin",
                 "opacity"},
    "polygon": {"points", "fill", "stroke", "stroke-width", "stroke-linejoin", "opacity"},
    "lineargradient": {"id", "x1", "y1", "x2", "y2", "gradientunits"},
    "stop": {"offset", "stop-color", "stop-opacity"},
    "style": {"media", "type"},
}
# 允许的 CSS 属性（白名单）；避免 position:fixed 遮挡全站等危险布局
_ALLOWED_CSS_PROPS = {
    "color", "background", "background-color", "background-image", "border", "border-top",
    "border-right", "border-bottom", "border-left", "border-color", "border-width",
    "border-style", "border-radius", "border-collapse", "padding", "padding-top",
    "padding-right", "padding-bottom", "padding-left", "margin", "margin-top",
    "margin-right", "margin-bottom", "margin-left", "font", "font-size", "font-weight",
    "font-style", "font-family", "text-align", "text-decoration", "line-height",
    "letter-spacing", "display", "flex", "flex-direction", "flex-wrap", "align-items",
    "justify-content", "gap", "row-gap", "column-gap", "width", "min-width", "max-width",
    "height", "min-height", "max-height", "opacity", "box-shadow", "text-shadow",
    "white-space", "word-break", "overflow", "vertical-align", "cursor", "transition",
    "transform",
}
_DANGEROUS_CSS = re.compile(
    r"(javascript\s*:|expression\s*\(|behavior\s*:|@import|url\s*\(|\\6a\\61vascript)",
    re.I,
)
_STYLE_END_RE = re.compile(r"</style", re.I)


def _clean_css_declarations(style: str) -> str:
    """过滤内联 style：仅保留白名单属性，拒绝危险值。"""
    kept: list[str] = []
    for chunk in str(style or "").split(";"):
        if ":" not in chunk:
            continue
        prop, value = chunk.split(":", 1)
        name = prop.strip().lower()
        val = value.strip()
        if not name or not val or name not in _ALLOWED_CSS_PROPS:
            continue
        if _DANGEROUS_CSS.search(val) or _DANGEROUS_CSS.search(chunk):
            continue
        kept.append(f"{name}:{val}")
    return ";".join(kept)


def _clean_style_tag(css: str) -> str:
    """清洗 <style> 文本：剥离 javascript: / expression / @import / url() / position:fixed。"""
    text = str(css or "")
    text = _STYLE_END_RE.sub("", text)
    # 去掉注释
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    # 逐条声明式过滤：按 { } 保留选择器，声明按白名单过滤
    out: list[str] = []
    for block in re.finditer(r"([^{}]*)\{([^{}]*)\}", text):
        selector = block.group(1).strip()
        body = block.group(2)
        # 选择器禁止包含表达式/脚本式写法
        if _DANGEROUS_CSS.search(selector):
            continue
        cleaned = _clean_css_declarations(body)
        if cleaned:
            out.append(selector + "{" + cleaned + "}")
    return "\n".join(out)


def _clean_url(value: str) -> str | None:
    """链接协议白名单：http(s) / mailto / tel / 锚点 / 站内相对路径；其余返回 None。"""
    text = str(value or "").strip()
    if not text:
        return ""
    lowered = re.sub(r"\s+", "", text).lower()
    if lowered.startswith(("javascript:", "data:", "vbscript:", "file:")):
        return None
    if lowered.startswith(("http://", "https://", "mailto:", "tel:", "#", "/", "./", "../")):
        return text
    if ":" not in lowered:
        return text  # 相对路径
    return None


class _FooterSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._style_depth = 0
        self._skip_stack: list[str] = []

    # ---- 标签 ----
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = str(tag or "").lower()
        if name in _SKIP_CONTENT_TAGS:
            self._skip_stack.append(name)
            return
        if self._skip_stack or name not in _ALLOWED_TAGS:
            return
        if name == "style":
            self._style_depth += 1
            self.parts.append("<style>")
            return
        self.parts.append(self._tag_html(name, attrs, self_closing=name in _SVG_SELF_TAGS))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = str(tag or "").lower()
        if self._skip_stack or name not in _ALLOWED_TAGS or name == "style":
            return
        self.parts.append(self._tag_html(name, attrs, self_closing=True))

    def handle_endtag(self, tag: str) -> None:
        name = str(tag or "").lower()
        if self._skip_stack:
            if name in self._skip_stack:
                # 弹出到最近的同名跳过标签（容忍嵌套异常）
                while self._skip_stack:
                    top = self._skip_stack.pop()
                    if top == name:
                        break
            return
        if name not in _ALLOWED_TAGS:
            return
        if name == "style":
            if self._style_depth > 0:
                self._style_depth -= 1
                self.parts.append("</style>")
            return
        if name in _VOID_TAGS:
            return
        self.parts.append(f"</{name}>")

    # ---- 文本 ----
    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        text = str(data or "")
        if self._style_depth > 0:
            cleaned = _clean_style_tag(text)
            if cleaned:
                self.parts.append(cleaned)
            return
        if text:
            self.parts.append(html.escape(text, quote=False))

    # ---- 属性过滤 ----
    def _tag_html(self, name: str, attrs: list[tuple[str, str | None]],
                  *, self_closing: bool = False) -> str:
        allowed = _GLOBAL_ATTRS | _ATTRS_BY_TAG.get(name, set())
        pieces: list[str] = []
        for raw_key, raw_value in attrs or []:
            key = str(raw_key or "").strip().lower()
            value = "" if raw_value is None else str(raw_value)
            if not key or key.startswith("on") or key not in allowed:
                continue
            if key == "style":
                cleaned = _clean_css_declarations(value)
                if cleaned:
                    pieces.append('style="' + html.escape(cleaned, quote=True) + '"')
                continue
            if key == "href":
                safe = _clean_url(value)
                if safe is None:
                    continue
                pieces.append('href="' + html.escape(safe, quote=True) + '"')
                continue
            if key == "target" and value.strip().lower() not in {"_blank", "_self"}:
                continue
            if key == "data-open-donate":
                pieces.append('data-open-donate="1"')
                continue
            if _DANGEROUS_CSS.search(value) or "javascript:" in value.lower():
                continue
            pieces.append(key + '="' + html.escape(value, quote=True) + '"')
        suffix = " /" if self_closing and name not in _VOID_TAGS else ""
        if name == "a" and any(p.startswith('target="_blank"') for p in pieces) \
                and not any(p.startswith('rel="') for p in pieces):
            pieces.append('rel="noopener noreferrer"')
        body = (" " + " ".join(pieces)) if pieces else ""
        return f"<{name}{body}{suffix}>"


def sanitize_footer_html(raw: object, *, max_length: int = MAX_FOOTER_HTML) -> str:
    """清洗管理员提交的页脚 HTML；超长截断后清洗；空输入返回空串。"""
    text = "" if raw is None else str(raw)
    text = text.replace("\x00", "")
    if len(text) > max_length:
        text = text[:max_length]
    if not text.strip():
        return ""
    parser = _FooterSanitizer()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 - 解析异常时降级为纯文本转义
        return html.escape(text, quote=False)
    out = "".join(parser.parts).strip()
    return out[:max_length]
