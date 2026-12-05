"""SQLite 存储层。

设计原则：
- 事件表是唯一事实来源，members 只是查询加速用的汇总；
- 单连接 + 线程锁，所有调用都通过 asyncio.to_thread 放到线程池，避免阻塞事件循环；
- 去重键 (platform, group_id, user_id, kind, ts)，重连重放不会重复计数。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path

from .collector import NormalizedEvent

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  platform    TEXT NOT NULL,
  group_id    TEXT NOT NULL,
  user_id     TEXT NOT NULL,
  kind        TEXT NOT NULL,
  sub_type    TEXT,
  operator_id TEXT,
  nickname    TEXT,
  source      TEXT,
  ts          INTEGER NOT NULL,
  raw_json    TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_events
  ON events(platform, group_id, user_id, kind, ts);
CREATE INDEX IF NOT EXISTS ix_events_group_ts
  ON events(platform, group_id, ts DESC);
CREATE INDEX IF NOT EXISTS ix_events_group_user
  ON events(platform, group_id, user_id, ts DESC);
CREATE INDEX IF NOT EXISTS ix_events_invite
  ON events(platform, group_id, kind, source, ts);
CREATE INDEX IF NOT EXISTS ix_events_group_kind_ts
  ON events(platform, group_id, kind, ts DESC, id DESC);

CREATE TABLE IF NOT EXISTS members (
  platform     TEXT NOT NULL,
  group_id     TEXT NOT NULL,
  user_id      TEXT NOT NULL,
  nickname     TEXT,
  card         TEXT,
  joined_at    INTEGER,
  left_at      INTEGER,
  join_count   INTEGER NOT NULL DEFAULT 0,
  leave_count  INTEGER NOT NULL DEFAULT 0,
  kicked_count INTEGER NOT NULL DEFAULT 0,
  inviter_id   TEXT,
  source       TEXT,
  updated_at   INTEGER,
  PRIMARY KEY (platform, group_id, user_id)
);

CREATE TABLE IF NOT EXISTS applications (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  platform    TEXT NOT NULL,
  group_id    TEXT NOT NULL,
  user_id     TEXT NOT NULL,
  nickname    TEXT,
  comment     TEXT,
  question    TEXT,
  answer      TEXT,
  flag        TEXT,
  status      TEXT NOT NULL DEFAULT 'pending',
  created_at  INTEGER NOT NULL,
  handled_at  INTEGER,
  handled_by  TEXT,
  raw_json    TEXT
);
CREATE INDEX IF NOT EXISTS ix_app_group_time
  ON applications(platform, group_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_app_pending
  ON applications(platform, group_id, user_id, status);
"""


