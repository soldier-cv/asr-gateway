"""widen provider secrets_ref to Text for inline credentials

页面直填密钥后，secrets_ref 需要存内联 JSON 对象（超过 128 字符），
故将列从 String(128) 放宽为 Text。旧的 env / 文件路径字符串兼容不变。

Revision ID: 7b1e2c3d4a5f
Revises: 06f73fe40181
Create Date: 2026-11-21
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '7b1e2c3d4a5f'
down_revision = '06f73fe40181'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # batch_alter_table 兼容 SQLite（需重建表）与 PostgreSQL（原地改类型）
    with op.batch_alter_table('providers_config') as batch_op:
        batch_op.alter_column(
            'secrets_ref',
            existing_type=sa.String(length=128),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table('providers_config') as batch_op:
        batch_op.alter_column(
            'secrets_ref',
            existing_type=sa.Text(),
            type_=sa.String(length=128),
            existing_nullable=True,
        )
