# ResearchFlow AI：Digest、邮件通知、失败告警与月度预算保护设计

- 日期：2026-10-28（2026-10-29 修订）
- 状态：已复核通过（2026-10-28）；2026-10-29 修订每轮摘要触发（已实现）；2026-12-16 全量自动化测试与迁移往返验证通过
- 关联设计：`docs/superpowers/specs/2026-10-25-researchflow-ai-v2-design.md` §4.7、§5.6、§8.2
- 目标版本：V2 后续增量；不改变现有人工审核、导出、计划编辑与增量检查语义

## 0. 结论与边界

把“自动收集”升级为“自动收集并主动告知”：

1. 每次检查结束后生成一份可回看的 digest。
2. 每个非取消的终态 Run 都通过 SMTP 邮件告知本轮纳入/待审核/排除统计；出现需要关注的失败时，告警合并进同一封运行摘要。每个 Run 只创建一个运行摘要通知，正常投递为一封（见“至少一次”投递限制）。
3. 增加全系统月度预算上限。按“本地自然月已花 + 已排队/运行中工作的剩余预算 + 计划生成预留”计算占用；达到上限后阻止新的付费工作，但不取消已经开始或排队的运行。
4. 所有通知可审计；`FAILED` / `SKIPPED` 通知可人工重发；邮件故障不影响 Run、数据集发布或导出。

本设计只覆盖邮件渠道。单用户 localhost、无需新增登录/RBAC/公网部署能力。DeepSeek 仍是唯一 LLM 供应商；digest 不调用 LLM。

## 1. 关键决策

| 决策 | 选择 | 理由 |
| --- | --- | --- |
| 通知渠道 | SMTP 邮件 | 用户确定；无 Webhook/微信/Slack |
| 发送节奏 | 每个终态 Run 后立即评估，不做周/日批量 | 自动检查需要及时告知 |
| 触发条件 | 每个非取消的终态 Run 都发摘要；失败/部分失败/预算耗尽等告警合并进同一封 | 用户要求每轮结果都告知，即使 0 新增；CANCELLED 与调度器跳过不发 |
| 一个 Run 通知 | digest + 失败告警合并 | 避免同一 Run 生成两封不同的运行邮件 |
| 预算范围 | 全系统一个自然月上限 | 用户确定；不是 per-Watch |
| 超额策略 | 阻止新付费工作，已开始/排队运行继续 | 不做中途取消 |
| 预算口径 | 已花 + 预占 | 预占包含运行剩余预算和计划生成预留 |
| 配置位置 | 收件人/开关/上限在应用内；SMTP 凭据只在 `.env` | 避免密钥入库 |
| 投递机制 | DB outbox + 现有 `jobs` 队列 | 复用租约、重试和 Worker，不引入新基础设施 |
| 商品化 | 自用单用户；不做多租户/角色 | 沿用现有产品边界 |

## 2. 用户可见行为

### 2.1 导航与设置页

顶部导航新增“通知”和“设置”。

`GET /settings` 展示并允许修改：

- **月度预算**
  - 是否启用（默认启用）。
  - 上限（默认 `$30.00/月`，必须大于 0；保留两位小数）。
  - 当前月份（`Asia/Shanghai`）、已花、预占、可用、上限；超出时显示超出金额。
  - 说明：预算按自然月，不按 Watch；修改上限不会取消已排队/已开始的运行。
- **邮件通知**
  - 全局收件人，最多 20 个；换行或逗号分隔，保存时去空白、去重、校验。
  - “每轮运行摘要邮件”开关（默认开）：每个非取消的终态 Run 都触发运行邮件，邮件包含本轮纳入/待审核/排除统计；即使本轮 0 纳入、0 排除也发送。
  - “失败告警”开关（默认开）：Run 失败、来源失败/跳过/未配置、分页未完成、筛选批次失败、单次预算耗尽时触发运行邮件。开启时告警合并进该次运行摘要并让主题显示“检查需注意”；关闭“每轮运行摘要邮件”后，符合条件且应告警的运行仍会单独生成摘要邮件。
  - “月度预算告警”开关（默认开）：80%/100% 阈值邮件。
  - 开关只影响邮件触发；digest 始终在站内生成。
  - 开关/收件人变更只影响后续触发与发送；不会为没有生成通知的已结束 Run 补发运行摘要。已 `SKIPPED` 的通知可手动重发；预算告警重新开启的例外见 §6.5。
- **SMTP 状态**
  - 只读显示已配置/未配置及缺失项；显示 host、port、security、from，绝不显示密码。
  - “发送测试邮件”按钮。测试邮件同步发送，使用当前收件人，不写入通知表；60 秒冷却，使用 `app_settings.last_test_email_at` 持久化。
  - 冷却时间在真正发起 SMTP 尝试前写入，失败尝试同样进入冷却；SMTP 未配置或无收件人时不发起尝试、不写时间。
  - 测试邮件不受月度预算限制。
- **其他**
  - 链接到通知页；不新增独立 digest 列表页，digest 从主题页和 Run 详情进入。

`POST /settings` 保存设置；校验失败时重新渲染并显示错误。`POST /settings/test-email` 发送测试邮件并回到设置页显示成功/失败原因。SMTP host/账号/密码不能在本页修改。

### 2.2 首页、主题页与 Run 详情

- 首页增加月度预算小卡片：月份、已花、预占、可用/上限；未启用时显示“未启用”。链接到设置页。
- 主题页的 Run 表格增加“摘要”链接（对应 Run 的 digest）；保留现有 Run 详情入口。
- Run 详情增加：
  - 有 digest 时显示“查看本次摘要”；
  - 显示本次通知状态（待发送/发送中/已发送/失败/已跳过）；无通知时显示“未触发邮件”；
  - 若通知失败/跳过，显示原因并链接到通知页。
- 页面时间继续使用现有 `local_time`（Asia/Shanghai）。

### 2.3 Digest

- 迁移后（`finished_at >= app_settings.notifications_started_at`）的每个终态 Run 生成恰好一条 digest，包括无新增、失败、取消。
- Digest 页面 `GET /digests/{id}` 展示：
  - 主题名称、问题、Run 模式/触发方式/状态/时间/成本。
  - 本次计数：候选、纳入、待审核、排除、失败、待处理、已知跳过。
  - 本次纳入/待审核论文：标题、作者、发表日期、期刊、DOI、arXiv、URL、最新筛选理由/置信度；不限于 20 篇。
  - 逐来源状态、读取/新增/已知跳过、覆盖缺口。
  - Run 全部警告。
  - 生成时的月度预算快照。
  - 回到主题、Run、Borderline 审核、候选论文页（可导出）、设置页的链接。
- 取消 Run 生成 digest 但不发运行邮件。

### 2.4 通知页

`GET /notifications` 展示最近 100 条通知，按创建时间倒序：

