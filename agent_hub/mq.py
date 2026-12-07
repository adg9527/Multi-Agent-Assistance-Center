"""Thin RabbitMQ (pika) wrapper: connection, topology declaration, publish/consume."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pika
from pika.adapters.blocking_connection import BlockingChannel
from pika.exceptions import AMQPConnectionError, AMQPError, ChannelClosedByBroker

from . import topology

log = logging.getLogger(__name__)

RECONNECT_DELAYS = (1, 2, 5, 10, 20, 30)


def encode(envelope: dict[str, Any]) -> bytes:
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode(body: bytes) -> dict[str, Any]:
    return json.loads(body.decode("utf-8"))


def _parameters(url: str) -> pika.URLParameters:
    params = pika.URLParameters(url)
    params.heartbeat = 60
    params.blocked_connection_timeout = 30
    params.connection_attempts = 3
    params.retry_delay = 2
    return params


class Publisher:
    """Long-lived publishing channel with transparent reconnect."""

    def __init__(self, url: str) -> None:
        self._params = _parameters(url)
        self._conn: pika.BlockingConnection | None = None
        self._chan: BlockingChannel | None = None

    def _ensure(self) -> BlockingChannel:
        if self._chan is not None and self._chan.is_open and self._conn and self._conn.is_open:
            return self._chan
        self.close()
        self._conn = pika.BlockingConnection(self._params)
        chan = self._conn.channel()
        chan.confirm_delivery()
        self._chan = chan
        log.info("publisher connected")
        return chan

    def publish(
        self,
        exchange: str,
        routing_key: str,
        payload: dict[str, Any],
        *,
        message_id: str | None = None,
        headers: dict[str, Any] | None = None,
        persistent: bool = True,
    ) -> None:
        props = pika.BasicProperties(
            content_type="application/json",
            content_encoding="utf-8",
            delivery_mode=2 if persistent else 1,
            message_id=message_id,
            headers={"x-producer": "agent-hub", **(headers or {})},
        )
        body = encode(payload)
        for attempt, delay in enumerate(RECONNECT_DELAYS, start=1):
            try:
                chan = self._ensure()
                chan.basic_publish(exchange=exchange, routing_key=routing_key, body=body, properties=props)
                return
            except (AMQPConnectionError, AMQPError, ChannelClosedByBroker) as exc:
                log.warning("publish failed (attempt %s) %s -> %s: %s", attempt, exchange, routing_key, exc)
                self.close()
                time.sleep(delay)
        raise RuntimeError(f"could not publish to {exchange}/{routing_key} after retries")

    def close(self) -> None:
        try:
            if self._chan and self._chan.is_open:
                self._chan.close()
        except AMQPError:
            pass
        try:
            if self._conn and self._conn.is_open:
                self._conn.close()
        except AMQPError:
            pass
        self._chan = None
        self._conn = None

    def __enter__(self) -> Publisher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def declare(url: str, plan: topology.QueuePlan | None = None) -> None:
    """Idempotently create exchanges, queues and bindings for the pipeline."""
    plan = plan or topology.QueuePlan()
    params = _parameters(url)
    with pika.BlockingConnection(params) as conn:
        chan = conn.channel()
        for name in plan.topic_exchanges:
            chan.exchange_declare(exchange=name, exchange_type="topic", durable=True)
        for name in plan.direct_exchanges:
            chan.exchange_declare(exchange=name, exchange_type="direct", durable=True)
        for name in plan.fanout_exchanges:
            chan.exchange_declare(exchange=name, exchange_type="fanout", durable=True)
        for queue in plan.queues:
            chan.queue_declare(queue=queue, durable=True, arguments=topology.QUEUE_ARGUMENTS[queue])
        for exchange, routing_key, queue in plan.bindings:
            chan.queue_bind(queue=queue, exchange=exchange, routing_key=routing_key)
    log.info("topology declared: %s queues, %s bindings", len(plan.queues), len(plan.bindings))


@contextmanager
def consumer(
    url: str,
    queue: str,
    *,
    prefetch: int = 1,
) -> Iterator[tuple[pika.BlockingConnection, BlockingChannel]]:
    """Yield a channel bound to ``queue`` and always clean up afterwards."""
    params = _parameters(url)
    conn = pika.BlockingConnection(params)
    try:
        chan = conn.channel()
        chan.queue_declare(queue=queue, durable=True, arguments=topology.QUEUE_ARGUMENTS[queue])
        chan.basic_qos(prefetch_count=prefetch)
        yield conn, chan
    finally:
        if conn.is_open:
            conn.close()


OnMessage = Callable[[dict[str, Any], pika.spec.Basic.Deliver, pika.BasicProperties], None]


def consume_forever(
    url: str,
    queue: str,
    on_message: OnMessage,
    *,
    prefetch: int = 1,
) -> None:
    """Blocking consumer that reconnects on dropped connections."""
    delay_index = 0
    while True:
        try:
            with consumer(url, queue, prefetch=prefetch) as (_conn, chan):
                log.info("consuming %s (prefetch=%s)", queue, prefetch)

                def _callback(ch: BlockingChannel, method: pika.spec.Basic.Deliver, props: pika.BasicProperties, body: bytes) -> None:
                    assert method.delivery_tag is not None
                    try:
                        envelope = decode(body)
                    except (ValueError, UnicodeDecodeError) as exc:
                        log.error("dropping undecodable message on %s: %s", queue, exc)
                        ch.basic_nack(method.delivery_tag, requeue=False)
                        return
                    try:
                        on_message(envelope, method, props)
                    except Exception:  # noqa: BLE001 - a bad message must not kill the consumer
                        log.exception("handler failed on %s, nacking to retry", queue)
                        ch.basic_nack(method.delivery_tag, requeue=True)
                        return
                    ch.basic_ack(method.delivery_tag)

                chan.basic_consume(queue=queue, on_message_callback=_callback)
                delay_index = 0
                chan.start_consuming()
        except KeyboardInterrupt:
            log.info("consumer on %s interrupted", queue)
            return
        except (AMQPConnectionError, AMQPError) as exc:
            delay = RECONNECT_DELAYS[min(delay_index, len(RECONNECT_DELAYS) - 1)]
            delay_index += 1
            log.warning("consumer on %s lost connection (%s), retrying in %ss", queue, exc, delay)
            time.sleep(delay)
