"""Publicación de eventos al broker.

Dos implementaciones detrás de la misma interfaz:

  LogEventPublisher  -> doble de prueba (Guía §5.1). Escribe a stdout y guarda
                        en memoria. No necesita broker; es lo que usan los
                        tests y el modo `EVENT_TRANSPORT=log`.
  AmqpEventPublisher -> RabbitMQ real, topic exchange durable
                        'pubtube.events' (o el configurado en AMQP_EXCHANGE).

Se elige con EVENT_TRANSPORT=amqp|log. El default es `amqp`: la integración con
M2 (Event Store) y M4 (q.m4.experience) necesita los eventos en el broker, no
solo en stdout. `log` queda para desarrollo local sin RabbitMQ y para la suite.

Garantías del camino AMQP:

- Exchange `topic` durable y mensajes persistentes (`delivery_mode=2`), para
  que un reinicio del broker no borre el exchange ni los mensajes encolados.
- **Publisher confirms** (`confirm_delivery()` + `mandatory=True`): un mensaje
  que el broker no confirma o que no rutea a ninguna cola se trata como fallo
  y se registra; no se da por publicado.
- **Reconexión** ante caída del broker: se descarta el canal roto, se reconecta
  y se reintenta con backoff acotado.
- **Revisión antes de reusar** la conexión: si estuvo ociosa más que el
  heartbeat se abre otra, y si no se atienden los latidos pendientes. Así un
  cierre por inactividad no cuesta un intento fallido (issue #31).
- Si tras los reintentos sigue sin poder publicarse, el envelope queda en un
  buffer en memoria acotado y se registra un ERROR con el evento completo (id,
  tipo, correlationId y payload), así no hay pérdida silenciosa y el evento se
  reintenta en la siguiente publicación.

Limitación conocida (documentada en ADR-0010): el buffer es en memoria. Si el
proceso muere con eventos pendientes, se pierden; cerrar ese hueco requiere un
patrón outbox transaccional, fuera del alcance de este issue.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from typing import Any

from app.config import get_settings
from app.infra.events.routing import routing_key_for

logger = logging.getLogger(__name__)


class EventPublisher(ABC):
    """Contrato de emisión de eventos."""

    @abstractmethod
    def publish(self, envelope: dict[str, Any]) -> None:
        """Publica un envelope ya construido.

        La routing key sale de `envelope['type']` con el mapeo de
        `app.infra.events.routing` (prefijo `m3.` de la topología de M2).
        """

    def close(self) -> None:  # pragma: no cover - opcional
        return None


class LogEventPublisher(EventPublisher):
    """Doble de prueba. No requiere broker."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)
        logger.info(
            "evento_publicado(doble) type=%s correlationId=%s payload=%s",
            envelope["type"],
            envelope["correlationId"],
            json.dumps(envelope["payload"], ensure_ascii=False),
        )

    def clear(self) -> None:
        self.published.clear()

    def events_of_type(self, event_type: str) -> list[dict[str, Any]]:
        return [e for e in self.published if e["type"] == event_type]


