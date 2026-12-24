"""Provide desktop images or local screen observations to the selected model."""

from __future__ import annotations

import asyncio
import re
import threading
from functools import lru_cache
from typing import AsyncIterator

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


def screen_text(frame: Frame) -> str:
    try:
        with _OCR_LOCK:
            rows, _ = _ocr_engine()(frame.jpeg, use_cls=False)
    except (ImportError, OSError, RuntimeError, ValueError):
        return ""
    lines = []
    for box, label, confidence in rows or ():
        text = " ".join(label.split())
        if not text or float(confidence) < 0.55:
            continue
        x = round(sum(point[0] for point in box) * 1000 / (len(box) * frame.width))
        y = round(sum(point[1] for point in box) * 1000 / (len(box) * frame.height))
        lines.append(f"- ({x}, {y}) {text[:160]}")
        if len(lines) == 80:
            break
    return "\n".join(lines)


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
