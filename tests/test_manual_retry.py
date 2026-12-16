"""US-C7 · Reintento manual de una publicación fallida.

`POST /api/publish/{id}/now` solo actúa sobre una publicación en `failed`:
la pasa a `pending` (matriz + UPDATE condicional), programa el job para ya y
registra el intento en la traza (`version` sube, `attempts` sube cuando el
handler la toma y el log lleva el `correlationId`). No emite evento: el
catálogo no tiene uno de reintento (US-C5 tampoco emite en sus reintentos).
"""

import logging
from datetime import datetime, timedelta, timezone

import pytest

from app.domain.errors import ErrorCode
from app.domain.states import PublishState
from app.infra.models import Publication
from app.infra.publishers.factory import set_publisher
from app.infra.publishers.mock import MockPublisher
from app.services.publishing import execute_publication
from tests.conftest import make_token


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
    return _auth(make_token(sub="module-2", role="service", kind="service"))


def _crear(
    session,
    *,
    state: str = PublishState.FAILED.value,
    attempts: int = 1,
    owner_id: str | None = "user-ana",
    content_id: str = "c-reintento",
    last_error: str | None = "OAUTH_ERROR: credencial vencida",
    version: int = 3,
) -> Publication:
    """Publicación en el estado pedido, sin pasar por el flujo de programación."""
    publicacion = Publication(
        content_id=content_id,
        state=state,
        schedule_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        timezone="UTC",
        attempts=attempts,
        last_error=last_error,
        correlation_id=f"corr-{content_id}",
        owner_id=owner_id,
        version=version,
    )
    session.add(publicacion)
    session.commit()
    session.refresh(publicacion)
    return publicacion


def _reintentar(client, headers, publish_id):
    return client.post(f"/api/publish/{publish_id}/now", headers=headers)


def _fallar_publicador(error_code):
    set_publisher(
        MockPublisher(latency_seconds=0, failure_rate=1.0, error_code=error_code)
    )


# --- Camino feliz -----------------------------------------------------------


def test_reintenta_una_publicacion_fallida_y_devuelve_202(anon_client, ana, session):
    pub = _crear(session, content_id="c-ana-1", attempts=2, version=3)

    r = _reintentar(anon_client, ana, pub.id)

    assert r.status_code == 202, r.text
    body = r.json()
    assert body["publishId"] == pub.id
    assert body["state"] == PublishState.PENDING.value
    # El intento todavía no se consumió: lo cuenta el handler al tomarla.
    assert body["attempts"] == 2
    assert body["version"] == 4  # failed -> pending sube la versión
    assert body["correlationId"] == pub.correlation_id
    assert datetime.fromisoformat(body["scheduleAt"]) == pub.schedule_at

    session.expire_all()
    fila = session.get(Publication, pub.id)
    assert (fila.state, fila.attempts, fila.version) == ("pending", 2, 4)


def test_la_respuesta_tiene_el_mismo_formato_que_status(anon_client, ana, session):
    pub = _crear(session, content_id="c-ana-2")
    headers = ana

    r = _reintentar(anon_client, headers, pub.id)
    status = anon_client.get(f"/api/publish/{pub.id}/status", headers=headers)

    assert r.status_code == 202
    assert status.status_code == 200
    assert set(r.json()) == set(status.json())


def test_registra_el_reintento_en_la_traza(anon_client, ana, session, caplog):
    caplog.set_level(logging.INFO)
    pub = _crear(session, content_id="c-ana-3", attempts=2, version=3)

    r = _reintentar(anon_client, ana, pub.id)

    assert r.status_code == 202
    assert "publicacion_reintento_manual" in caplog.text
    assert pub.id in caplog.text
    assert "solicitado_por=user-ana" in caplog.text
    assert "intentos_previos=2" in caplog.text
    assert f"correlationId=corr-{pub.content_id}" in caplog.text


def test_programa_la_ejecucion_para_ya(anon_client, ana, session, monkeypatch):
    from app.scheduler import scheduler

    llamadas = []
    monkeypatch.setattr(
        scheduler, "schedule_job", lambda pid, run_at: llamadas.append((pid, run_at))
    )
    pub = _crear(session, content_id="c-ana-4")

    antes = datetime.now(timezone.utc)
    assert _reintentar(anon_client, ana, pub.id).status_code == 202
    despues = datetime.now(timezone.utc)

    assert len(llamadas) == 1
    publish_id, run_at = llamadas[0]
    assert publish_id == pub.id
    assert antes <= run_at <= despues


