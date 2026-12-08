"""视频汇总源纯逻辑：身份编解码、分配策略、成员可用态推进。"""

from __future__ import annotations

import pytest

from lib.config.source_pool import (
    NETWORK_STREAK_THRESHOLD,
    QUOTA_STREAK_THRESHOLD,
    RATE_LIMIT_STREAK_THRESHOLD,
    MemberAvailability,
    PoolMember,
    advance_member_state,
    has_any_available_member,
    is_member_unavailable,
    is_source_pool_provider,
    make_pool_provider_id,
    parse_pool_provider_id,
    pick_member,
)


class TestPoolIdentity:
    def test_make_and_parse_roundtrip(self):
        assert make_pool_provider_id(3) == "pool-3"
        assert parse_pool_provider_id("pool-3") == 3

    @pytest.mark.parametrize("value", ["pool-3", "pool-1", "pool-42"])
    def test_recognizes_pool_ids(self, value: str):
        assert is_source_pool_provider(value) is True

    @pytest.mark.parametrize(
        "value",
        ["pool-", "pool-0", "pool--1", "pool-abc", "custom-3", "gemini-aistudio", "", None, 3],
    )
    def test_rejects_non_pool_ids(self, value):
        assert is_source_pool_provider(value) is False

    def test_parse_rejects_malformed(self):
        with pytest.raises(ValueError, match="not a source pool"):
            parse_pool_provider_id("custom-3")


class TestAdvanceMemberState:
    def test_success_clears_all(self):
        assert advance_member_state(
            quota_streak=1,
            network_streak=3,
            rate_limit_streak=2,
            quota_exhausted=False,
            network_unreachable=False,
            succeeded=True,
        ) == (0, 0, 0)

    def test_quota_increments_then_clamps_at_threshold(self):
        q, n, r = 0, 0, 0
        for _ in range(QUOTA_STREAK_THRESHOLD - 1):
            q, n, r = advance_member_state(
                quota_streak=q,
                network_streak=n,
                rate_limit_streak=r,
                quota_exhausted=True,
                network_unreachable=False,
                succeeded=False,
            )
        assert q == QUOTA_STREAK_THRESHOLD - 1
        # 达到阈值后钳到阈值并保持：池里没有「下一行」，靠 streak 本身表达当天不可用。
        q, n, r = advance_member_state(
            quota_streak=q,
            network_streak=n,
            rate_limit_streak=r,
            quota_exhausted=True,
            network_unreachable=False,
            succeeded=False,
        )
        assert q == QUOTA_STREAK_THRESHOLD
        # 再失败也不清零，保持可用判定直到次日重置
        q2, _, _ = advance_member_state(
            quota_streak=q,
            network_streak=n,
            rate_limit_streak=r,
            quota_exhausted=True,
            network_unreachable=False,
            succeeded=False,
        )
        assert q2 == QUOTA_STREAK_THRESHOLD
        assert is_member_unavailable(quota_streak=q2, network_streak=0) is True

    def test_network_uses_its_own_threshold(self):
        q, n, r = 0, 0, 0
        for _ in range(NETWORK_STREAK_THRESHOLD - 1):
            q, n, r = advance_member_state(
                quota_streak=q,
                network_streak=n,
                rate_limit_streak=r,
                quota_exhausted=False,
                network_unreachable=True,
                succeeded=False,
            )
        assert n == NETWORK_STREAK_THRESHOLD - 1
        q, n, r = advance_member_state(
            quota_streak=q,
            network_streak=n,
            rate_limit_streak=r,
            quota_exhausted=False,
            network_unreachable=True,
            succeeded=False,
        )
        assert n == NETWORK_STREAK_THRESHOLD

    def test_rate_limit_uses_its_own_threshold(self):
        q, n, r = 0, 0, 0
        for _ in range(RATE_LIMIT_STREAK_THRESHOLD - 1):
            q, n, r = advance_member_state(
                quota_streak=q,
                network_streak=n,
                rate_limit_streak=r,
                quota_exhausted=False,
                network_unreachable=False,
                rate_limited=True,
                succeeded=False,
            )
        assert r == RATE_LIMIT_STREAK_THRESHOLD - 1
        assert q == 0
        assert n == 0
        q, n, r = advance_member_state(
            quota_streak=q,
            network_streak=n,
            rate_limit_streak=r,
            quota_exhausted=False,
            network_unreachable=False,
            rate_limited=True,
            succeeded=False,
        )
        assert r == RATE_LIMIT_STREAK_THRESHOLD
        assert is_member_unavailable(quota_streak=0, network_streak=0, rate_limit_streak=r) is True

    def test_unrelated_failure_keeps_streaks(self):
        assert advance_member_state(
            quota_streak=1,
            network_streak=2,
            rate_limit_streak=1,
            quota_exhausted=False,
            network_unreachable=False,
            succeeded=False,
        ) == (1, 2, 1)

    def test_is_member_unavailable_by_any_threshold(self):
        assert is_member_unavailable(quota_streak=QUOTA_STREAK_THRESHOLD, network_streak=0) is True
        assert is_member_unavailable(quota_streak=0, network_streak=NETWORK_STREAK_THRESHOLD) is True
        assert (
            is_member_unavailable(quota_streak=0, network_streak=0, rate_limit_streak=RATE_LIMIT_STREAK_THRESHOLD)
            is True
        )
        assert is_member_unavailable(quota_streak=1, network_streak=4, rate_limit_streak=2) is False

    def test_is_member_unavailable_when_manually_disabled(self):
        # 手动今日停用即使三个 streak 全 0 也判不可用。
        assert is_member_unavailable(quota_streak=0, network_streak=0, manually_disabled=True) is True


