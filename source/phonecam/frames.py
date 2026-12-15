"""Frame conversion: phone JPEGs and idle cards -> NV12 for the virtual camera.

The OBS Virtual Camera expects NV12 frames in BT.601 *limited* range:
a full-resolution Y plane (values 16-235) followed by one half-resolution
plane of interleaved U,V pairs (values 16-240). JPEGs carry *full*-range
YCbCr, so after decoding we rescale:

    Y' = 16 + Y * 219 / 255
    C' = 128 + (C - 128) * 224 / 255

Decoding goes straight to YCbCr (``img.draft('YCbCr', ...)``), which skips
libjpeg's YCbCr->RGB conversion and any RGB->YUV conversion of ours. The range
conversion uses integer lookup tables and the 2x2 chroma average uses Pillow's
``reduce(2)``; both run as tight C loops inside Pillow, which measured 2-3x
faster than the equivalent numpy element-wise code on the target laptop and
keeps a 1280x720 frame within the 15 ms budget. numpy is only used to hand
the planes over as one contiguous array.
"""

from __future__ import annotations

import io
import os
import textwrap
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFont

__all__ = [
    "FrameError",
    "MAX_JPEG_BYTES",
    "MAX_DIM",
    "jpeg_to_nv12",
    "image_to_nv12",
    "render_card",
    "nv12_to_rgb",
    "black_nv12",
]


class FrameError(ValueError):
    """A frame from the phone was malformed, too large or could not be decoded."""


MAX_JPEG_BYTES = 4 * 1024 * 1024
MAX_DIM = 4096

# Full-range black in YCbCr; becomes limited-range (16, 128, 128) after conversion.
_YCBCR_BLACK = (0, 128, 128)

