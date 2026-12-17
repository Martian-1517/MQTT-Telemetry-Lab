"""Network sinks: HTTP webhook to the application under test, and MQTT publishing."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import TYPE_CHECKING, Any

import httpx

from telemetry_sim import __version__
from telemetry_sim.generators import template_fields
from telemetry_sim.sinks.base import Sink, SinkContext, SinkError
from telemetry_sim.tls import outbound_ssl_context
from telemetry_sim.utils import dumps

if TYPE_CHECKING:
    from telemetry_sim.events import Emission
    from telemetry_sim.models import MqttSinkConfig, WebhookSinkConfig

log = logging.getLogger("telemetry_sim.sinks")
TOPIC_PLACEHOLDERS = frozenset({"domain", "device_id", "run_id", "seq", "index"})


class WebhookSink(Sink):
    """POSTs payloads with bounded concurrency, retries with backoff on 5xx/429/network errors.

    Requests run in parallel across devices but, by default (``ordered``), each device's payloads
    are delivered strictly in order - like a real device that sends one message after another.
    Each request carries ``X-Simulator-Run-Id`` / ``X-Simulator-Device-Id`` / ``X-Simulator-Seq``
    headers, so the receiving application can report alerts back with the exact ``seq``.
    """

    name = "webhook"
    _BATCH_KEY = "__batch__"

    def __init__(self, config: WebhookSinkConfig) -> None:
        self.config = config
        self._client: httpx.AsyncClient | None = None
        self._semaphore: asyncio.Semaphore | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._tails: dict[str, asyncio.Task[None]] = {}
        self._batch: list[dict[str, Any]] = []
        self._run_id = ""
        self.sent = 0
        self.failed = 0
        self.retries = 0
        self.status_codes: Counter[int] = Counter()
        self.last_error: str | None = None

    async def open(self, ctx: SinkContext) -> None:
        self._run_id = ctx.run_id
        headers = {"User-Agent": f"mqtt-telemetry-lab/{__version__}", "Content-Type": "application/json"}
        headers.update(self.config.headers)
        verify = outbound_ssl_context() if self.config.url.startswith("https://") else True
        self._client = httpx.AsyncClient(timeout=self.config.timeout, headers=headers, verify=verify)
        self._semaphore = asyncio.Semaphore(self.config.concurrency)

    async def write(self, emission: Emission) -> None:
        if self.config.batch_size > 1:
            self._batch.append(emission.payload)
            if len(self._batch) >= self.config.batch_size:
                batch, self._batch = self._batch, []
                await self._dispatch(batch, {"X-Simulator-Run-Id": self._run_id}, self._BATCH_KEY)
            return
        await self._dispatch(
            emission.payload,
            {
                "X-Simulator-Run-Id": emission.run_id,
                "X-Simulator-Device-Id": emission.device_id,
                "X-Simulator-Seq": str(emission.seq),
            },
            emission.device_id,
        )

    async def _dispatch(self, body: Any, headers: dict[str, str], key: str) -> None:
        assert self._semaphore is not None
        await self._semaphore.acquire()  # back-pressure: at most `concurrency` requests in flight
        previous = self._tails.get(key) if self.config.ordered else None
        task = asyncio.create_task(self._send(body, headers, previous))
        self._tasks.add(task)
        if self.config.ordered:
            self._tails[key] = task
        task.add_done_callback(lambda done, k=key: self._finished(done, k))

    def _finished(self, task: asyncio.Task[None], key: str) -> None:
        self._tasks.discard(task)
        if self._tails.get(key) is task:
            del self._tails[key]
        if self._semaphore is not None:
            self._semaphore.release()

    async def _send(
        self, body: Any, headers: dict[str, str], previous: asyncio.Task[None] | None = None
    ) -> None:
        assert self._client is not None
        if previous is not None:
            await asyncio.wait([previous])  # keep per-device order; never raises
        content = dumps(body)
        for attempt in range(self.config.retries + 1):
            try:
                response = await self._client.request(
                    self.config.method, self.config.url, content=content, headers=headers
                )
                self.status_codes[response.status_code] += 1
                if response.status_code < 400:
                    self.sent += 1
                    return
                self.last_error = f"HTTP {response.status_code}"
                if response.status_code < 500 and response.status_code != 429:
                    break  # client errors will not succeed on retry
            except Exception as exc:  # noqa: BLE001 - any failure is recorded, never crashes the run
                self.last_error = f"{type(exc).__name__}: {exc}"
            if attempt < self.config.retries:
                self.retries += 1
                await asyncio.sleep(0.2 * 2**attempt)
        self.failed += 1
        if self.failed <= 3:
            log.warning("webhook delivery to %s failed: %s", self.config.url, self.last_error)

    async def close(self, summary: dict[str, Any] | None = None) -> None:
        if self._batch and self._client is not None:
            batch, self._batch = self._batch, []
            await self._dispatch(batch, {"X-Simulator-Run-Id": self._run_id}, self._BATCH_KEY)
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()

    def describe(self) -> dict[str, Any]:
        return {
            "type": self.name,
            "url": self.config.url,
            "sent": self.sent,
            "failed": self.failed,
            "retries": self.retries,
            "status_codes": {str(code): count for code, count in sorted(self.status_codes.items())},
            "last_error": self.last_error,
        }


class MqttSink(Sink):
    """Publishes to ``dt/telemetry-lab/{domain}/{device_id}/telemetry`` by default.

    Point it at local Mosquitto (docker compose ``--profile mqtt``) or, with ``tls`` and an
    X.509 device certificate, at AWS IoT Core on port 8883.
    """

    name = "mqtt"

    def __init__(self, config: MqttSinkConfig) -> None:
        self.config = config
        self._client: Any = None
        self._topic = ""
        self._host = ""
        self._port = 0
        self._run_id = ""
        self._domain = ""
        self.published = 0

    async def open(self, ctx: SinkContext) -> None:
        try:
            import aiomqtt
        except ImportError as exc:  # pragma: no cover - depends on installed extras
            raise SinkError("the MQTT sink needs the 'mqtt' extra: pip install -e \".[mqtt]\"") from exc
        cfg = self.config
        self._topic = cfg.topic or ctx.topic_template
        unknown = set(template_fields(self._topic)) - TOPIC_PLACEHOLDERS
        if unknown:
            raise SinkError(
                f"MQTT topic {self._topic!r} uses unknown placeholders: {', '.join(sorted(unknown))}"
            )
        self._host = cfg.host or ctx.settings.mqtt_host
        self._port = cfg.port or ctx.settings.mqtt_port
        self._run_id, self._domain = ctx.run_id, ctx.domain
        tls_params = (
            aiomqtt.TLSParameters(
                ca_certs=cfg.tls.ca_certs, certfile=cfg.tls.certfile, keyfile=cfg.tls.keyfile
            )
            if cfg.tls
            else None
        )
        self._client = aiomqtt.Client(
            hostname=self._host,
            port=self._port,
            username=cfg.username,
            password=cfg.password,
            identifier=cfg.client_id or f"telemetry-lab-{ctx.run_id}",
            keepalive=cfg.keepalive,
            tls_params=tls_params,
            timeout=10,
        )
        try:
            await self._client.__aenter__()
        except Exception as exc:
            self._client = None
            raise SinkError(f"cannot connect to MQTT broker {self._host}:{self._port}: {exc}") from exc

    async def write(self, emission: Emission) -> None:
        topic = self._topic.format(
            domain=self._domain,
            device_id=emission.device_id,
            run_id=self._run_id,
            seq=emission.seq,
            index=emission.device_index + 1,
        )
        await self._client.publish(
            topic, payload=dumps(emission.payload), qos=self.config.qos, retain=self.config.retain
        )
        self.published += 1

    async def close(self, summary: dict[str, Any] | None = None) -> None:
        if self._client is not None:
            try:
                await self._client.__aexit__(None, None, None)
            finally:
                self._client = None

    def describe(self) -> dict[str, Any]:
        return {
            "type": self.name,
            "broker": f"{self._host}:{self._port}",
            "topic": self._topic,
            "qos": self.config.qos,
            "published": self.published,
        }