- 类型（运行摘要/预算告警）、邮件主题、Run/主题、主题名、digest 链接（若有）、状态、创建/发送时间、尝试次数、最后错误或跳过原因。
- `PENDING`：待发送；`SENDING`：发送中；`SENT`：已发送；`FAILED`：重试耗尽；`SKIPPED`：按配置跳过。
- `FAILED` / `SKIPPED` 提供“重发”按钮；`SENT` 不提供，避免误重复。
- 接受重发后状态恢复为 `PENDING` 并重新入队；SMTP 未配置、无收件人或所有存留触发原因对应的开关均关闭时拒绝并显示原因。状态已为 `PENDING`/`SENDING` 时返回“已有发送任务”，不重复入队。

### 2.5 预算阻止

当启用月度预算且：

```
已花 + 预占 + 本次请求预算 > 月度上限
```

阻止创建新的付费工作，返回 HTTP 409：

- 计划生成；
- 手动 BASELINE / DELTA；
- 定时 DELTA；
- 计划批准产生的 RESCREEN_EXISTING / REBUILD_BASELINE 运行。

不产生 Run、Plan、Schema 或付费 Job。已排队/已运行工作继续，可完成或按自身预算耗尽。`FUTURE_ONLY` 计划批准与 0 预算运行不产生模型费用，预算耗尽时仍允许。

计划批准因预算失败时，整个批准事务回滚：计划保持 `VALIDATED`，不激活新 Schema，不创建后续 Run。

### 2.6 历史边界

迁移前已完成的 Run 不补 digest、不发邮件。设置行的 `notifications_started_at` 在迁移时写入当前时间；该时间不通过 UI 修改。迁移后因孤儿恢复而失败的 Run 按新运行处理，生成 digest 并触发失败告警。

## 3. 数据模型与迁移

新增三张表，全部通过 Alembic `0003` 加法迁移；不修改现有表结构或数据。

### 3.1 `app_settings`（单行）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | SMALLINT PK | 固定为 1，CHECK `id = 1` |
| `monthly_budget_enabled` | BOOLEAN NOT NULL | 默认 `true` |
| `monthly_budget_usd` | NUMERIC(12,2) NOT NULL | 默认 `30.00` |
| `email_recipients_json` | JSONB NOT NULL | 字符串数组，默认 `[]`；最多 20 个 |
| `digest_email_enabled` | BOOLEAN NOT NULL | 默认 `true` |
| `failure_alerts_enabled` | BOOLEAN NOT NULL | 默认 `true` |
| `budget_alerts_enabled` | BOOLEAN NOT NULL | 默认 `true` |
| `notifications_started_at` | TIMESTAMPTZ NOT NULL | 迁移时间；历史通知截止线 |
| `last_test_email_at` | TIMESTAMPTZ NULL | 测试邮件冷却 |
| `created_at` | TIMESTAMPTZ NOT NULL | |
| `updated_at` | TIMESTAMPTZ NOT NULL | |

迁移插入 id=1 的默认行。服务层仍提供 `get_or_create_app_settings`：测试库通过 `Base.metadata.create_all` 建表时没有种子行，读取时懒创建默认行；并发创建冲突时回滚后重新读取。

### 3.2 `digests`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | UUID PK | |
| `watch_id` | UUID FK watches.id NOT NULL | |
| `run_id` | UUID FK runs.id NOT NULL UNIQUE | 一个 Run 一条 |
| `dataset_version_id` | UUID FK dataset_versions.id NULL | Run 发布的版本；未发布为空 |
| `content_json` | JSONB NOT NULL | 结构化快照，见 §5 |
| `created_at` | TIMESTAMPTZ NOT NULL | |

索引：`(watch_id, created_at)`。`run_id` 唯一约束同时承担幂等去重。

### 3.3 `notifications`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | UUID PK | 同时用于稳定 Message-ID |
| `kind` | VARCHAR(32) NOT NULL | `RUN_DIGEST` / `BUDGET_ALERT` |
| `status` | VARCHAR(16) NOT NULL | `PENDING` / `SENDING` / `SENT` / `FAILED` / `SKIPPED` |
| `event_key` | VARCHAR(300) NOT NULL UNIQUE | 事件幂等键 |
| `watch_id` | UUID FK watches.id NULL | |
| `run_id` | UUID FK runs.id NULL | |
| `digest_id` | UUID FK digests.id NULL UNIQUE | 运行摘要通知一条；预算告警为空 |
| `recipients_json` | JSONB NOT NULL | 创建时收件人快照，仅供审计 |
| `subject` | VARCHAR(500) NOT NULL | |
| `body_text` | TEXT NOT NULL | 纯文本版本 |
| `body_html` | TEXT NOT NULL | HTML 版本 |
| `attempts` | INTEGER NOT NULL | 发送尝试次数，默认 0 |
| `last_error` | TEXT NULL | 失败原因，脱敏并截断 |
| `skip_reason` | VARCHAR(100) NULL | `SMTP_NOT_CONFIGURED` / `NO_RECIPIENTS` / `ALERTS_DISABLED` |
| `metadata_json` | JSONB NOT NULL | 触发原因、阈值、金额、Message-ID 等 |
| `created_at` | TIMESTAMPTZ NOT NULL | |
| `updated_at` | TIMESTAMPTZ NOT NULL | |
| `sent_at` | TIMESTAMPTZ NULL | |

索引：`(status, created_at)`、`(run_id)`、`(created_at)`。`event_key` 与 `digest_id` 的唯一约束防止重复；PostgreSQL 唯一约束允许多个 NULL，因此预算告警的 `digest_id` 为空不受影响。

事件键：

- 运行摘要：`run:{run_id}`
- 预算告警：`budget:{YYYY-MM}:{80|100}`

### 3.4 投递队列

不新增 `delivery_jobs` 表，复用现有 `jobs`：

- `kind = "send_email"`，payload `{"notification_id": "<uuid>"}`。
- `max_attempts = 5`。
- 通知服务在创建通知的同一事务中直接 `session.add(Job(...))` 并提交，不调用现有 `enqueue_job`；后者会立即 commit，无法保证原子性。计划生成 API 的 Plan + `generate_plan` Job 同理直接在同一事务创建。
- 通知与对应 Job 必须同事务提交；不出现“通知存在但无投递任务”。
- `claim_job` 只从已到 `available_at` 的任务中领取，并让 `send_email` 优先于其他 kind；这样已生成的摘要邮件不会被此前排队的长 Run 任务压后。优先级不抢占正在执行的 Job，也不绕过退避时间。

### 3.5 迁移与回滚

- 文件：`migrations/versions/0003_notifications_and_budget.py`，`down_revision = "0002"`。
- `upgrade()`：
  1. 创建 `app_settings`、`digests`、`notifications` 及索引/唯一约束/外键；
  2. 插入 id=1 默认设置行，`notifications_started_at = now()`；
  3. 不触碰现有 `runs`、`jobs`、`model_calls` 等表。