# Y lookup table: full-range luma 0..255 -> limited-range 16..235, rounded
# half up with integer maths: 16 + floor((Y*219 + 127) / 255).
_Y_LUT = ((np.arange(256, dtype=np.int32) * 219 + 127) // 255 + 16).astype(np.uint8)
# Chroma lookup table: full-range 0..255 -> limited-range 16..240, rounded
# half up: 128 + floor(((C-128)*448 + 255) / 510)  ==  128 + round((C-128)*224/255).
_C_LUT = np.clip(128 + ((np.arange(256, dtype=np.int32) - 128) * 448 + 255) // 510,
                 16, 240).astype(np.uint8)
# The same tables as plain lists, the form Image.point() takes. For a YCbCr
# image point() wants 256 entries per band; band 0 (Y) is left unchanged in the
# chroma table because only the Cb/Cr bands of the reduced image are used.
_Y_TABLE: list[int] = _Y_LUT.tolist()
_CHROMA_TABLE: list[int] = list(range(256)) + _C_LUT.tolist() + _C_LUT.tolist()

_FONT_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
_FONT_REGULAR = os.path.join(_FONT_DIR, "segoeui.ttf")
_FONT_BOLD = os.path.join(_FONT_DIR, "segoeuib.ttf")


# --------------------------------------------------------------------- helpers
def _check_target(width: int, height: int) -> None:
    """NV12 needs even, positive dimensions (2x2 chroma blocks)."""
    if (not isinstance(width, int) or not isinstance(height, int)
            or width <= 0 or height <= 0 or width % 2 or height % 2
            or width > MAX_DIM or height > MAX_DIM):
        raise ValueError(f"Output size must be even and between 2 and {MAX_DIM} pixels, "
                         f"got {width}x{height}.")


def _fit_size(src_w: int, src_h: int, dst_w: int, dst_h: int) -> tuple[int, int]:
    """Largest even size with the source's aspect ratio that fits in dst."""
    if (src_w, src_h) == (dst_w, dst_h):
        return dst_w, dst_h
    scale = min(dst_w / src_w, dst_h / src_h)
    # Even sizes keep the picture aligned with the 2x2 chroma grid, so the
    # letterbox bars stay pure black and the picture edge does not bleed.
    w = min(dst_w, max(2, int(round(src_w * scale / 2)) * 2))
    h = min(dst_h, max(2, int(round(src_h * scale / 2)) * 2))
    return w, h


def _letterbox(img: Image.Image, width: int, height: int, fit: tuple[int, int]) -> Image.Image:
    """Resize a YCbCr image to `fit` and centre it on a black width x height canvas."""
    if img.size != fit:
        img = img.resize(fit, Image.Resampling.BILINEAR)
    if fit == (width, height):
        return img
    canvas = Image.new("YCbCr", (width, height), _YCBCR_BLACK)
    # Even offsets, again to stay on the chroma grid.
    x0 = ((width - fit[0]) // 2) & ~1
    y0 = ((height - fit[1]) // 2) & ~1
    canvas.paste(img, (x0, y0))
    return canvas


def _to_ycbcr(img: Image.Image) -> Image.Image:
    """Convert any Pillow image to full-range YCbCr (transparency becomes black)."""
    if img.mode == "YCbCr":
        return img
    has_alpha = img.mode in ("RGBA", "LA", "PA", "RGBa", "La") or (
        img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        rgba = img.convert("RGBA")
        black = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
        img = Image.alpha_composite(black, rgba).convert("RGB")
    try:
        return img.convert("YCbCr")
    except ValueError:
        # Some modes (e.g. I;16, F) have no direct path to YCbCr.
        return img.convert("RGB").convert("YCbCr")


def _ycbcr_image_to_nv12(img: Image.Image) -> np.ndarray:
    """Full-range YCbCr Pillow image (even size) -> limited-range NV12 array.

    Returns uint8 with shape (height*3//2, width): the Y plane, then the
    half-resolution plane of interleaved U,V (Cb,Cr) pairs.
    """
    width, height = img.size
    out = np.empty((height * 3 // 2, width), dtype=np.uint8)
    # Luma: one table lookup per pixel.
    out[:height] = np.asarray(img.getchannel(0).point(_Y_TABLE))
    # Chroma: reduce(2) averages every 2x2 block (rounded), then the table maps
    # Cb/Cr to limited range. Rounding twice costs at most 1 level vs. exact maths.
    _, cb, cr = img.reduce(2).point(_CHROMA_TABLE).split()
    # An "LA" image stores two bands per pixel, which serialises as Cb,Cr,Cb,Cr...
    # i.e. exactly NV12's interleaved UV row layout.
    out[height:] = np.asarray(Image.merge("LA", (cb, cr))).reshape(height // 2, width)
    return out


def _as_nv12_array(nv12: np.ndarray | bytes, width: int, height: int) -> np.ndarray:
    expected = width * height * 3 // 2
    arr = np.frombuffer(nv12, dtype=np.uint8) if not isinstance(nv12, np.ndarray) else nv12
    if arr.dtype != np.uint8 or arr.size != expected:
        raise ValueError(f"Expected {expected} bytes of NV12 for {width}x{height}, got {arr.size}.")
    return arr.reshape(height * 3 // 2, width)


# ------------------------------------------------------------------ public API
def jpeg_to_nv12(data: bytes, width: int, height: int) -> tuple[np.ndarray, int, int]:
    """Decode one JPEG from the phone into a width x height NV12 frame.

    Validates cheaply before decoding (JPEG magic, byte size, header dimensions
    1..MAX_DIM), decodes directly to YCbCr, letterboxes with black if the aspect
    ratio differs, converts to limited range and subsamples chroma 2x2.

    Returns ``(nv12, src_w, src_h)``: nv12 is uint8 with shape (height*3//2, width);
    src_w/src_h are the JPEG's own dimensions. Raises FrameError for bad input.
    """
    _check_target(width, height)
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise FrameError("A video frame must be binary JPEG data.")
    view = memoryview(data)
    if view.format != "B" or view.ndim != 1:
        try:
            view = view.cast("B")
        except TypeError as exc:  # non-contiguous buffer
            raise FrameError("A video frame must be contiguous binary data.") from exc
    size = view.nbytes
    if size < 4 or bytes(view[:2]) != b"\xff\xd8":
        raise FrameError("The frame is not a JPEG image.")
    if size > MAX_JPEG_BYTES:
        raise FrameError(f"The frame is too large ({size // 1024} KiB; the limit is "
                         f"{MAX_JPEG_BYTES // (1024 * 1024)} MiB).")

    try:
        img = Image.open(io.BytesIO(view), formats=("JPEG",))
    except Exception as exc:  # untrusted input: any parser failure is a bad frame
        raise FrameError("The frame could not be read as a JPEG image.") from exc

    try:
        with img:
            src_w, src_h = img.size
            # Reject absurd sizes using only the header, before any pixel decoding.
            if not (1 <= src_w <= MAX_DIM and 1 <= src_h <= MAX_DIM):
                raise FrameError(f"The frame size {src_w}x{src_h} is not supported "
                                 f"(1 to {MAX_DIM} pixels per side).")
            fit = _fit_size(src_w, src_h, width, height)
            # Ask libjpeg for YCbCr output (no colour conversion). Passing the
            # size we actually need also lets it decode at 1/2, 1/4 or 1/8 scale
            # when the phone sends something much larger; when the sizes match
            # (the normal case) this is exactly img.draft('YCbCr', img.size).
            img.draft("YCbCr", fit)
            img.load()
            frame = img if img.mode == "YCbCr" else _to_ycbcr(img)  # grayscale, CMYK, ...
            if frame.size != (width, height):
                frame = _letterbox(frame, width, height, fit)
            nv12 = _ycbcr_image_to_nv12(frame)
    except FrameError:
        raise
    except Exception as exc:  # truncated/corrupt data, decoder errors, ...
        raise FrameError("The frame could not be decoded.") from exc

    return nv12, src_w, src_h


def image_to_nv12(img: Image.Image, width: int, height: int) -> np.ndarray:
    """Convert any Pillow image to a width x height NV12 frame (fit + black letterbox)."""
    _check_target(width, height)
    if img.width < 1 or img.height < 1:
        raise ValueError("Image is empty.")
    ycc = _to_ycbcr(img)
    if ycc.size != (width, height):
        ycc = _letterbox(ycc, width, height, _fit_size(ycc.width, ycc.height, width, height))
    return _ycbcr_image_to_nv12(ycc)


def black_nv12(width: int, height: int) -> np.ndarray:
    """A limited-range black NV12 frame (Y=16, U=V=128)."""
    _check_target(width, height)
    out = np.empty((height * 3 // 2, width), dtype=np.uint8)
    out[:height] = 16
    out[height:] = 128
    return out


def nv12_to_rgb(nv12: np.ndarray | bytes, width: int, height: int) -> Image.Image:
    """Inverse of the conversion above (BT.601 limited range -> RGB), for tests and previews."""
    _check_target(width, height)
    arr = _as_nv12_array(nv12, width, height)
    y = (arr[:height].astype(np.float32) - 16.0) * (255.0 / 219.0)
    uv = arr[height:].reshape(height // 2, width // 2, 2).astype(np.float32) - 128.0
    uv *= 255.0 / 224.0
    # Nearest-neighbour chroma upsampling is plenty for checks and thumbnails.
    uv = uv.repeat(2, axis=0).repeat(2, axis=1)
    u, v = uv[:, :, 0], uv[:, :, 1]
    rgb = np.empty((height, width, 3), dtype=np.float32)
    rgb[:, :, 0] = y + 1.402 * v
    rgb[:, :, 1] = y - 0.344136 * u - 0.714136 * v
    rgb[:, :, 2] = y + 1.772 * u
    np.clip(np.rint(rgb, out=rgb), 0, 255, out=rgb)
    return Image.fromarray(rgb.astype(np.uint8), "RGB")


# ------------------------------------------------------------------ idle cards
_CARD_BG = (13, 24, 43)          # dark navy
_CARD_TITLE = (244, 247, 252)
_CARD_TEXT = (176, 190, 212)
_CARD_GLYPH = (226, 234, 246)
_CARD_ACCENT = (79, 140, 255)


@lru_cache(maxsize=32)
def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _FONT_BOLD if bold else _FONT_REGULAR
    for candidate in (path, _FONT_REGULAR):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow without sizeable default font
        return ImageFont.load_default()


def _camera_glyph(size: int) -> Image.Image:
    """A simple camera icon (RGBA, size x ~0.72*size), drawn 4x and downsampled for smooth edges."""
    ss = 4
    w, h = size * ss, int(size * 0.72) * ss
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    body_top = int(h * 0.18)
    # Viewfinder bump on top of the body.
    d.rounded_rectangle((int(w * 0.30), 0, int(w * 0.62), body_top + h // 10),
                        radius=max(1, h // 14), fill=_CARD_GLYPH)
    # Body.
    d.rounded_rectangle((0, body_top, w - 1, h - 1), radius=max(1, h // 7), fill=_CARD_GLYPH)
    # Lens: navy ring with an accent-coloured iris.
    cx, cy = w // 2, (body_top + h) // 2
    r_outer = int((h - body_top) * 0.36)
    r_inner = int(r_outer * 0.62)
    d.ellipse((cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer), fill=_CARD_BG + (255,))
    d.ellipse((cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner), fill=_CARD_ACCENT + (255,))
    # Small status light, top right.
    r_led = max(2, h // 22)
    lx, ly = int(w * 0.84), body_top + int(h * 0.14)
    d.ellipse((lx - r_led, ly - r_led, lx + r_led, ly + r_led), fill=_CARD_ACCENT + (255,))
    return img.resize((w // ss, h // ss), Image.Resampling.LANCZOS)


def _text_size(draw: ImageDraw.ImageDraw, text: str, font) -> tuple[int, int, int, int]:
    return tuple(int(v) for v in draw.textbbox((0, 0), text, font=font))  # type: ignore[return-value]


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    """Greedy word wrap so long lines (e.g. URLs with spaces) stay on screen."""
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    # A single word longer than the line (a long URL) is split by characters.
    result: list[str] = []
    for line in lines:
        if draw.textlength(line, font=font) <= max_width or len(line) < 2:
            result.append(line)
            continue
        approx = max(1, int(len(line) * max_width / max(1.0, draw.textlength(line, font=font))))
        result.extend(textwrap.wrap(line, approx, break_long_words=True) or [line])
    return result


def render_card(width: int, height: int, title: str, lines: list[str]) -> np.ndarray:
    """Render the idle picture shown on the virtual camera; returns NV12.

    Dark navy background, a camera glyph, a large title and smaller text lines,
    all centred. Sizes scale with the frame height so it stays readable at 640x360.
    """
    _check_target(width, height)
    img = Image.new("RGB", (width, height), _CARD_BG)
    draw = ImageDraw.Draw(img)

    title_font = _font(True, max(15, round(height * 0.065)))
    line_font = _font(False, max(13, round(height * 0.042)))
    max_text_w = int(width * 0.88)

    title_lines = _wrap(draw, title, title_font, max_text_w) if title else []
    body_lines: list[str] = []
    for line in lines:
        body_lines.extend(_wrap(draw, line, line_font, max_text_w))

    glyph = _camera_glyph(max(24, round(height * 0.15)))
    # Line heights from a reference string so every line gets the same spacing.
    title_h = _text_size(draw, "Ag", title_font)[3]
    line_h = _text_size(draw, "Ag", line_font)[3]
    title_step = round(title_h * 1.25)
    line_step = round(line_h * 1.45)
    gap_glyph = round(height * 0.05)
    gap_title = round(height * 0.035)

    total = glyph.height
    if title_lines:
        total += gap_glyph + title_step * len(title_lines)
    if body_lines:
        total += gap_title + line_step * len(body_lines)
    y = max(0, (height - total) // 2)

    img.paste(glyph, ((width - glyph.width) // 2, y), glyph)
    y += glyph.height
    if title_lines:
        y += gap_glyph
        for text in title_lines:
            left, _, right, _ = _text_size(draw, text, title_font)
            draw.text(((width - (right - left)) // 2 - left, y), text, font=title_font, fill=_CARD_TITLE)
            y += title_step
    if body_lines:
        y += gap_title
        for text in body_lines:
            left, _, right, _ = _text_size(draw, text, line_font)
            draw.text(((width - (right - left)) // 2 - left, y), text, font=line_font, fill=_CARD_TEXT)
            y += line_step

    return image_to_nv12(img, width, height)
