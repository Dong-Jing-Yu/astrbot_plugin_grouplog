<div align="center">

# astrbot_plugin_grouplog

一个给群管理用的「入群台账」：记录谁、什么时候、以什么方式进群退群，支持群内查询、统计和邀请榜。

</div>

> 仅支持 OneBot v11（aiocqhttp / NapCat / Lagrange），AstrBot ≥ 4.9.2。

## 功能

- 记录入群（邀请 / 管理员审批）、主动退群、被踢、加群申请及验证问答；
- 记录邀请人、审批管理员、昵称与时间，AstrBot 重启不丢；
- 群内指令查询最近入群、成员履历、入群统计、邀请人排行；
- `/入群对账` 补录机器人离线期间已经在群里的成员；
- 可选保留期清理、时区设置、采集开关。

## 指令

默认仅群主/群管理员可用（可在配置里关闭限制或加白名单）。

| 指令 | 说明 |
|---|---|
| `/入群记录 [页码]` | 本群最近入群，默认 10 条/页 |
| `/入群记录 @某人` | 某人的入群/退群履历；也支持 `/入群记录 123456789` |
| `/入群统计 [7\|30\|全部]` | 入群、退群、被踢、净增、日均 |
| `/邀请榜 [7\|30\|全部]` | 邀请人排行 |
| `/入群申请 [页码]` | 加群申请与验证问答、处理状态 |
| `/入群对账` | 拉取当前群成员，补录缺失成员并刷新昵称 |
| `/入群帮助` | 指令速查 |

别名：`/群记录`、`/群统计`、`/拉新榜`、`/加群申请`、`/群记录帮助`。

## 安装

在 AstrBot WebUI 的「插件」页搜索 `astrbot_plugin_grouplog` 安装；或把本仓库放到 `data/plugins/astrbot_plugin_grouplog/` 后重载插件。

首次使用建议管理员在群里执行一次 `/入群对账`，把当前成员纳入台账。

## 配置

| 键 | 默认 | 说明 |
|---|---|---|
| `admin_only` | `true` | 查询指令仅管理员可用 |
| `admin_ids` | `[]` | 额外放行的 QQ 号 |
| `page_size` | `10` | 每页条数（5–30） |
| `timezone` | `Asia/Shanghai` | 时间展示时区，`local` 跟随服务器 |
| `capture.join` | `true` | 记录入群 |
| `capture.leave` | `true` | 记录主动退群 |
| `capture.kick` | `true` | 记录被踢 |
| `capture.application` | `true` | 记录加群申请 |
| `retention_days` | `0` | 事件保留天数，0 为永久 |

## 数据

- 数据库：`data/plugin_data/astrbot_plugin_grouplog/records.db`（SQLite，WAL 模式）；
- 只存 QQ 号、群号、昵称、事件时间、操作人、申请附言，不存聊天记录；
- 加群申请的验证问答可能包含个人信息，默认只存不群发；可用 `retention_days` 控制保留期。

## 已知限制

- 机器人离线期间的事件收不到；`/入群对账` 只能补「当前在群」的人，补不了「来了又走」；
- QQ 协议在「管理员审批入群」时只给审批人，不给真实邀请人，所以邀请榜只统计「邀请入群」，会低估；
- 昵称是采集时快照，成员改名不会回填历史；
- 主动退群事件的 `operator_id` 通常为 0。

## 开发

```bash
ruff check .
python -m compileall -q main.py grouplog
python tests/test_smoke.py
```

设计说明见 [DESIGN.md](DESIGN.md)，更新记录见 [CHANGELOG.md](CHANGELOG.md)。

## 许可

见 [LICENSE](LICENSE)。

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)
