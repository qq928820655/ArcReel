"""Agent Anthropic 凭证 ORM。

每个 user 至多一条 is_active=True，由 partial unique index 保证 (与
ProviderCredential 同模式)。
"""

from __future__ import annotations

from sqlalchemy import JSON, Boolean, Float, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import DEFAULT_USER_ID, Base, TimestampMixin


class AgentAnthropicCredential(TimestampMixin, Base):
    """用户保存的多套 Anthropic 凭证；可在 UI 上一键切换 active。"""

    __tablename__ = "agent_anthropic_credentials"
    __table_args__ = (
        Index("ix_agent_credential_user", "user_id"),
        # 每个 user 至多一条 is_active=True
        Index(
            "uq_agent_credential_one_active_per_user",
            "user_id",
            unique=True,
            sqlite_where=text("is_active = 1"),
            postgresql_where=text("is_active"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, default=DEFAULT_USER_ID)
    preset_id: Mapped[str] = mapped_column(String(64), nullable=False)  # "deepseek" | "__custom__" | ...
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    api_key: Mapped[str] = mapped_column(Text, nullable=False)  # 明文，读出 API mask_secret 脱敏
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    haiku_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    sonnet_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    opus_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    subagent_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 模型物理上下文窗口（token）。留空 = 交给 CLI/模型默认。仅作声明：真正生效还取决于上游模型
    # 是否支持该窗口（如 Anthropic 官方 Sonnet 4/4.5 的 1M beta）；第三方中转可能忽略。
    context_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 自动压缩窗口（token）。留空 = 回落环境变量 ARCREEL_AUTOCOMPACT_WINDOW / 默认 300k。
    auto_compact_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Agent 凭证倍率（docs/adr/0100、0102）：乘在经这条凭证的每次 Agent 调用的参考费用上，只此一级；为 0 时记 0。
    multiplier: Mapped[float] = mapped_column(Float, nullable=False, default=1.0, server_default=text("1"))
    # 档位到条目绑定（「模型厂商/官方模型名」）的映射，档位见 lib.agent.credential_tiers.TIERS。NULL 或缺某个档位 =
    # 按模型名现查；绑定的条目已不在目录里时同样回到按模型名现查。
    tier_bindings: Mapped[dict[str, str] | None] = mapped_column(JSON, nullable=True)
