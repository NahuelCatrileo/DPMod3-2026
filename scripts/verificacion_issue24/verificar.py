"""Issue #24 · `payload.ownerId` en los eventos, de extremo a extremo.

Corre dentro de la imagen del M3, en la misma red que el módulo, PostgreSQL y
RabbitMQ (lo lanza run.sh). El M3 corre con el scheduler real y el publicador
simulado (`MOCK_FAILURE_RATE=0.5`, `MOCK_FAILURE_CODE=OAUTH_ERROR`): el
resultado de cada contenido es determinista, así que se eligen `contentId`
que se publican y otros que fallan.

Pasos:
  1. Dos cuentas reales (registro, login, `GET /api/auth/me`).
  2. Cola propia enlazada a `m3.publish.#`, como la de M4, antes de programar.
  3. Cada cuenta programa una publicación que se publica y otra que falla;
     `ana` además una lejana (solo `publish.scheduled`).
  4. Dos filas sin dueño (como las anteriores a la migración 0003), escritas
     directo en la base: una sin job, que la reconciliación periódica
     reprograma y se publica, y otra vencida, que la reconciliación marca
     `failed`.
  5. Cada evento recibido se compara con la fila persistida en PostgreSQL y
     con `GET /api/publish` del cliente `module-4`.
  6. Se arma la Actividad de cada cuenta como lo hace M4 (eventos de
     `module-3` con su `ownerId`) y se comprueba el aislamiento.
  7. Se escribe un ejemplo anonimizado de cada tipo en /salida.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import pika
from sqlalchemy import create_engine, text

from app.infra.publishers.mock import _bucket  # misma regla que el M3

M3 = os.environ["M3_URL"]
AMQP_URL = os.environ["AMQP_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]
EXCHANGE = os.environ.get("AMQP_EXCHANGE", "pubtube.events")
FAILURE_RATE = float(os.environ["MOCK_FAILURE_RATE"])
SALIDA = os.environ.get("SALIDA", "/salida/evidencia-owner-id.json")

fallas: list[str] = []


def check(condicion: bool, descripcion: str, detalle: object = "") -> None:
    sufijo = f" -> {detalle}" if detalle != "" else ""
    print(f"{'OK  ' if condicion else 'FALLA'} {descripcion}{sufijo}")
    if not condicion:
        fallas.append(descripcion)


def http(metodo, ruta, *, token=None, json_body=None, form=None, headers=None):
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
        with urllib.request.urlopen(pedido, timeout=10) as r:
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


def content_id(base: str, falla: bool) -> str:
    """Primer `base-N` que el publicador simulado hace fallar (o publicar)."""
    for n in range(1000):
        candidato = f"{base}-{n}"
        if (_bucket(candidato) < FAILURE_RATE) == falla:
            return candidato
    raise RuntimeError(f"sin contentId para {base}")


def fila_sin_dueno(engine, contenido: str, schedule_at: datetime) -> str:
    publish_id, correlacion = str(uuid.uuid4()), str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO publication (id, content_id, state, schedule_at, timezone, "
                "attempts, correlation_id, owner_id, version, created_at, updated_at) "
                "VALUES (:id, :c, 'pending', :s, 'UTC', 0, :corr, NULL, 1, now(), now())"
            ),
            {"id": publish_id, "c": contenido, "s": schedule_at, "corr": correlacion},
        )
    return correlacion


def dueno_persistido(engine, contenido: str) -> tuple[bool, str | None]:
    with engine.connect() as conn:
        filas = conn.execute(
            text("SELECT owner_id FROM publication WHERE content_id = :c"), {"c": contenido}
        ).all()
    return len(filas) == 1, (filas[0][0] if filas else None)


def anonimizar(envelope: dict, reemplazos: dict[str, str]) -> dict:
    texto = json.dumps(envelope)
    for real, alias in reemplazos.items():
        texto = texto.replace(real, alias)
    return json.loads(texto)


def main() -> int:
    sufijo = uuid.uuid4().hex[:8]
    engine = create_engine(DATABASE_URL)

    conexion = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
    canal = conexion.channel()
    canal.exchange_declare(exchange=EXCHANGE, exchange_type="topic", durable=True)
    cola = canal.queue_declare(queue="", exclusive=True).method.queue
    canal.queue_bind(queue=cola, exchange=EXCHANGE, routing_key="m3.publish.#")

    ana, beto = usuario("ana", sufijo), usuario("beto", sufijo)
    m4 = servicio("module-4", os.environ["M4_CLIENT_SECRET"])
    check(ana["id"] != beto["id"], "las dos cuentas tienen id distinto")

    # contentId -> {dueño esperado, correlationId, tipos esperados}
    esperado: dict[str, dict] = {}
    pronto = (datetime.now(timezone.utc) + timedelta(seconds=4)).isoformat()
    lejos = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    planes = [
        (ana, "ok", pronto, False, ["m3.publish.scheduled", "m3.publish.completed"]),
        (ana, "error", pronto, True, ["m3.publish.scheduled", "m3.publish.failed"]),
        (ana, "lejos", lejos, False, ["m3.publish.scheduled"]),
        (beto, "ok", pronto, False, ["m3.publish.scheduled", "m3.publish.completed"]),
        (beto, "error", pronto, True, ["m3.publish.scheduled", "m3.publish.failed"]),
    ]
    for u, etiqueta, cuando, falla, tipos in planes:
        contenido = content_id(f"c-{u['nombre']}-{etiqueta}-{sufijo}", falla)
        correlacion = str(uuid.uuid4())
        status, body = http(
            "POST",
            "/api/publish/schedule",
            token=u["token"],
            json_body={"contentId": contenido, "scheduleAt": cuando, "timezone": "UTC"},
            headers={"X-Correlation-Id": correlacion},
        )
        check(status == 202, f"{u['nombre']} programa {etiqueta}", status)
        esperado[contenido] = {"dueño": u["id"], "correlationId": correlacion, "tipos": tipos}

    # Sin dueño: una sin job (la reprograma la reconciliación periódica) y una
    # vencida (la reconciliación la marca failed). Nunca emiten scheduled.
    legado_ok = content_id(f"c-legado-ok-{sufijo}", False)
    esperado[legado_ok] = {
        "dueño": None,
        "correlationId": fila_sin_dueno(
            engine, legado_ok, datetime.now(timezone.utc) + timedelta(seconds=2)
        ),
        "tipos": ["m3.publish.completed"],
    }
    legado_vencido = f"c-legado-vencido-{sufijo}"
    esperado[legado_vencido] = {
        "dueño": None,
        "correlationId": fila_sin_dueno(
            engine, legado_vencido, datetime.now(timezone.utc) - timedelta(hours=2)
        ),
        "tipos": ["m3.publish.failed"],
    }

    total = sum(len(e["tipos"]) for e in esperado.values())
    recibidos, limite = [], time.time() + 60
    while time.time() < limite and len(recibidos) < total:
        metodo, props, cuerpo = canal.basic_get(queue=cola, auto_ack=True)
        if metodo is None:
            time.sleep(0.5)
            continue
        recibidos.append((metodo.routing_key, props, json.loads(cuerpo)))
    conexion.close()

    por_contenido: dict[str, list[str]] = {}
    for _, _, env in recibidos:
        por_contenido.setdefault(env["payload"]["contentId"], []).append(env["type"])
    completos = all(
        sorted(por_contenido.get(c, [])) == sorted(e["tipos"]) for c, e in esperado.items()
    )
    check(
        len(recibidos) == total and completos,
        f"llegan los {total} eventos esperados a la cola m3.publish.#",
        sorted(env["type"] for _, _, env in recibidos),
    )

    for rk, props, env in recibidos:
        contenido = env["payload"].get("contentId")
        caso = esperado.get(contenido)
        etiqueta = f"{env['type']} de {contenido}"
        if caso is None:
            check(False, f"evento inesperado: {etiqueta}")
            continue
        check(rk == env["type"], f"routing key de {etiqueta}", rk)
        check(
            env["correlationId"] == props.correlation_id == caso["correlationId"],
            f"correlationId vigente en {etiqueta}",
        )
        check(
            env["version"] == 1 and env["source"] == "module-3" and props.message_id == env["id"],
            f"envelope v1 de module-3 con message_id en {etiqueta}",
        )
        check("ownerId" in env["payload"], f"payload.ownerId presente en {etiqueta}")
        una, en_base = dueno_persistido(engine, contenido)
        owner = env["payload"].get("ownerId")
        check(
            una and owner == en_base == caso["dueño"],
            f"ownerId == propietario persistido en {etiqueta}",
            owner,
        )
        status, body = http(
            "GET",
            "/api/publish?"
            + urllib.parse.urlencode(
                {"contentId": contenido, "correlationId": env["correlationId"]}
            ),
            token=m4,
        )
        items = body["items"] if status == 200 else []
        check(
            len(items) == 1 and items[0]["ownerId"] == owner,
            f"ownerId == GET /api/publish en {etiqueta}",
        )

    # Actividad como la arma M4: eventos de module-3 con el ownerId de la cuenta.
    for u, otra in ((ana, beto), (beto, ana)):
        actividad = {
            env["payload"]["contentId"]
            for _, _, env in recibidos
            if env["source"] == "module-3" and env["payload"].get("ownerId") == u["id"]
        }
        propias = {c for c, e in esperado.items() if e["dueño"] == u["id"]}
        check(actividad == propias, f"Actividad de {u['nombre']}: solo sus publicaciones")
        check(
            not any(e["dueño"] == otra["id"] for c, e in esperado.items() if c in actividad),
            f"Actividad de {u['nombre']}: nada de {otra['nombre']}",
        )
    cuentas = (ana["id"], beto["id"])
    sin_dueno = [env for _, _, env in recibidos if env["payload"].get("ownerId") not in cuentas]
    check(
        {env["payload"]["contentId"] for env in sin_dueno} == {legado_ok, legado_vencido}
        and all(env["payload"]["ownerId"] is None for env in sin_dueno),
        "las publicaciones sin dueño salen con ownerId null y en ninguna Actividad",
    )

    # Ejemplos anonimizados: ids de cuenta, contentId y correlationId fijos.
    reemplazos = {
        ana["id"]: "00000000-0000-4000-8000-00000000a0a0",
        beto["id"]: "00000000-0000-4000-8000-00000000b0b0",
    }
    for i, (contenido, caso) in enumerate(sorted(esperado.items()), start=1):
        reemplazos[caso["correlationId"]] = f"00000000-0000-4000-9000-{i:012d}"
        reemplazos[contenido] = f"c-ejemplo-{i}"
    ejemplos: dict[str, dict] = {}
    for _, _, env in recibidos:
        dueno = env["payload"].get("ownerId")
        clave = env["type"] if dueno else f"{env['type']} (sin dueño)"
        if dueno in (ana["id"], None):  # una cuenta alcanza para el ejemplo
            ejemplos.setdefault(clave, anonimizar(env, reemplazos))
    with open(SALIDA, "w", encoding="utf-8") as f:
        json.dump(
            {
                "issue": 24,
                "generado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "nota": (
                    "Envelopes reales leídos de RabbitMQ (m3.publish.#) en "
                    "scripts/verificacion_issue24. Los ids de cuenta, contentId y "
                    "correlationId se reemplazaron por valores fijos."
                ),
                "ejemplos": dict(sorted(ejemplos.items())),
            },
            f,
            indent=2,
            ensure_ascii=False,
        )
        f.write("\n")
    print(f"Ejemplos anonimizados: {SALIDA}")

    print()
    print(f"{len(fallas)} falla(s)" if fallas else "Todas las verificaciones pasaron.")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
