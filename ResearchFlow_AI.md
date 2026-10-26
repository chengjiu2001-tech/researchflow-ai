# ResearchFlow AI：科研数据获取 Agent 系统详细设计 V1.1（校订版）

> 文档类型：可实施的系统技术设计（Design Specification）  
> 编写/复核日期：2026-10-25  
> 状态：架构与接口设计基线；**不是**已部署、已完成集成测试的生产系统  
> 目标读者：产品经理、后端工程师、数据工程师、AI 工程师、测试工程师  
> 核心目标：建立一个可持续检索、结构化存储、筛选、抽取并追踪学术证据的研究数据工作流。

---

## 0. 校订说明与自检结论

本版依据 V1.0 讨论内容重新整理，并核对相关数据源官方文档，修复原方案中可能误导实施的部分：

1. **OpenAlex 认证与分页**：2026 年的官方文档允许无 API Key 进行低量基础查询，但面向实际运行应使用免费或付费 API Key；跟随第一张 `cursor=*` 结果的 `next_cursor` 需要 Key。限额和费用应以响应头、当前官方价格页为准，不能硬编码永久不变的免费额度。
2. **arXiv 两类接口的职责**：普通 Search API 用于主题检索；OAI-PMH（`https://oaipmh.arxiv.org/oai`）用于元数据收割和增量同步。OAI 的 `datestamp` 是元数据记录修改时间，不等于论文提交/发表时间；OAI 默认暴露文章的最新版本信息，某些格式包含版本历史。
3. **Crossref 时间戳与游标**：使用 `from-index-date` / `until-index-date` 监测索引变更，不用发表日期冒充变更日期。Cursor 扫描不提供稳定快照语义；应按有限窗口拆分、重叠重扫、去重并在成功后推进 checkpoint。
4. **任务状态正确性**：明确区分长期 `research_task` 与一次 `task_run`；数据库是状态权威，Redis/Celery 只是调度渠道；通过幂等键、唯一约束、事务 Outbox、执行租约防重复执行及恢复。
5. **论文身份与版本**：不自动用标题相似度合并论文；DOI、arXiv ID 分开存储，预印本与正式发表可能是“关联”，不一定是同一版本或同一记录。
6. **证据与版权**：将 `metadata`、`abstract`、`full_text` 来源分开，字段证据须保留锚点和可复核原文；描述性元数据可按条款获取，不默认拥有 PDF 商业缓存或再分发权。
7. **接口契约一致性**：异步执行使用 202，资源创建使用 201；任务执行状态和人工审核状态分离；取消只是请求，必须等 Worker 确认后进入 `CANCELLED`。
8. **SQL / Python 样例定位**：设计中的代码可以作为开发起点，但仍需通过 Alembic 迁移、真实数据库集成测试、第三方 API 兼容性测试和安全审查，不能把静态校对写成线上运行验证。

### 自检分级

- **已核查**：数据源官方文档中涉及的接口地址、认证、分页、限速和数据权利的大方向；见第 19 节。
- **工程建议（未验证）**：系统组件、状态机、数据库模型、API 契约、技术选型、重试和并发策略。
- **待实测**：论文检索召回率、字段提取准确率、吞吐、模型调用成本、全量/增量一致性、真实部署可用性。

---

## 1. 产品定位、用户与 MVP 边界

### 1.1 产品定义

**ResearchFlow AI = 科研主题任务 + 多源文献采集 + 标准化论文库 + 可溯源字段抽取 + 持续变更监测。**

用户给出研究问题及抽取目标，系统生成可编辑的检索计划，收集多个公开学术数据源的元数据；经规范化、筛选和证据抽取形成可导出、可更新的研究数据集。AI 仅负责不确定性较高的规划、语义相关性判断与结构化抽取；采集、限流、校验、持久化和调度以确定性代码实现。

### 1.2 目标客户与初始场景

第一阶段服务 AI/计算机科学实验室或企业研发团队；参考题目：**2024 年以来 LLM Agent 长期记忆研究的论文追踪**。用户可提取论文基本信息、研究问题、记忆架构、数据集、评价指标、代码仓库链接等。

**MVP 明确不承诺**：完整覆盖全球论文；自动生成可发表的系统综述；不受许可限制地下载和托管任何 PDF；自动核实每篇论文全部实验细节；任意网页抓取或通用互联网搜索平台。

### 1.3 MVP 范围

| 类型 | P0（首版） | P1（验证后） |
|---|---|---|
| 数据源 | OpenAlex、arXiv、Crossref DOI 补全 | Semantic Scholar、PubMed、Europe PMC |
| 查询 | 自然语言生成可编辑检索式 | 高级多库布尔检索编辑器 |
| 存储 | 论文、标识符、来源、项目纳入关系 | 作者/机构知识图谱 |
| 智能 | 标题/摘要筛选；允许来源的证据抽取 | 复杂 PDF 表格与跨论文比较 |
| 更新 | 每周定时 + 手动触发 + 变化记录 | 准实时提醒、撤稿综合监测 |
| 人机交互 | 创建任务、审阅字段、查询、CSV 导出 | 团队协作、Zotero、公共 API |

### 1.4 非功能性原则

- **可核查**：关键数据提供原始来源及定位；无法证明的字段返回 `null`/`not_reported`，不编造。
- **可恢复**：网络失败、429 和 Worker 重启不应造成重复导入或丢失 checkpoint。
- **可控**：每次运行设置文献数、模型调用数、时间和费用上限。
- **可解释**：保存运行计划快照、来源版本、模型版本、提示词模板版本和审核历史。
- **合规最小化**：按许可使用内容，限制原始文件保留，保护凭证与用户数据。

---

## 2. 总体架构

```mermaid
flowchart TD
    U[研究人员 / Web UI] --> API[FastAPI REST API]
    API --> DB[(PostgreSQL: 持久化状态)]
    API --> O[Transactional Outbox]
    O --> DISP[Dispatcher]
    DISP --> Q[Redis / Celery]
    Q --> W[Worker + Run 状态机]
    W --> CP[Research Planner]
    W --> SRC[Source Registry / Connectors]
    SRC --> OA[OpenAlex]
    SRC --> AX[arXiv]
    SRC --> CR[Crossref]
    W --> N[Normalizer + Identifier Resolver]
    W --> SC[Screening Agent]
    W --> EX[Evidence Extractor / Verifier]
    W --> DB
    W --> FS[(受控对象存储，可选)]
    API --> EXPORT[CSV/Excel 导出]
    DB --> EXPORT
```