- `downgrade()`：按依赖顺序删除 `notifications`、`digests`、`app_settings`。
- 迁移使用与现有迁移一致的 SQLAlchemy/Alembic 风格；不在迁移中发信、生成 digest 或调用外部服务。

## 4. 后台处理链路

### 4.1 Worker 维护

Worker 在每次领取 Job 前运行维护；Run Job 完成后下一轮维护紧接运行，因此邮件通常在检查结束后数秒内产生；Worker 不在线时延迟到下次启动，不阻塞 Run 本身。

维护顺序：

1. `reconcile_orphaned_runs`（现有；失败仍向上抛出，避免 Run 被静默卡住）。
2. 补齐缺失 digest，并为符合条件的 Run 创建通知/Job；每轮最多 20 个 Run。
3. 求值月度预算阈值并创建预算通知。
4. 清理失去活跃 `send_email` Job 的 `PENDING`/`SENDING` 通知（见 §8.4）。

步骤 2–4 的异常分别记录日志后继续，不能阻止 Worker 继续领取任务；步骤 1 的异常仍向上抛出。维护读取当前 `app_settings`；不改写设置。

### 4.2 Digest 生成

对每个 `Run.status in (COMPLETED, COMPLETED_WITH_WARNINGS, FAILED, CANCELLED)`、`finished_at >= notifications_started_at` 且没有 digest 的 Run：

- 扫描按 `finished_at ASC, id ASC` 排序，每轮最多 20 个，保证积压时先处理最早结束的运行，测试顺序也确定。

1. 在事务中构建内容并插入 digest。
2. 判断是否应创建运行通知（§4.3）。
3. 如需通知，创建 `notifications` 行、渲染邮件正文，并在同一事务创建 `send_email` Job。
4. 无通知时只提交 digest。
5. 唯一约束冲突说明其他 Worker 已处理；回滚并继续，不生成第二封。

`CANCELLED` 永不创建运行通知。

### 4.3 运行通知触发

计算两个触发原因：

- `RUN_SUMMARY`：Run 状态为 `COMPLETED`、`COMPLETED_WITH_WARNINGS` 或 `FAILED`，且创建通知时 `digest_email_enabled = true`。与 `actionable_papers` 是否为空无关；本轮 0 纳入、0 排除也触发。
- `RUN_ALERT`：`(Run 状态为 FAILED，或 warnings_json 含告警 warning code（§5.3）)`，且创建通知时 `failure_alerts_enabled = true`。

规则：

- 任一原因为真，创建一条 `RUN_DIGEST` 通知；两个原因为真也只创建一条（`digest_id` 唯一）。
- 原因为空，不创建通知。`RUN_SUMMARY` 关闭且无 `RUN_ALERT` 时，即使有纳入/待审核结果也不发信；digest 仍可在站内查看。
- “一条通知”不等于“邮件只投递一次”：SMTP 重试或人工重发可能造成重复，见 §4.4。
- 发送时再次检查当前开关：所有存留原因对应的开关都关闭时，将通知标为 `SKIPPED / ALERTS_DISABLED`，不发给 SMTP。
- 邮件正文始终基于完整运行 digest；邮件中论文列表最多 20 篇，warning 只带受控摘要，原文保留在站内 digest（见 §5.4）。开关决定是否触发，不拆分正文模板。
- `CANCELLED` 永不创建运行通知，即使有 `actionable_papers`。
- 调度器跳过、未创建 Run 的轮次没有 digest 和运行邮件；月度预算阻止由预算告警（§6.5）覆盖。
- 预算告警是独立通知，不受“一个 Run 只创建一个运行摘要通知”的限制。

### 4.4 通知与发送事务

创建通知时：

1. 写入创建时收件人快照到 `recipients_json`。
2. 若注入的 `EmailSender.configured == false`（SMTP 未配置或缺失必填项）：状态 `SKIPPED`，原因 `SMTP_NOT_CONFIGURED`，不创建 Job。
3. 若收件人为空：状态 `SKIPPED`，原因 `NO_RECIPIENTS`，不创建 Job。
4. 否则状态 `PENDING`，创建 `send_email` Job，两者同一事务提交。

发送时（`send_email` Handler）：

1. 读取通知；`SENT`/`SKIPPED`/`FAILED` 直接返回（手动重发会先重置为 `PENDING` 并创建新 Job；发送中的 `SENDING` 在 Job 重试时继续投递）。
2. 重新读取当前设置：
   - `RUN_DIGEST`：根据 `metadata_json.trigger_reasons` 决定是否仍应发送——`RUN_SUMMARY` 看 `digest_email_enabled`，`RUN_ALERT` 看 `failure_alerts_enabled`；对应开关全部关闭则标 `SKIPPED / ALERTS_DISABLED`。
   - `BUDGET_ALERT`：若预算告警或月度预算已关闭，标 `SKIPPED / ALERTS_DISABLED`。
   - 当前收件人为空：`SKIPPED / NO_RECIPIENTS`。
   - 当前 `EmailSender.configured == false`：`SKIPPED / SMTP_NOT_CONFIGURED`。
   **实际收件人使用当前设置中的收件人，不使用创建时快照；快照仅用于审计。**
3. 标记 `SENDING`，增加 `attempts`，提交短事务；不在持有数据库行锁/事务时执行 SMTP。
4. 通过注入的 `EmailSender` 在后台线程发送。
5. 成功：`SENT`、写入 `sent_at`、清空 `last_error`/`skip_reason`，提交。
6. 发送失败（连接、认证、超时等）：
   - 非最后一次尝试：通知恢复为 `PENDING`，清空 `skip_reason`，记录脱敏错误，提交该状态更新后再抛出异常，交给 Job 队列退避重试；
   - 最后一次尝试：通知标为 `FAILED`，清空 `skip_reason`，记录错误，提交后再抛出异常，让 Worker 将 Job 标为失败。
   - 是否最后一次尝试以当前 Job 的 `attempts >= max_attempts` 判断（`claim_job` 领取时已递增）；`notifications.attempts` 仅用于审计，不参与该判断。
   - 必须显式提交上述通知状态：`run_available_once()` 捕获异常后先 `session.rollback()` 再调用 `fail_job()`，未提交的状态修改会被回滚，通知将停留在 `SENDING`。若该提交本身失败，保留原发送异常并回滚，由 §8.4 的维护扫描修复状态。
7. 配置性错误（未配置、无收件人、开关关闭）不重试，标 `SKIPPED` 并写 `skip_reason`，清空 `last_error`。

邮件为“至少一次”投递：若 SMTP 已接收但数据库更新失败，Job 重试可能再发一次；人工重发也可能重复；固定 Message-ID 为 `<{notification_id}@researchflow.local>`，便于客户端去重。该限制写入用户文档。

### 4.5 手动重发与测试邮件

