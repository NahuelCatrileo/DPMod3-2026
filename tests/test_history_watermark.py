"""Issue #23 · Garantías del cursor de GET /api/publish (ADR-0014).

El M4 pidió un listado completo y consistente en varias páginas, con un punto
de corte estable para su proyección. Estas pruebas fijan esas garantías:

- un cambio que confirma después de que el lector avanzó no se pierde, aunque
  su `updatedAt` sea anterior al de lo ya entregado;
- una publicación que cambia entre dos páginas aparece con su última versión;
- el cursor vacío se devuelve igual, y un cursor anterior al issue sigue
  sirviendo;
- todo cambio de una publicación, por transición o por el ORM, toma turno.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.domain.states import PublishState
from app.infra.db import SessionLocal
from app.infra.models import COUNTER_ID, Publication, PublicationChangeCounter
from app.services import transitions
from app.services.history import (
    Cursor,
    LegacyCursor,
    decode_cursor,
    encode_cursor,
    encode_legacy_cursor,
)
from app.services.publishing import execute_publication
from app.services.transitions import transition_conditionally
from tests.conftest import make_token


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def ana():
    return _auth(make_token(sub="user-ana", role="user", kind="user"))


@pytest.fixture
def m4():
    return _auth(make_token(sub="module-4", role="publish-reader", kind="service"))


def _programar(c, headers, content_id, *, en=timedelta(hours=1)):
    r = c.post(
        "/api/publish/schedule",
        headers=headers,
        json={
            "contentId": content_id,
            "scheduleAt": (datetime.now(timezone.utc) + en).isoformat(),
            "timezone": "UTC",
        },
    )
    assert r.status_code == 202, r.text
    return r.json()["publishId"]


def _pagina(c, headers, **params):
    r = c.get("/api/publish", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _recorrer(c, headers, cursor=None, limit=50):
    """Pide páginas hasta `hasMore: false`, como la sincronización del M4."""
    filas = []
    while True:
        body = _pagina(c, headers, limit=limit, **({"cursor": cursor} if cursor else {}))
        filas += body["items"]
        cursor = body["nextCursor"]
        if not body["hasMore"]:
            return filas, cursor


def _seq(session, publish_id):
    session.expire_all()
    return session.get(Publication, publish_id).change_seq


class _RelojFijo:
    """Reemplaza `datetime` en transitions.py para fijar el `updatedAt`."""

    def __init__(self, instante):
        self.instante = instante

    def now(self, tz=None):
        return self.instante


# --- La garantía que faltaba ------------------------------------------------------


def test_un_cambio_confirmado_fuera_de_orden_no_se_saltea(
    anon_client, m4, ana, session, monkeypatch
):
    """Regresión del issue #23.

    Antes el cursor era `(updatedAt, publishId)` y `updatedAt` se tomaba antes
    del commit. Si el cambio de A tomaba la hora, B confirmaba con una hora
    posterior y el lector avanzaba hasta B, el commit de A quedaba detrás del
    cursor y no se volvía a entregar. Acá A confirma con un `updatedAt`
    anterior al de B, ya entregado. Con el cursor viejo esta prueba falla.
    """
    a = _programar(anon_client, ana, "c-a")
    b = _programar(anon_client, ana, "c-b")
    _, corte = _recorrer(anon_client, m4)

    pub_b = session.get(Publication, b)
    monkeypatch.setattr(
        transitions, "datetime", _RelojFijo(pub_b.updated_at - timedelta(seconds=1))
    )
    pub_a = session.get(Publication, a)
    assert transition_conditionally(session, pub_a, PublishState.CANCELLED)
    assert pub_a.updated_at < pub_b.updated_at

    filas, _ = _recorrer(anon_client, m4, cursor=corte)

    assert [(f["publishId"], f["state"], f["version"]) for f in filas] == [(a, "cancelled", 2)]


def test_un_lector_no_avanza_mas_alla_de_un_cambio_sin_confirmar(anon_client, m4, ana):
    """Mientras un cambio tiene turno y no confirmó, el lector no lo ve ni lo
    pasa de largo: el corte queda donde estaba y el cambio aparece después."""
    a = _programar(anon_client, ana, "c-a")
    _, corte = _recorrer(anon_client, m4)

    escritor = SessionLocal()
    pub = escritor.get(Publication, a)
    con_turno, confirmar = threading.Event(), threading.Event()
    commit_real = escritor.commit

    def commit_demorado():
        con_turno.set()
        assert confirmar.wait(10)
        commit_real()

    escritor.commit = commit_demorado
    hilo = threading.Thread(
        target=transition_conditionally, args=(escritor, pub, PublishState.CANCELLED)
    )
    hilo.start()
    try:
        assert con_turno.wait(5)
        durante = _pagina(anon_client, m4, cursor=corte)
        assert (durante["items"], durante["nextCursor"]) == ([], corte)
    finally:
        confirmar.set()
        hilo.join(10)
        escritor.close()

    filas, _ = _recorrer(anon_client, m4, cursor=corte)
    assert [(f["publishId"], f["state"]) for f in filas] == [(a, "cancelled")]


# --- Cambios entre páginas ----------------------------------------------------------


def test_un_cambio_entre_dos_paginas_aparece_con_su_ultima_version(
    anon_client, m4, ana, publisher, session
):
    """Lo que pidió el M4: una publicación cambia de estado entre dos páginas.

    `ids[0]` ya se entregó en la primera página y `ids[2]` todavía no. Las dos
    se publican antes de pedir la segunda. La segunda página trae las dos, una
    sola vez cada una y con su última versión; `ids[1]` no se repite.
    """
    ids = [_programar(anon_client, ana, f"c-{i}") for i in range(3)]

    p1 = _pagina(anon_client, m4, limit=2)
    assert [f["publishId"] for f in p1["items"]] == ids[:2]
    assert p1["hasMore"] is True

    execute_publication(ids[0])  # pending -> publishing -> published
    execute_publication(ids[2])

    p2 = _pagina(anon_client, m4, limit=2, cursor=p1["nextCursor"])

    assert [(f["publishId"], f["state"], f["version"]) for f in p2["items"]] == [
        (ids[0], "published", 3),
        (ids[2], "published", 3),
    ]
    assert p2["hasMore"] is False

    # La proyección que arma el M4 (gana la versión más alta) queda igual a la base.
    proyeccion = {}
    for fila in p1["items"] + p2["items"]:
        actual = proyeccion.get(fila["publishId"])
        if actual is None or fila["version"] > actual["version"]:
            proyeccion[fila["publishId"]] = fila
    session.expire_all()
    for publish_id in ids:
        pub = session.get(Publication, publish_id)
        assert (proyeccion[publish_id]["state"], proyeccion[publish_id]["version"]) == (
            pub.state,
            pub.version,
        )


def test_la_pagina_vacia_devuelve_el_mismo_corte(anon_client, m4, ana):
    _programar(anon_client, ana, "c-1")
    _, corte = _recorrer(anon_client, m4)

    vacia = _pagina(anon_client, m4, cursor=corte)

    assert vacia == {"items": [], "nextCursor": corte, "hasMore": False}


def test_sin_resultados_ni_cursor_el_corte_es_null(anon_client, m4):
    assert _pagina(anon_client, m4) == {"items": [], "nextCursor": None, "hasMore": False}


# --- Turnos ------------------------------------------------------------------------


def test_cada_cambio_toma_un_turno_mayor_que_los_confirmados(anon_client, ana, publisher, session):
    a = _programar(anon_client, ana, "c-a")
    b = _programar(anon_client, ana, "c-b")
    assert _seq(session, a) < _seq(session, b)

    execute_publication(a)  # dos cambios: publishing y published

    assert _seq(session, a) > _seq(session, b)
    contador = session.get(PublicationChangeCounter, COUNTER_ID)
    session.refresh(contador)
    assert contador.value == _seq(session, a) == 4


def test_los_cambios_por_el_orm_tambien_toman_turno(session):
    pub = Publication(
        id=str(uuid.uuid4()),
        content_id="c-orm",
        schedule_at=datetime.now(timezone.utc) + timedelta(hours=1),
        timezone="UTC",
        owner_id="user-ana",
    )
    session.add(pub)
    session.commit()
    al_insertar = pub.change_seq
    assert al_insertar == 1

    pub.last_error = "X: editado a mano"
    session.commit()
    assert pub.change_seq == al_insertar + 1

    session.commit()  # sin cambios: no toma turno
    assert pub.change_seq == al_insertar + 1


def test_una_transicion_perdida_no_mueve_la_fila(anon_client, ana, session):
    """La carrera perdida de US-C6 deja un hueco en el contador, no una fila
    con turno nuevo y estado viejo."""
    publish_id = _programar(anon_client, ana, "c-1")
    vieja = SessionLocal()
    try:
        obsoleta = vieja.get(Publication, publish_id)  # la lee en pending

        actual = session.get(Publication, publish_id)
        assert transition_conditionally(session, actual, PublishState.CANCELLED)
        turno = _seq(session, publish_id)

        assert not transition_conditionally(vieja, obsoleta, PublishState.PUBLISHING)
    finally:
        vieja.close()

    pub = session.get(Publication, publish_id)
    assert (pub.state, pub.version, _seq(session, publish_id)) == ("cancelled", 2, turno)


# --- Cursores ----------------------------------------------------------------------


def test_el_cursor_es_opaco_y_estable():
    texto = encode_cursor(Cursor(42))

    assert decode_cursor(texto) == Cursor(42)
    assert encode_cursor(Cursor(42)) == texto


def test_un_cursor_anterior_al_issue_23_se_sigue_aceptando(anon_client, m4, ana, session):
    """Un cursor `(updatedAt, publishId)` guardado antes del cambio retoma sin
    perder nada y la respuesta ya trae un cursor nuevo."""
    ids = [_programar(anon_client, ana, f"c-{i}") for i in range(3)]
    segunda = session.get(Publication, ids[1])
    viejo = encode_legacy_cursor(LegacyCursor(segunda.updated_at, segunda.id))

    body = _pagina(anon_client, m4, cursor=viejo)

    assert [f["publishId"] for f in body["items"]] == [ids[2]]
    assert isinstance(decode_cursor(body["nextCursor"]), Cursor)


def test_un_cursor_anterior_sin_nada_nuevo_devuelve_el_corte_actual(anon_client, m4, ana, session):
    ids = [_programar(anon_client, ana, f"c-{i}") for i in range(2)]
    ultima = session.get(Publication, ids[1])
    viejo = encode_legacy_cursor(LegacyCursor(ultima.updated_at, ultima.id))

    body = _pagina(anon_client, m4, cursor=viejo)

    assert body["items"] == []
    assert decode_cursor(body["nextCursor"]) == Cursor(_seq(session, ids[1]))
    # Lo que cambie después aparece desde ese corte.
    nueva = _programar(anon_client, ana, "c-nueva")
    siguiente = _pagina(anon_client, m4, cursor=body["nextCursor"])
    assert [f["publishId"] for f in siguiente["items"]] == [nueva]
