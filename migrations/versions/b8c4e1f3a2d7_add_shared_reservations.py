"""add shared reservations table

预占计数（令牌点数 / 厂商额度 / 实时并发 / 登录失败）从进程内存迁到数据库，
使多 worker / 多实例共享同一份额度护栏。SQLite 与 PostgreSQL 均兼容。

Revision ID: b8c4e1f3a2d7
Revises: 7b1e2c3d4a5f
Create Date: 2026-11-28
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'b8c4e1f3a2d7'
down_revision = '7b1e2c3d4a5f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'reservations',
        sa.Column('key', sa.String(length=160), primary_key=True),
        sa.Column('amount', sa.Float(), nullable=False, server_default=sa.text('0')),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('reservations')
