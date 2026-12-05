"""不依赖 AstrBot 的冒烟测试：直接运行 `python tests/test_smoke.py`。

覆盖事件解析、落库去重、成员汇总、申请状态、邀请榜与保留期清理。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from grouplog.collector import NormalizedEvent, parse_aiocqhttp, parse_comment
from grouplog.format import (
    fmt_duration,
    render_applications,
    render_invite,
    render_person,
    render_records,
)
from grouplog.store import Store


def test_parse_comment() -> None:
    question, answer = parse_comment("问题：为什么想进群？\n答案：写代码")
    assert question == "为什么想进群？", question
    assert answer == "写代码", answer

    # 只给答案、带全角冒号、前后有空格
    question, answer = parse_comment("  答案 ： 朋友推荐 ")
    assert question == ""
    assert answer == "朋友推荐"

    # 兼容「回答」关键字
    question, answer = parse_comment("问题：暗号\r\n回答：天王盖地虎")
    assert question == "暗号"
    assert answer == "天王盖地虎"

    # 完全不是问答格式
    assert parse_comment("随便写点什么") == ("", "")


def test_parse_events() -> None:
    join = parse_aiocqhttp(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "sub_type": "invite",
            "group_id": 987654321,
            "user_id": 123456789,
            "operator_id": 111111111,
            "time": 1700000000,
        }
    )
    assert join is not None
    assert (join.kind, join.source, join.operator_id) == (
        "join",
        "invite",
        "111111111",
    )
    assert join.ts == 1700000000

    approve = parse_aiocqhttp(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "sub_type": "approve",
            "group_id": 987654321,
            "user_id": 123456789,
            "operator_id": 222222222,
            "time": 1700000001,
        }
    )
    assert approve is not None and approve.source == "approve"

    leave = parse_aiocqhttp(
        {
            "post_type": "notice",
            "notice_type": "group_decrease",
            "sub_type": "leave",
            "group_id": 987654321,
            "user_id": 123456789,
            "operator_id": 0,
            "time": 1700000002,
        }
    )
    assert leave is not None
    assert leave.kind == "leave" and leave.operator_id is None

    application = parse_aiocqhttp(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "add",
            "group_id": 987654321,
            "user_id": 123456789,
            "comment": "问题：暗号？\n答案：芝麻开门",
            "flag": "abc123",
            "time": 1700000003,
        }
    )
    assert application is not None
    assert application.kind == "apply"
    assert application.question == "暗号？"
    assert application.answer == "芝麻开门"
    assert application.flag == "abc123"

    # 群消息、禁言以及无效 ID 应当被忽略
    assert parse_aiocqhttp({"post_type": "message"}) is None
    assert (
        parse_aiocqhttp(
            {"post_type": "notice", "notice_type": "group_ban", "group_id": 1}
        )
        is None
    )
    assert (
        parse_aiocqhttp(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "sub_type": "invite",
                "group_id": 0,
                "user_id": 123456789,
            }
        )
        is None
    )
    assert (
        parse_aiocqhttp(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "sub_type": "invite",
                "group_id": 987654321,
                "user_id": "0",
            }
        )
        is None
    )

    # operator_id=0 应归一化为 None，非法时间戳应回退 now
    fallback_ev = parse_aiocqhttp(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "sub_type": "approve",
            "group_id": 987654321,
            "user_id": 123456789,
            "operator_id": 0,
            "time": 0,
        },
        now=1700001234,
    )
    assert fallback_ev is not None
    assert fallback_ev.operator_id is None
    assert fallback_ev.ts == 1700001234


def test_format() -> None:
    assert fmt_duration(30) == "不到 1 分钟"
    assert fmt_duration(3600) == "1 小时"
    assert fmt_duration(90000) == "1 天 1 小时"

    app_text = render_applications(
        [
            {
                "user_id": "444444444",
                "created_at": 1700000000,
                "status": "pending",
                "question": "问题\r\n换行",
                "answer": "回答   空格",
            }
        ],
        page=1,
        pages=1,
        total=1,
        pending=1,
        nicknames={"444444444": "老成员"},
    )
    assert "老成员(444444444)" in app_text
    assert "\r" not in app_text
    assert "问题 换行" in app_text and "回答 空格" in app_text


async def test_store() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        store = Store(Path(temp_dir) / "records.db")
        platform = "aiocqhttp"
        group = "987654321"
        base = int(time.time()) - 3600

        first = NormalizedEvent(
            kind="join",
            user_id="123456789",
            group_id=group,
            ts=base,
            sub_type="invite",
            operator_id="111111111",
            source="invite",
        )
        assert await store.record(platform, first, "张三", None) is True
        # 同一事件重放：不重复计数
        assert await store.record(platform, first, "张三", None) is False
        state = await store.member(platform, group, "123456789")
        assert state is not None and state["join_count"] == 1
        assert state["left_at"] is None

        second = NormalizedEvent(
            kind="join",
            user_id="123456789",
            group_id=group,
            ts=base + 100,
            sub_type="approve",
            operator_id="222222222",
            source="approve",
        )
        assert await store.record(platform, second, "张三", None) is True
        state = await store.member(platform, group, "123456789")
        assert state is not None and state["join_count"] == 2

        leave = NormalizedEvent(
            kind="leave",
            user_id="123456789",
            group_id=group,
            ts=base + 200,
            sub_type="leave",
            source="leave",
        )
        assert await store.record(platform, leave, "张三", None) is True
        state = await store.member(platform, group, "123456789")
        assert state is not None
        assert state["left_at"] == base + 200 and state["leave_count"] == 1

        # 邀请榜只统计 invite
        assert await store.record(
            platform,
            NormalizedEvent(
                kind="join",
                user_id="333333333",
                group_id=group,
                ts=base + 300,
                sub_type="invite",
                operator_id="111111111",
                source="invite",
            ),
            "李四",
            None,
        )
        rank = await store.invite_rank(platform, group, 0)
        assert rank == [{"operator_id": "111111111", "c": 2}], rank

        # 申请落库 + 审批回填
        application = NormalizedEvent(
            kind="apply",
            user_id="444444444",
            group_id=group,
            ts=base + 400,
            sub_type="add",
            source="apply",
            comment="问题：暗号？\n答案：芝麻",
            question="暗号？",
            answer="芝麻",
            flag="flag-1",
        )
        assert await store.record(platform, application, None, {"raw": True}) is True
        assert await store.record(platform, application, None, {"raw": True}) is False
        counts = await store.application_counts(platform, group)
        assert counts.get("pending") == 1, counts
        assert (
            await store.approve_pending_application(
                platform, group, "444444444", "222222222", base + 500
            )
            is True
        )
        apps = await store.recent_applications(platform, group, 10, 0)
        assert apps and apps[0]["status"] == "approved"

        # 查询与统计
        recent = await store.recent_joins(platform, group, 10, 0)
        assert [row["user_id"] for row in recent] == [
            "333333333",
            "123456789",
            "123456789",
        ]
        stats = await store.member_stats(platform, group, 0)
        assert stats == {"join": 3, "leave": 1}, stats

        # 乱序到达的中间入群事件：不能把已退群状态重新打开
        stale_join = NormalizedEvent(
            kind="join",
            user_id="123456789",
            group_id=group,
            ts=base + 150,
            sub_type="invite",
            operator_id="111111111",
            source="invite",
        )
        assert await store.record(platform, stale_join, None, None) is True
        state = await store.member(platform, group, "123456789")
        assert state is not None
        assert state["joined_at"] == base + 150
        assert state["left_at"] == base + 200

        # 保留期为 0 不清理事件
        removed, _ = await store.prune(0)
        assert removed == 0
        # 保留期 1 天：把 ts 挪到很久以前后应被清理
        old = NormalizedEvent(
            kind="join",
            user_id="555555555",
            group_id=group,
            ts=int(time.time()) - 3 * 86400,
            sub_type="invite",
            operator_id="111111111",
            source="invite",
        )
        assert await store.record(platform, old, "王五", None) is True
        removed, _ = await store.prune(1)
        assert removed == 1, removed

        nicknames = await store.nicknames_for(
            platform, group, ["123456789", "333333333"]
        )
        assert nicknames.get("333333333") == "李四", nicknames
        assert (
            await store.refresh_member_nicknames(
                platform, group, [("333333333", "李四改", None)]
            )
            == 1
        )
        # 相同昵称、card 为 None 时不应重复算作变更
        assert (
            await store.refresh_member_nicknames(
                platform, group, [("333333333", "李四改", None)]
            )
            == 0
        )
        # 更新群名片后，card 为 None 也不应误报变更
        assert (
            await store.refresh_member_nicknames(
                platform, group, [("333333333", "李四改", "名片A")]
            )
            == 1
        )
        assert (
            await store.refresh_member_nicknames(
                platform, group, [("333333333", "李四改", None)]
            )
            == 0
        )

        # 乱序到达的旧退群事件不应把当前在群成员覆盖成已退群
        late_leave = NormalizedEvent(
            kind="leave",
            user_id="333333333",
            group_id=group,
            ts=base + 200,
            sub_type="leave",
            source="leave",
        )
        assert await store.record(platform, late_leave, None, None) is True
        reordered_state = await store.member(platform, group, "333333333")
        assert reordered_state is not None
        assert reordered_state["left_at"] is None
        assert reordered_state["leave_count"] == 1

        # 无昵称事件也能回退展示成员表里的 card
        no_nick_join = NormalizedEvent(
            kind="join",
            user_id="333333333",
            group_id=group,
            ts=base + 600,
            sub_type="approve",
            operator_id="222222222",
            source="approve",
        )
        assert await store.record(platform, no_nick_join, None, None) is True
        latest_joins = await store.recent_joins(platform, group, 1, 0)
        assert latest_joins and latest_joins[0].get("member_card") == "名片A"

        person = render_person(
            "123456789",
            await store.member(platform, group, "123456789"),
            await store.user_events(platform, group, "123456789"),
            tz=None,
            nicknames={"111111111": "邀请人"},
            now_ts=int(time.time()),
        )
        assert "入群" in person and "退群" in person, person

        rendered = render_records(
            await store.recent_joins(platform, group, 10, 0),
            page=1,
            pages=1,
            total=3,
            offset=0,
            tz=None,
            nicknames={},
        )
        assert "入群记录" in rendered

        invite_rendered = render_invite(rank, days=30, nicknames={})
        assert "邀请榜" in invite_rendered and "邀请入群" in invite_rendered

        await store.close()


def main() -> None:
    test_parse_comment()
    test_parse_events()
    test_format()
    asyncio.run(test_store())
    print("smoke tests passed")


if __name__ == "__main__":
    main()
