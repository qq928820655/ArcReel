"""供应商可用态加限流计数。

Revision ID: 7d2b9f4a1c3e
Revises: 3c183e8d9af1

池成员失败转移此前只认额度耗尽与网络不可达；限流（429 / rate_limited / 风控）既不在额度
关键词里、也不是连接失败，于是被当作普通失败，既不标记成员不可用、也不转派，任务直接在
同一源上反复撞墙。

新增 ``rate_limit_streak`` 独立计数：连续多次限流后把成员判为当天不可用，转派其它成员。
存量行补 0，不迁数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "7d2b9f4a1c3e"
down_revision: str | Sequence[str] | None = "3c183e8d9af1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "provider_availability_state",
        sa.Column("rate_limit_streak", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("provider_availability_state", "rate_limit_streak")
