# astrbot_plugin_grouplog 设计文档

> 版本：v0.1.0 设计稿
> 运行环境：AstrBot ≥ 4.9.2 + OneBot v11（aiocqhttp，NapCat / Lagrange）
> 本轮范围：**入群审计留痕 + 邀请统计 + 群内指令查询**

## 1. 背景与现状

现有 v0.0.6 已能解析 OneBot 的 `notice` / `request` 事件，但只在控制台 `logger.info`，存在四个问题：

1. 数据不落盘，AstrBot 重启即丢，无法回溯；
2. 没有查询入口，群管理只能翻容器日志；
3. `main.py` 的 `question,answer,verify_type = ""` 会解包空字符串抛 `ValueError`，被适配器 `try/except` 吞掉，**加群申请实际上一条都没记下来**；
4. 所有事件混在一个大 `if/elif` 里，新增字段和查询会越来越难改。

因此不另起插件，直接在 `astrbot_plugin_grouplog` 上做 v0.1.0：把「采集 → 落库 → 查询/统计」补完整。

## 2. 目标与非目标

### 目标

- 记录每一次入群（邀请 / 审批 / 对账补录）、退群、被踢、加群申请；
- 记录邀请人、审批管理员、昵称、时间，支持按群查询与统计；
- 提供邀请榜（仅统计 `sub_type=invite`，这是 OneBot 唯一能确认邀请人的场景）；
- 数据持久化到 `data/plugin_data/astrbot_plugin_grouplog/records.db`；
- 群内指令查询，默认仅群管理员可用，文本输出，适配手机端阅读。

### 非目标（本期不做）

- 入群欢迎语、自动审批、风控踢人；
- 图片/Html 报表、WebUI 插件面板、CSV 导出；
- Telegram / Discord / QQ 官方机器人等多平台；
- 定时自动对账（先用管理员手动 `/入群对账` 兜底）。

## 3. 事件语义

| OneBot 事件 | 归一化 `kind` | `source` | `operator_id` 含义 |
|---|---|---|---|
| `request.group.add` | `apply` | `apply` | 无（申请人自己） |
| `notice.group_increase`，`sub_type=invite` | `join` | `invite` | **邀请人** |
| `notice.group_increase`，`sub_type=approve` | `join` | `approve` | **审批管理员**（拿不到真实邀请人） |
| `notice.group_decrease`，`sub_type=leave` | `leave` | `leave` | 通常为 0 |
| `notice.group_decrease`，`sub_type=kick` | `kick` | `kick` | 踢人的管理员 |
| `/入群对账` 补录的成员 | `join` | `import` | 无 |

时间取事件自带的 `time` 字段（Unix 秒），缺失时取当前时间。唯一键 `(platform, group_id, user_id, kind, ts)` 防重连重放重复计数。

> 注意：QQ 协议在 `approve` 场景不提供邀请人，客户端本身也不显示。**邀请榜只统计 `source=invite`**，这是数据真实性边界，不靠推测补全。

## 4. 数据模型（SQLite）

```sql
CREATE TABLE IF NOT EXISTS events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  platform    TEXT NOT NULL,
  group_id    TEXT NOT NULL,
  user_id     TEXT NOT NULL,
  kind        TEXT NOT NULL,            -- join | leave | kick | apply
  sub_type    TEXT,                     -- invite / approve / leave / kick / add
  operator_id TEXT,                     -- 邀请人 / 审批人 / 踢人者
  nickname    TEXT,                     -- 采集时尽量补全
  source      TEXT,                     -- invite / approve / apply / import
  ts          INTEGER NOT NULL,         -- Unix 秒（UTC）
  raw_json    TEXT                      -- 仅申请事件保存原文
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_events
  ON events(platform, group_id, user_id, kind, ts);
CREATE INDEX IF NOT EXISTS ix_events_group_ts
  ON events(platform, group_id, ts DESC);
CREATE INDEX IF NOT EXISTS ix_events_group_user
  ON events(platform, group_id, user_id, ts DESC);
CREATE INDEX IF NOT EXISTS ix_events_invite
  ON events(platform, group_id, kind, source, ts);

CREATE TABLE IF NOT EXISTS members (
  platform     TEXT NOT NULL,
  group_id     TEXT NOT NULL,
  user_id      TEXT NOT NULL,
  nickname     TEXT,
  card         TEXT,
  joined_at    INTEGER,                 -- 最近一次入群
  left_at      INTEGER,                 -- 最近一次退群；NULL 表示在群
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
  status      TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | expired
  created_at  INTEGER NOT NULL,
  handled_at  INTEGER,
  handled_by  TEXT,
  raw_json    TEXT
);
CREATE INDEX IF NOT EXISTS ix_app_group_time
  ON applications(platform, group_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_app_pending
  ON applications(platform, group_id, user_id, status);
```