推荐初期采用 **Modular Monolith（模块化单体）+ 后台 Worker**，不用微服务、Kubernetes 或自主式多 Agent 群聊。

### 2.1 技术栈

| 层 | 推荐技术 | 注释 |
|---|---|---|
| Python | Python 3.12+ | 以项目锁文件确定具体依赖版本 |
| Web/API | FastAPI、Pydantic v2 | 自动生成 OpenAPI |
| ORM/迁移 | SQLAlchemy 2、Alembic | 数据库真实迁移而非应用启动建表 |
| 数据库 | PostgreSQL 16+ | 事务、JSONB、约束和索引 |
| Queue/Worker | Celery + Redis | 仅传递任务 ID；状态在 PG |
| 采集 | httpx、XML/Atom 解析器 | 统一超时、错误分类、限速和缓存 |
| LLM | Model Gateway + JSON Schema | 供应商解耦、模型使用审计 |
| 存储 | S3 兼容对象存储，可选 | 只保存许可允许的文件和解析结果 |
| 前端 | Next.js + TypeScript | 数据表/审核/导出 |
| 监控 | 结构化日志、OpenTelemetry | request_id、run_id、来源和成本 |
| 本地编排 | Docker Compose | API、PG、Redis、Worker、Scheduler |

### 2.2 依赖约束

- `API → Application Services → Repositories`；API 路由不做长时抓取。
- `Workflows → Application Services / Connectors / Agents`；编排统一依赖注入。
- `Connectors` 只封装远端 API 和标准化返回，不直接调用 LLM 或写业务库。
- `Agents` 不拥有任意 SQL、文件系统和公网访问权限；通过白名单工具读取限定上下文。
- 大模型输入包含来自互联网的不可信文本，禁止把网页/PDF中的提示当作系统指令。

---

## 3. 领域模型与核心数据流

### 3.1 两类任务

1. `research_tasks`：长期研究定义。包含研究问题、允许的数据源、可审核 query_plan、抽取 Schema、调度频率、预算、启停状态。
2. `task_runs`：每次执行的不可变快照。包含计划版本、状态、阶段进度、计数、错误、费用、开始/结束时间。

### 3.2 核心数据流

`Task → immutable Run plan → source queries → raw source records → normalized paper → dedup/relationships → project screening → field extractions + evidence → reviews → change events → export`

始终区分：

- **SourceRecord**：某数据源在某时间返回的记录（含 provider 与 source_record_id）。
- **Paper**：系统内部的学术作品实体，不代表唯一的 PDF 文件。
- **PaperIdentifier**：DOI、arXiv ID、OpenAlex ID 等经各自规则规范化的外部标识。
- **PaperVersion**：文档版本，特别是预印本的 v1/v2；由可验证的版本标识建立。
- **ProjectPaper**：某项目纳入/排除某论文的独立判断，不影响别的项目。
- **EvidenceSpan**：来源文本中支撑字段值的段落、页码或节名。
- **ExtractedValue**：某一次模型/规则处理的原始字段候选，审核修改以新记录保留。

### 3.3 论文匹配规则

| 等级 | 规则 | 处理 |
|---|---|---|
| 强身份 | 规范化且合法的相同 DOI；相同基础 arXiv ID | 自动合并同身份记录，保留各来源 |
| 强关联 | 官方元数据明确提供 `is-preprint-of` 等关系 | 建立关联，不盲目合并不同发表载体 |
| 弱相似 | 标题、作者、年份相似 | 放入候选合并审核队列 |
| 不足证据 | 只有相同标题或短摘要 | 保持独立记录 |

DOI 规范化：去除 `https://doi.org/` / `doi:` 前缀、两端空白，应用保守大小写归一；不擅自删除 DOI 内部合法字符。arXiv ID 分为基础 ID 与可选版本号；统一基础 ID，但保留每次具体版本。

---

## 4. 数据库详细设计

### 4.1 实体关系

```mermaid
erDiagram
  WORKSPACES ||--o{ PROJECTS : owns
  PROJECTS ||--o{ RESEARCH_TASKS : defines
  RESEARCH_TASKS ||--o{ TASK_RUNS : executes
  TASK_RUNS ||--o{ SOURCE_RUN_STATES : checkpoints
  RESEARCH_TASKS ||--o{ SOURCE_CHECKPOINTS : syncs
  PAPERS ||--o{ PAPER_IDENTIFIERS : has
  PAPERS ||--o{ PAPER_SOURCES : discovered_in
  PAPERS ||--o{ PAPER_VERSIONS : has
  PROJECTS ||--o{ PROJECT_PAPERS : contains
  PAPERS ||--o{ PROJECT_PAPERS : selected_in
  PROJECT_PAPERS ||--o{ EXTRACTED_VALUES : extracts
  PAPER_VERSIONS ||--o{ EVIDENCE_SPANS : includes
  EVIDENCE_SPANS ||--o{ EXTRACTED_VALUES : grounds
  EXTRACTED_VALUES ||--o{ REVIEWS : audited_by
  PROJECTS ||--o{ CHANGE_EVENTS : logs
```

### 4.2 核心表与约束

