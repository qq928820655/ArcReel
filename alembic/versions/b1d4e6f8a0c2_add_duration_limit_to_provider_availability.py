"""供应商可用态增加分时长额度上限。

Revision ID: b1d4e6f8a0c2
Revises: 8e3c1a5b7d2f

号池型视频源按时长分档扣额度：短时长（如 5s）当天还有额度、更长时长（如 10s）要等次日。
``duration_limit_seconds`` 记录该源当天还能生成的最大视频时长（秒），分配侧据此把更长的任务
跳过该源、短任务照常使用。``NULL`` 表示无此限制（整源可用或整源已耗尽）。存量行补 NULL。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b1d4e6f8a0c2"
down_revision: str | Sequence[str] | None = "8e3c1a5b7d2f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("provider_availability_state", sa.Column("duration_limit_seconds", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("provider_availability_state", "duration_limit_seconds")
