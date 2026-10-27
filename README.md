# ResearchFlow AI V2.0 — Phase 0–1

研究小组自用的定期学术论文追踪系统。本阶段交付“发现 → 计划草案 → Pilot → 人工批准 → 基线候选数据集”的完整闭环。字段抽取、人工审核、周更、全文按需和导出属于 Phase 2–4。

## 范围与边界

- 单用户、localhost，不做多租户、RBAC、SaaS。
- PostgreSQL 只保存元数据、候选论文、运行记录和成本；不保存、缓存或分发全文与电子文档。
- 发现源：OpenAlex、arXiv；LLM：DeepSeek OpenAI-compatible API。
- 自动发布候选快照，不阻塞人工审核；Phase 0–1 不产生审核项。
- 每周预算默认 $3–10；单次 Run 有硬预算上限。
- UI 是面向浏览与操作的最小界面：可浏览主题、计划、Run 与数据集，并执行生成计划、Pilot、批准和基线运行；Phase 0–1 没有 Watch 创建表单，Watch 通过 API 创建。
- Phase 2–4 的字段抽取、证据、审核、增量周更、调度与导出尚未实现。

## 前置条件

- Python 3.12+、[uv](https://docs.astral.sh/uv/)
- PostgreSQL 16（本机安装或 Docker）
- DeepSeek API Key
- OpenAlex API Key 可选但推荐：有 Key 时使用 cursor 分页；无 Key 时连接器自动退回编号分页

## 配置

```bash
cp .env.example .env
```

编辑 `.env`：

1. 选择一个 URL-safe 的本地 `POSTGRES_PASSWORD`（不要包含 `@`、`/`、`:`、`#` 等会破坏连接串的字符）。
2. 本机直接运行 API / Worker 时，把 `DATABASE_URL` 中密码部分设为同一个值，例如：
   `postgresql+asyncpg://researchflow:<URL-safe-local-password>@localhost:5432/researchflow`
3. 填入 `DEEPSEEK_API_KEY`；可选填入 `OPENALEX_API_KEY`。

`.env` 已被 Git 忽略。Compose 只通过 `env_file` 把本地变量传入 API / Worker 容器，并在容器内用显式 `DATABASE_URL` 指向 `db` 服务；`.env` 不会被打进镜像。数据库密码没有提交到仓库。

## 本机启动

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

服务包括 `db`、一次性 `migrate`（执行 `alembic upgrade head`）、`api` 与 `worker`。`api` 与 `worker` 在迁移成功后启动；API 只绑定 `127.0.0.1:8000`，数据库只绑定 `127.0.0.1:5432`。Compose 会用容器内的 `DATABASE_URL` 覆盖 `.env` 中面向宿主机的那一条，使容器连接到 `db`。

**验证说明：** 当前实现环境未安装 Docker。`Dockerfile`、`.dockerignore` 和 `docker-compose.yml` 已做静态检查，但本环境没有执行镜像构建或 `docker compose up --build`，不能报告这些文件已经端到端运行验证。

## 用 API 创建 Watch

Phase 0–1 不提供 Watch 创建 UI。先创建主题：

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/watches \
  -H "Content-Type: application/json" \
  -d '{"name":"Agent memory","question":"How do agents remember?","sources":["openalex","arxiv"],"time_range":{"from":"2024-01-01"}}'
```

响应中的 `id` 用于后续页面与 API。

## UI 使用流程

1. 在 `/` 查看所有主题；主题通过上面的 API 创建。
2. 打开 `/watches/{id}`，点击“生成新计划”。这会创建异步任务，需要 Worker 运行。
3. Worker 完成后刷新页面，检查计划、Compiler 验证错误与 Pilot 按钮。
4. 点击“运行 Pilot”；Pilot 不调用 LLM，用真实来源抽样并给出预计筛选批次/成本/时长。Pilot 成功后计划仍为 `VALIDATED`。
5. 点击“批准并激活”；批准是同步请求，成功后计划被激活。`DRAFT` / `PILOT_READY` 的 Watch 变为 `ACTIVE`，`PAUSED` 的 Watch 保持 `PAUSED`，`ARCHIVED` 的 Watch 会被拒绝。Pilot 未成功时后端拒绝批准。
6. 点击“运行基线”。这是异步任务，需要 Worker；完成后刷新页面。
7. 查看 `/runs/{id}`（阶段、逐源状态、模型原始筛选计数、警告）、`/datasets/{id}`（计数、DOI/arXiv、元数据快照）与 `/watches/{id}/papers`（按状态与标题筛选）。

生成计划、Pilot 和基线运行都只入队，需要 Worker 在线；处理完成后刷新页面。批准与查询是同步操作。

Phase 0–1 的 Dataset 是 `CANDIDATE` 类型，只有纳入论文的元数据，`extraction_status=DEFERRED`，没有字段、证据或审核项。Run 因而有合法终态；Phase 2 可以在同一数据集上补充字段，而不改变产品闭环。没有纳入论文时不创建空数据集，Watch 指针保持原值。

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

`TEST_DATABASE_URL` 未设置时数据库测试会跳过；该 URL 仅用于本机测试。测试使用 FakeConnector 与 FakeGateway，端到端测试覆盖 Watch → Plan → Pilot → Approve → Baseline Run → Candidate Dataset → UI/论文 API。本实现环境未执行真实 DeepSeek、OpenAlex 或 arXiv 在线调用，不能报告 live provider 已端到端验证。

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

Phase 0–1 只在计划生成与基线筛选中调用 LLM；Pilot 不调用 LLM。实际成本写入 `model_calls` 与 `runs.actual_cost_usd`。Run 的 `budget_limit_usd` 是硬上限：达到上限后不再发起新的筛选批次。

手工创建基线 Run 时，若请求未提供 `budget_limit_usd`，服务端使用已锁定 Watch 的 `budget.baseline_usd`；该键缺失时默认 `$10.00`。`POST /api/v1/watches/{id}/runs` 的 `budget_limit_usd` 显式覆盖 Watch 默认值。负数或非有限的预算会被拒绝，且不会创建 Run。

## 故障排查

- `WATCH_NOT_ACTIVE`：先批准计划，再创建基线 Run。
- `RUN_IN_PROGRESS`：同一 Watch 同时只允许一个非终态 Run。
- `PILOT_REQUIRED`：Pilot 未成功，批准被拒绝。
- `PLAN_NOT_VALIDATED`：查看计划验证错误，修正或重新生成计划。
- `WATCH_ARCHIVED`：已归档主题不再接受计划、Pilot、批准或运行操作。
- Worker 未消费任务：确认 `uv run python -m researchflow.worker` 正在运行，且其 `DATABASE_URL` 与 API 一致。
- Worker 崩溃后：任务租约过期且没有存活 Worker 时，Worker 的持续扫描会把该 Run 标记为 `FAILED`，写入 `RUN_FAILED` 警告，并将仍在运行的状态与来源标记为失败；之后可重新运行基线。Phase 0–1 不会续跑已付费的筛选批次。
- 数据库连接失败：确认 PostgreSQL 已启动、`DATABASE_URL` 正确、迁移已执行。
- OpenAlex/arXiv 限流：查看 Run 的警告与 `source_call_logs`；不要提高并发，arXiv 保持 3 秒单连接限制。

## 后续阶段

1. Phase 2：摘要字段抽取、证据片段、规则/LLM 复核、风险分级、抽样审核、审核 UI、CSV/JSON 导出、gold set 评测。
2. Phase 3：增量周更、digest、checkpoint、调度、RETRY、未审核项结转。
3. Phase 4：按需全文、RECONCILE、BACKFILL、SSRF/密钥加固和运维。