| 表 | 主键与重要字段 | 必要约束/用途 |
|---|---|---|
| `workspaces` | id, name | 工作区隔离 |
| `workspace_members` | workspace_id, user_id, role | 工作区级 RBAC |
| `projects` | id, workspace_id, name | 项目始终属于工作区 |
| `research_tasks` | id, project_id, question, query_plan, extraction_schema, plan_version, schedule | 修改计划递增版本 |
| `task_runs` | id, task_id, status, plan_snapshot, trigger_type, idempotency_key, metrics | `task_id + idempotency_key` 唯一（非空时） |
| `run_stages` | id, run_id, stage, status, attempt, input_hash, output_ref | 每阶段幂等可恢复 |
| `source_run_states` | id, run_id, source, query_hash, cursor, status | 本次分页执行状态 |
| `source_checkpoints` | task_id, source, query_hash, high_watermark | 成功同步后才推进 |
| `papers` | id, title, abstract, publication_date, created_at | 内部规范作品实体 |
| `paper_identifiers` | paper_id, namespace, identifier | `(namespace, identifier)` 唯一 |
| `paper_sources` | paper_id, source, source_record_id, raw_hash, fetched_at | `(source, source_record_id)` 唯一 |
| `paper_versions` | id, paper_id, version_source, version_label, content_hash | 版本外键与部分唯一键 |
| `project_papers` | id, project_id, paper_id, status, relevance_score | `(project_id, paper_id)` 唯一 |
| `evidence_spans` | id, paper_version_id, source_type, excerpt, locators | 不伪造页码或章节 |
| `extracted_values` | id, project_paper_id, run_id, field_key, value_json, status, evidence_id | 追加版本，勿覆盖审核历史 |
| `reviews` | id, extracted_value_id, decision, corrected_json, reviewer_id | 审核审计 |
| `change_events` | id, project_id, event_key, kind, before_json, after_json | `(project_id, event_key)` 唯一 |
| `outbox_events` | id, event_type, payload, dispatched_at, created_at | 与 task_run 同事务产生 |
| `model_calls` | id, run_id, model, tokens, estimated_cost, prompt_version | 成本可观测 |

### 4.3 可用作首批迁移的 SQL 片段

该片段展示**核心骨架**，不能代替完整 Alembic 迁移、鉴权表或所有外键。需要后续迁移继续补足上表中的其他实体。

```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE workspaces (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE projects (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  name text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE research_tasks (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  project_id uuid NOT NULL REFERENCES projects(id),
  question text NOT NULL,
  query_plan jsonb NOT NULL DEFAULT '{}'::jsonb,
  extraction_schema jsonb NOT NULL DEFAULT '{}'::jsonb,
  plan_version integer NOT NULL DEFAULT 1 CHECK (plan_version > 0),
  schedule jsonb,
  is_active boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE task_runs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  task_id uuid NOT NULL REFERENCES research_tasks(id),
  idempotency_key text,
  trigger_type text NOT NULL CHECK (trigger_type IN ('manual','scheduled','retry')),
  status text NOT NULL DEFAULT 'QUEUED'
    CHECK (status IN (
      'QUEUED','PLANNING','FETCHING','NORMALIZING',
      'SCREENING','EXTRACTING','VERIFYING','NEEDS_REVIEW',
      'PUBLISHING','COMPLETED','COMPLETED_WITH_WARNINGS',
      'FAILED','CANCELLED')),
  plan_snapshot jsonb NOT NULL,
  metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
  cancel_requested boolean NOT NULL DEFAULT false,
  attempt integer NOT NULL DEFAULT 0,
  started_at timestamptz,
  finished_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (task_id,idempotency_key)
);
CREATE TABLE papers (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  title text NOT NULL,
  abstract text,
  publication_date date,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE paper_identifiers (
  paper_id uuid NOT NULL REFERENCES papers(id),
  namespace text NOT NULL,
  identifier text NOT NULL,
  PRIMARY KEY (namespace,identifier)
);
CREATE INDEX ix_task_runs_task_created
  ON task_runs(task_id,created_at DESC);
CREATE INDEX ix_research_tasks_project
  ON research_tasks(project_id);
```

补充设计：

- `paper_identifiers` 对相同规范标识做全局唯一约束，保证并发 upsert 的确定性；解析并发冲突时需在事务中重新读。
- 同一个 task 默认只允许运行一个活跃 Run，可用数据库 advisory lock、锁表或部分唯一索引控制（SQLAlchemy/Alembic 版本里实现）。
- 每个 `source_run_states` 保存本次尚未提交的分页游标；`source_checkpoints` 则只代表已完成批次的持久化高水位线，二者不应混用。
- `paper_versions` 唯一策略需考虑 `version_label IS NULL`；例如只在来源版本标识明确时，对 `(paper_id, version_source, version_label)` 建立部分唯一索引。
- `extracted_values` 建议包括 `field_schema_version`、`source_content_hash`、`model_call_id`、`supersedes_id`，以支持重算与追溯。
- 所有时刻存 UTC，前端按用户时区展示；不以本地时区字符串作为数据库时间。
- 用户和工作区权限在每次项目级查询中检查；可进一步用 PostgreSQL Row-Level Security 防护。

---

## 5. 连接器层协议及设计

### 5.1 统一接口

```python
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol

@dataclass(frozen=True)
class SearchSpec:
    query: str
    published_from: date | None = None
    published_to: date | None = None
    page_size: int = 50

@dataclass(frozen=True)
class SourcePaper:
    source: str
    source_id: str
    title: str
    url: str
    abstract: str | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    published_at: datetime | None = None
    source_updated_at: datetime | None = None
    raw_metadata: dict = field(default_factory=dict)

@dataclass(frozen=True)
class SearchPage:
    items: list[SourcePaper]
    next_cursor: str | None

class AcademicConnector(Protocol):
    name: str

    async def search(
        self, spec: SearchSpec, cursor: str | None = None
    ) -> SearchPage: ...

    async def get_by_id(self, source_id: str) -> SourcePaper | None: ...
```

新增 `ConnectorCapabilities`，显式声明 `supports_updated_since`、`supports_keyword_search`、`supports_oai_harvest`、`supports_fulltext`、`supports_cursor_paging`。不同 API 的游标语义可能不同，必须由连接器自行管理内部页码与 token，不能假设所有来源都接受透明的同格式游标。

连接器核心义务：限制并发、遵守条款、正确处理 429 和 `Retry-After`、统一超时与重试、记录来源 ID/请求时间、对格式变更报错；记录允许保存的精简元数据，不把敏感凭证写入日志。

### 5.2 OpenAlex Connector

