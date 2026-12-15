"""add reservation leases and usage time index

Revision ID: 8ad5a9a20d45
Revises: c1d2e3f4a5b6
Create Date: 2026-12-15 11:49:59.403106
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '8ad5a9a20d45'
down_revision = 'c1d2e3f4a5b6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'reservation_leases',
        sa.Column('key', sa.String(length=160), nullable=False),
        sa.Column('lease_id', sa.String(length=32), nullable=False),
        sa.Column('amount', sa.Float(), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('key', 'lease_id'),
    )
    op.create_index('idx_lease_expiry', 'reservation_leases', ['expires_at'])
    op.create_index('idx_lease_owner', 'reservation_leases', ['lease_id'])
    op.create_index('idx_token_usage_created', 'token_usage', ['created_at'])

    # 现有部署先迁移再替换单实例。旧进程仍要使用 reservations，绝不能在此清零或复制。


def downgrade() -> None:
    # 降级也须先排空请求，已入账流水与登录计数始终保留。
    op.drop_index('idx_token_usage_created', table_name='token_usage')
    op.drop_index('idx_lease_owner', table_name='reservation_leases')
    op.drop_index('idx_lease_expiry', table_name='reservation_leases')
    op.drop_table('reservation_leases')
