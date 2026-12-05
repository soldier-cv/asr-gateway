"""Alembic 环境：从 DATABASE_URL / alembic.ini 取连接，绑定 ORM 元数据。"""
from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from asr_gateway.orm import Base  # noqa: F401 - 确保所有模型已注册到 metadata

config = context.config
if config.config_file_name:
    # 不要停用已存在的 logger：否则跑完迁移后 asr_gateway.* 的日志（含密钥告警）全部静默
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _url() -> str:
    env_url = os.environ.get("DATABASE_URL", "").strip()
    return env_url or config.get_main_option("sqlalchemy.url")


def run_migrations_offline() -> None:
    context.configure(
        url=_url(), target_metadata=target_metadata, literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(_url(), poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