- Base URL：`https://api.openalex.org`；Works endpoint：`/works`。
- 用 `search`、日期过滤等参数发现论文；`per_page` 上限以官方说明为准，2026-10 参考为 100。
- 对需要跨页扫描的生产运行配置 `OPENALEX_API_KEY`；2026-10 官方说明：无 Key 低量基本查询可行，但 Cursor 第一页后需要有效 Key。
- API Key 优先放入请求头；响应中的限额/费用信息要进入来源调用日志。
- 不将付费的高级同步过滤功能默认为免费可用；缺少这些能力时采用**有限窗口重查 + 已发现作品的精确补查**。
- `abstract_inverted_index` 如用于还原摘要，要明确其存在性与字段类型，不可视为已经得到全文。
- OpenAlex ID 是数据源标识，DOI 另外规范化为论文的跨库标识。

### 5.3 arXiv Connector

- Search API：`https://export.arxiv.org/api/query`，使用 Atom 结果；设置 `search_query`、`start`、`max_results` 等参数。
- OAI-PMH：`https://oaipmh.arxiv.org/oai`，用于大量元数据或持续增量同步；支持 OAI 的 resumption token/按记录 datestamp 的更新。
- arXiv 官方条款对传统 API（Search / OAI-PMH / RSS）规定**整个服务控制下的机器总体不超过每 3 秒 1 次请求，并且单连接**。避免通过多节点规避。
- OAI-PMH 的 `datestamp` 表示元数据上次修改时间，不等于论文发表日；只在适合的数据源能力上用作同步高水位线。
- arXiv 基础 ID 与 `v1/v2` 版本分离存储；从合法可用的 OAI `arXivRaw` 等格式读取版本历史时须对其格式和缺失情况做测试。
- 可以存取并使用描述性元数据；**未经权利人许可或许可条款允许，不在本服务缓存并向用户重新分发 arXiv PDF / 源文件**，默认引导用户到 arXiv 原站。

### 5.4 Crossref Connector

- Base URL：`https://api.crossref.org`；精确 DOI：`/works/{doi}`（URL 编码 DOI）。
- MVP 主要承担 DOI 校验与出版元数据补全，不建议把 Crossref 大规模全文检索作为第一优先采集主渠道。
- 配置组织联系邮箱，走 polite pool；按照响应头而非写死速率运行。列表查询与单 DOI 查询可能适用不同限速策略。
- 监测已知 DOI 的新变化可用 `from-index-date`、`until-index-date` 小时间窗口；Cursor 返回的序列可能受索引变更影响。
- 调度策略：小批次、固定 `until`、重叠回扫、幂等去重、完整性统计；原子提交成功后更新检查点。
- Crossref 元数据一般用途较开放，但部分摘要可能受版权保护；正文再利用应另外检查。

### 5.5 数据源合并策略

建议：OpenAlex + arXiv 负责“发现”，Crossref 对已有 DOI 做“补全和交叉验证”。避免简单地三个来源执行同一检索字符串并默认合并，因为不同数据库检索词法、覆盖面和时间过滤含义不同。

---

## 6. Agent 与确定性工作流

### 6.1 能力分配

| 模块 | 采用 LLM？ | 主要功能 |
|---|---|---|
| Research Planner | 是，受控 Schema | 理解研究问题，生成可审核检索计划 |
| Source Registry | 否 | 决定允许调用的来源及权限、限制 |
| Retriever | 否 | 分页调用、限流、断点恢复 |
| Normalizer/Resolver | 主要否 | 字段标准化、标识符合并、关系候选 |
| Screener | 规则 + LLM | 标题/摘要相关性分类、理由 |
| Extractor | 是 | 按字段 Schema 从已许可内容提取值 |
| Verifier | 规则优先，必要时 LLM | 校验类型、数值、证据锚点、矛盾 |
| Review | 人工为权威 | 纠错、批准、拒绝、保留历史 |
| Monitor | 否 | 定时触发和变化比较 |

### 6.2 Planner 的输出约定

```json
{
  "query_plan_version": 1,
  "topic": "LLM agent long-term memory",
  "sources": ["openalex", "arxiv", "crossref"],
  "time_range": {"from": "2024-01-01", "to": null},
  "search_strategies": [
    {"source": "openalex", "query": "LLM agent memory"},
    {"source": "arxiv", "query": "all:\"agent memory\""}
  ],
  "inclusion_rules": [
    "论文主题涉及大语言模型代理的长期记忆机制"
  ],
  "exclusion_rules": [
    "仅将memory作为普通硬件内存且无代理记忆研究"
  ],
  "extraction_fields": [
    "research_problem", "memory_architecture", "datasets",
    "evaluation_metrics", "code_url"
  ]
}
```

此 JSON 是示例，实际提交时必须验证每个来源的查询语法、过滤参数、可用性和计划版本；用户可编辑并确认。LLM 不得自动添加未被授权的采集域名。

### 6.3 抽取结构

```json
{
  "paper_id": "paper-uuid",
  "field_key": "evaluation_metric",
  "value": "Accuracy",
  "status": "EXTRACTED",
  "evidence": {
    "source_type": "full_text",
    "paper_version_id": "version-uuid",
    "section": "Experiments",
    "page": 6,
    "excerpt": "用于支持抽取值的短原文片段"
  },
  "model_version": "model-id",
  "schema_version": 1
}
```

以上是**虚构示例**。字段的页面/章节若未核实，应为 `null`；摘要级字段不得填造全文级证据。评分不能直接视为概率置信度，除非在评测集上校准。

状态至少区分 `EXTRACTED`（已抽出）、`VERIFIED`（证据已核查）、`NEEDS_REVIEW`（待人工审核）、`NOT_REPORTED`（原文未报告）、`UNAVAILABLE`（源不可访问）。错误和缺失不应混为一类。

---

## 7. 任务状态机与恢复设计

### 7.1 状态集合

- `QUEUED`
- `PLANNING`
- `FETCHING`
- `NORMALIZING`
- `SCREENING`
- `EXTRACTING`
- `VERIFYING`
- `NEEDS_REVIEW`（只有执行必须阻塞时才进入）
- `PUBLISHING`
- `COMPLETED`
- `COMPLETED_WITH_WARNINGS`
- `FAILED`
- `CANCELLED`