def _members(*specs: tuple[int, str, str]) -> tuple[PoolMember, ...]:
    return tuple(PoolMember(position=p, provider_id=prov, model_id=m) for p, prov, m in specs)


class TestPickMember:
    def test_picks_least_loaded(self):
        members = _members((0, "a", "m"), (1, "b", "m"), (2, "c", "m"))
        chosen = pick_member(
            members,
            availability={},
            occupied={"a": 2, "b": 0, "c": 1},
            capacity={"a": 3, "b": 3, "c": 3},
        )
        assert chosen is not None
        assert chosen.provider_id == "b"

    def test_tie_breaks_by_position(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(members, availability={}, occupied={"a": 0, "b": 0}, capacity={"a": 3, "b": 3})
        assert chosen is not None
        assert chosen.provider_id == "a"

    def test_skips_full_member(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(members, availability={}, occupied={"a": 3, "b": 1}, capacity={"a": 3, "b": 3})
        assert chosen is not None
        assert chosen.provider_id == "b"

    def test_skips_unavailable_member(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(quota_streak=QUOTA_STREAK_THRESHOLD)},
            occupied={"a": 0, "b": 1},
            capacity={"a": 3, "b": 3},
        )
        assert chosen is not None
        assert chosen.provider_id == "b"

    def test_skips_manually_disabled_member(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(manually_disabled=True)},
            occupied={"a": 0, "b": 1},
            capacity={"a": 3, "b": 3},
        )
        assert chosen is not None
        assert chosen.provider_id == "b"

    def test_skips_unsupported_provider(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(members, availability={}, occupied={"a": 0, "b": 0}, capacity={"a": 0, "b": 3})
        assert chosen is not None
        assert chosen.provider_id == "b"

    def test_returns_none_when_all_full(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(members, availability={}, occupied={"a": 3, "b": 3}, capacity={"a": 3, "b": 3})
        assert chosen is None

    def test_skips_rate_limited_member(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(rate_limit_streak=RATE_LIMIT_STREAK_THRESHOLD)},
            occupied={"a": 0, "b": 1},
            capacity={"a": 3, "b": 3},
        )
        assert chosen is not None
        assert chosen.provider_id == "b"

    def test_returns_none_when_all_unavailable(self):
        members = _members((0, "a", "m"))
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(network_streak=NETWORK_STREAK_THRESHOLD)},
            occupied={"a": 0},
            capacity={"a": 3},
        )
        assert chosen is None

    def test_returns_none_when_all_rate_limited(self):
        members = _members((0, "a", "m"))
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(rate_limit_streak=RATE_LIMIT_STREAK_THRESHOLD)},
            occupied={"a": 0},
            capacity={"a": 3},
        )
        assert chosen is None

    def test_returns_none_when_empty(self):
        assert pick_member((), availability={}, occupied={}, capacity={}) is None

    def test_skips_duration_limited_member_for_long_request(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(duration_limit_seconds=5)},
            occupied={"a": 0, "b": 0},
            capacity={"a": 3, "b": 3},
            request_seconds=10,
        )
        assert chosen is not None
        assert chosen.provider_id == "b"

    def test_keeps_duration_limited_member_for_short_request(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        # a 上限 5s，请求 5s（≤上限）→ a 仍可选；平手按位置取 a
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(duration_limit_seconds=5)},
            occupied={"a": 0, "b": 0},
            capacity={"a": 3, "b": 3},
            request_seconds=5,
        )
        assert chosen is not None
        assert chosen.provider_id == "a"

    def test_ignores_duration_limit_when_request_seconds_unknown(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        # 时长未知（None）不按时长过滤，a 仍可选
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(duration_limit_seconds=5)},
            occupied={"a": 0, "b": 0},
            capacity={"a": 3, "b": 3},
            request_seconds=None,
        )
        assert chosen is not None
        assert chosen.provider_id == "a"

    def test_returns_none_when_only_member_duration_limited_for_long_request(self):
        members = _members((0, "a", "m"))
        chosen = pick_member(
            members,
            availability={"a": MemberAvailability(duration_limit_seconds=5)},
            occupied={"a": 0},
            capacity={"a": 3},
            request_seconds=10,
        )
        assert chosen is None


