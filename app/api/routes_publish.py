"""US-C1 · Subtarea 1.2 — Endpoints de publicación.

Rutas y códigos según Guía Técnica §5. No los cambien sin §5.4.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.orm import Session

from app.api.auth import history_scope, owner_scope, require_jwt
from app.api.schemas import (
    ErrorResponse,
    PublicationItem,
    PublicationPage,
    ScheduleRequest,
    ScheduleResponse,
    StatusResponse,
)
from app.domain.errors import PublicationNotFoundError
from app.domain.states import PublishState
from app.infra.db import get_session
from app.infra.models import Publication
from app.services import history, scheduling

# Todas las rutas de publicación exigen un JWT válido (ADR-0005).
router = APIRouter(
    prefix="/api/publish",
    tags=["publish"],
    dependencies=[Depends(require_jwt)],
    responses={401: {"model": ErrorResponse, "description": "UNAUTHORIZED"}},
)

_ERROR_RESPONSES = {
    409: {"model": ErrorResponse, "description": "SCHEDULE_CONFLICT"},
    422: {"model": ErrorResponse, "description": "INVALID_METADATA"},
}


@router.post(
    "/schedule",
    response_model=ScheduleResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_ERROR_RESPONSES,
    summary="Programar la publicación de un contenido (US-C1)",
)
def schedule(
    body: ScheduleRequest,
    session: Session = Depends(get_session),
    x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    claims: dict[str, Any] = Depends(require_jwt),
) -> ScheduleResponse:
    publication = scheduling.schedule_publication(
        session,
        content_id=body.contentId,
        schedule_at=body.scheduleAt,
        tz_name=body.timezone,
        correlation_id=x_correlation_id,
        owner_id=claims["sub"],
    )
    return ScheduleResponse(
        publishId=publication.id,
        state=publication.state,
        scheduleAt=publication.schedule_at,
        timezone=publication.timezone,
        correlationId=publication.correlation_id,
    )


def _status_response(publication: Publication) -> StatusResponse:
    return StatusResponse(
        publishId=publication.id,
        state=publication.state,
        scheduleAt=publication.schedule_at,
        timezone=publication.timezone,
        attempts=publication.attempts,
        youtubeVideoId=publication.youtube_video_id,
        lastError=publication.last_error,
        correlationId=publication.correlation_id,
        version=publication.version,
    )


@router.get(
    "/{publish_id}/status",
    response_model=StatusResponse,
    responses={404: {"model": ErrorResponse, "description": "CONTENT_NOT_FOUND"}},
    summary="Estado de una publicación (US-C6)",
)
def get_status(
    publish_id: str,
    session: Session = Depends(get_session),
    claims: dict[str, Any] = Depends(require_jwt),
) -> StatusResponse:
    # La publicación de otro usuario responde igual que una inexistente:
    # un 403 confirmaría que ese publishId existe (ADR-0009).
    publication = scheduling.get_publication(
        session, publish_id, owner_id=owner_scope(claims)
    )
    if publication is None:
        raise PublicationNotFoundError(publish_id)
    return _status_response(publication)


@router.post(
    "/{publish_id}/now",
    response_model=StatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        404: {"model": ErrorResponse, "description": "CONTENT_NOT_FOUND"},
        409: {"model": ErrorResponse, "description": "SCHEDULE_CONFLICT"},
    },
    summary="Reintentar ahora una publicación fallida (US-C7)",
)
def retry_now(
    publish_id: str,
    session: Session = Depends(get_session),
    claims: dict[str, Any] = Depends(require_jwt),
) -> StatusResponse:
    """Pasa una publicación `failed` a `pending` y la ejecuta de inmediato.
    """
    publication = scheduling.retry_publication(
        session,
        publish_id,
        owner_id=owner_scope(claims),
        requested_by=str(claims.get("sub") or ""),
    )
    return _status_response(publication)


@router.get(
    "",
    response_model=PublicationPage,
    responses={
        403: {"model": ErrorResponse, "description": "UNAUTHORIZED (servicio sin publish-reader)"},
        422: {"model": ErrorResponse, "description": "INVALID_METADATA (filtro o cursor inválido)"},
    },
    summary="Historial de publicaciones para la reconciliación (ADR-0011)",
)
def list_publications(
    session: Session = Depends(get_session),
    claims: dict[str, Any] = Depends(require_jwt),
    updated_from: datetime | None = Query(
        default=None,
        alias="from",
        description="`updatedAt` desde (incluido). ISO-8601; sin offset se toma como UTC.",
    ),
    updated_to: datetime | None = Query(
        default=None,
        alias="to",
        description="`updatedAt` hasta (excluido). ISO-8601; sin offset se toma como UTC.",
    ),
    state: list[PublishState] | None = Query(
        default=None, description="Uno o más estados: `state=pending&state=failed`."
    ),
    content_id: str | None = Query(default=None, alias="contentId", max_length=64),
    correlation_id: str | None = Query(default=None, alias="correlationId", max_length=36),
    owner_id: str | None = Query(
        default=None,
        alias="ownerId",
        max_length=255,
        description="Con un token de usuario solo puede reducir el resultado a lo propio.",
    ),
    cursor: str | None = Query(
        default=None,
        max_length=512,
        description=(
            "El `nextCursor` de la respuesta anterior. Es también el punto de corte "
            "de la sincronización: ningún cambio sin entregar queda antes de él (ADR-0014)."
        ),
    ),
    limit: int = Query(default=history.DEFAULT_LIMIT, ge=1, le=history.MAX_LIMIT),
) -> PublicationPage:
    page = history.list_publications(
        session,
        owner_id=history_scope(claims),
        updated_from=updated_from,
        updated_to=updated_to,
        states=state,
        content_id=content_id,
        correlation_id=correlation_id,
        owner_filter=owner_id,
        cursor=cursor,
        limit=limit,
    )
    return PublicationPage(
        items=[
            PublicationItem(
                publishId=p.id,
                contentId=p.content_id,
                ownerId=p.owner_id,
                state=p.state,
                scheduleAt=p.schedule_at,
                timezone=p.timezone,
                attempts=p.attempts,
                version=p.version,
                youtubeVideoId=p.youtube_video_id,
                lastError=p.last_error,
                correlationId=p.correlation_id,
                createdAt=p.created_at,
                updatedAt=p.updated_at,
            )
            for p in page.items
        ],
        nextCursor=page.next_cursor,
        hasMore=page.has_more,
    )