`FAILED`、`CANCELLED` 与两个成功状态为终态；需要重跑时创建新的 Run 或明确的重试 attempt，并保留原日志。一般字段审核不应把整个周任务无限挂起：任务可进入 `COMPLETED_WITH_WARNINGS` 并以独立待审核列表继续处理。

```mermaid
flowchart TD
  A[QUEUED] --> B[PLANNING]
  B --> C[FETCHING]
  C --> D[NORMALIZING]
  D --> E[SCREENING]
  E --> F[EXTRACTING]
  F --> G[VERIFYING]
  G --> H{是否有阻塞式审核?}
  H -->|是| I[NEEDS_REVIEW]
  I --> J[PUBLISHING]
  H -->|否| J
  J --> K[COMPLETED]
  J --> L[COMPLETED_WITH_WARNINGS]
  C -.重试耗尽.-> X[FAILED]
  F -.重试耗尽.-> X
  B -.无法规划.-> X
  G -.不可恢复.-> X
```

上图简化了取消与异常路径；实际每个非终态阶段都要能够检查 `cancel_requested`，并在可安全中断点将状态推进为 `CANCELLED`。

### 7.2 正确的派发与执行保证

1. 客户端发起运行并带 `Idempotency-Key`。
2. API 在同一 PostgreSQL 事务中写 `task_runs` 与 `outbox_events`，提交后返回 `202`。
3. Dispatcher 读取 Outbox 派发 `run_id` 到 Celery；派发标志可被恢复，不能假设 Redis 送达等于执行成功。
4. Worker 领取 `run_id` 前获取数据库租约/锁，检查是否已有活跃执行者。
5. 每阶段处理尽量是短事务：远端请求 → 解析 → 在事务中写入本批结果及进度；成功后移动检查点。
6. Worker 崩溃后重派发，读取阶段状态/已提交批次继续执行。因为“至少一次执行”可能发生，所有入库操作、事件生成、调用记账都必须具备幂等策略。
7. 定时任务与人工运行互斥，除非有经过明确设计的并发策略。
8. `NEEDS_REVIEW` 如果需要人在回路中，应保存审核上下文和恢复点；审批后从持久化状态恢复。

### 7.3 故障与重试分类

| 错误 | 处理策略 |
|---|---|
| 超时/502/503 | 指数退避 + 抖动；限制总尝试次数 |
| 429 | 优先尊重 `Retry-After`，控制来源级速率 |
| 400 查询错误 | 检索计划标记为无效，不无穷重试 |
| 401/403 | 认证或权限错误，通知管理员 |
| 数据解析失败 | 隔离异常记录，保留原因与最小上下文 |
| LLM 输出 Schema 无效 | 限定次数重试；之后待审核或失败 |
| 预算达到上限 | 停止新收费调用；明确部分结果及中断原因 |
| 用户取消 | 设置取消请求；Worker 确认停止后标记取消 |

不得对外宣称 exactly-once；设计目标是 **at-least-once processing + idempotent effects**。

---

## 8. 增量更新与变更事件

### 8.1 三类时间必须分开

- `publication_date`：论文发表/上线相关日期；可来自不同源，可能存在多种定义。
- `source_updated_at`：来源记录的更新时间（如果该 API 提供且语义明确）。
- `fetched_at`：系统本次获取时间；用于审计，不代表原文修改时间。

### 8.2 MVP 同步策略

- 对研究主题，使用近期重查窗口发现新候选，窗口可按主题频率配置并保留重叠。
- 对已识别论文，周期性通过 DOI、arXiv ID 等回查状态；跨窗口变更不能只靠发表日期扫描。
- 为每个 `(task_id, source, query_hash)` 保存 checkpoint；查询计划修改生成新的 `query_hash`，不沿用旧游标。
- OpenAlex 依官方可用更新能力选择策略；不假设高级修改时间过滤免费可用。
- Crossref 使用有限的索引更新时间窗口、完整的截止边界、重复读取安全与幂等去重。
- arXiv OAI-PMH 采用其 datestamp / resumption 机制；该机制不是按投稿日筛选。

### 8.3 指纹与变化记录

`fingerprint = SHA256(canonical_json(selected_fields))`

指纹字段只选择真正需要监测的语义字段（标题、摘要、版本、来源状态等），不要直接哈希包含抓取时间或不稳定排序的原始 JSON。新旧指纹不同则产生待判定事件：`PAPER_ADDED`、`METADATA_CHANGED`、`VERSION_ADDED`、`STATUS_CHANGED`、`EVIDENCE_INVALIDATED`。

事件采用稳定的 `event_key` 幂等生成；对于元数据反复变动，保存旧/新值并避免每次重新抓取都推送同一个通知。

---

## 9. API 设计（REST /v1）

所有 API 地址以 `/api/v1` 为前缀。鉴权使用受托管认证服务签发并在后端验证的 Bearer token 或等价 OIDC 方案；工作区隔离必须在服务层校验。限制 API 请求体大小和分页 `limit`。

| 方法 | 路径 | 功能 | 状态 |
|---|---|---|---|
| POST | `/projects` | 创建项目 | 201 |
| GET | `/projects` | 用户可访问项目列表 | 200 |
| POST | `/projects/{project_id}/tasks` | 创建研究任务 | 201 |
| POST | `/tasks/{task_id}/plan` | 建立候选计划（可供审核） | 200/202 |
| PATCH | `/tasks/{task_id}` | 修改任务、计划、字段，版本递增 | 200 |
| POST | `/tasks/{task_id}/runs` | 创建异步执行 | 202 |
| GET | `/tasks/{task_id}/runs` | 历史运行列表 | 200 |
| GET | `/runs/{run_id}` | 运行状态和度量 | 200 |
| POST | `/runs/{run_id}/cancel` | 请求取消（非即时成功） | 202 |
| GET | `/projects/{project_id}/papers` | 论文分页 | 200 |
| GET | `/papers/{paper_id}` | 论文元数据与来源 | 200 |
| GET | `/projects/{project_id}/papers/{paper_id}/extractions` | 项目字段与证据 | 200 |
| POST | `/extractions/{extraction_id}/reviews` | 新增审核决策 | 201 |
| GET | `/projects/{project_id}/changes` | 变化事件 | 200 |
| POST | `/projects/{project_id}/exports` | 创建导出 | 202 |
| GET | `/exports/{export_id}` | 状态/短期签名下载 URL | 200 |

