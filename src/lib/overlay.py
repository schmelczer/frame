"""Text overlay rendering for the e-ink frame.

Paints aliased white-on-black-stroke text into the dithered palette index
array; black/white survive Atkinson dithering so edges stay crisp on e-ink.
"""

import os
from datetime import date

import numpy as np
from dates import anniversary_years
from PIL import Image, ImageDraw, ImageFont

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)

PALETTE_BLACK = 0
PALETTE_WHITE = 1


def _load_font(size: int) -> ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def format_date_caption(captured: date | None, *, is_memory: bool) -> str | None:
    if captured is None:
        return None
    today = date.today()
    years = anniversary_years(captured, today) if is_memory else None
    if years is None:
        return f"{captured:%B} {captured.day}, {captured:%Y}"
    exact = (captured.month, captured.day) == (today.month, today.day)
    prefix = "On this day" if exact else "Around this day"
    return f"{prefix} {years} year{'s' if years != 1 else ''} ago"


def format_location(asset: dict) -> str | None:
    """Most specific location available from EXIF."""
    exif = asset.get("exifInfo") or {}
    return exif.get("city") or exif.get("state") or exif.get("country") or None


def _fit_label(text: str | None, font: ImageFont.ImageFont, width: int) -> str | None:
    if not text or font.getlength(text) <= width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.getlength(text[:mid] + "…") <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


def render_text_into_indices(
    indices: np.ndarray, left_text: str | None, right_text: str | None, orientation: int = 0
) -> None:
    """Paint white-on-black-stroke text into a (height, width) palette-index array.

    Text is laid out viewer-bottom-left/right, then rotated by `orientation`
    so labels land at the viewer's bottom regardless of frame mounting.
    """
    font_size, margin, stroke_width = 20, 18, 2
    buffer_h, buffer_w = indices.shape
    if orientation in (90, 270):
        view_w, view_h = buffer_h, buffer_w
    else:
        view_w, view_h = buffer_w, buffer_h

    fill_layer = Image.new("L", (view_w, view_h), 0)
    full_layer = Image.new("L", (view_w, view_h), 0)
    fill_draw = ImageDraw.Draw(fill_layer)
    full_draw = ImageDraw.Draw(full_layer)
    font = _load_font(font_size)
    available = view_w - 2 * (margin + stroke_width)
    left_text = _fit_label(left_text, font, available)
    right_text = _fit_label(right_text, font, available)
    baseline = view_h - margin

    if left_text:
        pos = (margin, baseline)
        fill_draw.text(pos, left_text, font=font, fill=255, anchor="lb")
        full_draw.text(
            pos,
            left_text,
            font=font,
            fill=255,
            anchor="lb",
            stroke_width=stroke_width,
            stroke_fill=255,
        )

    if right_text:
        if (
            left_text
            and font.getlength(left_text) + font.getlength(right_text) > view_w - 3 * margin
        ):
            baseline -= font_size + 2 * stroke_width + 4
        pos = (view_w - margin, baseline)
        fill_draw.text(pos, right_text, font=font, fill=255, anchor="rb")
        full_draw.text(
            pos,
            right_text,
            font=font,
            fill=255,
            anchor="rb",
            stroke_width=stroke_width,
            stroke_fill=255,
        )

    if orientation:
        fill_layer = fill_layer.rotate(orientation, expand=True)
        full_layer = full_layer.rotate(orientation, expand=True)

    fill_mask = np.asarray(fill_layer) >= 128
    stroke_mask = (np.asarray(full_layer) >= 128) & ~fill_mask
    indices[stroke_mask] = PALETTE_BLACK
    indices[fill_mask] = PALETTE_WHITE