class AmqpEventPublisher(EventPublisher):
    """Publicador real contra RabbitMQ, con confirms y reconexión.

    La conexión es perezosa: si el broker no está arriba al arrancar, la
    aplicación NO se cae; el primer evento intenta conectar y, si no puede, se
    registra el fallo y el envelope queda en el buffer.
    """

    def __init__(
        self,
        amqp_url: str,
        exchange: str,
        *,
        heartbeat_seconds: int = 30,
        publish_retries: int = 3,
        retry_backoff_seconds: float = 1.0,
        pending_max: int = 100,
    ) -> None:
        self._amqp_url = amqp_url
        self._exchange = exchange
        self._heartbeat_seconds = heartbeat_seconds
        self._publish_retries = max(1, publish_retries)
        self._retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self._pending: deque[dict[str, Any]] = deque(maxlen=max(1, pending_max))
        self._connection = None
        self._channel = None
        # Último uso de la conexión (time.monotonic): conectar o publicar.
        self._ultimo_uso = 0.0
        # pika.BlockingConnection no es thread-safe y publican el scheduler
        # (hilo de APScheduler) y la API (hilo de FastAPI).
        self._lock = threading.RLock()

    # --- Conexión ---------------------------------------------------------

    def _ensure_channel(self):
        import pika

        if self._channel is not None and not self._channel.is_closed:
            if self._conexion_reutilizable():
                return self._channel

        self._reset_connection()
        parametros = pika.URLParameters(self._amqp_url)
        parametros.heartbeat = self._heartbeat_seconds
        self._connection = pika.BlockingConnection(parametros)
        self._channel = self._connection.channel()
        self._channel.exchange_declare(
            exchange=self._exchange, exchange_type="topic", durable=True
        )
        # Publisher confirms: basic_publish levanta si el broker no confirma
        # (NackError) o si el mensaje no rutea a ninguna cola (UnroutableError,
        # con mandatory=True).
        self._channel.confirm_delivery()
        self._ultimo_uso = time.monotonic()
        logger.info(
            "amqp_conectado exchange=%s url=%s",
            self._exchange,
            _url_sin_credenciales(self._amqp_url),
        )
        return self._channel

    def _conexion_reutilizable(self) -> bool:
        """Revisa la conexión abierta antes de publicar por ella (issue #31).

        `BlockingConnection` solo atiende el heartbeat mientras alguien la usa.
        M3 publica pocas veces (al programar y al terminar cada publicación),
        así que entre dos eventos la conexión queda ociosa, el broker deja de
        recibir latidos y la cierra. Sin esta revisión, el siguiente
        `basic_publish` fallaba con `StreamLostError` (`ConnectionResetError
        104`) y salía recién en el reintento 2/3.

        - Ociosa por más de AMQP_HEARTBEAT_SECONDS: se reconecta antes de
          publicar. Es una conexión nueva por evento en el peor caso.
        - Si no, `process_data_events(0)` atiende los latidos y frames
          pendientes sin esperar, y detecta un cierre del broker sin gastar un
          intento de publicación.
        """
        ociosa = time.monotonic() - self._ultimo_uso
        if self._heartbeat_seconds > 0 and ociosa >= self._heartbeat_seconds:
            logger.info("amqp_reconexion_preventiva ociosa_s=%.0f", ociosa)
            return False
        try:
            self._connection.process_data_events(time_limit=0)
        except Exception as exc:  # noqa: BLE001 - StreamLostError, cierre del broker...
            logger.info("amqp_conexion_cerrada_detectada motivo=%s", type(exc).__name__)
            return False
        return self._channel is not None and not self._channel.is_closed

    def _reset_connection(self) -> None:
        for objeto in (self._channel, self._connection):
            if objeto is None:
                continue
            try:
                if getattr(objeto, "is_open", not getattr(objeto, "is_closed", True)):
                    objeto.close()
            except Exception:  # noqa: BLE001 - cerrar nunca debe romper el flujo
                logger.debug("amqp_error_al_cerrar", exc_info=True)
        self._channel = None
        self._connection = None

    # --- Publicación ------------------------------------------------------

    def publish(self, envelope: dict[str, Any]) -> None:
        # Fuera del try: un tipo desconocido es un error de programación, no
        # un fallo del broker, y no se debe bufferizar.
        routing_key = routing_key_for(envelope["type"])

        with self._lock:
            self._flush_pending()
            self._deliver(envelope, routing_key, retries=self._publish_retries)

    def _deliver(
        self, envelope: dict[str, Any], routing_key: str, *, retries: int
    ) -> bool:
        import pika

        # M2 espera que el type del mensaje AMQP coincida con la routing key.
        mensaje = {**envelope, "type": routing_key}
        ultimo_error: Exception | None = None
        for intento in range(1, retries + 1):
            try:
                canal = self._ensure_channel()
                canal.basic_publish(
                    exchange=self._exchange,
                    routing_key=routing_key,
                    body=json.dumps(mensaje, ensure_ascii=False).encode("utf-8"),
                    properties=pika.BasicProperties(
                        content_type="application/json",
                        content_encoding="utf-8",
                        # 2 = persistente: sobrevive a un reinicio del broker
                        # siempre que la cola también sea durable.
                        delivery_mode=2,
                        message_id=envelope["id"],
                        correlation_id=envelope["correlationId"],
                        timestamp=int(time.time()),
                        type=routing_key,
                        app_id=envelope.get("source"),
                    ),
                    mandatory=True,
                )
                self._ultimo_uso = time.monotonic()
                logger.info(
                    "evento_publicado(amqp) exchange=%s routing_key=%s "
                    "message_id=%s correlationId=%s",
                    self._exchange,
                    routing_key,
                    envelope["id"],
                    envelope["correlationId"],
                )
                return True
            except Exception as exc:  # noqa: BLE001 - broker, IO o properties
                ultimo_error = exc
                logger.warning(
                    "evento_publicacion_fallida intento=%s/%s routing_key=%s "
                    "message_id=%s correlationId=%s motivo=%s: %s",
                    intento,
                    retries,
                    routing_key,
                    envelope.get("id"),
                    envelope.get("correlationId"),
                    type(exc).__name__,
                    exc,
                )
                self._reset_connection()
                if intento < retries:
                    time.sleep(self._retry_backoff_seconds * intento)

        self._pending.append(envelope)
        logger.error(
            "evento_no_publicado exchange=%s routing_key=%s type=%s message_id=%s "
            "correlationId=%s pendientes=%s motivo=%s: %s envelope=%s",
            self._exchange,
            routing_key,
            envelope.get("type"),
            envelope.get("id"),
            envelope.get("correlationId"),
            len(self._pending),
            type(ultimo_error).__name__ if ultimo_error else "desconocido",
            ultimo_error,
            json.dumps(envelope, ensure_ascii=False),
        )
        return False

    def _flush_pending(self) -> None:
        """Reintenta los eventos que quedaron sin publicar (una pasada)."""
        if not self._pending:
            return

        pendientes = list(self._pending)
        self._pending.clear()
        for envelope in pendientes:
            try:
                routing_key = routing_key_for(envelope["type"])
            except ValueError:  # pragma: no cover - solo si el buffer se corrompe
                logger.error(
                    "evento_pendiente_irroutable message_id=%s", envelope.get("id")
                )
                continue
            self._deliver(envelope, routing_key, retries=1)

    # --- Diagnóstico y cierre --------------------------------------------

    @property
    def pending_count(self) -> int:
        """Eventos en memoria esperando que el broker vuelva."""
        return len(self._pending)

    def close(self) -> None:
        with self._lock:
            if self._pending:
                self._flush_pending()
            if self._pending:
                logger.error(
                    "eventos_no_publicados_al_cerrar exchange=%s pendientes=%s "
                    "(el buffer es en memoria: se pierden al terminar el proceso)",
                    self._exchange,
                    len(self._pending),
                )
            self._reset_connection()
            logger.info("amqp_cerrado exchange=%s", self._exchange)