- 重发接口只接受 `FAILED` / `SKIPPED`；对 `PENDING`/`SENDING` 返回 409 `RETRY_ALREADY_QUEUED`，对 `SENT` 返回 `NOTIFICATION_ALREADY_SENT`。
- 重发前按 §4.4 步骤 2 的同一规则校验当前开关、SMTP 与收件人（`RUN_DIGEST` 至少一个存留触发原因对应开关开启即可；`BUDGET_ALERT` 需 `budget_alerts_enabled` 开启）；满足条件时状态改回 `PENDING`，清空 `last_error`/`skip_reason`，创建新的 5 次 `send_email` Job；不修改创建时快照。
- 重发事务先 `SELECT ... FOR UPDATE` 锁定通知行，在锁内重新核对状态并查询该通知是否已有 `PENDING`/`RUNNING` 的 `send_email` Job；状态已变为 `PENDING`/`SENDING` 或已有活跃 Job 时返回 409 `RETRY_ALREADY_QUEUED`，不重复入队。状态重置与 Job 插入在同一事务，并发重发最多只有一个活跃 Job。
- 测试邮件不创建通知、不进入队列、不占总预算；使用当前收件人与当前 SMTP 同步尝试发送。通过配置与收件人校验后，在锁定设置行的事务中检查冷却并写入 `last_test_email_at`，提交后再发起 SMTP；失败尝试同样冷却 60 秒。60 秒内再次请求返回 `TEST_EMAIL_TOO_SOON`，并发请求不会双发。

### 4.6 幂等与并发

- `digests.run_id` 唯一。
- `notifications.event_key` 唯一。
- `notifications.digest_id` 唯一。
- 迁移后历史 Run 由 `notifications_started_at` 排除。
- 多 Worker 同时维护时，唯一约束决定唯一赢家；失败方回滚并继续。
- 通知+Job 同事务，避免“已记录但未投递”。
- 已发送/已跳过/已失败状态在 Handler 中短路；`SENDING` 允许 Job 租约恢复后继续投递。这样既不会让旧 Job 重复发送终态通知，也能覆盖崩溃窗口。

## 5. Digest 内容与邮件

### 5.1 `content_json` 结构

`content_json` 至少包含：

```json
{
  "version": 1,
  "watch": {"id": "...", "name": "...", "question": "..."},
  "run": {
    "id": "...",
    "mode": "DELTA",
    "trigger_type": "SCHEDULE",
    "status": "COMPLETED_WITH_WARNINGS",
    "started_at": "2026-10-28T10:00:00+00:00",
    "finished_at": "2026-10-28T10:04:00+00:00",
    "actual_cost_usd": "0.012300",
    "budget_limit_usd": "3.0000",
    "warnings": [{"code": "SOURCE_SEARCH_FAILED", "message": "..."}]
  },
  "counts": {
    "candidates": 12,
    "included": 2,
    "borderline": 1,
    "excluded": 7,
    "failed": 1,
    "pending": 1,
    "known_skipped": 40
  },
  "actionable_papers": [
    {
      "paper_id": "...",
      "watch_paper_id": "...",
      "title": "...",
      "authors": ["..."],
      "publication_date": "2026-10-01",
      "venue": "...",
      "doi": "...",
      "arxiv_id": null,
      "url": "https://...",
      "effective_status": "INCLUDED",
      "rationale": "...",
      "confidence_band": "HIGH"
    }
  ],
  "sources": [
    {
      "source": "openalex",
      "status": "PARTIAL",
      "records_seen": 50,
      "records_new": 12,
      "records_known": 40,
      "coverage_gap": {"reason": "PAGINATION_LIMIT_REACHED"}
    }
  ],
  "budget": {
    "enabled": true,
    "period": "2026-10",
    "limit_usd": "30.00",
    "spent_usd": "2.10",
    "reserved_usd": "13.00",
    "committed_usd": "15.10",
    "available_usd": "14.90"
  },
  "links": {
    "watch": "/watches/...",
    "run": "/runs/...",
    "review": "/watches/.../review",
    "papers": "/watches/.../papers",
    "dataset": "/datasets/...",
    "settings": "/settings",
    "digest": "/digests/..."
  }
}
```

要求：

- 金额以字符串保存，避免 JSON 浮点误差；时间用带时区 ISO 8601。
- `budget` 是 digest 生成时快照，不随后续消费变化。
- 预算未启用时 `enabled=false`，但 `limit`/`spent`/`reserved`/`committed`/`available` 仍按同一公式计算并保留供审计；页面和邮件明确标注“未启用”，不要用 0 冒充。
- `known_skipped` 为本次 Run 各来源 `records_known` 之和。
- `links.dataset` 在没有发布数据集时为 null；`actionable_papers[].watch_paper_id` 在回退路径下也可为 null。
- `sources` 与 `warnings` 保留完整列表；页面展示全部，邮件对论文列表截断。
- 结构化内容用于 digest 页面；邮件 HTML/纯文本单独渲染并存入通知。

### 5.2 可操作论文

- 以 `RunPaper` 关联 `Paper`、`WatchPaper`，取**生成 digest 时**的有效状态：`WatchPaper.decision_source == HUMAN` 时使用 `WatchPaper.inclusion_status`，否则使用 `RunPaper.screening_status`。
- 若 RunPaper 找不到对应 WatchPaper（数据边界或历史异常），回退使用 `RunPaper.screening_status`，并令该论文的 `watch_paper_id` 为 null；没有对应 decision 时 rationale/confidence 留空，不让整个 digest 失败。
- `counts.included` / `borderline` / `excluded` 使用同一有效状态；`counts.pending` / `failed` 使用 `RunPaper.screening_status`；`counts.candidates` 为本次 RunPaper 总数，`counts.known_skipped` 为来源已知跳过数之和。
- 人工结论覆盖后，digest 的 included/borderline/excluded 可能与 Run 页的原始筛选计数不同；这是生成时有效状态的预期结果。
- `actionable_papers` = 有效状态为 `INCLUDED` 或 `BORDERLINE` 的本次 Run 论文。
- 排序：`INCLUDED` 在前、`BORDERLINE` 在后，再按标题。
- 每篇附最新一条对应本 Run 的 `screening_decisions` 的 rationale/confidence；没有则留空。
- 对 `BACKFILL` 重筛，这些是“本次 Run 的纳入/待审核结果”，不保证是首次发现；digest/邮件使用“本次”措辞。
- 人工审核在 Run 结束后改变状态时，digest 反映生成时状态。

### 5.3 告警 warning code

`RUN_ALERT` 的 warning code 固定为：

```
SOURCE_SEARCH_FAILED
SOURCE_NOT_CONFIGURED
SOURCE_SKIPPED
PAGINATION_LIMIT_REACHED
SCREENING_BATCH_FAILED
BUDGET_LIMITED
RUN_FAILED
```

- `FAILED` 状态本身也触发 `RUN_ALERT`，无需依赖 warning。
- `BORDERLINE_DEFERRED`、`EXTRACTION_DEFERRED`、`NO_INCLUDED_PAPERS`、`NO_NEW_INCLUDED_PAPERS`、`CANDIDATE_CAP_REACHED`、`DUPLICATE_QUERY`、`PLAN_WINDOW_COVERED`、`DELTA_WINDOW_EMPTY`、`DELTA_NO_NEW_PAPERS`、`IDENTITY_CONFLICT`、`SCREENING_COMPLETE` 只进入 digest，不单独触发失败告警。
- 未列出的新 warning code 默认不触发；需要新增时必须更新本清单和测试。

