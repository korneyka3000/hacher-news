"""users

Revision ID: a41d8c6e2f07
Revises: 7c2e4a9d10b6
Create Date: 2026-12-25 08:45:00.000000

"""
from __future__ import annotations

import os
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a41d8c6e2f07'
down_revision: str | None = '7c2e4a9d10b6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    users = op.create_table('users',
    sa.Column('id', sa.BigInteger(), autoincrement=False, nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('unsubscribed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('notified_date', sa.Date(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    # Прежний список доступа становится первыми подписчиками. Сами id в коде не
    # пишем (репозиторий публичный), берём из .env, который уже прочитал env.py.
    raw = os.environ.get('BOT_ALLOWED_USER_IDS', '').replace(';', ',')
    ids = sorted({int(part) for part in raw.split(',') if part.strip().isdigit()})
    if ids:
        op.bulk_insert(users, [{'id': i} for i in ids])
    print(f'users: перенесено из BOT_ALLOWED_USER_IDS: {len(ids)}')


def downgrade() -> None:
    op.drop_table('users')
