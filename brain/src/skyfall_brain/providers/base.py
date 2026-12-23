"""Universal provider contract shared across all Skyfall planners.

Every provider yields plain-text deltas as soon as tokens arrive so the brain
executes DSL lines and streams speech bubbles with zero buffering delay.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol, Sequence, runtime_checkable

from ..types import Frame, Message, ToolSpec

_KEY_PATTERNS = re.compile(r"(sk-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,}|or-[A-Za-z0-9_-]{12,})")


def redact_secrets(text: str) -> str:
    return _KEY_PATTERNS.sub("[REDACTED_KEY]", text)


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(redact_secrets(message))
        self.status = status


class Delta(str):
    offset: int
    attempt: int

    def __new__(cls, text: str, offset: int = 0, attempt: int = 0) -> Delta:
        d = super().__new__(cls, text)
        d.offset = offset
        d.attempt = attempt
        return d


@dataclass
class StreamTiming:
    request_start: float = field(default_factory=time.monotonic)
    headers_at: float | None = None
    first_token_at: float | None = None
    done_at: float | None = None

    def mark_headers(self) -> None:
        if self.headers_at is None:
            self.headers_at = time.monotonic()

    def mark_token(self) -> None:
        if self.first_token_at is None:
            self.first_token_at = time.monotonic()

    def mark_done(self) -> None:
        self.done_at = time.monotonic()

    @property
    def transport_ms(self) -> float:
        if self.headers_at is None:
            return 0.0
        return round((self.headers_at - self.request_start) * 1000.0, 2)

    @property
    def ttft_ms(self) -> float:
        if self.first_token_at is None:
            return 0.0
        return round((self.first_token_at - self.request_start) * 1000.0, 2)


@runtime_checkable
class Provider(Protocol):
    name: str
    supports_images: bool
    supports_audio_in: bool
    timing: StreamTiming

    def stream(
        self,
        messages: Sequence[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]: ...
