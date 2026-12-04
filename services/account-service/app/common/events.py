"""RabbitMQ helpers (pika). Topic exchange `bank.events`, persistent JSON messages, DLQ per consumer queue."""
import datetime
import json
import logging
import threading
import time
import uuid
from typing import Callable

import pika
from pika.exceptions import AMQPError

from .correlation import get_correlation_id, set_correlation_id

EXCHANGE = "bank.events"
DLX = "bank.events.dlx"
log = logging.getLogger("events")


def make_event(event_type: str, data: dict, source: str, correlation_id: str | None = None,
               event_id: str | None = None) -> dict:
    return {
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": event_type,
        "occurred_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "source": source,
        "correlation_id": correlation_id or get_correlation_id(),
        "data": data,
    }


def _declare_topology(channel) -> None:
    channel.exchange_declare(exchange=EXCHANGE, exchange_type="topic", durable=True)
    channel.exchange_declare(exchange=DLX, exchange_type="topic", durable=True)


class EventPublisher:
    """Thread-safe publisher with publisher confirms. Reconnects lazily; raises on failure."""

    def __init__(self, url: str):
        self.url = url
        self._conn = None
        self._ch = None
        self._lock = threading.Lock()

    def _connect(self):
        params = pika.URLParameters(self.url)
        params.heartbeat = 30
        params.blocked_connection_timeout = 10
        params.connection_attempts = 1
        params.socket_timeout = 5
        self._conn = pika.BlockingConnection(params)
        self._ch = self._conn.channel()
        self._ch.confirm_delivery()
        _declare_topology(self._ch)

    def _ensure(self):
        if self._conn is None or self._conn.is_closed or self._ch is None or self._ch.is_closed:
            self._connect()
        else:
            self._conn.process_data_events(0)

    def publish(self, event: dict, routing_key: str | None = None) -> None:
        body = json.dumps(event, default=str).encode()
        props = pika.BasicProperties(content_type="application/json", delivery_mode=2,
                                     message_id=event["event_id"], type=event["event_type"],
                                     correlation_id=event.get("correlation_id"))
        with self._lock:
            for attempt in (1, 2):
                try:
                    self._ensure()
                    self._ch.basic_publish(exchange=EXCHANGE, routing_key=routing_key or event["event_type"],
                                           body=body, properties=props)
                    log.info("event published", extra={"fields": {"event_type": event["event_type"],
                                                                   "event_id": event["event_id"]}})
                    return
                except (AMQPError, OSError) as exc:
                    self.close()
                    if attempt == 2:
                        raise RuntimeError(f"publish failed: {exc}") from exc

    def healthy(self) -> bool:
        with self._lock:
            try:
                self._ensure()
                return True
            except Exception:
                self.close()
                return False

    def close(self) -> None:
        try:
            if self._conn is not None and self._conn.is_open:
                self._conn.close()
        except Exception:
            pass
        self._conn = None
        self._ch = None


class EventConsumer(threading.Thread):
    """Background consumer thread with automatic reconnect.

    handler(event: dict) -> None. Success => ack. Exception => requeue once, then dead-letter to <queue>.dlq.
    """

    def __init__(self, url: str, queue: str, bindings: list[str], handler: Callable[[dict], None],
                 prefetch: int = 10):
        super().__init__(daemon=True, name=f"consumer-{queue}")
        self.url = url
        self.queue = queue
        self.bindings = bindings
        self.handler = handler
        self.prefetch = prefetch
        self.connected = False
        self._stop_event = threading.Event()
        self._conn = None

    def _on_message(self, ch, method, properties, body):
        try:
            event = json.loads(body)
        except ValueError:
            log.error("discarding non-JSON message", extra={"fields": {"queue": self.queue}})
            ch.basic_nack(method.delivery_tag, requeue=False)
            return
        set_correlation_id(event.get("correlation_id"))
        try:
            self.handler(event)
            ch.basic_ack(method.delivery_tag)
            log.info("event consumed", extra={"fields": {"event_type": event.get("event_type"),
                                                          "event_id": event.get("event_id")}})
        except Exception:
            requeue = not method.redelivered
            log.exception("event handler failed", extra={"fields": {"event_id": event.get("event_id"),
                                                                     "requeue": requeue}})
            ch.basic_nack(method.delivery_tag, requeue=requeue)

    def run(self) -> None:
        backoff = 1
        while not self._stop_event.is_set():
            try:
                params = pika.URLParameters(self.url)
                params.heartbeat = 30
                self._conn = pika.BlockingConnection(params)
                ch = self._conn.channel()
                _declare_topology(ch)
                dlq = f"{self.queue}.dlq"
                ch.queue_declare(queue=dlq, durable=True)
                ch.queue_bind(queue=dlq, exchange=DLX, routing_key="#")
                ch.queue_declare(queue=self.queue, durable=True,
                                 arguments={"x-dead-letter-exchange": DLX})
                for key in self.bindings:
                    ch.queue_bind(queue=self.queue, exchange=EXCHANGE, routing_key=key)
                ch.basic_qos(prefetch_count=self.prefetch)
                ch.basic_consume(queue=self.queue, on_message_callback=self._on_message)
                self.connected = True
                backoff = 1
                log.info("consumer connected", extra={"fields": {"queue": self.queue, "bindings": self.bindings}})
                while not self._stop_event.is_set():
                    self._conn.process_data_events(time_limit=1)
            except Exception as exc:
                self.connected = False
                log.warning("consumer disconnected, retrying", extra={"fields": {"queue": self.queue,
                                                                                 "error": str(exc), "retry_in_s": backoff}})
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
            finally:
                self.connected = False
                try:
                    if self._conn is not None and self._conn.is_open:
                        self._conn.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop_event.set()