### 5.4 邮件主题与正文

运行邮件主题：

- 普通：`[ResearchFlow] {watch_name}：{included} 纳入、{borderline} 待审核、{excluded} 排除`
- 含告警：`[ResearchFlow] {watch_name}：检查需注意（{included} 纳入、{borderline} 待审核、{excluded} 排除）`
- `FAILED`：`[ResearchFlow] {watch_name}：运行失败`
- “含告警”仅指通知的触发原因包含 `RUN_ALERT`（运行失败或含 §5.3 的告警 warning code）；仅含非告警 warning 的正常摘要仍用普通主题。`FAILED` 运行若有通知，使用失败主题。
- 正常摘要即使 0 纳入、0 排除也发送，主题保留三项计数。
- 主题中的“排除”为本次 Run 筛选结果为 `EXCLUDED` 的论文数；`known_skipped`（已知跳过）在正文单独展示，不计入排除。
- 去掉 CR/LF，压缩空白，截断到 200 字符；watch 名称过长时截断。

预算告警主题：

- 80%：`[ResearchFlow] 月度预算已使用 80%（{period}）`
- 100%：`[ResearchFlow] 月度预算已达上限，新付费工作已暂停（{period}）`

运行邮件正文：

- 标题：ResearchFlow AI 检查摘要。
- 主题名称、问题、Run 状态/模式/触发方式/完成时间、实际成本/单次预算。
- 本次计数（候选、纳入、待审核、排除、筛选失败、待筛选、已知跳过）。
- “本次纳入 / 待审核”列表：最多 20 篇；每篇标题、作者（最多 5 位后加“等”）、日期、期刊、DOI/arXiv、链接、理由、置信度。超过 20 篇显示剩余数量和 digest 页面链接。列表为空时显示“本轮没有新增纳入或待审核论文”，并保留本次计数与已知跳过数。
- 页面与邮件中的人类可读时间用 `Asia/Shanghai`；`content_json` 仍保存带时区 ISO 8601。
- 逐来源状态与覆盖缺口；覆盖缺口中的原始 error 只留在站内 digest，邮件只显示状态/原因。
- 全部 warning code 与受控摘要；不发送原始异常文本、URL、堆栈或内部标识，邮件链接到站内 digest 查看原文。
- 月度预算快照（已花/预占/可用/上限）。
- 链接：digest 页、Run、主题、Borderline 审核、设置。
- 末尾：自动发送说明。

预算告警正文：

- 当前月份、触发阈值、已花、预占、占用、上限、可用。
- 100% 时说明新的付费计划/付费运行已被阻止；0 预算运行与 `FUTURE_ONLY` 仍可执行，已排队/运行中工作可继续。
- 链接到设置页。
- 邮件反映生成时金额，不随后续消费改写。

邮件 warning 的“受控摘要”由服务端固定的 code→简短中文说明映射生成；未知 code 只显示 code 本身，绝不插入原始 `warning.message`。digest 页面显示完整原始警告，供本机排查。

### 5.5 HTML、链接与安全

- 邮件同时提供 `text/plain` 与 `text/html`，HTML 使用内联样式、无外部图片/脚本。
- 所有动态文本由 Jinja 自动转义（HTML）或作为纯文本输出；主题单独净化。
- 论文链接只接受绝对 `http`/`https` URL；无效链接显示纯文本。
- 邮件中的站内链接使用 `APP_BASE_URL` 拼绝对地址；默认 `http://127.0.0.1:8000`，必须是无 query/fragment 的 http/https origin，末尾斜杠去除。
- DOI 链接使用 `https://doi.org/{quote(doi)}`；arXiv 使用 `https://arxiv.org/abs/{quote(id)}`。
- 不附带全文、附件或未展示的摘要内容。
- 不对收件人暴露 SMTP 用户名、密码、数据库连接串或内部堆栈。

## 6. 月度预算

### 6.1 周期与已花

- 周期：`Asia/Shanghai` 自然月。月份键 `YYYY-MM`，区间 `[当月 1 日 00:00, 下月 1 日 00:00)`，转换为 UTC 查询。
- 已花：`model_calls.created_at` 落在该区间内的所有 `model_calls.cost_usd` 之和。包含计划生成（`stage=PLAN`）和筛选（`stage=SCREENING`）；来源 API 不收费，不计入。
- 已花以 `ModelCall` 账本为唯一来源；不修改历史成本。
- 现有 Watch 的 `baseline_usd` / `delta_usd` / `weekly_usd` / `rescreen_usd` 仍表示单次 Run 的硬预算；新的月度上限是额外全局护栏，不替代也不改写 per-run 预算。

### 6.2 预占与占用

- 运行预占：所有非终态 Run 的 `max(budget_limit_usd - actual_cost_usd, 0)` 之和。包含排队和运行中；终态释放剩余预算。
- 计划生成预占：所有 `jobs.kind = "generate_plan"` 且状态为 `PENDING` / `RUNNING` 的任务数 × `PLAN_GENERATION_RESERVE_USD`（默认 `$1.00`）。任务完成/失败后释放；实际计划成本进入已花。
- `占用 = 已花 + 运行预占 + 计划预留`。
- `可用 = max(上限 - 占用, 0)`；若占用超过上限，额外显示超出金额。
- 预算快照始终按当前设置和当前数据计算；digest 中保存生成时快照。

### 6.3 阻止规则与锁

在预算启用时，创建任何新的付费工作必须满足：

```
占用 + 本次请求预算 <= 上限
```

- Run：本次请求预算 = 解析后的 `Run.budget_limit_usd`（手动覆盖优先，否则按现有 BASELINE/DELTA 规则）。
- 计划生成：本次请求预算 = `PLAN_GENERATION_RESERVE_USD`。
- 计划批准后续运行：
  - `FUTURE_ONLY`：无付费工作，不检查、不阻止；
  - `RESCREEN_EXISTING` 且没有可重筛自动结论：不创建 Run，不检查；
  - `RESCREEN_EXISTING` 有可重筛结论：请求预算 = `rescreen_usd`；
  - `REBUILD_BASELINE`：请求预算 = `baseline_usd`。
- 幂等重放返回已存在的 Run 时，不再做预算检查（已存在运行已预占）。
- 请求预算为 0 的 Run 不会发起模型调用，不视为付费工作；即使占用已超上限也允许创建，并在筛选开始前因预算为 0 直接停止。计划生成预留必须大于 0，避免出现“0 预留的付费计划生成”例外。
- 各入口在预算锁内先完成现有权限、状态、幂等与影响预览校验，再做预算判断；`PLAN_NOT_APPROVED`、`RUN_IN_PROGRESS` 等更具体错误优先于预算错误，预算不足不掩盖它们。
- 达到或超过上限时，正预算的新工作被阻止；已排队/运行中的 Run 继续，单次 `budget_limit_usd` 仍是其自身硬上限。

