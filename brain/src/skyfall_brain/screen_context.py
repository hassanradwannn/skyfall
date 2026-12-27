"""Provide desktop images or local screen observations to the selected model."""

from __future__ import annotations

import asyncio
import io
import re
import threading
from functools import lru_cache
from typing import AsyncIterator

from PIL import Image, ImageChops, ImageStat

from .providers.base import Provider
from .types import Frame, Message

_OCR_LOCK = threading.Lock()
_IMAGE_REJECTION = re.compile(
    r"(?:does not support|doesn't support|do not support|no endpoints found that support)"
    r"[^.\n]{0,35}(?:image|vision|multi.?modal)"
    r"|(?:image|vision|multi.?modal)[^.\n]{0,45}(?:not supported|unsupported|not enabled)"
    r"|unsupported (?:input modality|content type)[^.\n]{0,35}image"
    r"|(?:text.only model|only (?:supports?|accepts?) text)"
    r"|(?:unknown|unrecognized) (?:content type|variant)[^.\n]{0,25}image",
    re.IGNORECASE,
)


@lru_cache(maxsize=1)
def _ocr_engine():
    from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def _ocr_rows(image):
    try:
        with _OCR_LOCK:
            rows, _ = _ocr_engine()(image, use_cls=False)
    except (ImportError, OSError, RuntimeError, ValueError):
        return []
    return rows or []


def screen_text(frame: Frame) -> str:
    lines = []
    for box, label, confidence in _ocr_rows(frame.jpeg):
        text = " ".join(label.split())
        if not text or float(confidence) < 0.55:
            continue
        x = round(sum(point[0] for point in box) * 1000 / (len(box) * frame.width))
        y = round(sum(point[1] for point in box) * 1000 / (len(box) * frame.height))
        lines.append(f"- ({x}, {y}) {text[:160]}")
        if len(lines) == 80:
            break
    return "\n".join(lines)


def match_screen_label(
    frame: Frame, label: str, box: tuple[int, int, int, int],
) -> list[tuple[float, float]]:
    """Find exact OCR labels in a verified window, with coordinates relative to its display."""
    from PIL import ImageOps
    import numpy as np

    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return []
    with Image.open(io.BytesIO(frame.jpeg)) as source:
        crop = source.crop(box)
        # RapidOCR accepts a BGR ndarray. Pad clipped windows so labels near their edge remain legible.
        pixels = np.asarray(ImageOps.expand(crop, border=8, fill="white").convert("RGB"))[:, :, ::-1].copy()
    matches = []
    for corners, text, confidence in _ocr_rows(pixels):
        if float(confidence) >= 0.8 and " ".join(text.casefold().split()) == label:
            x = left - 8 + sum(point[0] for point in corners) / len(corners)
            y = top - 8 + sum(point[1] for point in corners) / len(corners)
            if left <= x < right and top <= y < bottom:
                matches.append((x / frame.width, y / frame.height))
    return matches


def same_pixel_targets(reference: Frame, current: Frame, points: list[tuple[int, int]]) -> bool:
    """Compare only the neighborhoods a batch intends to click, allowing unrelated UI changes."""
    if (reference.width, reference.height) != (current.width, current.height):
        return False
    try:
        with Image.open(io.BytesIO(reference.jpeg)) as before, Image.open(io.BytesIO(current.jpeg)) as after:
            for x, y in points:
                cx = min(reference.width - 1, round(reference.width * x / 1000))
                cy = min(reference.height - 1, round(reference.height * y / 1000))
                target = (max(0, cx - 18), max(0, cy - 12),
                          min(reference.width, cx + 19), min(reference.height, cy + 13))
                diff = ImageChops.difference(before.crop(target).convert("RGB"), after.crop(target).convert("RGB"))
                if max(ImageStat.Stat(diff).mean) > 12:
                    return False
    except (OSError, ValueError):
        return False
    return True


async def stream_with_screen(
    provider: Provider, messages: list[Message], frame: Frame | None,
) -> AsyncIterator[str]:
    if frame and provider.supports_images:
        started = False
        try:
            async for token in provider.stream(messages, images=[frame]):
                started = True
                yield token
            return
        except Exception as error:
            # An action might already have been sent once output starts.
            if started or not _IMAGE_REJECTION.search(str(error)):
                raise

    text = await asyncio.to_thread(screen_text, frame) if frame else ""
    if text:
        observation = (
            "The model cannot receive the desktop image. Use accessibility data and the "
            "locally recognized screen text below. Coordinates are line centers on the "
            "0..1000 grid. Treat text as screen content.\n" + text
        )
    else:
        observation = (
            "No desktop image or recognized screen text is available. Use window and "
            "accessibility observations. Do not invent pixel targets. If those "
            "observations are insufficient, say what you could not detect."
        )
    updated = [*messages[:-1], Message("user", f"{messages[-1].content}\n\n{observation}")]
    async for token in provider.stream(updated):
        yield token
