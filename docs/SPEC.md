# 业务接口与发布契约

`POST /patrol` 接收对象。`text` 为查询内容，`context` 包含业务参数，`limit` 限制返回条数。
`session` 与正整数 `turn` 必须一起出现。只有运营角色可以显式回放 `at`。时间为 UTC Unix 秒，区间左闭右开。
请求中的角色字段不参与授权。HTTP 角色由凭证分配，CLI 的 `--role` 由已获本地数据库访问权限的操作员传入。

`GET /healthz` 返回健康状态和当前发布游标。`GET /routes` 列出所有路由。
`POST /patrol/batch` 接收最多 30 个无会话请求，返回逐条结果与汇总。
`POST /patrol/inspect` 返回查询归一、来源、许可过滤、召回和排序的统计，需要运营角色。

## 发布与回滚

`POST /publications` 需要 `expected_cursor`、`effective` 和 `patch`。
`records` 用于全量档案，`changes` 接收包含 `action`、`id`、`at` 的记录级事件。`upsert` 另带 `record`。
档案记录需要 `id`、`label`，可带 `begin`、`until`、`updated`、`text`、`tags`、`roles` 与 `meta`。
发布游标单调递增。SQLite 事务并发比较当前游标。冲突返回 409，运营员可查看 `GET /versions` 后重提。
回滚请求提供 `expected_cursor`、`generation`、`effective`。回滚产生新游标，保留中间发布历史。
回执包含游标、来源摘要、原因码、匹配证据和实际业务行动。需要转人工时 `status` 为 `manual-review`。

## 身份与部署

`OPERATOR_KEY` 提供运营密钥。`READER_KEYS` 为 JSON 对象，键是读取密钥，值形如 `{"id":"reader-01","roles":["membership"]}`。
`--sample` 会加载演示角色和固定时钟，供本机操作。服务接收最大 512 KB 的请求体。持久化文件启用 SQLite WAL。
具体的档案字段、查询、变更与业务状态可以查看本工程自带的数据文件。

## 夜班霜情巡棚派单策略

`POST /patrol` 与 `cli patrol` 在既有六模块链路之后，由 `patrol_orders` 产出夜班巡棚指令。派单必须同时满足：

- **作物类群上限（权衡集中抢险与分散巡棚）**：类群上限取发布档案 `config.ranking.group_cap`（`RankTuning` 校验为 1–20 的整数，默认 2），请求 `context` 可用 `group_cap`（正整数）覆盖，或用 `group_cap_enabled: false` / `group_cap: 0` 对当班工单关闭上限以便集中抢险；也支持 `group_policy` / `crop_group_cap` 嵌套对象。仅当**至少两个作物类群存在通过置信底线与探头绑定的达标地块**时，上限才作为硬配额生效：任一 `record.group` 入选数不得超过上限，排序仍按风险分从高到低、组内按 `(−score, id)` 稳定选取。只有一个类群有达标地块时允许该类群占满（集中抢险退化），证据在回执 `group_policy`（`applied/mode/cap/group_counts/qualified_groups/reason/cap_skipped`）与 `ordering.group_policy`。
- **置信度与探头准入**：地块显式 `meta.confidence` 缺失（`null`）、为 `NaN`/无穷、非数值文本或越界时记 `confidence-invalid` 并排除；无显式置信度时使用标定概率。入选地块的置信度必须不低于置信底线（`context.confidence_floor` / `min_confidence`，否则取 `config.ranking.probability_floor`，默认 0.15），且 `meta.sensor` 为非空有效探头，否则记 `missing-probe`。
- **探头对账**：一条派单项对应一个地块，`item.sensor` 即绑定探头；多个地块可共用同一探头。回执 `probe_reconciliation`（同时镜像到 `operational_checks` 与 `shift_readiness`）给出派单行数、去重探头数、每探头派单数、共用探头明细（`shared_probes` 含 `plot_ids` 与最早复查时刻）以及复查清单 `shift_readiness.next_inspections`（每探头一行）的集合一致性 `totals_match`。
- **复查时刻边界**：`recheck_at = min(at + min(meta.recheck_seconds, context.max_recheck_seconds), record.until)`，因此永不越过地块截止 `reading_deadline`，也不越过工单最大间隔；`recheck_seconds` 仍按 1–86400 整数校验，超出当班间隔的记录继续由 `sensor_fit` 闸门以 `cannot-recheck-within-shift` 归因。