**锁与事务：**

- 所有付费入口在获取 Watch/Plan 行锁之前，先获取同一把 PostgreSQL 事务级 advisory lock（固定常量键）。
- 锁顺序固定：预算锁 → Watch 锁 → Plan 锁。计划请求、手动 Run、定时 Run、计划批准均遵守。
- 预算检查与预约（Run/Plan + Job 创建）在同一事务中完成；计划生成的 Plan 版本与 `generate_plan` Job 直接在同一事务中创建（不调用会自行 commit 的 `enqueue_job`），确保预占与任务不脱节。
- 预算检查失败回滚整个创建事务，不留下 Run/Plan/Schema/Job 或 Checkpoint 部分行。
- 计划批准在预算检查前不得写入 Plan/Schema/Watch/Checkpoint/Run/Job；失败时原有状态完整保留。因预算失败时，`activate_plan` 应显式回滚，而不是依赖调用方结束会话。
- 预算锁只序列化创建/预约，不持有到 Worker 执行付费调用期间；Worker 不重新争抢月度预算（预约已覆盖）。计划生成的实际成本可能超过固定预留，属于已说明的近似。

### 6.4 错误返回

预算阻止返回 HTTP 409：

```json
{
  "code": "MONTHLY_BUDGET_EXHAUSTED",
  "message": "月度预算不足，未创建本次工作。",
  "budget": {
    "period": "2026-10",
    "limit_usd": "30.00",
    "spent_usd": "12.34",
    "reserved_usd": "17.66",
    "committed_usd": "30.00",
    "available_usd": "0.00",
    "requested_usd": "3.00"
  }
}
```

- 预算明细中的金额为字符串并保留 2 位小数；单次 Run 自身金额仍按现有 4/6 位精度存储与展示，不因此降低账本精度。
- 现有 `RunError` / `PlanError` / `ApprovalError` 增加可选 `details` 或预算明细携带能力；API 对 `MONTHLY_BUDGET_EXHAUSTED` 统一返回 409。
- 定时器把该 code 加入 `SCHEDULER_SKIP_CODES`，不逐分钟刷警告日志；预算告警由维护链路负责。
- 前端 `data-action` 的通用错误处理优先显示 `message`；无 `message` 时保持现有 `code`/`detail` 行为。预算错误提示包含“请到设置页调整”。

### 6.5 80% / 100% 告警

维护链路计算快照后：

- 阈值：`占用 >= 上限 × 80%`、`占用 >= 上限 × 100%`；使用 Decimal 精确比较。
- 阈值求值在同一把月度预算 advisory lock 的事务内读取快照、查询当月已有阈值通知并创建通知；唯一约束兜底，锁则避免两个 Worker 并发检查时出现“100% 先提交、迟到的 80% 后提交”。求值事务不调用 SMTP。
- 当月 80% 和 100% 各最多一条；事件键 `budget:{YYYY-MM}:{threshold}`，唯一约束去重。
- 若一次检查同时跨过两档且都没有记录，只创建 100% 通知；若已有 80%，补 100%；若已有 100%，不再创建 80%。
- 预算未启用或 `budget_alerts_enabled = false` 时不创建；之后重新开启且占用仍达阈值时，当月的该阈值会补发一次（没有历史记录可以证明已提醒）。
- 上限调整不进入事件键；同月内调整上限不会重置已发送的阈值，避免反复刷屏。
- 告警创建时若 SMTP/收件人不可用，创建 `SKIPPED` 记录供人工重发；不会每分钟自动重试。
- 预算告警邮件与运行摘要邮件分开；一个 Run 只创建一个运行摘要通知，但可能同时收到独立的预算告警。

## 7. 配置、服务边界与界面

### 7.1 环境变量

`.env` 新增（`.env.example` 只写占位符）：

```bash
APP_BASE_URL=http://127.0.0.1:8000
SMTP_HOST=
SMTP_PORT=587
SMTP_USERNAME=
SMTP_PASSWORD=
SMTP_FROM=
SMTP_SECURITY=starttls
SMTP_TIMEOUT_S=10.0
PLAN_GENERATION_RESERVE_USD=1.00
```

- `SMTP_SECURITY`：`starttls` / `ssl` / `none`。
- SMTP 配置完整条件：`SMTP_HOST`、`SMTP_FROM` 非空；`SMTP_PORT` 在 1..65535；`SMTP_USERNAME` 与 `SMTP_PASSWORD` 要么都为空、要么都非空。只填用户名或密码其中一项视为未配置（状态页显示缺失项），应用仍正常启动，通知标 `SKIPPED`。`SMTP_FROM` 允许 `ResearchFlow <rf@example.com>` 形式，校验时提取裸地址。
- 非空但非法的配置在启动时失败并指出字段：端口越界、`SMTP_SECURITY` 不属于三种模式、`SMTP_FROM` 无法解析、`SMTP_TIMEOUT_S <= 0`、`PLAN_GENERATION_RESERVE_USD <= 0`、`APP_BASE_URL` 不是绝对 http/https origin（不得含 query/fragment）。
- `APP_BASE_URL` 默认值用于本机。邮件在手机上打开时需要改成本机局域网地址或隧道地址，README 说明。
- 密码使用 `SecretStr`，不进入数据库、UI、通知内容或日志；测试邮件/发送异常信息需脱敏。
- 新增依赖 `email-validator`，用于收件人和 from 裸地址校验。

### 7.2 服务边界

新增：

- `services/budget.py`
  - 月份区间、预算快照、advisory lock、阻止判断、阈值判断、错误明细序列化。
  - 不依赖 SMTP。
- `services/digests.py`
  - 查询 Run/来源/论文/决策，构建 `content_json`。
  - 渲染运行邮件主题、HTML、纯文本（最多 20 篇）；渲染 digest 页面所需数据。
  - 无 LLM 调用。
- `services/notifications.py`
  - 创建运行通知、预算告警通知、跳过/入队逻辑。
  - 维护扫描：缺 digest 的终态 Run、预算阈值、失效通知清理。
  - 发送状态更新、手动重发查询、测试邮件协调。
- `services/mailer.py`
  - `EmailSender` 协议，含只读 `configured: bool`；`OutboundEmail` 数据类、`SmtpEmailSender`、`NullEmailSender`。
  - SMTP 状态（不含密钥）。
  - `asyncio.to_thread` 包装阻塞 SMTP。