设计取舍：

- **事件表是唯一事实来源**，`members` 只是为查询加速的汇总（次数、最近状态），可由事件表重算；
- `members.left_at=NULL` 表示在群，仅用于展示「在群/已退群」，不作为人数统计依据（掉线期间的变化不可知）；
- 申请与「审批入群」不做强绑定：`approve` 到达时把同群同人最近 7 天内最新的 `pending` 申请标记为 `approved`（QQ 不推送拒绝事件，拒绝只能自然过期）。

## 5. 采集流程

```
notice/request ──► parse_aiocqhttp() ──► 归一化事件
                                           │
                         ┌─────────────────┼──────────────────┐
                         ▼                 ▼                  ▼
                  昵称补全(API)      写 events(去重)      写 members 汇总
                         │                 │                  │
                         └────────► 申请审批结果回填 ◄────────┘
```

1. 只在 `platform=aiocqhttp` 上处理，其他平台直接忽略；
2. `user_id` / `group_id` 非法（空、0）时丢弃；
3. 昵称优先取 `get_group_member_info` 的 `card -> nickname`，失败则用 `members` 里的旧值，再失败用 `QQ{user_id}`；结果缓存 10 分钟，避免刷接口；
4. `INSERT OR IGNORE` 返回是否真正写入，只有写入成功才更新 `members` 与申请状态，保证重放不重复计数；
5. 单条事件失败只记 `warning`，不影响下一条，也不让插件崩溃。

## 6. 查询与指令

默认仅管理员可用（配置可关）。分页默认 10 条/页，回复控制在 1500 字以内。

| 指令 | 别名 | 说明 |
|---|---|---|
| `/入群记录` | `/群记录` | 本群最近入群，可带页码 |
| `/入群记录 @某人` |  | 某人的入群/退群履历；也支持 `/入群记录 123456789`（≥5 位按 QQ 号解析） |
| `/入群统计 [7\|30\|全部]` | `/群统计` | 入群、退群、被踢、净增、日均 |
| `/邀请榜 [7\|30\|全部]` | `/拉新榜` | 邀请人排行（仅 invite） |
| `/入群申请 [页码]` | `/加群申请` | 本群加群申请与问答原文、处理状态 |
| `/入群对账` |  | 拉取群成员列表，补录缺失成员（source=import），刷新昵称 |
| `/入群记录 帮助` |  | 指令速查 |

输出示例：

```text
📋 入群记录（第 1/3 页，共 23 条）
1. 张三(123456) · 12-05 10:00
   方式：邀请 · 邀请人：李四(654321)
2. 王五(987654) · 12-04 21:30
   方式：审批 · 审批人：管理员(111111)
回复 /入群记录 2 翻页
```

```text
👤 张三(123456)
状态：在群 ｜ 入群 3 次 ｜ 退群 1 次 ｜ 被踢 0 次
最近入群：2026-12-05 10:00（邀请：李四(654321)）
—— 最近 5 条 ——
12-05 10:00  入群（邀请：李四）
11-20 09:00  退群
10-02 18:12  入群（审批：管理员）
```

```text
🏆 邀请榜（近 30 天）
1. 李四(654321) — 12 人
2. 张三(123456) — 7 人
仅统计「邀请入群」；管理员审批入群不计入。
```

参数解析规则：优先看消息链里的 `At`（忽略 @机器人 和 @全体）；否则取纯文本参数——纯数字且长度 ≥5 视为 QQ 号，1–3 位视为页码。

## 7. 权限

`admin_only=true` 时，满足任一即可用：