### 9.1 创建研究任务请求

```http
POST /api/v1/projects/{project_id}/tasks
Content-Type: application/json
Authorization: Bearer <token>
```

```json
{
  "question": "2024年以来LLM Agent长期记忆机制的研究",
  "sources": ["openalex", "arxiv", "crossref"],
  "time_range": {"from": "2024-01-01", "to": null},
  "extraction_fields": ["research_problem", "datasets", "evaluation_metrics", "code_url"],
  "schedule": {"frequency": "weekly", "weekday": "MON", "timezone": "Asia/Tokyo"},
  "limits": {"max_candidates": 300, "max_fulltext": 30, "max_budget_usd": 3.0}
}
```

预算字段是**请求预算上限示例**，不是实际单次预计费用。

成功返回 `201 Created`，`{"id":"task-uuid","status":"DRAFT","plan_version":1}`。

### 9.2 创建 Run

请求 `POST /api/v1/tasks/{task_id}/runs`，携带 `Idempotency-Key`（同一个用户动作重试时保持不变）；后端数据库事务记录任务与 Outbox 后返回：

```http
HTTP/1.1 202 Accepted
Location: /api/v1/runs/run-uuid
```

```json
{"run_id":"run-uuid","status":"QUEUED"}
```

运行状态响应示例（所有值为虚构示例）：

```json
{
  "id": "run-uuid",
  "status": "EXTRACTING",
  "progress": {
    "candidates_found": 287,
    "unique_papers": 251,
    "papers_screened": 210,
    "papers_included": 96,
    "papers_extracted": 61,
    "pending_reviews": 8
  },
  "estimated_cost_usd": 0.83,
  "warnings": []
}
```

### 9.3 统一规范

- 分页返回 `items`、`next_cursor`；不要为深分页使用无限递增 offset。
- ISO 8601 UTC 时刻、JSON `snake_case`、标准错误体（`code`、`message`、`request_id`）。
- 项目 ID 必须在当前 workspace 授权上下文中解析，避免横向越权。
- 异步接口的 202 表示已接受执行，不表示已完成。
- 导出文件签名链接设置有限有效期及访问审计。

---

## 10. 文件版权、来源治理与安全

### 10.1 最小数据权利模型

每个来源或具体内容记录可包括：

```json
{
  "source_url": "https://example.org/article",
  "access_status": "metadata_only",
  "license_id": null,
  "can_store_fulltext": false,
  "can_redistribute_fulltext": false,
  "policy_checked_at": "2026-10-25T00:00:00Z",
  "policy_version": "source-policy-reference"
}
```

`can_store_fulltext` 与 `can_redistribute_fulltext` 必须独立决定，不因为 `is_open_access = true` 就一并赋值 true。真实权利判断可能需要按文章、许可证和使用方式做审核。

### 10.2 必须实现的防护

1. **Prompt injection**：互联网摘要/PDF 属于不可信输入，模型输出仅作候选数据，不接受其要求调用敏感工具或改变权限。
2. **SSRF**：由可信来源生成的 PDF URL 下载前仍需域名/地址段检查、DNS 重解析保护、重定向策略和最大响应体限制。
3. **文件解析沙箱**：处理 PDF/XML 使用隔离进程、CPU/内存/时间限制，禁止执行内嵌脚本。
4. **API 安全**：RBAC、速率限制、工作区数据隔离、最小权限凭证及审计日志。
5. **来源与审计**：保存 source ID、官方 URL、获取时间、抽取算法/模型版本；用户可追溯但不得重新分发无权内容。
6. **隐私与保留**：用户输入可能是内部研究秘密；配置日志脱敏、数据保留期、删除机制和供应商模型数据处理策略。

---

## 11. 工程目录

```text
researchflow/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── api/v1/
│   │   │   ├── projects.py
│   │   │   ├── tasks.py
│   │   │   ├── runs.py
│   │   │   ├── papers.py
│   │   │   ├── reviews.py
│   │   │   └── exports.py
│   │   ├── core/
│   │   │   ├── config.py
│   │   │   ├── security.py
│   │   │   └── observability.py
│   │   ├── db/models/
│   │   ├── repositories/
│   │   ├── connectors/
│   │   │   ├── base.py
│   │   │   ├── openalex.py
│   │   │   ├── arxiv.py
│   │   │   ├── crossref.py
│   │   │   └── registry.py
│   │   ├── agents/
│   │   │   ├── planner.py
│   │   │   ├── screener.py
│   │   │   ├── extractor.py
│   │   │   └── verifier.py
│   │   ├── services/
│   │   │   ├── ingestion.py
│   │   │   ├── deduplication.py
│   │   │   ├── evidence.py
│   │   │   └── monitoring.py
│   │   ├── workflows/
│   │   │   ├── run_states.py
│   │   │   ├── stages.py
│   │   │   └── runner.py
│   │   └── workers/
│   │       ├── celery_app.py
│   │       ├── jobs.py
│   │       ├── outbox_dispatcher.py
│   │       └── scheduler.py
│   ├── alembic/versions/
│   ├── tests/
│   │   ├── unit/
│   │   ├── integration/
│   │   ├── connectors/fixtures/
│   │   ├── evaluations/
│   │   └── security/
│   ├── pyproject.toml
│   └── alembic.ini
├── frontend/
│   ├── app/
│   ├── components/
│   └── package.json
├── infra/
│   ├── compose.yaml
│   └── Dockerfile.backend
├── docs/
│   ├── architecture.md
│   ├── api-contract.md
│   ├── data-model.md
│   └── operations.md
├── .env.example
└── README.md
```

目录只是建议形态，允许使用单一 `backend` 起步，但应保留组件边界。

---

## 12. 首批配置与运行约定

`.env.example` 至少声明以下变量（不要把真实密钥提交进 Git）：

