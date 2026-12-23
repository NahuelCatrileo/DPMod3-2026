"""Verificación de extremo a extremo del contrato con el M4 (ADR-0011).

Corre dentro de la imagen del M3, en la misma red que el módulo y RabbitMQ
(lo lanza run.sh). Usa solo la biblioteca estándar y pika.

Recorre los pasos 6.1 a 6.6 del pedido del M4 con dos usuarios reales:
registro y login, publicaciones de cada uno, eventos en RabbitMQ con su
routing key, resolución de cada evento a su publicación y su dueño, historial
con el alcance de cada token y un reenvío que se deduplica por id.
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

M3 = os.environ["M3_URL"]
AMQP_URL = os.environ["AMQP_URL"]
EXCHANGE = os.environ.get("AMQP_EXCHANGE", "pubtube.events")

fallas: list[str] = []


def check(condicion: bool, descripcion: str, detalle: object = "") -> None:
    sufijo = f" -> {detalle}" if detalle else ""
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


def historial(token, **params):
    pares = []
    for clave, valor in params.items():
        for v in valor if isinstance(valor, list) else [valor]:
            pares.append((clave, v))
    return http("GET", "/api/publish?" + urllib.parse.urlencode(pares), token=token)


def usuario(nombre: str, sufijo: str) -> dict:
    email = f"{nombre}-{sufijo}@verif.local"
    status, _ = http(
        "POST",
        "/api/auth/register",
        json_body={"displayName": nombre, "email": email, "password": "clave-verif-123"},
    )
    check(status == 201, f"6.1 registro de {nombre}", status)
    status, body = http(
        "POST", "/api/auth/login", json_body={"email": email, "password": "clave-verif-123"}
    )
    check(status == 200, f"6.1 login de {nombre}", status)
    token = body["access_token"]
    _, me = http("GET", "/api/auth/me", token=token)
    return {"nombre": nombre, "token": token, "id": me["data"]["id"]}


def servicio(client_id: str, secret: str) -> str:
    status, body = http(
        "POST",
        "/api/auth/token",
        form={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        },
    )
    check(status == 200, f"token de servicio de {client_id}", status)
    return body["access_token"]


def main() -> int:
    sufijo = uuid.uuid4().hex[:8]

    # Cola propia enlazada como la de M4 antes de que haya eventos.
    conexion = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
    canal = conexion.channel()
    canal.exchange_declare(exchange=EXCHANGE, exchange_type="topic", durable=True)
    cola = canal.queue_declare(queue="", exclusive=True).method.queue
    canal.queue_bind(queue=cola, exchange=EXCHANGE, routing_key="m3.publish.#")

    ana, beto = usuario("ana", sufijo), usuario("beto", sufijo)
    m4 = servicio("module-4", os.environ["M4_CLIENT_SECRET"])
    otro = servicio("module-x", os.environ["OTRO_CLIENT_SECRET"])

    # 6.2 Programar para ambos: una que se publica en segundos y una lejana.
    pronto = (datetime.now(timezone.utc) + timedelta(seconds=4)).isoformat()
    lejos = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    pubs = {}
    for u in (ana, beto):
        for cuando, etiqueta in ((pronto, "pronto"), (lejos, "lejos")):
            content_id = f"c-{u['nombre']}-{etiqueta}-{sufijo}"
            correlacion = str(uuid.uuid4())
            status, body = http(
                "POST",
                "/api/publish/schedule",
                token=u["token"],
                json_body={"contentId": content_id, "scheduleAt": cuando, "timezone": "UTC"},
                headers={"X-Correlation-Id": correlacion},
            )
            check(status == 202, f"6.2 {u['nombre']} programa {etiqueta}", status)
            pubs[body["publishId"]] = {"dueño": u, "contentId": content_id}

    # Esperar los 4 scheduled y los 2 completed.
    eventos, limite = [], time.time() + 60
    while time.time() < limite and len(eventos) < 6:
        metodo, props, cuerpo = canal.basic_get(queue=cola, auto_ack=True)
        if metodo is None:
            time.sleep(0.5)
            continue
        eventos.append((metodo.routing_key, props, json.loads(cuerpo)))
    tipos = sorted(e["type"] for _, _, e in eventos)
    check(
        tipos == ["m3.publish.completed"] * 2 + ["m3.publish.scheduled"] * 4,
        "eventos recibidos de RabbitMQ",
        tipos,
    )
    for rk, props, env in eventos:
        check(rk == env["type"], f"routing key de {env['type']}", rk)
        check(props.message_id == env["id"], "message_id AMQP == envelope.id")

    # 6.3 Cada evento resuelve a una publicación con el dueño correcto.
    for _, _, env in eventos:
        status, body = historial(
            m4, contentId=env["payload"]["contentId"], correlationId=env["correlationId"]
        )
        items = body["items"] if status == 200 else []
        ok = len(items) == 1 and items[0]["publishId"] in pubs
        if ok:
            esperado = pubs[items[0]["publishId"]]["dueño"]
            ok = items[0]["ownerId"] == esperado["id"]
        check(ok, f"6.3 {env['type']} de {env['payload']['contentId']} -> publicación y dueño")

    # 6.4 Historial como cada usuario y como el servicio del M4.
    for u in (ana, beto):
        status, body = historial(u["token"], limit=200)
        propias = {p for p, d in pubs.items() if d["dueño"] is u}
        vistas = {i["publishId"] for i in body["items"]}
        check(status == 200 and vistas == propias, f"6.4 {u['nombre']} ve solo sus 2 publicaciones")
    status, body = historial(m4, ownerId=ana["id"])
    check(
        {i["ownerId"] for i in body["items"]} == {ana["id"]} and len(body["items"]) == 2,
        "6.4 M4 filtra por dueño",
    )
    publicadas = historial(m4, state="published", **{"from": pronto})[1]["items"]
    publicadas = [i for i in publicadas if i["publishId"] in pubs]
    check(
        len(publicadas) == 2 and all(i["version"] == 3 and i["attempts"] == 1 for i in publicadas),
        "6.4 las publicadas tienen version 3 y 1 intento",
        [(i["state"], i["version"], i["attempts"]) for i in publicadas],
    )

    # Paginación con cursor por todo lo de esta corrida.
    vistos, cursor = [], None
    while True:
        params = {"limit": 1, **({"cursor": cursor} if cursor else {})}
        status, body = historial(m4, **params)
        vistos += [i["publishId"] for i in body["items"] if i["publishId"] in pubs]
        cursor = body["nextCursor"]
        if not body["hasMore"]:
            break
    check(
        len(vistos) == len(set(vistos)) == 4,
        "6.4 el cursor recorre todo sin repetir",
        len(vistos),
    )

    # 6.5 Un usuario no recupera las publicaciones del otro.
    de_ana = next(p for p, d in pubs.items() if d["dueño"] is ana)
    check(
        historial(beto["token"], ownerId=ana["id"])[1]["items"] == [],
        "6.5 beto filtrando por el ownerId de ana no ve nada",
    )
    check(
        http("GET", f"/api/publish/{de_ana}/status", token=beto["token"])[0] == 404,
        "6.5 beto recibe 404 en el status de ana",
    )
    check(historial(otro)[0] == 403, "un servicio sin publish-reader recibe 403")

    # 6.6 Reenvío: el mismo envelope vuelve a llegar con el mismo id; el
    # consumidor lo descarta y la versión en M3 no cambia.
    rk, _, original = next(e for e in eventos if e[2]["type"] == "m3.publish.completed")
    canal.basic_publish(
        exchange=EXCHANGE,
        routing_key=rk,
        body=json.dumps(original).encode(),
        properties=pika.BasicProperties(message_id=original["id"]),
    )
    time.sleep(1)
    _, props, reenviado = canal.basic_get(queue=cola, auto_ack=True)
    vistos_ids = {e["id"] for _, _, e in eventos}
    check(
        reenviado is not None and json.loads(reenviado)["id"] in vistos_ids,
        "6.6 el reenvío llega con un id ya visto: se deduplica",
    )
    item = historial(
        m4, contentId=original["payload"]["contentId"], correlationId=original["correlationId"]
    )[1]["items"][0]
    check(item["version"] == 3, "6.6 la versión en M3 no cambia con el reenvío", item["version"])
    check(len(vistos_ids) == len(eventos), "ningún evento repite id", len(eventos))

    conexion.close()
    print()
    print(f"{len(fallas)} falla(s)" if fallas else "Todas las verificaciones pasaron.")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
