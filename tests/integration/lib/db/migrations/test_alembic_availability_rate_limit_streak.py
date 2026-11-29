"""Alembic 迁移：供应商可用态表新增限流计数列，降级时删除。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config

from alembic import command


def _columns(db_path: Path, table: str) -> set[str]:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        return {col["name"] for col in sa.inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def test_rate_limit_streak_column_added_and_dropped(
    alembic_cfg: tuple[Config, Path], migration_revisions: Callable[[str], tuple[str, str]]
):
    cfg, db_path = alembic_cfg
    revision, parent = migration_revisions("*_add_availability_rate_limit_streak.py")

    command.upgrade(cfg, revision)
    assert "rate_limit_streak" in _columns(db_path, "provider_availability_state")

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO provider_availability_state "
                    "(provider_id, media_type, quota_streak, network_streak, rate_limit_streak, "
                    "last_reset_on, updated_at) "
                    "VALUES ('custom-2', 'video', 0, 0, 3, NULL, '2026-11-24')"
                )
            )
            value = conn.execute(
                sa.text("SELECT rate_limit_streak FROM provider_availability_state WHERE provider_id='custom-2'")
            ).scalar_one()
        assert value == 3
    finally:
        engine.dispose()

    command.downgrade(cfg, parent)
    assert "rate_limit_streak" not in _columns(db_path, "provider_availability_state")
