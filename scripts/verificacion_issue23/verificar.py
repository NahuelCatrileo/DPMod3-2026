"""Issue #23 · Historial de publicaciones del M3 para el M4, de extremo a extremo.

Corre dentro de la imagen del M3, en la misma red que el módulo, PostgreSQL y
RabbitMQ (lo lanza run.sh). El M3 corre con el scheduler real y el publicador
simulado sin fallos.

Pasos:
  1. Dos cuentas reales y dos clientes de servicio: `module-4` con
     `role: publish-reader` y `module-1` sin ese rol. Una cola propia enlazada
     a `m3.publish.#` antes de programar, como la del M4.
  2. La primera cuenta programa una publicación. Aparece en su historial con
     los campos del contrato y queda fuera del historial de la segunda, aunque
     esta pida `ownerId` de la primera. El M4 la ve con el dueño correcto.
  3. Paginación: `limit`, `cursor`, `nextCursor` y `hasMore`, página vacía y
     errores 422.
  4. Cambio entre páginas con el scheduler real: una publicación ya entregada
     y otra todavía no se publican entre la página 1 y la 2.
  5. Proyección del M4 guiada por eventos: con cada evento de RabbitMQ se
     sincroniza desde el último corte y el evento tiene que estar reflejado.
     Al final la proyección es igual a la base.
  6. Carrera en PostgreSQL: un cambio toma turno y demora su commit mientras
     otra cuenta programa y el M4 lee. El cambio demorado no puede perderse.
     Con el cursor anterior al issue #23 se perdía (SOLO_CARRERA=1 con
     M3_REF=origin/dev lo reproduce).
  7. Eliminaciones: ninguna fila de `publication` se borra en todo el flujo.
  8. Escribe la evidencia anonimizada en /salida.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import pika
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.domain.states import PublishState
from app.infra.models import Publication
from app.services.transitions import transition_conditionally

M3 = os.environ["M3_URL"]
AMQP_URL = os.environ["AMQP_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]
EXCHANGE = os.environ.get("AMQP_EXCHANGE", "pubtube.events")
SALIDA = os.environ.get("SALIDA", "/salida/evidencia-historial.json")
SOLO_CARRERA = os.environ.get("SOLO_CARRERA") == "1"
M3_VERSION = os.environ.get("M3_VERSION", "desconocida")

CAMPOS = {
    "publishId",
    "contentId",
    "ownerId",
    "state",
    "scheduleAt",
    "timezone",
    "attempts",
    "version",
    "youtubeVideoId",
    "lastError",
    "correlationId",
    "createdAt",
    "updatedAt",
}

fallas: list[str] = []


def check(condicion: bool, descripcion: str, detalle: object = "") -> None:
    sufijo = f" -> {detalle}" if detalle != "" else ""
    print(f"{'OK  ' if condicion else 'FALLA'} {descripcion}{sufijo}", flush=True)
    if not condicion:
        fallas.append(descripcion)


def http(metodo, ruta, *, token=None, json_body=None, form=None, headers=None, timeout=20):
    datos, cabeceras = None, dict(headers or {})
    if json_body is not None:
        datos = json.dumps(json_body).encode()
        cabeceras["Content-Type"] = "application/json"
    if form is not None:
        datos = urllib.parse.urlencode(form).encode()
        cabeceras["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        cabeceras["Authorization"] = f"Bearer {token}"
    pedido = urllib.request.Request(M3 + ruta, data=datos, headers=cabeceras, method=metodo)
    try:
        with urllib.request.urlopen(pedido, timeout=timeout) as r:
            cuerpo = r.read()
            return r.status, json.loads(cuerpo) if cuerpo else None
    except urllib.error.HTTPError as e:
        cuerpo = e.read()
        return e.code, json.loads(cuerpo) if cuerpo else None


def usuario(nombre: str, sufijo: str) -> dict:
    email = f"{nombre}-{sufijo}@verif.local"
    status, _ = http(
        "POST",
        "/api/auth/register",
        json_body={"displayName": nombre, "email": email, "password": "clave-verif-123"},
    )
    check(status == 201, f"registro de {nombre}", status)
    status, body = http(
        "POST", "/api/auth/login", json_body={"email": email, "password": "clave-verif-123"}
    )
    check(status == 200, f"login de {nombre}", status)
    token = body["access_token"]
    _, me = http("GET", "/api/auth/me", token=token)
    return {"nombre": nombre, "token": token, "id": me["data"]["id"]}


def servicio(client_id: str, secret: str) -> str:
    status, body = http(
        "POST",
        "/api/auth/token",
        form={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret},
    )
    check(status == 200, f"token de servicio de {client_id}", status)
    return body["access_token"]


def programar(token, contenido, *, en: timedelta, tz="UTC", correlacion=None):
    cuando = (datetime.now(timezone.utc) + en).replace(microsecond=0)
    pedido = {
        "contentId": contenido,
        "scheduleAt": cuando.isoformat().replace("+00:00", "Z"),
        "timezone": tz,
    }
    cabeceras = {"X-Correlation-Id": correlacion} if correlacion else {}
    status, body = http(
        "POST", "/api/publish/schedule", token=token, json_body=pedido, headers=cabeceras
    )
    return status, body, pedido


def listar(token, **params):
    consulta = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, True)
    return http("GET", "/api/publish" + (f"?{consulta}" if consulta else ""), token=token)


def recorrer(token, cursor=None, limit=50, **filtros):
    """Páginas hasta `hasMore: false`. Devuelve filas, último cursor y los `hasMore`."""
    filas, banderas = [], []
    while True:
        status, body = listar(token, cursor=cursor, limit=limit, **filtros)
        assert status == 200, (status, body)
        filas += body["items"]
        banderas.append(body["hasMore"])
        cursor = body["nextCursor"]
        if not body["hasMore"]:
            return filas, cursor, banderas


class Proyeccion:
    """Lo que el M4 guarda: una fila por publicación y el corte (watermark).

    Una fila solo reemplaza a otra si trae una `version` mayor. El corte es el
    último `nextCursor`; se guarda junto con las filas.
    """

    def __init__(self) -> None:
        self.filas: dict[str, dict] = {}
        self.corte: str | None = None

    def aplicar(self, fila: dict) -> None:
        actual = self.filas.get(fila["publishId"])
        if actual is None or fila["version"] > actual["version"]:
            self.filas[fila["publishId"]] = fila

    def sincronizar(self, token: str) -> int:
        filas, cursor, _ = recorrer(token, cursor=self.corte, limit=200)
        for fila in filas:
            self.aplicar(fila)
        self.corte = cursor or self.corte
        return len(filas)

    def buscar(self, content_id: str, correlation_id: str) -> list[dict]:
        return [
            f
            for f in self.filas.values()
            if f["contentId"] == content_id and f["correlationId"] == correlation_id
        ]


def estado_en_base(engine) -> dict[str, tuple[str, int]]:
    with engine.connect() as conn:
        return {
            fila.id: (fila.state, fila.version)
            for fila in conn.execute(text("SELECT id, state, version FROM publication"))
        }


def esperar(condicion, segundos: float, paso: float = 0.2) -> bool:
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        if condicion():
            return True
        time.sleep(paso)
    return condicion()


# --- Anonimización ---------------------------------------------------------------

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def anonimizar(dato, cuentas: dict[str, str], sufijo: str):
    """Cambia ids reales por alias estables: cuenta-A, publish-1, correlation-1."""
    alias: dict[str, str] = dict(cuentas)
    cuenta_por_tipo: dict[str, int] = {}

    def alias_de(valor: str, tipo: str) -> str:
        if valor not in alias:
            cuenta_por_tipo[tipo] = cuenta_por_tipo.get(tipo, 0) + 1
            alias[valor] = f"{tipo}-{cuenta_por_tipo[tipo]}"
        return alias[valor]

    def recorrer_dato(x, clave=None):
        if isinstance(x, dict):
            return {k: recorrer_dato(v, k) for k, v in x.items()}
        if isinstance(x, list):
            return [recorrer_dato(v, clave) for v in x]
        if isinstance(x, str):
            x = x.replace(sufijo, "xxxx")
            if clave == "publishId" and _UUID.fullmatch(x):
                return alias_de(x, "publish")
            if clave in ("correlationId", "X-Correlation-Id") and _UUID.fullmatch(x):
                return alias_de(x, "correlation")
            if x in alias:
                return alias[x]
            return _UUID.sub(lambda m: alias.get(m.group(0), "<uuid>"), x)
        return x

    return recorrer_dato(dato)


# --- Pasos -------------------------------------------------------------------------


def paso_recien_programada(ana, beto, m4, m1, sufijo, evidencia) -> str:
    print("--- 2. Publicación recién programada y alcance por cuenta", flush=True)
    correlacion = str(uuid.uuid4())
    status, body, pedido = programar(
        ana["token"],
        f"c-dashboard-{sufijo}",
        en=timedelta(hours=2),
        tz="America/Santiago",
        correlacion=correlacion,
    )
    check(status == 202, "ana programa desde la API (como la UI)", status)
    publish_id = body["publishId"]

    status, pagina = listar(ana["token"], limit=10)
    check(status == 200, "historial de ana con su token", status)
    propias = [f for f in pagina["items"] if f["publishId"] == publish_id]
    check(len(propias) == 1, "la publicación aparece una vez en el historial de ana")
    fila = propias[0]
    check(set(fila) == CAMPOS, "la fila trae exactamente los campos del contrato", sorted(fila))
    check(fila["ownerId"] == ana["id"], "ownerId es el id de la cuenta de ana (GET /auth/me)")
    check(
        (fila["state"], fila["version"], fila["attempts"]) == ("pending", 1, 0),
        "recién programada: state pending, version 1, attempts 0",
        (fila["state"], fila["version"], fila["attempts"]),
    )
    check(fila["correlationId"] == correlacion, "correlationId es el X-Correlation-Id enviado")
    check(fila["contentId"] == pedido["contentId"], "contentId es el enviado")
    check(fila["timezone"] == "America/Santiago", "timezone es la IANA enviada")
    check(
        fila["scheduleAt"] == pedido["scheduleAt"],
        "scheduleAt en UTC con sufijo Z, igual al pedido",
        fila["scheduleAt"],
    )
    for campo in ("createdAt", "updatedAt"):
        check(fila[campo].endswith("Z"), f"{campo} en UTC con sufijo Z", fila[campo])
    check(
        datetime.fromisoformat(fila["createdAt"]) <= datetime.fromisoformat(fila["updatedAt"]),
        "createdAt <= updatedAt",
    )
    check(
        (fila["youtubeVideoId"], fila["lastError"]) == (None, None),
        "youtubeVideoId y lastError en null",
    )

    status, de_beto = listar(beto["token"])
    check(status == 200, "historial de beto con su token", status)
    check(
        publish_id not in {f["publishId"] for f in de_beto["items"]},
        "la publicación de ana no aparece en el historial de beto",
    )
    status, beto_pide_ana = listar(beto["token"], ownerId=ana["id"])
    check(
        (status, beto_pide_ana) == (200, {"items": [], "nextCursor": None, "hasMore": False}),
        "beto con ownerId de ana: 200 y lista vacía (ownerId reduce, no amplía)",
        (status, beto_pide_ana),
    )
    status, _ = http("GET", f"/api/publish/{publish_id}/status", token=beto["token"])
    check(status == 404, "beto no puede consultar el /status de la publicación de ana", status)

    status, de_m4 = listar(m4, contentId=pedido["contentId"], correlationId=correlacion)
    check(
        status == 200
        and [(f["publishId"], f["ownerId"]) for f in de_m4["items"]] == [(publish_id, ana["id"])],
        "module-4 (publish-reader) la encuentra por contentId + correlationId con su dueño",
    )
    status, m4_beto = listar(m4, ownerId=beto["id"])
    check(
        status == 200 and publish_id not in {f["publishId"] for f in m4_beto["items"]},
        "module-4 con ownerId de beto no la incluye",
    )
    status, prohibido = listar(m1)
    check(
        status == 403 and prohibido["code"] == "UNAUTHORIZED",
        "un servicio sin publish-reader recibe 403 UNAUTHORIZED",
        status,
    )
    status, _ = listar(None)
    check(status == 401, "sin token: 401", status)

    evidencia["recienProgramada"] = {
        "pedido": {
            "metodo": "POST /api/publish/schedule",
            "cabeceras": {"X-Correlation-Id": correlacion},
            "cuerpo": pedido,
        },
        "respuesta202": body,
        "historialDeLaCuenta": {
            "pedido": "GET /api/publish?limit=10 (token de la cuenta A)",
            "respuesta": pagina,
        },
        "historialDeOtraCuenta": {
            "pedido": "GET /api/publish?ownerId=<cuenta-A> (token de la cuenta B)",
            "respuesta": beto_pide_ana,
        },
        "servicioSinRolDeLectura": {"pedido": "GET /api/publish", "respuesta403": prohibido},
    }
    return publish_id


def paso_paginacion(ana, sufijo, evidencia) -> None:
    print("--- 3. Paginación", flush=True)
    for i in range(4):
        status, _, _ = programar(ana["token"], f"c-pag-{i}-{sufijo}", en=timedelta(hours=2))
        check(status == 202, f"ana programa c-pag-{i}", status)

    filas, cursor, banderas = recorrer(ana["token"], limit=2)
    ids = [f["publishId"] for f in filas]
    check(len(ids) == len(set(ids)) == 5, "5 filas en total, ninguna repetida", len(ids))
    check(banderas == [True, True, False], "hasMore: true, true, false", banderas)

    status, vacia = listar(ana["token"], cursor=cursor)
    check(
        (status, vacia) == (200, {"items": [], "nextCursor": cursor, "hasMore": False}),
        "sin cambios, el mismo cursor devuelve items vacío y el mismo nextCursor",
    )
    status, invalido = listar(ana["token"], cursor="no-es-un-cursor")
    check(
        status == 422 and invalido["code"] == "INVALID_METADATA",
        "cursor alterado: 422 INVALID_METADATA",
        status,
    )
    for limit in (0, 201):
        status, _ = listar(ana["token"], limit=limit)
        check(status == 422, f"limit={limit}: 422", status)

    _, primera = listar(ana["token"], limit=2)
    evidencia["paginacion"] = {
        "pedido": "GET /api/publish?limit=2 (token de la cuenta A, 5 publicaciones)",
        "primeraPagina": primera,
        "hasMorePorPagina": banderas,
        "paginaVaciaConElUltimoCursor": vacia,
    }


def paso_cambio_entre_paginas_y_eventos(beto, m4, canal, cola, engine, sufijo, evidencia):
    print("--- 4. Cambio entre páginas con el scheduler real", flush=True)
    _, c0, _ = recorrer(m4)

    status, body_x, _ = programar(beto["token"], f"c-x-{sufijo}", en=timedelta(seconds=3))
    check(status == 202, "beto programa X para dentro de 3 s", status)
    status, body_y, _ = programar(beto["token"], f"c-y-{sufijo}", en=timedelta(seconds=5))
    check(status == 202, "beto programa Y para dentro de 5 s", status)
    x, y = body_x["publishId"], body_y["publishId"]

    status, p1 = listar(m4, cursor=c0, limit=1)
    check(
        [(f["publishId"], f["state"], f["version"]) for f in p1["items"]] == [(x, "pending", 1)]
        and p1["hasMore"] is True,
        "página 1 (limit=1): X pendiente, version 1, hasMore true",
        [(f["publishId"][:8], f["state"], f["version"]) for f in p1["items"]],
    )

    print("--- 5. Proyección del M4 guiada por eventos", flush=True)
    proyeccion = Proyeccion()
    proyeccion.sincronizar(m4)  # arranque: todo lo anterior y el corte
    finales_esperados = {x, y}
    vistos_finales: set[str] = set()
    eventos = resueltos = 0
    limite = time.monotonic() + 60
    while time.monotonic() < limite and vistos_finales != finales_esperados:
        metodo, _, cuerpo = canal.basic_get(cola, auto_ack=True)
        if metodo is None:
            time.sleep(0.1)
            continue
        evento = json.loads(cuerpo)
        eventos += 1
        proyeccion.sincronizar(m4)  # desde el último corte, nada más
        filas = proyeccion.buscar(evento["payload"]["contentId"], evento["correlationId"])
        esperado = {
            "m3.publish.scheduled": {"pending", "publishing", "published", "failed"},
            "m3.publish.completed": {"published"},
            "m3.publish.failed": {"failed"},
        }[evento["type"]]
        if (
            len(filas) == 1
            and filas[0]["ownerId"] == evento["payload"]["ownerId"]
            and filas[0]["state"] in esperado
        ):
            resueltos += 1
        else:
            check(False, f"evento {evento['type']} reflejado tras sincronizar", filas)
        if (
            evento["type"] == "m3.publish.completed"
            and filas
            and filas[0]["publishId"] in finales_esperados
        ):
            vistos_finales.add(filas[0]["publishId"])
    check(vistos_finales == finales_esperados, "llegaron publish.completed de X e Y")
    check(
        eventos > 0 and resueltos == eventos,
        "cada evento quedó reflejado en la proyección al sincronizar desde el corte",
        f"{resueltos}/{eventos}",
    )

    p2_filas, _, banderas = recorrer(m4, cursor=p1["nextCursor"], limit=1)
    por_id: dict[str, list[tuple[str, int]]] = {}
    for f in p2_filas:
        por_id.setdefault(f["publishId"], []).append((f["state"], f["version"]))
    check(
        por_id.get(y) == [("published", 3)],
        "Y (no entregada en la página 1) aparece una sola vez y con su última versión",
        por_id.get(y),
    )
    check(
        por_id.get(x) == [("published", 3)],
        "X (ya entregada) reaparece una vez con version 3",
        por_id.get(x),
    )
    check(set(por_id) == {x, y}, "después del corte de la página 1 solo cambiaron X e Y")

    proyeccion.sincronizar(m4)
    base = estado_en_base(engine)
    diferencias = {
        k: (v, (proyeccion.filas.get(k) or {}).get("state"))
        for k, v in base.items()
        if (proyeccion.filas.get(k) or {}).get("version") != v[1]
        or proyeccion.filas[k]["state"] != v[0]
    }
    check(
        not diferencias and len(proyeccion.filas) == len(base),
        "la proyección guiada por eventos es igual a la base (todas las filas, misma versión)",
        f"{len(proyeccion.filas)} filas, diferencias: {len(diferencias)}",
    )

    evidencia["cambioEntrePaginas"] = {
        "descripcion": (
            "X e Y se programan; la página 1 (limit=1) entrega X pendiente. El scheduler "
            "publica las dos y la página 2 se pide con el nextCursor de la página 1."
        ),
        "pagina1": p1,
        "siguientesPaginas": p2_filas,
        "hasMorePorPagina": banderas,
    }
    evidencia["proyeccionGuiadaPorEventos"] = {
        "eventosProcesados": eventos,
        "eventosReflejadosTrasSincronizar": resueltos,
        "filasProyectadas": len(proyeccion.filas),
        "filasEnLaBase": len(base),
    }


def paso_carrera(ana, beto, m4, engine, sufijo, evidencia) -> None:
    print("--- 6. Carrera: un cambio demora su commit mientras otro confirma", flush=True)
    status, body_p, _ = programar(ana["token"], f"c-carrera-p-{sufijo}", en=timedelta(hours=2))
    check(status == 202, "ana programa P", status)
    p = body_p["publishId"]
    _, corte, _ = recorrer(m4)

    sesion = Session(engine, expire_on_commit=False)
    pub = sesion.get(Publication, p)
    con_turno, confirmar = threading.Event(), threading.Event()
    commit_real = sesion.commit

    def commit_demorado():
        con_turno.set()
        confirmar.wait(30)
        commit_real()

    sesion.commit = commit_demorado
    resultado: dict[str, object] = {}

    def escribir_p():
        resultado["p"] = transition_conditionally(sesion, pub, PublishState.CANCELLED)

    def programar_q():
        resultado["q"] = programar(beto["token"], f"c-carrera-q-{sufijo}", en=timedelta(hours=2))

    hilo_p = threading.Thread(target=escribir_p)
    hilo_p.start()
    check(con_turno.wait(10), "P escribió su cambio y demora el commit")

    hilo_q = threading.Thread(target=programar_q)
    hilo_q.start()
    hilo_q.join(2.0)
    q_antes = not hilo_q.is_alive()

    status, r1 = listar(m4, cursor=corte, limit=200)
    lectura_durante = [(f["publishId"], f["state"]) for f in r1["items"]]

    confirmar.set()
    hilo_p.join(20)
    hilo_q.join(20)
    sesion.close()
    check(resultado.get("p") is True, "P quedó cancelada")
    status_q, body_q, _ = resultado.get("q") or (None, {}, None)
    check(status_q == 202, "beto programó Q", status_q)
    q = (body_q or {}).get("publishId")

    r2, _, _ = recorrer(m4, cursor=r1["nextCursor"])
    vistos = r1["items"] + r2
    estados_p = [f["state"] for f in vistos if f["publishId"] == p]
    check(
        "cancelled" in estados_p,
        "el cambio de P, confirmado después, aparece desde el corte (no se saltea)",
        estados_p,
    )
    check(any(f["publishId"] == q for f in vistos), "Q también aparece")
    print(
        f"     Q confirmó antes que P: {q_antes} "
        "(con el turno de ADR-0014 espera a P; con el cursor anterior no)",
        flush=True,
    )

    alias = {p: "P", q: "Q"}
    evidencia["carrera"] = {
        "descripcion": (
            "P toma turno (pending -> cancelled) y demora su commit; mientras, la cuenta B "
            "programa Q y el M4 lee desde su corte. Después confirma P y el M4 lee desde el "
            "nextCursor de esa lectura."
        ),
        "qConfirmoAntesQueP": q_antes,
        "lecturaMientrasPNoConfirmaba": [(alias.get(i, i), s) for i, s in lectura_durante],
        "lecturaDespues": [(alias.get(f["publishId"], "?"), f["state"]) for f in r2],
        "pApareceCancelada": "cancelled" in estados_p,
    }


def paso_eliminaciones(engine, evidencia) -> None:
    print("--- 7. Eliminaciones", flush=True)
    time.sleep(1.5)  # PostgreSQL publica las estadísticas con hasta 1 s de demora
    with engine.connect() as conn:
        ins, upd, dele = conn.execute(
            text(
                "SELECT n_tup_ins, n_tup_upd, n_tup_del FROM pg_stat_user_tables "
                "WHERE relname = 'publication'"
            )
        ).one()
    check(ins > 0 and upd > 0, "las estadísticas de publication están al día", (ins, upd))
    check(dele == 0, "ninguna fila de publication se borró en todo el flujo", dele)
    evidencia["eliminaciones"] = {"insertadas": ins, "actualizadas": upd, "borradas": dele}


def main() -> int:
    sufijo = uuid.uuid4().hex[:8]
    engine = create_engine(DATABASE_URL)
    evidencia: dict[str, object] = {
        "issue": 23,
        "fecha": datetime.now(timezone.utc).date().isoformat(),
        "m3": M3_VERSION,
        "alembic": subprocess.run(
            ["alembic", "current"], capture_output=True, text=True, cwd="/app"
        ).stdout.strip(),
    }

    print("--- 1. Cuentas, clientes y cola", flush=True)
    conexion = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
    canal = conexion.channel()
    canal.exchange_declare(exchange=EXCHANGE, exchange_type="topic", durable=True)
    cola = canal.queue_declare(queue="", exclusive=True).method.queue
    canal.queue_bind(queue=cola, exchange=EXCHANGE, routing_key="m3.publish.#")

    ana, beto = usuario("ana", sufijo), usuario("beto", sufijo)
    m4 = servicio("module-4", os.environ["M4_CLIENT_SECRET"])
    check(ana["id"] != beto["id"], "las dos cuentas tienen id distinto")

    if SOLO_CARRERA:
        paso_carrera(ana, beto, m4, engine, sufijo, evidencia)
    else:
        m1 = servicio("module-1", os.environ["M1_CLIENT_SECRET"])
        paso_recien_programada(ana, beto, m4, m1, sufijo, evidencia)
        paso_paginacion(ana, sufijo, evidencia)
        paso_cambio_entre_paginas_y_eventos(beto, m4, canal, cola, engine, sufijo, evidencia)
        paso_carrera(ana, beto, m4, engine, sufijo, evidencia)
        paso_eliminaciones(engine, evidencia)

        cuentas = {ana["id"]: "cuenta-A", beto["id"]: "cuenta-B"}
        with open(SALIDA, "w", encoding="utf-8") as f:
            json.dump(anonimizar(evidencia, cuentas, sufijo), f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"Evidencia anonimizada: {SALIDA}", flush=True)

    conexion.close()
    total = "carrera" if SOLO_CARRERA else "verificación completa"
    if fallas:
        print(f"\n{len(fallas)} chequeo(s) fallaron en la {total}:")
        for f in fallas:
            print(f"  - {f}")
        return 1
    print(f"\nTodo OK ({total}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
