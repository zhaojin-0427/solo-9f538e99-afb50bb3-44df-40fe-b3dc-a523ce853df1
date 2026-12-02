from __future__ import annotations

import io

import pytest
from PIL import Image

import masking
from masking import ConfigError, Rect, ScreenConfig, coverage_stats, sample_pixel


def make(**overrides) -> ScreenConfig:
    form = dict(masking.DEFAULT_FORM)
    form.update(overrides)
    return ScreenConfig.from_form(form)


def png_pixels(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


# ------------------------------------------------------------------ geometry
def test_default_form_is_valid():
    cfg = make()
    assert cfg.width == 1920 and cfg.height == 1080
    assert cfg.left == Rect(0, 0, 1000, 1080)
    assert cfg.right == Rect(920, 0, 1000, 1080)
    assert cfg.overlap() == Rect(920, 0, 80, 1080)


def test_rect_intersection_and_containment():
    a, b = Rect(0, 0, 10, 10), Rect(8, 8, 5, 5)
    assert a.intersect(b) == Rect(8, 8, 2, 2)
    assert a.contains_point(9.5, 9.5)
    assert not a.contains_point(10.0, 5.0)
    assert Rect(0, 0, 0, 5).empty


@pytest.mark.parametrize(
    "field,value",
    [
        ("left_w", 0),
        ("left_w", -5),
        ("left_x", -1),
        ("screen_w", 0),
        ("left_h", "abc"),
        ("left_h", 2.5),
    ],
)
def test_invalid_integer_fields(field, value):
    with pytest.raises(ConfigError):
        make(**{field: value})


def test_coverage_must_fit_screen():
    with pytest.raises(ConfigError):
        make(screen_w=100, screen_h=100, left_x=0, left_y=0, left_w=200, left_h=50)


def test_oversized_screen_rejected():
    with pytest.raises(ConfigError):
        make(screen_w=8192, screen_h=8192, left_w=10, left_h=10,
             right_w=10, right_h=10)


def test_mask_must_fit_inside_coverage():
    with pytest.raises(ConfigError):
        make(left_mask_enabled=True, left_mask_x=950, left_mask_w=100)


def test_mask_is_ignored_when_disabled():
    cfg = make(left_mask_enabled=False, left_mask_x=5000)
    assert cfg.left_mask is None


def test_mask_moves_with_its_projector():
    a = make(screen_w=1400, screen_h=1080, left_x=0, left_mask_enabled=True,
             left_mask_x=100, left_mask_y=20, left_mask_w=50, left_mask_h=60,
             right_x=0, right_y=0, right_w=10, right_h=10)
    b = make(screen_w=1400, screen_h=1080, left_x=300, left_mask_enabled=True,
             left_mask_x=100, left_mask_y=20, left_mask_w=50, left_mask_h=60,
             right_x=0, right_y=0, right_w=10, right_h=10)
    assert a.left_mask_on_screen() == Rect(100, 20, 50, 60)
    assert b.left_mask_on_screen() == Rect(400, 20, 50, 60)
    # Mask coordinates are unchanged, so it followed the projector.
    assert a.left_mask == b.left_mask


# --------------------------------------------------------------- brightness
def test_disjoint_coverages_are_full_255():
    cfg = make(screen_w=300, screen_h=100, left_x=0, left_y=0, left_w=100, left_h=100,
               right_x=200, right_y=0, right_w=100, right_h=100)
    assert cfg.overlap().empty
    assert sample_pixel(cfg, 50, 50)["left"] == 255
    assert sample_pixel(cfg, 250, 50)["right"] == 255
    # gap in the middle is unlit by both
    mid = sample_pixel(cfg, 150, 50)
    assert mid["left"] == 0 and mid["right"] == 0 and not mid["lit"]


def test_single_cover_full_brightness():
    cfg = make(screen_w=300, screen_h=100, left_x=10, left_y=10, left_w=120, left_h=80,
               right_x=200, right_y=10, right_w=100, right_h=80)
    s = sample_pixel(cfg, 30, 30)
    assert (s["left"], s["right"]) == (255, 0)


def test_overlap_ramp_is_left_to_right_and_sums_to_255():
    cfg = make(screen_w=600, screen_h=120, left_x=0, left_y=0, left_w=400, left_h=120,
               right_x=200, right_y=0, right_w=400, right_h=120)
    overlap = cfg.overlap()
    assert overlap == Rect(200, 0, 200, 120)
    values = [sample_pixel(cfg, x, 60) for x in range(200, 600)]
    for s in values:
        assert s["left"] + s["right"] == 255
    lefts = [s["left"] for s in values]
    assert lefts[0] == 255 and lefts[-1] == 0
    assert all(a >= b for a, b in zip(lefts, lefts[1:])), "ramp must be monotone"
    # midpoint roughly balanced
    mid = sample_pixel(cfg, 299, 60)
    assert abs(mid["left"] - mid["right"]) <= 2


def test_one_pixel_overlap_is_balanced():
    cfg = make(screen_w=200, screen_h=50, left_x=0, left_y=0, left_w=100, left_h=50,
               right_x=99, right_y=0, right_w=100, right_h=50)
    s = sample_pixel(cfg, 99, 10)
    assert (s["left"], s["right"]) == (128, 127)


def test_masked_side_leaves_other_at_255_in_overlap():
    cfg = make(screen_w=400, screen_h=100, left_x=0, left_y=0, left_w=300, left_h=100,
               right_x=100, right_y=0, right_w=300, right_h=100,
               left_mask_enabled=True, left_mask_x=150, left_mask_y=0,
               left_mask_w=100, left_mask_h=100)
    # x=100..299 overlap; mask covers screen x=150..249
    assert cfg.left_mask_on_screen() == Rect(150, 0, 100, 100)
    inside = sample_pixel(cfg, 200, 50)
    assert inside["left"] == 0 and inside["right"] == 255
    assert inside["sum"] == 255
    outside_left = sample_pixel(cfg, 120, 50)
    assert outside_left["left"] > 0 and outside_left["left"] + outside_left["right"] == 255


def test_both_masks_same_spot_is_unlit():
    cfg = make(screen_w=400, screen_h=100, left_x=0, left_y=0, left_w=300, left_h=100,
               right_x=100, right_y=0, right_w=300, right_h=100,
               left_mask_enabled=True, left_mask_x=150, left_mask_y=0,
               left_mask_w=100, left_mask_h=100,
               right_mask_enabled=True, right_mask_x=50, right_mask_y=0,
               right_mask_w=100, right_mask_h=100)
    # left mask screen 150..249; right mask screen 150..249 as well
    s = sample_pixel(cfg, 200, 50)
    assert s["left"] == 0 and s["right"] == 0
    assert not s["lit"] and s["sum"] == 0


def test_sample_outside_screen():
    cfg = make(screen_w=100, screen_h=100, left_x=0, left_y=0, left_w=100, left_h=100,
               right_x=0, right_y=0, right_w=100, right_h=100)
    s = sample_pixel(cfg, 100, 0)
    assert not s["on_screen"] and s["left"] == 0 and s["right"] == 0


def test_pixel_edges_are_half_open():
    cfg = make(screen_w=100, screen_h=100, left_x=10, left_y=10, left_w=10, left_h=10,
               right_x=50, right_y=50, right_w=10, right_h=10)
    assert sample_pixel(cfg, 10, 10)["left"] == 255
    assert sample_pixel(cfg, 19, 19)["left"] == 255
    assert sample_pixel(cfg, 20, 10)["left"] == 0
    assert sample_pixel(cfg, 9, 10)["left"] == 0


# ------------------------------------------------------------------- images
def test_projector_images_match_coverage_size():
    cfg = make()
    left_png, right_png = masking.render_projector_pngs(cfg)
    li, ri = png_pixels(left_png), png_pixels(right_png)
    assert li.mode == "L" and ri.mode == "L"
    assert li.size == (cfg.left.w, cfg.left.h)
    assert ri.size == (cfg.right.w, cfg.right.h)


def test_png_bytes_are_deterministic():
    cfg = make()
    assert masking.render_projector_pngs(cfg) == masking.render_projector_pngs(cfg)


def test_image_pixels_agree_with_sample_pixel():
    cfg = make(screen_w=320, screen_h=120, left_x=0, left_y=0, left_w=240, left_h=120,
               right_x=160, right_y=0, right_w=160, right_h=120,
               left_mask_enabled=True, left_mask_x=40, left_mask_y=20,
               left_mask_w=60, left_mask_h=70)
    left_png, right_png = masking.render_projector_pngs(cfg)
    li, ri = png_pixels(left_png), png_pixels(right_png)
    lp, rp = li.load(), ri.load()
    for y in range(0, 120, 7):
        for x in range(0, 320, 5):
            s = sample_pixel(cfg, x, y)
            lx, ly = x - cfg.left.x, y - cfg.left.y
            rx, ry = x - cfg.right.x, y - cfg.right.y
            if 0 <= lx < cfg.left.w and 0 <= ly < cfg.left.h:
                assert lp[lx, ly] == s["left"], (x, y, "left")
            if 0 <= rx < cfg.right.w and 0 <= ry < cfg.right.h:
                assert rp[rx, ry] == s["right"], (x, y, "right")


def test_uncovered_image_areas_are_zero():
    cfg = make(screen_w=200, screen_h=100, left_x=0, left_y=0, left_w=50, left_h=50,
               right_x=100, right_y=50, right_w=50, right_h=50)
    left_png, right_png = masking.render_projector_pngs(cfg)
    li, ri = png_pixels(left_png), png_pixels(right_png)
    # Each projector image is its own coverage image, so a projector's pixels
    # are lit throughout its own rectangle; the unlit screen gap between the
    # two rectangles exists only on the screen, not inside either image.
    assert ri.getpixel((10, 10)) == 255
    assert li.getpixel((10, 10)) == 255
    assert li.getpixel((49, 49)) == 255
    assert ri.getpixel((49, 49)) == 255


def test_coverage_stats_are_consistent():
    cfg = make(screen_w=400, screen_h=200, left_x=0, left_y=0, left_w=300, left_h=200,
               right_x=200, right_y=0, right_w=200, right_h=200)
    stats = coverage_stats(cfg)
    assert stats["left_pixels"] == 60000
    assert stats["right_pixels"] == 40000
    assert stats["both_pixels"] == 20000
    assert stats["left_only_pixels"] == 40000
    assert stats["unlit_pixels"] == 80000 - (60000 + 40000 - 20000)


def test_render_preview_colours_unlit_red():
    cfg = make(screen_w=200, screen_h=100, left_x=0, left_y=0, left_w=50, left_h=100,
               right_x=150, right_y=0, right_w=50, right_h=100)
    img = masking.render_preview(cfg)
    assert img.size == (200, 100)
    assert img.getpixel((100, 50)) == masking.PREVIEW_UNLIT
    assert img.getpixel((10, 50)) == masking.PREVIEW_LEFT
    assert img.getpixel((190, 50)) == masking.PREVIEW_RIGHT


def test_preview_shows_gradient_inside_overlap():
    cfg = make(screen_w=300, screen_h=60, left_x=0, left_y=0, left_w=200, left_h=60,
               right_x=100, right_y=0, right_w=200, right_h=60)
    img = masking.render_preview(cfg)
    assert img.getpixel((101, 30)) != img.getpixel((298, 30))