def _url_sin_credenciales(amqp_url: str) -> str:
    """URL sin usuario ni contraseña, para poder loguearla."""
    if "@" not in amqp_url:
        return amqp_url
    esquema, _, resto = amqp_url.partition("://")
    return f"{esquema}://***@{resto.partition('@')[2]}"


_event_publisher: EventPublisher | None = None


def get_event_publisher() -> EventPublisher:
    """Singleton perezoso. Se sobrescribe en tests con set_event_publisher()."""
    global _event_publisher
    if _event_publisher is None:
        settings = get_settings()
        if settings.EVENT_TRANSPORT == "amqp":
            _event_publisher = AmqpEventPublisher(
                settings.AMQP_URL,
                settings.AMQP_EXCHANGE,
                heartbeat_seconds=settings.AMQP_HEARTBEAT_SECONDS,
                publish_retries=settings.AMQP_PUBLISH_RETRIES,
                retry_backoff_seconds=settings.AMQP_RETRY_BACKOFF_SECONDS,
                pending_max=settings.AMQP_PENDING_MAX,
            )
        else:
            _event_publisher = LogEventPublisher()
    return _event_publisher


def set_event_publisher(publisher: EventPublisher | None) -> None:
    global _event_publisher
    _event_publisher = publisher


def close_event_publisher() -> None:
    """Cierra el publicador activo (apagado ordenado de la aplicación).

    No crea uno si nunca se usó: apagar no debe abrir una conexión al broker.
    """
    global _event_publisher
    if _event_publisher is None:
        return
    try:
        _event_publisher.close()
    finally:
        _event_publisher = None
