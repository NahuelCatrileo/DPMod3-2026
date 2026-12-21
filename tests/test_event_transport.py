"""Transporte de eventos: routing keys `m3.*` y publicador AMQP.

Cubre el issue de integración de eventos:

- Las routing keys del catálogo llevan el prefijo del módulo (`m3.publish.*`),
  que es con lo que bindea la topología de M2.
- El publicador AMQP declara un exchange `topic` durable, publica mensajes
  persistentes con publisher confirms y `mandatory=True`, se reconecta si el
  broker se cae y no pierde el evento de forma silenciosa: lo reintenta y, si
  no puede, lo deja en un buffer acotado y lo registra como ERROR.
- Los envelopes conservan `correlationId`, `causationId`, `source` y `version`.
- La prueba con RabbitMQ real está marcada `integration` y se salta sola salvo
  `RABBITMQ_INTEGRATION=1` (la corre el CI con el servicio `rabbitmq`).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import types
from types import SimpleNamespace

import pytest

from app.infra.events.envelope import (
    build_envelope,
    payload_publish_completed,
    payload_publish_failed,
    payload_publish_scheduled,
)
from app.infra.events.publisher import (
    AmqpEventPublisher,
    LogEventPublisher,
    close_event_publisher,
    get_event_publisher,
    set_event_publisher,
)
from app.infra.events.routing import (
    ROUTING_KEYS,
    UnknownEventTypeError,
    routing_key_for,
)

# --- pika falso -------------------------------------------------------------


class FakePikaError(Exception):
    """Imita pika.exceptions.AMQPError."""


class FakeBasicProperties:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs


class FakeURLParameters:
    def __init__(self, url: str) -> None:
        self.url = url
        self.heartbeat = None


class FakeChannel:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.is_closed = False
        self.declared: list[dict] = []
        self.confirms = 0
        self.published: list[dict] = []
        self.fail_next = 0

    def exchange_declare(self, **kwargs) -> None:
        self.declared.append(kwargs)

    def confirm_delivery(self) -> None:
        self.confirms += 1

    def basic_publish(self, **kwargs) -> None:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise FakePikaError("broker caído")
        self.published.append(kwargs)

    def close(self) -> None:
        self.is_closed = True


class FakeConnection:
    def __init__(self, params, broker: FakeBroker) -> None:
        self.params = params
        self.broker = broker
        self.is_open = True
        self.channel_obj = FakeChannel(self)
        self.process_calls = 0
        # Imita un broker que ya cerró la conexión ociosa: pika lo descubre
        # al leer el socket (StreamLostError).
        self.fail_process = False

    def channel(self) -> FakeChannel:
        return self.channel_obj

    def process_data_events(self, time_limit=None) -> None:
        self.process_calls += 1
        if self.fail_process:
            raise FakePikaError("Stream connection lost: ConnectionResetError(104)")

    def close(self) -> None:
        self.is_open = False
        self.channel_obj.close()


class FakeBroker:
    """Fábrica de conexiones falsas.

    `fail_publishes` indica cuántas conexiones nuevas fallan en su primera
    publicación. El publicador crea la conexión él mismo, así que el fallo se
    inyecta acá y no en una conexión suelta del test.
    """

    def __init__(self) -> None:
        self.connections: list[FakeConnection] = []
        self.url_parameters: list[FakeURLParameters] = []
        self.fail_publishes = 0

    @property
    def channel(self) -> FakeChannel:
        return self.connections[-1].channel_obj

    def publicadas(self) -> list[dict]:
        return [p for conexion in self.connections for p in conexion.channel_obj.published]

    def _url_parameters(self, url: str) -> FakeURLParameters:
        parametros = FakeURLParameters(url)
        self.url_parameters.append(parametros)
        return parametros

    def _connection(self, params) -> FakeConnection:
        conexion = FakeConnection(params, self)
        if self.fail_publishes > 0:
            self.fail_publishes -= 1
            conexion.channel_obj.fail_next = 1
        self.connections.append(conexion)
        return conexion

    def module(self) -> types.ModuleType:
        modulo = types.ModuleType("pika")
        modulo.BasicProperties = FakeBasicProperties
        modulo.URLParameters = self._url_parameters
        modulo.BlockingConnection = self._connection
        modulo.exceptions = SimpleNamespace(AMQPError=FakePikaError)
        return modulo


@pytest.fixture
def broker(monkeypatch):
    falso = FakeBroker()
    monkeypatch.setitem(sys.modules, "pika", falso.module())
    return falso


def _publicador(**kwargs) -> AmqpEventPublisher:
    opciones = {"publish_retries": 2, "retry_backoff_seconds": 0}
    opciones.update(kwargs)
    return AmqpEventPublisher(
        "amqp://user:secreto@rabbitmq:5672/", "pubtube.events", **opciones
    )


def _envelope(event_type: str = "publish.scheduled", correlation_id: str = "corr-1") -> dict:
    payloads = {
        "publish.scheduled": payload_publish_scheduled(
            content_id="content-123",
            schedule_at_iso="2026-10-22T20:00:00Z",
            tz_name="America/Santiago",
            owner_id="user-123",
        ),
        "publish.completed": payload_publish_completed(
            content_id="content-123",
            youtube_video_id="youtube-123",
            published_at_iso="2026-10-22T20:01:00Z",
            owner_id="user-123",
        ),
        "publish.failed": payload_publish_failed(
            content_id="content-123",
            error_code="QUOTA_EXCEEDED",
            attempt=3,
            reason="sin cuota",
            owner_id="user-123",
        ),
    }
    return build_envelope(
        event_type=event_type,
        payload=payloads[event_type],
        correlation_id=correlation_id,
    )


# --- Routing keys -----------------------------------------------------------


@pytest.mark.parametrize(
    ("tipo", "routing_key"),
    [
        ("publish.scheduled", "m3.publish.scheduled"),
        ("publish.completed", "m3.publish.completed"),
        ("publish.failed", "m3.publish.failed"),
    ],
)
def test_routing_keys_llevan_el_prefijo_del_modulo(tipo, routing_key):
    assert routing_key_for(tipo) == routing_key


def test_el_catalogo_de_routing_keys_es_el_del_contrato():
    assert ROUTING_KEYS == {
        "publish.scheduled": "m3.publish.scheduled",
        "publish.completed": "m3.publish.completed",
        "publish.failed": "m3.publish.failed",
    }


def test_un_tipo_fuera_del_catalogo_falla_antes_de_tocar_el_broker(broker):
    publicador = _publicador()

    with pytest.raises(UnknownEventTypeError):
        publicador.publish(
            {"type": "publish.inventado", "id": "x", "correlationId": "c"}
        )

    assert broker.connections == []


# --- Exchange, confirms y propiedades --------------------------------------


def test_declara_exchange_topic_durable_y_activa_confirms(broker):
    publicador = _publicador()

    publicador.publish(_envelope())

    assert broker.channel.declared == [
        {"exchange": "pubtube.events", "exchange_type": "topic", "durable": True}
    ]
    assert broker.channel.confirms == 1


def test_publica_con_la_routing_key_prefijada(broker):
    publicador = _publicador()

    publicador.publish(_envelope("publish.failed"))

    publicada = broker.channel.published[0]
    assert publicada["routing_key"] == "m3.publish.failed"
    assert publicada["exchange"] == "pubtube.events"
    # mandatory: si no rutea a ninguna cola, el broker lo devuelve y con
    # confirms se convierte en excepción visible.
    assert publicada["mandatory"] is True


def test_mensaje_persistente_con_las_propiedades_del_contrato(broker):
    envelope = _envelope("publish.completed")
    publicador = _publicador()

    publicador.publish(envelope)

    props = broker.channel.published[0]["properties"].kwargs
    assert props["delivery_mode"] == 2  # persistente
    assert props["content_type"] == "application/json"
    assert props["content_encoding"] == "utf-8"
    assert props["message_id"] == envelope["id"]
    assert props["correlation_id"] == envelope["correlationId"]
    assert props["type"] == "m3.publish.completed"
    assert props["app_id"] == envelope["source"]
    assert isinstance(props["timestamp"], int)


def test_el_cuerpo_es_el_envelope_completo(broker):
    envelope = _envelope()
    publicador = _publicador()

    publicador.publish(envelope)

    cuerpo = json.loads(broker.channel.published[0]["body"].decode("utf-8"))
    assert cuerpo == {**envelope, "type": "m3.publish.scheduled"}
    assert envelope["type"] == "publish.scheduled"
    # El envelope conserva los cuatro campos que pide el contrato.
    for campo in ("correlationId", "causationId", "source", "version"):
        assert cuerpo[campo] == envelope[campo]
    assert cuerpo["version"] == 1
    assert cuerpo["source"] == "module-3"


def test_configura_el_heartbeat_de_la_conexion(broker):
    publicador = _publicador(heartbeat_seconds=17)

    publicador.publish(_envelope())

    assert broker.url_parameters[0].url == "amqp://user:secreto@rabbitmq:5672/"
    assert broker.url_parameters[0].heartbeat == 17


def test_no_escribe_las_credenciales_en_el_log(broker, caplog):
    caplog.set_level(logging.INFO)
    publicador = _publicador()

    publicador.publish(_envelope())

    assert "amqp_conectado" in caplog.text
    assert "secreto" not in caplog.text
    assert "***@" in caplog.text


# --- Caída del broker: reconexión, buffer y cierre -------------------------


def test_se_reconecta_y_reintenta_si_falla_la_publicacion(broker, caplog):
    caplog.set_level(logging.WARNING)
    broker.fail_publishes = 1
    publicador = _publicador()

    publicador.publish(_envelope())

    assert len(broker.connections) == 2  # la primera se descartó
    assert broker.publicadas()[0]["routing_key"] == "m3.publish.scheduled"
    assert publicador.pending_count == 0
    assert "evento_publicacion_fallida" in caplog.text


# --- Conexión ociosa (issue #31, punto 5) -----------------------------------


def _reloj(monkeypatch, inicio: float = 1000.0) -> list[float]:
    """Reemplaza el reloj del publicador; devuelve una lista mutable [ahora]."""
    import app.infra.events.publisher as modulo

    ahora = [inicio]
    monkeypatch.setattr(
        modulo,
        "time",
        SimpleNamespace(monotonic=lambda: ahora[0], time=time.time, sleep=lambda s: None),
    )
    return ahora


def test_reusa_la_conexion_reciente_y_atiende_los_latidos(broker):
    publicador = _publicador()

    publicador.publish(_envelope())
    publicador.publish(_envelope("publish.completed"))

    assert len(broker.connections) == 1
    # Antes de reusarla se procesaron los frames pendientes (latidos).
    assert broker.connections[0].process_calls == 1


def test_una_conexion_ociosa_se_renueva_antes_de_publicar(broker, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    ahora = _reloj(monkeypatch)
    publicador = _publicador(heartbeat_seconds=30)
    publicador.publish(_envelope())

    ahora[0] += 31
    publicador.publish(_envelope("publish.completed"))

    assert len(broker.connections) == 2
    assert broker.connections[0].is_open is False
    assert len(broker.publicadas()) == 2
    assert "amqp_reconexion_preventiva" in caplog.text
    # Lo que se veía en la VPS: un intento fallido por StreamLostError.
    assert "evento_publicacion_fallida" not in caplog.text


def test_un_cierre_del_broker_se_detecta_sin_gastar_un_intento(broker, caplog):
    caplog.set_level(logging.INFO)
    publicador = _publicador()
    publicador.publish(_envelope())
    broker.connections[0].fail_process = True

    publicador.publish(_envelope("publish.completed"))

    assert len(broker.connections) == 2
    assert len(broker.publicadas()) == 2
    assert "amqp_conexion_cerrada_detectada" in caplog.text
    assert "evento_publicacion_fallida" not in caplog.text


def test_sin_heartbeat_no_reconecta_por_inactividad(broker, monkeypatch):
    ahora = _reloj(monkeypatch)
    publicador = _publicador(heartbeat_seconds=0)
    publicador.publish(_envelope())

    ahora[0] += 3600
    publicador.publish(_envelope("publish.completed"))

    assert len(broker.connections) == 1


def test_si_no_puede_publicar_no_lanza_y_deja_el_evento_en_el_buffer(broker, caplog):
    caplog.set_level(logging.ERROR)
    broker.fail_publishes = 99
    publicador = _publicador(publish_retries=2)

    publicador.publish(_envelope(correlation_id="corr-caida"))

    assert publicador.pending_count == 1
    # No hay pérdida silenciosa: queda un ERROR con el evento completo.
    assert "evento_no_publicado" in caplog.text
    assert "corr-caida" in caplog.text


def test_la_siguiente_publicacion_reenvia_lo_pendiente(broker):
    broker.fail_publishes = 99
    publicador = _publicador(publish_retries=1)

    publicador.publish(_envelope("publish.scheduled", "corr-uno"))
    assert publicador.pending_count == 1

    # El broker vuelve: el próximo publish drena el buffer y publica el nuevo.
    broker.fail_publishes = 0
    publicador.publish(_envelope("publish.completed", "corr-dos"))

    assert publicador.pending_count == 0
    rutas = [p["routing_key"] for p in broker.publicadas()]
    assert rutas == ["m3.publish.scheduled", "m3.publish.completed"]


def test_un_reenvio_conserva_el_id_para_deduplicar(broker):
    """ADR-0011: el consumidor deduplica por `id` (y `message_id`). Un evento
    reenviado desde el buffer sale con el mismo cuerpo y el mismo id."""
    broker.fail_publishes = 99
    publicador = _publicador(publish_retries=1)
    envelope = _envelope("publish.scheduled", "corr-reenvio")

    publicador.publish(envelope)
    broker.fail_publishes = 0
    publicador.publish(_envelope("publish.completed", "corr-otro"))

    reenviado = broker.publicadas()[0]
    assert reenviado["properties"].kwargs["message_id"] == envelope["id"]
    assert json.loads(reenviado["body"].decode("utf-8")) == {
        **envelope, "type": "m3.publish.scheduled",
    }


def test_el_buffer_es_acotado(broker):
    broker.fail_publishes = 99
    publicador = _publicador(publish_retries=1, pending_max=2)

    for i in range(4):
        publicador.publish(_envelope("publish.failed", f"corr-{i}"))

    assert publicador.pending_count == 2


def test_close_cierra_la_conexion(broker):
    publicador = _publicador()
    publicador.publish(_envelope())
    conexion = broker.connections[-1]

    publicador.close()

    assert conexion.is_open is False
    assert conexion.channel_obj.is_closed is True


def test_close_intenta_publicar_lo_pendiente(broker):
    broker.fail_publishes = 99
    publicador = _publicador(publish_retries=1)
    publicador.publish(_envelope())
    assert publicador.pending_count == 1

    # El broker se recupera antes del apagado.
    broker.fail_publishes = 0

    publicador.close()

    assert publicador.pending_count == 0
    assert broker.publicadas()[0]["routing_key"] == "m3.publish.scheduled"


# --- Selección de transporte y apagado de la aplicación --------------------


def test_close_event_publisher_cierra_el_publicador_activo():
    cerrado = {"veces": 0}

    class PublicadorQueRegistra(LogEventPublisher):
        def close(self) -> None:
            cerrado["veces"] += 1

    set_event_publisher(PublicadorQueRegistra())
    try:
        close_event_publisher()
        assert cerrado["veces"] == 1
    finally:
        set_event_publisher(None)


def test_close_event_publisher_sin_publicador_no_abre_conexion():
    set_event_publisher(None)
    try:
        close_event_publisher()  # no debe explotar ni crear uno nuevo
        assert isinstance(get_event_publisher(), LogEventPublisher)
    finally:
        set_event_publisher(None)


def test_el_transporte_log_no_necesita_pika(monkeypatch):
    """Sin broker configurado la app arranca igual: pika es import perezoso."""
    monkeypatch.setitem(sys.modules, "pika", None)
    set_event_publisher(None)
    try:
        assert isinstance(get_event_publisher(), LogEventPublisher)
    finally:
        set_event_publisher(None)


def test_construir_el_publicador_amqp_no_importa_pika(monkeypatch):
    monkeypatch.setitem(sys.modules, "pika", None)

    # No debe importar pika hasta la primera publicación.
    publicador = AmqpEventPublisher("amqp://guest:guest@localhost:5672/", "x")
    assert publicador.pending_count == 0


# --- Integración con RabbitMQ real -----------------------------------------

_INTEGRACION = os.environ.get("RABBITMQ_INTEGRATION") == "1"


@pytest.mark.integration
@pytest.mark.skipif(
    not _INTEGRACION,
    reason="requiere RabbitMQ real: exporta RABBITMQ_INTEGRATION=1 y AMQP_URL",
)
def test_publica_en_rabbitmq_real_con_routing_keys_del_contrato():
    """Publica los tres eventos y los lee de una cola bindeada a `m3.publish.#`.

    Usa una cola exclusiva (se borra al cerrar) y deja el exchange durable
    `pubtube.events` declarado: ese exchange es de M2 y este módulo solo lo
    re-declara de forma idempotente.
    """
    import pika  # import local: sin RabbitMQ, el módulo no debe requerirlo

    url = os.environ.get("AMQP_URL", "amqp://guest:guest@localhost:5672/")
    exchange = os.environ.get("AMQP_EXCHANGE", "pubtube.events")

    conexion = pika.BlockingConnection(pika.URLParameters(url))
    canal = conexion.channel()
    try:
        canal.exchange_declare(
            exchange=exchange, exchange_type="topic", durable=True
        )
        cola = canal.queue_declare(queue="", exclusive=True).method.queue
        canal.queue_bind(queue=cola, exchange=exchange, routing_key="m3.publish.#")

        envelopes = [
            _envelope("publish.scheduled", "corr-it-1"),
            _envelope("publish.completed", "corr-it-2"),
            _envelope("publish.failed", "corr-it-3"),
        ]

        publicador = AmqpEventPublisher(
            url, exchange, publish_retries=2, retry_backoff_seconds=0
        )
        try:
            for envelope in envelopes:
                publicador.publish(envelope)
        finally:
            publicador.close()

        recibidos: dict[str, tuple[str, object, dict]] = {}
        limite = time.time() + 5
        while len(recibidos) < len(envelopes) and time.time() < limite:
            metodo, props, cuerpo = canal.basic_get(queue=cola, auto_ack=True)
            if metodo is None:
                time.sleep(0.1)
                continue
            recibidos[props.message_id] = (
                metodo.routing_key,
                props,
                json.loads(cuerpo),
            )

        assert set(recibidos) == {e["id"] for e in envelopes}
        for envelope in envelopes:
            routing_key, props, cuerpo = recibidos[envelope["id"]]
            assert routing_key == routing_key_for(envelope["type"])
            assert props.delivery_mode == 2
            assert props.correlation_id == envelope["correlationId"]
            assert cuerpo == {**envelope, "type": routing_key}
            assert props.type == routing_key
    finally:
        canal.close()
        conexion.close()


# --- El doble de prueba sigue siendo válido --------------------------------


def test_el_doble_de_prueba_no_necesita_broker(events):
    envelope = _envelope()
    events.publish(envelope)

    assert events.events_of_type("publish.scheduled") == [envelope]
    assert get_event_publisher() is events
