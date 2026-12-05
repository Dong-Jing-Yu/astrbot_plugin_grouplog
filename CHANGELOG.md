<div align="center">

# 更新日志

</div>

## v0.1.0 (2026-12-05)

从「只打控制台日志」升级为可查询的入群台账。

### 新增

- SQLite 持久化：事件表 + 成员汇总表 + 加群申请表，数据存于 `data/plugin_data/astrbot_plugin_grouplog/records.db`；
- 入群、退群、被踢、加群申请（含验证问答）采集与去重；
- 指令：`/入群记录`、`/入群记录 @某人`、`/入群统计`、`/邀请榜`、`/入群申请`、`/入群对账`、`/入群帮助`；
- 管理员权限判断（群主/群管理员/额外白名单）、分页、时区、保留期清理；
- `/入群对账` 可补录机器人离线期间已经在群的成员。

### 修复

- 修复加群申请分支 `question,answer,verify_type = ""` 解包空字符串导致的 `ValueError`，此前所有申请事件都会失败；
- 不再对未处理的 notice 类型逐条刷 warning。

### 变更 / 不兼容

- 配置项 `log`、`event_types` 废弃，改为 `admin_only`、`admin_ids`、`page_size`、`timezone`、`capture.*`、`retention_days`；
- 插件展示名由「加群日志」改为「入群记录」；
- 平台范围明确为 OneBot v11（`aiocqhttp`）；
- 数据目录与旧的「仅控制台」版本不共用，旧日志无法迁移。
