# ResearchFlow AI V2.0

> **外部下载者快速开始（Docker 三步）**
> 1. 安装 Docker Desktop，克隆仓库后执行 `cp .env.example .env`。
> 2. 编辑 `.env`：设置 URL-safe 的 `POSTGRES_PASSWORD`，填入自己的 `DEEPSEEK_API_KEY`（可选 `OPENALEX_API_KEY` 与 `SMTP_*`）。
> 3. 执行 `docker compose up --build`，打开 <http://127.0.0.1:8000/>，在 `/settings` 配置收件人、通知开关与月度预算。
> 详细配置、本机手动启动、Windows 一键启动与排障见下方各章节。

研究小组自用的定期学术论文追踪系统。当前版本覆盖“新建主题 → 计划草案 → Pilot → 人工批准 → 基线候选数据集 → 增量检查点与 DELTA → 自动检查计划 → Borderline 人工审核 → 多格式导出 → 检查摘要与邮件通知”的完整闭环，并支持计划编辑、计划变更影响预览、失败告警与全系统月度预算保护。摘要字段抽取、证据与全文按需属于后续阶段。

## 范围与边界

- 单用户、localhost，不做多租户、RBAC、SaaS。
- PostgreSQL 只保存元数据、候选论文、运行记录和成本；不保存、缓存或分发全文与电子文档。
- 发现源：OpenAlex、arXiv；LLM：DeepSeek OpenAI-compatible API。
- 每次增量运行有独立预算（默认 $3），基线默认 $10；单次 Run 有硬预算上限。另有全系统月度预算（默认 $30/月，可在设置页修改）。
- 每次终态 Run 生成一条站内 digest，并通过 SMTP 邮件发送本轮纳入/待审核/排除统计（即使 0 新增）；失败告警合并进同一封。可在设置页关闭每轮摘要，保留失败告警。邮件投递为至少一次，极端情况下可能重复。
- 自动发布候选快照，不阻塞人工审核；Borderline 提供人工复核表，人工结论写回实时文献库，但不改写已发布的数据集快照。
- UI 可新建主题、编辑计划、配置自动检查、生成变更影响预览，浏览计划、Run 与数据集，执行生成计划、Pilot、批准、基线与增量运行，筛选候选论文、人工审核 Borderline，并按状态导出 CSV / RIS / BibTeX。
- 每个来源查询独立保存检查点；手动“立即检查”和定时任务只处理新窗口，跳过已有结论的论文，人工结论永不自动覆盖。
- 导出只包含标题、摘要、作者、日期、期刊、DOI、arXiv、URL、筛选结论与理由等已有元数据，不包含未抽取字段或全文。
- 摘要字段抽取、证据片段、风险分级、抽样审核、按需全文尚未实现。

## 前置条件

