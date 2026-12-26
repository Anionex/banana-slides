"""Editable PPTX export through Gemini "SVG layering" (Nano Banana 3).

Instead of OCR + regrouping the page image, a single ``generateContent`` call
asks the image model for a *layered* SVG (``imageConfig.task = "SVG_LAYERING"``):
live ``<text>`` nodes, vector shapes and base64 raster plates.  The SVG is then
converted into native PowerPoint objects (text boxes, shapes, pictures) so the
resulting deck can be edited in PowerPoint without touching an image editor.

The whole conversion is local and deterministic; only :class:`SvgLayeringClient`
talks to the network.
"""
from __future__ import annotations

import base64
import hashlib
import io
import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

import httpx
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Pt

DEFAULT_MODEL = "gemini-nano-banana-3"
DEFAULT_API_BASE = "https://generativelanguage.googleapis.com"
DEFAULT_TIMEOUT = 300.0
DEFAULT_SLIDE_WIDTH_EMU = 12192000  # 13.333 in

# Aspect ratios accepted by imageConfig.aspectRatio for SVG layering.
_ASPECT_RATIOS = (
    ("1:1", 1.0),
    ("2:3", 2 / 3),
    ("3:2", 1.5),
    ("3:4", 0.75),
    ("4:3", 4 / 3),
    ("4:5", 0.8),
    ("5:4", 1.25),
    ("9:16", 9 / 16),
    ("16:9", 16 / 9),
    ("21:9", 21 / 9),
)

_SVG_PROMPT = (
    "Convert this slide image into an editable layered SVG with an inpainted "
    "background, movable foreground object layers, and live editable text. "
    "Keep the original layout, colours, decorations and wording."
)
_SVG_PROMPT_VERBATIM = " Keep all text verbatim: "

_XLINKNS = "http://www.w3.org/1999/xlink"

Style = Dict[str, Optional[str]]

_NAMED_COLORS = {
    "black": "000000", "white": "FFFFFF", "red": "FF0000", "green": "008000",
    "blue": "0000FF", "yellow": "FFFF00", "gray": "808080", "grey": "808080",
    "orange": "FFA500", "purple": "800080", "pink": "FFC0CB", "brown": "A52A2A",
    "transparent": None, "none": None,
}

_TEXT_TAGS = ("text",)
_SHAPE_TAGS = ("rect", "circle", "ellipse", "line", "polyline", "polygon", "path")
_SKIP_TAGS = (
    "defs", "title", "desc", "metadata", "style", "linearGradient", "radialGradient",
    "clipPath", "mask", "pattern", "filter", "stop", "script",
)
_BOLD_WEIGHTS = ("bold", "bolder", "600", "700", "800", "900")


class SvgLayeringError(RuntimeError):
    """The model call did not produce an editable layered SVG."""


# ---------------------------------------------------------------------------
# Prompt / request helpers
# ---------------------------------------------------------------------------
_COPY_MARKERS = re.compile(r"---\s*页面文字\s*---(.*?)---\s*页面文字结束\s*---", re.DOTALL)
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def extract_copy_block(text: str) -> str:
    """Return the page copy: the block between the page-copy markers, with
    markers and trailing asset markdown removed.

    The description prompt allows Markdown image references after the closing
    marker, so the markers must be extracted rather than trimmed at the edges.
    """
    if not text:
        return ""
    match = _COPY_MARKERS.search(text)
    value = match.group(1) if match else text
    return _MD_IMAGE.sub("", value)


def split_verbatim_lines(text: str) -> List[str]:
    """Normalise the page's text description into verbatim prompt lines."""
    return [line.strip() for line in extract_copy_block(text).splitlines() if line.strip()]


def build_svg_prompt(text_lines: Optional[List[str]] = None) -> str:
    prompt = _SVG_PROMPT
    lines = [line for line in (text_lines or []) if line]
    if lines:
        prompt += _SVG_PROMPT_VERBATIM + "; ".join(lines)
    return prompt


def nearest_aspect_ratio(width: int, height: int) -> str:
    """Pick the closest preset aspect ratio (imageConfig only accepts presets)."""
    if width <= 0 or height <= 0:
        return "16:9"
    ratio = width / height
    return min(_ASPECT_RATIOS, key=lambda item: abs(math.log(item[1] / ratio)))[0]


def extract_svg_from_response(payload: dict) -> Optional[str]:
    """Return the ``image/svg+xml`` part of a generateContent response, if any."""
    for candidate in payload.get("candidates") or []:
        content = candidate.get("content") or {}
        for part in content.get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if not inline:
                continue
            mime = inline.get("mimeType") or inline.get("mime_type") or ""
            data = inline.get("data")
            if "svg" in mime and data:
                try:
                    raw = base64.b64decode(data)
                except Exception:  # noqa: BLE001 - malformed payload is reported below
                    continue
                return raw.decode("utf-8", errors="replace")
    return None


def _response_failure_hint(payload: dict) -> str:
    feedback = payload.get("promptFeedback") or {}
    if feedback.get("blockReason"):
        return f"prompt blocked ({feedback['blockReason']})"
    for candidate in payload.get("candidates") or []:
        if candidate.get("finishReason") and candidate["finishReason"] != "STOP":
            return f"finishReason={candidate['finishReason']}"
    return "no image/svg+xml part in response"


