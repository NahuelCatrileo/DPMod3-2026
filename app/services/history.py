"""Listado histórico de publicaciones para la reconciliación (ADR-0011, ADR-0014).

Los eventos `publish.*` informan los cambios nuevos, pero quien los consume
(el Módulo 4) también necesita lo que pasó antes de conectarse o durante una
caída. `GET /api/publish` se lo da, y esta es su lógica.

Orden y cursor: cada cambio de una publicación toma un turno
(`publication.change_seq`) en el orden en que se confirma (ver
`PublicationChangeCounter`). Las filas salen ordenadas por ese turno y el
cursor es el turno de la última fila entregada. Garantías:

- todo cambio todavía no confirmado al leer tendrá un turno mayor que el
  cursor devuelto, así que ninguna fila se saltea, aunque haya escrituras
  concurrentes;
- una fila que cambia después de entregada toma un turno nuevo y vuelve a
  aparecer más adelante, con su `version` más alta;
- una fila aparece una sola vez por recorrido, con su último estado.

Por eso el cursor es también el punto de corte (watermark) de la proyección
del consumidor: guarda el último `nextCursor` y en la siguiente
reconciliación pide desde ahí.

Antes del issue #23 se ordenaba por `(updated_at, id)`. Esa clave podía
saltearse un cambio confirmado fuera de orden, y por eso se reemplazó. Un
cursor de ese formato se sigue aceptando: se traduce a un turno desde el que
no se pierde nada (puede repetir filas, que el consumidor descarta por
`version`).
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.domain.errors import InvalidScheduleDataError
from app.domain.states import PublishState
from app.infra.models import Publication

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


@dataclass(frozen=True)
class Cursor:
    """Turno de la última fila entregada. Se entrega lo que venga después."""

    change_seq: int


@dataclass(frozen=True)
class LegacyCursor:
    """Cursor anterior al issue #23: `(updatedAt, publishId)` de la última fila."""

    updated_at: datetime
    publish_id: str


@dataclass(frozen=True)
class HistoryPage:
    items: list[Publication]
    # Cursor después del último elemento. Si la página viene vacía, es el
    # recibido (en el formato actual): el consumidor siempre puede guardarlo.
    next_cursor: str | None
    has_more: bool


def _b64(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def encode_cursor(cursor: Cursor) -> str:
    return _b64({"s": cursor.change_seq})


def encode_legacy_cursor(cursor: LegacyCursor) -> str:
    """Formato anterior al issue #23. Solo para las pruebas de compatibilidad."""
    return _b64(
        {"u": cursor.updated_at.astimezone(dt_timezone.utc).isoformat(), "i": cursor.publish_id}
    )


def decode_cursor(value: str) -> Cursor | LegacyCursor:
    """El cursor es opaco para el cliente. Uno alterado responde 422."""
    try:
        padded = value + "=" * (-len(value) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if not isinstance(data, dict):
            raise ValueError("cursor sin campos")
        if "s" in data:
            change_seq = data["s"]
            # bool es subclase de int: `true` no es un turno.
            if type(change_seq) is not int or change_seq < 0:
                raise ValueError("turno inválido")
            return Cursor(change_seq=change_seq)
        updated_at = datetime.fromisoformat(data["u"])
        publish_id = data["i"]
        if updated_at.tzinfo is None or not isinstance(publish_id, str):
            raise ValueError("cursor incompleto")
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeError) as exc:
        raise InvalidScheduleDataError("El cursor no es válido.") from exc
    return LegacyCursor(updated_at=updated_at.astimezone(dt_timezone.utc), publish_id=publish_id)


def _legacy_to_change_seq(session: Session, cursor: LegacyCursor) -> int:
    """Turno desde el que retomar un cursor anterior sin perder nada.

    Todo lo que el cursor viejo no entregó todavía es posterior a
    `(updatedAt, publishId)`. Se retoma justo antes del menor turno de esas
    filas; si no hay ninguna, después del último turno. Es una sola consulta,
    así las dos partes ven la misma foto de la tabla.
    """
    posteriores = or_(
        Publication.updated_at > cursor.updated_at,
        and_(
            Publication.updated_at == cursor.updated_at,
            Publication.id > cursor.publish_id,
        ),
    )
    primero = select(func.min(Publication.change_seq)).where(posteriores).scalar_subquery()
    ultimo = select(func.max(Publication.change_seq)).scalar_subquery()
    return session.execute(select(func.coalesce(primero - 1, ultimo, 0))).scalar_one()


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

    after: int | None = None
    if cursor:
        decoded = decode_cursor(cursor)
        after = (
            decoded.change_seq
            if isinstance(decoded, Cursor)
            else _legacy_to_change_seq(session, decoded)
        )
        stmt = stmt.where(Publication.change_seq > after)

    # Una fila de más dice si hay otra página sin un COUNT aparte.
    stmt = stmt.order_by(Publication.change_seq).limit(limit + 1)
    rows = list(session.execute(stmt).scalars())
    has_more = len(rows) > limit
    items = rows[:limit]

    if items:
        next_cursor = encode_cursor(Cursor(items[-1].change_seq))
    elif after is not None:
        next_cursor = encode_cursor(Cursor(after))
    else:
        next_cursor = None

    return HistoryPage(items=items, next_cursor=next_cursor, has_more=has_more)
