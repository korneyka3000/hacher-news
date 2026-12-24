"""digest_runs

Revision ID: 7c2e4a9d10b6
Revises: 1b918fe9f3b5
Create Date: 2026-12-24 14:30:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7c2e4a9d10b6'
down_revision: str | None = '1b918fe9f3b5'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('digest_runs',
    sa.Column('digest_date', sa.Date(), nullable=False),
    sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('digest_date')
    )
    # Уже вышедшие выпуски помечаем готовыми, иначе первый сигнал разослал бы
    # сегодняшний повторно.
    op.execute(
        "INSERT INTO digest_runs (digest_date, claimed_at, finished_at) "
        "SELECT DISTINCT digest_date, now(), now() FROM posts"
    )


def downgrade() -> None:
    op.drop_table('digest_runs')
