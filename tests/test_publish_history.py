"""ADR-0011 · Historial de publicaciones y versión para la reconciliación del M4.

Cubre GET /api/publish (alcance por usuario y por servicio, cursor, filtros),
la columna `version` y cómo un consumidor de eventos encuentra la publicación
y su dueño sin que el payload cambie.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.infra.models import Publication
from app.infra.publishers.mock import MockPublisher
from app.services.history import Cursor, encode_cursor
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
def m4():
    """Cliente de servicio del Módulo 4, con el rol de lectura del historial."""
    return _auth(make_token(sub="module-4", role="publish-reader", kind="service"))


@pytest.fixture
def servicio_comun():
    return _auth(make_token(sub="module-1", role="service", kind="service"))


def _programar(c, headers, content_id, correlation_id=None):
    extra = {"X-Correlation-Id": correlation_id} if correlation_id else {}
    r = c.post(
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


def _listar(c, headers, **params):
    return c.get("/api/publish", headers=headers, params=params)


def _ids(respuesta):
    return {item["publishId"] for item in respuesta.json()["items"]}


# --- Alcance ------------------------------------------------------------------


def test_cada_usuario_ve_solo_sus_publicaciones(anon_client, ana, beto):
    de_ana = {_programar(anon_client, ana, f"c-ana-{i}") for i in range(2)}
    de_beto = {_programar(anon_client, beto, "c-beto-1")}

    assert _ids(_listar(anon_client, ana)) == de_ana
    assert _ids(_listar(anon_client, beto)) == de_beto


def test_el_filtro_owner_id_no_amplia_el_alcance_de_un_usuario(anon_client, ana, beto):
    _programar(anon_client, ana, "c-ana-1")

    r = _listar(anon_client, beto, ownerId="user-ana")

    assert r.status_code == 200
    assert r.json()["items"] == []


def test_el_servicio_lector_ve_todo_con_el_dueno_correcto(anon_client, ana, beto, m4):
    pub_ana = _programar(anon_client, ana, "c-ana-1")
    pub_beto = _programar(anon_client, beto, "c-beto-1")

    items = {i["publishId"]: i for i in _listar(anon_client, m4).json()["items"]}

    assert items[pub_ana]["ownerId"] == "user-ana"
    assert items[pub_beto]["ownerId"] == "user-beto"


def test_el_servicio_lector_puede_filtrar_por_dueno(anon_client, ana, beto, m4):
    pub_ana = _programar(anon_client, ana, "c-ana-1")
    _programar(anon_client, beto, "c-beto-1")

    assert _ids(_listar(anon_client, m4, ownerId="user-ana")) == {pub_ana}


def test_un_servicio_sin_el_rol_de_lectura_recibe_403(anon_client, servicio_comun):
    r = _listar(anon_client, servicio_comun)

    assert r.status_code == 403
    assert r.json()["code"] == "UNAUTHORIZED"


def test_un_usuario_admin_ve_todo(anon_client, ana, beto):
    _programar(anon_client, ana, "c-ana-1")
    _programar(anon_client, beto, "c-beto-1")
    admin = _auth(make_token(sub="user-admin", role="admin", kind="user"))

    assert len(_listar(anon_client, admin).json()["items"]) == 2


def test_sin_token_responde_401(anon_client):
    assert _listar(anon_client, {}).status_code == 401


# --- Contenido de cada elemento --------------------------------------------------


def test_el_elemento_trae_los_campos_del_contrato(anon_client, ana):
    publish_id = _programar(anon_client, ana, "c-ana-1", correlation_id="corr-ana-1")

    (item,) = _listar(anon_client, ana).json()["items"]

    assert item["publishId"] == publish_id
    assert item["contentId"] == "c-ana-1"
    assert item["ownerId"] == "user-ana"
    assert item["state"] == "pending"
    assert item["attempts"] == 0
    assert item["version"] == 1
    assert item["correlationId"] == "corr-ana-1"
    assert item["youtubeVideoId"] is None
    for campo in ("scheduleAt", "timezone", "createdAt", "updatedAt", "lastError"):
        assert campo in item


# --- Versión --------------------------------------------------------------------


def test_la_version_sube_con_cada_cambio_de_estado(anon_client, ana, session, publisher):
    publish_id = _programar(anon_client, ana, "c-ana-1")

    execute_publication(publish_id)  # pending -> publishing -> published

    session.expire_all()
    pub = session.get(Publication, publish_id)
    assert pub.state == "published"
    assert pub.version == 3

    status = anon_client.get(f"/api/publish/{publish_id}/status", headers=ana).json()
    assert status["version"] == 3


def test_un_reintento_tambien_sube_la_version(anon_client, ana, session):
    from app.domain.errors import ErrorCode
    from app.infra.publishers.factory import set_publisher

    set_publisher(
        MockPublisher(latency_seconds=0, failure_rate=1, error_code=ErrorCode.PUBLISH_FAILED)
    )
    try:
        publish_id = _programar(anon_client, ana, "c-ana-1")
        execute_publication(publish_id)  # pending -> publishing -> pending (reintento)
    finally:
        set_publisher(None)

    session.expire_all()
    pub = session.get(Publication, publish_id)
    assert (pub.state, pub.attempts, pub.version) == ("pending", 1, 3)


# --- Cursor -----------------------------------------------------------------------


def test_el_cursor_recorre_todo_sin_repetir_ni_saltear(anon_client, ana):
    esperados = {_programar(anon_client, ana, f"c-{i}") for i in range(5)}

    vistos, cursor, paginas = [], None, 0
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        body = _listar(anon_client, ana, **params).json()
        vistos += [i["publishId"] for i in body["items"]]
        cursor = body["nextCursor"]
        paginas += 1
        if not body["hasMore"]:
            break

    assert paginas == 3
    assert len(vistos) == len(set(vistos)) == 5
    assert set(vistos) == esperados


def test_un_cambio_posterior_reaparece_desde_el_ultimo_cursor(anon_client, ana, publisher):
    publish_id = _programar(anon_client, ana, "c-ana-1")
    primera = _listar(anon_client, ana).json()
    cursor = primera["nextCursor"]

    # Sin cambios, el mismo cursor no trae nada y se devuelve igual.
    vacia = _listar(anon_client, ana, cursor=cursor).json()
    assert vacia["items"] == []
    assert vacia["nextCursor"] == cursor

    execute_publication(publish_id)

    (item,) = _listar(anon_client, ana, cursor=cursor).json()["items"]
    assert item["publishId"] == publish_id
    assert (item["state"], item["version"]) == ("published", 3)


def _b64(data):
    import base64
    import json

    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "no-es-base64-%%%",
        "e30",  # {} en base64
        encode_cursor(Cursor(5)).replace("e", "f", 3),
        _b64([]),
        _b64({"s": -1}),
        _b64({"s": "3"}),
        _b64({"s": True}),
        _b64({"u": "2026-12-17T10:00:00", "i": "x"}),  # cursor anterior sin zona
    ],
)
def test_un_cursor_invalido_responde_422(anon_client, ana, cursor):
    r = _listar(anon_client, ana, cursor=cursor)

    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_METADATA"


@pytest.mark.parametrize("limit", [0, 201])
def test_el_limite_esta_acotado(anon_client, ana, limit):
    assert _listar(anon_client, ana, limit=limit).status_code == 422


# --- Filtros ------------------------------------------------------------------------


def test_filtra_por_estado(anon_client, ana, publisher):
    publicada = _programar(anon_client, ana, "c-1")
    pendiente = _programar(anon_client, ana, "c-2")
    execute_publication(publicada)

    assert _ids(_listar(anon_client, ana, state="published")) == {publicada}
    assert _ids(_listar(anon_client, ana, state=["pending", "published"])) == {
        publicada,
        pendiente,
    }


def test_un_estado_desconocido_responde_422(anon_client, ana):
    r = _listar(anon_client, ana, state="completed")

    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_METADATA"


def test_filtra_por_rango_de_updated_at(anon_client, ana, session):
    vieja = _programar(anon_client, ana, "c-1")
    nueva = _programar(anon_client, ana, "c-2")
    corte = datetime.now(timezone.utc) - timedelta(days=1)
    session.query(Publication).filter(Publication.id == vieja).update(
        {"updated_at": corte - timedelta(hours=1)}
    )
    session.commit()

    assert _ids(_listar(anon_client, ana, **{"from": corte.isoformat()})) == {nueva}
    assert _ids(_listar(anon_client, ana, to=corte.isoformat())) == {vieja}


# --- Del evento a la publicación ------------------------------------------------------


def test_un_evento_se_resuelve_a_su_publicacion_y_su_dueno(anon_client, ana, beto, m4, events):
    """Sin cambiar el payload: `contentId` + `correlationId` del evento
    identifican una sola publicación, porque un contenido no puede tener dos
    publicaciones activas a la vez."""
    pub_ana = _programar(anon_client, ana, "c-compartido", correlation_id="corr-ana")
    _programar(anon_client, beto, "c-beto", correlation_id="corr-beto")

    (evento,) = [
        e for e in events.events_of_type("publish.scheduled") if e["correlationId"] == "corr-ana"
    ]
    r = _listar(
        anon_client,
        m4,
        contentId=evento["payload"]["contentId"],
        correlationId=evento["correlationId"],
    )

    (item,) = r.json()["items"]
    assert item["publishId"] == pub_ana
    assert item["ownerId"] == "user-ana"
