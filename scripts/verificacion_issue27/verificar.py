"""Issue #27 · Cuenta viewer de prueba en DEV, de extremo a extremo.

Corre dentro del contenedor del M3 (lo lanza run.sh con docker exec). Las
fases van separadas por los UPDATE de docs/cuenta-viewer-dev.md, que run.sh
ejecuta con psql contra PostgreSQL, igual que lo haría quien opera el entorno:

  antes     Registra la cuenta desechable y una de control, las dos con
            role=viewer en el cuerpo, y abre una sesión con la desechable.
  despues   Tras asignar el rol: la sesión abierta antes del cambio, login,
            dos refresh seguidos y /api/auth/me. La cuenta de control sigue
            en user.
  limpieza  Tras desactivar la cuenta: ni login ni refresh.

Los JWT se verifican con la clave del módulo (JWT_SECRET_KEY), no solo se
decodifican. El estado entre fases queda en /tmp del contenedor.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from http.cookies import SimpleCookie

import jwt

M3 = os.environ.get("M3_URL", "http://localhost:8000")
EMAIL = os.environ["VIEWER_EMAIL"]
CONTROL = os.environ["CONTROL_EMAIL"]
PASSWORD = "clave-desechable-27"
ESTADO = "/tmp/issue27-estado.json"
COOKIE = "pubtube_refresh"

fallas: list[str] = []


def check(condicion: bool, descripcion: str, detalle: object = "") -> None:
    sufijo = f" -> {detalle}" if detalle != "" else ""
    print(f"{'OK  ' if condicion else 'FALLA'} {descripcion}{sufijo}")
    if not condicion:
        fallas.append(descripcion)


def http(metodo: str, ruta: str, *, json_body=None, headers=None):
    """Devuelve (estado, cuerpo JSON o None, valor de la cookie de sesión o None)."""
    cabeceras = dict(headers or {})
    datos = None
    if json_body is not None:
        datos = json.dumps(json_body).encode()
        cabeceras["Content-Type"] = "application/json"
    pedido = urllib.request.Request(M3 + ruta, data=datos, headers=cabeceras, method=metodo)
    try:
        respuesta = urllib.request.urlopen(pedido, timeout=10)
    except urllib.error.HTTPError as error:
        respuesta = error
    with respuesta:
        cuerpo = respuesta.read()
        cookie = None
        for linea in respuesta.headers.get_all("set-cookie") or []:
            jar = SimpleCookie()
            jar.load(linea)
            if COOKIE in jar and jar[COOKIE].value:
                cookie = jar[COOKIE].value
        return respuesta.status, json.loads(cuerpo) if cuerpo else None, cookie


def identidad(token: str) -> tuple[str, str, str]:
    claims = jwt.decode(
        token,
        os.environ["JWT_SECRET_KEY"],
        algorithms=[os.environ.get("JWT_ALGORITHM", "HS256")],
    )
    return claims["sub"], claims.get("kind"), claims.get("role")


def registrar(email: str):
    return http(
        "POST",
        "/api/auth/register",
        json_body={"displayName": "Viewer D8.2", "email": email, "password": PASSWORD, "role": "viewer"},
    )


def login(email: str):
    return http("POST", "/api/auth/login", json_body={"email": email, "password": PASSWORD})


def refresh(cookie: str):
    # La cookie va explícita, como en la guía: curl no guarda una cookie
    # Secure que llega por HTTP desde un host que no es localhost.
    return http(
        "POST",
        "/api/auth/refresh",
        headers={"Cookie": f"{COOKIE}={cookie}", "X-CSRF-Protection": "1"},
    )


def guardar(**datos) -> None:
    estado = {}
    if os.path.exists(ESTADO):
        with open(ESTADO) as f:
            estado = json.load(f)
    estado.update(datos)
    with open(ESTADO, "w") as f:
        json.dump(estado, f)


def leer() -> dict:
    with open(ESTADO) as f:
        return json.load(f)


def antes() -> None:
    ids = {}
    for email in (EMAIL, CONTROL):
        estado, cuerpo, _ = registrar(email)
        rol = (cuerpo or {}).get("data", {}).get("role")
        check(estado == 201 and rol == "user", f"registro con role=viewer en el cuerpo crea user ({email})", f"{estado} {rol}")
        ids[email] = (cuerpo or {}).get("data", {}).get("id")

    estado, cuerpo, cookie = login(EMAIL)
    check(estado == 200 and cookie is not None, "login antes de asignar el rol", estado)
    if estado == 200:
        ident = identidad(cuerpo["access_token"])
        check(ident == (ids[EMAIL], "user", "user"), "JWT antes del cambio: sub de la cuenta, kind=user, role=user", ident)
    guardar(id=ids[EMAIL], sesion_abierta=cookie)


def despues() -> None:
    estado_previo = leer()
    user_id = estado_previo["id"]
    esperado = (user_id, "user", "viewer")

    estado, cuerpo, _ = refresh(estado_previo["sesion_abierta"])
    check(estado == 200, "refresh de la sesión abierta antes del cambio", estado)
    if estado == 200:
        ident = identidad(cuerpo["access_token"])
        check(ident == esperado, "esa sesión recibe role=viewer sin volver a iniciar sesión", ident)

    estado, cuerpo, cookie = login(EMAIL)
    check(estado == 200, "login de la cuenta viewer", estado)
    if estado != 200:
        return
    ident = identidad(cuerpo["access_token"])
    check(ident == esperado, "login: kind=user, role=viewer, sub de la cuenta", ident)

    token = None
    for n in (1, 2):
        estado, cuerpo, cookie_nueva = refresh(cookie)
        check(estado == 200 and cookie_nueva not in (None, cookie), f"refresh {n}: 200 y cookie rotada", estado)
        if estado != 200:
            return
        ident = identidad(cuerpo["access_token"])
        check(ident == esperado, f"refresh {n}: kind=user, role=viewer, mismo sub", ident)
        token, cookie = cuerpo["access_token"], cookie_nueva

    estado, cuerpo, _ = http("GET", "/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    data = (cuerpo or {}).get("data", {})
    check(
        estado == 200 and (data.get("id"), data.get("role")) == (user_id, "viewer"),
        "/api/auth/me con el token del refresh",
        f"{estado} {data.get('id')} {data.get('role')}",
    )

    estado, cuerpo, _ = login(CONTROL)
    ident = identidad(cuerpo["access_token"]) if estado == 200 else None
    check(ident is not None and ident[1:] == ("user", "user"), "la cuenta de control sigue en role=user", ident)
    guardar(ultima_sesion=cookie)


def limpieza() -> None:
    estado_previo = leer()
    estado, _, _ = login(EMAIL)
    check(estado == 401, "cuenta desactivada: login rechazado", estado)
    estado, _, _ = refresh(estado_previo["ultima_sesion"])
    check(estado == 401, "cuenta desactivada: refresh rechazado", estado)


FASES = {"antes": antes, "despues": despues, "limpieza": limpieza}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in FASES:
        sys.exit(f"uso: verificar.py {{{'|'.join(FASES)}}}")
    FASES[sys.argv[1]]()
    if fallas:
        print(f"\n{len(fallas)} verificación(es) fallaron.")
        sys.exit(1)
