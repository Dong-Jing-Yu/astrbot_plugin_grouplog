"""入群记录：记录群成员入群/退群/加群申请，提供查询、统计与邀请榜。

仅支持 OneBot v11（aiocqhttp）。
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.star import StarTools
except ImportError:  # pragma: no cover - 兼容旧版 AstrBot
    StarTools = None  # type: ignore[assignment]

from .grouplog.collector import NormalizedEvent, parse_aiocqhttp
from .grouplog.format import (
    render_applications,
    render_help,
    render_invite,
    render_person,
    render_records,
    render_stats,
)
from .grouplog.store import Store

PLUGIN_NAME = "astrbot_plugin_grouplog"
PLATFORM = "aiocqhttp"
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 30


def _config_get(config, key, default):
    """AstrBotConfig 兼容读取，缺键或 None 时回退默认值。"""
    try:
        value = config.get(key, default)
    except Exception:
        return default
    return default if value is None else value


def _api_id(value):
    """OneBot API 更喜欢数字 ID，非数字时原样返回。"""
    text = str(value)
    return int(text) if text.isdigit() else value


@register(
    PLUGIN_NAME,
    "东经雨",
    "记录群成员入群、退群、加群申请，支持查询、统计与邀请榜",
    "0.1.1",
)
class GroupLogPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context, config)
        self.config = config

        self.admin_only = bool(_config_get(config, "admin_only", True))
        raw_admin_ids = _config_get(config, "admin_ids", [])
        if isinstance(raw_admin_ids, str):
            raw_admin_ids = [raw_admin_ids]
        elif not isinstance(raw_admin_ids, (list, tuple, set)):
            raw_admin_ids = []
        self.admin_ids = {
            str(item).strip() for item in raw_admin_ids if str(item).strip()
        }
        try:
            page_size = int(_config_get(config, "page_size", DEFAULT_PAGE_SIZE))
        except (TypeError, ValueError):
            page_size = DEFAULT_PAGE_SIZE
        self.page_size = max(1, min(MAX_PAGE_SIZE, page_size))

        try:
            retention_days = int(_config_get(config, "retention_days", 0))
        except (TypeError, ValueError):
            retention_days = 0
        self.retention_days = max(0, retention_days)

        self.tz = self._load_timezone(
            str(_config_get(config, "timezone", "Asia/Shanghai"))
        )

        capture = _config_get(config, "capture", {})
        if not isinstance(capture, dict):
            capture = {}
        self.capture_join = bool(capture.get("join", True))
        self.capture_leave = bool(capture.get("leave", True))
        self.capture_kick = bool(capture.get("kick", True))
        self.capture_application = bool(capture.get("application", True))

        self._store: Store | None = None
        self._data_dir: Path | None = None
        self._nickname_cache: dict[tuple[str, str], tuple[str, float]] = {}
        self._role_cache: dict[tuple[str, str], tuple[str, float]] = {}
        self._reconciling_groups: set[str] = set()

    # ------------------------------------------------------------ 生命周期

    @staticmethod
    def _load_timezone(name: str):
        cleaned = (name or "").strip()
        if cleaned.lower() in ("", "local", "system"):
            return None
        try:
            return ZoneInfo(cleaned)
        except Exception:
            logger.warning("时区 %s 无法识别，回退到服务器本地时区", cleaned)
            return None

    def _resolve_data_dir(self) -> Path:
        plugin_name = getattr(self, "name", None) or PLUGIN_NAME
        if StarTools is not None:
            try:
                return Path(StarTools.get_data_dir(plugin_name))
            except Exception:
                pass
        try:  # AstrBot >= 4.30
            from astrbot.api.util import get_astrbot_data_path
        except ImportError:  # AstrBot < 4.30
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path
        return Path(str(get_astrbot_data_path())) / "plugin_data" / plugin_name

    def _get_store(self) -> Store:
        if self._store is None:
            self._data_dir = self._resolve_data_dir()
            self._store = Store(self._data_dir / "records.db")
        return self._store

    async def initialize(self) -> None:
        try:
            store = self._get_store()
            removed, expired = await store.prune(self.retention_days)
            logger.info(
                "入群记录插件已就绪：数据目录 %s，清理 %s 条事件，过期申请 %s 条",
                self._data_dir,
                removed,
                expired,
            )
        except Exception:
            logger.exception("入群记录插件初始化失败，将在首次事件时重试")

    async def terminate(self) -> None:
        self._nickname_cache.clear()
        self._role_cache.clear()
        self._reconciling_groups.clear()
        if self._store is not None:
            try:
                await self._store.close()
            except Exception:
                logger.exception("关闭入群记录数据库失败")
            finally:
                self._store = None

    # ------------------------------------------------------------ 事件采集

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP, priority=5)
    async def on_onebot_event(self, event: AstrMessageEvent) -> None:
        """接收 notice / request 事件并落库；群消息会被安静忽略。"""
        raw = getattr(event.message_obj, "raw_message", None)
        normalized = parse_aiocqhttp(raw, now=int(time.time()))
        if normalized is None:
            return
        if not self._capture_enabled(normalized.kind):
            return

        try:
            nickname = None
            if normalized.kind != "apply":
                # 申请人还不在群里，查成员信息只会白等一次 API 超时。
                nickname = await self._resolve_nickname(
                    event, normalized.group_id, normalized.user_id
                )
            inserted = await self._get_store().record(
                PLATFORM, normalized, nickname, raw
            )
            if not inserted:
                return
            if (
                normalized.kind == "join"
                and normalized.source == "approve"
                and normalized.operator_id
            ):
                await self._get_store().approve_pending_application(
                    PLATFORM,
                    normalized.group_id,
                    normalized.user_id,
                    normalized.operator_id,
                    normalized.ts,
                )
            logger.debug(
                "记录事件 %s/%s 群 %s 用户 %s 来源 %s",
                normalized.kind,
                normalized.sub_type,
                normalized.group_id,
                normalized.user_id,
                normalized.source,
            )
        except Exception:
            logger.exception(
                "记录群事件失败：group=%s user=%s kind=%s",
                normalized.group_id,
                normalized.user_id,
                normalized.kind,
            )

    def _capture_enabled(self, kind: str) -> bool:
        if kind == "join":
            return self.capture_join
        if kind == "leave":
            return self.capture_leave
        if kind == "kick":
            return self.capture_kick
        if kind == "apply":
            return self.capture_application
        return False

    @staticmethod
    def _cache_get(
        cache: dict[tuple[str, str], tuple[str, float]],
        key: tuple[str, str],
    ) -> str | None:
        cached = cache.get(key)
        if not cached:
            return None
        if cached[1] > time.time():
            return cached[0]
        cache.pop(key, None)
        return None

    @staticmethod
    def _cache_set(
        cache: dict[tuple[str, str], tuple[str, float]],
        key: tuple[str, str],
        value: str,
        ttl: float,
    ) -> None:
        now = time.time()
        if len(cache) >= 2000:
            expired = [k for k, (_, exp) in cache.items() if exp <= now]
            for k in expired:
                cache.pop(k, None)
            if len(cache) >= 2000:
                cache.clear()
        cache[key] = (value, now + ttl)

    async def _resolve_nickname(
        self, event: AstrMessageEvent, group_id: str, user_id: str
    ) -> str | None:
        key = (group_id, user_id)
        cached = self._cache_get(self._nickname_cache, key)
        if cached is not None:
            return cached

        nickname = None
        info = await self._call_api(
            event,
            "get_group_member_info",
            group_id=group_id,
            user_id=user_id,
            no_cache=True,
        )
        if isinstance(info, dict):
            nickname = str(info.get("card") or info.get("nickname") or "").strip() or None
        if nickname is None:
            try:
                nickname = await self._get_store().known_nickname(
                    PLATFORM, group_id, user_id
                )
            except Exception:
                nickname = None
        if nickname:
            self._cache_set(self._nickname_cache, key, nickname, 600)
        return nickname

    async def _call_api(
        self, event: AstrMessageEvent, action: str, timeout: float = 8, **params
    ):
        """调用 OneBot API，失败只记 debug，不打断事件处理。"""
        bot = getattr(event, "bot", None)
        if bot is None:
            return None
        for field in ("group_id", "user_id"):
            if field in params:
                params[field] = _api_id(params[field])
        self_id = self._self_id(event)
        if self_id:
            params["self_id"] = _api_id(self_id)
        try:
            return await asyncio.wait_for(
                bot.call_action(action, **params), timeout=timeout
            )
        except Exception as exc:
            logger.debug("OneBot API %s 调用失败：%s", action, exc)
            return None

    # ------------------------------------------------------------ 权限

    async def _is_allowed(self, event: AstrMessageEvent) -> bool:
        if not self.admin_only:
            return True
        sender_id = str(event.get_sender_id() or "").strip()
        if sender_id and sender_id in self.admin_ids:
            return True
        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        group_id = str(event.get_group_id() or "").strip()
        if not group_id or not sender_id:
            return False
        return await self._group_role(event, group_id, sender_id) in ("owner", "admin")

    async def _group_role(
        self, event: AstrMessageEvent, group_id: str, user_id: str
    ) -> str:
        key = (group_id, user_id)
        cached = self._cache_get(self._role_cache, key)
        if cached is not None:
            return cached
        info = await self._call_api(
            event,
            "get_group_member_info",
            group_id=group_id,
            user_id=user_id,
            no_cache=False,
        )
        role = str(info.get("role") or "") if isinstance(info, dict) else ""
        if role:
            self._cache_set(self._role_cache, key, role, 300)
        return role

    async def _require_group_admin(
        self, event: AstrMessageEvent
    ) -> tuple[str | None, str | None]:
        if not await self._is_allowed(event):
            return None, self._denied_text()
        group_id = str(event.get_group_id() or "").strip()
        if not group_id:
            return None, "这个指令只能在群聊里使用。"
        return group_id, None

    @staticmethod
    def _denied_text() -> str:
        return "仅群管理员可以使用入群记录指令。"

    # ------------------------------------------------------------ 指令

    @filter.command("入群记录", alias={"群记录"})
    async def cmd_records(self, event: AstrMessageEvent):
        """查询本群最近入群，或某个成员的入群/退群履历。"""
        group_id, err = await self._require_group_admin(event)
        if not group_id:
            yield event.plain_result(err or "")
            return

        user_id, page = self._parse_record_args(event)
        if page == 0:
            yield event.plain_result(render_help())
            return

        try:
            store = self._get_store()
            if user_id:
                text = await self._render_person(store, group_id, user_id)
            else:
                text = await self._render_record_page(store, group_id, page)
        except Exception:
            logger.exception("查询入群记录失败：group=%s", group_id)
            text = "查询失败，已记录日志。"
        yield event.plain_result(text)

    async def _render_person(self, store: Store, group_id: str, user_id: str) -> str:
        state = await store.member(PLATFORM, group_id, user_id)
        events = await store.user_events(PLATFORM, group_id, user_id)
        ids = {user_id}
        if state and state.get("inviter_id"):
            ids.add(str(state["inviter_id"]))
        for item in events:
            if item.get("operator_id"):
                ids.add(str(item["operator_id"]))
        nicknames = await store.nicknames_for(PLATFORM, group_id, list(ids))
        if state and (state.get("nickname") or state.get("card")):
            nicknames.setdefault(
                user_id, str(state.get("card") or state.get("nickname"))
            )
        return render_person(
            user_id,
            state,
            events,
            tz=self.tz,
            nicknames=nicknames,
            now_ts=int(time.time()),
        )

    async def _render_record_page(
        self, store: Store, group_id: str, page: int
    ) -> str:
        total = await store.count_joins(PLATFORM, group_id)
        pages = max(1, (total + self.page_size - 1) // self.page_size)
        page = min(max(1, page), pages)
        offset = (page - 1) * self.page_size
        rows = await store.recent_joins(
            PLATFORM, group_id, self.page_size, offset
        )
        ids = {str(row["user_id"]) for row in rows if row.get("user_id")}
        ids.update(
            str(row["operator_id"]) for row in rows if row.get("operator_id")
        )
        nicknames = await store.nicknames_for(PLATFORM, group_id, list(ids))
        return render_records(
            rows,
            page=page,
            pages=pages,
            total=total,
            offset=offset,
            tz=self.tz,
            nicknames=nicknames,
        )

    @filter.command("入群统计", alias={"群统计"})
    async def cmd_stats(self, event: AstrMessageEvent):
        """统计入群、退群、净增。"""
        group_id, err = await self._require_group_admin(event)
        if not group_id:
            yield event.plain_result(err or "")
            return

        days = self._parse_days(event, ("入群统计", "群统计"))
        since_ts = int(time.time()) - days * 86400 if days > 0 else 0
        try:
            store = self._get_store()
            counts = await store.member_stats(PLATFORM, group_id, since_ts)
            span_days = 0
            if days == 0:
                first_ts = await store.first_event_ts(PLATFORM, group_id)
                if first_ts:
                    span_days = max(1, (int(time.time()) - first_ts) // 86400)
            text = render_stats(counts, days=days, span_days=span_days)
        except Exception:
            logger.exception("统计入群数据失败：group=%s", group_id)
            text = "统计失败，已记录日志。"
        yield event.plain_result(text)

    @filter.command("邀请榜", alias={"拉新榜"})
    async def cmd_invite_rank(self, event: AstrMessageEvent):
        """按邀请人统计拉新人数（仅 invite 入群）。"""
        group_id, err = await self._require_group_admin(event)
        if not group_id:
            yield event.plain_result(err or "")
            return

        days = self._parse_days(event, ("邀请榜", "拉新榜"))
        since_ts = int(time.time()) - days * 86400 if days > 0 else 0
        try:
            store = self._get_store()
            rows = await store.invite_rank(PLATFORM, group_id, since_ts)
            ids = [str(row["operator_id"]) for row in rows if row.get("operator_id")]
            nicknames = await store.nicknames_for(PLATFORM, group_id, ids)
            text = render_invite(rows, days=days, nicknames=nicknames)
        except Exception:
            logger.exception("统计邀请榜失败：group=%s", group_id)
            text = "统计失败，已记录日志。"
        yield event.plain_result(text)

    @filter.command("入群申请", alias={"加群申请"})
    async def cmd_applications(self, event: AstrMessageEvent):
        """查看加群申请与验证问答。"""
        group_id, err = await self._require_group_admin(event)
        if not group_id:
            yield event.plain_result(err or "")
            return

        args = self._command_args(event, ("入群申请", "加群申请"))
        page = 1
        if args and args[0].isdigit() and len(args[0]) <= 3:
            page = max(1, int(args[0]))

        try:
            store = self._get_store()
            counts = await store.application_counts(PLATFORM, group_id)
            total = sum(counts.values())
            pending = int(counts.get("pending", 0))
            pages = max(1, (total + self.page_size - 1) // self.page_size)
            page = min(page, pages)
            offset = (page - 1) * self.page_size
            rows = await store.recent_applications(
                PLATFORM, group_id, self.page_size, offset
            )
            ids = [str(row["user_id"]) for row in rows if row.get("user_id")]
            nicknames = await store.nicknames_for(PLATFORM, group_id, ids)
            text = render_applications(
                rows,
                page=page,
                pages=pages,
                total=total,
                pending=pending,
                offset=offset,
                tz=self.tz,
                nicknames=nicknames,
            )
        except Exception:
            logger.exception("查询加群申请失败：group=%s", group_id)
            text = "查询失败，已记录日志。"
        yield event.plain_result(text)

    @filter.command("入群对账")
    async def cmd_reconcile(self, event: AstrMessageEvent):
        """拉取当前群成员，补录缺失成员并刷新昵称。"""
        group_id, err = await self._require_group_admin(event)
        if not group_id:
            yield event.plain_result(err or "")
            return
        if group_id in self._reconciling_groups:
            yield event.plain_result("本群正在对账中，请稍候。")
            return

        self._reconciling_groups.add(group_id)
        try:
            members = await self._call_api(
                event, "get_group_member_list", timeout=60, group_id=group_id
            )
            if not isinstance(members, list):
                yield event.plain_result("获取群成员列表失败，请确认机器人有权限后重试。")
                return

            now = int(time.time())
            imported = 0
            store = self._get_store()
            active = await store.active_user_ids(PLATFORM, group_id)
            active_updates: list[tuple[str, str | None, str | None]] = []
            import_updates: list[tuple[str, str | None, str | None]] = []
            for member in members:
                if not isinstance(member, dict):
                    continue
                user_id = str(member.get("user_id") or "").strip()
                if not user_id or user_id == "0":
                    continue
                nickname = str(member.get("nickname") or "").strip() or None
                card = str(member.get("card") or "").strip() or None
                if user_id not in active:
                    try:
                        joined_at = int(member.get("join_time"))
                    except (TypeError, ValueError):
                        joined_at = now
                    if joined_at <= 0:
                        joined_at = now
                    normalized = NormalizedEvent(
                        kind="join",
                        user_id=user_id,
                        group_id=group_id,
                        ts=joined_at,
                        sub_type="import",
                        source="import",
                    )
                    if await store.record(
                        PLATFORM, normalized, card or nickname, None
                    ):
                        imported += 1
                    if nickname or card:
                        import_updates.append((user_id, nickname, card))
                else:
                    active_updates.append((user_id, nickname, card))
            if import_updates:
                await store.refresh_member_nicknames(
                    PLATFORM, group_id, import_updates
                )
            refreshed = await store.refresh_member_nicknames(
                PLATFORM, group_id, active_updates
            )
            text = (
                f"✅ 对账完成：补录 {imported} 人，更新昵称 {refreshed} 人。\n"
                "补录只包含当前在群成员；机器人离线期间已退群的人无法补齐。"
            )
        except Exception:
            logger.exception("对账失败：group=%s", group_id)
            text = "对账失败，已记录日志。"
        finally:
            self._reconciling_groups.discard(group_id)
        yield event.plain_result(text)

    @filter.command("入群帮助", alias={"群记录帮助"})
    async def cmd_help(self, event: AstrMessageEvent):
        """查看指令说明。"""
        yield event.plain_result(render_help())

    # ------------------------------------------------------------ 参数解析

    def _command_args(
        self, event: AstrMessageEvent, names: tuple[str, ...]
    ) -> list[str]:
        text = re.sub(r"\s+", " ", (event.get_message_str() or "").strip())
        if not text:
            return []
        pattern = "|".join(
            re.escape(name) for name in sorted(names, key=len, reverse=True)
        )
        match = re.search(rf"(?:^|[\s/!！.。]+)(?:{pattern})(?:\s*(.*))?$", text)
        if not match:
            # 某些版本/配置下 message_str 可能已经剥掉了指令名，此时把剩余文本当参数。
            return text.split() if text else []
        rest = (match.group(1) or "").strip()
        return rest.split() if rest else []

    def _at_user(self, event: AstrMessageEvent) -> str | None:
        self_id = self._self_id(event)
        getter = getattr(event, "get_messages", None)
        messages = getter() if callable(getter) else []
        if not messages:
            messages = getattr(event.message_obj, "message", []) or []
        for component in messages:
            if not isinstance(component, At):
                continue
            qq = str(getattr(component, "qq", "") or "")
            if not qq or qq in ("all", self_id):
                continue
            return qq
        return None

    @staticmethod
    def _self_id(event: AstrMessageEvent) -> str:
        getter = getattr(event, "get_self_id", None)
        if callable(getter):
            return str(getter() or "")
        return str(getattr(event.message_obj, "self_id", "") or "")

    def _parse_record_args(self, event: AstrMessageEvent) -> tuple[str | None, int]:
        """返回 (QQ 号, 页码)；页码为 0 表示请求帮助。"""
        at_user = self._at_user(event)
        if at_user:
            return at_user, 1
        args = self._command_args(event, ("入群记录", "群记录"))
        if not args:
            return None, 1
        token = args[0]
        if token in ("帮助", "help", "?", "？"):
            return None, 0
        if token.isdigit():
            if len(token) >= 5:
                return token, 1
            return None, max(1, int(token))
        return None, 1

    def _parse_days(
        self, event: AstrMessageEvent, names: tuple[str, ...]
    ) -> int:
        args = self._command_args(event, names)
        if not args:
            return 30
        token = args[0].lower()
        if token in ("全部", "所有", "all", "0"):
            return 0
        if token.endswith("d") and token[:-1].isdigit():
            days = int(token[:-1])
        elif token.isdigit():
            days = int(token)
        else:
            return 30
        return max(1, min(3650, days))