- `runtime.Services` 增加 `email_sender: EmailSender = NullEmailSender()`（默认工厂）；`build_services` 使用 `SmtpEmailSender(settings)`，已有测试的 `Services(...)` 构造保持可用。通知创建/发送使用注入 sender 的 `configured` 状态，因此测试可用已配置的 FakeSender，无需真实 SMTP。
- `jobs.claim_job`：在已到 `available_at` 的可领取任务中优先 `send_email`，再按 `available_at` / `created_at`；保留 `skip_locked` 与租约语义。
- `worker_handlers` 增加 `send_email`。
- `worker` 的 `before_claim` 组合恢复、digest/通知维护、预算告警维护。

### 7.3 页面与路由

- `GET/POST /settings`：设置与保存。
- `POST /settings/test-email`：同步测试邮件。
- `GET /notifications`：通知列表。
- `POST /notifications/{id}/retry`：重发，返回 JSON。
- `GET /digests/{id}`：digest 详情。
- 现有 `index.html`、`watch.html`、`run.html`、`base.html` 更新入口。
- 保持服务端 Jinja 渲染和现有表单风格；不新增前端构建工具。

### 7.4 日志与可观测性

记录：

- digest 生成：run_id、digest_id、耗时；
- 通知创建：notification_id、kind、event_key、触发原因；
- 邮件发送：notification_id、收件人数、成功/失败类别；
- 预算阻止：code、period、金额、请求来源（不记录密码）；
- 阈值告警：period、threshold、金额。

不记录：SMTP 密码、DeepSeek/OpenAlex Key、完整连接串、完整邮件正文、完整收件人列表。错误信息截断到合理长度；SMTP 异常先脱敏再写入 `last_error`。健康检查保持现状，不将外部 SMTP 可用性作为 `/health` 失败条件。

## 8. 失败处理与一致性

### 8.1 SMTP 或收件人问题

- 创建时未配置/无收件人：通知 `SKIPPED`，digest 保留；人工补配置后可在通知页重发。
- 发送时所有存留触发原因对应的开关均关闭，或收件人被清空：通知 `SKIPPED`，不产生 SMTP 调用。
- 认证失败、连接失败、超时：按 Job 队列重试 5 次；最后一次标 `FAILED` 并记录脱敏错误。
- 测试邮件失败只影响本次设置页提示，不创建通知，不影响任何 Run。
- 邮件失败不回滚 Run、不改变数据集、不影响导出。

### 8.2 Digest 或维护失败

- Digest 构建/渲染失败：事务回滚，不留下半成品；记录日志；下一轮维护重试。
- 单个 Run 的 digest 失败不影响其他 Run 或 Job 处理。
- 维护失败不影响孤儿恢复和正常任务领取。
- Worker 离线期间不生成 digest/预算告警；恢复后补齐符合截止线的 Run，不补迁移前历史。

### 8.3 Job 重试

- `send_email` 使用现有指数退避（最多 5 次）；除配置性跳过外，SMTP 发送错误统一按重试处理，不引入额外的永久错误分类。
- 通知状态与 Job 状态分别记录：Job 成功 ≠ 邮件一定已送达；以通知状态和错误为准。
- 崩溃恢复可能产生重复邮件，README 明确说明。

### 8.4 通知与 Job 脱节

维护扫描处理：

- `PENDING`/`SENDING` 且 `updated_at` 超过 5 分钟没有 `PENDING`/`RUNNING` 的 `send_email` Job 的通知，标 `FAILED`，错误 `DELIVERY_INTERRUPTED`，允许手动重发。
- 有活跃 Job 的通知不处理。
- `SENT`/`SKIPPED` 不处理。
- 该扫描只用于状态一致性，不自动重发，避免已送达邮件被重复发送。

## 9. 测试计划

### 9.1 单元测试

- Asia/Shanghai 自然月边界（跨月、跨年、UTC 偏移）；预算金额 Decimal 精度。
- 已花、运行预占、计划预留、占用、可用、超限计算；禁用预算时放行。
- 80/100 阈值判定；同月去重；同时跨两档只建 100；上限调整不重置。
- 预算错误明细序列化（金额字符串、请求来源）。
- 触发原因：每轮摘要开关开启时，每个非取消终态 Run（包括 0 新增、0 排除）生成 `RUN_SUMMARY`；取消不生成；`RUN_SUMMARY` 与 `RUN_ALERT` 合并。
- 告警 warning code 分类：应触发/不应触发清单。
- `actionable_papers` 的人工状态覆盖、排序、理由/置信度选择；计数使用相同有效状态；缺少 WatchPaper 时回退 RunPaper，decision 缺失时留空。
- digest 内容计数、来源、警告、预算快照；预算未启用时仍保留数值并标注。
- 环境变量校验：SMTP 缺失仅显示未配置；非法端口/安全模式/from/超时/预留/APP_BASE_URL 导致启动失败；用户名密码只填一项视为未配置。
- 邮件主题净化、截断；主题选择：正常摘要使用“纳入/待审核/排除”主题，`RUN_ALERT` 使用“含告警”，`FAILED` 使用失败主题；HTML 转义；链接只允许 http/https。
- 邮件 warning 使用受控摘要，不出现原始异常文本、URL 或真实密钥；digest 页面保留原始 message。
- 邮件最多 20 篇，digest 页面保留全部。
- 收件人解析/去重/上限/非法地址。
- SMTP 状态不泄露密码；纯文本/HTML 双版本；Message-ID 稳定性。
- SMTP security 三种模式的构造（monkeypatch `smtplib`，不访问网络）。

### 9.2 集成测试（专用 `TEST_DATABASE_URL`，Fake EmailSender）

- 直接插入终态 Run 来构造 digest 测试时，先把 `notifications_started_at` 设为早于该 Run 的 `finished_at`；懒创建设置行的默认 `now()` 会把它当成历史 Run 而排除。
- 设置页读取/保存/校验；测试邮件成功、失败、冷却、并发请求不双发；SMTP 未配置状态。
- 预算阻止手动 BASELINE/DELTA；无 Run/Job 创建；错误 409 和金额明细。
- 定时 DELTA 在预算耗尽时跳过，不创建 Run。
- 计划生成在预算不足时返回 409，不创建 Plan/Job；计划+Job 在成功时原子创建。
- 计划批准：有数据集时 RESCREEN/REBUILD 被阻止且原计划/ Schema/Watch/Checkpoint 状态不变；`FUTURE_ONLY` 仍成功；无可重筛论文的 RESCREEN 不误阻止。
- 预算禁用时所有入口放行；已排队运行可继续；占用超限时 0 预算 Run 仍可创建且不调用模型。
- 运行 digest：每个非取消终态 Run（包括 0 新增）-> digest + 通知 + Job；发送后 `SENT`。FakeSender 标记为 `configured=true`，不访问网络。
- 无新增且无告警、每轮摘要开启 -> digest 存在、通知存在并发送，邮件包含 0 纳入/0 排除计数。
- 无新增且无告警、每轮摘要关闭 -> digest 存在、无通知。
- 失败/部分失败 -> 只有一个运行摘要通知；与新增论文合并，不重复。
- `CANCELLED` -> digest、无通知。
- 同时有 21+ 篇可操作论文 -> 邮件最多 20 篇且含 digest 链接；页面全部展示。
- 重复维护 -> 不重复 digest/通知/Job；唯一约束生效。
- 同时存在可领取的 `send_email` 与 Run Job 时先领取 `send_email`；处于退避中的 `send_email` 不会被提前领取。
- 迁移截止线前 Run 不补 digest/邮件；截止线后失败 Run 告警。
- SMTP 未配置/无收件人 -> `SKIPPED`，无 Job；补配置后手动重发成功。
- FakeSender 抛临时错误 -> 单次失败后通知回到 `PENDING`（不是 `SENDING`）且 Job 进入退避；重试耗尽后通知 `FAILED`，Run 保持原状态；最后一次尝试与 Job 的 `max_attempts` 对齐；手动重发成功。
- `PENDING`/`SENDING` 重发被拒绝；`FAILED`/`SKIPPED` 并发重发只保留一个活跃 Job。
- 创建后相关开关全部关闭 -> 发送时 `SKIPPED / ALERTS_DISABLED`；仍有任一存留触发原因对应开关开启时正常发送。
- 测试邮件失败后 60 秒内仍被冷却拒绝。
- 通知与 Job 脱节清理；无活跃 Job 超时置 `FAILED`。
- 80%/100% 告警各一次、跨月重置、预算关闭/开启语义；并发求值时不产生 100% 之后迟到的 80%。
- 设置页/通知页/digest 页/Run 页链接与 200 响应；未知 ID 404。
- 现有全部测试全绿。

