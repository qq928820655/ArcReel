"""Alembic 迁移：Agent 凭证加上下文窗口与自动压缩窗口，降级时删除。"""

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


def test_credential_window_columns_added_and_dropped(
    alembic_cfg: tuple[Config, Path], migration_revisions: Callable[[str], tuple[str, str]]
):
    cfg, db_path = alembic_cfg
    revision, parent = migration_revisions("*_add_agent_credential_windows.py")

    command.upgrade(cfg, revision)
    cols = _columns(db_path, "agent_anthropic_credentials")
    assert "context_window" in cols
    assert "auto_compact_window" in cols

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO agent_anthropic_credentials "
                    "(user_id, preset_id, display_name, base_url, api_key, is_active, "
                    "multiplier, context_window, auto_compact_window, created_at, updated_at) "
                    "VALUES ('default', '__custom__', 'X', 'https://x', 'k', 0, 1.0, 200000, 180000, "
                    "'2026-11-29', '2026-11-29')"
                )
            )
            row = conn.execute(
                sa.text("SELECT context_window, auto_compact_window FROM agent_anthropic_credentials")
            ).one()
        assert tuple(row) == (200000, 180000)
    finally:
        engine.dispose()

    command.downgrade(cfg, parent)
    cols = _columns(db_path, "agent_anthropic_credentials")
    assert "context_window" not in cols
    assert "auto_compact_window" not in cols
