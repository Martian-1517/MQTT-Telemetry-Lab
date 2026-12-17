"""Runtime event objects passed from the engine to sinks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class Emission:
    """One payload delivered to the sinks (a duplicate delivery is a separate emission)."""

    run_id: str
    device_id: str
    device_index: int
    seq: int
    timestamp: str | None
    payload: dict[str, Any]
    chaos: tuple[str, ...] = ()
    duplicate: bool = False

    def envelope(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "device_id": self.device_id,
            "device_index": self.device_index,
            "seq": self.seq,
            "timestamp": self.timestamp,
            "chaos": list(self.chaos),
            "duplicate": self.duplicate,
            "payload": self.payload,
        }