### 9.3 手工验证

- 临时库执行 `alembic upgrade head`，确认 0003 表、约束、默认行；确认 `alembic downgrade 0002` 可回滚新增表（在临时库）。
- 使用真实 SMTP 配置发送测试邮件；检查 HTML/纯文本、链接、收件人。
- 用低上限触发 80/100 与实际阻止，恢复原设置。
- 真实 Run 验收仅在用户明确授权并接受模型费用时执行；不擅自发送真实邮件或发起付费运行。

## 10. 验收标准

1. 迁移后，每个 `finished_at >= notifications_started_at` 的终态 Run 有且仅有一条 digest；迁移前历史不补发。
2. 在“每轮运行摘要邮件”开启时，每个非取消终态 Run 都只创建一个运行摘要通知（包括 0 新增、0 排除），正常投递为一封，邮件主题和正文包含纳入/待审核/排除计数；关闭时，仅应告警的 Run 创建通知。取消或调度器跳过的轮次不发。人工重发和崩溃重试允许重复投递。
3. 失败告警开启时，非取消运行出现失败、来源部分失败/失败、分页未完成、筛选批次失败、单次预算耗尽均触发告警；告警与 digest 合并。
4. 付费 API 入口在预算不足时返回 409，定时 DELTA 跳过，两者都不留下 Run/Plan/Schema/Job/Checkpoint 部分状态；已开始/排队运行可完成；`FUTURE_ONLY` 与 0 预算运行不受阻。
5. 预算占用展示已花、预占、可用、上限；80%/100% 各最多一次，100% 阻止新付费工作。
6. SMTP 故障、未配置、无收件人均不导致 Run 失败；通知状态可审计；`FAILED`/`SKIPPED` 可重发。
7. 服务重启后，待发送通知可继续投递；已发送不重复创建；历史通知截止线生效。
8. 设置、通知、digest、Run 页面可完成完整操作闭环，链接可用。
9. 新增测试与现有测试全部通过，Ruff 通过；迁移在临时库验证成功。
10. `.env.example` 与 README 已更新，真实密钥未进入仓库、日志、数据库或 UI。

## 11. 上线步骤

1. 应用迁移 0003；不修改既有数据。
2. 更新 `.env.example`/README；在 `.env` 配置 SMTP 与 `APP_BASE_URL`（可留空 SMTP，功能仍可运行但不会发信）。
3. 重启 API 与 Worker；Worker 必需，通知、digest 和预算维护都在 Worker 内。
4. 打开 `/settings` 设置上限、收件人与开关；发送测试邮件。
5. 检查首页预算卡片、通知页、digest 页和 Run 页入口。
6. 默认值：预算启用、$30/月、无收件人、SMTP 未配置、三个开关默认开；不会自动发信，直到用户配置。若迁移后当前占用已超过默认上限，新付费工作会被阻止，需在设置页调整。
7. 不使用真实 API Key 或 SMTP 密码做自动化测试；真实发信与真实付费运行需要用户授权。

## 12. 明确不做

- 不做 Webhook、企业微信、Slack、移动推送；不做按 Watch 配置收件人。
- 不做 LLM 摘要、周报/月报聚合、附件、全文获取或邮件内附件。
- 不做邮件投递失败告警、调度器错误告警（用户未选择）；只记录日志/通知状态。
- 不自动补发迁移前历史 Run，不自动重跑失败 Run，不自动补筛来源。
- 不在数据库/UI 保存 SMTP 密码；不做多租户、RBAC、公网认证、CSRF 加固。
- 不做 per-Watch 月度配额、多币种、发票级预算对账、自动续费。
- 不自动删除 digest/通知历史，也不做保留期清理；审计记录持续保留，存储治理另立阶段。
- 不做 RECONCILE/RETRY 运行模式；不影响现有计划编辑、影响预览、Borderline 审核和导出语义。

## 13. 风险与取舍

- **预占偏保守**：排队运行的整笔剩余预算会减少可用额度；可能比真实花费更早阻止新工作。这是用户选择的“已花 + 预占”语义，设置页会展示预占。
- **金额近似**：单次 Run 在批次边界检查预算，可能超出一个批次；计划生成可能超过 $1 预留。月度上限是运营级硬保护，不承诺账单级精确。
- **至少一次投递**：崩溃窗口和人工重发可能重复邮件；固定 Message-ID 缓解，不保证绝对去重。唯一约束只保证不生成重复通知。
- **邮件可达性**：SMTP 服务器、垃圾邮件过滤和 `APP_BASE_URL` 的手机可达性不在应用控制内；本地默认链接只适合本机阅读。
- **本地页面暴露**：为手机访问把 `APP_BASE_URL` 设为局域网或隧道地址时，digest 页、审核页与导出没有身份验证，且 digest 含原始警告；不要把该地址公开分享。公网鉴权不在本阶段范围。
- **通知延迟**：依赖 Worker；Worker 离线时不会即时发信。这是现有异步架构的延续。
- **存储增长**：digest 与通知正文长期保留，不做自动清理；单用户规模下预计有限，但历史量会随运行次数增长。
- **例行邮件频率**：默认每个非取消终态 Run 都发送摘要，Watch 调度越频繁邮件越多；可在设置页关闭“每轮运行摘要邮件”，失败告警仍可在开启时独立发送。
- **BACKFILL 邮件频率**：重筛运行也会发送每轮摘要，即使没有新增；这是用户选择的“每轮告知”语义。后续如需按状态变化去重，可在独立阶段扩展。
