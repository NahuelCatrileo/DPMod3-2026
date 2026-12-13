"""Listado histórico de publicaciones para la reconciliación (ADR-0011).

Los eventos `publish.*` informan los cambios nuevos, pero quien los consume
(el Módulo 4) también necesita lo que pasó antes de conectarse o durante una
caída. `GET /api/publish` se lo da, y esta es su lógica.

Orden y cursor: las filas salen ordenadas por `(updated_at, id)` y el cursor
es la pareja de la última fila entregada. Es paginación por clave, no por
offset, y eso importa porque las filas cambian mientras se recorren:

- una fila que cambia de estado después de entregada recibe un `updated_at`
  nuevo y vuelve a aparecer más adelante, con su `version` más alta;
- ninguna fila se saltea: un cambio solo puede mover una fila hacia adelante.

Por eso el mismo cursor sirve para paginar y para seguir sincronizando
después: el consumidor guarda el último `nextCursor` y en la siguiente
reconciliación pide desde ahí.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.domain.errors import InvalidScheduleDataError
from app.domain.states import PublishState
from app.infra.models import Publication

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


@dataclass(frozen=True)
class Cursor:
    updated_at: datetime
    publish_id: str


@dataclass(frozen=True)
class HistoryPage:
    items: list[Publication]
    # Cursor después del último elemento. Si la página viene vacía, es el
    # mismo que se recibió: el consumidor siempre puede guardar este valor.
    next_cursor: str | None
    has_more: bool


def encode_cursor(cursor: Cursor) -> str:
    raw = json.dumps(
        {"u": cursor.updated_at.astimezone(dt_timezone.utc).isoformat(), "i": cursor.publish_id},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(value: str) -> Cursor:
    """El cursor es opaco para el cliente. Uno alterado responde 422."""
    try:
        padded = value + "=" * (-len(value) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        updated_at = datetime.fromisoformat(data["u"])
        publish_id = data["i"]
        if updated_at.tzinfo is None or not isinstance(publish_id, str):
            raise ValueError("cursor incompleto")
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeError) as exc:
        raise InvalidScheduleDataError("El cursor no es válido.") from exc
    return Cursor(updated_at=updated_at.astimezone(dt_timezone.utc), publish_id=publish_id)


def _utc(value: datetime) -> datetime:
    # Sin offset se interpreta en UTC, como documenta el contrato.
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_timezone.utc)
    return value.astimezone(dt_timezone.utc)


def list_publications(
    session: Session,
    *,
    owner_id: str | None,
    updated_from: datetime | None = None,
    updated_to: datetime | None = None,
    states: Sequence[PublishState] | None = None,
    content_id: str | None = None,
    correlation_id: str | None = None,
    owner_filter: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> HistoryPage:
    """Una página del historial.

    `owner_id` es el alcance que impone el token (`history_scope`): si viene,
    no se ve nada fuera de él, pida lo que pida el cliente. `owner_filter` es
    el filtro `ownerId` de la consulta; con un token de usuario solo puede
    reducir el resultado, nunca ampliarlo.
    """
    stmt = select(Publication)

    if owner_id is not None:
        stmt = stmt.where(Publication.owner_id == owner_id)
    if owner_filter is not None:
        stmt = stmt.where(Publication.owner_id == owner_filter)
    if updated_from is not None:
        stmt = stmt.where(Publication.updated_at >= _utc(updated_from))
    if updated_to is not None:
        stmt = stmt.where(Publication.updated_at < _utc(updated_to))
    if states:
        stmt = stmt.where(Publication.state.in_([s.value for s in states]))
    if content_id is not None:
        stmt = stmt.where(Publication.content_id == content_id)
    if correlation_id is not None:
        stmt = stmt.where(Publication.correlation_id == correlation_id)

    after = decode_cursor(cursor) if cursor else None
    if after is not None:
        stmt = stmt.where(
            or_(
                Publication.updated_at > after.updated_at,
                and_(
                    Publication.updated_at == after.updated_at,
                    Publication.id > after.publish_id,
                ),
            )
        )

    # Una fila de más dice si hay otra página sin un COUNT aparte.
    stmt = stmt.order_by(Publication.updated_at, Publication.id).limit(limit + 1)
    rows = list(session.execute(stmt).scalars())
    has_more = len(rows) > limit
    items = rows[:limit]

    if items:
        last = items[-1]
        next_cursor = encode_cursor(Cursor(last.updated_at, last.id))
    else:
        next_cursor = cursor

    return HistoryPage(items=items, next_cursor=next_cursor, has_more=has_more)
