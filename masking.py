"""Geometry and image generation for the dual-projector masking tool.

Coordinate model
----------------
Everything is expressed in whole screen pixels.  The screen is
``screen_w x screen_h``.  Each projector covers one axis-aligned rectangle on
the screen.  A projector's own output image is exactly the size of that
rectangle ("coverage size"), and its optional mask rectangle is given in the
projector's *own* image coordinates (origin at the coverage rectangle's
top-left).  That is why the mask moves with the projector whenever the
coverage rectangle moves.

Brightness model (8-bit grey, evaluated at pixel centres ``x + .5, y + .5``)
--------------------------------------------------------------------------
* covered by neither projector (or blanked on every projector that covers it)
  -> both images are 0 there;
* covered by exactly one active projector -> that image is 255;
* covered by both active projectors -> horizontal cross-fade across the
  overlap.  With ``t = (x - overlap_left) / (overlap_width - 1)`` measured
  between the leftmost and rightmost pixel centres,
  ``left = round(255 * (1 - t))`` and ``right = 255 - left``.  Every such
  pixel therefore has ``left + right == 255``, full left at the overlap's
  left edge and full right at its right edge.  A one-pixel overlap is
  balanced at 128/127.

A pixel blanked by a projector's mask is 0 in that projector's image even if
the other projector also covers it.  The other projector then behaves as the
only active one and outputs 255.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass

from PIL import Image, ImageDraw

MAX_DIM = 8192
MAX_SCREEN_PIXELS = 16_777_216  # e.g. 4096 x 4096
MIN_DIM = 1

PREVIEW_UNLIT = (214, 40, 57)
PREVIEW_LEFT = (38, 99, 235)
PREVIEW_RIGHT = (245, 158, 11)

DEFAULT_FORM = {
    "screen_w": 1920,
    "screen_h": 1080,
    "left_x": 0,
    "left_y": 0,
    "left_w": 1000,
    "left_h": 1080,
    "right_x": 920,
    "right_y": 0,
    "right_w": 1000,
    "right_h": 1080,
    "left_mask_enabled": False,
    "left_mask_x": 200,
    "left_mask_y": 150,
    "left_mask_w": 300,
    "left_mask_h": 400,
    "right_mask_enabled": False,
    "right_mask_x": 200,
    "right_mask_y": 150,
    "right_mask_w": 300,
    "right_mask_h": 400,
    "title": "",
}


class ConfigError(ValueError):
    """Raised for invalid user-supplied geometry."""


def _int_field(data: dict, key: str, label: str, lo: int, hi: int) -> int:
    raw = data.get(key)
    if raw is None or isinstance(raw, bool):
        raise ConfigError(f"{label}必须是整数")
    if isinstance(raw, float):
        if not raw.is_integer():
            raise ConfigError(f"{label}必须是整数")
        raw = int(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ConfigError(f"{label}不能为空")
        try:
            raw = int(text, 10)
        except ValueError:
            try:
                value = float(text)
            except ValueError:
                raise ConfigError(f"{label}必须是整数") from None
            if not value.is_integer():
                raise ConfigError(f"{label}必须是整数")
            raw = int(value)
    if not isinstance(raw, int):
        raise ConfigError(f"{label}必须是整数")
    if raw < lo or raw > hi:
        raise ConfigError(f"{label}必须在 {lo}..{hi} 之间")
    return raw


def _bool_field(data: dict, key: str) -> bool:
    raw = data.get(key)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "on", "yes", "是"}
    return False


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h

    @property
    def empty(self) -> bool:
        return self.w <= 0 or self.h <= 0

    @property
    def area(self) -> int:
        return self.w * self.h if not self.empty else 0

    def intersect(self, other: "Rect") -> "Rect":
        x1 = max(self.x, other.x)
        y1 = max(self.y, other.y)
        x2 = min(self.x2, other.x2)
        y2 = min(self.y2, other.y2)
        return Rect(x1, y1, max(0, x2 - x1), max(0, y2 - y1))

    def contains_point(self, px: float, py: float) -> bool:
        """Half-open test against pixel-coordinate space."""
        return self.x <= px < self.x2 and self.y <= py < self.y2

    def to_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


def _parse_rect(data: dict, prefix: str, label: str) -> Rect:
    x = _int_field(data, f"{prefix}_x", f"{label}的 X", 0, MAX_DIM)
    y = _int_field(data, f"{prefix}_y", f"{label}的 Y", 0, MAX_DIM)
    w = _int_field(data, f"{prefix}_w", f"{label}的宽", MIN_DIM, MAX_DIM)
    h = _int_field(data, f"{prefix}_h", f"{label}的高", MIN_DIM, MAX_DIM)
    if x + w > MAX_DIM or y + h > MAX_DIM:
        raise ConfigError(f"{label}超出最大坐标范围 {MAX_DIM}")
    return Rect(x, y, w, h)


@dataclass(frozen=True)
class ScreenConfig:
    width: int
    height: int
    left: Rect
    right: Rect
    left_mask: Rect | None
    right_mask: Rect | None
    title: str

    @staticmethod
    def from_form(data: dict) -> "ScreenConfig":
        if not isinstance(data, dict):
            raise ConfigError("配置必须是 JSON 对象")
        width = _int_field(data, "screen_w", "幕面宽", MIN_DIM, MAX_DIM)
        height = _int_field(data, "screen_h", "幕面高", MIN_DIM, MAX_DIM)
        if width * height > MAX_SCREEN_PIXELS:
            raise ConfigError(
                f"幕面总像素不能超过 {MAX_SCREEN_PIXELS}（当前 {width * height}）"
            )
        left = _parse_rect(data, "left", "左机覆盖区")
        right = _parse_rect(data, "right", "右机覆盖区")
        for name, rect in (("左机覆盖区", left), ("右机覆盖区", right)):
            if rect.x2 > width or rect.y2 > height:
                raise ConfigError(f"{name}必须完全位于幕面内")

        left_mask = None
        if _bool_field(data, "left_mask_enabled"):
            left_mask = _parse_rect(data, "left_mask", "左机遮挡区")
            if left_mask.x2 > left.w or left_mask.y2 > left.h:
                raise ConfigError("左机遮挡区必须完全位于左机覆盖区内")
        right_mask = None
        if _bool_field(data, "right_mask_enabled"):
            right_mask = _parse_rect(data, "right_mask", "右机遮挡区")
            if right_mask.x2 > right.w or right_mask.y2 > right.h:
                raise ConfigError("右机遮挡区必须完全位于右机覆盖区内")

        title = str(data.get("title", "") or "").strip()[:120]
        return ScreenConfig(width, height, left, right, left_mask, right_mask, title)

    def to_form(self) -> dict:
        """Serialisable form used by editor, draft and snapshot."""
        lm = self.left_mask or _clamp_mask(self.left, 200, 150, 300, 400)
        rm = self.right_mask or _clamp_mask(self.right, 200, 150, 300, 400)
        return {
            "screen_w": self.width,
            "screen_h": self.height,
            "left_x": self.left.x,
            "left_y": self.left.y,
            "left_w": self.left.w,
            "left_h": self.left.h,
            "right_x": self.right.x,
            "right_y": self.right.y,
            "right_w": self.right.w,
            "right_h": self.right.h,
            "left_mask_enabled": self.left_mask is not None,
            "left_mask_x": lm.x,
            "left_mask_y": lm.y,
            "left_mask_w": lm.w,
            "left_mask_h": lm.h,
            "right_mask_enabled": self.right_mask is not None,
            "right_mask_x": rm.x,
            "right_mask_y": rm.y,
            "right_mask_w": rm.w,
            "right_mask_h": rm.h,
            "title": self.title,
        }

    def to_dict(self) -> dict:
        return self.to_form()

    def overlap(self) -> Rect:
        return self.left.intersect(self.right)

    def left_mask_on_screen(self) -> Rect | None:
        return mask_on_screen(self.left, self.left_mask)

    def right_mask_on_screen(self) -> Rect | None:
        return mask_on_screen(self.right, self.right_mask)


def _clamp_mask(cover: Rect, x: int, y: int, w: int, h: int) -> Rect:
    w = max(1, min(w, cover.w))
    h = max(1, min(h, cover.h))
    x = max(0, min(x, cover.w - w))
    y = max(0, min(y, cover.h - h))
    return Rect(x, y, w, h)


def mask_on_screen(cover: Rect, mask: Rect | None) -> Rect | None:
    """Mask coordinates are 1:1 with the projector's coverage image."""
    if mask is None:
        return None
    region = mask.intersect(Rect(0, 0, cover.w, cover.h))
    if region.empty:
        return None
    return Rect(cover.x + region.x, cover.y + region.y, region.w, region.h)


