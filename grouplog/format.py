"""纯文本渲染。与 AstrBot 解耦，方便单测和复用。"""

from __future__ import annotations

from datetime import datetime, tzinfo

_STATUS_TEXT = {"pending": "待处理", "approved": "已入群", "expired": "已过期"}
_KIND_TEXT = {"join": "入群", "leave": "退群", "kick": "被踢"}


def _compact_text(text: str | None, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) > limit:
        return cleaned[:limit] + "…"
    return cleaned


def fmt_ts(ts: int | None, tz: tzinfo | None) -> str:
    try:
        moment = datetime.fromtimestamp(int(ts), tz)
    except (TypeError, ValueError, OSError, OverflowError):
        return "未知时间"
    now = datetime.now(tz)
    if moment.year == now.year:
        return moment.strftime("%m-%d %H:%M")
    return moment.strftime("%Y-%m-%d %H:%M")


def fmt_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "不到 1 分钟"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时" + (f" {minutes} 分钟" if minutes else "")
    days, hours = divmod(hours, 24)
    return f"{days} 天" + (f" {hours} 小时" if hours else "")


def name_of(user_id: str | None, nickname: str | None) -> str:
    if not user_id or str(user_id) == "0":
        return "未知"
    nick = (nickname or "").strip()
    if nick and nick != str(user_id):
        return f"{nick}({user_id})"
    return f"QQ{user_id}"


def _operator_text(
    source: str | None,
    operator_id: str | None,
    nicknames: dict[str, str],
) -> str:
    if source == "invite":
        return f"邀请 · 邀请人：{name_of(operator_id, nicknames.get(operator_id or ''))}"
    if source == "approve":
        return f"审批 · 审批人：{name_of(operator_id, nicknames.get(operator_id or ''))}"
    if source == "import":
        return "对账补录"
    return "入群"


def render_records(
    rows: list[dict],
    *,
    page: int,
    pages: int,
    total: int,
    offset: int,
    tz: tzinfo | None,
    nicknames: dict[str, str],
) -> str:
    if not rows:
        return "📋 还没有入群记录。\n可以先执行 /入群对账 把现有成员补录进来。"

    lines = [f"📋 入群记录（第 {page}/{pages} 页，共 {total} 条）"]
    for index, row in enumerate(rows, start=offset + 1):
        nick = (
            row.get("nickname")
            or row.get("member_card")
            or row.get("member_nickname")
        )
        lines.append(
            f"{index}. {name_of(row.get('user_id'), nick)} · "
            f"{fmt_ts(row.get('ts'), tz)}"
        )
        lines.append(
            "   "
            + _operator_text(
                row.get("source"),
                row.get("operator_id"),
                nicknames,
            )
        )
    if pages > 1:
        next_page = page + 1 if page < pages else 1
        lines.append(f"回复 /入群记录 {next_page} 翻页")
    return "\n".join(lines)


def render_person(
    user_id: str,
    state: dict | None,
    events: list[dict],
    *,
    tz: tzinfo | None,
    nicknames: dict[str, str],
    now_ts: int,
) -> str:
    nick = None
    if state:
        nick = state.get("card") or state.get("nickname")
    header = f"👤 {name_of(user_id, nick or nicknames.get(user_id))}"
    if not state:
        return f"{header}\n还没有这个人的入群记录。"

    joined_at = state.get("joined_at")
    left_at = state.get("left_at")
    in_group = left_at is None
    lines = [header, f"状态：{'在群' if in_group else '已退群'}"]

    counts = (
        f"入群 {int(state.get('join_count') or 0)} 次 ｜ "
        f"退群 {int(state.get('leave_count') or 0)} 次 ｜ "
        f"被踢 {int(state.get('kicked_count') or 0)} 次"
    )
    lines.append(counts)

    if joined_at:
        inviter = state.get("inviter_id")
        if inviter and str(inviter) != "0":
            source = state.get("source")
            label = {"invite": "邀请", "approve": "审批"}.get(
                str(source), "邀请/审批"
            )
            mode = f"（{label}：{name_of(inviter, nicknames.get(str(inviter)))}）"
        else:
            mode = ""
        lines.append(f"最近入群：{fmt_ts(joined_at, tz)}{mode}")
        if in_group:
            lines.append(f"已停留：{fmt_duration(now_ts - int(joined_at))}")
        elif left_at:
            lines.append(f"最近退群：{fmt_ts(left_at, tz)}")

    if events:
        lines.append("—— 最近记录 ——")
        for event in events:
            kind = str(event.get("kind"))
            label = _KIND_TEXT.get(kind, kind)
            detail = ""
            operator_id = event.get("operator_id")
            valid_op = operator_id and str(operator_id) != "0"
            if kind == "join":
                sub_type = event.get("sub_type")
                if sub_type == "invite" and valid_op:
                    detail = f"（邀请：{name_of(operator_id, nicknames.get(str(operator_id)))}）"
                elif sub_type == "approve" and valid_op:
                    detail = f"（审批：{name_of(operator_id, nicknames.get(str(operator_id)))}）"
            elif kind == "kick" and valid_op:
                detail = f"（操作人：{name_of(operator_id, nicknames.get(str(operator_id)))}）"
            lines.append(f"{fmt_ts(event.get('ts'), tz)}  {label}{detail}")
    return "\n".join(lines)


