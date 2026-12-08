"""供应商可用态增加手动「今日停用」标记。

Revision ID: c3a7e2f91b04
Revises: b1d4e6f8a0c2

自动检测按连续限流/额度/网络失败达阈值才把成员标为当天不可用，未达阈值前仍会被分配。
用户肉眼发现某源实际已限流时，用监控页的「今日停用」按钮亲手关掉它，当天不再分配；
北京零点每日重置与 streak 一并清零，次日自动恢复。存量行补 false。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c3a7e2f91b04"
down_revision: str | Sequence[str] | None = "b1d4e6f8a0c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "provider_availability_state",
        sa.Column("manually_disabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("provider_availability_state", "manually_disabled")
