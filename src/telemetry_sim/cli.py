"""Command line interface: ``telemetry-sim <command>`` (or ``python -m telemetry_sim``)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from telemetry_sim import __version__
from telemetry_sim.alerts import ExpectedAlert
from telemetry_sim.builder import CompiledSchema, SchemaError
from telemetry_sim.contract import build_contract, describe_fields
from telemetry_sim.engine import RunStatus, SimulationRun
from telemetry_sim.generators import format_validation_error
from telemetry_sim.models import RunConfig
from telemetry_sim.opendata.opensky import (
    DEFAULT_BBOX,
    DEFAULT_FILENAME,
    OpenSkyError,
    fetch_opensky_profiles,
)
from telemetry_sim.registry import (
    NotFoundError,
    ScenarioRegistry,
    SchemaRegistry,
    describe_error,
    load_schema_file,
)
from telemetry_sim.runs import LimitExceededError, RunManager
from telemetry_sim.settings import Settings, get_settings
from telemetry_sim.utils import dumps
from telemetry_sim.verify import VerifyRequest, verify_alerts

console = Console(highlight=False)
err_console = Console(stderr=True, highlight=False)


# ----------------------------------------------------------------------------- helpers
def _run_async(coro: Coroutine[Any, Any, int]) -> int:
    """Run a coroutine on a loop every sink supports (aiomqtt needs a selector loop on Windows)."""
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    try:
        import uvloop  # type: ignore[import-not-found]

        return asyncio.run(coro, loop_factory=uvloop.new_event_loop)
    except ImportError:
        return asyncio.run(coro)


def _manager(settings: Settings) -> RunManager:
    schemas = SchemaRegistry(settings.schemas_dir).load()
    for name, error in schemas.errors.items():
        err_console.print(f"[yellow]schema {name} skipped:[/] {error}")
    scenarios = ScenarioRegistry(settings.scenarios_dir).load(schemas)
    for name, error in scenarios.errors.items():
        err_console.print(f"[yellow]scenario {name} skipped:[/] {error}")
    return RunManager(settings, schemas, scenarios)


def _parse_value(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _parse_overrides(set_items: list[str], const_items: list[str]) -> dict[str, Any]:
    """``--set coolant_temp.mode=inc --set coolant_temp.step=2.5 --const Vehicle.OBD.DTCList='["P0217"]'``"""
    overrides: dict[str, Any] = {}
    for item in set_items:
        key, sep, value = item.partition("=")
        target, dot, param = key.rpartition(".")
        if not sep or not dot or not target or not param:
            raise ValueError(f"--set expects FIELD.PARAM=VALUE (e.g. coolant_temp.mode=inc), got {item!r}")
        entry = overrides.setdefault(target, {})
        if not isinstance(entry, dict):
            raise ValueError(f"{target!r} is set with both --set and --const")
        entry[param] = _parse_value(value)
    for item in const_items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"--const expects FIELD=VALUE, got {item!r}")
        overrides[key] = _parse_value(value)
    return overrides


def _parse_sink(text: str) -> dict[str, Any]:
    kind, _, arg = text.partition("=")
    if kind == "webhook":
        if not arg:
            raise ValueError("use --sink webhook=http://host:port/path")
        return {"type": "webhook", "url": arg}
    if kind == "mqtt":
        sink: dict[str, Any] = {"type": "mqtt"}
        if arg:
            host, _, port = arg.partition(":")
            sink["host"] = host
            if port:
                sink["port"] = int(port)
        return sink
    if kind in ("console", "csv", "jsonl", "memory"):
        return {"type": kind}
    raise ValueError(
        f"unknown sink {text!r}; use console, csv, jsonl, memory, webhook=URL or mqtt[=host:port]"
    )


def _parse_chaos(items: list[str]) -> dict[str, Any]:
    chaos: dict[str, Any] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"--chaos expects KEY=VALUE (e.g. drop=0.05), got {item!r}")
        if key in ("drop", "duplicate", "out_of_order", "null", "spike"):
            key = f"{key}_rate"
        chaos[key] = _parse_value(value)
    return chaos


def _apply_console_options(sinks: list[dict[str, Any]], args: argparse.Namespace) -> None:
    for sink in sinks:
        if sink.get("type") == "console":
            if getattr(args, "format", None):
                sink["format"] = args.format
            if getattr(args, "every", None):
                sink["every"] = args.every


def _config_from_args(args: argparse.Namespace) -> RunConfig:
    data: dict[str, Any] = {}
    if args.config:
        data = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.domain:
        data["domain"] = args.domain
    for name in ("limit", "period", "devices", "jitter", "seed", "tick", "clock", "ramp_up", "name"):
        value = getattr(args, name, None)
        if value is not None:
            data[name] = value
    if args.sink:
        data["sinks"] = [_parse_sink(item) for item in args.sink]
    sinks = data.get("sinks") or [{"type": "console"}]
    data["sinks"] = [{"type": s} if isinstance(s, str) else s for s in sinks]
    _apply_console_options(data["sinks"], args)
    overrides = _parse_overrides(args.set or [], args.const or [])
    if overrides:
        data["overrides"] = {**data.get("overrides", {}), **overrides}
    if args.chaos:
        data["chaos"] = {**data.get("chaos", {}), **_parse_chaos(args.chaos)}
    if args.profiles_file:
        data["profiles_file"] = args.profiles_file
    if args.no_artifacts:
        data["save_artifacts"] = False
    return RunConfig.model_validate(data)


async def _await_run(run: SimulationRun) -> None:
    try:
        await run.wait()
    except asyncio.CancelledError:
        err_console.print("[yellow]Interrupted - stopping the run and flushing sinks...[/]")
        run.request_stop()
        await run.wait(15)
        raise


def _print_outcome(run: SimulationRun) -> None:
    style = {"completed": "green", "cancelled": "yellow", "failed": "red"}.get(run.status.value, "white")
    console.print(
        f"[{style}]Run {run.run_id} {run.status.value}[/]  ({run.stats.generated} generated, "
        f"{run.stats.alerts} expected alerts, {run.elapsed_s}s)"
    )
    if run.error:
        console.print(f"[red]{run.error}[/]")
    if run.config.save_artifacts or any(sink.files() for sink in run.sinks):
        console.print(f"Output: {run.output_dir}")


# ---------------------------------------------------------------------------- commands
def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    if args.reload:
        uvicorn.run(
            "telemetry_sim.api.app:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            reload=True,
            log_level=settings.log_level.lower(),
        )
        return 0
    from telemetry_sim.api.app import create_app

    config = uvicorn.Config(
        create_app(settings), host=args.host, port=args.port, log_level=settings.log_level.lower()
    )
    console.print(
        f"[bold cyan]MQTT Telemetry Lab[/] v{__version__} -> http://{args.host}:{args.port}/docs "
        f"(dashboard: http://{args.host}:{args.port}/dashboard)"
    )

    async def serve() -> int:
        await uvicorn.Server(config).serve()
        return 0

    try:
        return _run_async(serve())
    except KeyboardInterrupt:
        return 0


def cmd_schemas(args: argparse.Namespace, settings: Settings) -> int:
    registry = SchemaRegistry(settings.schemas_dir).load()
    table = Table(title=f"Domain schemas ({settings.schemas_dir})")
    for column in ("domain", "title", "standard", "alerts"):
        table.add_column(column)
    for schema in registry.all():
        standard = schema.standards[0].name if schema.standards else ""
        table.add_row(schema.domain, schema.title, standard, ", ".join(rule.id for rule in schema.alerts))
    console.print(table)
    for name, error in registry.errors.items():
        err_console.print(f"[red]{name}: {error}[/]")
    return 0 if not registry.errors else 1


def cmd_show(args: argparse.Namespace, settings: Settings) -> int:
    registry = SchemaRegistry(settings.schemas_dir).load()
    schema = registry.get(args.domain)
    console.print(f"[bold]{schema.title}[/] ({schema.domain} v{schema.version})\n{schema.description}\n")
    for standard in schema.standards:
        console.print(f"  - {standard.name}  [dim]{standard.url or ''}[/]")
    table = Table(title="Generated fields (use the alias or path with --set / overrides)")
    for column in ("path", "alias", "generator", "mode", "unit"):
        table.add_column(column)
    for entry in describe_fields(CompiledSchema(schema)):
        table.add_row(
            entry.get("path", f"(variable) {entry.get('variable')}"),
            entry.get("alias") or "",
            entry["generator"],
            str(entry.get("mode", "")),
            entry.get("unit") or "",
        )
    console.print(table)
    rules = Table(title="Alert rules")
    for column in ("id", "severity", "description"):
        rules.add_column(column)
    for rule in schema.alerts:
        rules.add_row(rule.id, rule.severity, rule.description)
    console.print(rules)
    return 0


def cmd_sample(args: argparse.Namespace, settings: Settings) -> int:
    manager = _manager(settings)
    config = RunConfig(domain=args.domain, limit=args.count, devices=args.devices, seed=args.seed)
    result = _run_async(_preview(manager, config))
    return result


async def _preview(manager: RunManager, config: RunConfig) -> int:
    result = await manager.preview(config)
    for item in result["payloads"]:
        console.print_json(dumps(item["payload"]))
    for alert in result["expected_alerts"]:
        console.print(
            f"[red]ALERT[/] {alert['rule_id']} device={alert['device_id']} seq={alert['seq']}: "
            f"{alert['message']}"
        )
    return 0


def cmd_contract(args: argparse.Namespace, settings: Settings) -> int:
    manager = _manager(settings)

    async def build() -> dict[str, Any]:
        schema = manager.schemas.get(args.domain)
        devices = max(1, min(3, len(schema.profiles)))
        preview = await manager.preview(RunConfig(domain=args.domain, limit=20, devices=devices, seed=1))
        return build_contract(CompiledSchema(schema), [item["payload"] for item in preview["payloads"]])

    contract: dict[str, Any] = {}

    async def main() -> int:
        contract.update(await build())
        return 0

    _run_async(main())
    text = dumps(contract, pretty=True)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        console.print(f"JSON Schema written to {args.output}")
    else:
        console.print_json(text)
    return 0


def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    config = _config_from_args(args)
    manager = _manager(settings)

    async def main() -> int:
        run = await manager.start(config)
        await _await_run(run)
        _print_outcome(run)
        return 0 if run.status == RunStatus.COMPLETED else 1

    return _run_async(main())


def cmd_scenarios(args: argparse.Namespace, settings: Settings) -> int:
    manager = _manager(settings)
    table = Table(title=f"Scenarios ({settings.scenarios_dir})")
    for column in ("name", "domain", "title", "expects"):
        table.add_column(column)
    for scenario in manager.scenarios.all():
        expects = ", ".join(e.rule_id for e in scenario.expect) or (
            "no alerts" if scenario.exclusive else "-"
        )
        table.add_row(scenario.name, scenario.domain, scenario.title, expects)
    console.print(table)
    return 0


def cmd_scenario(args: argparse.Namespace, settings: Settings) -> int:
    manager = _manager(settings)
    names = manager.scenarios.names() if args.all else [args.name]
    if not args.all and not args.name:
        raise ValueError("give a scenario name or --all")
    patch: dict[str, Any] = {}
    if args.fast or args.all:
        patch["period"] = 0
    if args.sink:
        patch["sinks"] = [_parse_sink(item) for item in args.sink]
    elif args.quiet or args.all:
        patch["sinks"] = [{"type": "memory"}]
        patch["save_artifacts"] = False

    async def main() -> int:
        results = []
        for name in names:
            run = await manager.start_scenario(name, patch)
            await _await_run(run)
            check = run.scenario_check or {"passed": False, "expectations": []}
            results.append((name, run, check))
            if not args.all:
                _print_outcome(run)
        table = Table(title="Scenario results")
        for column in ("scenario", "status", "verdict", "alerts", "details"):
            table.add_column(column)
        for name, run, check in results:
            details = "; ".join(
                f"{e['rule_id']}: {e['observed']}{'' if e['ok'] else ' (!)'}"
                for e in check.get("expectations", [])
            ) or ("no alerts expected" if not run.expected_alerts else "")
            if check.get("unexpected_alerts"):
                details += f"; {len(check['unexpected_alerts'])} unexpected alert(s)"
            verdict = "[green]PASS[/]" if check.get("passed") else "[red]FAIL[/]"
            table.add_row(name, run.status.value, verdict, str(run.stats.alerts), details)
        console.print(table)
        return 0 if all(check.get("passed") for _, _, check in results) else 2

    return _run_async(main())


def _load_expected(path: Path) -> list[ExpectedAlert]:
    alerts = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            data = json.loads(line)
            data.pop("alert_key", None)
            alerts.append(ExpectedAlert(**data))
    return alerts


def cmd_verify(args: argparse.Namespace, settings: Settings) -> int:
    expected = _load_expected(Path(args.expected))
    reported = json.loads(Path(args.reported).read_text(encoding="utf-8"))
    if isinstance(reported, list):
        reported = {"reported": reported}
    reported.setdefault("seq_tolerance", args.seq_tolerance)
    report = verify_alerts(expected, VerifyRequest.model_validate(reported))
    style = "green" if report["passed"] else "red"
    console.print(
        f"[bold {style}]{report['verdict']}[/]  expected={report['expected']} reported={report['reported']} "
        f"matched={report['matched']} missed={report['missed']} unexpected={report['unexpected']} "
        f"precision={report['precision']} recall={report['recall']} f1={report['f1']}"
    )
    if args.json:
        console.print_json(dumps(report))
    return 0 if report["passed"] else 1


def cmd_validate(args: argparse.Namespace, settings: Settings) -> int:
    failures = 0
    for file in args.files:
        try:
            schema = load_schema_file(Path(file))
            compiled = CompiledSchema(schema)
            console.print(
                f"[green]OK[/] {file}: {schema.domain} - {len(list(compiled.leaves()))} fields, "
                f"{len(compiled.rules)} alert rules"
            )
        except (OSError, json.JSONDecodeError, ValidationError, SchemaError) as exc:
            failures += 1
            console.print(f"[red]INVALID[/] {file}: {describe_error(exc)}")
    return 1 if failures else 0


def cmd_fetch_opensky(args: argparse.Namespace, settings: Settings) -> int:
    bbox = None if args.world else tuple(float(v) for v in args.bbox.split(","))

    async def main() -> int:
        result = await fetch_opensky_profiles(
            settings.profiles_dir,
            bbox=bbox,  # type: ignore[arg-type]
            limit=args.limit,
            filename=args.filename,
            client_id=settings.opensky_client_id,
            client_secret=settings.opensky_client_secret,
        )
        table = Table(
            title=f"Live aircraft from OpenSky ({result['count']} of {result['aircraft_in_response']})"
        )
        for column in ("icao24", "callsign", "country", "lat", "lon", "alt m", "m/s"):
            table.add_column(column)
        for p in result["profiles"]:
            table.add_row(
                p["icao24"],
                p["callsign"],
                p["origin_country"],
                str(p["latitude"]),
                str(p["longitude"]),
                str(p["baro_altitude"]),
                str(p["velocity"]),
            )
        console.print(table)
        console.print(
            f"Saved to {result['saved_to']}\nNext: telemetry-sim run flight --profiles-file "
            f"{result['profiles_file']} --devices {result['count']}"
        )
        return 0

    return _run_async(main())


# ------------------------------------------------------------------------------ parser
def _add_run_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, help="payloads per device (default 10)")
    parser.add_argument("--period", type=float, help="seconds between payloads; 0 = burst (default 1)")
    parser.add_argument("--devices", type=int, help="number of simulated devices (default 1)")
    parser.add_argument("--jitter", type=float, help="random +/- fraction of the period (0-1)")
    parser.add_argument("--ramp-up", dest="ramp_up", type=float, help="seconds to stagger device starts")
    parser.add_argument("--seed", type=int, help="seed for reproducible data")
    parser.add_argument("--tick", type=float, help="simulated seconds per payload")
    parser.add_argument("--clock", choices=["simulated", "realtime"])
    parser.add_argument("--name", help="label for the run")
    parser.add_argument(
        "--sink", action="append", help="console | csv | jsonl | memory | webhook=URL | mqtt[=host:port]"
    )
    parser.add_argument(
        "--set",
        action="append",
        metavar="FIELD.PARAM=VALUE",
        help="override a generator parameter, e.g. coolant_temp.mode=inc coolant_temp.step=2.5",
    )
    parser.add_argument(
        "--const", action="append", metavar="FIELD=VALUE", help="pin a field to a constant value"
    )
    parser.add_argument(
        "--chaos", action="append", metavar="KEY=VALUE", help="e.g. drop=0.05 duplicate=0.02 spike=0.01"
    )
    parser.add_argument(
        "--profiles-file", dest="profiles_file", help="device profiles file in data/profiles/"
    )
    parser.add_argument("--config", help="JSON file with a full run config (CLI flags override it)")
    parser.add_argument("--format", choices=["summary", "json", "pretty"], help="console output format")
    parser.add_argument("--every", type=int, help="print every Nth payload on the console")
    parser.add_argument(
        "--no-artifacts", dest="no_artifacts", action="store_true", help="skip manifest/expected alerts"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="telemetry-sim",
        description="Standards-based async IoT telemetry simulator with an alert oracle.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="show INFO logs for one-shot commands")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="start the REST/WebSocket API (for Postman) and dashboard")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--reload", action="store_true", help="auto-reload on code changes (development)")
    p.set_defaults(func=cmd_serve)

    sub.add_parser("schemas", help="list domain schemas").set_defaults(func=cmd_schemas)

    p = sub.add_parser("show", help="describe a schema: standards, fields, aliases, alert rules")
    p.add_argument("domain")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("sample", help="print sample payloads instantly")
    p.add_argument("domain")
    p.add_argument("-n", "--count", type=int, default=3)
    p.add_argument("--devices", type=int, default=1)
    p.add_argument("--seed", type=int)
    p.set_defaults(func=cmd_sample)

    p = sub.add_parser("contract", help="print the JSON Schema contract of a domain's payloads")
    p.add_argument("domain")
    p.add_argument("-o", "--output", help="write to a file instead of stdout")
    p.set_defaults(func=cmd_contract)

    p = sub.add_parser("run", help="run a simulation in this terminal")
    p.add_argument("domain", nargs="?", help="schema to simulate (or give it in --config)")
    _add_run_options(p)
    p.set_defaults(func=cmd_run)

    sub.add_parser("scenarios", help="list ready-made scenarios").set_defaults(func=cmd_scenarios)

    p = sub.add_parser(
        "scenario", help="run a scenario and check its expected alerts (exit code 2 on failure)"
    )
    p.add_argument("name", nargs="?")
    p.add_argument("--all", action="store_true", help="run every scenario (fast, quiet) - a self-test")
    p.add_argument("--fast", action="store_true", help="period 0 (no waiting)")
    p.add_argument("--quiet", action="store_true", help="no console/files, just the verdict")
    p.add_argument("--sink", action="append", help="replace the scenario's sinks")
    p.set_defaults(func=cmd_scenario)

    p = sub.add_parser("verify", help="compare expected alerts with the alerts your app raised")
    p.add_argument("--expected", required=True, help="output/<run_id>/expected_alerts.jsonl")
    p.add_argument(
        "--reported", required=True, help="JSON list (or {'reported': [...]}) of alerts your app raised"
    )
    p.add_argument("--seq-tolerance", dest="seq_tolerance", type=int, default=0)
    p.add_argument("--json", action="store_true", help="print the full report")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("validate", help="validate custom schema files")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser(
        "fetch-opensky", help="seed flight profiles with live aircraft from the OpenSky Network"
    )
    p.add_argument("--bbox", default=",".join(str(v) for v in DEFAULT_BBOX), help="lamin,lomin,lamax,lomax")
    p.add_argument("--world", action="store_true", help="no bounding box (costs more API credits)")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--filename", default=DEFAULT_FILENAME)
    p.set_defaults(func=cmd_fetch_opensky)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    # The server logs at SIM_LOG_LEVEL; one-shot commands stay quiet unless asked (-v or SIM_LOG_LEVEL).
    level = (
        settings.log_level
        if args.command == "serve" or args.verbose or os.getenv("SIM_LOG_LEVEL")
        else "WARNING"
    )
    logging.basicConfig(
        level=level,
        format="%(message)s",
        handlers=[RichHandler(console=err_console, show_path=False, rich_tracebacks=False)],
    )
    try:
        return args.func(args, settings)
    except KeyboardInterrupt:
        return 130
    except ValidationError as exc:
        err_console.print(f"[red]Invalid configuration:[/] {format_validation_error(exc)}")
    except (SchemaError, NotFoundError, LimitExceededError, OpenSkyError, ValueError, OSError) as exc:
        err_console.print(f"[red]Error:[/] {exc}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
