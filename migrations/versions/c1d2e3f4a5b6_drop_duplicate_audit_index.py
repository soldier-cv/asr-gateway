"""drop duplicate audit_log created_at index

initial 迁移对 audit_log.created_at 建了两个同列索引，增加写放大。
保留 ORM 声明的 idx_audit_created，删除自动生成的 ix_audit_log_created_at。

Revision ID: c1d2e3f4a5b6
Revises: b8c4e1f3a2d7
Create Date: 2026-11-28
"""
from __future__ import annotations

from alembic import op


revision = 'c1d2e3f4a5b6'
down_revision = 'b8c4e1f3a2d7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index('ix_audit_log_created_at', table_name='audit_log')


def downgrade() -> None:
    op.create_index('ix_audit_log_created_at', 'audit_log', ['created_at'], unique=False)
