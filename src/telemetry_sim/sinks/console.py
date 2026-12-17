"""Terminal output with colour-coded alerts (uses ``rich``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rich.console import Console
from rich.table import Table
from rich.text import Text

from telemetry_sim.sinks.base import Sink, SinkContext
from telemetry_sim.utils import dumps, get_path

if TYPE_CHECKING:
    from telemetry_sim.alerts import ExpectedAlert
    from telemetry_sim.events import Emission
    from telemetry_sim.models import ConsoleSinkConfig

_SEVERITY_STYLE = {
    "critical": "bold white on red",
    "warning": "bold black on yellow",
    "info": "bold white on blue",
}
MAX_SUMMARY_SIGNALS = 7


def _format_value(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, list | dict):
        return dumps(value)
    return str(value)


class ConsoleSink(Sink):
    name = "console"

    def __init__(self, config: ConsoleSinkConfig, console: Console | None = None) -> None:
        self.config = config
        self.console = console or Console(highlight=False, soft_wrap=True)
        self._count = 0
        self._ctx: SinkContext | None = None

    async def open(self, ctx: SinkContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self.console.rule(Text(f" {ctx.title} | run {ctx.run_id} ", style="bold cyan"))
        self.console.print(
            Text(
                f"domain={ctx.domain} devices={cfg.devices} limit={cfg.limit} period={cfg.period}s "
                f"total={cfg.total_payloads} seed={ctx.seed} sinks={','.join(s.type for s in cfg.sinks)}",
                style="dim",
            )
        )

    async def write(self, emission: Emission) -> None:
        self._count += 1
        cfg = self.config
        if cfg.alerts_only or (self._count - 1) % cfg.every:
            return
        header = Text.assemble(
            (f"{(emission.timestamp or '')[11:19]} ", "dim"),
            (f"{emission.device_id} ", "bold cyan"),
            (f"#{emission.seq:<5}", "magenta"),
        )
        chaos = (
            Text(" " + " ".join(f"[{flag}]" for flag in emission.chaos), style="yellow")
            if emission.chaos
            else Text()
        )
        if cfg.format == "pretty":
            self.console.print(Text.assemble(header, chaos))
            self.console.print_json(dumps(emission.payload))
            return
        if cfg.format == "json":
            body = Text(dumps(emission.payload))
        else:
            aliases = self._ctx.signal_aliases if self._ctx else {}
            pairs = [
                f"{alias}={_format_value(get_path(emission.payload, path, None))}"
                for alias, path in list(aliases.items())[:MAX_SUMMARY_SIGNALS]
            ]
            body = Text("  ".join(pairs) if pairs else dumps(emission.payload))
        self.console.print(Text.assemble(header, " ", body, chaos))

    async def write_alert(self, alert: ExpectedAlert) -> None:
        if not self.config.show_alerts:
            return
        self.console.print(
            Text.assemble(
                (" ALERT ", _SEVERITY_STYLE.get(alert.severity, "bold")),
                (f" {alert.severity.upper():<8} ", "bold"),
                (alert.rule_id, "bold red"),
                (f"  device={alert.device_id} seq={alert.seq}  ", "white"),
                (alert.message, "red"),
            )
        )

    async def close(self, summary: dict[str, Any] | None = None) -> None:
        if not summary:
            return
        table = Table(title=f"Run {summary.get('run_id')} - {summary.get('status')}", show_header=False)
        table.add_column("metric", style="bold")
        table.add_column("value")
        stats = summary.get("stats", {})
        for key in (
            "generated",
            "emitted",
            "dropped",
            "duplicated",
            "reordered",
            "nulled",
            "spiked",
            "alerts",
        ):
            table.add_row(key, str(stats.get(key, 0)))
        table.add_row("elapsed_s", str(summary.get("elapsed_s")))
        table.add_row("throughput_per_s", str(summary.get("throughput_per_s")))
        for rule_id, count in (stats.get("alerts_by_rule") or {}).items():
            table.add_row(f"alert {rule_id}", str(count))
        for path in summary.get("files", []):
            table.add_row("file", str(path))
        if summary.get("error"):
            table.add_row("error", Text(str(summary["error"]), style="red"))
        self.console.print(table)

    def describe(self) -> dict[str, Any]:
        return {"type": self.name, "format": self.config.format, "printed": self._count}