def left_level(screen_x: int, overlap: Rect) -> int:
    """Left projector's grey at a screen column inside the overlap.

    ``t`` runs from 0 at the overlap's leftmost pixel centre to 1 at its
    rightmost pixel centre, so the ramp reaches full left at the left edge and
    full right at the right edge.  A one-pixel-wide overlap is balanced
    (128 / 127); the pair always sums to 255.
    """
    if overlap.w <= 1:
        return 128
    t = (screen_x - overlap.x) / (overlap.w - 1)
    t = min(1.0, max(0.0, t))
    return int(math.floor(255.0 * (1.0 - t) + 0.5))


def _rect_subtract(a: Rect, b: Rect | None) -> list[Rect]:
    """Decompose ``a`` into at most four rectangles that avoid ``b``."""
    if b is None:
        return [a] if not a.empty else []
    inter = a.intersect(b)
    if inter.empty:
        return [a] if not a.empty else []
    parts = [
        Rect(a.x, a.y, a.w, inter.y - a.y),
        Rect(a.x, inter.y2, a.w, a.y2 - inter.y2),
        Rect(a.x, inter.y, inter.x - a.x, inter.h),
        Rect(inter.x2, inter.y, a.x2 - inter.x2, inter.h),
    ]
    return [p for p in parts if not p.empty]