def test_el_reintento_se_ejecuta_y_cuenta_un_intento_nuevo(
    anon_client, ana, session, publisher
):
    pub = _crear(session, content_id="c-ana-5", attempts=1, version=3)

    assert _reintentar(anon_client, ana, pub.id).status_code == 202
    execute_publication(pub.id)

    session.expire_all()
    fila = session.get(Publication, pub.id)
    assert fila.state == PublishState.PUBLISHED.value
    assert fila.attempts == 2  # el intento manual quedó en la traza
    assert fila.version == 6  # failed->pending, pending->publishing, publishing->published
    assert fila.youtube_video_id


def test_si_el_reintento_vuelve_a_fallar_no_hay_reintentos_automaticos(
    anon_client, ana, session, events
):
    """El reintento manual consume un intento; si falla con error transitorio
    y el contador ya estaba en el máximo, no se reprograma otro."""
    pub = _crear(session, content_id="c-ana-6", attempts=3, version=3)
    assert _reintentar(anon_client, ana, pub.id).status_code == 202

    events.clear()
    _fallar_publicador(ErrorCode.PUBLISH_FAILED)  # transitorio
    try:
        execute_publication(pub.id)
    finally:
        set_publisher(None)

    session.expire_all()
    fila = session.get(Publication, pub.id)
    assert fila.state == PublishState.FAILED.value
    assert fila.attempts == 4
    fallidos = events.events_of_type("publish.failed")
    assert len(fallidos) == 1
    assert fallidos[0]["payload"]["attempt"] == 4
    assert fallidos[0]["payload"]["errorCode"] == ErrorCode.PUBLISH_FAILED.value


def test_no_emite_eventos_al_aceptar_el_reintento(anon_client, ana, session, events):
    pub = _crear(session, content_id="c-ana-7")
    events.clear()

    assert _reintentar(anon_client, ana, pub.id).status_code == 202

    assert events.published == []


# --- Validación del estado de origen y del dueño ---------------------------


@pytest.mark.parametrize(
    "state",
    [
        PublishState.PENDING.value,
        PublishState.PUBLISHING.value,
        PublishState.PUBLISHED.value,
        PublishState.CANCELLED.value,
    ],
)
def test_no_se_reintenta_una_publicacion_que_no_esta_fallida(
    anon_client, ana, session, state
):
    pub = _crear(session, content_id=f"c-{state}", state=state)

    r = _reintentar(anon_client, ana, pub.id)

    assert r.status_code == 409, r.text
    body = r.json()
    assert body["status"] == "error"
    assert body["code"] == "SCHEDULE_CONFLICT"
    assert "failed" in body["message"]
    session.expire_all()
    fila = session.get(Publication, pub.id)
    assert (fila.state, fila.version) == (state, 3)
    assert fila.attempts == 1


def test_publicacion_inexistente_da_404(anon_client, ana):
    r = _reintentar(anon_client, ana, "no-existe")

    assert r.status_code == 404
    assert r.json()["code"] == "CONTENT_NOT_FOUND"


def test_la_publicacion_de_otro_usuario_da_404(anon_client, beto, session):
    pub = _crear(session, content_id="c-ana-8", owner_id="user-ana")

    r = _reintentar(anon_client, beto, pub.id)

    assert r.status_code == 404
    assert r.json()["code"] == "CONTENT_NOT_FOUND"
    session.expire_all()
    fila = session.get(Publication, pub.id)
    assert (fila.state, fila.version) == ("failed", 3)


def test_un_servicio_puede_reintentar_cualquier_publicacion(
    anon_client, servicio, session
):
    pub = _crear(session, content_id="c-ana-9", owner_id="user-ana")

    r = _reintentar(anon_client, servicio, pub.id)

    assert r.status_code == 202
    assert r.json()["state"] == "pending"


def test_un_usuario_admin_puede_reintentar_cualquier_publicacion(anon_client, session):
    admin = _auth(make_token(sub="user-admin", role="admin", kind="user"))
    pub = _crear(session, content_id="c-ana-10", owner_id="user-ana")

    r = _reintentar(anon_client, admin, pub.id)

    assert r.status_code == 202
    assert r.json()["state"] == "pending"


def test_sin_token_responde_401(anon_client, session):
    pub = _crear(session, content_id="c-ana-11")

    r = anon_client.post(f"/api/publish/{pub.id}/now")

    assert r.status_code == 401
    assert r.json()["code"] == "UNAUTHORIZED"
    session.expire_all()
    assert session.get(Publication, pub.id).state == "failed"
