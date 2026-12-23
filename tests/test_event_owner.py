"""Issue #24 · `payload.ownerId` en los eventos de publicación.

M4 solo muestra un evento en la Actividad privada de una cuenta si el payload
trae el dueño. Lo que se verifica:

- `publish.scheduled`, `publish.completed` y `publish.failed` llevan
  `ownerId`, siempre con la clave presente.
- El valor es `publication.owner_id`, el `sub` del token que programó. El
  job del scheduler corre sin token y emite el mismo valor que la API.
- Un reintento manual pedido por otra cuenta (servicio o admin) no cambia el
  dueño de los eventos que siguen.
- Una publicación anterior a la migración 0003 (`owner_id` NULL) emite
  `ownerId: null`: no se atribuye a quien la ejecuta ni a otra cuenta.
- Las routing keys y el `correlationId` no cambian.

La reconciliación (`recovery.py`) se prueba en tests/test_reconciliacion.py.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.domain.errors import ErrorCode
from app.domain.states import PublishState
from app.infra.events import (
    AmqpEventPublisher,
    payload_publish_completed,
    payload_publish_failed,
    payload_publish_scheduled,
    routing_key_for,
    set_event_publisher,
)
from app.infra.models import Publication
from app.infra.publishers.factory import set_publisher
from app.infra.publishers.mock import MockPublisher
from app.services.publishing import execute_publication
from tests.conftest import make_token

TIPOS = ("publish.scheduled", "publish.completed", "publish.failed")


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def ana():
    return _auth(make_token(sub="user-ana", role="user", kind="user"))


@pytest.fixture
def beto():
    return _auth(make_token(sub="user-beto", role="user", kind="user"))


@pytest.fixture
def servicio():
    return _auth(make_token(sub="module-1", role="service", kind="service"))


def _programar(client, headers, content_id, correlation_id=None):
    extra = {"X-Correlation-Id": correlation_id} if correlation_id else {}
    r = client.post(
        "/api/publish/schedule",
        headers={**headers, **extra},
        json={
            "contentId": content_id,
            "scheduleAt": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "timezone": "UTC",
        },
    )
    assert r.status_code == 202, r.text
    return r.json()["publishId"]


def _con_publicador(falla: bool, error_code=ErrorCode.OAUTH_ERROR):
    set_publisher(
        MockPublisher(
            latency_seconds=0,
            failure_rate=1.0 if falla else 0.0,
            error_code=error_code if falla else None,
        )
    )


def _eventos_de(events, content_id):
    return [e for e in events.published if e["payload"]["contentId"] == content_id]


def _dueno_persistido(session, publish_id):
    session.expire_all()
    return session.get(Publication, publish_id).owner_id


# --- Constructores de payload -------------------------------------------------


def test_los_tres_payloads_llevan_owner_id():
    payloads = {
        "publish.scheduled": payload_publish_scheduled(
            content_id="c-1",
            schedule_at_iso="2026-12-17T20:00:00Z",
            tz_name="UTC",
            owner_id="user-ana",
        ),
        "publish.completed": payload_publish_completed(
            content_id="c-1",
            youtube_video_id="abc",
            published_at_iso="2026-12-17T20:01:00Z",
            owner_id="user-ana",
        ),
        "publish.failed": payload_publish_failed(
            content_id="c-1",
            error_code="OAUTH_ERROR",
            attempt=1,
            reason="x",
            owner_id="user-ana",
        ),
    }
    for tipo, payload in payloads.items():
        assert payload["ownerId"] == "user-ana", tipo


def test_sin_dueno_la_clave_viaja_como_null():
    """La clave no se omite: M4 distingue "sin dueño" de "productor viejo"."""
    payload = payload_publish_failed(
        content_id="c-1", error_code="PUBLISH_FAILED", attempt=0, reason="x", owner_id=None
    )
    assert "ownerId" in payload
    assert json.loads(json.dumps(payload))["ownerId"] is None


def test_owner_id_es_obligatorio_al_construir_el_payload():
    """Sin valor por defecto: un nuevo punto de emisión no puede olvidarlo."""
    with pytest.raises(TypeError):
        payload_publish_scheduled(  # type: ignore[call-arg]
            content_id="c-1", schedule_at_iso="2026-12-17T20:00:00Z", tz_name="UTC"
        )


# --- Programación, job y resultado ---------------------------------------------


def test_scheduled_lleva_el_sub_del_token_que_programo(anon_client, ana, session, events):
    publish_id = _programar(anon_client, ana, "c-ana-1")

    (evento,) = events.events_of_type("publish.scheduled")
    assert evento["payload"]["ownerId"] == "user-ana"
    assert evento["payload"]["ownerId"] == _dueno_persistido(session, publish_id)


@pytest.mark.parametrize(
    ("falla", "tipo_final"),
    [(False, "publish.completed"), (True, "publish.failed")],
)
def test_el_job_del_scheduler_conserva_el_dueno_persistido(
    anon_client, ana, session, events, falla, tipo_final
):
    """El job corre sin token: el dueño sale de la fila, no de la petición."""
    publish_id = _programar(anon_client, ana, f"c-ana-job-{tipo_final}", "corr-ana-job")
    _con_publicador(falla)
    try:
        execute_publication(publish_id)
    finally:
        set_publisher(None)

    eventos = _eventos_de(events, f"c-ana-job-{tipo_final}")
    assert [e["type"] for e in eventos] == ["publish.scheduled", tipo_final]
    dueno = _dueno_persistido(session, publish_id)
    assert dueno == "user-ana"
    assert {e["payload"]["ownerId"] for e in eventos} == {dueno}
    # Routing keys y correlationId vigentes.
    assert {e["correlationId"] for e in eventos} == {"corr-ana-job"}
    assert [routing_key_for(e["type"]) for e in eventos] == [
        "m3.publish.scheduled",
        f"m3.{tipo_final}",
    ]


def test_failed_por_intentos_agotados_conserva_el_dueno(anon_client, ana, session, events):
    """Error transitorio hasta agotar la política (US-C5): el failed final
    lleva el mismo dueño que el scheduled, aunque pasó por varios jobs."""
    from app.config import get_settings

    publish_id = _programar(anon_client, ana, "c-ana-agotada")
    _con_publicador(True, ErrorCode.PUBLISH_FAILED)
    try:
        for _ in range(get_settings().PUBLISH_MAX_ATTEMPTS):
            execute_publication(publish_id)
    finally:
        set_publisher(None)

    (fallido,) = events.events_of_type("publish.failed")
    assert fallido["payload"]["attempt"] == get_settings().PUBLISH_MAX_ATTEMPTS
    assert fallido["payload"]["ownerId"] == "user-ana"


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "module-1", "role": "service", "kind": "service"},
        {"sub": "admin-1", "role": "admin", "kind": "user"},
    ],
    ids=["servicio", "admin"],
)
def test_reintento_manual_de_otra_cuenta_no_cambia_el_dueno(
    anon_client, ana, session, events, claims
):
    """US-C7 · El que pide el reintento no pasa a ser el dueño del evento."""
    quien_reintenta = _auth(make_token(**claims))
    publish_id = _programar(anon_client, ana, "c-ana-reintento")
    _con_publicador(True)
    try:
        execute_publication(publish_id)  # failed definitivo
    finally:
        set_publisher(None)

    r = anon_client.post(f"/api/publish/{publish_id}/now", headers=quien_reintenta)
    assert r.status_code == 202, r.text
    _con_publicador(False)
    try:
        execute_publication(publish_id)
    finally:
        set_publisher(None)

    (completado,) = events.events_of_type("publish.completed")
    assert completado["payload"]["ownerId"] == "user-ana"


# --- Aislamiento entre cuentas -------------------------------------------------


def test_cada_evento_lleva_el_dueno_de_su_publicacion(anon_client, ana, beto, session, events):
    """Dos cuentas a la vez: ningún evento de una lleva el id de la otra."""
    publicaciones = {
        "c-ana-ok": (ana, False),
        "c-ana-error": (ana, True),
        "c-beto-ok": (beto, False),
        "c-beto-error": (beto, True),
    }
    ids = {c: _programar(anon_client, h, c) for c, (h, _) in publicaciones.items()}
    for content_id, (_, falla) in publicaciones.items():
        _con_publicador(falla)
        try:
            execute_publication(ids[content_id])
        finally:
            set_publisher(None)

    assert len(events.published) == 8
    for content_id, publish_id in ids.items():
        eventos = _eventos_de(events, content_id)
        assert len(eventos) == 2
        dueno = _dueno_persistido(session, publish_id)
        assert dueno == ("user-ana" if content_id.startswith("c-ana") else "user-beto")
        assert {e["payload"]["ownerId"] for e in eventos} == {dueno}
    tipos = sorted(e["type"] for e in events.published)
    assert tipos == sorted(TIPOS[:1] * 4 + TIPOS[1:2] * 2 + TIPOS[2:] * 2)


def test_una_publicacion_de_servicio_lleva_su_client_id(anon_client, servicio, events):
    """El `sub` de un token de servicio es su `client_id`: no es el id de
    ninguna cuenta, así que M4 no la muestra en la Actividad de nadie."""
    _programar(anon_client, servicio, "c-servicio")

    (evento,) = events.events_of_type("publish.scheduled")
    assert evento["payload"]["ownerId"] == "module-1"


# --- Publicaciones sin dueño verificable ---------------------------------------


@pytest.mark.parametrize(
    ("falla", "tipo"),
    [(False, "publish.completed"), (True, "publish.failed")],
)
def test_publicacion_sin_dueno_emite_null_y_no_se_atribuye(
    anon_client, ana, session, events, falla, tipo
):
    """Una fila anterior a la migración 0003 se ejecuta en el mismo ciclo que
    una de `ana`. Su evento sale con `ownerId: null`, no con el de `ana`."""
    legado = Publication(
        content_id="c-legado",
        state=PublishState.PENDING.value,
        schedule_at=datetime.now(timezone.utc) + timedelta(minutes=1),
        timezone="UTC",
        attempts=0,
        correlation_id="corr-legado",
        owner_id=None,
    )
    session.add(legado)
    session.commit()
    _programar(anon_client, ana, "c-ana-vecina")

    _con_publicador(falla)
    try:
        execute_publication(legado.id)
    finally:
        set_publisher(None)

    (evento,) = events.events_of_type(tipo)
    assert evento["payload"]["contentId"] == "c-legado"
    assert "ownerId" in evento["payload"]
    assert evento["payload"]["ownerId"] is None


# --- Integración con RabbitMQ real ---------------------------------------------

_INTEGRACION = os.environ.get("RABBITMQ_INTEGRATION") == "1"


@pytest.mark.integration
@pytest.mark.skipif(
    not _INTEGRACION,
    reason="requiere RabbitMQ real: exporta RABBITMQ_INTEGRATION=1 y AMQP_URL",
)
def test_rabbitmq_real_owner_id_de_los_tres_eventos(anon_client, ana, beto, session):
    """Programación y resultado con el publicador simulado, publicados en
    RabbitMQ con el publicador AMQP real. Cada mensaje leído de una cola
    enlazada a `m3.publish.#` se compara con la fila persistida."""
    import pika  # import local: sin RabbitMQ, el módulo no debe requerirlo

    url = os.environ.get("AMQP_URL", "amqp://guest:guest@localhost:5672/")
    exchange = os.environ.get("AMQP_EXCHANGE", "pubtube.events")

    conexion = pika.BlockingConnection(pika.URLParameters(url))
    canal = conexion.channel()
    try:
        canal.exchange_declare(exchange=exchange, exchange_type="topic", durable=True)
        cola = canal.queue_declare(queue="", exclusive=True).method.queue
        canal.queue_bind(queue=cola, exchange=exchange, routing_key="m3.publish.#")

        casos = {  # contentId -> (cuenta, falla)
            "c-it-ana-ok": (ana, False),
            "c-it-ana-error": (ana, True),
            "c-it-beto-ok": (beto, False),
            "c-it-beto-error": (beto, True),
        }
        publicador = AmqpEventPublisher(url, exchange, publish_retries=2, retry_backoff_seconds=0)
        set_event_publisher(publicador)
        try:
            ids = {
                c: _programar(anon_client, h, c, correlation_id=f"corr-{c}")
                for c, (h, _) in casos.items()
            }
            for content_id, (_, falla) in casos.items():
                _con_publicador(falla)
                try:
                    execute_publication(ids[content_id])
                finally:
                    set_publisher(None)
            assert publicador.pending_count == 0
        finally:
            publicador.close()
            set_event_publisher(None)

        recibidos = []
        limite = time.time() + 5
        while len(recibidos) < 8 and time.time() < limite:
            metodo, props, cuerpo = canal.basic_get(queue=cola, auto_ack=True)
            if metodo is None:
                time.sleep(0.1)
                continue
            recibidos.append((metodo.routing_key, props, json.loads(cuerpo)))
    finally:
        canal.close()
        conexion.close()

    assert len(recibidos) == 8
    for routing_key, props, envelope in recibidos:
        content_id = envelope["payload"]["contentId"]
        assert routing_key == props.type == envelope["type"]
        assert envelope["correlationId"] == props.correlation_id == f"corr-{content_id}"
        dueno = _dueno_persistido(session, ids[content_id])
        assert dueno == ("user-ana" if "-ana-" in content_id else "user-beto")
        assert envelope["payload"]["ownerId"] == dueno, envelope
    tipos = sorted(e["type"] for _, _, e in recibidos)
    assert tipos == (
        ["m3.publish.completed"] * 2 + ["m3.publish.failed"] * 2 + ["m3.publish.scheduled"] * 4
    )