class SvgLayeringClient:
    """Minimal REST client for ``generateContent`` with SVG layering.

    The REST API is called directly (instead of going through an SDK type)
    because ``imageConfig.task`` is a newer field that older ``google-genai``
    releases reject.
    """

    def __init__(
        self,
        api_key: str,
        *,
        api_base: Optional[str] = None,
        model: str = DEFAULT_MODEL,
        timeout: float = DEFAULT_TIMEOUT,
        client: Optional[httpx.Client] = None,
    ) -> None:
        if not api_key:
            raise SvgLayeringError("缺少 Gemini API Key")
        self.api_key = api_key
        self.api_base = (api_base or DEFAULT_API_BASE).rstrip("/")
        self.model = model or DEFAULT_MODEL
        self.timeout = timeout
        self._client = client

    def _endpoint(self) -> str:
        base = self.api_base
        if not re.search(r"/v1(beta)?\d*$", base):
            base += "/v1beta"
        return f"{base}/models/{self.model}:generateContent"

    def generate(
        self,
        image_bytes: bytes,
        *,
        prompt: str,
        aspect_ratio: str = "16:9",
        mime_type: str = "image/png",
    ) -> str:
        """Ask the model for the layered SVG of *image_bytes* and return it."""
        body = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"inlineData": {"mimeType": mime_type,
                                    "data": base64.b64encode(image_bytes).decode("ascii")}},
                    {"text": prompt},
                ],
            }],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": {
                    "task": "SVG_LAYERING",
                    "aspectRatio": aspect_ratio,
                    "imageSize": "2K",
                },
            },
        }
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        send = self._client.post if self._client is not None else httpx.post
        try:
            response = send(self._endpoint(), headers=headers, json=body,
                            timeout=httpx.Timeout(self.timeout))
        except httpx.HTTPError as exc:
            raise SvgLayeringError(f"请求失败：{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            detail = ""
            try:
                error = response.json().get("error") or {}
                detail = error.get("message") or ""
            except Exception:  # noqa: BLE001 - best-effort error text
                detail = response.text[:300]
            raise SvgLayeringError(f"HTTP {response.status_code}: {detail}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise SvgLayeringError("响应不是合法 JSON") from exc
        svg = extract_svg_from_response(payload)
        if svg is None:
            raise SvgLayeringError(_response_failure_hint(payload))
        return svg


# ---------------------------------------------------------------------------
# SVG parsing helpers
# ---------------------------------------------------------------------------
def _local(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def parse_color(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = value.strip().lower()
    if text in _NAMED_COLORS:
        return _NAMED_COLORS[text]
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) == 3:
            digits = "".join(ch * 2 for ch in digits)
        if len(digits) >= 6:
            return digits[:6].upper()
    match = re.match(r"rgb\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)", text)
    if match:
        r, g, b = (min(255, max(0, int(float(x)))) for x in match.groups())
        return f"{r:02X}{g:02X}{b:02X}"
    return None


def parse_length(value, default: float = 0.0) -> float:
    if value is None:
        return default
    match = re.match(r"^(-?[\d.]+)\s*(px|pt|%|em)?$", str(value).strip())
    if not match or match.group(2) == "%":
        return default
    return float(match.group(1))


def multiply(m1: Tuple[float, ...], m2: Tuple[float, ...]) -> Tuple[float, ...]:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def parse_transform(value: Optional[str]) -> Tuple[float, ...]:
    matrix = _IDENTITY
    if not value:
        return matrix
    for name, args in re.findall(r"(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^)]*)\)", value):
        vals = [float(x) for x in re.split(r"[,\s]+", args.strip()) if x]
        transform = _IDENTITY
        if name == "matrix" and len(vals) == 6:
            transform = tuple(vals)
        elif name == "translate":
            transform = (1, 0, 0, 1, vals[0] if vals else 0.0,
                         vals[1] if len(vals) > 1 else 0.0)
        elif name == "scale":
            sx = vals[0] if vals else 1.0
            sy = vals[1] if len(vals) > 1 else sx
            transform = (sx, 0, 0, sy, 0, 0)
        elif name == "rotate":
            angle = math.radians(vals[0] if vals else 0.0)
            cx = vals[1] if len(vals) > 2 else 0.0
            cy = vals[2] if len(vals) > 2 else 0.0
            cos, sin = math.cos(angle), math.sin(angle)
            rotation = (cos, sin, -sin, cos, 0, 0)
            if cx or cy:
                transform = multiply(multiply((1, 0, 0, 1, cx, cy), rotation),
                                     (1, 0, 0, 1, -cx, -cy))
            else:
                transform = rotation
        elif name == "skewX":
            transform = (1, 0, math.tan(math.radians(vals[0])), 1, 0, 0)
        elif name == "skewY":
            transform = (1, math.tan(math.radians(vals[0])), 0, 1, 0, 0)
        matrix = multiply(matrix, transform)
    return matrix


def apply_matrix(matrix: Tuple[float, ...], x: float, y: float) -> Tuple[float, float]:
    a, b, c, d, e, f = matrix
    return a * x + c * y + e, b * x + d * y + f


def matrix_scale(matrix: Tuple[float, ...]) -> float:
    a, b, c, d, _, _ = matrix
    return math.sqrt(abs(a * d - b * c)) or 1.0


def matrix_rotation(matrix: Tuple[float, ...]) -> Tuple[float, bool]:
    """Return ``(degrees, flip_h)``: *matrix* mirrors horizontally, then rotates."""
    a, b, c, d, _, _ = matrix
    flipped = a * d - b * c < 0
    angle = math.degrees(math.atan2(-b, -a) if flipped else math.atan2(b, a)) % 360
    if min(angle, 360 - angle) <= 0.01:
        angle = 0.0
    return angle, flipped


def estimate_text_width(text: str, font_size: float) -> float:
    width = 0.0
    for char in text:
        if ord(char) > 0x2E80:
            width += 1.0 * font_size
        elif char == " ":
            width += 0.28 * font_size
        elif char.isupper() or char.isdigit():
            width += 0.62 * font_size
        elif char.islower():
            width += 0.52 * font_size
        else:
            width += 0.45 * font_size
    return width


def pick_font(family: Optional[str]) -> str:
    if not family:
        return "Microsoft YaHei"
    name = family.split(",")[0].strip().strip('"').strip("'")
    if not name or name.startswith("http"):
        return "Microsoft YaHei"
    return name


def _bezier3(p0, p1, p2, p3, steps: int = 12):
    points = []
    for k in range(1, steps + 1):
        t = k / steps
        mt = 1 - t
        x = mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0]
        y = mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1]
        points.append((x, y))
    return points


def _bezier2(p0, p1, p2, steps: int = 10):
    points = []
    for k in range(1, steps + 1):
        t = k / steps
        mt = 1 - t
        points.append((mt**2 * p0[0] + 2 * mt * t * p1[0] + t**2 * p2[0],
                       mt**2 * p0[1] + 2 * mt * t * p1[1] + t**2 * p2[1]))
    return points


def svg_path_to_subpaths(d: str) -> List[Tuple[List[Tuple[float, float]], bool]]:
    """Parse an SVG path into ``(points, closed)`` polylines (curves sampled)."""
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|-?\d*\.?\d+(?:[eE][-+]?\d+)?", d or "")
    index = 0
    cur = (0.0, 0.0)
    start = (0.0, 0.0)
    last_ctrl = None
    subpaths: List[Tuple[List[Tuple[float, float]], bool]] = []
    current: List[Tuple[float, float]] = []
    command = None

    def number() -> float:
        nonlocal index
        value = float(tokens[index])
        index += 1
        return value

    while index < len(tokens):
        if re.match(r"[A-Za-z]", tokens[index]):
            command = tokens[index]
            index += 1
            if command in "Zz":
                if current:
                    current.append(start)
                    subpaths.append((current, True))
                    current = []
                cur = start
                last_ctrl = None
                continue
        if command is None:
            break
        relative = command.islower()
        kind = command.upper()
        try:
            if kind == "M":
                x, y = number(), number()
                if relative:
                    x, y = cur[0] + x, cur[1] + y
                if len(current) > 1:
                    subpaths.append((current, False))
                current = [(x, y)]
                cur = start = (x, y)
                command = "l" if relative else "L"
            elif kind == "L":
                x, y = number(), number()
                if relative:
                    x, y = cur[0] + x, cur[1] + y
                current.append((x, y))
                cur = (x, y)
            elif kind == "H":
                x = number()
                x = cur[0] + x if relative else x
                current.append((x, cur[1]))
                cur = (x, cur[1])
            elif kind == "V":
                y = number()
                y = cur[1] + y if relative else y
                current.append((cur[0], y))
                cur = (cur[0], y)
            elif kind in ("C", "S", "Q", "T"):
                if kind == "C":
                    x1, y1, x2, y2, x, y = (number() for _ in range(6))
                    if relative:
                        x1, y1, x2, y2, x, y = (cur[0] + x1, cur[1] + y1, cur[0] + x2,
                                                cur[1] + y2, cur[0] + x, cur[1] + y)
                    last_ctrl = (x2, y2)
                    points = _bezier3(cur, (x1, y1), (x2, y2), (x, y))
                elif kind == "S":
                    x2, y2, x, y = (number() for _ in range(4))
                    if relative:
                        x2, y2, x, y = (cur[0] + x2, cur[1] + y2, cur[0] + x, cur[1] + y)
                    x1, y1 = ((2 * cur[0] - last_ctrl[0], 2 * cur[1] - last_ctrl[1])
                              if last_ctrl else cur)
                    last_ctrl = (x2, y2)
                    points = _bezier3(cur, (x1, y1), (x2, y2), (x, y))
                elif kind == "Q":
                    x1, y1, x, y = (number() for _ in range(4))
                    if relative:
                        x1, y1, x, y = (cur[0] + x1, cur[1] + y1, cur[0] + x, cur[1] + y)
                    last_ctrl = (x1, y1)
                    points = _bezier2(cur, (x1, y1), (x, y))
                else:  # T
                    x, y = number(), number()
                    if relative:
                        x, y = cur[0] + x, cur[1] + y
                    x1, y1 = ((2 * cur[0] - last_ctrl[0], 2 * cur[1] - last_ctrl[1])
                              if last_ctrl else cur)
                    last_ctrl = (x1, y1)
                    points = _bezier2(cur, (x1, y1), (x, y))
                current.extend(points[1:])
                cur = (x, y)
            elif kind == "A":
                *_, x, y = (number() for _ in range(7))
                if relative:
                    x, y = cur[0] + x, cur[1] + y
                current.append((x, y))
                cur = (x, y)
            else:
                break
        except (IndexError, ValueError):
            break
    if len(current) > 1:
        subpaths.append((current, False))
    return [item for item in subpaths if len(item[0]) > (2 if item[1] else 1)]


# ---------------------------------------------------------------------------
# SVG -> PowerPoint slide builder
# ---------------------------------------------------------------------------
class LayeredSvgSlideBuilder:
    """Builds a deck whose slides are native objects parsed from layered SVGs."""

    def __init__(self, slide_width_emu: int = DEFAULT_SLIDE_WIDTH_EMU) -> None:
        self.prs = Presentation()
        self.prs.slide_width = Emu(int(slide_width_emu))
        self.slide = None
        self.scale = 1.0
        self.minx = self.miny = 0.0
        self.count: Dict[str, int] = {"image": 0, "text": 0, "shape": 0}
        self._ids: Dict[str, ET.Element] = {}
        self._css: Dict[str, Dict[str, str]] = {}
        self._grads: Dict[str, Tuple[str, float]] = {}

    # -- public API ---------------------------------------------------------
    def add_svg(self, svg_text: str) -> Dict[str, int]:
        """Append one slide parsed from *svg_text*; returns object counters."""
        root = ET.fromstring(svg_text)
        self._ids = {}
        for element in root.iter():
            element_id = element.get("id")
            if element_id:
                self._ids[element_id] = element
        self._css, self._grads = self._collect_defs(root)
        minx, miny, vw, vh = self._viewbox(root)
        slide_h = int(self.prs.slide_width * vh / vw)
        if self.prs.slide_height is None or abs(self.prs.slide_height - slide_h) > 1000:
            self.prs.slide_height = Emu(slide_h)
        self.scale = self.prs.slide_width / vw
        self.minx, self.miny = minx, miny
        self.slide = self.prs.slides.add_slide(self.prs.slide_layouts[6])
        self.count = {"image": 0, "text": 0, "shape": 0}
        self._walk_children(root, _IDENTITY, self._base_style(root), 0)
        return dict(self.count)

    def save(self, path: str) -> str:
        self.prs.save(path)
        return path

    # -- parsing helpers ----------------------------------------------------
    @staticmethod
    def _viewbox(root: ET.Element) -> Tuple[float, float, float, float]:
        value = root.get("viewBox")
        if value:
            nums = [float(x) for x in re.split(r"[,\s]+", value.strip()) if x]
            if len(nums) >= 4:
                return nums[0], nums[1], nums[2], nums[3]
        width = parse_length(root.get("width"), 1280) or 1280
        height = parse_length(root.get("height"), 720) or 720
        return 0.0, 0.0, width, height

    def _collect_defs(self, root: ET.Element):
        css: Dict[str, Dict[str, str]] = {}
        grads: Dict[str, Tuple[str, float]] = {}
        for element in root.iter():
            tag = _local(element.tag)
            if tag == "style" and element.text:
                for match in re.finditer(r"\.([\w-]+)\s*\{([^}]*)\}", element.text):
                    cls, body = match.group(1), match.group(2)
                    for part in body.split(";"):
                        if ":" in part:
                            key, value = part.split(":", 1)
                            css.setdefault(cls, {})[key.strip()] = value.strip()
            elif tag in ("linearGradient", "radialGradient"):
                grad_id = element.get("id")
                if not grad_id:
                    continue
                stops = [s for s in element if _local(s.tag) == "stop"]
                if not stops:
                    continue
                stop = stops[len(stops) // 2]
                color = parse_color(stop.get("stop-color") or "")
                opacity = stop.get("stop-opacity")
                if color:
                    try:
                        grads[grad_id] = (color, float(opacity) if opacity else 1.0)
                    except ValueError:
                        grads[grad_id] = (color, 1.0)
        return css, grads

    @staticmethod
    def _base_style(root: ET.Element) -> Style:
        keys = ("fill", "font-size", "font-family", "font-weight", "text-anchor",
                "opacity", "color")
        return {key: root.get(key) for key in keys if root.get(key) is not None}

    def _merge_style(self, style: Style, element: ET.Element) -> Style:
        merged = dict(style)
        for cls in (element.get("class") or "").split():
            merged.update(self._css.get(cls, {}))
        for key in ("fill", "font-size", "font-family", "font-weight", "text-anchor",
                    "opacity", "color", "letter-spacing", "stroke", "stroke-width",
                    "stroke-opacity", "fill-opacity"):
            value = element.get(key)
            if value is not None:
                merged[key] = value
        inline = element.get("style")
        if inline:
            for part in inline.split(";"):
                if ":" in part:
                    key, value = part.split(":", 1)
                    merged[key.strip()] = value.strip()
        return merged

    def _resolve_fill(self, value: Optional[str]) -> Tuple[Optional[str], Optional[float]]:
        """Return ``(hex_color, alpha)`` for a fill/stroke/stop value."""
        if not value:
            return None, None
        text = str(value).strip()
        if text.startswith("url("):
            grad_id = re.sub(r"^url\(\s*#?|\s*\)$", "", text)
            if grad_id in self._grads:
                color, opacity = self._grads[grad_id]
                return color, (opacity if 0 <= opacity < 1 else None)
            return None, None
        return parse_color(text), None

    def _to_x(self, x: float) -> int:
        return int(round((x - self.minx) * self.scale))

    def _to_y(self, y: float) -> int:
        return int(round((y - self.miny) * self.scale))

    # -- tree walk ----------------------------------------------------------
    def _walk_children(self, element: ET.Element, matrix, style, depth: int) -> None:
        if depth > 40:
            return
        for child in list(element):
            self._render_element(child, matrix, style, depth + 1)

    def _render_element(self, element: ET.Element, parent_matrix, parent_style,
                        depth: int) -> None:
        tag = _local(element.tag)
        if tag in _SKIP_TAGS:
            return
        if str(element.get("display", "")).strip().lower() == "none":
            return
        style = self._merge_style(parent_style, element)
        matrix = multiply(parent_matrix, parse_transform(element.get("transform")))
        if tag in ("g", "svg", "a"):
            self._walk_children(element, matrix, style, depth)
        elif tag == "use":
            href = element.get("href") or element.get(f"{{{_XLINKNS}}}href")
            if href and href.startswith("#") and href[1:] in self._ids:
                target = self._ids[href[1:]]
                offset = (1, 0, 0, 1, parse_length(element.get("x"), 0.0),
                          parse_length(element.get("y"), 0.0))
                self._render_element(target, multiply(matrix, offset), style, depth + 1)
        elif tag == "image":
            self._add_image(element, matrix, style)
        elif tag in _TEXT_TAGS:
            self._add_text(element, matrix, style)
        elif tag in _SHAPE_TAGS:
            self._add_shape(element, tag, matrix, style)

    def _oriented_box(self, matrix, x: float, y: float, w: float, h: float):
        """``(center_x, center_y, width, height)`` of a transformed rectangle.

        The size is measured along the rectangle's own axes. Two opposite
        corners only describe it while it stays axis-aligned: at 45 degrees a
        square's diagonal is vertical and the box would collapse to nothing.
        """
        a, b, c, d, _, _ = matrix
        center_x, center_y = apply_matrix(matrix, x + w / 2.0, y + h / 2.0)
        return center_x, center_y, w * math.hypot(a, b), h * math.hypot(c, d)

    def _box_emu(self, box) -> Tuple[Emu, Emu, Emu, Emu]:
        center_x, center_y, w, h = box
        return (Emu(self._to_x(center_x - w / 2.0)), Emu(self._to_y(center_y - h / 2.0)),
                Emu(int(w * self.scale)), Emu(int(h * self.scale)))

    # -- images -------------------------------------------------------------
    def _add_image(self, element: ET.Element, matrix, style) -> None:
        href = (element.get("href") or element.get(f"{{{_XLINKNS}}}href")
                or element.get("xlink:href"))
        if not href or not href.startswith("data:"):
            return
        try:
            _, encoded = href.split(",", 1)
            data = base64.b64decode(encoded)
        except Exception:  # noqa: BLE001 - skip broken embedded image
            return
        width = parse_length(element.get("width"), 0.0)
        height = parse_length(element.get("height"), 0.0)
        if width <= 0 or height <= 0:
            return
        x = parse_length(element.get("x"), 0.0)
        y = parse_length(element.get("y"), 0.0)
        box = self._oriented_box(matrix, x, y, width, height)
        if box[2] < 1 or box[3] < 1:
            return
        self.count["image"] += 1
        picture = self.slide.shapes.add_picture(io.BytesIO(data), *self._box_emu(box))
        angle, flipped = matrix_rotation(matrix)
        if angle:
            picture.rotation = angle
        if flipped:
            picture._element.spPr.get_or_add_xfrm().set("flipH", "1")
        picture.name = f"图片 {self.count['image']}"

    # -- text ---------------------------------------------------------------
    def _collect_text_lines(self, element: ET.Element, base_style: Style):
        """Split a <text> into lines; a tspan with x/y/dy starts a new line.

        Nested tspans are walked recursively so inline-styled spans keep their
        text, tails and inherited styles.
        """
        base_x = parse_length(element.get("x"), 0.0)
        base_y = parse_length(element.get("y"), 0.0)
        lines: List[Dict] = []
        state: Dict[str, Optional[Dict]] = {"current": None}

        def start_line(line_x: float, line_y: float) -> Dict:
            line = {"x": line_x, "y": line_y, "runs": []}
            lines.append(line)
            state["current"] = line
            return line

        def walk(node: ET.Element, style: Style) -> None:
            if node.text and node.text.strip():
                line = state["current"] or start_line(base_x, base_y)
                line["runs"].append((node.text, style))
            for child in list(node):
                if _local(child.tag) != "tspan":
                    continue
                child_style = self._merge_style(style, child)
                previous = state["current"]
                relocates = any(child.get(attr) is not None for attr in ("x", "y", "dy"))
                if relocates or state["current"] is None:
                    anchor = previous or {"x": base_x, "y": base_y}
                    line_x = (parse_length(child.get("x"), anchor["x"])
                              if child.get("x") is not None else anchor["x"])
                    if child.get("y") is not None:
                        line_y = parse_length(child.get("y"), anchor["y"])
                    elif child.get("dy") is not None:
                        line_y = anchor["y"] + parse_length(child.get("dy"), 0.0)
                    else:
                        line_y = anchor["y"]
                    start_line(line_x, line_y)
                walk(child, child_style)
                if child.tail and child.tail.strip():
                    target = previous if (relocates and previous is not None) else state["current"]
                    if target is not None:
                        target["runs"].append((child.tail, style))
                        state["current"] = target

        walk(element, base_style)
        return lines

    def _add_text(self, element: ET.Element, matrix, style) -> None:
        lines = self._collect_text_lines(element, style)
        lines = [line for line in lines
                 if "".join(run[0] for run in line["runs"]).strip()]
        if not lines:
            return

        # Lay rotated text out in its own upright frame, then turn the whole box.
        # Mirrored text stays readable instead of being flipped.
        angle, flipped = matrix_rotation(matrix)
        if flipped:
            angle = 0.0
        if angle:
            matrix = multiply(parse_transform(f"rotate({-angle})"), matrix)

        scale = matrix_scale(matrix)
        base_size = parse_length((style.get("font-size") or "").strip(), 18.0) or 18.0
        anchor = (style.get("text-anchor") or "start").strip().lower()
        default_fill = self._resolve_fill(style.get("fill"))[0] \
            or parse_color(style.get("color")) or "000000"

        def size_of(run_style: Dict[str, str], default: float) -> float:
            value = parse_length((run_style.get("font-size") or "").strip(), 0.0)
            return value if value > 0 else default

        metrics = []
        for line in lines:
            width = 0.0
            max_size = 0.0
            for text, run_style in line["runs"]:
                font_size = size_of(run_style, base_size)
                max_size = max(max_size, font_size)
                width += estimate_text_width(text, font_size)
            ax, ay = apply_matrix(matrix, line["x"], line["y"])
            width *= scale
            max_size *= scale
            if anchor == "middle":
                left = ax - width / 2.0
            elif anchor == "end":
                left = ax - width
            else:
                left = ax
            metrics.append((line, left, ax, ay, width, max_size))
        left = min(item[1] for item in metrics)
        right = max(item[1] + item[4] for item in metrics)
        top = metrics[0][3] - metrics[0][5] * 0.92
        bottom = metrics[-1][3] + metrics[-1][5] * 0.35
        box_width = (right - left) * 1.08 + 4
        box_height = bottom - top

        center = (left - 1 + box_width / 2.0, top + box_height / 2.0)
        if angle:
            center = apply_matrix(parse_transform(f"rotate({angle})"), *center)

        self.count["text"] += 1
        textbox = self.slide.shapes.add_textbox(
            *self._box_emu((*center, box_width, box_height)))
        if angle:
            textbox.rotation = angle
        textbox.name = f"文字 {self.count['text']}"
        frame = textbox.text_frame
        frame.word_wrap = False
        frame.margin_left = frame.margin_right = 0
        frame.margin_top = frame.margin_bottom = 0
        frame.vertical_anchor = MSO_ANCHOR.TOP

        for index, (line, _left, _ax, ay, _width, _max_size) in enumerate(metrics):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            if anchor == "middle":
                paragraph.alignment = PP_ALIGN.CENTER
            elif anchor == "end":
                paragraph.alignment = PP_ALIGN.RIGHT
            else:
                paragraph.alignment = PP_ALIGN.LEFT
            paragraph.space_before = Pt(0)
            paragraph.space_after = Pt(0)
            if index > 0:
                gap_px = ay - metrics[index - 1][3]
                previous_pt = metrics[index - 1][5] * self.scale / 12700.0
                gap_pt = gap_px * self.scale / 12700.0 - previous_pt * 1.18
                if gap_pt > 0.5:
                    paragraph.space_before = Pt(round(gap_pt, 1))
            for text, run_style in line["runs"]:
                run = paragraph.add_run()
                run.text = text
                font_pt = size_of(run_style, base_size) * scale * self.scale / 12700.0
                if font_pt <= 0.5:
                    font_pt = 6.0
                run.font.size = Pt(round(font_pt, 1))
                weight = (run_style.get("font-weight") or "").strip().lower()
                run.font.bold = weight in _BOLD_WEIGHTS
                family = pick_font(run_style.get("font-family"))
                run.font.name = family
                color = (self._resolve_fill(run_style.get("fill"))[0]
                         or parse_color(run_style.get("color")) or default_fill)
                run.font.color.rgb = RGBColor.from_string(color)
                rpr = run._r.get_or_add_rPr()
                east_asian = rpr.find(qn("a:ea"))
                if east_asian is None:
                    east_asian = rpr.makeelement(qn("a:ea"), {})
                    rpr.append(east_asian)
                east_asian.set("typeface", family)
                spacing = run_style.get("letter-spacing")
                if spacing:
                    value = parse_length(spacing, 0.0) * scale * self.scale / 12700.0
                    if abs(value) > 0.01:
                        rpr.set("spc", str(int(value * 100)))

    # -- shapes -------------------------------------------------------------
    def _stroke_info(self, style: Style, matrix):
        stroke_value = style.get("stroke")
        if not stroke_value or str(stroke_value).strip().lower() == "none":
            return None, 0.0, None
        color, alpha = self._resolve_fill(stroke_value)
        if not color:
            return None, 0.0, None
        width_pt = (parse_length(style.get("stroke-width"), 1.0) * matrix_scale(matrix)
                    * self.scale / 12700.0)
        if width_pt <= 0.2:
            width_pt = 0.75
        if alpha is None and style.get("stroke-opacity") is not None:
            try:
                alpha = float(style["stroke-opacity"])
            except ValueError:
                alpha = None
        return color, width_pt, alpha

    def _add_shape(self, element: ET.Element, tag: str, matrix, style) -> None:
        fill_value = style.get("fill")
        if fill_value is None:
            # SVG's initial fill is black; only an explicit `none` disables it.
            color, grad_alpha = "000000", None
        else:
            color, grad_alpha = self._resolve_fill(fill_value)
        stroke_color, stroke_w, stroke_alpha = self._stroke_info(style, matrix)
        if color is None and stroke_color is None:
            return
        try:
            if tag == "rect":
                x = parse_length(element.get("x"), 0.0)
                y = parse_length(element.get("y"), 0.0)
                w = parse_length(element.get("width"), 0.0)
                h = parse_length(element.get("height"), 0.0)
                box = self._oriented_box(matrix, x, y, w, h)
                if box[2] <= 0 or box[3] <= 0:
                    return
                self.count["shape"] += 1
                shape = self.slide.shapes.add_shape(1, *self._box_emu(box))
                shape.rotation = matrix_rotation(matrix)[0]
                self._style_shape(shape, color, style, grad_alpha,
                                  stroke_color, stroke_w, stroke_alpha)
                shape.name = f"形状 {self.count['shape']}"
            elif tag in ("circle", "ellipse"):
                cx = parse_length(element.get("cx"), 0.0)
                cy = parse_length(element.get("cy"), 0.0)
                rx = parse_length(element.get("r") if tag == "circle" else element.get("rx"), 0.0)
                ry = parse_length(element.get("r") if tag == "circle" else element.get("ry"), 0.0)
                if rx <= 0 or ry <= 0:
                    return
                box = self._oriented_box(matrix, cx - rx, cy - ry, rx * 2, ry * 2)
                self.count["shape"] += 1
                shape = self.slide.shapes.add_shape(9, *self._box_emu(box))
                shape.rotation = matrix_rotation(matrix)[0]
                self._style_shape(shape, color, style, grad_alpha,
                                  stroke_color, stroke_w, stroke_alpha)
                shape.name = f"形状 {self.count['shape']}"
            elif tag == "line":
                if stroke_color is None:
                    return
                p1 = apply_matrix(matrix, parse_length(element.get("x1"), 0.0),
                                  parse_length(element.get("y1"), 0.0))
                p2 = apply_matrix(matrix, parse_length(element.get("x2"), 0.0),
                                  parse_length(element.get("y2"), 0.0))
                connector = self.slide.shapes.add_connector(
                    MSO_CONNECTOR.STRAIGHT,
                    Emu(self._to_x(p1[0])), Emu(self._to_y(p1[1])),
                    Emu(self._to_x(p2[0])), Emu(self._to_y(p2[1])))
                self._style_line(connector, stroke_color, stroke_w, stroke_alpha)
                self.count["shape"] += 1
                connector.name = f"形状 {self.count['shape']}"
            elif tag == "path":
                for subpath, closed in svg_path_to_subpaths(element.get("d") or ""):
                    if len(subpath) < (3 if closed else 2):
                        continue
                    points = [apply_matrix(matrix, px, py) for px, py in subpath]
                    emu_points = [(self._to_x(px), self._to_y(py)) for px, py in points]
                    freeform = self.slide.shapes.build_freeform(
                        emu_points[0][0], emu_points[0][1], scale=1.0)
                    freeform.add_line_segments(emu_points[1:], close=closed)
                    shape = freeform.convert_to_shape()
                    self._style_shape(shape, color, style, grad_alpha,
                                      stroke_color, stroke_w, stroke_alpha)
                    self.count["shape"] += 1
                    shape.name = f"形状 {self.count['shape']}"
            elif tag in ("polygon", "polyline"):
                numbers = [float(v) for v in re.findall(r"-?\d*\.?\d+", element.get("points") or "")]
                points = list(zip(numbers[0::2], numbers[1::2]))
                if len(points) < (3 if tag == "polygon" else 2):
                    return
                transformed = [apply_matrix(matrix, px, py) for px, py in points]
                emu_points = [(self._to_x(px), self._to_y(py)) for px, py in transformed]
                freeform = self.slide.shapes.build_freeform(
                    emu_points[0][0], emu_points[0][1], scale=1.0)
                freeform.add_line_segments(emu_points[1:], close=(tag == "polygon"))
                shape = freeform.convert_to_shape()
                self._style_shape(shape, color, style, grad_alpha,
                                  stroke_color, stroke_w, stroke_alpha)
                self.count["shape"] += 1
                shape.name = f"形状 {self.count['shape']}"
        except Exception:  # noqa: BLE001 - never fail the whole page on one element
            return

    @staticmethod
    def _style_line(shape, color: str, width_pt: float, alpha: Optional[float]) -> None:
        try:
            shape.line.color.rgb = RGBColor.from_string(color)
            shape.line.width = Pt(round(width_pt, 2))
        except Exception:  # noqa: BLE001
            return
        if alpha is not None and 0 <= alpha < 1:
            try:
                line_element = shape._element.spPr.find(qn("a:ln"))
                if line_element is not None:
                    solid = line_element.find(qn("a:solidFill"))
                    if solid is not None:
                        srgb = solid.find(qn("a:srgbClr"))
                        if srgb is not None:
                            srgb.append(srgb.makeelement(
                                qn("a:alpha"), {"val": str(int(alpha * 100000))}))
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _style_shape(shape, color: Optional[str], style: Style,
                     grad_alpha: Optional[float] = None,
                     stroke_color: Optional[str] = None, stroke_w: float = 0.0,
                     stroke_alpha: Optional[float] = None) -> None:
        try:
            if color:
                shape.fill.solid()
                shape.fill.fore_color.rgb = RGBColor.from_string(color)
            else:
                shape.fill.background()
        except Exception:  # noqa: BLE001
            pass
        try:
            if stroke_color and stroke_w > 0:
                LayeredSvgSlideBuilder._style_line(shape, stroke_color, stroke_w, stroke_alpha)
            else:
                shape.line.fill.background()
        except Exception:  # noqa: BLE001
            pass
        try:
            alpha = None
            if grad_alpha is not None:
                alpha = float(grad_alpha)
            else:
                opacity = style.get("opacity") or style.get("fill-opacity")
                if opacity is not None:
                    alpha = float(opacity)
            if alpha is not None and color and 0 <= alpha < 1:
                solid = shape._element.spPr.find(qn("a:solidFill"))
                if solid is not None:
                    srgb = solid.find(qn("a:srgbClr"))
                    if srgb is not None:
                        srgb.append(srgb.makeelement(
                            qn("a:alpha"), {"val": str(int(alpha * 100000))}))
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Export runtime glue
# ---------------------------------------------------------------------------
_MIME_BY_FORMAT = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}


def _image_mime(path: str, default: str = "image/png") -> str:
    try:
        with Image.open(path) as image:
            return _MIME_BY_FORMAT.get((image.format or "").upper(), default)
    except Exception:  # noqa: BLE001
        return default


def _find_cached_svg(search_dirs, key: str) -> Optional[str]:
    """Return a previously generated SVG for *key* if it is still parseable."""
    for directory in search_dirs:
        candidate = Path(directory) / f"{key}.svg"
        if not candidate.is_file():
            continue
        try:
            text = candidate.read_text(encoding="utf-8")
            ET.fromstring(text)
        except (OSError, ET.ParseError):
            continue
        return text
    return None


def _store_cached_svg(cache_dir: Optional[Path], key: str, svg_text: str) -> None:
    """Persist one validated page SVG so a retry can resume without re-calling."""
    if cache_dir is None:
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / f"{key}.svg"
        temp = target.with_name(f".{target.name}.tmp")
        temp.write_text(svg_text, encoding="utf-8")
        temp.replace(target)
    except OSError:
        pass


def run_svg_layering_export(app, image_paths: List[str], output_path: str,
                            page_texts: Optional[List[str]], emit,
                            workspace: Optional[str] = None, ancestors=()) -> dict:
    """Worker-side entry point for ``export_mode='svg_layers'``.

    Converts every page image with the configured Gemini provider and writes
    the assembled deck to *output_path*.  Returns the manifest consumed by
    ``export_runtime.tasks.publish``.  Generated SVGs are cached per (image,
    prompt) under ``<workspace>/svg_layers`` and looked up in ancestor
    workspaces first, so a resumed export reuses completed pages.
    """
    from export_runtime.checkpoints import file_hash
    from services.ai_providers import _get_model_type_provider_config, _resolve_setting
    from services.export_service import ExportError

    config = _get_model_type_provider_config("image")
    provider_format = str(config.get("format") or "").lower()
    if provider_format != "gemini":
        raise ExportError(
            "SVG 分层导出目前仅支持 Gemini 图像提供方（AI_PROVIDER_FORMAT=gemini）。",
            error_type="config", error_code="SVG_LAYERING_PROVIDER_UNSUPPORTED",
            stage="svg_layers",
            help_text="请在设置中将图片生成提供方切换为 Gemini（API Key），或改用其它导出模式。")
    api_key = config.get("api_key")
    if not api_key:
        raise ExportError(
            "SVG 分层导出需要 Gemini API Key。", error_type="config",
            error_code="SVG_LAYERING_NO_API_KEY", stage="svg_layers")
    api_base = config.get("api_base") or None
    model = (_resolve_setting("SVG_LAYERING_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL).strip()
    client = SvgLayeringClient(api_key=api_key, api_base=api_base, model=model)

    builder = LayeredSvgSlideBuilder()
    total = len(image_paths)
    texts = list(page_texts or [])
    cache_dir = Path(workspace) / "svg_layers" if workspace else None
    search_dirs = ([cache_dir] if cache_dir else []) + [
        Path(ancestor) / "svg_layers" for ancestor in (ancestors or ())]
    reused = 0
    for index, path in enumerate(image_paths):
        emit({"event": "progress", "stage": "svg_layers",
              "label": f"第 {index + 1}/{total} 页：生成分层 SVG",
              "percent": int(100 * index / max(total, 1))})
        text = texts[index] if index < len(texts) else ""
        prompt = build_svg_prompt(split_verbatim_lines(text))
        cache_key = hashlib.sha256(
            (file_hash(path) + "\n" + prompt).encode("utf-8")).hexdigest()
        svg_text = _find_cached_svg(search_dirs, cache_key)
        if svg_text is not None:
            reused += 1
        else:
            try:
                svg_text = client.generate(
                    Path(path).read_bytes(),
                    prompt=prompt,
                    aspect_ratio=nearest_aspect_ratio(*Image.open(path).size),
                    mime_type=_image_mime(path),
                )
            except SvgLayeringError as exc:
                raise ExportError(
                    f"第 {index + 1} 页 SVG 分层生成失败：{exc}",
                    error_type="service", error_code="SVG_LAYERING_FAILED",
                    stage="svg_layers") from exc
            except Exception as exc:  # noqa: BLE001 - surface as an export error
                raise ExportError(
                    f"第 {index + 1} 页 SVG 分层生成失败：{type(exc).__name__}: {exc}",
                    error_type="service", error_code="SVG_LAYERING_FAILED",
                    stage="svg_layers") from exc
        try:
            counts = builder.add_svg(svg_text)
        except ET.ParseError as exc:
            raise ExportError(
                f"第 {index + 1} 页返回的 SVG 无法解析：{exc}", error_type="service",
                error_code="SVG_LAYERING_BAD_SVG", stage="svg_layers") from exc
        if not (counts["text"] or counts["image"] or counts["shape"]):
            raise ExportError(
                f"第 {index + 1} 页的 SVG 中没有可转换的元素", error_type="service",
                error_code="SVG_LAYERING_EMPTY", stage="svg_layers")
        # Only cache pages that converted: a cached unusable SVG would make every
        # resumed export fail on this page again without asking the model.
        _store_cached_svg(cache_dir, cache_key, svg_text)

    emit({"event": "progress", "stage": "svg_layers", "label": "汇总 PPTX",
          "percent": 99})
    builder.save(str(output_path))
    return {
        "path": str(output_path),
        "sha256": file_hash(output_path),
        "pages": total,
        "warnings": [],
        "warning_details": {},
        "reused_nodes": [],
        "reused_svg_pages": reused,
    }