- Python 3.12+、[uv](https://docs.astral.sh/uv/)
- PostgreSQL 16（本机安装或 Docker）
- DeepSeek API Key
- OpenAlex API Key 可选但推荐：有 Key 时使用 cursor 分页；无 Key 时连接器自动退回编号分页
- 可选：SMTP 服务器与发件地址（启用邮件通知时）。未配置 SMTP 时 digest、通知审计与预算保护仍正常工作，但不会实际发信。

## 配置

```bash
cp .env.example .env
```

编辑 `.env`：

1. 选择一个 URL-safe 的本地 `POSTGRES_PASSWORD`（不要包含 `@`、`/`、`:`、`#` 等会破坏连接串的字符）。
2. 本机直接运行 API / Worker 时，把 `DATABASE_URL` 中密码部分设为同一个值，例如：
   `postgresql+asyncpg://researchflow:<URL-safe-local-password>@localhost:5432/researchflow`
3. 填入 `DEEPSEEK_API_KEY`；可选填入 `OPENALEX_API_KEY`。
4. 如需邮件通知，填入 `SMTP_HOST`、`SMTP_FROM`，按服务器要求设置 `SMTP_PORT`、`SMTP_SECURITY`（`starttls` / `ssl` / `none`）与 `SMTP_USERNAME` / `SMTP_PASSWORD`。用户名和密码必须同时设置或同时留空。先用 `/settings` 的“发送测试邮件”验证。
5. 确认 `APP_BASE_URL` 是浏览器可访问的本机地址（默认 `http://127.0.0.1:8000`），邮件中的 digest 链接基于它生成。
6. 收件人、三个通知开关与月度预算上限在应用内 `/settings` 配置，不写入 `.env`。SMTP 密码只存在于 `.env`，设置页只显示是否已配置，不显示密码。

`.env` 已被 Git 忽略。Compose 只通过 `env_file` 把本地变量传入 API / Worker 容器，并在容器内用显式 `DATABASE_URL` 指向 `db` 服务；`.env` 不会被打进镜像。数据库密码没有提交到仓库。

## Windows 一键启动

配置好 `.env`、安装 PostgreSQL 并确保数据库已在运行后，双击项目根目录的 `start_researchflow.bat`，或使用桌面快捷方式 `ResearchFlow AI`。

启动脚本会：

1. 检查 `uv` 与 `.env`；若 `.venv` 不存在，先执行 `uv sync --extra dev`。
2. 执行 `alembic upgrade head`。
3. 若 8000 端口没有本应用，则在后台启动 API；若 Worker 未运行，则在后台启动 Worker。已在运行的 API / Worker 不会被重复启动。
4. 等待健康检查通过后打开 <http://127.0.0.1:8000/>。

API 与 Worker 的输出写在 `var/logs/`，运行中的 PID 写在 `var/run/`。启动脚本不会自动启动 PostgreSQL；数据库未运行时会提示迁移失败。双击 `stop_researchflow.bat` 停止本应用启动的 API 与 Worker。桌面快捷方式可用以下命令重建：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/create_desktop_shortcut.ps1
```

## 本机手动启动

```bash
cp .env.example .env
# 编辑 .env：POSTGRES_PASSWORD、DATABASE_URL、DEEPSEEK_API_KEY
docker compose up -d db
uv sync --extra dev
uv run alembic upgrade head
uv run uvicorn researchflow.main:app --reload --host 127.0.0.1 --port 8000
```

另开终端启动 Worker：

```bash
uv run python -m researchflow.worker
```

浏览器打开 <http://127.0.0.1:8000/>；健康检查为 <http://127.0.0.1:8000/health>；API 文档在 <http://127.0.0.1:8000/docs>。

没有 Docker 时，自行安装 PostgreSQL 16、创建数据库，并把 `.env` 的 `DATABASE_URL` 指向该本地数据库，然后执行迁移、API 与 Worker。

## Docker 启动

```bash
cp .env.example .env
# 编辑 .env：POSTGRES_PASSWORD、DEEPSEEK_API_KEY
docker compose up --build
```

服务包括 `db`、一次性 `migrate`（执行 `alembic upgrade head`）、`api` 与 `worker`。`api` 与 `worker` 在迁移成功后启动；API 只绑定 `127.0.0.1:8000`，数据库只绑定 `127.0.0.1:5432`。Compose 会用容器内的 `DATABASE_URL` 覆盖 `.env` 中面向宿主机的那一条，使容器连接到 `db`。compose 文件显式声明 `name: researchflow`，因此项目目录名包含中文时 `docker compose` 仍可正常推导项目名。

**验证说明：** 2026-12-16 已在本机 Docker 29.9.2 / Compose v5.6.1 上完成端到端验证：`docker compose build` 成功；`docker compose up -d` 后 `db` 健康、`migrate` 退出码 0 并升级到 `0003 (head)`、`api` 与 `worker` 正常启动（Worker 日志出现 `worker started` 与 `scheduler started`）；`/health`、`/`、`/settings`、`/notifications` 与 `/api/v1/watches` 均正常返回；构建出的镜像不包含 `.env`。验证时本机 5432 已被其他容器占用，临时用 override 把 `db` 的宿主机端口映射到 55432（未改动默认配置）；验证后已执行 `docker compose down -v` 清理。验证依赖镜像拉取，本次通过本机可用的镜像源拉取基础镜像后完成构建，未验证从公共 Docker Hub 直接拉取的网络路径。

## 用 API 创建 Watch（可选）

日常使用可直接在 UI 新建主题。需要脚本化时，也可以调用 API：

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/watches \
  -H "Content-Type: application/json" \
  -d '{"name":"Agent memory","question":"How do agents remember?","sources":["openalex","arxiv"],"time_range":{"from":"2024-01-01"}}'
```

响应中的 `id` 用于后续页面与 API。

## UI 使用流程

1. 在 `/` 点击“新建主题”，填写研究问题、来源、时间范围、自动检查计划与预算。新主题为 `DRAFT`，不会立即检索。
2. 打开主题页，点击“生成新计划”。这会创建异步任务，需要 Worker 运行。
3. Worker 完成后刷新页面，检查计划、Compiler 验证错误与 Pilot 按钮。
4. 点击“运行 Pilot”；Pilot 不调用 LLM，用真实来源抽样并给出预计筛选批次/成本/时长。Pilot 成功后计划仍为 `VALIDATED`。
5. 首次建库点击“批准并激活”；已有文献库时，页面会要求先生成影响预览（见下节），再选择应用方式。批准是同步请求，成功后计划被激活。`DRAFT` / `PILOT_READY` 的 Watch 变为 `ACTIVE`，`PAUSED` 的 Watch 保持 `PAUSED`，`ARCHIVED` 的 Watch 会被拒绝。Pilot 未成功时后端拒绝批准。
6. 点击“运行基线”首次建立候选库。这是异步任务，需要 Worker；完成后刷新页面。
7. 后续点击“立即检查新论文”执行一次增量检查，或等待自动检查计划。增量只处理检查点之后的新窗口，跳过已有结论的论文。
8. 查看 `/runs/{id}`（阶段、逐源状态、模型原始筛选计数、已知跳过数、警告）、`/datasets/{id}`（计数、DOI/arXiv、元数据快照）与 `/watches/{id}/papers`（按状态与标题筛选）。
9. 打开 `/watches/{id}/review` 人工审核 Borderline 论文，填写可选备注后点击“纳入”或“排除”。
10. 在主题页或候选论文页按当前状态导出 CSV / RIS / BibTeX；候选论文页会保留当前状态与标题筛选，并导出全部匹配记录。
11. 打开 `/settings` 配置月度预算上限、邮件收件人与通知开关；SMTP 配置状态只读展示，可发送测试邮件（60 秒冷却）。
12. 打开 `/notifications` 查看最近 100 条通知；`FAILED` / `SKIPPED` 可重发。邮件投递失败不会影响 Run、数据集发布或导出。
13. 每次终态 Run 都会在站内生成 digest；非取消的运行默认发送每轮摘要邮件（含纳入/待审核/排除计数）。从主题页 Run 表格的“摘要”或 Run 详情页的“查看本次摘要”进入。取消 Run 会生成 digest，但不发送运行邮件。

生成计划、AI 辅助填写、Pilot、基线运行和增量运行都只入队，需要 Worker 在线；处理完成后刷新页面。批准、查询、预览、人工审核与导出是同步操作。

Dataset 是 `CANDIDATE` 类型，只有纳入论文的元数据，`extraction_status=DEFERRED`，没有字段或证据。没有纳入论文时不创建空数据集，Watch 指针保持原值。人工审核不会改写历史数据集快照；后续增量发布会生成包含实时文献库的新版本，人工结论会被保留。

### 计划编辑与变更影响预览

- 主题页的“编辑计划”会从最新版本创建一个新计划版本；原版本不被修改。编辑当前生效计划时，旧计划继续生效，直到新版本重新通过 Pilot 并被批准。
- 已有文献库时，新计划必须先点击“生成影响预览”。预览统计当前文献库总数、自动结论数、人工结论数、可重筛数量、受保护的人工结论数，以及预计筛选批次、成本与时长。
- 预览有效期为 24 小时；文献库结论发生变化后预览失效，必须重新生成。批准时后端会再次核对实时计数与预览一致。
- 三种应用方式：
  - **仅影响未来检查**：现有文献库不变，不重筛；检查点从当前边界重新开始。
  - **重筛现有自动结论**：创建一个 `BACKFILL` 筛选运行，只重筛非人工结论；人工结论永不覆盖。
  - **重建基线**：按新计划完整重建候选集；人工审核结论仍受保护。
- 已有运行未结束时禁止批准带数据集的计划变更。重筛预算读取 `budget.rescreen_usd`，缺失时默认 $10；重建基线读取 `budget.baseline_usd`。

### AI 辅助填写计划

- 最新计划版本的“编辑计划”页新增“AI 辅助填写”。只需填写研究问题描述（最多 6000 字符，默认带入主题的研究问题与描述），点击“AI 生成并填入”。
- 提交后会创建下一个计划版本并入队 `generate_plan`，页面会自动轮询生成状态；Worker 完成后自动刷新，把主题、摘要、概念、起止日期、逐源查询、纳排标准与字段 JSON 填入普通编辑表单，仍可手动修改后保存为再下一个版本。
- 生成使用 DeepSeek，计入 `model_calls` 与月度预算；预算不足时返回 409 并保留当前计划。描述为空或超过 6000 字符返回 422；生成失败会在页面显示失败原因并允许重试。
- 生成期间原生效计划继续有效；新版本仍需 Pilot 与批准。Worker 未运行时页面会一直显示“AI 正在生成计划”。

### 自动检查与增量检查点

- 主题页“检查计划”可设置每日、每周或每月检查，时区固定为 `Asia/Shanghai`；周一至周日使用 `MON..SUN`，每月日期使用 `1..31`（超出当月天数时取月末）。
- 定时任务在 Worker 内运行（`SCHEDULER_ENABLED=true`，默认开启）。默认错过 15 分钟即跳过本次；开启“补跑最近一次”后，会在下一次调度时补跑最近一次应执行的时间。每次检查按“主题 + 应执行时间”幂等，不会重复创建运行。
- 自动任务只执行 `DELTA`，且只处理 `ACTIVE` 主题；计划未批准、无活动 Schema 或已有运行进行中时跳过本次。
- 每个来源查询按“查询 + 时间范围”保存独立高水位检查点。增量窗口从“高水位 − `DELTA_OVERLAP_DAYS`（默认 14 天）”到“今天 − `DELTA_SOURCE_LAG_DAYS`（默认 2 天）”。
- `DELTA` 只筛选新论文或此前 `PENDING` / `FAILED` 的论文，跳过已有自动或人工结论的论文，并把跳过数记录为“已知跳过”。人工结论永不被自动覆盖。
- `DELTA` 发布的是实时文献库的累积快照；`BASELINE` 发布的是本次运行范围内的快照。增量没有新增纳入论文时保留当前数据集并写入警告。

### Digest、通知与月度预算

- 迁移后完成的每个终态 Run（`COMPLETED`、`COMPLETED_WITH_WARNINGS`、`FAILED`、`CANCELLED`）生成恰好一条 digest。迁移前的历史 Run 不补发。digest 页面展示本次计数、纳入/待审核论文全部条目、逐来源状态、覆盖缺口、全部警告和生成时的预算快照。
- 每个非取消终态 Run（包括 0 新增）都创建运行邮件，邮件含纳入/待审核/排除计数；取消的运行只生成站内 digest。关闭“每轮运行摘要邮件”后，只有应告警的 Run 创建通知。每个 Run 最多创建一条运行摘要通知，失败告警与摘要合并。
- 失败告警覆盖 Run 失败、来源失败/跳过/未配置、分页未完成、筛选批次失败和单次 Run 预算耗尽。SMTP 投递失败与调度器自身错误不会额外生成告警。
- 全局收件人最多 20 个。`PENDING` 表示待发送，`SENDING` 表示发送中，`SENT` 表示已发送，`FAILED` 表示重试耗尽，`SKIPPED` 表示按配置跳过。SMTP 未配置、无收件人或相关开关关闭时，通知仍留档但标记为 `SKIPPED`。
- 月度预算是全系统一个上限，按 `Asia/Shanghai` 自然月计算：已花 + 预占。预占包含未终态 Run 的剩余预算和待执行计划生成的固定预留（`PLAN_GENERATION_RESERVE_USD`）。达到上限后阻止新的付费计划生成、手动/定时 Run，以及会产生费用的计划批准；0 预算 Run 与 `FUTURE_ONLY` 批准仍可用，已排队/运行中的工作继续。
- 默认启用、默认上限 $30.00；迁移后若当前占用已超过上限，新的付费工作会被阻止，直到在设置页调整。预算达到 80% / 100% 时发送阈值告警（若已启用）；100% 时不会同时补发 80% 告警。
- 通知采用数据库 outbox + Worker 队列，至少一次投递；Message-ID 对同一通知稳定，但 SMTP 重试或崩溃恢复后仍可能出现重复邮件。

## Borderline 审核与导出

- Borderline 审核会把实时 `watch_papers.inclusion_status` 更新为 `INCLUDED` 或 `EXCLUDED`，将 `decision_source` 标记为 `HUMAN`，并追加一条 `screening_decisions` 人工审核记录（含备注）。后续自动筛选不会覆盖人工结论。
- 已发布 `dataset_versions` 的计数与 manifest 是不可变快照；人工审核不会改写历史版本。主题页与导出使用实时状态，因此审核后的数量可能与最近一次数据集的快照计数不同。
- 导出接口为 `GET /api/v1/watches/{id}/papers/export?status=INCLUDED&format=ris`。`status` 支持 `ALL`、`INCLUDED`、`BORDERLINE`、`EXCLUDED`、`PENDING`、`FAILED`；`format` 支持 `csv`、`ris`、`bibtex`；可附加 `q` 按标题过滤。导出不受候选论文页面 200 条上限限制。
- RIS 是 EndNote 的首选格式：在 EndNote 中选择 File → Import → File，Import Option 选 `Reference Manager (RIS)`，选择下载的 `.ris` 文件即可。CSV 使用带 UTF-8 BOM 的表头格式，适合 Excel 或 EndNote 的表格导入映射；BibTeX 适合 Zotero/LaTeX 或 EndNote 的 BibTeX 导入过滤器。
- 导出的 `N1`/`note` 会包含 ResearchFlow 状态、自动判断理由、人工备注与来源。CSV 额外包含稳定的 Paper ID 与 Watch Paper ID，便于回溯。

基线检索会把 `BASELINE_CANDIDATE_CAP` 平均分配给计划中的已配置来源，每个来源最多取自己的配额；例如 cap=600 且配置 OpenAlex 与 arXiv 时，各最多 300 篇。配额为 0 的来源会留下 `SKIPPED` 逐源记录与 `SOURCE_SKIPPED` 警告；来源首次检索失败不会自动重试，会留下 `FAILED` / `PARTIAL` 记录、`SOURCE_SEARCH_FAILED` 警告和包含错误、配额与 `retried=false` 的覆盖缺口说明，然后继续检索后续来源。

## 测试

单元测试不访问网络、不调用真实 LLM：

```bash
uv run pytest tests/unit -q
```

数据库集成测试需要一个本地专用测试库。测试 fixture 会 `drop_all` / `create_all`，不要指向生产库。使用本地 trust-auth（无密码）示例：

```bash
export TEST_DATABASE_URL="postgresql+asyncpg://postgres@localhost:5432/researchflow_test"
uv run pytest -q
```

`TEST_DATABASE_URL` 未设置时数据库测试会跳过；该 URL 仅用于本机测试。自动化测试使用 FakeConnector、FakeGateway 与 FakeEmailSender，覆盖 Watch → Plan → Pilot → Approve → Baseline/DELTA Run → Candidate Dataset、检查点与已知跳过、定时调度、新建主题与计划编辑 UI、研究问题描述驱动的计划生成与 AI 辅助填写 UI（异步轮询、失败重试、预算阻止）、影响预览与三种应用方式、人工结论保护、CSV/RIS/BibTeX 格式、状态/标题筛选、Borderline 审核写回与审核后导出，以及 digest 内容、每轮摘要（含 0 新增）、邮件渲染安全、通知状态机、月度预算阻止、阈值告警和设置/通知/摘要页面。真实 DeepSeek、OpenAlex 与 arXiv 已用于本地手工验收，但不属于自动化测试；SMTP 需在配置后由用户通过设置页“发送测试邮件”验证，未纳入自动化测试。

评估筛选质量：

```bash
uv run python scripts/eval_screening.py path/to/gold.json
```

`gold.json` 格式：`{"gold": {"paper_id": true}, "predicted": {"paper_id": true}}`。

## 成本与预算

DeepSeek 官方价格（USD / 1M tokens，非高峰 / 高峰）：

| 模型 | 缓存命中 | 未命中 | 输出 |
| --- | --- | --- | --- |
| `deepseek-flash` | $0.003 / $0.006 | $0.15 / $0.30 | $0.60 / $1.20 |
| `deepseek-v4-pro` | $0.022 / $0.044 | $0.66 / $1.32 | $1.98 / $3.96 |

高峰为 UTC 周一至周五 01:00–04:00 与 06:00–10:00。

LLM 只在计划生成与 `BASELINE` / `DELTA` / 重筛 `BACKFILL` 的筛选中调用；Pilot 不调用 LLM。实际成本写入 `model_calls` 与 `runs.actual_cost_usd`。Run 的 `budget_limit_usd` 是硬上限：达到上限后不再发起新的筛选批次。

新建基线 Run 时，若请求未提供 `budget_limit_usd`，服务端使用已锁定 Watch 的 `budget.baseline_usd`；该键缺失时默认 `$10.00`。增量运行按 `budget.delta_usd`、`budget.weekly_usd` 的顺序取值，缺失时默认 $3。`POST /api/v1/watches/{id}/runs` 的 `budget_limit_usd` 显式覆盖 Watch 默认值。负数或非有限的预算会被拒绝，且不会创建 Run。计划变更产生的重筛与重建基线运行分别使用 `rescreen_usd` / `baseline_usd`。

月度预算在同一自然月内全系统共享；设置页展示月份、已花、预占、占用、可用与上限。`spent` 读取本月 `model_calls` 的实际成本，`reserved` 是未终态 Run 剩余预算与待执行计划生成预留之和。预算告警邮件反映创建通知时的金额，不随后续消费改写。达到 100% 后新的付费工作会被阻止，但不会取消已开始或已排队的工作。

## 故障排查

- `WATCH_NOT_ACTIVE`：先批准计划，再创建基线或增量 Run。
- `RUN_IN_PROGRESS`：同一 Watch 同时只允许一个非终态 Run；计划变更也要等当前运行结束。
- `PILOT_REQUIRED`：Pilot 未成功，批准被拒绝。
- `PLAN_NOT_VALIDATED`：查看计划验证错误，修正或重新生成计划。
- 计划生成报 `DeepSeek returned empty content` 或 `Invalid JSON ... EOF` / `output was truncated`：通常是 thinking token 与 JSON 输出共用上限导致截断。当前计划生成预留 16,000 output tokens；升级后重新点击“AI 生成并填入”即可重试。仍失败时可缩短研究问题描述，并确认 DeepSeek 服务正常。已付费但格式无效的响应也会写入 `model_calls`。
- `DELTA_REQUIRES_BASELINE`：尚未建立基线库或检查点，先运行一次基线。
- `IMPACT_PREVIEW_REQUIRED` / `IMPACT_PREVIEW_STALE`：已有文献库时必须先生成影响预览；预览过期或实时计数已变化时需重新生成。
- `ACTIVE_PLAN_CANNOT_BE_EDITED`：API 直接编辑当前生效计划会被拒绝；请通过 UI 创建新版本（UI 使用显式允许模式）。
- `INVALID_BUDGET`：计划变更后续运行的预算非法；检查 Watch 的 `rescreen_usd` / `baseline_usd`。
- `WATCH_ARCHIVED`：已归档主题不再接受计划、Pilot、批准或运行操作。
- 自动检查未触发：确认 Worker 正在运行、`SCHEDULER_ENABLED` 未关闭、主题为 `ACTIVE` 且检查计划有效；默认错过超过 15 分钟需开启补跑。也可用“立即检查新论文”手动触发。
- Worker 未消费任务：确认 `uv run python -m researchflow.worker` 正在运行，且其 `DATABASE_URL` 与 API 一致。使用一键启动时先查看 `var/logs/worker.err.log`。
- Worker 崩溃后：任务租约过期且没有存活 Worker 时，Worker 的持续扫描会把该 Run 标记为 `FAILED`，写入 `RUN_FAILED` 警告，并将仍在运行的状态与来源标记为失败；之后可重新运行基线或增量。当前版本不会续跑已付费的筛选批次。
- 一键启动失败：查看 `var/logs/migrate.err.log`、`api.err.log`、`worker.err.log`；确认 PostgreSQL 已启动，且没有其他程序占用 8000 端口。
- 数据库连接失败：确认 PostgreSQL 已启动、`DATABASE_URL` 正确、迁移已执行。
- OpenAlex/arXiv 限流：查看 Run 的警告与 `source_call_logs`；不要提高并发，arXiv 保持 3 秒单连接限制。
- 审核接口提示 `PAPER_NOT_BORDERLINE`：只有当前仍为 BORDERLINE 的论文可以审核；已人工判定或已被自动筛选改状态的论文不会出现在待审核表里。
- 导出没有包含刚审核的论文：确认选择了对应状态（Included / Excluded），并刷新候选论文页；导出读取实时状态，不读取旧数据集快照。
- 没有收到例行摘要邮件：确认 Worker 正在运行、`/settings` 中 SMTP 显示“已配置”、至少有一个收件人，且“每轮运行摘要邮件”或“失败告警”开关开启；再到 `/notifications` 查看状态与跳过原因。
- 测试邮件失败：检查 `SMTP_HOST`、`SMTP_PORT`、`SMTP_SECURITY`、账号密码（部分邮箱需要应用专用密码）与网络；设置页会显示受控错误提示，不会显示密码。
- 通知显示 `SMTP_NOT_CONFIGURED` / `NO_RECIPIENTS` / `ALERTS_DISABLED`：补齐 `.env` SMTP 配置、在设置页添加收件人、开启对应开关后，可在 `/notifications` 手动重发。
- 新建运行或计划被 `MONTHLY_BUDGET_EXHAUSTED` 拒绝：到 `/settings` 查看本月已花与预占，调整上限或等待未结束运行完成；该限制不会取消已排队/运行中的工作。
- 重复收到同一通知：邮件投递是至少一次语义；同一 `Message-ID` 的重试在客户端也可能显示为重复。

## 后续阶段

1. 摘要字段抽取、证据片段、规则/LLM 复核、风险分级、抽样审核、gold set 评测，以及导出字段扩展。
2. RETRY 策略与未审核项结转。
3. 按需全文、RECONCILE、SSRF/密钥加固和运维。