1. `event.is_admin()`（AstrBot 全局管理员，若平台已标记）；
2. 配置 `admin_ids` 中的 QQ；
3. `get_group_member_info` 返回 `role in ("owner", "admin")`（结果缓存 5 分钟）。

非管理员只回一句提示，不刷屏。事件采集本身不需要权限。

## 8. 配置（`_conf_schema.json`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `admin_only` | bool | true | 查询指令仅管理员可用 |
| `admin_ids` | list | [] | 额外放行的 QQ 号 |
| `page_size` | int | 10 | 每页条数（1–30） |
| `timezone` | string | Asia/Shanghai | 时间展示时区（`local` 表示服务器本地） |
| `capture.join` | bool | true | 记录入群 |
| `capture.leave` | bool | true | 记录主动退群 |
| `capture.kick` | bool | true | 记录被踢 |
| `capture.application` | bool | true | 记录加群申请 |
| `retention_days` | int | 0 | 事件保留天数，0=永久；启动时清理一次 |

旧配置键 `log` / `event_types` 废弃，升级后忽略。

## 9. 模块结构

```
astrbot_plugin_grouplog/
├── main.py                 # 插件入口：事件采集、指令注册、权限
├── grouplog/
│   ├── __init__.py
│   ├── collector.py        # OneBot 事件归一化、comment 解析
│   ├── store.py            # SQLite：DDL、写入、查询、统计
│   └── format.py           # 时间/时长/列表文本格式化
├── _conf_schema.json
├── metadata.yaml
├── README.md
├── DESIGN.md
└── tests/
    └── test_smoke.py       # 不依赖 AstrBot 的解析/存储冒烟测试
```

不使用第三方依赖，`sqlite3` 标准库 + `asyncio.to_thread`，避免插件安装时再装包。

## 10. 对账与补录

`/入群对账`（管理员，群内触发）：

1. 调 `get_group_member_list` 拿当前成员（含 `nickname` / `card` / `join_time`）；
2. 与 `members` 中 `left_at IS NULL` 的集合比对；
3. 缺失的人以 `source=import`、`ts=join_time` 补一条 `join` 事件；
4. 顺带刷新昵称；
5. **不推断退群**（无法知道真实退群时间，宁缺毋滥），只报告「补录 N 人，刷新 M 人」。

首次部署时建议对每个群执行一次，把历史成员纳入台账；之后仅作为掉线兜底。

## 11. 已知限制

- 机器人离线/掉线期间的入群、退群、申请收不到，只能靠对账补「在群的人」，补不了「来了又走」；
- `approve` 入群记不到邀请人，邀请榜会低估；
- 主动退群事件的 `operator_id` 通常是 0；
- 只落库入群、退群、被踢、申请四类事件，管理员变动/禁言/撤回等通知不记录；
- 昵称是采集时快照，成员改名不会回填历史记录；
- QQ 单条消息长度有限，大群翻页靠指令，不做长图；
- SQLite 单连接串行写入（已开 WAL），百人级群足够；万人级群需要改成批量写队列；

## 12. 里程碑与验收

### v0.1.0（本期）

- [x] 事件落库、去重、成员汇总、申请问答解析；
- [x] `/入群记录`、`/入群记录 @人`、`/入群统计`、`/邀请榜`、`/入群申请`、`/入群对账`；
- [x] 权限、分页、时区、保留期清理；
- [x] 旧版 `ValueError` 修复，README / CHANGELOG / metadata 更新；
- [x] 冒烟测试（`tests/test_smoke.py`）与 ruff 通过。

验收：

1. 新成员入群后 `/入群记录` 能看到昵称、时间、方式；
2. 同一事件重放不重复计数；
3. 邀请入群能进 `/邀请榜`，审批入群不进；
4. 非管理员执行查询被拒绝；
5. AstrBot 重启后数据仍在；
6. `python -m compileall` 通过，ruff 无未使用导入。

> 1/3/4/5 需要在接入 AstrBot 的实例上验收；2/6 已由本地冒烟测试覆盖。

### 后续

- v0.2：欢迎语、每日汇总推送、CSV 导出；
- v0.3：HTML 图片报表 / WebUI 面板；
- v0.4：自动审批、风控（秒退/广告号）。
