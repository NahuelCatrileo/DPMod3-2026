"""Firma de los JWT que emite el módulo (ADR-0007 y ADR-0009).

Un solo lugar para los claims comunes y la guarda de producción. Lo usan los
clientes de servicio (client credentials) y los usuarios (login y refresh),
así que un token de usuario pasa exactamente la misma verificación que uno de
servicio, en el gateway y en app/api/auth.py. Lo único que los distingue es
el claim `kind`: `user` para personas y `service` para sistemas. `role` dice qué
puede hacer el titular; `kind`, qué es.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import jwt

from app.config import get_settings, jwt_key_is_insecure

# Rol por defecto de una cuenta de usuario (ADR-0009). Ningún cliente de
# servicio puede tenerlo (config.AuthClient), así no se confunden.
USER_ROLE = "user"

# Claim `kind` (ADR-0009): un usuario solo ve las publicaciones que programó
# él; un servicio conserva el acceso de ADR-0005. dashboard-api y
# notifications-service del M4 exigen `kind: user` y, el segundo, un `sub` UUID.
KIND_USER = "user"
KIND_SERVICE = "service"


# Vigencia del token delegado (ADR-0015). Solo cubre las dos consultas al M1
# antes de descargar el video, así que unos minutos sobran.
DELEGATED_TOKEN_SECONDS = 300


def sign_access_token(
    sub: str,
    role: str,
    kind: str,
    *,
    lifetime_seconds: int | None = None,
    extra_claims: dict[str, object] | None = None,
) -> tuple[str, int, str]:
    """Devuelve (token, segundos de vigencia, jti).

    `lifetime_seconds` reemplaza la vigencia de JWT_ACCESS_TOKEN_MINUTES y
    `extra_claims` agrega claims que no pisan los comunes (los usa el token
    delegado de ADR-0015).
    """
    settings = get_settings()
    clave = settings.JWT_SECRET_KEY
    # La configuración ya lo impide al arrancar con APP_ENV=prod (config.py);
    # se repite aquí por si alguien cambia los settings en caliente.
    if settings.APP_ENV == "prod" and jwt_key_is_insecure(clave):
        raise RuntimeError(
            "JWT_SECRET_KEY no sirve para producción: genere una con openssl rand -hex 32"
        )

    vigencia = (
        lifetime_seconds
        if lifetime_seconds is not None
        else settings.JWT_ACCESS_TOKEN_MINUTES * 60
    )
    ahora = datetime.now(timezone.utc)
    claims: dict[str, object] = dict(extra_claims or {})
    claims |= {
        "sub": sub,
        "role": role,
        "kind": kind,
        "iat": ahora,
        "exp": ahora + timedelta(seconds=vigencia),
        # Identificador único: permite revocar o auditar un token concreto.
        "jti": str(uuid.uuid4()),
    }
    if settings.JWT_ISSUER:
        claims["iss"] = settings.JWT_ISSUER
    if settings.JWT_AUDIENCE:
        claims["aud"] = settings.JWT_AUDIENCE

    token = jwt.encode(claims, clave, algorithm=settings.JWT_ALGORITHM)
    return token, vigencia, str(claims["jti"])


def sign_delegated_owner_token(owner_id: str) -> str:
    """Token corto del dueño de una publicación, para leer su contenido en M1.

    ADR-0015: el M1 solo entrega metadatos y la URL de descarga a una cuenta
    de usuario que M3 reconozca en GET /api/auth/me. El job que publica corre
    sin petición ni token, así que M3, que es quien emite los tokens de
    usuario, firma uno a nombre del dueño con:

    - `role: user` aunque la cuenta sea admin: el M1 no mira el rol y el
      token no necesita más que leer el contenido del propio dueño.
    - Vigencia de DELEGATED_TOKEN_SECONDS, no la de una sesión.
    - `act.sub` con el nombre del módulo (RFC 8693, claim de actor), para que
      en una auditoría se distinga de un token de login.

    El token no sale de la red interna: solo viaja a MODULE1_BASE_URL, y el M1
    lo reenvía a /api/auth/me de este mismo módulo.
    """
    token, _, _ = sign_access_token(
        owner_id,
        USER_ROLE,
        KIND_USER,
        lifetime_seconds=DELEGATED_TOKEN_SECONDS,
        extra_claims={"act": {"sub": get_settings().MODULE_NAME}},
    )
    return token