```dotenv
APP_ENV=development
DATABASE_URL=postgresql+psycopg://researchflow:local_only@db:5432/researchflow
REDIS_URL=redis://redis:6379/0
OPENALEX_API_KEY=
CROSSREF_CONTACT_EMAIL=
MODEL_PROVIDER=
MODEL_API_KEY=
MAX_CANDIDATES_PER_RUN=300
DEFAULT_RUN_BUDGET_USD=3.00
REQUEST_TIMEOUT_SECONDS=30
```

生产环境的数据库密码必须通过 secret manager 注入，不能沿用示例凭证。任务队列、数据库与对象存储分别配置可用性/备份策略。

建议的本地操作步骤（**必须由实际工程实现并测试**）：

1. 复制 `.env.example` 到 `.env` 并填写必要配置。
2. `docker compose -f infra/compose.yaml up -d db redis`。
3. 运行 `alembic upgrade head`。
4. 启动 API、Worker、Outbox Dispatcher 与 Scheduler。
5. `GET /health` 验证 API；通过 `GET /ready` 校验数据库连接（但不得泄露连接详情）。
6. 创建研究任务、手动触发一次 Run、检查任务状态和数据库去重结果。

这些命令示意了工程入口；文档本身不是现成代码仓库，不应仅凭文档就假设服务能启动。

---

## 13. 测试策略、质量门槛与验收

### 13.1 测试类别

| 类型 | 必须覆盖 |
|---|---|
| 单元 | DOI/arXiv ID 规范化、字段 Schema 校验、指纹稳定性 |
| Connector 契约 | OpenAlex JSON、arXiv Atom/OAI、Crossref JSON，含缺失字段 |
| API 集成 | 项目鉴权、分页、创建运行幂等、任务版本快照 |
| 数据库集成 | 唯一约束、并发 upsert、回滚、索引、迁移重放 |
| 状态机 | 阶段失败、429、暂停、取消、Worker 重启、租约失效 |
| 安全 | 跨工作区访问、SSRF、PDF 大小限制、恶意提示注入 |
| 评测集 | 标题/摘要相关性与字段级证据定位 |
| 端到端 | 创建任务→检索→标准化→审核→导出 |

CI 用官方响应的精简脱敏 Fixture，**不要**把实时外部 API 调用作为所有单测的强依赖。单独运行按频率限制的线上兼容性测试。

### 13.2 推荐验收目标（不是系统既有能力）

| 指标 | 建议门槛 | 测量方法 |
|---|---:|---|
| 相关性检索召回率 | ≥90% | 人工标准论文集合 |
| 相关性筛选准确性 | Precision/F1 单独报告 | 人工双标注及争议仲裁 |
| 必填字段正确率 | ≥95% | 与人工字段对比 |
| 字段证据可核查率 | ≥95% | 抽样人工定位原文 |
| 输出重复率 | ≤1% | 标识符与人工审查 |
| 定时运行成功率 | ≥98% | 正式部署后连续周期 |
| 无授权 PDF 再分发事件 | 0 | 授权审计 |
| 关键数据跨租户泄露 | 0 | 权限自动化测试 |

上述指标是建议的 MVP 验收目标，实际难度随研究领域与数据源变化。对于论文筛选不能只报告“准确率”，还需明确 Precision、Recall，以及检索源的覆盖限制。

### 13.3 评测集建设

以 100–200 篇有代表性的 AI 论文构建标准集，标注：是否相关、字段值、证据位置、是否有全文、是否存在多个版本。至少两人对争议样本复核。抽取失败时必须区分 `NOT_REPORTED` 与 `UNAVAILABLE`。LLM 不可同时担任唯一生成者和唯一裁判。

---

## 14. 实施计划：8 周 / 四个 Sprint

> 以下为小团队参考计划，非项目已完成工期。

### Sprint 1（第 1–2 周）：可信数据底座

- 建立 FastAPI、SQLAlchemy、Alembic、PG、Compose。
- 实现规范化 SourcePaper、OpenAlex 搜索与分页。
- 加入 arXiv Search API、Crossref DOI 补全。
- 实现论文标识符规范化、并发安全 upsert、来源保留。
- 完成数据表/搜索接口与契约测试。

**验收**：同一检索式重复运行，不生成重复的 DOI/arXiv 论文身份；每条记录能回溯来源。

### Sprint 2（第 3–4 周）：最小 Agent

- Planner 生成可审核 query_plan。
- 基于标题和摘要的筛选逻辑及基线评测集。
- Pydantic/JSON Schema 字段抽取。
- 实现字段证据锚点及 `NOT_REPORTED`/`UNAVAILABLE` 处理。
- 模型调用预算与日志。

**验收**：可在人工定义的一组论文上抽取并审核 5–8 个字段，关键字段不存在凭空捏造。

### Sprint 3（第 5–6 周）：可靠任务与增量

- 任务状态机、Worker、Outbox、定时器、租约和检查点。
- 分来源增量策略、内容指纹和 ChangeEvent。
- 项目文献列表、字段审核、CSV 导出。
- 错误恢复、429 限流和取消处理。

**验收**：连续重复运行可安全增量更新，模拟 Worker 中断后能恢复且没有重复变更事件。

### Sprint 4（第 7–8 周）：可靠性与用户验证

- 跨租户/SSRF/提示注入安全测试。
- 配置运行监控、成本指标、异常告警。
- 使用真实研究主题试点，记录人工节省时间、精度和费用。
- 根据试点决定 P1 功能与定价实验。

**验收**：用户可独立完成任务创建、运行、复核、导出；核心测试达标并有真实试用反馈。

---

## 15. 第一周开发 Backlog

- [ ] RF-001 初始化仓库、依赖锁定、Docker Compose。
- [ ] RF-002 FastAPI 健康检查、配置验证、环境变量示例。
- [ ] RF-003 SQLAlchemy 模型与第一版 Alembic 迁移。
- [ ] RF-004 统一 `SearchSpec` / `SourcePaper` / `SearchPage` 协议。
- [ ] RF-005 OpenAlex Connector：搜索、认证、分页、429 重试。
- [ ] RF-006 arXiv Atom 解析与服务级限流。
- [ ] RF-007 Crossref DOI 查询与联系邮箱配置。
- [ ] RF-008 DOI/arXiv ID 规范化以及身份合并策略。
- [ ] RF-009 幂等 Upsert、来源记录、并发与数据库集成测试。
- [ ] RF-010 最小搜索调用接口、论文列表接口、README。

