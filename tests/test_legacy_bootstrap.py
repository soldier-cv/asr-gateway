"""旧版 create_all 库的启动迁移兼容（v0.4.0 线上 exit 3 回归测试）。"""
from __future__ import annotations

from sqlalchemy import create_engine, text

from asr_gateway.db import Store
from asr_gateway.orm import Base


def test_init_schema_stamps_legacy_db(tmp_path):
    db = tmp_path / "legacy.db"
    raw = create_engine(f"sqlite:///{db}")
    Base.metadata.create_all(raw)  # 旧版启动方式：只有表，没有 alembic_version 记录
    raw.dispose()

    store = Store(str(db))
    store.init_schema()
    with store._engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    assert version == "7b1e2c3d4a5f"
    store.init_schema()  # 幂等
    with store._engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "7b1e2c3d4a5f"
    store._engine.dispose()
