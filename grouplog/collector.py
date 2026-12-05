"""把 OneBot v11 的原始事件归一化成插件内部事件。

只依赖标准库，方便脱离 AstrBot 单测。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

# 加群申请验证消息的常见格式：
#   问题：你的入群理由？
#   答案：写代码
# 不同协议端/客户端可能只给其中一行，也可能完全没有。
_QUESTION_RE = re.compile(r"^\s*问题\s*[:：]\s*(.*)$")
_ANSWER_RE = re.compile(r"^\s*(?:答案|回答)\s*[:：]\s*(.*)$")

_VALID_INCREASE_SUBTYPES = {"approve", "invite"}
_VALID_DECREASE_SUBTYPES = {"leave", "kick"}


@dataclass(slots=True)
class NormalizedEvent:
    """一条归一化后的成员事件。"""

    kind: str
    """join / leave / kick / apply"""
    user_id: str
    group_id: str
    ts: int
    sub_type: str | None = None
    operator_id: str | None = None
    source: str | None = None
    nickname: str | None = None
    comment: str = ""
    question: str = ""
    answer: str = ""
    flag: str = ""


def _as_id(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return "" if text == "0" else text


def _parse_ts(raw_ts, now: int | None) -> int:
    fallback = int(now if now is not None else time.time())
    if isinstance(raw_ts, bool):
        return fallback
    try:
        ts = int(raw_ts)
    except (TypeError, ValueError):
        return fallback
    return ts if ts > 0 else fallback


def parse_comment(comment: str) -> tuple[str, str]:
    """从申请附言里提取问题和答案，提取不到就返回空字符串。

    不假设固定前缀长度，也不假设一定有换行；宁可留空，也不截错内容。
    """

    question = ""
    answer = ""
    for line in (comment or "").splitlines():
        if not question and (match := _QUESTION_RE.match(line)):
            question = match.group(1).strip()
        elif not answer and (match := _ANSWER_RE.match(line)):
            answer = match.group(1).strip()
    return question, answer


def parse_aiocqhttp(raw, now: int | None = None) -> NormalizedEvent | None:
    """解析 aiocqhttp 的 request / notice 事件。

    非目标事件（群消息、撤回、禁言等）返回 None，由调用方忽略。
    """

    if not isinstance(raw, dict):
        return None

    post_type = raw.get("post_type")
    group_id = _as_id(raw.get("group_id"))
    user_id = _as_id(raw.get("user_id"))
    if not group_id or not user_id:
        return None

    ts = _parse_ts(raw.get("time"), now)

    if post_type == "request":
        if raw.get("request_type") != "group" or raw.get("sub_type") != "add":
            return None
        comment = str(raw.get("comment") or "")
        question, answer = parse_comment(comment)
        return NormalizedEvent(
            kind="apply",
            user_id=user_id,
            group_id=group_id,
            ts=ts,
            sub_type="add",
            source="apply",
            comment=comment,
            question=question,
            answer=answer,
            flag=str(raw.get("flag") or "").strip(),
        )

    if post_type != "notice":
        return None

    notice_type = raw.get("notice_type")
    operator_id = _as_id(raw.get("operator_id")) or None
    sub_type = str(raw.get("sub_type") or "").strip()

    if notice_type == "group_increase":
        if sub_type not in _VALID_INCREASE_SUBTYPES:
            return None
        # 邀请入群时 operator 是邀请人；审批入群时 operator 是审批管理员。
        return NormalizedEvent(
            kind="join",
            user_id=user_id,
            group_id=group_id,
            ts=ts,
            sub_type=sub_type,
            operator_id=operator_id,
            source=sub_type,
        )

    if notice_type == "group_decrease":
        if sub_type not in _VALID_DECREASE_SUBTYPES:
            return None
        return NormalizedEvent(
            kind=sub_type,
            user_id=user_id,
            group_id=group_id,
            ts=ts,
            sub_type=sub_type,
            operator_id=operator_id if sub_type == "kick" else None,
            source=sub_type,
        )

    return None