def _draw_screen_rect(
    draw: ImageDraw.ImageDraw, rect: Rect, origin: Rect, fill: int | tuple
) -> None:
    if rect.empty:
        return
    draw.rectangle(
        (
            rect.x - origin.x,
            rect.y - origin.y,
            rect.x2 - 1 - origin.x,
            rect.y2 - 1 - origin.y,
        ),
        fill=fill,
    )


def _grey_strip(overlap: Rect, side: str) -> Image.Image:
    row = bytes(
        left_level(x, overlap)
        if side == "left"
        else 255 - left_level(x, overlap)
        for x in range(overlap.x, overlap.x2)
    )
    strip = Image.frombytes("L", (overlap.w, 1), row)
    return strip.resize((overlap.w, overlap.h), Image.Resampling.NEAREST)


def _paste_overlap(img: Image.Image, overlap: Rect, origin: Rect, side: str) -> None:
    if overlap.empty:
        return
    img.paste(
        _grey_strip(overlap, side), (overlap.x - origin.x, overlap.y - origin.y)
    )


def render_left(cfg: ScreenConfig) -> Image.Image:
    """Grey image the left projector should display, size = left coverage."""
    cover = cfg.left
    img = Image.new("L", (cover.w, cover.h), 0)
    draw = ImageDraw.Draw(img)

    for part in _rect_subtract(cover, cfg.right):
        _draw_screen_rect(draw, part, cover, 255)

    _paste_overlap(img, cfg.overlap(), cover, "left")

    # Right projector blanked here: left is the only light, so full 255.
    r_mask = cfg.right_mask_on_screen()
    if r_mask is not None:
        region = r_mask.intersect(cover)
        if not region.empty:
            _draw_screen_rect(draw, region, cover, 255)

    # Finally blank the left projector's own mask (wins over everything).
    l_mask = cfg.left_mask_on_screen()
    if l_mask is not None:
        _draw_screen_rect(draw, l_mask, cover, 0)

    return img


def render_right(cfg: ScreenConfig) -> Image.Image:
    """Grey image the right projector should display, size = right coverage."""
    cover = cfg.right
    img = Image.new("L", (cover.w, cover.h), 0)
    draw = ImageDraw.Draw(img)

    for part in _rect_subtract(cover, cfg.left):
        _draw_screen_rect(draw, part, cover, 255)

    _paste_overlap(img, cfg.overlap(), cover, "right")

    # Left projector blanked here: right is the only light, so full 255.
    l_mask = cfg.left_mask_on_screen()
    if l_mask is not None:
        region = l_mask.intersect(cover)
        if not region.empty:
            _draw_screen_rect(draw, region, cover, 255)

    # Finally blank the right projector's own mask.
    r_mask = cfg.right_mask_on_screen()
    if r_mask is not None:
        _draw_screen_rect(draw, r_mask, cover, 0)

    return img


def image_to_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=6)
    return buf.getvalue()


def render_projector_pngs(cfg: ScreenConfig) -> tuple[bytes, bytes]:
    return image_to_png(render_left(cfg)), image_to_png(render_right(cfg))


def _preview_gradient(overlap: Rect) -> Image.Image:
    buf = bytearray(overlap.w * 3)
    for i, x in enumerate(range(overlap.x, overlap.x2)):
        lv = left_level(x, overlap)
        rv = 255 - lv
        for c in range(3):
            buf[i * 3 + c] = int(
                round((PREVIEW_LEFT[c] * lv + PREVIEW_RIGHT[c] * rv) / 255.0)
            )
    strip = Image.frombytes("RGB", (overlap.w, 1), bytes(buf))
    return strip.resize((overlap.w, overlap.h), Image.Resampling.NEAREST)


def _paint_lit_by_other(
    draw: ImageDraw.ImageDraw,
    area: Rect,
    other_cover: Rect,
    other_mask: Rect | None,
    screen: Rect,
    colour: tuple,
) -> None:
    region = area.intersect(other_cover)
    if region.empty:
        return
    for part in _rect_subtract(region, other_mask):
        _draw_screen_rect(draw, part, screen, colour)


