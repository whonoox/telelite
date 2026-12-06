"""Message photos, shrunk for feature-phone screens and slow connections:
for the browser UI (a fixed bubble size) and for API clients that ask for
their own box and byte budget (the NooxShell phone app, which decodes a
baseline JPEG itself and can only hold so many bytes in one reply)."""

import io

from PIL import Image

from .telegram_client import download_message_photo

MAX_WIDTH_PX = 160
MAX_HEIGHT_PX = 200
JPEG_QUALITY = 60

# Qualities tried, best first, when a photo must fit a byte budget; below
# the last one JPEG mush costs more than a smaller picture, so the picture
# shrinks instead.
_QUALITIES = (70, 60, 50, 42, 35, 28)
_SHRINK = 0.8
_MIN_SIDE_PX = 16


def _jpeg(img, quality):
    out = io.BytesIO()
    # Baseline (not progressive) with 4:2:0 chroma: the smallest output, and
    # what small decoders such as TJpgDec take. optimize = Huffman tables
    # fitted to this image, a few percent smaller, still baseline. No EXIF
    # or ICC data is written.
    img.save(out, format="JPEG", quality=quality, optimize=True, subsampling="4:2:0")
    return out.getvalue()


def fit_jpeg(raw, max_w, max_h, max_bytes=None):
    """`raw` image bytes as a baseline JPEG no bigger than max_w x max_h
    (aspect kept, never enlarged) and, if max_bytes is given, no longer than
    that: the best quality that fits, then a smaller picture if even the
    lowest quality doesn't. Returns None if nothing fits."""
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((max_w, max_h), Image.LANCZOS)
    if max_bytes is None:
        return _jpeg(img, JPEG_QUALITY)
    while True:
        for quality in _QUALITIES:
            data = _jpeg(img, quality)
            if len(data) <= max_bytes:
                return data
        w, h = int(img.width * _SHRINK), int(img.height * _SHRINK)
        if min(w, h) < _MIN_SIDE_PX:
            return None
        img = img.resize((w, h), Image.LANCZOS)


def message_photo_jpeg(session_string, chat_id, message_id):
    """JPEG bytes of the message's photo for the browser UI, or None if it
    has none."""
    raw = download_message_photo(session_string, chat_id, message_id)
    if raw is None:
        return None
    return fit_jpeg(raw, MAX_WIDTH_PX, MAX_HEIGHT_PX)


def message_photo_fitted(session_string, chat_id, message_id, max_w, max_h, max_bytes):
    """The message's photo fitted to a client's box and byte budget (see
    fit_jpeg). Fetches the smallest size Telegram has that still covers the
    box, so a small box costs a small download. None if the message has no
    photo or it can't be made to fit."""
    raw = download_message_photo(session_string, chat_id, message_id, min_px=max(max_w, max_h))
    if raw is None:
        return None
    return fit_jpeg(raw, max_w, max_h, max_bytes)