class TestHasAnyAvailableMember:
    def test_true_when_a_member_is_available_even_if_occupied(self):
        members = _members((0, "a", "m"))
        # 占用满不算「不可用」：has_any 只看当天可用性与供应商支持，不看占用
        assert has_any_available_member(members, availability={}, capacity={"a": 3}) is True

    def test_false_when_all_unavailable(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        assert (
            has_any_available_member(
                members,
                availability={
                    "a": MemberAvailability(quota_streak=QUOTA_STREAK_THRESHOLD),
                    "b": MemberAvailability(network_streak=NETWORK_STREAK_THRESHOLD),
                },
                capacity={"a": 3, "b": 3},
            )
            is False
        )

    def test_false_when_all_unsupported(self):
        members = _members((0, "a", "m"))
        assert has_any_available_member(members, availability={}, capacity={"a": 0}) is False

    def test_false_when_all_rate_limited(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        assert (
            has_any_available_member(
                members,
                availability={
                    "a": MemberAvailability(rate_limit_streak=RATE_LIMIT_STREAK_THRESHOLD),
                    "b": MemberAvailability(rate_limit_streak=RATE_LIMIT_STREAK_THRESHOLD),
                },
                capacity={"a": 3, "b": 3},
            )
            is False
        )

    def test_skips_duration_limited_member_for_long_request(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        assert (
            has_any_available_member(
                members,
                availability={"a": MemberAvailability(duration_limit_seconds=5)},
                capacity={"a": 3, "b": 3},
                request_seconds=10,
            )
            is True
        )

    def test_false_when_all_duration_limited_for_long_request(self):
        members = _members((0, "a", "m"), (1, "b", "m"))
        assert (
            has_any_available_member(
                members,
                availability={
                    "a": MemberAvailability(duration_limit_seconds=5),
                    "b": MemberAvailability(duration_limit_seconds=5),
                },
                capacity={"a": 3, "b": 3},
                request_seconds=10,
            )
            is False
        )

    def test_true_when_duration_limited_but_request_short(self):
        members = _members((0, "a", "m"))
        assert (
            has_any_available_member(
                members,
                availability={"a": MemberAvailability(duration_limit_seconds=5)},
                capacity={"a": 3},
                request_seconds=5,
            )
            is True
        )