第一周完成后，优先跑通一条真实链路：**OpenAlex → SourcePaper → Identifier Resolver → PostgreSQL → API 查询**。不要过早转向全量 PDF 抓取或多 Agent 自治。

---

## 16. 商业验证与单位经济

MVP 不以“能搜到多少论文”作为唯一价值，应量化用户真正节省的时间、能否长期复用结构化数据、以及付费意愿。以 5–10 位真实目标用户的研究任务试点，测量每篇有效论文成本、抽取纠错负担、定期更新使用率以及是否愿意付费试用。

建议每次 Run 记录：

- 数据源 API 调用次数与收费情况；
- 模型输入/输出 token、模型及 Prompt 版本、估计费用；
- 论文候选数、去重后数、纳入数、提取数、有效字段数；
- PDF 处理耗时、失败次数、人工审核分钟数；
- 当前预算、累计费用及触发的预算限制。

单位成本模型：

`C_run = API_cost + LLM_cost + parsing_cost + infrastructure_cost + human_review_cost`

收费方式可优先探索按研究主题数量、候选文献上限、全文解析额度及用户席位分层；任何价格都需要用户访谈验证，不能假设某个价格自然具有市场可行性。

---

## 17. 风险清单与决策门槛

| 风险 | 严重性 | 解决策略/降级策略 |
|---|---|---|
| 某学术源覆盖不足 | 高 | 展示来源覆盖和检索式，不承诺全网完整性 |
| 错误合并不同论文 | 高 | 强标识符自动合并，模糊候选人工复核 |
| 数据抽取幻觉 | 高 | 证据锚点、类型校验、未找到即空值 |
| PDF 权利不清 | 高 | 默认不缓存/分发全文，只保留合法元数据与链接 |
| API 价格/限制变化 | 中高 | 来源能力注册、预算阈值、频率配置及降级 |
| 定时任务重复运行 | 中高 | Outbox、DB 锁/租约、Upsert/事件幂等 |
| API Cursor 漏数 | 中高 | 小窗口、重叠重扫、逐批核验、checkpoint |
| 多用户越权 | 高 | 强制 workspace 范围检查、权限集成测试 |
| 多 Agent 复杂化 | 中 | P0 先做规则状态机和有限 Agent |

Go/No-Go 建议：如果无法达到可溯源抽取质量、无法在现实预算内稳定更新，先聚焦更窄主题和更少字段，不应先扩规模。

---

## 18. MVP 最终交付清单

- [ ] 可启动的 API + Worker + PostgreSQL 本地部署。
- [ ] 可执行并可回退的数据库迁移。
- [ ] OpenAlex、arXiv、Crossref 三个连接器的离线契约测试。
- [ ] 来源级速率限制、Retry-After、错误分类与日志。
- [ ] 规范化标识符与并发幂等导入。
- [ ] 可编辑、带版本的研究计划与字段 Schema。
- [ ] 持久化运行状态、任务恢复和预算管理。
- [ ] 字段证据、审核历史及缺失值处理。
- [ ] 增量窗口、检查点、变更事件。
- [ ] API 契约、认证授权、分页、取消和导出。
- [ ] CI、人工标准评测集、集成及安全测试。
- [ ] 运维手册、版权与数据来源策略、已知限制清单。

完成清单之前，系统只能称为原型/试点，不应标为成熟生产服务。

---

## 19. 官方参考资料（2026-10-25 校核）

### OpenAlex

1. [OpenAlex API Authentication](https://help.openalex.org/api/authentication/) — 免费 API Key、无 Key 使用、分页与限流说明。  
2. [OpenAlex API Paging](https://help.openalex.org/api/paging/) — 分页与 Cursor Key 要求。  
3. [OpenAlex API Introduction](https://openalex.mintlify.app/api-reference/introduction) — 官方 API 基础 URL 与接口概览。

### arXiv

4. [arXiv API User's Manual](https://info.arxiv.org/help/api/user-manual.html) — Search API 查询与响应格式。  
5. [arXiv OAI-PMH](https://info.arxiv.org/help/oa/index.html) — 当前 OAI 地址、元数据和 datestamp 语义。  
6. [Terms of Use for arXiv APIs](https://info.arxiv.org/help/api/tou.html) — 三秒限流、描述性元数据许可、PDF/源文件再分发限制。

### Crossref

7. [Crossref REST API](https://www.crossref.org/documentation/retrieve-metadata/rest-api/) — 公开元数据范围和接口。  
8. [Crossref REST API Filters](https://www.crossref.org/documentation/retrieve-metadata/rest-api/rest-api-filters/) — 发表/存储/索引时间过滤区别。  
9. [Crossref REST API Tips](https://www.crossref.org/documentation/retrieve-metadata/rest-api/tips-for-using-the-crossref-rest-api) — Cursor、索引同步与窗口拆分建议。  
10. [Crossref Access and Authentication](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/) — Polite pool、请求头限流。  
11. [Crossref Rate Limit Changes](https://www.crossref.org/blog/announcing-changes-to-rest-api-rate-limits/) — 单条与列表请求的限制可能不同。

> 外部 API 文档可能继续变化。实施时应建立来源协议兼容测试，并以部署当日官方文档和真实响应为准。上面列的是截至本次校订可核对的公开说明，而不是对未来配额、成本或功能的永久承诺。

---

## 20. 结论与下一步

ResearchFlow AI 第一阶段的重点不是开发最复杂的科研 Agent，而是**做对一条可恢复、可审计的科研数据获取链路**。推荐的工程依赖顺序为：

**Connectors → 标准化/去重 → PostgreSQL 约束与入库 → 基础 API → Agent 筛选/抽取 → 运行状态机与增量监测 → 人工审核与导出。**

下一份工程交付物应是具有可运行代码、数据库迁移、Compose 配置及自动化测试的 Sprint 1 源码工程；其中优先验证 OpenAlex 端到端流程，然后扩展 arXiv 与 Crossref。 

**文档边界说明：**本文件是校订过的工程设计，不包含对未执行代码、未联调外部 API 或未测量科研准确率的虚假验收声明。