class Store:
    def __init__(self, db_path: str | Path) -> None:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # ------------------------------------------------------------------ 写入

    async def record(
        self,
        platform: str,
        event: NormalizedEvent,
        nickname: str | None = None,
        raw=None,
    ) -> bool:
        """写入一条事件；返回是否真正新增（重放返回 False）。"""
        return await asyncio.to_thread(
            self._record_sync, platform, event, nickname, raw
        )

    def _record_sync(
        self,
        platform: str,
        event: NormalizedEvent,
        nickname: str | None,
        raw,
    ) -> bool:
        raw_json = None
        if event.kind == "apply" and raw is not None:
            try:
                raw_json = json.dumps(raw, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                raw_json = None

        now = int(time.time())
        with self._lock:
            try:
                if event.kind == "apply":
                    duplicate = self._application_exists(
                        platform, event.group_id, event.user_id, event.flag
                    )
                    if duplicate:
                        self._conn.commit()
                        return False

                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO events
                      (platform, group_id, user_id, kind, sub_type, operator_id,
                       nickname, source, ts, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        platform,
                        event.group_id,
                        event.user_id,
                        event.kind,
                        event.sub_type,
                        event.operator_id,
                        nickname,
                        event.source,
                        event.ts,
                        raw_json,
                    ),
                )
                if cursor.rowcount <= 0:
                    self._conn.commit()
                    return False

                if event.kind == "join":
                    self._upsert_join(platform, event, nickname, now)
                elif event.kind in ("leave", "kick"):
                    self._upsert_leave(platform, event, nickname, now)
                elif event.kind == "apply":
                    self._insert_application(platform, event, nickname, raw_json)

                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def _application_exists(
        self, platform: str, group_id: str, user_id: str, flag: str
    ) -> bool:
        if flag:
            row = self._conn.execute(
                """
                SELECT 1 FROM applications
                WHERE platform=? AND group_id=? AND user_id=? AND flag=?
                LIMIT 1
                """,
                (platform, group_id, user_id, flag),
            ).fetchone()
        else:
            # 没 flag 时无法可靠去重，交给 events 的 (kind, ts) 唯一键。
            row = None
        return row is not None

    def _upsert_join(
        self,
        platform: str,
        event: NormalizedEvent,
        nickname: str | None,
        now: int,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO members
              (platform, group_id, user_id, nickname, card, joined_at, left_at,
               join_count, leave_count, kicked_count, inviter_id, source, updated_at)
            VALUES (?, ?, ?, ?, NULL, ?, NULL, 1, 0, 0, ?, ?, ?)
            ON CONFLICT(platform, group_id, user_id) DO UPDATE SET
              nickname    = COALESCE(excluded.nickname, members.nickname),
              joined_at   = CASE
                              WHEN excluded.joined_at >= COALESCE(members.joined_at, 0)
                              THEN excluded.joined_at ELSE members.joined_at
                            END,
              left_at     = CASE
                              WHEN excluded.joined_at >= COALESCE(members.left_at, 0)
                              THEN NULL ELSE members.left_at
                            END,
              join_count  = members.join_count + 1,
              inviter_id  = CASE
                              WHEN excluded.joined_at >= COALESCE(members.joined_at, 0)
                              THEN excluded.inviter_id ELSE members.inviter_id
                            END,
              source      = CASE
                              WHEN excluded.joined_at >= COALESCE(members.joined_at, 0)
                              THEN excluded.source ELSE members.source
                            END,
              updated_at  = excluded.updated_at
            """,
            (
                platform,
                event.group_id,
                event.user_id,
                nickname,
                event.ts,
                event.operator_id,
                event.source,
                now,
            ),
        )

    def _upsert_leave(
        self,
        platform: str,
        event: NormalizedEvent,
        nickname: str | None,
        now: int,
    ) -> None:
        kicked = 1 if event.kind == "kick" else 0
        left = 1 if event.kind == "leave" else 0
        self._conn.execute(
            """
            INSERT INTO members
              (platform, group_id, user_id, nickname, card, joined_at, left_at,
               join_count, leave_count, kicked_count, inviter_id, source, updated_at)
            VALUES (?, ?, ?, ?, NULL, NULL, ?, 0, ?, ?, NULL, ?, ?)
            ON CONFLICT(platform, group_id, user_id) DO UPDATE SET
              nickname     = COALESCE(excluded.nickname, members.nickname),
              left_at      = CASE
                               WHEN excluded.left_at >= COALESCE(members.joined_at, 0)
                                AND excluded.left_at >= COALESCE(members.left_at, 0)
                               THEN excluded.left_at ELSE members.left_at
                             END,
              leave_count  = members.leave_count + excluded.leave_count,
              kicked_count = members.kicked_count + excluded.kicked_count,
              updated_at   = excluded.updated_at
            """,
            (
                platform,
                event.group_id,
                event.user_id,
                nickname,
                event.ts,
                left,
                kicked,
                event.source,
                now,
            ),
        )

    def _insert_application(
        self,
        platform: str,
        event: NormalizedEvent,
        nickname: str | None,
        raw_json: str | None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO applications
              (platform, group_id, user_id, nickname, comment, question, answer,
               flag, status, created_at, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                platform,
                event.group_id,
                event.user_id,
                nickname,
                event.comment,
                event.question,
                event.answer,
                event.flag,
                event.ts,
                raw_json,
            ),
        )

    async def approve_pending_application(
        self,
        platform: str,
        group_id: str,
        user_id: str,
        handled_by: str | None,
        ts: int,
    ) -> bool:
        """审批入群到达时，把最近 7 天内最新的 pending 申请标记为已通过。"""
        return await asyncio.to_thread(
            self._approve_pending_sync, platform, group_id, user_id, handled_by, ts
        )

    def _approve_pending_sync(
        self,
        platform: str,
        group_id: str,
        user_id: str,
        handled_by: str | None,
        ts: int,
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE applications
                SET status='approved', handled_at=?, handled_by=?
                WHERE id = (
                  SELECT id FROM applications
                  WHERE platform=? AND group_id=? AND user_id=?
                    AND status='pending' AND created_at >= ?
                  ORDER BY created_at DESC, id DESC LIMIT 1
                )
                """,
                (ts, handled_by, platform, group_id, user_id, ts - 604800),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    async def refresh_member_nicknames(
        self, platform: str, group_id: str, members: list[tuple[str, str | None, str | None]]
    ) -> int:
        """批量刷新昵称，一次事务提交；返回更新的行数。"""
        return await asyncio.to_thread(
            self._refresh_nicknames_sync, platform, group_id, members
        )

    def _refresh_nicknames_sync(
        self,
        platform: str,
        group_id: str,
        members: list[tuple[str, str | None, str | None]],
    ) -> int:
        if not members:
            return 0
        now = int(time.time())
        with self._lock:
            try:
                if len(members) == 1:
                    target_uid = str(members[0][0])
                    existing_rows = self._conn.execute(
                        """
                        SELECT user_id, nickname, card FROM members
                        WHERE platform=? AND group_id=? AND user_id=?
                        """,
                        (platform, group_id, target_uid),
                    ).fetchall()
                else:
                    existing_rows = self._conn.execute(
                        """
                        SELECT user_id, nickname, card FROM members
                        WHERE platform=? AND group_id=?
                        """,
                        (platform, group_id),
                    ).fetchall()

                existing = {
                    str(row["user_id"]): (row["nickname"], row["card"])
                    for row in existing_rows
                }
                updates: list[tuple[str, str, str, str | None, str | None, int]] = []
                for user_id, nickname, card in members:
                    uid = str(user_id or "").strip()
                    norm_nick = (nickname or "").strip() or None
                    norm_card = (card or "").strip() or None
                    if not uid or (not norm_nick and not norm_card):
                        continue
                    prev = existing.get(uid)
                    if prev is not None:
                        prev_nick, prev_card = prev
                        new_nick = norm_nick if norm_nick is not None else prev_nick
                        new_card = norm_card if norm_card is not None else prev_card
                        if new_nick == prev_nick and new_card == prev_card:
                            continue
                    else:
                        new_nick, new_card = norm_nick, norm_card
                    existing[uid] = (new_nick, new_card)
                    updates.append((platform, group_id, uid, norm_nick, norm_card, now))

                if updates:
                    self._conn.executemany(
                        """
                        INSERT INTO members
                          (platform, group_id, user_id, nickname, card, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(platform, group_id, user_id) DO UPDATE SET
                          nickname = COALESCE(excluded.nickname, members.nickname),
                          card     = COALESCE(excluded.card, members.card),
                          updated_at = excluded.updated_at
                        """,
                        updates,
                    )
                self._conn.commit()
                return len(updates)
            except Exception:
                self._conn.rollback()
                raise

    async def refresh_member_nickname(
        self,
        platform: str,
        group_id: str,
        user_id: str,
        nickname: str | None,
        card: str | None,
    ) -> bool:
        """更新成员昵称；返回是否有变化。"""
        return (
            await self.refresh_member_nicknames(
                platform, group_id, [(user_id, nickname, card)]
            )
            > 0
        )

    # ------------------------------------------------------------------ 查询

    async def count_joins(self, platform: str, group_id: str) -> int:
        return await asyncio.to_thread(self._count_joins_sync, platform, group_id)

    def _count_joins_sync(self, platform: str, group_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS c FROM events
                WHERE platform=? AND group_id=? AND kind='join'
                """,
                (platform, group_id),
            ).fetchone()
        return int(row["c"]) if row else 0

    async def recent_joins(
        self, platform: str, group_id: str, limit: int, offset: int
    ) -> list[dict]:
        return await asyncio.to_thread(
            self._recent_joins_sync, platform, group_id, limit, offset
        )

    def _recent_joins_sync(
        self, platform: str, group_id: str, limit: int, offset: int
    ) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT e.user_id, e.nickname, e.source, e.operator_id, e.ts,
                       m.card AS member_card, m.nickname AS member_nickname
                FROM events e
                LEFT JOIN members m
                  ON m.platform=e.platform AND m.group_id=e.group_id
                 AND m.user_id=e.user_id
                WHERE e.platform=? AND e.group_id=? AND e.kind='join'
                ORDER BY e.ts DESC, e.id DESC
                LIMIT ? OFFSET ?
                """,
                (platform, group_id, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    async def member(self, platform: str, group_id: str, user_id: str) -> dict | None:
        return await asyncio.to_thread(
            self._member_sync, platform, group_id, user_id
        )

    def _member_sync(self, platform: str, group_id: str, user_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM members
                WHERE platform=? AND group_id=? AND user_id=?
                """,
                (platform, group_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    async def user_events(
        self, platform: str, group_id: str, user_id: str, limit: int = 8
    ) -> list[dict]:
        return await asyncio.to_thread(
            self._user_events_sync, platform, group_id, user_id, limit
        )

    def _user_events_sync(
        self, platform: str, group_id: str, user_id: str, limit: int
    ) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT kind, sub_type, operator_id, ts FROM events
                WHERE platform=? AND group_id=? AND user_id=?
                  AND kind IN ('join', 'leave', 'kick')
                ORDER BY ts DESC, id DESC LIMIT ?
                """,
                (platform, group_id, user_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    async def member_stats(
        self, platform: str, group_id: str, since_ts: int
    ) -> dict[str, int]:
        """按事件类型统计；since_ts=0 表示全部时间。"""
        return await asyncio.to_thread(
            self._member_stats_sync, platform, group_id, since_ts
        )

    def _member_stats_sync(
        self, platform: str, group_id: str, since_ts: int
    ) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT kind, COUNT(*) AS c FROM events
                WHERE platform=? AND group_id=? AND ts >= ?
                  AND kind IN ('join', 'leave', 'kick')
                GROUP BY kind
                """,
                (platform, group_id, max(0, since_ts)),
            ).fetchall()
        return {str(row["kind"]): int(row["c"]) for row in rows}

    async def first_event_ts(self, platform: str, group_id: str) -> int | None:
        return await asyncio.to_thread(
            self._first_event_ts_sync, platform, group_id
        )

    def _first_event_ts_sync(self, platform: str, group_id: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MIN(ts) AS ts FROM events
                WHERE platform=? AND group_id=?
                """,
                (platform, group_id),
            ).fetchone()
        if row is None or row["ts"] is None:
            return None
        return int(row["ts"])

    async def invite_rank(
        self, platform: str, group_id: str, since_ts: int, limit: int = 10
    ) -> list[dict]:
        return await asyncio.to_thread(
            self._invite_rank_sync, platform, group_id, since_ts, limit
        )

    def _invite_rank_sync(
        self, platform: str, group_id: str, since_ts: int, limit: int
    ) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT operator_id, COUNT(*) AS c FROM events
                WHERE platform=? AND group_id=? AND kind='join'
                  AND source='invite' AND ts >= ?
                  AND operator_id IS NOT NULL AND operator_id != '' AND operator_id != '0'
                GROUP BY operator_id
                ORDER BY c DESC, operator_id ASC
                LIMIT ?
                """,
                (platform, group_id, max(0, since_ts), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    async def nicknames_for(
        self, platform: str, group_id: str, user_ids: list[str]
    ) -> dict[str, str]:
        if not user_ids:
            return {}
        return await asyncio.to_thread(
            self._nicknames_for_sync, platform, group_id, user_ids
        )

    def _nicknames_for_sync(
        self, platform: str, group_id: str, user_ids: list[str]
    ) -> dict[str, str]:
        unique = list({str(uid) for uid in user_ids if uid and str(uid) != "0"})
        if not unique:
            return {}
        result: dict[str, str] = {}
        chunk_size = 500
        with self._lock:
            for idx in range(0, len(unique), chunk_size):
                chunk = unique[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT user_id, nickname, card FROM members
                    WHERE platform=? AND group_id=? AND user_id IN ({placeholders})
                    """,
                    (platform, group_id, *chunk),
                ).fetchall()
                for row in rows:
                    name = str(row["card"] or row["nickname"] or "").strip()
                    if name:
                        result[str(row["user_id"])] = name
        return result

    async def known_nickname(
        self, platform: str, group_id: str, user_id: str
    ) -> str | None:
        state = await self.member(platform, group_id, user_id)
        if not state:
            return None
        name = str(state.get("card") or state.get("nickname") or "").strip()
        return name or None

    async def active_user_ids(self, platform: str, group_id: str) -> set[str]:
        return await asyncio.to_thread(
            self._active_user_ids_sync, platform, group_id
        )

    def _active_user_ids_sync(self, platform: str, group_id: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT user_id FROM members
                WHERE platform=? AND group_id=? AND left_at IS NULL
                """,
                (platform, group_id),
            ).fetchall()
        return {str(row["user_id"]) for row in rows}

    async def recent_applications(
        self, platform: str, group_id: str, limit: int, offset: int
    ) -> list[dict]:
        return await asyncio.to_thread(
            self._recent_applications_sync, platform, group_id, limit, offset
        )

    def _recent_applications_sync(
        self, platform: str, group_id: str, limit: int, offset: int
    ) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM applications
                WHERE platform=? AND group_id=?
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (platform, group_id, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    async def application_counts(self, platform: str, group_id: str) -> dict[str, int]:
        return await asyncio.to_thread(
            self._application_counts_sync, platform, group_id
        )

    def _application_counts_sync(
        self, platform: str, group_id: str
    ) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT status, COUNT(*) AS c FROM applications
                WHERE platform=? AND group_id=?
                GROUP BY status
                """,
                (platform, group_id),
            ).fetchall()
        return {str(row["status"]): int(row["c"]) for row in rows}

    # ------------------------------------------------------------------ 维护

    async def prune(self, retention_days: int, pending_days: int = 30) -> tuple[int, int]:
        """清理过期事件和超过 pending_days 未处理的申请。"""
        return await asyncio.to_thread(
            self._prune_sync, retention_days, pending_days
        )

    def _prune_sync(
        self, retention_days: int, pending_days: int
    ) -> tuple[int, int]:
        now = int(time.time())
        event_removed = 0
        with self._lock:
            try:
                if retention_days > 0:
                    event_cutoff = now - retention_days * 86400
                    cursor = self._conn.execute(
                        "DELETE FROM events WHERE ts < ?", (event_cutoff,)
                    )
                    event_removed = int(cursor.rowcount or 0)
                app_cutoff = now - max(1, pending_days) * 86400
                app_cursor = self._conn.execute(
                    """
                    UPDATE applications SET status='expired'
                    WHERE status='pending' AND created_at < ?
                    """,
                    (app_cutoff,),
                )
                self._conn.commit()
                return event_removed, max(0, int(app_cursor.rowcount or 0))
            except Exception:
                self._conn.rollback()
                raise

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        with self._lock:
            self._conn.close()
