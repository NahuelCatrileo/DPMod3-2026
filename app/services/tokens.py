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


def sign_access_token(sub: str, role: str, kind: str) -> tuple[str, int, str]:
    """Devuelve (token, segundos de vigencia, jti)."""
    settings = get_settings()
    clave = settings.JWT_SECRET_KEY
    # La configuración ya lo impide al arrancar con APP_ENV=prod (config.py);
    # se repite aquí por si alguien cambia los settings en caliente.
    if settings.APP_ENV == "prod" and jwt_key_is_insecure(clave):
        raise RuntimeError(
            "JWT_SECRET_KEY no sirve para producción: genere una con openssl rand -hex 32"
        )

    vigencia = settings.JWT_ACCESS_TOKEN_MINUTES * 60
    ahora = datetime.now(timezone.utc)
    claims = {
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
    return token, vigencia, claims["jti"]
