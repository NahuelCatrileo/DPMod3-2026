"""Turno de cambio confirmado para el cursor del historial (issue #23, ADR-0014)

    + publication_change_counter(id, value): una sola fila, id = 1
    + publication.change_seq BIGINT NOT NULL, con índice único
      ux_publication_change_seq: el orden y el cursor de GET /api/publish

Las filas existentes reciben un turno en el orden que ya tenía el listado,
`(updated_at, id)`, y el contador arranca en el último. Así un cursor anterior
se traduce sin perder filas (`app/services/history.py`). El índice
`(updated_at, id)` de la 0005 se queda: lo usan los filtros `from`/`to`.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_INDICE = "ux_publication_change_seq"


def upgrade() -> None:
    op.create_table(
        "publication_change_counter",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("value", sa.BigInteger(), nullable=False),
    )
    op.add_column("publication", sa.Column("change_seq", sa.BigInteger(), nullable=True))
    # ROW_NUMBER existe en PostgreSQL y en SQLite >= 3.25.
    op.execute(
        "UPDATE publication SET change_seq = ("
        " SELECT t.turno FROM ("
        "  SELECT id, ROW_NUMBER() OVER (ORDER BY updated_at, id) AS turno FROM publication"
        " ) AS t WHERE t.id = publication.id)"
    )
    op.execute(
        "INSERT INTO publication_change_counter (id, value)"
        " SELECT 1, COALESCE(MAX(change_seq), 0) FROM publication"
    )
    # SQLite no cambia la nulabilidad con ALTER: batch copia la tabla.
    with op.batch_alter_table("publication") as batch:
        batch.alter_column("change_seq", existing_type=sa.BigInteger(), nullable=False)
    op.create_index(_INDICE, "publication", ["change_seq"], unique=True)


def downgrade() -> None:
    op.drop_index(_INDICE, table_name="publication")
    with op.batch_alter_table("publication") as batch:
        batch.drop_column("change_seq")
    op.drop_table("publication_change_counter")