def render_preview(cfg: ScreenConfig) -> Image.Image:
    """Colour diagnostic preview at screen resolution.

    Red = neither projector produces light (outside both coverages, or
    blanked by masks).  Blue = left only.  Amber = right only.  The overlap
    cross-fades blue -> amber, mirroring the grey ramp that is issued.
    """
    img = Image.new("RGB", (cfg.width, cfg.height), PREVIEW_UNLIT)
    draw = ImageDraw.Draw(img)
    screen = Rect(0, 0, cfg.width, cfg.height)

    _draw_screen_rect(draw, cfg.left, screen, PREVIEW_LEFT)
    _draw_screen_rect(draw, cfg.right, screen, PREVIEW_RIGHT)

    overlap = cfg.overlap()
    if not overlap.empty:
        img.paste(_preview_gradient(overlap), (overlap.x, overlap.y))

    l_mask = cfg.left_mask_on_screen()
    r_mask = cfg.right_mask_on_screen()

    # A masked projector contributes nothing there.
    if l_mask is not None:
        _draw_screen_rect(draw, l_mask, screen, PREVIEW_UNLIT)
    if r_mask is not None:
        _draw_screen_rect(draw, r_mask, screen, PREVIEW_UNLIT)

    # But the *other* projector may still light that area at full output.
    if l_mask is not None:
        _paint_lit_by_other(draw, l_mask, cfg.right, r_mask, screen, PREVIEW_RIGHT)
    if r_mask is not None:
        _paint_lit_by_other(draw, r_mask, cfg.left, l_mask, screen, PREVIEW_LEFT)

    line = max(1, round(min(cfg.width, cfg.height) / 400))
    for rect, colour in ((cfg.left, (255, 255, 255)), (cfg.right, (255, 255, 255))):
        draw.rectangle(
            (rect.x, rect.y, rect.x2 - 1, rect.y2 - 1), outline=colour, width=line
        )
    for mask in (l_mask, r_mask):
        if mask is not None:
            draw.rectangle(
                (mask.x, mask.y, mask.x2 - 1, mask.y2 - 1),
                outline=(20, 20, 20),
                width=line,
            )
    return img


def preview_png(cfg: ScreenConfig) -> bytes:
    return image_to_png(render_preview(cfg))


def _lit_rects(cover: Rect, mask: Rect | None) -> list[Rect]:
    return _rect_subtract(cover, mask_on_screen(cover, mask))


def _area(rects: list[Rect]) -> int:
    return sum(r.area for r in rects)


def coverage_stats(cfg: ScreenConfig) -> dict:
    """Pixel counts for the preview legend, computed analytically."""
    l_lit = _lit_rects(cfg.left, cfg.left_mask)
    r_lit = _lit_rects(cfg.right, cfg.right_mask)
    both = sum(
        a.intersect(b).area for a in l_lit for b in r_lit
    )
    left_area = _area(l_lit)
    right_area = _area(r_lit)
    total = cfg.width * cfg.height
    union = left_area + right_area - both
    return {
        "screen_pixels": total,
        "left_pixels": left_area,
        "right_pixels": right_area,
        "both_pixels": both,
        "left_only_pixels": left_area - both,
        "right_only_pixels": right_area - both,
        "unlit_pixels": total - union,
        "overlap": cfg.overlap().to_dict(),
    }


def sample_pixel(cfg: ScreenConfig, x: int, y: int) -> dict:
    """Return both grey levels for one screen pixel (using its centre)."""
    if x < 0 or y < 0 or x >= cfg.width or y >= cfg.height:
        return {
            "x": x,
            "y": y,
            "left": 0,
            "right": 0,
            "sum": 0,
            "on_screen": False,
            "lit": False,
            "left_covered": False,
            "right_covered": False,
            "left_masked": False,
            "right_masked": False,
        }

    px, py = x + 0.5, y + 0.5
    l_mask = cfg.left_mask_on_screen()
    r_mask = cfg.right_mask_on_screen()
    l_masked = l_mask is not None and l_mask.contains_point(px, py)
    r_masked = r_mask is not None and r_mask.contains_point(px, py)
    l_active = cfg.left.contains_point(px, py) and not l_masked
    r_active = cfg.right.contains_point(px, py) and not r_masked

    if l_active and r_active:
        lv = left_level(x, cfg.overlap())
        rv = 255 - lv
    else:
        lv = 255 if l_active else 0
        rv = 255 if r_active else 0

    return {
        "x": x,
        "y": y,
        "left": lv,
        "right": rv,
        "sum": lv + rv,
        "on_screen": True,
        "lit": lv > 0 or rv > 0,
        "left_covered": cfg.left.contains_point(px, py),
        "right_covered": cfg.right.contains_point(px, py),
        "left_masked": l_masked,
        "right_masked": r_masked,
    }
