"""Modelo de datos del Módulo 3.

Esquema acordado en la Guía Técnica §6:
    publication(id, content_id, state, schedule_at, timezone,
                youtube_video_id NULL, attempts, last_error NULL)

Añadimos created_at/updated_at y correlation_id, que no rompen nada
(son internos, no viajan en el contrato de eventos) pero son necesarios
para la trazabilidad exigida en Doc 3 §7.
"""

import uuid
from datetime import datetime
from datetime import timezone as dt_timezone

from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    Uuid,
    event,
    update,
)
from sqlalchemy.orm import Mapped, mapped_column, object_session

from app.domain.states import PublishState
from app.infra.db import Base, UtcDateTime


def _utcnow() -> datetime:
    return datetime.now(dt_timezone.utc)


class Publication(Base):
    __tablename__ = "publication"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    content_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    state: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PublishState.PENDING.value, index=True
    )

    # Siempre en UTC. La zona horaria original se guarda aparte para poder
    # mostrarla y para auditar lo que pidió el creador.
    schedule_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, index=True
    )
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)

    youtube_video_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    correlation_id: Mapped[str] = mapped_column(
        String(36), nullable=False, default=lambda: str(uuid.uuid4())
    )
    # `sub` del JWT que la programó: el id del usuario o el client_id del
    # servicio (ADR-0009). Con un token de usuario solo se ven las propias.
    # NULL en las filas anteriores a la migración 0003.
    owner_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # Sube en 1 con cada cambio de estado, en el mismo UPDATE condicional que
    # lo escribe (app/services/transitions.py). Ordena los cambios de una
    # publicación sin depender de relojes: ante dos lecturas, vale la de
    # `version` más alta (ADR-0011). Empieza en 1 al programarla.
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
    # Turno del último cambio de la fila, en el orden en que se confirman los
    # cambios (issue #23, ADR-0014). Es el orden y el cursor de
    # GET /api/publish. Lo asignan `next_change_seq()` y los eventos de mapper
    # de abajo: nunca se escribe a mano.
    change_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        # Filtros `from`/`to` de GET /api/publish (migración 0005).
        Index("ix_publication_updated_at_id", "updated_at", "id"),
        # Orden y cursor de GET /api/publish (migración 0006).
        Index("ux_publication_change_seq", "change_seq", unique=True),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Publication {self.id} content={self.content_id} state={self.state}>"


class PublicationChangeCounter(Base):
    """Contador de cambios de `publication` (issue #23, ADR-0014). Una sola fila.

    Por qué no alcanza `updated_at` para paginar: el instante se calcula antes
    del `UPDATE` y la fila recién se ve al confirmar. Si otra escritura con un
    instante posterior confirma antes, un lector puede llevar su cursor más
    allá y no volver a ver la primera. Lo mismo pasa con una secuencia común
    de PostgreSQL, que se reparte al pedirla y no al confirmar.

    Este contador sí sigue el orden de confirmación: cada escritura lo
    incrementa en su propia transacción y el bloqueo de la fila dura hasta el
    commit. Mientras una escritura no confirma, la siguiente espera, así que
    todo cambio todavía invisible tiene un turno mayor que los ya visibles.
    """

    __tablename__ = "publication_change_counter"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    value: Mapped[int] = mapped_column(BigInteger, nullable=False)


COUNTER_ID = 1

# `create_all` (tests) crea la tabla vacía; la migración 0006 inserta la fila
# por su cuenta.
event.listen(
    PublicationChangeCounter.__table__,
    "after_create",
    DDL(f"INSERT INTO publication_change_counter (id, value) VALUES ({COUNTER_ID}, 0)"),
)


def next_change_seq(executor) -> int:
    """Reserva el turno del próximo cambio de una publicación.

    `executor` es la `Session` o la `Connection` de la transacción que va a
    escribir la fila. Llamarla antes que cualquier otra escritura de esa
    transacción: así todas toman los bloqueos en el mismo orden (contador y
    después la publicación) y no pueden trabarse entre sí.
    """
    counter = PublicationChangeCounter.__table__
    return executor.execute(
        update(counter)
        .where(counter.c.id == COUNTER_ID)
        .values(value=counter.c.value + 1)
        .returning(counter.c.value)
    ).scalar_one()


@event.listens_for(Publication, "before_insert")
def _turno_al_insertar(mapper, connection, target: Publication) -> None:
    target.change_seq = next_change_seq(connection)


@event.listens_for(Publication, "before_update")
def _turno_al_actualizar(mapper, connection, target: Publication) -> None:
    # Cubre los cambios por atributo del ORM. Las transiciones de estado usan
    # un UPDATE explícito, que no pasa por acá, y piden su turno ellas mismas
    # (app/services/transitions.py).
    session = object_session(target)
    if session is not None and session.is_modified(target, include_collections=False):
        target.change_seq = next_change_seq(connection)


class User(Base):
    """Issue #11 · Cuenta de una persona que usa PubTube (ADR-0009).

    Columnas de la tabla del issue #11, sección 2. El correo se guarda en
    minúsculas y sin espacios (`email_normalized`), así la unicidad no
    depende de cómo se escribió. La contraseña nunca se guarda: solo su hash
    Argon2id.
    """

    # "user" es palabra reservada en PostgreSQL.
    __tablename__ = "app_user"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email_normalized: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    # Nombre que se muestra. No es único: dos personas pueden llamarse igual.
    display_name: Mapped[str] = mapped_column(String(80), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    # Va en el claim `role` del JWT. El registro siempre crea "user"; otro
    # rol ("admin", o "viewer" para el gateway) se asigna en la base:
    # docs/cuenta-viewer-dev.md.
    role: Mapped[str] = mapped_column(
        String(30), nullable=False, default="user", server_default="user"
    )
    # Desactivar una cuenta corta el login y el refresh sin borrar su historial.
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )


class RefreshToken(Base):
    """Issue #11 · Una sesión de usuario (ADR-0009).

    El token es opaco y viaja en una cookie HttpOnly. Aquí solo queda su
    SHA-256: quien lea la tabla no puede usarlo. Cada refresh revoca la fila
    y crea otra con el mismo `family_id`; presentar una fila ya revocada
    revoca toda la familia, porque significa que alguien copió el token.
    """

    __tablename__ = "refresh_token"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    family_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # "Recordar sesión": la cookie sobrevive al cierre del navegador.
    persistent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, default=_utcnow
    )


class OAuthCredential(Base):
    """US-C3.2 · Tokens de Google de la cuenta de YouTube (ADR-0008).

    Tabla interna del módulo: no viaja en ningún contrato. Hoy hay una sola
    fila, la de la cuenta dueña del canal (id 'youtube').

    El refresh token y el access token van juntos y cifrados en
    `encrypted_tokens` (Fernet, ver app/oauth/token_store.py). En claro solo
    queda lo que no sirve para actuar en nombre de la cuenta.
    """

    __tablename__ = "oauth_credential"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    encrypted_tokens: Mapped[str] = mapped_column(Text, nullable=False)
    # Scopes otorgados, separados por espacio (formato de OAuth 2.0).
    scopes: Mapped[str] = mapped_column(Text, nullable=False)
    # Vencimiento del access token. El refresh token no tiene uno conocido.
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # Último consentimiento. Reconectar la cuenta lo reinicia; un refresh no.
    connected_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
