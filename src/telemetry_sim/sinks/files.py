"""File sinks: flattened CSV (spreadsheet/pandas friendly) and JSON Lines."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from telemetry_sim.sinks.base import Sink, SinkContext
from telemetry_sim.utils import dumps, flatten, is_scalar

if TYPE_CHECKING:
    from telemetry_sim.alerts import ExpectedAlert
    from telemetry_sim.events import Emission
    from telemetry_sim.models import CsvSinkConfig, JsonlSinkConfig

FLUSH_EVERY = 1000
META_COLUMNS = ["_device_id", "_seq", "_timestamp", "_chaos"]
ALERT_COLUMNS = [
    "alert_key",
    "rule_id",
    "severity",
    "device_id",
    "device_index",
    "seq",
    "timestamp",
    "message_id",
    "field",
    "value",
    "threshold",
    "message",
]


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    return value if is_scalar(value) else dumps(value)


class CsvSink(Sink):
    """Columns come from the first payload; unexpected later fields land in ``_extra``."""

    name = "csv"

    def __init__(self, config: CsvSinkConfig) -> None:
        self.config = config
        self.path: Path | None = None
        self.alerts_path: Path | None = None
        self._fh: IO[str] | None = None
        self._alerts_fh: IO[str] | None = None
        self._writer: csv.DictWriter | None = None
        self._alerts_writer: csv.DictWriter | None = None
        self._known: set[str] = set()
        self.rows = 0
        self.alert_rows = 0

    async def open(self, ctx: SinkContext) -> None:
        ctx.output_dir.mkdir(parents=True, exist_ok=True)
        self.path = ctx.output_dir / self.config.filename
        self._fh = self.path.open("w", newline="", encoding="utf-8")
        if self.config.alerts_filename:
            self.alerts_path = ctx.output_dir / self.config.alerts_filename
            self._alerts_fh = self.alerts_path.open("w", newline="", encoding="utf-8")
            self._alerts_writer = csv.DictWriter(
                self._alerts_fh,
                fieldnames=ALERT_COLUMNS,
                extrasaction="ignore",
                delimiter=self.config.delimiter,
            )
            self._alerts_writer.writeheader()

    async def write(self, emission: Emission) -> None:
        assert self._fh is not None
        row = flatten(emission.payload)
        if self._writer is None:
            columns = META_COLUMNS + list(row) + ["_extra"]
            self._known = set(row)
            self._writer = csv.DictWriter(
                self._fh,
                fieldnames=columns,
                restval="",
                extrasaction="ignore",
                delimiter=self.config.delimiter,
            )
            self._writer.writeheader()
        out = {key: _cell(value) for key, value in row.items() if key in self._known}
        extra = {key: value for key, value in row.items() if key not in self._known}
        out.update(
            _device_id=emission.device_id,
            _seq=emission.seq,
            _timestamp=emission.timestamp or "",
            _chaos="|".join(emission.chaos),
        )
        if extra:
            out["_extra"] = dumps(extra)
        self._writer.writerow(out)
        self.rows += 1
        if self.rows % FLUSH_EVERY == 0:
            self._fh.flush()

    async def write_alert(self, alert: ExpectedAlert) -> None:
        if self._alerts_writer is None:
            return
        self._alerts_writer.writerow({key: _cell(value) for key, value in alert.to_dict().items()})
        self.alert_rows += 1

    async def close(self, summary: dict[str, Any] | None = None) -> None:
        for handle in (self._fh, self._alerts_fh):
            if handle is not None and not handle.closed:
                handle.close()

    def describe(self) -> dict[str, Any]:
        return {"type": self.name, "rows": self.rows, "alert_rows": self.alert_rows, "file": str(self.path)}

    def files(self) -> list[Path]:
        return [p for p in (self.path, self.alerts_path) if p is not None]


class JsonlSink(Sink):
    name = "jsonl"

    def __init__(self, config: JsonlSinkConfig) -> None:
        self.config = config
        self.path: Path | None = None
        self._fh: IO[str] | None = None
        self.lines = 0

    async def open(self, ctx: SinkContext) -> None:
        ctx.output_dir.mkdir(parents=True, exist_ok=True)
        self.path = ctx.output_dir / self.config.filename
        self._fh = self.path.open("w", encoding="utf-8")

    async def write(self, emission: Emission) -> None:
        assert self._fh is not None
        document = emission.envelope() if self.config.envelope else emission.payload
        self._fh.write(dumps(document) + "\n")
        self.lines += 1
        if self.lines % FLUSH_EVERY == 0:
            self._fh.flush()

    async def close(self, summary: dict[str, Any] | None = None) -> None:
        if self._fh is not None and not self._fh.closed:
            self._fh.close()

    def describe(self) -> dict[str, Any]:
        return {"type": self.name, "lines": self.lines, "file": str(self.path)}

    def files(self) -> list[Path]:
        return [self.path] if self.path else []
