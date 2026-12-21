"""ADR-0015 · Token delegado del dueño para leer su contenido en el M1.

El M1 no valida el JWT: lo reenvía a GET /api/auth/me de este módulo y usa
`data.id` como dueño. Estas pruebas comprueban que el token que firma M3 para
el job pasa esa misma ruta como el usuario dueño, y que no sirve si la cuenta
no existe o está desactivada.
"""

from __future__ import annotations

import uuid

import jwt
import pytest

from app.config import get_settings
from app.infra.models import User
from app.services.tokens import (
    DELEGATED_TOKEN_SECONDS,
    sign_access_token,
    sign_delegated_owner_token,
)


def _usuario(session, *, activo: bool = True, role: str = "user") -> User:
    usuario = User(
        email_normalized=f"{uuid.uuid4().hex}@example.com",
        display_name="Dueña",
        # La ruta /me no mira la contraseña: basta con un hash cualquiera.
        password_hash="hash-de-prueba",
        is_active=activo,
        role=role,
    )
    session.add(usuario)
    session.commit()
    return usuario


def _me(anon_client, token: str):
    return anon_client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})


def test_me_reconoce_al_dueno_con_el_token_delegado(anon_client, session):
    usuario = _usuario(session)

    r = _me(anon_client, sign_delegated_owner_token(str(usuario.id)))

    assert r.status_code == 200
    # Lo único que usa el M1: data.id, con el formato UUID canónico.
    assert r.json()["data"]["id"] == str(usuario.id)


def test_un_admin_recibe_un_token_delegado_de_role_user(anon_client, session):
    usuario = _usuario(session, role="admin")
    token = sign_delegated_owner_token(str(usuario.id))
    settings = get_settings()

    claims = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])

    assert claims["role"] == "user"
    assert _me(anon_client, token).status_code == 200


@pytest.mark.parametrize("activo", [False, None])
def test_el_token_delegado_no_sirve_sin_cuenta_activa(anon_client, session, activo):
    # None = la cuenta no existe (se borró después de programar).
    owner_id = str(_usuario(session, activo=False).id) if activo is False else str(uuid.uuid4())

    r = _me(anon_client, sign_delegated_owner_token(owner_id))

    assert r.status_code == 401


def test_el_token_delegado_dura_poco_y_declara_al_actor():
    token = sign_delegated_owner_token(str(uuid.uuid4()))
    settings = get_settings()

    claims = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])

    assert claims["exp"] - claims["iat"] == DELEGATED_TOKEN_SECONDS
    assert DELEGATED_TOKEN_SECONDS < settings.JWT_ACCESS_TOKEN_MINUTES * 60
    assert claims["act"] == {"sub": settings.MODULE_NAME}


def test_extra_claims_no_pisan_los_claims_comunes():
    token, _, jti = sign_access_token(
        "dueno",
        "user",
        "user",
        extra_claims={"sub": "otro", "kind": "service", "jti": "fijo", "act": {"sub": "m3"}},
    )
    settings = get_settings()

    claims = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])

    assert claims["sub"] == "dueno"
    assert claims["kind"] == "user"
    assert claims["jti"] == jti != "fijo"
    assert claims["act"] == {"sub": "m3"}
