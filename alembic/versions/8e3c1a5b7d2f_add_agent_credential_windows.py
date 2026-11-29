"""Agent 凭证加上下文窗口与自动压缩窗口。

Revision ID: 8e3c1a5b7d2f
Revises: 7d2b9f4a1c3e

长会话在默认压缩窗口（约 168k）附近反复触发自动压缩，压缩单次耗时长，易撞网关超时。
把「模型上下文窗口」与「自动压缩窗口」下放到凭证级配置：凭证填了就按凭证值，留空回落
环境变量/默认。两列均可空，存量行补 NULL（即沿用默认）。

``context_window`` 只作声明，实际是否生效取决于上游模型（如官方 Sonnet 的 1M beta）。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "8e3c1a5b7d2f"
down_revision: str | Sequence[str] | None = "7d2b9f4a1c3e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_anthropic_credentials", sa.Column("context_window", sa.Integer(), nullable=True))
    op.add_column("agent_anthropic_credentials", sa.Column("auto_compact_window", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_anthropic_credentials", "auto_compact_window")
    op.drop_column("agent_anthropic_credentials", "context_window")
