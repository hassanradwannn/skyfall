"""Six-clock latency profiler inspired by Freefall: tracks observe, transport,
inference, dispatch, app_response, and feedback timings per action."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class ActionClock:
    task_id: str
    command: str
    provider: str
    tier: int = 2  # 0=instant, 1=ax, 2=planner, 3=live
    started_at: float = field(default_factory=time.monotonic)
    observe_ms: float = 0.0
    transport_ms: float = 0.0
    inference_ms: float = 0.0
    dispatch_ms: float = 0.0
    app_response_ms: float = 0.0
    feedback_ms: float = 0.0

    @property
    def total_ms(self) -> float:
        return round((time.monotonic() - self.started_at) * 1000.0, 2)

    def to_payload(self) -> dict:
        d = asdict(self)
        d.pop("started_at", None)
        d["total_ms"] = self.total_ms
        return d

    def append_jsonl(self, log_path: Path) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(self.to_payload()) + "\n")