def render_stats(
    counts: dict[str, int],
    *,
    days: int,
    span_days: int,
) -> str:
    joins = int(counts.get("join", 0))
    leaves = int(counts.get("leave", 0))
    kicks = int(counts.get("kick", 0))
    net = joins - leaves - kicks
    period = f"近 {days} 天" if days > 0 else "全部时间"
    lines = [f"📊 入群统计（{period}）"]
    if joins == 0 and leaves == 0 and kicks == 0:
        lines.append("这个时间段还没有记录。")
        return "\n".join(lines)
    lines.append(f"入群 {joins} ｜ 退群 {leaves}（主动） ｜ 被踢 {kicks}")
    sign = "+" if net >= 0 else ""
    lines.append(f"净增 {sign}{net}")
    if days > 0:
        lines.append(f"日均入群 {joins / days:.1f}")
    elif span_days > 0:
        lines.append(f"日均入群 {joins / span_days:.1f}")
    return "\n".join(lines)


def render_invite(
    rows: list[dict],
    *,
    days: int,
    nicknames: dict[str, str],
) -> str:
    period = f"近 {days} 天" if days > 0 else "全部时间"
    lines = [f"🏆 邀请榜（{period}）"]
    if not rows:
        lines.append("还没有可统计的邀请入群记录。")
    else:
        for index, row in enumerate(rows, start=1):
            operator_id = str(row.get("operator_id"))
            lines.append(
                f"{index}. {name_of(operator_id, nicknames.get(operator_id))} — "
                f"{int(row.get('c') or 0)} 人"
            )
    lines.append("仅统计「邀请入群」；管理员审批入群不计入。")
    return "\n".join(lines)


def render_applications(
    rows: list[dict],
    *,
    page: int,
    pages: int,
    total: int,
    pending: int,
    offset: int = 0,
    tz: tzinfo | None = None,
    nicknames: dict[str, str] | None = None,
) -> str:
    if not rows:
        return "📝 还没有加群申请记录。"

    nick_map = nicknames or {}
    lines = [
        f"📝 加群申请（第 {page}/{pages} 页，共 {total} 条 · 待处理 {pending}）"
    ]
    for index, row in enumerate(rows, start=offset + 1):
        status = _STATUS_TEXT.get(str(row.get("status")), str(row.get("status")))
        uid = str(row.get("user_id") or "")
        display_name = name_of(uid, row.get("nickname") or nick_map.get(uid))
        lines.append(
            f"{index}. {display_name} · "
            f"{fmt_ts(row.get('created_at'), tz)} · {status}"
        )
        question = _compact_text(row.get("question"), 40)
        answer = _compact_text(row.get("answer"), 40)
        if question or answer:
            detail = "问题：" + (question or "（空）")
            if answer:
                detail += " ｜ 答案：" + answer
            lines.append("   " + detail)
        elif row.get("comment"):
            comment = _compact_text(row.get("comment"), 60)
            lines.append("   验证消息：" + comment)
        else:
            lines.append("   （无验证消息）")
    if pages > 1:
        next_page = page + 1 if page < pages else 1
        lines.append(f"回复 /入群申请 {next_page} 翻页")
    return "\n".join(lines)


def render_help() -> str:
    return "\n".join(
        [
            "📖 入群记录指令",
            "/入群记录 [页码] — 本群最近入群",
            "/入群记录 @某人 — 某人的入群/退群履历",
            "/入群记录 123456789 — 按 QQ 号查",
            "/入群统计 [7|30|全部] — 入群/退群/净增",
            "/邀请榜 [7|30|全部] — 邀请人排行",
            "/入群申请 [页码] — 加群申请与问答",
            "/入群对账 — 补录当前群成员（管理员）",
            "仅统计「邀请入群」，审批入群不计入邀请榜。",
        ]
    )
