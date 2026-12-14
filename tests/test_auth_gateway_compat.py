"""Compatibilidad de los JWT y la cookie de sesión del M3 con el M4 y la UI.

Tres grupos:

1. Configuración: JWT_SECRET_FILE se lee igual que en el M4, y con
   APP_ENV=prod el módulo no arranca con una clave o una cookie inseguras.
2. Contrato JWT: un token emitido por este módulo pasa los tres verificadores
   del M4 (gateway, dashboard-api y notifications-service). Se reproducen tal
   cual de PubTube-Mod4 `develop` en 0db04fd:
   - gateway/app/middleware/jwt_auth.py, `_decode_token`
   - dashboard-api/dashboard_app/api/routes/dashboard.py, `get_dashboard`
   - notifications-service/notifications_app/main.py, `_recipient`
   La prueba contra las imágenes reales está en
   scripts/verificacion_gateway_auth/run.sh.
3. Flujo de la UI: login, recarga de la página con la cookie, logout, y que
   ningún token llegue a los logs.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path

import jwt
import pytest
from argon2 import PasswordHasher
from pydantic import ValidationError

from app.api.routes_users import CSRF_HEADER, REFRESH_COOKIE
from app.config import Settings, get_settings
from app.services import user_auth
from tests.conftest import make_token

CUENTA = {"displayName": "Ana Pérez", "email": "ana@example.com", "password": "clave-segura-1"}
CSRF = {CSRF_HEADER: "1"}
# Clave de prueba con el largo de `openssl rand -hex 32`. No es real.
CLAVE_M4 = "0123456789abcdef" * 4


# --- Réplicas de los verificadores del M4 (0db04fd) -------------------------


def verificar_como_gateway(token, secret, algorithm="HS256", issuer="", audience=""):
    """gateway/app/middleware/jwt_auth.py: devuelve los claims o None (401)."""
    if not secret or not algorithm:
        return None
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[algorithm],
            issuer=issuer or None,
            audience=audience or None,
            options={
                "require": ["exp", "sub"]
                + (["iss"] if issuer else [])
                + (["aud"] if audience else []),
                "verify_signature": True,
                "verify_exp": True,
            },
        )
    except (jwt.PyJWTError, NotImplementedError, TypeError, ValueError):
        return None
    if not isinstance(claims, dict) or not isinstance(claims.get("sub"), str):
        return None
    if not claims["sub"].strip():
        return None
    return claims


def verificar_como_dashboard(token, secret, algorithm="HS256", issuer="", audience=""):
    """dashboard-api: 200 con el `sub`, 401 o 403 USER_IDENTITY_REQUIRED."""
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[algorithm],
            issuer=issuer or None,
            audience=audience or None,
            options={
                "require": ["exp", "sub"]
                + (["iss"] if issuer else [])
                + (["aud"] if audience else [])
            },
        )
    except (jwt.PyJWTError, ValueError):
        return 401
    if claims.get("kind") != "user" or not isinstance(claims.get("sub"), str):
        return 403
    if not claims["sub"].strip():
        return 403
    return 200


def verificar_como_notifications(token, secret, algorithm="HS256", issuer="", audience=""):
    """notifications-service: 200 si el `sub` es un UUID de usuario, 401 o 403."""
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[algorithm],
            issuer=issuer or None,
            audience=audience or None,
            options={
                "require": ["exp", "sub"]
                + (["iss"] if issuer else [])
                + (["aud"] if audience else [])
            },
        )
        if claims.get("kind") != "user":
            return 403
        uuid.UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, OSError):
        return 401
    return 200


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def _argon2_rapido(monkeypatch):
    monkeypatch.setattr(
        user_auth, "_hasher", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    )


@pytest.fixture
def cookie_sin_secure(monkeypatch):
    # El TestClient habla http://testserver y, como un navegador por HTTP, no
    # reenvía cookies Secure.
    monkeypatch.setattr(get_settings(), "AUTH_COOKIE_SECURE", False)


@pytest.fixture
def clave_m4(monkeypatch):
    """El M3 firma con la misma clave que el secreto jwt_secret del M4."""
    monkeypatch.setattr(get_settings(), "JWT_SECRET_KEY", CLAVE_M4)
    return CLAVE_M4


def _login_token(c, **extra):
    assert c.post("/api/auth/register", json=CUENTA).status_code == 201
    r = c.post(
        "/api/auth/login",
        json={"email": CUENTA["email"], "password": CUENTA["password"], **extra},
    )
    assert r.status_code == 200
    return r


def _cookie(r):
    cookie = SimpleCookie()
    cookie.load(r.headers["set-cookie"])
    return cookie[REFRESH_COOKIE]


def _post_con_cookie(c, ruta, valor, headers=CSRF):
    c.cookies.clear()
    headers = dict(headers)
    if valor:
        headers["Cookie"] = f"{REFRESH_COOKIE}={valor}"
    return c.post(ruta, headers=headers)


def _me(c, token):
    return c.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})


# Variables que estas pruebas controlan: se parte de sus defaults aunque el
# entorno (por ejemplo, el .env que carga el servicio `tests` de compose) traiga
# otros valores.
_VARIABLES_DE_AUTH = (
    "APP_ENV",
    "JWT_SECRET_KEY",
    "JWT_SECRET_FILE",
    "JWT_ALGORITHM",
    "JWT_ISSUER",
    "JWT_AUDIENCE",
    "AUTH_COOKIE_SECURE",
    "AUTH_COOKIE_SAMESITE",
)


def _settings(monkeypatch, **env) -> Settings:
    for nombre in _VARIABLES_DE_AUTH:
        monkeypatch.delenv(nombre, raising=False)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-de-al-menos-32-bytes")
    for nombre, valor in env.items():
        monkeypatch.setenv(nombre, valor)
    # _env_file=None: un .env local no cambia el resultado.
    return Settings(_env_file=None)


# --- 1. Configuración --------------------------------------------------------


@pytest.mark.parametrize(
    "contenido",
    [
        CLAVE_M4 + "\n",  # openssl rand -hex 32 > archivo
        CLAVE_M4 + "\r\n",  # archivo creado o editado en Windows
        "  " + CLAVE_M4 + " \n\n",
        CLAVE_M4,
    ],
    ids=["lf", "crlf", "espacios", "sin-salto"],
)
def test_jwt_secret_file_se_lee_igual_que_en_el_m4(monkeypatch, tmp_path, contenido):
    archivo = tmp_path / "jwt_secret"
    archivo.write_bytes(contenido.encode())
    settings = _settings(monkeypatch, JWT_SECRET_FILE=str(archivo))

    # Regla del gateway, dashboard-api y notifications-service.
    clave_m4 = Path(archivo).read_text(encoding="utf-8").strip()
    assert settings.JWT_SECRET_KEY == clave_m4 == CLAVE_M4


def test_con_crlf_cat_y_el_m4_leen_claves_distintas(tmp_path):
    """Por qué hace falta JWT_SECRET_FILE: lo que hace hoy el compose del M4.

    `export JWT_SECRET_KEY="$(cat /run/secrets/jwt_secret)"` solo quita los
    saltos de línea finales, así que un archivo con CRLF deja un \\r al final.
    """
    archivo = tmp_path / "jwt_secret"
    archivo.write_bytes((CLAVE_M4 + "\r\n").encode())
    clave_con_cat = archivo.read_bytes().decode().rstrip("\n")
    clave_m4 = archivo.read_text(encoding="utf-8").strip()
    assert clave_con_cat != clave_m4

    token = jwt.encode(
        {"sub": "x", "exp": datetime.now(timezone.utc) + timedelta(minutes=1)},
        clave_con_cat,
        algorithm="HS256",
    )
    assert verificar_como_gateway(token, clave_m4) is None


def test_jwt_secret_file_reemplaza_a_jwt_secret_key(monkeypatch, tmp_path):
    archivo = tmp_path / "jwt_secret"
    archivo.write_text(CLAVE_M4 + "\n", encoding="utf-8")
    settings = _settings(
        monkeypatch,
        JWT_SECRET_KEY="otra-clave-de-mas-de-32-bytes-xxxxx",
        JWT_SECRET_FILE=str(archivo),
    )
    assert settings.JWT_SECRET_KEY == CLAVE_M4


def test_jwt_secret_file_vacio_no_arranca(monkeypatch, tmp_path):
    archivo = tmp_path / "jwt_secret"
    archivo.write_text(" \r\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="está vacío"):
        _settings(monkeypatch, JWT_SECRET_FILE=str(archivo))


def test_jwt_secret_file_inexistente_no_arranca(monkeypatch, tmp_path):
    with pytest.raises(ValidationError, match="FileNotFoundError"):
        _settings(monkeypatch, JWT_SECRET_FILE=str(tmp_path / "no-existe"))


def test_jwt_secret_file_vacio_en_el_entorno_se_ignora(monkeypatch):
    # .env.example trae JWT_SECRET_FILE= : vacío significa "use JWT_SECRET_KEY".
    settings = _settings(monkeypatch, JWT_SECRET_FILE="")
    assert settings.JWT_SECRET_KEY == "test-jwt-secret-de-al-menos-32-bytes"


@pytest.mark.parametrize(
    "clave",
    ["cambiame-en-.env", "genere-uno-con-openssl-rand-hex-32", "corta"],
)
def test_en_produccion_no_arranca_con_una_clave_insegura(monkeypatch, clave):
    with pytest.raises(ValidationError, match="openssl rand -hex 32"):
        _settings(monkeypatch, APP_ENV="prod", JWT_SECRET_KEY=clave)


def test_en_produccion_tampoco_si_la_clave_insegura_viene_del_archivo(monkeypatch, tmp_path):
    archivo = tmp_path / "jwt_secret"
    archivo.write_text("cambiame-en-.env\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="openssl rand -hex 32"):
        _settings(monkeypatch, APP_ENV="prod", JWT_SECRET_FILE=str(archivo))


def test_en_produccion_arranca_con_la_configuracion_segura(monkeypatch, tmp_path):
    archivo = tmp_path / "jwt_secret"
    archivo.write_text(CLAVE_M4 + "\n", encoding="utf-8")
    settings = _settings(monkeypatch, APP_ENV="prod", JWT_SECRET_FILE=str(archivo))
    assert settings.JWT_SECRET_KEY == CLAVE_M4
    assert settings.AUTH_COOKIE_SECURE is True
    assert settings.AUTH_COOKIE_SAMESITE == "strict"


def test_en_produccion_la_cookie_tiene_que_ser_secure(monkeypatch):
    with pytest.raises(ValidationError, match="HTTPS"):
        _settings(monkeypatch, APP_ENV="prod", JWT_SECRET_KEY=CLAVE_M4, AUTH_COOKIE_SECURE="false")


@pytest.mark.parametrize("entorno", ["dev", "test"])
def test_en_desarrollo_se_puede_quitar_secure_de_forma_explicita(monkeypatch, entorno):
    settings = _settings(monkeypatch, APP_ENV=entorno, AUTH_COOKIE_SECURE="false")
    assert settings.AUTH_COOKIE_SECURE is False


@pytest.mark.parametrize("entorno", ["dev", "prod"])
def test_samesite_none_exige_secure_en_cualquier_entorno(monkeypatch, entorno):
    with pytest.raises(ValidationError, match="AUTH_COOKIE_SECURE=true"):
        _settings(
            monkeypatch,
            APP_ENV=entorno,
            JWT_SECRET_KEY=CLAVE_M4,
            AUTH_COOKIE_SAMESITE="none",
            AUTH_COOKIE_SECURE="false",
        )


@pytest.mark.parametrize("algoritmo", ["none", "RS256", "ES256", "hs256", ""])
def test_jwt_algorithm_solo_acepta_hmac(monkeypatch, algoritmo):
    with pytest.raises(ValidationError, match="JWT_ALGORITHM"):
        _settings(monkeypatch, JWT_ALGORITHM=algoritmo)


@pytest.mark.parametrize("algoritmo", ["HS256", "HS384", "HS512"])
def test_jwt_algorithm_hmac(monkeypatch, algoritmo):
    assert _settings(monkeypatch, JWT_ALGORITHM=algoritmo).JWT_ALGORITHM == algoritmo


def test_un_error_de_configuracion_no_muestra_los_secretos(monkeypatch):
    clave = "clave-corta-pero-secreta"
    base = "postgresql+psycopg2://pubtube:contrasena-de-la-base@db:5432/m3"
    with pytest.raises(ValidationError) as exc:
        _settings(monkeypatch, APP_ENV="prod", JWT_SECRET_KEY=clave, DATABASE_URL=base)
    assert clave not in str(exc.value)
    assert "contrasena-de-la-base" not in str(exc.value)


def test_un_error_en_auth_clients_no_muestra_el_hash(monkeypatch):
    # JSON cortado: sin hide_input_in_errors, pydantic copiaría al mensaje de
    # error la cadena que recibió, con el hash del secreto. El valor es corto
    # a propósito: pydantic recorta los largos y la prueba no lo vería entero.
    monkeypatch.setenv("AUTH_CLIENTS", '{"gw":{"secret_hash":"h-secreto"')
    with pytest.raises(ValidationError) as exc:
        _settings(monkeypatch)
    assert "AUTH_CLIENTS" in str(exc.value)
    assert "h-secreto" not in str(exc.value)
    assert "secret_hash" not in str(exc.value)


# --- 2. Contrato JWT con el M4 ----------------------------------------------


def test_el_token_de_usuario_tiene_los_claims_que_espera_el_m4(
    anon_client, cookie_sin_secure, clave_m4
):
    r = _login_token(anon_client)
    body = r.json()
    claims = jwt.decode(body["access_token"], clave_m4, algorithms=["HS256"])

    assert jwt.get_unverified_header(body["access_token"])["alg"] == "HS256"
    assert set(claims) == {"sub", "role", "kind", "iat", "exp", "jti"}
    uuid.UUID(claims["sub"])  # notifications-service lo exige
    uuid.UUID(claims["jti"])
    assert claims["kind"] == "user"
    assert claims["role"] == "user"
    assert isinstance(claims["iat"], int) and isinstance(claims["exp"], int)
    assert claims["exp"] - claims["iat"] == body["expires_in"]
    # El gateway no tiene tolerancia de reloj: el iat no puede ser futuro.
    assert claims["iat"] <= datetime.now(timezone.utc).timestamp()
    # Sin JWT_ISSUER ni JWT_AUDIENCE, el token no trae iss ni aud (es lo que
    # espera el M4 con su configuración por defecto).
    assert "aud" not in claims and "iss" not in claims


def test_el_m4_acepta_el_token_de_usuario(anon_client, cookie_sin_secure, clave_m4):
    token = _login_token(anon_client).json()["access_token"]
    claims = verificar_como_gateway(token, clave_m4)
    assert claims is not None and claims["kind"] == "user"
    assert verificar_como_dashboard(token, clave_m4) == 200
    assert verificar_como_notifications(token, clave_m4) == 200
    # Y el propio M3, que vuelve a verificarlo detrás del gateway.
    assert _me(anon_client, token).status_code == 200


def test_el_token_de_servicio_pasa_el_gateway_pero_no_es_un_usuario(anon_client, clave_m4):
    from app.config import AuthClient
    from app.services.client_credentials import issue_access_token

    token, _ = issue_access_token("module4-dashboard", AuthClient(secret_hash="x", role="service"))
    claims = verificar_como_gateway(token, clave_m4)
    assert claims is not None and claims["kind"] == "service"
    assert verificar_como_dashboard(token, clave_m4) == 403
    assert verificar_como_notifications(token, clave_m4) == 403
    assert _me(anon_client, token).status_code == 403


def test_issuer_y_audience_iguales_en_m3_y_m4(
    anon_client, cookie_sin_secure, clave_m4, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "JWT_ISSUER", "pubtube-m3")
    monkeypatch.setattr(settings, "JWT_AUDIENCE", "pubtube")
    token = _login_token(anon_client).json()["access_token"]
    m4 = {"issuer": "pubtube-m3", "audience": "pubtube"}

    assert verificar_como_gateway(token, clave_m4, **m4)["aud"] == "pubtube"
    assert verificar_como_dashboard(token, clave_m4, **m4) == 200
    assert verificar_como_notifications(token, clave_m4, **m4) == 200
    assert _me(anon_client, token).status_code == 200


def test_el_m4_rechaza_si_espera_un_aud_que_el_m3_no_emite(
    anon_client, cookie_sin_secure, clave_m4
):
    """Lo que pasa hoy si el .env del M4 define JWT_AUDIENCE: su compose fija
    JWT_AUDIENCE="" para el M3, así que el token sale sin aud."""
    token = _login_token(anon_client).json()["access_token"]
    assert verificar_como_gateway(token, clave_m4, audience="pubtube") is None
    assert verificar_como_dashboard(token, clave_m4, audience="pubtube") == 401
    assert verificar_como_notifications(token, clave_m4, audience="pubtube") == 401


def test_el_m4_rechaza_un_aud_que_no_espera(anon_client, cookie_sin_secure, clave_m4, monkeypatch):
    monkeypatch.setattr(get_settings(), "JWT_AUDIENCE", "pubtube")
    token = _login_token(anon_client).json()["access_token"]
    assert verificar_como_gateway(token, clave_m4) is None


def test_el_m4_rechaza_un_iss_distinto(anon_client, cookie_sin_secure, clave_m4, monkeypatch):
    monkeypatch.setattr(get_settings(), "JWT_ISSUER", "otro-emisor")
    token = _login_token(anon_client).json()["access_token"]
    assert verificar_como_gateway(token, clave_m4, issuer="pubtube-m3") is None


def test_el_m4_y_el_m3_rechazan_un_token_vencido(anon_client, clave_m4):
    vencido = make_token(
        sub=str(uuid.uuid4()),
        kind="user",
        role="user",
        exp=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    assert verificar_como_gateway(vencido, clave_m4) is None
    assert verificar_como_dashboard(vencido, clave_m4) == 401
    assert verificar_como_notifications(vencido, clave_m4) == 401
    # El M3 tolera 30 s de diferencia de reloj; uno vencido hace más que eso.
    viejo = make_token(sub="x", exp=datetime.now(timezone.utc) - timedelta(minutes=5))
    assert _me(anon_client, viejo).status_code == 401


def test_el_m4_y_el_m3_rechazan_una_firma_invalida(anon_client, cookie_sin_secure, clave_m4):
    token = _login_token(anon_client).json()["access_token"]
    otra_clave = "f" * 64
    assert verificar_como_gateway(token, otra_clave) is None
    assert verificar_como_dashboard(token, otra_clave) == 401
    assert verificar_como_notifications(token, otra_clave) == 401

    cabecera, cuerpo, firma = token.split(".")
    alterada = f"{cabecera}.{cuerpo}.{firma[:-4]}AAAA"
    assert verificar_como_gateway(alterada, clave_m4) is None
    assert _me(anon_client, alterada).status_code == 401


# --- 3. Flujo de la UI -------------------------------------------------------


def test_recargar_la_pagina_recupera_la_sesion(anon_client, cookie_sin_secure, clave_m4):
    """Los once pasos del flujo de la UI (useSession.ts), contra el M3."""
    c = anon_client
    # 1. Registrar
    r = c.post("/api/auth/register", json=CUENTA)
    assert r.status_code == 201
    cuenta = r.json()["data"]
    assert set(cuenta) == {"id", "email", "displayName", "role", "createdAt"}

    # 2-4. Login: access_token en el cuerpo y refresh solo en la cookie HttpOnly.
    r = c.post(
        "/api/auth/login",
        json={"email": CUENTA["email"], "password": CUENTA["password"], "remember": True},
    )
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == get_settings().JWT_ACCESS_TOKEN_MINUTES * 60
    assert r.headers["cache-control"] == "no-store"
    cookie = _cookie(r)
    assert cookie["httponly"] is True
    assert cookie["path"] == "/api/auth"
    assert cookie["samesite"].lower() == "strict"
    assert cookie["domain"] == ""  # cookie del host que respondió: el gateway
    assert int(cookie["max-age"]) == get_settings().AUTH_REFRESH_TOKEN_DAYS * 86400
    assert cookie.value not in r.text  # el refresh nunca va en el cuerpo

    # 5. /me con el token
    r = _me(c, body["access_token"])
    assert r.status_code == 200 and r.json()["data"]["id"] == cuenta["id"]

    # 6-8. Recarga: la UI perdió el token (vivía en memoria) y solo tiene la cookie.
    r = _post_con_cookie(c, "/api/auth/refresh", cookie.value)
    assert r.status_code == 200
    nuevo = r.json()
    assert set(nuevo) == {"access_token", "token_type", "expires_in"}
    assert nuevo["access_token"] != body["access_token"]
    cookie_rotada = _cookie(r)
    assert cookie_rotada.value != cookie.value
    assert verificar_como_gateway(nuevo["access_token"], clave_m4) is not None

    # 9. /me otra vez, con el token nuevo
    r = _me(c, nuevo["access_token"])
    assert r.status_code == 200 and r.json()["data"]["id"] == cuenta["id"]

    # 10. Logout
    r = _post_con_cookie(c, "/api/auth/logout", cookie_rotada.value)
    assert r.status_code == 204
    borrada = _cookie(r)
    assert borrada.value == "" and borrada["max-age"] == "0"
    assert borrada["path"] == "/api/auth"

    # 11. La sesión queda revocada: ni la cookie vigente ni la anterior sirven.
    assert _post_con_cookie(c, "/api/auth/refresh", cookie_rotada.value).status_code == 401
    assert _post_con_cookie(c, "/api/auth/refresh", cookie.value).status_code == 401
    # Contrato de ADR-0009: el JWT ya emitido no se revoca; vale hasta su exp
    # (JWT_ACCESS_TOKEN_MINUTES). La UI lo descarta de la memoria al salir.
    assert _me(c, nuevo["access_token"]).status_code == 200


def test_recarga_sin_cookie_deja_la_sesion_anonima(anon_client, cookie_sin_secure):
    """Lo que ve la UI cuando el navegador descartó la cookie (Secure por HTTP)."""
    _login_token(anon_client)
    r = _post_con_cookie(anon_client, "/api/auth/refresh", None)
    assert r.status_code == 401
    assert r.json()["code"] == "UNAUTHORIZED"
    # La respuesta pide al navegador borrar cualquier resto de cookie.
    assert _cookie(r).value == ""


def test_refresh_sin_cabecera_csrf_es_403_y_no_rota(anon_client, cookie_sin_secure):
    cookie = _cookie(_login_token(anon_client)).value
    r = _post_con_cookie(anon_client, "/api/auth/refresh", cookie, headers={})
    assert r.status_code == 403
    assert "set-cookie" not in r.headers
    assert _post_con_cookie(anon_client, "/api/auth/refresh", cookie).status_code == 200


def test_cookie_de_produccion_secure_httponly_strict(anon_client, monkeypatch):
    # Los defaults de config.py, los únicos que acepta APP_ENV=prod.
    defaults = Settings.model_fields
    assert defaults["AUTH_COOKIE_SECURE"].default is True
    assert defaults["AUTH_COOKIE_SAMESITE"].default == "strict"
    monkeypatch.setattr(get_settings(), "AUTH_COOKIE_SECURE", True)
    monkeypatch.setattr(get_settings(), "AUTH_COOKIE_SAMESITE", "strict")
    r = _login_token(anon_client)
    atributos = [a.strip().lower() for a in r.headers["set-cookie"].split(";")]
    assert "secure" in atributos
    assert "httponly" in atributos
    assert "samesite=strict" in atributos
    assert "path=/api/auth" in atributos
    assert not any(a.startswith("domain=") for a in atributos)


def test_los_tokens_y_la_contrasena_no_llegan_a_los_logs(
    anon_client, cookie_sin_secure, caplog
):
    caplog.set_level(logging.DEBUG)
    r = _login_token(anon_client)
    access = r.json()["access_token"]
    refresh = _cookie(r).value
    r2 = _post_con_cookie(anon_client, "/api/auth/refresh", refresh)
    access2, refresh2 = r2.json()["access_token"], _cookie(r2).value
    _me(anon_client, access2)
    _post_con_cookie(anon_client, "/api/auth/logout", refresh2)
    # Un intento con un token inválido también se registra, sin el token.
    _me(anon_client, access2[:-3] + "AAA")

    texto = caplog.text
    assert "jwt_emitido" in texto  # el log existe, pero sin secretos
    for secreto in (access, refresh, access2, refresh2, CUENTA["password"]):
        assert secreto not in texto
