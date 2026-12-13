"""Versión de cada publicación e índice para el listado histórico (ADR-0011)

    + publication.version INTEGER NOT NULL DEFAULT 1
    + índice (updated_at, id): el orden y el cursor de GET /api/publish

`version` sube en 1 con cada cambio de estado, en el mismo UPDATE condicional
que lo escribe (`app/services/transitions.py`). Las filas que ya existían
quedan en 1: la cuenta empieza con esta migración, y lo único que se promete
es que crece con cada cambio posterior.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_INDICE = "ix_publication_updated_at_id"


def upgrade() -> None:
    op.add_column(
        "publication",
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_index(_INDICE, "publication", ["updated_at", "id"])


def downgrade() -> None:
    op.drop_index(_INDICE, table_name="publication")
    # SQLite no borra columnas con ALTER: batch copia la tabla sin ella.
    with op.batch_alter_table("publication") as batch:
        batch.drop_column("version")
