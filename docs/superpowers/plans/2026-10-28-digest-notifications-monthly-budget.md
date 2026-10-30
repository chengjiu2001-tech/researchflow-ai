# Digest、邮件通知与月度预算保护 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每次终态 Run 生成可回看的 digest，并在每轮结束后通过 SMTP 发送纳入/待审核/排除统计（即使 0 新增），失败告警合并进同一封；用全系统月度预算上限阻止新的付费工作。

**Architecture:** 复用现有 PostgreSQL 与 Worker 队列：新增 `app_settings`、`digests`、`notifications` 三张表，`notifications` 与 `jobs(kind="send_email")` 同事务写入形成 outbox；Worker 维护扫描补齐 digest、预算阈值告警和脱节通知。月度预算在创建 Run / Plan 的同一事务内用固定顺序的 advisory lock + 行锁做“已花 + 预占”检查。

**Tech Stack:** Python 3.12、FastAPI、Pydantic v2、SQLAlchemy 2 async、asyncpg、Alembic、PostgreSQL 16、Jinja2、pytest、Ruff、SMTP（标准库 `smtplib`）。

**Spec:** `docs/superpowers/specs/2026-10-28-digest-notifications-monthly-budget-design.md`

**Revision 2026-10-29:** 每轮非取消终态 Run 都创建运行摘要通知（包括 0 新增）；`NEW_RESULTS` 触发原因更名为 `RUN_SUMMARY`；主题加入排除数。设计文档已同步。

## Global Constraints

- 只支持 SMTP 邮件；不增加 Webhook、Slack、移动推送或按 Watch 的收件人。
- DeepSeek 是唯一 LLM 供应商；不得引入 Anthropic / Claude SDK、模型 ID、流式假设或价格。digest 与邮件渲染不得调用任何 LLM。
- `.env` 中可能有真实密钥：执行时不得读取、打印、提交或把 `.env` 加入 git；只修改 `.env.example` 中的占位符。自动化测试只使用 Fake EmailSender，不访问 SMTP、不发送真实邮件、不发起付费模型调用。
- 所有金额运算使用 `Decimal`。预算错误、预算告警和 digest 展示金额保留 2 位小数；Run 自身的 `budget_limit_usd` / `actual_cost_usd` 保持现有 4 / 6 位精度。
- 预算月份按 `Asia/Shanghai` 自然月；数据库时间戳仍为 UTC。页面时间继续使用现有 `local_time`（UTC+8）。
- 固定锁顺序：预算 advisory lock → Watch 行锁 → Plan 行锁。预算锁是 PostgreSQL transaction advisory lock，在任何 Watch / Plan 写入前获取，提交或回滚时释放。
- 一个 Run 最多一条 digest、最多一条运行摘要通知；通知投递为“至少一次”，固定 Message-ID 为 `<{notification_id}@researchflow.local>`。
- 每个非取消终态 Run（`COMPLETED` / `COMPLETED_WITH_WARNINGS` / `FAILED`）都创建运行摘要通知，即使本轮 0 纳入、0 排除；`CANCELLED` 与调度器跳过（未创建 Run）不创建。`RUN_SUMMARY` 受“每轮运行摘要邮件”开关控制，`RUN_ALERT` 受失败告警开关控制。
- 所有付费入口必须先完成现有权限、状态、幂等和影响预览校验，再检查月度预算；更具体的业务错误优先于 `MONTHLY_BUDGET_EXHAUSTED`。
- 0 预算 Run 与 `FUTURE_ONLY` 计划批准不受月度预算阻止；已排队或运行中的 Run 不会因预算上限被取消。
- 迁移后只处理 `finished_at >= app_settings.notifications_started_at` 的终态 Run；迁移前历史不补 digest、不发邮件。
- Digest 页面显示全部论文与原始 warning；邮件最多显示 20 篇论文，warning 只展示 code 和服务端固定中文摘要，不出现原始异常、URL、堆栈、SMTP 密钥或数据库连接串。
- 邮件 HTML 与纯文本双版本。所有动态文本经 Jinja 自动转义；论文链接只允许绝对 `http` / `https` URL；站内链接用清理后的 `APP_BASE_URL` 拼绝对地址。
- 新配置校验：非空的非法 SMTP / APP_BASE_URL / 预留金额必须让应用启动失败；SMTP 未配置、缺收件人或用户名密码只填一项不是启动失败，只让通知 `SKIPPED`。
- 数据库集成测试只在 `TEST_DATABASE_URL` 指向的专用测试库运行；真实迁移验证不得指向当前应用数据库。真实 SMTP 与付费运行需要用户另行明确授权。
- Ruff 行宽 100，lint 选择 `E,F,I,UP,B`。每个任务结束时只提交本任务涉及的文件，不提交 `.env`、日志、导出或测试数据库产物。

---

## 文件结构

**新增**

- `migrations/versions/0003_notifications_and_budget.py` — 三张新表、索引、种子设置行。
- `src/researchflow/services/mailer.py` — `EmailSender` 协议、SMTP sender、状态与错误脱敏。
- `src/researchflow/services/app_settings.py` — 单行设置读取/懒创建、收件人与预算解析。
- `src/researchflow/services/budget.py` — 自然月区间、月度预算快照、advisory lock、阻止与阈值。
- `src/researchflow/services/digests.py` — `content_json` 构建、触发原因、邮件主题/正文渲染。
- `src/researchflow/services/notifications.py` — 通知创建、发送状态机、重发、测试邮件、维护扫描。
- `src/researchflow/templates/settings.html` — 设置页。
- `src/researchflow/templates/notifications.html` — 最近通知页。
- `src/researchflow/templates/digest.html` — digest 详情页。
- `src/researchflow/templates/email/run_digest.html` / `run_digest.txt` — 运行摘要邮件。
- `src/researchflow/templates/email/budget_alert.html` / `budget_alert.txt` — 预算阈值邮件。
- `src/researchflow/templates/email/test_email.html` / `test_email.txt` — 测试邮件。
- `tests/unit/test_config_email.py` — 配置和 SMTP sender。
- `tests/unit/test_app_settings.py` — 设置解析。
- `tests/unit/test_budget.py` — 月份、快照结构、阻止与阈值。
- `tests/unit/test_digests.py` — 有效状态、计数、告警分类、触发原因。
- `tests/unit/test_email_rendering.py` — 主题、转义、截断、warning 摘要、链接。
- `tests/integration/test_app_settings.py` — 设置懒创建与默认值。
- `tests/integration/test_budget_snapshot.py` — 已花、运行预占与计划预占查询。
- `tests/integration/test_budget_enforcement.py` — 手动/定时 Run 预算阻止。
- `tests/integration/test_plan_budget.py` — 计划生成与批准预算。
- `tests/integration/test_digest_content.py` — digest 数据库内容。
- `tests/integration/test_notifications.py` — 通知创建、发送、重试、投递脱节。
- `tests/integration/test_notification_maintenance.py` — 截止线、预算告警、清理、领取优先级。
- `tests/integration/test_settings_notifications_ui.py` — 设置/通知/digest/Run 页面。

**修改**

- `pyproject.toml`、`.env.example`、`README.md`
- `src/researchflow/config.py`
- `src/researchflow/runtime.py`
- `src/researchflow/enums.py`
- `src/researchflow/models.py`
- `src/researchflow/jobs.py`
- `src/researchflow/services/runs.py`
- `src/researchflow/services/plans.py`
- `src/researchflow/services/scheduling.py`
- `src/researchflow/services/worker_handlers.py`
- `src/researchflow/worker.py`
- `src/researchflow/api/plans.py`
- `src/researchflow/api/runs.py`
- `src/researchflow/ui.py`
- `src/researchflow/templates/base.html`
- `src/researchflow/templates/index.html`
- `src/researchflow/templates/watch.html`
- `src/researchflow/templates/run.html`
- `tests/integration/test_plan_generation.py`
- `tests/integration/test_plan_impact.py`
- `tests/integration/test_jobs.py`

---

### Task 1: 配置、SMTP Sender 与运行时注入

**Files:**
- Modify: `pyproject.toml`
- Modify: `src/researchflow/config.py`
- Create: `src/researchflow/services/mailer.py`
- Modify: `src/researchflow/runtime.py`
- Test: `tests/unit/test_config_email.py`

**Interfaces:**
- Produces: `Settings.app_base_url: str`, `Settings.smtp_host: str`, `Settings.smtp_port: int`, `Settings.smtp_username: str`, `Settings.smtp_password: SecretStr`, `Settings.smtp_from: str`, `Settings.smtp_security: Literal["starttls", "ssl", "none"]`, `Settings.smtp_timeout_s: float`, `Settings.plan_generation_reserve_usd: Decimal`。
- Produces: `SmtpStatus(configured, host, port, security, from_address, missing)`；`OutboundEmail(recipients, subject, body_text, body_html, message_id)`；`EmailSender` 协议；`SmtpEmailSender(settings)`、`NullEmailSender()`、`sanitize_delivery_error(exc) -> str`。
- Produces: `Services.email_sender: EmailSender`，默认 `NullEmailSender()`，`build_services()` 自动构造 `SmtpEmailSender(settings)`。

- [ ] **Step 1: 写失败的配置测试**

Create `tests/unit/test_config_email.py`:

```python
from decimal import Decimal

import pytest
from pydantic import ValidationError

from researchflow.config import Settings
from researchflow.services.mailer import OutboundEmail, SmtpEmailSender


def test_missing_smtp_is_valid_but_unconfigured():
    settings = Settings(_env_file=None)
    sender = SmtpEmailSender(settings)

    assert sender.configured is False
    assert sender.status.configured is False
    assert "SMTP_HOST" in sender.status.missing
    assert "SMTP_FROM" in sender.status.missing
    assert "password" not in repr(sender.status).lower()


def test_complete_smtp_status_never_exposes_password():
    settings = Settings(
        _env_file=None,
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="rf-user",
        smtp_password="top-secret",
        smtp_from="ResearchFlow <rf@example.com>",
        smtp_security="starttls",
    )
    sender = SmtpEmailSender(settings)

    assert sender.configured is True
    assert sender.status.host == "smtp.example.com"
    assert sender.status.port == 587
    assert sender.status.from_address == "rf@example.com"
    assert sender.status.missing == ()
    assert "top-secret" not in repr(sender.status)


def test_partial_smtp_credentials_are_unconfigured():
    settings = Settings(
        _env_file=None,
        smtp_host="smtp.example.com",
        smtp_from="rf@example.com",
        smtp_username="rf-user",
    )
    sender = SmtpEmailSender(settings)

    assert sender.configured is False
    assert "SMTP_USERNAME/SMTP_PASSWORD" in sender.status.missing


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("app_base_url", "ftp://example.com"),
        ("app_base_url", "http://example.com/path"),
        ("app_base_url", "http://example.com/?q=1"),
        ("smtp_port", 0),
        ("smtp_port", 70000),
        ("smtp_security", "plain"),
        ("smtp_from", "not-an-address"),
        ("smtp_timeout_s", 0),
        ("plan_generation_reserve_usd", "0"),
        ("plan_generation_reserve_usd", "-1"),
    ],
)
def test_invalid_nonempty_config_fails_validation(field, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})


def test_app_base_url_is_normalized_to_origin():
    settings = Settings(_env_file=None, app_base_url="http://192.168.1.5:8000/")
    assert settings.app_base_url == "http://192.168.1.5:8000"


def test_reserve_default_is_one_dollar():
    assert Settings(_env_file=None).plan_generation_reserve_usd == Decimal("1.00")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run pytest tests/unit/test_config_email.py -q`

Expected: FAIL because the settings fields and `mailer` module do not exist.

- [ ] **Step 3: 增加依赖与配置校验**

Modify `pyproject.toml` dependencies to include:

```toml
  "email-validator>=2.2,<3",
```

Replace `src/researchflow/config.py` with:

```python
import math
from decimal import Decimal
from email.utils import parseaddr
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from email_validator import EmailNotValidError, validate_email
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ResearchFlow AI"
    environment: str = "dev"
    database_url: str = "postgresql+asyncpg://researchflow@localhost:5432/researchflow"
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_plan_model: str = "deepseek-v4-pro"
    deepseek_flash_model: str = "deepseek-flash"
    openalex_base_url: str = "https://api.openalex.org"
    openalex_api_key: SecretStr = SecretStr("")
    arxiv_base_url: str = "https://export.arxiv.org/api/query"
    arxiv_user_agent: str = "ResearchFlowAI/0.1 (mailto:research@example.org)"
    export_dir: Path = Path("var/exports")
    request_timeout_s: float = 30.0
    baseline_candidate_cap: int = 300
    delta_candidate_cap: int = 100
    delta_overlap_days: int = 14
    delta_source_lag_days: int = 2
    screening_batch_size: int = 10
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 60
    scheduler_grace_seconds: int = 900

    app_base_url: str = "http://127.0.0.1:8000"
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_timeout_s: float = Field(default=10.0, gt=0)
    plan_generation_reserve_usd: Decimal = Field(
        default=Decimal("1.00"), gt=0
    )

    @field_validator("smtp_timeout_s")
    @classmethod
    def _finite_timeout(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("SMTP_TIMEOUT_S must be finite")
        return value

    @field_validator("plan_generation_reserve_usd")
    @classmethod
    def _finite_reserve(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value <= 0:
            raise ValueError("PLAN_GENERATION_RESERVE_USD must be finite and > 0")
        return value

    @field_validator("app_base_url")
    @classmethod
    def _valid_app_base_url(cls, value: str) -> str:
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.netloc
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise ValueError(
                "APP_BASE_URL must be an absolute http/https origin without "
                "path, query, fragment, or credentials"
            )
        return urlunsplit((parsed.scheme.lower(), parsed.netloc, "", "", ""))

    @field_validator("smtp_from")
    @classmethod
    def _valid_smtp_from(cls, value: str) -> str:
        candidate = value.strip()
        if not candidate:
            return ""
        _, address = parseaddr(candidate)
        if not address:
            raise ValueError("SMTP_FROM must contain a valid email address")
        try:
            validate_email(address, check_deliverability=False)
        except EmailNotValidError as exc:
            raise ValueError(f"SMTP_FROM is invalid: {exc}") from exc
        return candidate


@lru_cache
def get_settings() -> Settings:
    return Settings()
```

- [ ] **Step 4: 运行配置测试确认仍失败在邮件模块**

Run: `uv run pytest tests/unit/test_config_email.py -q`

Expected: FAIL with `ModuleNotFoundError: researchflow.services.mailer`.

- [ ] **Step 5: 实现 mailer**

Create `src/researchflow/services/mailer.py`:

```python
import smtplib
import socket
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Protocol

from researchflow.config import Settings


@dataclass(frozen=True)
class SmtpStatus:
    configured: bool
    host: str
    port: int
    security: str
    from_address: str
    missing: tuple[str, ...]


@dataclass(frozen=True)
class OutboundEmail:
    recipients: tuple[str, ...]
    subject: str
    body_text: str
    body_html: str
    message_id: str


class EmailSender(Protocol):
    @property
    def configured(self) -> bool: ...

    @property
    def status(self) -> SmtpStatus: ...

    def send(self, email: OutboundEmail) -> None: ...


def _build_status(settings: Settings) -> SmtpStatus:
    missing: list[str] = []
    host = settings.smtp_host.strip()
    smtp_from = settings.smtp_from.strip()
    if not host:
        missing.append("SMTP_HOST")
    if not smtp_from:
        missing.append("SMTP_FROM")
    if bool(settings.smtp_username.strip()) != bool(
        settings.smtp_password.get_secret_value()
    ):
        missing.append("SMTP_USERNAME/SMTP_PASSWORD")
    from_address = parseaddr(smtp_from)[1] if smtp_from else ""
    return SmtpStatus(
        configured=not missing,
        host=host,
        port=settings.smtp_port,
        security=settings.smtp_security,
        from_address=from_address,
        missing=tuple(missing),
    )


class NullEmailSender:
    def __init__(self) -> None:
        self._status = SmtpStatus(
            configured=False,
            host="",
            port=0,
            security="none",
            from_address="",
            missing=("SMTP_HOST", "SMTP_FROM"),
        )

    @property
    def configured(self) -> bool:
        return False

    @property
    def status(self) -> SmtpStatus:
        return self._status

    def send(self, email: OutboundEmail) -> None:
        raise RuntimeError("SMTP_NOT_CONFIGURED")


class SmtpEmailSender:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._status = _build_status(settings)

    @property
    def configured(self) -> bool:
        return self._status.configured

    @property
    def status(self) -> SmtpStatus:
        return self._status

    def send(self, email: OutboundEmail) -> None:
        if not self.configured:
            raise RuntimeError("SMTP_NOT_CONFIGURED")
        settings = self._settings
        message = EmailMessage()
        message["Subject"] = email.subject
        message["From"] = settings.smtp_from.strip()
        message["To"] = ", ".join(email.recipients)
        message["Message-ID"] = email.message_id
        message.set_content(email.body_text)
        message.add_alternative(email.body_html, subtype="html")

        security = settings.smtp_security
        if security == "ssl":
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                settings.smtp_host.strip(),
                settings.smtp_port,
                timeout=settings.smtp_timeout_s,
                context=ssl.create_default_context(),
            )
        else:
            smtp = smtplib.SMTP(
                settings.smtp_host.strip(),
                settings.smtp_port,
                timeout=settings.smtp_timeout_s,
            )
        try:
            if security == "starttls":
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if settings.smtp_username.strip():
                smtp.login(
                    settings.smtp_username.strip(),
                    settings.smtp_password.get_secret_value(),
                )
            smtp.send_message(message)
        finally:
            try:
                smtp.quit()
            except smtplib.SMTPException:
                pass


def sanitize_delivery_error(exc: BaseException) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "SMTP_AUTH_FAILED"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "SMTP_RECIPIENTS_REFUSED"
    if isinstance(exc, smtplib.SMTPConnectError):
        return "SMTP_CONNECT_FAILED"
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return "SMTP_DISCONNECTED"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "SMTP_TIMEOUT"
    return "SMTP_SEND_FAILED"
```

- [ ] **Step 6: 注入 runtime 并保持现有构造兼容**

Modify `src/researchflow/runtime.py`:

```python
from dataclasses import dataclass, field

import httpx

from researchflow.config import Settings, get_settings
from researchflow.connectors.arxiv import ArxivConnector
from researchflow.connectors.base import AcademicConnector
from researchflow.connectors.openalex import OpenAlexConnector
from researchflow.llm.gateway import DeepSeekGateway, JsonGateway
from researchflow.services.mailer import (
    EmailSender,
    NullEmailSender,
    SmtpEmailSender,
)


@dataclass(frozen=True)
class Services:
    settings: Settings
    gateway: JsonGateway
    connectors: dict[str, AcademicConnector]
    email_sender: EmailSender = field(default_factory=NullEmailSender)


def build_services(settings: Settings | None = None) -> Services:
    settings = settings or get_settings()
    client = httpx.AsyncClient(timeout=settings.request_timeout_s)
    connectors: dict[str, AcademicConnector] = {
        "openalex": OpenAlexConnector.from_settings(client, settings),
        "arxiv": ArxivConnector.from_settings(client, settings),
    }
    return Services(
        settings=settings,
        gateway=DeepSeekGateway(settings),
        connectors=connectors,
        email_sender=SmtpEmailSender(settings),
    )
```

- [ ] **Step 7: 增加 SMTP sender 单元测试**

Append to `tests/unit/test_config_email.py`:

```python
class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.calls: list[str] = []
        self.sent = []
        FakeSMTP.instances.append(self)

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, username, password):
        self.calls.append(f"login:{username}:{password}")

    def send_message(self, message):
        self.sent.append(message)

    def quit(self):
        self.calls.append("quit")


@pytest.mark.parametrize("security", ["starttls", "ssl", "none"])
def test_smtp_security_modes_construct_without_network(monkeypatch, security):
    FakeSMTP.instances.clear()
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr("smtplib.SMTP_SSL", FakeSMTP)
    settings = Settings(
        _env_file=None,
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="rf-user",
        smtp_password="secret",
        smtp_from="ResearchFlow <rf@example.com>",
        smtp_security=security,
    )
    sender = SmtpEmailSender(settings)
    sender.send(
        OutboundEmail(
            recipients=("a@example.com",),
            subject="[ResearchFlow] test",
            body_text="plain",
            body_html="<p>html</p>",
            message_id="<fixed@researchflow.local>",
        )
    )

    smtp = FakeSMTP.instances[0]
    assert smtp.host == "smtp.example.com"
    assert smtp.port == 587
    assert smtp.calls.count("starttls") == (1 if security == "starttls" else 0)
    assert "login:rf-user:secret" in smtp.calls
    assert smtp.sent[0]["Message-ID"] == "<fixed@researchflow.local>"
    assert smtp.sent[0].is_multipart()
```

- [ ] **Step 8: 运行本任务测试与 Ruff**

Run: `uv run pytest tests/unit/test_config_email.py -q`

Expected: PASS.

Run: `uv run ruff check src/researchflow/config.py src/researchflow/runtime.py src/researchflow/services/mailer.py tests/unit/test_config_email.py`

Expected: no errors.

- [ ] **Step 9: 提交**

```bash
git add pyproject.toml src/researchflow/config.py src/researchflow/runtime.py src/researchflow/services/mailer.py tests/unit/test_config_email.py uv.lock
git commit -m "feat: add SMTP configuration and email sender"
```

### Task 2: 数据模型、迁移 0003 与 App Settings 服务

**Files:**
- Modify: `src/researchflow/enums.py`
- Modify: `src/researchflow/models.py`
- Create: `migrations/versions/0003_notifications_and_budget.py`
- Create: `src/researchflow/services/app_settings.py`
- Test: `tests/unit/test_app_settings.py`
- Test: `tests/integration/test_app_settings.py`

**Interfaces:**
- Consumes: 现有 `Base`、`UUIDPkMixin`、`TimestampMixin`、`utcnow()`；迁移链 `0002`。
- Produces: `NotificationKind.RUN_DIGEST/BUDGET_ALERT`、`NotificationStatus.PENDING/SENDING/SENT/FAILED/SKIPPED`。
- Produces: ORM `AppSettings`、`Digest`、`Notification`，字段名与 spec §3 完全一致。
- Produces: `MAX_EMAIL_RECIPIENTS = 20`；`AppSettingsError(code, message)`；`get_or_create_app_settings(session, *, for_update=False)`；`parse_recipients(raw) -> list[str]`；`parse_monthly_budget(raw) -> Decimal`；`format_recipients(row) -> str`。
- `get_or_create_app_settings` 绝不自行 commit；不传 `for_update` 时不开行锁。

- [ ] **Step 1: 写设置解析与懒创建的失败测试**

Create `tests/unit/test_app_settings.py`:

```python
from decimal import Decimal

import pytest

from researchflow.services.app_settings import (
    AppSettingsError,
    format_recipients,
    parse_monthly_budget,
    parse_recipients,
)


def test_parse_recipients_trims_normalizes_and_dedupes_case_insensitively():
    result = parse_recipients(
        " A@Example.com,\n b@example.com\n a@example.com \n"
    )
    assert [value.casefold() for value in result] == [
        "a@example.com",
        "b@example.com",
    ]


@pytest.mark.parametrize(
    "raw",
    ["not-an-email", "a@example.com,\nbad", "a@example.com,\n\n!!!"],
)
def test_parse_recipients_rejects_invalid(raw):
    with pytest.raises(AppSettingsError) as exc_info:
        parse_recipients(raw)
    assert exc_info.value.code == "INVALID_RECIPIENT"


def test_parse_recipients_allows_empty_string():
    assert parse_recipients(" \n ") == []


def test_parse_recipients_limits_to_twenty():
    raw = "\n".join(f"user{i}@example.com" for i in range(21))
    with pytest.raises(AppSettingsError) as exc_info:
        parse_recipients(raw)
    assert exc_info.value.code == "TOO_MANY_RECIPIENTS"


def test_format_recipients_is_one_address_per_line():
    assert format_recipients(["a@example.com", "b@example.com"]) == (
        "a@example.com\nb@example.com"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("30", "30.00"), (" 12.345 ", "12.35"), ("0.01", "0.01")],
)
def test_parse_monthly_budget_quantizes(raw, expected):
    assert parse_monthly_budget(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["", "0", "-1", "NaN", "Infinity", "abc", "0.001"])
def test_parse_monthly_budget_rejects_invalid(raw):
    with pytest.raises(AppSettingsError) as exc_info:
        parse_monthly_budget(raw)
    assert exc_info.value.code == "INVALID_MONTHLY_BUDGET"
```

Create `tests/integration/test_app_settings.py`:

```python
from decimal import Decimal

from researchflow.models import AppSettings
from researchflow.services.app_settings import get_or_create_app_settings


async def test_lazy_app_settings_creation_has_defaults(db_session):
    row = await get_or_create_app_settings(db_session)

    assert isinstance(row, AppSettings)
    assert row.id == 1
    assert row.monthly_budget_enabled is True
    assert row.monthly_budget_usd == Decimal("30.00")
    assert row.email_recipients_json == []
    assert row.digest_email_enabled is True
    assert row.failure_alerts_enabled is True
    assert row.budget_alerts_enabled is True
    assert row.notifications_started_at is not None
    assert row.last_test_email_at is None

    await db_session.commit()
    again = await get_or_create_app_settings(db_session)
    assert again.id == row.id
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run pytest tests/unit/test_app_settings.py tests/integration/test_app_settings.py -q`

Expected: FAIL because `researchflow.services.app_settings` and the three models do not exist.

- [ ] **Step 3: 增加枚举**

Append to `src/researchflow/enums.py`:

```python
class NotificationKind(StrEnum):
    RUN_DIGEST = "RUN_DIGEST"
    BUDGET_ALERT = "BUDGET_ALERT"


class NotificationStatus(StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
```

- [ ] **Step 4: 增加 ORM 模型**

At the top of `src/researchflow/models.py`, extend imports:

```python
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
```

Append after `Job`:

```python
class AppSettings(TimestampMixin, Base):
    __tablename__ = "app_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_app_settings_singleton"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    monthly_budget_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    monthly_budget_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("30.00"), nullable=False
    )
    email_recipients_json: Mapped[list] = mapped_column(
        JSONB, default=list, nullable=False
    )
    digest_email_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    failure_alerts_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    budget_alerts_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    notifications_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    last_test_email_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Digest(UUIDPkMixin, Base):
    __tablename__ = "digests"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_digests_run_id"),
        Index("ix_digests_watch_created", "watch_id", "created_at"),
    )

    watch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("watches.id"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id"), nullable=True
    )
    content_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Notification(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_notifications_event_key"),
        UniqueConstraint("digest_id", name="uq_notifications_digest_id"),
        Index("ix_notifications_status_created", "status", "created_at"),
        Index("ix_notifications_run_id", "run_id"),
        Index("ix_notifications_created_at", "created_at"),
    )

    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    event_key: Mapped[str] = mapped_column(String(300), nullable=False)
    watch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("watches.id"), nullable=True
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id"), nullable=True
    )
    digest_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("digests.id"), nullable=True
    )
    recipients_json: Mapped[list] = mapped_column(JSONB, nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    body_html: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    skip_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
```

- [ ] **Step 5: 编写迁移 0003**

Create `migrations/versions/0003_notifications_and_budget.py`:

```python
"""digests, notifications, and monthly budget settings

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-28 11:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "app_settings",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column(
            "monthly_budget_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "monthly_budget_usd",
            sa.Numeric(precision=12, scale=2),
            server_default=sa.text("30.00"),
            nullable=False,
        ),
        sa.Column(
            "email_recipients_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "digest_email_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "failure_alerts_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "budget_alerts_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "notifications_started_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column("last_test_email_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_app_settings_singleton"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "digests",
        sa.Column("watch_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version_id", sa.Uuid(), nullable=True),
        sa.Column(
            "content_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["dataset_version_id"], ["dataset_versions.id"]),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.ForeignKeyConstraint(["watch_id"], ["watches.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", name="uq_digests_run_id"),
    )
    op.create_index(
        "ix_digests_watch_created",
        "digests",
        ["watch_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "notifications",
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("event_key", sa.String(length=300), nullable=False),
        sa.Column("watch_id", sa.Uuid(), nullable=True),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("digest_id", sa.Uuid(), nullable=True),
        sa.Column(
            "recipients_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("subject", sa.String(length=500), nullable=False),
        sa.Column("body_text", sa.Text(), nullable=False),
        sa.Column("body_html", sa.Text(), nullable=False),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("skip_reason", sa.String(length=100), nullable=True),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["digest_id"], ["digests.id"]),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.ForeignKeyConstraint(["watch_id"], ["watches.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_key", name="uq_notifications_event_key"),
        sa.UniqueConstraint("digest_id", name="uq_notifications_digest_id"),
    )
    op.create_index(
        "ix_notifications_status_created",
        "notifications",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_notifications_run_id", "notifications", ["run_id"], unique=False
    )
    op.create_index(
        "ix_notifications_created_at", "notifications", ["created_at"], unique=False
    )
    op.execute(
        sa.text(
            """
            INSERT INTO app_settings (
                id, monthly_budget_enabled, monthly_budget_usd,
                email_recipients_json, digest_email_enabled,
                failure_alerts_enabled, budget_alerts_enabled,
                notifications_started_at, last_test_email_at,
                created_at, updated_at
            ) VALUES (
                1, true, 30.00, '[]'::jsonb, true, true, true,
                now(), NULL, now(), now()
            )
            """
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_notifications_created_at", table_name="notifications")
    op.drop_index("ix_notifications_run_id", table_name="notifications")
    op.drop_index("ix_notifications_status_created", table_name="notifications")
    op.drop_table("notifications")
    op.drop_index("ix_digests_watch_created", table_name="digests")
    op.drop_table("digests")
    op.drop_table("app_settings")
```

- [ ] **Step 6: 实现 `app_settings` 服务**

Create `src/researchflow/services/app_settings.py`:

```python
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.models import AppSettings, utcnow

MAX_EMAIL_RECIPIENTS = 20
DEFAULT_MONTHLY_BUDGET_USD = Decimal("30.00")
_TWO_PLACES = Decimal("0.01")


class AppSettingsError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def get_or_create_app_settings(
    session: AsyncSession,
    *,
    for_update: bool = False,
) -> AppSettings:
    now = utcnow()
    await session.execute(
        insert(AppSettings)
        .values(
            id=1,
            monthly_budget_enabled=True,
            monthly_budget_usd=DEFAULT_MONTHLY_BUDGET_USD,
            email_recipients_json=[],
            digest_email_enabled=True,
            failure_alerts_enabled=True,
            budget_alerts_enabled=True,
            notifications_started_at=now,
            last_test_email_at=None,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[AppSettings.id])
    )
    statement = (
        select(AppSettings)
        .where(AppSettings.id == 1)
        .execution_options(populate_existing=True)
    )
    if for_update:
        statement = statement.with_for_update()
    row = await session.scalar(statement)
    if row is None:
        raise RuntimeError("app_settings row could not be created")
    return row


def parse_recipients(raw: str) -> list[str]:
    recipients: list[str] = []
    seen: set[str] = set()
    for candidate in re.split(r"[\n,]+", raw):
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            validated = validate_email(candidate, check_deliverability=False)
        except EmailNotValidError as exc:
            raise AppSettingsError(
                "INVALID_RECIPIENT",
                f"收件人邮箱格式无效：{candidate}",
            ) from exc
        normalized = validated.normalized
        key = normalized.casefold()
        if key in seen:
            continue
        if len(recipients) >= MAX_EMAIL_RECIPIENTS:
            raise AppSettingsError(
                "TOO_MANY_RECIPIENTS",
                f"收件人最多 {MAX_EMAIL_RECIPIENTS} 个。",
            )
        seen.add(key)
        recipients.append(normalized)
    return recipients


def parse_monthly_budget(raw: str) -> Decimal:
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, ValueError) as exc:
        raise AppSettingsError(
            "INVALID_MONTHLY_BUDGET", "月度预算必须是大于 0 的数字。"
        ) from exc
    if not value.is_finite() or value <= 0:
        raise AppSettingsError(
            "INVALID_MONTHLY_BUDGET", "月度预算必须是大于 0 的数字。"
        )
    quantized = value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
    if quantized <= 0:
        raise AppSettingsError(
            "INVALID_MONTHLY_BUDGET", "月度预算至少为 0.01 美元。"
        )
    return quantized


def format_recipients(row: AppSettings | list[str]) -> str:
    recipients = row.email_recipients_json if isinstance(row, AppSettings) else row
    return "\n".join(str(value) for value in recipients)
```

- [ ] **Step 7: 运行本任务测试与 Ruff**

Run: `uv run pytest tests/unit/test_app_settings.py tests/integration/test_app_settings.py -q`

Expected: unit tests PASS；设置 `TEST_DATABASE_URL` 时集成测试 PASS，否则集成测试 SKIP。

Run: `uv run ruff check src/researchflow/enums.py src/researchflow/models.py src/researchflow/services/app_settings.py migrations/versions/0003_notifications_and_budget.py tests/unit/test_app_settings.py tests/integration/test_app_settings.py`

Expected: no errors.

- [ ] **Step 8: 提交**

```bash
git add src/researchflow/enums.py src/researchflow/models.py src/researchflow/services/app_settings.py migrations/versions/0003_notifications_and_budget.py tests/unit/test_app_settings.py tests/integration/test_app_settings.py
git commit -m "feat: add notification models and app settings"
```

### Task 3: 月度预算核心

**Files:**
- Create: `src/researchflow/services/budget.py`
- Test: `tests/unit/test_budget.py`
- Test: `tests/integration/test_budget_snapshot.py`

**Interfaces:**
- Consumes: `get_or_create_app_settings`、`ModelCall`、`Run`、`Job`、`Settings.plan_generation_reserve_usd`。
- Produces: `BUDGET_LOCK_KEY: int`；`MONTHLY_BUDGET_MESSAGE: str`；`BudgetExceeded(snapshot)`，属性 `code="MONTHLY_BUDGET_EXHAUSTED"`、`message`、`details={"budget": dict}`。
- Produces: `BudgetSnapshot(enabled, period, start_at, end_at, limit_usd, spent_usd, reserved_run_usd, reserved_plan_usd, requested_usd=None)`；只读属性 `reserved_usd`、`committed_usd`、`available_usd`、`overage_usd`；`with_request(requested)`、`as_dict(include_request=False)`。
- Produces: `budget_period(now=None) -> tuple[str, datetime, datetime]`；`acquire_budget_lock(session)`；`build_budget_snapshot(session, config, *, now=None)`；`ensure_within_budget(snapshot, requested_usd, *, source="unknown")`；`budget_alert_threshold(snapshot) -> int | None`；`money_str(value, places=2)`。

- [ ] **Step 1: 写失败的预算单元测试**

Create `tests/unit/test_budget.py`:

```python
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from researchflow.services.budget import (
    BudgetExceeded,
    BudgetSnapshot,
    budget_alert_threshold,
    budget_period,
    ensure_within_budget,
    money_str,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def snapshot(**overrides):
    values = {
        "enabled": True,
        "period": "2026-10",
        "start_at": datetime(2026, 9, 30, 16, 0, tzinfo=UTC),
        "end_at": datetime(2026, 10, 31, 16, 0, tzinfo=UTC),
        "limit_usd": Decimal("10.00"),
        "spent_usd": Decimal("2.00"),
        "reserved_run_usd": Decimal("3.00"),
        "reserved_plan_usd": Decimal("1.00"),
    }
    values.update(overrides)
    return BudgetSnapshot(**values)


def test_budget_period_uses_shanghai_calendar_month():
    period, start, end = budget_period(
        datetime(2026, 1, 31, 15, 59, tzinfo=UTC)
    )
    assert period == "2026-01"
    assert start == datetime(2025, 12, 31, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 1, 31, 16, 0, tzinfo=UTC)

    period, start, end = budget_period(
        datetime(2026, 1, 31, 16, 0, tzinfo=UTC)
    )
    assert period == "2026-02"
    assert start == datetime(2026, 1, 31, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 2, 28, 16, 0, tzinfo=UTC)


def test_budget_snapshot_totals_and_two_decimal_serialization():
    item = snapshot().with_request(Decimal("2.00"))
    assert item.reserved_usd == Decimal("4.00")
    assert item.committed_usd == Decimal("6.00")
    assert item.available_usd == Decimal("4.00")
    assert item.overage_usd == Decimal("0")
    assert item.as_dict(include_request=True) == {
        "enabled": True,
        "period": "2026-10",
        "limit_usd": "10.00",
        "spent_usd": "2.00",
        "reserved_usd": "4.00",
        "committed_usd": "6.00",
        "available_usd": "4.00",
        "overage_usd": "0.00",
        "requested_usd": "2.00",
    }


def test_budget_snapshot_reports_overage():
    item = snapshot(
        limit_usd=Decimal("5.00"),
        spent_usd=Decimal("4.00"),
        reserved_run_usd=Decimal("3.00"),
        reserved_plan_usd=Decimal("0"),
    )
    assert item.available_usd == Decimal("0")
    assert item.overage_usd == Decimal("2.00")


def test_ensure_within_budget_allows_equal_limit_but_not_over():
    item = snapshot(spent_usd=Decimal("5.50"))
    ensure_within_budget(item, Decimal("0.50"))

    with pytest.raises(BudgetExceeded) as exc_info:
        ensure_within_budget(item, Decimal("0.51"))
    error = exc_info.value
    assert error.code == "MONTHLY_BUDGET_EXHAUSTED"
    assert error.details["budget"]["requested_usd"] == "0.51"
    assert error.details["budget"]["committed_usd"] == "9.50"
    assert "月度预算不足" in error.message


def test_ensure_within_budget_skips_disabled_and_zero_budget():
    over = snapshot(limit_usd=Decimal("1.00"), spent_usd=Decimal("99.00"))
    ensure_within_budget(over, Decimal("0"))
    ensure_within_budget(
        snapshot(
            enabled=False,
            limit_usd=Decimal("1.00"),
            spent_usd=Decimal("99.00"),
        ),
        Decimal("5.00"),
    )


def test_budget_alert_threshold_uses_80_and_100_percent():
    assert budget_alert_threshold(snapshot()) is None
    assert budget_alert_threshold(snapshot(spent_usd=Decimal("3.99"))) is None
    assert budget_alert_threshold(snapshot(spent_usd=Decimal("4.00"))) == 80
    assert budget_alert_threshold(snapshot(spent_usd=Decimal("6.00"))) == 100
    assert budget_alert_threshold(snapshot(enabled=False, spent_usd=Decimal("10"))) is None


def test_money_str_quantizes_half_up():
    assert money_str(Decimal("1.005")) == "1.01"
    assert money_str(Decimal("0"), 4) == "0.0000"
```

- [ ] **Step 2: 写失败的快照数据库测试**

Create `tests/integration/test_budget_snapshot.py`:

```python
from datetime import timedelta
from decimal import Decimal

from researchflow.config import Settings
from researchflow.enums import JobStatus, RunStatus
from researchflow.models import (
    Job,
    ModelCall,
    PlanVersion,
    Run,
    Watch,
    utcnow,
)
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.budget import build_budget_snapshot


async def test_snapshot_uses_spent_plus_active_run_reserve_plus_plan_reserve(
    db_session,
):
    now = utcnow()
    watch = Watch(name="Budget", question="q", sources=[])
    db_session.add(watch)
    await db_session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json={},
    )
    db_session.add(plan)
    await db_session.flush()
    active_run = Run(
        watch_id=watch.id,
        mode="DELTA",
        status=RunStatus.SCREENING.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("3.00"),
        actual_cost_usd=Decimal("1.00"),
    )
    terminal_run = Run(
        watch_id=watch.id,
        mode="BASELINE",
        status=RunStatus.COMPLETED.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("5.00"),
        actual_cost_usd=Decimal("0"),
    )
    db_session.add_all([active_run, terminal_run])
    await db_session.flush()
    db_session.add_all(
        [
            ModelCall(
                watch_id=watch.id,
                run_id=active_run.id,
                stage="SCREENING",
                agent="screener",
                model="deepseek-flash",
                provider_model="deepseek-flash",
                cost_usd=Decimal("2.50"),
                prompt_version="screen.v1",
                input_hash="current",
                created_at=now,
            ),
            ModelCall(
                watch_id=watch.id,
                stage="SCREENING",
                agent="screener",
                model="deepseek-flash",
                provider_model="deepseek-flash",
                cost_usd=Decimal("9.00"),
                prompt_version="screen.v1",
                input_hash="old",
                created_at=now - timedelta(days=40),
            ),
            Job(
                kind="generate_plan",
                payload={},
                status=JobStatus.PENDING.value,
            ),
            Job(
                kind="generate_plan",
                payload={},
                status=JobStatus.RUNNING.value,
            ),
            Job(
                kind="generate_plan",
                payload={},
                status=JobStatus.SUCCEEDED.value,
            ),
        ]
    )
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.monthly_budget_usd = Decimal("10.00")
    await db_session.commit()

    config = Settings(
        _env_file=None,
        plan_generation_reserve_usd=Decimal("1.00"),
    )
    snapshot = await build_budget_snapshot(db_session, config, now=now)

    assert snapshot.enabled is True
    assert snapshot.spent_usd == Decimal("2.50")
    assert snapshot.reserved_run_usd == Decimal("2.00")
    assert snapshot.reserved_plan_usd == Decimal("2.00")
    assert snapshot.reserved_usd == Decimal("4.00")
    assert snapshot.committed_usd == Decimal("6.50")
    assert snapshot.available_usd == Decimal("3.50")
    assert snapshot.as_dict()["spent_usd"] == "2.50"

    app_settings.monthly_budget_enabled = False
    await db_session.commit()
    disabled = await build_budget_snapshot(db_session, config, now=now)
    assert disabled.enabled is False
    assert disabled.committed_usd == Decimal("6.50")
```

- [ ] **Step 3: 运行测试确认失败**

Run: `uv run pytest tests/unit/test_budget.py tests/integration/test_budget_snapshot.py -q`

Expected: FAIL because `researchflow.services.budget` does not exist.

- [ ] **Step 4: 实现 budget 服务**

Create `src/researchflow/services/budget.py`:

```python
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.enums import JobStatus
from researchflow.models import Job, ModelCall, Run, utcnow
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.state import TERMINAL_RUN_STATUSES

logger = logging.getLogger(__name__)
BUDGET_LOCK_KEY = 73300120261028
MONTHLY_BUDGET_MESSAGE = (
    "月度预算不足，未创建本次工作。请到设置页调整月度上限。"
)
SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class BudgetSnapshot:
    enabled: bool
    period: str
    start_at: datetime
    end_at: datetime
    limit_usd: Decimal
    spent_usd: Decimal
    reserved_run_usd: Decimal
    reserved_plan_usd: Decimal
    requested_usd: Decimal | None = None

    @property
    def reserved_usd(self) -> Decimal:
        return self.reserved_run_usd + self.reserved_plan_usd

    @property
    def committed_usd(self) -> Decimal:
        return self.spent_usd + self.reserved_usd

    @property
    def available_usd(self) -> Decimal:
        return max(self.limit_usd - self.committed_usd, Decimal("0"))

    @property
    def overage_usd(self) -> Decimal:
        return max(self.committed_usd - self.limit_usd, Decimal("0"))

    def with_request(self, requested: Decimal) -> "BudgetSnapshot":
        return replace(self, requested_usd=requested)

    def as_dict(self, include_request: bool = False) -> dict:
        values = {
            "enabled": self.enabled,
            "period": self.period,
            "limit_usd": money_str(self.limit_usd),
            "spent_usd": money_str(self.spent_usd),
            "reserved_usd": money_str(self.reserved_usd),
            "committed_usd": money_str(self.committed_usd),
            "available_usd": money_str(self.available_usd),
            "overage_usd": money_str(self.overage_usd),
        }
        if include_request:
            values["requested_usd"] = (
                money_str(self.requested_usd)
                if self.requested_usd is not None
                else None
            )
        return values


class BudgetExceeded(RuntimeError):
    code = "MONTHLY_BUDGET_EXHAUSTED"
    message = MONTHLY_BUDGET_MESSAGE

    def __init__(self, snapshot: BudgetSnapshot) -> None:
        super().__init__(self.message)
        self.snapshot = snapshot
        self.details = {"budget": snapshot.as_dict(include_request=True)}


def money_str(value: Decimal | int | float | None, places: int = 2) -> str:
    amount = value if isinstance(value, Decimal) else Decimal(str(value or 0))
    quantum = Decimal(1).scaleb(-places)
    return f"{amount.quantize(quantum, rounding=ROUND_HALF_UP):.{places}f}"


def budget_period(now: datetime | None = None) -> tuple[str, datetime, datetime]:
    current = now or utcnow()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    local = current.astimezone(SHANGHAI)
    start_local = datetime(local.year, local.month, 1, tzinfo=SHANGHAI)
    if local.month == 12:
        end_local = datetime(local.year + 1, 1, 1, tzinfo=SHANGHAI)
    else:
        end_local = datetime(local.year, local.month + 1, 1, tzinfo=SHANGHAI)
    period = f"{local.year:04d}-{local.month:02d}"
    return period, start_local.astimezone(UTC), end_local.astimezone(UTC)


async def acquire_budget_lock(session: AsyncSession) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": BUDGET_LOCK_KEY},
    )


async def build_budget_snapshot(
    session: AsyncSession,
    config: Settings,
    *,
    now: datetime | None = None,
) -> BudgetSnapshot:
    app_settings = await get_or_create_app_settings(session)
    period, start_at, end_at = budget_period(now)

    spent = await session.scalar(
        select(func.coalesce(func.sum(ModelCall.cost_usd), 0)).where(
            ModelCall.created_at >= start_at,
            ModelCall.created_at < end_at,
        )
    )
    run_reserve = await session.scalar(
        select(
            func.coalesce(
                func.sum(
                    func.greatest(
                        Run.budget_limit_usd - Run.actual_cost_usd,
                        0,
                    )
                ),
                0,
            )
        ).where(~Run.status.in_(TERMINAL_RUN_STATUSES))
    )
    plan_job_count = await session.scalar(
        select(func.count(Job.id)).where(
            Job.kind == "generate_plan",
            Job.status.in_(
                [JobStatus.PENDING.value, JobStatus.RUNNING.value]
            ),
        )
    )
    spent_usd = Decimal(str(spent or 0))
    reserved_run_usd = Decimal(str(run_reserve or 0))
    reserved_plan_usd = Decimal(plan_job_count or 0) * (
        config.plan_generation_reserve_usd
    )
    return BudgetSnapshot(
        enabled=bool(app_settings.monthly_budget_enabled),
        period=period,
        start_at=start_at,
        end_at=end_at,
        limit_usd=Decimal(app_settings.monthly_budget_usd),
        spent_usd=spent_usd,
        reserved_run_usd=reserved_run_usd,
        reserved_plan_usd=reserved_plan_usd,
    )


def ensure_within_budget(
    snapshot: BudgetSnapshot,
    requested_usd: Decimal,
    *,
    source: str = "unknown",
) -> None:
    if requested_usd < 0:
        raise ValueError("requested_usd must be non-negative")
    if not snapshot.enabled or requested_usd == 0:
        return
    if snapshot.committed_usd + requested_usd > snapshot.limit_usd:
        logger.warning(
            "monthly budget blocked source=%s code=%s period=%s "
            "requested_usd=%s committed_usd=%s limit_usd=%s",
            source,
            BudgetExceeded.code,
            snapshot.period,
            money_str(requested_usd),
            money_str(snapshot.committed_usd),
            money_str(snapshot.limit_usd),
        )
        raise BudgetExceeded(snapshot.with_request(requested_usd))


def budget_alert_threshold(snapshot: BudgetSnapshot) -> int | None:
    if not snapshot.enabled:
        return None
    if snapshot.committed_usd >= snapshot.limit_usd:
        return 100
    if snapshot.committed_usd >= snapshot.limit_usd * Decimal("0.8"):
        return 80
    return None
```

- [ ] **Step 5: 运行本任务测试与 Ruff**

Run: `uv run pytest tests/unit/test_budget.py tests/integration/test_budget_snapshot.py -q`

Expected: PASS（未设置 `TEST_DATABASE_URL` 时集成测试 SKIP）。

Run: `uv run ruff check src/researchflow/services/budget.py tests/unit/test_budget.py tests/integration/test_budget_snapshot.py`

Expected: no errors.

- [ ] **Step 6: 提交**

```bash
git add src/researchflow/services/budget.py tests/unit/test_budget.py tests/integration/test_budget_snapshot.py
git commit -m "feat: add monthly budget snapshot and guard"
```

### Task 4: 手动与定时 Run 的月度预算阻止

**Files:**
- Modify: `src/researchflow/services/runs.py`
- Modify: `src/researchflow/services/scheduling.py`
- Modify: `src/researchflow/api/runs.py`
- Test: `tests/integration/test_budget_enforcement.py`

**Interfaces:**
- Consumes: Task 3 `acquire_budget_lock`、`build_budget_snapshot`、`ensure_within_budget`、`BudgetExceeded`；Task 2 `Settings`。
- Produces: `create_run(..., settings: Settings | None = None)`；`create_baseline_run(..., settings=None)`；`create_delta_run(..., settings=None)`。传入 `settings` 时在 Watch 锁前获取预算 advisory lock，并在所有现有校验通过、创建 Run/Job 之前检查已解析 Run 预算；不传时保持旧行为。
- Produces: `SCHEDULER_SKIP_CODES` 包含 `MONTHLY_BUDGET_EXHAUSTED`；`enqueue_due_runs` 传 `settings` 并捕获 `BudgetExceeded`。
- Produces: Run API 409 body `{"code":"MONTHLY_BUDGET_EXHAUSTED","message":"...","budget":{...}}`；`_error(code, status_code, *, message=None, details=None)`。

- [ ] **Step 1: 写失败的预算阻止测试**

Create `tests/integration/test_budget_enforcement.py`:

```python
from datetime import UTC, datetime
from decimal import Decimal

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import WatchStatus
from researchflow.main import create_app
from researchflow.models import (
    Job,
    ModelCall,
    PlanVersion,
    Run,
    SchemaVersion,
    SourceCheckpoint,
    Watch,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.scheduling import enqueue_due_runs


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class NeverCalledGateway:
    async def complete_json(self, **kwargs):
        raise AssertionError("gateway must not be called")


def make_services() -> Services:
    return Services(
        settings=Settings(_env_file=None, app_base_url="http://test"),
        gateway=NeverCalledGateway(),
        connectors={},
    )


def make_app(services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return app


async def seed_active_watch(session) -> Watch:
    watch = Watch(
        name="Budget",
        question="Does it fit?",
        sources=["openalex"],
        status=WatchStatus.ACTIVE.value,
        schedule_json={
            "frequency": "daily",
            "day": "SUN",
            "time": "00:00",
            "timezone": "Asia/Shanghai",
            "catch_up": True,
        },
    )
    session.add(watch)
    await session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json={},
    )
    schema = SchemaVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        fields_json=[],
    )
    session.add_all([plan, schema])
    await session.flush()
    watch.active_plan_version_id = plan.id
    watch.active_schema_version_id = schema.id
    await session.commit()
    return watch


async def spend(session, watch, amount: str) -> None:
    session.add(
        ModelCall(
            watch_id=watch.id,
            stage="SCREENING",
            agent="screener",
            model="deepseek-flash",
            provider_model="deepseek-flash",
            cost_usd=Decimal(amount),
            prompt_version="screen.v1",
            input_hash=f"hash-{amount}",
        )
    )
    await session.commit()


async def set_cap(session, *, amount: Decimal, enabled: bool = True) -> None:
    row = await get_or_create_app_settings(session)
    row.monthly_budget_enabled = enabled
    row.monthly_budget_usd = amount
    await session.commit()


async def test_manual_run_is_blocked_and_creates_no_run_or_job(db_session):
    watch = await seed_active_watch(db_session)
    await spend(db_session, watch, "5.00")
    await set_cap(db_session, amount=Decimal("5.00"))
    services = make_services()
    app = make_app(services, db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/runs",
            json={"mode": "BASELINE", "budget_limit_usd": "3.00"},
        )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "MONTHLY_BUDGET_EXHAUSTED"
    assert "设置页" in body["message"]
    assert body["budget"]["enabled"] is True
    assert body["budget"]["spent_usd"] == "5.00"
    assert body["budget"]["requested_usd"] == "3.00"
    assert await db_session.scalar(select(func.count(Run.id))) == 0
    assert await db_session.scalar(select(func.count(Job.id))) == 0


async def test_zero_budget_run_is_allowed_when_committed_exceeds_cap(db_session):
    watch = await seed_active_watch(db_session)
    await spend(db_session, watch, "5.00")
    await set_cap(db_session, amount=Decimal("5.00"))
    app = make_app(make_services(), db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/runs",
            json={"mode": "BASELINE", "budget_limit_usd": "0"},
        )

    assert response.status_code == 202
    assert response.json()["budget_limit_usd"] == 0.0
    run = await db_session.scalar(select(Run))
    assert run is not None
    assert run.budget_limit_usd == Decimal("0.0000")


async def test_disabled_monthly_budget_allows_run(db_session):
    watch = await seed_active_watch(db_session)
    await spend(db_session, watch, "5.00")
    await set_cap(
        db_session, amount=Decimal("1.00"), enabled=False
    )
    app = make_app(make_services(), db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/runs",
            json={"mode": "BASELINE", "budget_limit_usd": "3.00"},
        )

    assert response.status_code == 202
    assert await db_session.scalar(select(func.count(Run.id))) == 1


async def test_scheduled_delta_skips_when_budget_is_exhausted(
    db_session, db_factory
):
    watch = await seed_active_watch(db_session)
    plan_id = watch.active_plan_version_id
    db_session.add(
        SourceCheckpoint(
            watch_id=watch.id,
            source="openalex",
            query_hash="q",
            plan_version_id=plan_id,
            high_watermark=watch.created_at.date(),
        )
    )
    await spend(db_session, watch, "5.00")
    await set_cap(db_session, amount=Decimal("5.00"))
    await db_session.commit()
    services = make_services()

    created = await enqueue_due_runs(
        db_factory,
        services,
        now=datetime.now(UTC),
    )

    assert created == []
    assert await db_session.scalar(select(func.count(Run.id))) == 0
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "execute_baseline")
        )
        == 0
    )
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run pytest tests/integration/test_budget_enforcement.py -q`

Expected: FAIL because the API ignores the monthly cap and `create_run` has no `settings` keyword.

- [ ] **Step 3: 在 Run 服务中加入锁与检查**

In `src/researchflow/services/runs.py`, add imports:

```python
from researchflow.services.budget import (
    BudgetExceeded,
    acquire_budget_lock,
    build_budget_snapshot,
    ensure_within_budget,
)
```

Change `create_run` from:

```python
async def create_run(
    session: AsyncSession,
    watch: Watch,
    *,
    mode: RunMode = RunMode.BASELINE,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    trigger_type: str = "MANUAL",
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
) -> Run:
    if mode not in {RunMode.BASELINE, RunMode.DELTA}:
        raise RunError("UNSUPPORTED_RUN_MODE")

    # Ignore the caller's possibly stale Watch for every decision. Lock the
    # row (FOR NO KEY UPDATE, compatible with paid-call FK key-share locks)
    # and refresh it, holding the lock through commit.
    watch_id = watch.id
    locked_watch = await session.scalar(
```

to:

```python
async def create_run(
    session: AsyncSession,
    watch: Watch,
    *,
    mode: RunMode = RunMode.BASELINE,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    trigger_type: str = "MANUAL",
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> Run:
    if mode not in {RunMode.BASELINE, RunMode.DELTA}:
        raise RunError("UNSUPPORTED_RUN_MODE")

    # Monthly budget lock precedes the Watch lock. Legacy direct callers omit
    # settings and therefore keep the pre-budget behavior.
    if settings is not None:
        await acquire_budget_lock(session)

    # Ignore the caller's possibly stale Watch for every decision. Lock the
    # row (FOR NO KEY UPDATE, compatible with paid-call FK key-share locks)
    # and refresh it, holding the lock through commit.
    watch_id = watch.id
    locked_watch = await session.scalar(
```

After the DELTA baseline check and before the comment that constructs the Run, insert:

```python
    if settings is not None:
        snapshot = await build_budget_snapshot(session, settings)
        try:
            ensure_within_budget(snapshot, resolved_budget, source="run")
        except BudgetExceeded:
            await session.rollback()
            raise

    # Settings are resolved by the runner. The plan/schema/model snapshot keeps
```

The resulting block must read:

```python
    if mode == RunMode.DELTA:
        existing_checkpoint = await session.scalar(
            select(SourceCheckpoint.id)
            .where(SourceCheckpoint.watch_id == locked_watch.id)
            .limit(1)
        )
        if existing_checkpoint is None and locked_watch.current_dataset_version_id is None:
            await session.rollback()
            raise RunError("DELTA_REQUIRES_BASELINE")

    if settings is not None:
        snapshot = await build_budget_snapshot(session, settings)
        try:
            ensure_within_budget(snapshot, resolved_budget, source="run")
        except BudgetExceeded:
            await session.rollback()
            raise

    # Settings are resolved by the runner. The plan/schema/model snapshot keeps
    # a queued run stable if the Watch is edited before the worker starts.
    run = Run(
```

Change both wrappers to accept and forward `settings`:

```python
async def create_baseline_run(
    session: AsyncSession,
    watch: Watch,
    *,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    trigger_type: str = "MANUAL",
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> Run:
    return await create_run(
        session,
        watch,
        mode=RunMode.BASELINE,
        budget_limit_usd=budget_limit_usd,
        idempotency_key=idempotency_key,
        trigger_type=trigger_type,
        screen_model=screen_model,
        screen_prompt_version=screen_prompt_version,
        settings=settings,
    )


async def create_delta_run(
    session: AsyncSession,
    watch: Watch,
    *,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    trigger_type: str = "MANUAL",
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> Run:
    return await create_run(
        session,
        watch,
        mode=RunMode.DELTA,
        budget_limit_usd=budget_limit_usd,
        idempotency_key=idempotency_key,
        trigger_type=trigger_type,
        screen_model=screen_model,
        screen_prompt_version=screen_prompt_version,
        settings=settings,
    )
```

- [ ] **Step 4: API 传递设置并序列化预算错误**

In `src/researchflow/api/runs.py`, add:

```python
from researchflow.services.budget import BudgetExceeded
```

Replace `_error`:

```python
def _error(
    code: str,
    status_code: int,
    *,
    message: str | None = None,
    details: dict | None = None,
) -> JSONResponse:
    content: dict = {"code": code}
    if message is not None:
        content["message"] = message
    if details:
        content.update(details)
    return JSONResponse(status_code=status_code, content=content)
```

Replace the create endpoint try/except block with:

```python
    try:
        factory = (
            create_delta_run if payload.mode == "DELTA" else create_baseline_run
        )
        run = await factory(
            session,
            watch,
            budget_limit_usd=payload.budget_limit_usd,
            idempotency_key=payload.idempotency_key,
            screen_model=services.settings.deepseek_flash_model,
            screen_prompt_version=SCREEN_PROMPT_VERSION,
            settings=services.settings,
        )
    except RunError as exc:
        return _run_error(exc)
    except BudgetExceeded as exc:
        return _error(
            exc.code,
            409,
            message=exc.message,
            details=exc.details,
        )
    return run_out(run)
```

- [ ] **Step 5: 调度器传递设置并跳过预算不足**

In `src/researchflow/services/scheduling.py`, add:

```python
from researchflow.services.budget import BudgetExceeded
from researchflow.services.runs import RunError, create_delta_run
```

Replace the existing runs import accordingly, and add the skip code:

```python
SCHEDULER_SKIP_CODES = {
    "DELTA_REQUIRES_BASELINE",
    "MONTHLY_BUDGET_EXHAUSTED",
    "PLAN_NOT_APPROVED",
    "RUN_IN_PROGRESS",
    "SCHEMA_NOT_ACTIVE",
    "WATCH_ARCHIVED",
    "WATCH_NOT_ACTIVE",
}
```

In `enqueue_due_runs`, pass settings and catch both errors:

```python
            try:
                run = await create_delta_run(
                    session,
                    watch,
                    idempotency_key=key,
                    trigger_type="SCHEDULE",
                    screen_model=settings.deepseek_flash_model,
                    settings=settings,
                )
            except RunError as exc:
                if exc.code not in SCHEDULER_SKIP_CODES:
                    logger.warning(
                        "scheduled DELTA skipped for watch %s: %s", watch_id, exc.code
                    )
                continue
            except BudgetExceeded as exc:
                logger.warning(
                    "scheduled DELTA skipped for watch %s: %s", watch_id, exc.code
                )
                continue
```

- [ ] **Step 6: 运行本任务测试与相关回归**

Run: `uv run pytest tests/integration/test_budget_enforcement.py tests/integration/test_delta_runs.py tests/integration/test_watch_plan_flow.py -q`

Expected: PASS（未设置 `TEST_DATABASE_URL` 时 SKIP）。现有 Run 创建测试若直接调用服务且不传 settings，行为不变；API 路径进入月度检查。

Run: `uv run ruff check src/researchflow/services/runs.py src/researchflow/services/scheduling.py src/researchflow/api/runs.py tests/integration/test_budget_enforcement.py`

Expected: no errors.

- [ ] **Step 7: 提交**

```bash
git add src/researchflow/services/runs.py src/researchflow/services/scheduling.py src/researchflow/api/runs.py tests/integration/test_budget_enforcement.py
git commit -m "feat: enforce monthly budget for runs"
```

### Task 5: 计划生成原子性与计划批准预算

**Files:**
- Modify: `src/researchflow/services/plans.py`
- Modify: `src/researchflow/api/plans.py`
- Modify: `tests/integration/test_plan_generation.py`
- Modify: `tests/integration/test_plan_impact.py`
- Test: `tests/integration/test_plan_budget.py`

**Interfaces:**
- Consumes: Task 3 `acquire_budget_lock`、`build_budget_snapshot`、`ensure_within_budget`、`BudgetExceeded`。
- Produces: `create_plan_request(session, watch_id, *, settings: Settings | None = None) -> PlanVersion`；成功时同一个事务内创建 Plan 与 `generate_plan` Job，失败时两者都不存在。
- Produces: `activate_plan(..., settings: Settings | None = None) -> SchemaVersion`；在任何 Plan / Schema / Watch / Checkpoint / Run / Job 写入前计算并检查后续运行预算；失败时整个事务回滚，计划保持 `VALIDATED`。
- Produces: `_requested_followup_budget(watch, *, apply_mode, auto_paper_ids) -> Decimal | None`；`_create_followup_run(..., budget: Decimal, ...)` 不再自行解析预算。
- Produces: Plans API `request_plan` 接收 `ServicesDep`，返回同一事务 Job 的 id；Plan 与批准 API 的 409 均包含 `code/message/budget`。

- [ ] **Step 1: 为计划请求原子性补失败测试**

In `tests/integration/test_plan_generation.py`, replace the existing `from researchflow.models import ModelCall, PlanVersion, Watch` line with the following (do not add a second models import), then append tests:

```python
from researchflow.models import Job, ModelCall, PlanVersion, Watch
```

```python
@pytest.mark.asyncio
async def test_plan_request_creates_plan_and_worker_job_atomically(db_session):
    watch = await make_watch(db_session)

    plan = await create_plan_request(db_session, watch.id)

    job = await db_session.scalar(
        select(Job).where(
            Job.kind == "generate_plan",
            Job.payload["plan_version_id"].astext == str(plan.id),
        )
    )
    assert job is not None
    assert job.status == "PENDING"
    assert job.payload == {"plan_version_id": str(plan.id)}
```

- [ ] **Step 2: 写 API 预算阻止的失败测试**

Create `tests/integration/test_plan_budget.py`:

```python
from decimal import Decimal

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import WatchStatus
from researchflow.main import create_app
from researchflow.models import Job, ModelCall, PlanVersion, Watch
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class NeverCalledGateway:
    async def complete_json(self, **kwargs):
        raise AssertionError("gateway must not be called")


def make_services() -> Services:
    return Services(
        settings=Settings(
            _env_file=None,
            app_base_url="http://test",
            plan_generation_reserve_usd=Decimal("1.00"),
        ),
        gateway=NeverCalledGateway(),
        connectors={},
    )


async def test_plan_request_returns_409_and_writes_nothing(db_session):
    watch = Watch(
        name="Budgeted plan",
        question="Will it generate?",
        sources=["openalex"],
        status=WatchStatus.DRAFT.value,
    )
    db_session.add(watch)
    await db_session.flush()
    row = await get_or_create_app_settings(db_session)
    row.monthly_budget_usd = Decimal("1.00")
    db_session.add(
        ModelCall(
            watch_id=watch.id,
            stage="PLAN",
            agent="planner",
            model="deepseek-v4-pro",
            provider_model="deepseek-v4-pro",
            cost_usd=Decimal("1.00"),
            prompt_version="plan.v2",
            input_hash="spent",
        )
    )
    await db_session.commit()
    services = make_services()
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/api/v1/watches/{watch.id}/plans")

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "MONTHLY_BUDGET_EXHAUSTED"
    assert body["budget"]["requested_usd"] == "1.00"
    assert body["budget"]["spent_usd"] == "1.00"
    assert (
        await db_session.scalar(select(func.count()).select_from(PlanVersion))
        == 0
    )
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "generate_plan")
        )
        == 0
    )
```

- [ ] **Step 3: 写计划批准预算与回滚的失败测试**

Modify `tests/integration/test_plan_impact.py`: replace only the existing `from researchflow.models import (...)` block with the following final block (all existing names retained plus `ModelCall`), then add the new app_settings import; leave every other existing import unchanged:

```python
from researchflow.models import (
    DatasetVersion,
    Job,
    ModelCall,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    SchemaVersion,
    SourceCheckpoint,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.services.app_settings import get_or_create_app_settings
```

Append tests:

```python
async def exhaust_budget(db_session, watch, *, cap: str = "1.00") -> None:
    row = await get_or_create_app_settings(db_session)
    row.monthly_budget_usd = Decimal(cap)
    db_session.add(
        ModelCall(
            watch_id=watch.id,
            stage="PLAN",
            agent="planner",
            model="deepseek-v4-pro",
            provider_model="deepseek-v4-pro",
            cost_usd=Decimal(cap),
            prompt_version="plan.v2",
            input_hash=f"exhaust-{watch.id}",
            created_at=utcnow(),
        )
    )
    await db_session.commit()


@pytest.mark.parametrize(
    ("apply_mode", "requested"),
    [
        ("RESCREEN_EXISTING", "2.00"),
        ("REBUILD_BASELINE", "7.50"),
    ],
)
@pytest.mark.asyncio
async def test_plan_approval_budget_failure_rolls_back_every_write(
    db_session, apply_mode, requested
):
    watch, _, _ = await seed_library(db_session)
    replacement = await add_replacement_plan(db_session, watch)
    replacement_id = replacement.id
    watch_id = watch.id
    await exhaust_budget(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        response = await approve_via_api(
            client,
            watch,
            apply_mode=apply_mode,
            preview_id=preview["preview_id"],
        )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "MONTHLY_BUDGET_EXHAUSTED"
    assert body["budget"]["requested_usd"] == requested

    await db_session.refresh(watch)
    await db_session.refresh(replacement)
    assert replacement.status == PlanStatus.VALIDATED.value
    assert watch.status == WatchStatus.ACTIVE.value
    assert watch.active_plan_version_id != replacement.id
    assert (
        await db_session.scalar(select(func.count()).select_from(SchemaVersion))
        == 0
    )
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 1
    assert await db_session.scalar(select(func.count()).select_from(Job)) == 0
    assert (
        await db_session.scalar(
            select(func.count()).select_from(SourceCheckpoint)
        )
        == 1
    )
    run = await db_session.scalar(
        select(Run).where(Run.watch_id == watch_id)
    )
    assert run is not None
    plan = await db_session.get(PlanVersion, replacement_id)
    assert plan is not None


@pytest.mark.asyncio
async def test_future_only_approval_is_allowed_when_budget_is_exhausted(
    db_session,
):
    watch, _, _ = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    await exhaust_budget(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        response = await approve_via_api(
            client,
            watch,
            apply_mode="FUTURE_ONLY",
            preview_id=preview["preview_id"],
        )

    assert response.status_code == 200
    assert response.json()["run_id"] is None


@pytest.mark.asyncio
async def test_rescreen_without_auto_papers_is_allowed_when_budget_is_exhausted(
    db_session,
):
    watch, _, _ = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    papers = list(
        await db_session.scalars(
            select(WatchPaper).where(WatchPaper.watch_id == watch.id)
        )
    )
    for paper in papers:
        paper.decision_source = DecisionSource.HUMAN.value
    await db_session.commit()
    await exhaust_budget(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        assert preview["rescreen"]["eligible"] == 0
        response = await approve_via_api(
            client,
            watch,
            apply_mode="RESCREEN_EXISTING",
            preview_id=preview["preview_id"],
        )

    assert response.status_code == 200
    assert response.json()["run_id"] is None
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 1
```

- [ ] **Step 4: 运行测试确认失败**

Run: `uv run pytest tests/integration/test_plan_generation.py::test_plan_request_creates_plan_and_worker_job_atomically tests/integration/test_plan_budget.py tests/integration/test_plan_impact.py -q`

Expected: FAIL because plan creation still commits before the API enqueues a Job, and approval writes before checking the budget.

- [ ] **Step 5: 修改计划创建服务**

In `src/researchflow/services/plans.py`, add imports:

```python
from researchflow.config import Settings
from researchflow.services.budget import (
    BudgetExceeded,
    acquire_budget_lock,
    build_budget_snapshot,
    ensure_within_budget,
)
```

Replace `create_plan_request` with:

```python
async def create_plan_request(
    session: AsyncSession,
    watch_id: uuid.UUID,
    *,
    settings: Settings | None = None,
) -> PlanVersion:
    if settings is not None:
        await acquire_budget_lock(session)
    watch = await _lock_writable_watch(session, watch_id)
    plans = await _lock_watch_plans(session, watch_id)

    if settings is not None:
        snapshot = await build_budget_snapshot(session, settings)
        try:
            ensure_within_budget(
                snapshot,
                settings.plan_generation_reserve_usd,
                source="plan_request",
            )
        except BudgetExceeded:
            await session.rollback()
            raise

    for old in plans:
        if old.status in (PlanStatus.DRAFT.value, PlanStatus.VALIDATED.value):
            old.status = PlanStatus.SUPERSEDED.value
    if watch.status == WatchStatus.PILOT_READY.value:
        # The new head has no pilot; a piloted watch is no longer ready.
        # ACTIVE is never demoted; the locked row decides, not a stale read.
        watch.status = WatchStatus.DRAFT.value

    version = max((old.version for old in plans), default=0) + 1
    plan = PlanVersion(
        watch_id=watch_id,
        version=version,
        status=PlanStatus.DRAFT.value,
        plan_json={},
        validation_json={},
        pilot_json={},
        impact_preview_json={},
    )
    session.add(plan)
    await session.flush()
    session.add(
        Job(
            kind="generate_plan",
            payload={"plan_version_id": str(plan.id)},
        )
    )
    await session.commit()
    await session.refresh(plan)
    return plan
```

- [ ] **Step 6: 让批准在写入前解析并检查后续运行预算**

Add this helper after `_resolve_followup_budget`:

```python
def _requested_followup_budget(
    watch: Watch,
    *,
    apply_mode: str,
    auto_paper_ids: list[uuid.UUID],
) -> Decimal | None:
    if apply_mode == "FUTURE_ONLY":
        return None
    if apply_mode == "RESCREEN_EXISTING":
        if not auto_paper_ids:
            return None
        budget_key = "rescreen_usd"
    else:
        budget_key = "baseline_usd"
    budget_config = watch.budget_json or {}
    raw_budget = budget_config.get(
        budget_key, DEFAULT_BASELINE_BUDGET_USD
    )
    return _resolve_followup_budget(raw_budget)
```

Change `_create_followup_run` signature and body. The new signature is:

```python
async def _create_followup_run(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    schema: SchemaVersion,
    *,
    apply_mode: str,
    auto_paper_ids: list[uuid.UUID],
    budget: Decimal,
    screen_model: str,
    screen_prompt_version: str,
) -> Run | None:
```

Inside it, replace the budget resolution block:

```python
    budget_config = watch.budget_json or {}
    raw_budget = budget_config.get(budget_key, DEFAULT_BASELINE_BUDGET_USD)
    budget = _resolve_followup_budget(raw_budget)
```

with nothing. Keep `budget_key` assignments only if they are still used to derive `mode` and targets; delete their assignment once it is no longer needed. The body must create the Run with the passed `budget`:

```python
    run = Run(
        watch_id=watch.id,
        mode=mode,
        backfill_kind=backfill_kind,
        target_paper_ids=target_paper_ids,
        trigger_type="MANUAL",
        plan_version_id=plan.id,
        schema_version_id=schema.id,
        budget_limit_usd=budget,
        snapshot_json={
            "plan": plan.plan_json,
            "schema": schema.fields_json,
            "models": {"screen": screen_model},
            "prompts": {"screen": screen_prompt_version},
            "apply_mode": apply_mode,
        },
        idempotency_key=f"apply:{plan.id}:{apply_mode}",
    )
```

In `activate_plan`, add the optional parameter:

```python
async def activate_plan(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    *,
    apply_mode: str | None = None,
    preview_id: str | None = None,
    overlap_days: int = 14,
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> SchemaVersion:
    if settings is not None:
        await acquire_budget_lock(session)
```

Immediately before the line `has_dataset = locked_watch.current_dataset_version_id is not None`, initialize the variable so the later call can always see it:

```python
    followup_budget: Decimal | None = None
```

Then, immediately after the `auto_paper_ids` query inside the `if has_dataset:` block, and before the `if locked_watch.active_plan_version_id:` block, add:

```python
        try:
            followup_budget = _requested_followup_budget(
                locked_watch,
                apply_mode=apply_mode or "FUTURE_ONLY",
                auto_paper_ids=auto_paper_ids,
            )
        except ApprovalError:
            await session.rollback()
            raise
        if settings is not None and followup_budget is not None:
            snapshot = await build_budget_snapshot(session, settings)
            try:
                ensure_within_budget(
                    snapshot, followup_budget, source="plan_approval"
                )
            except BudgetExceeded:
                await session.rollback()
                raise
```

At the end of `activate_plan`, replace:

```python
        await _create_followup_run(
            session,
            locked_watch,
            locked_plan,
            schema,
            apply_mode=apply_mode or "FUTURE_ONLY",
            auto_paper_ids=auto_paper_ids,
            screen_model=screen_model,
            screen_prompt_version=screen_prompt_version,
        )
```

with:

```python
        if followup_budget is not None:
            await _create_followup_run(
                session,
                locked_watch,
                locked_plan,
                schema,
                apply_mode=apply_mode or "FUTURE_ONLY",
                auto_paper_ids=auto_paper_ids,
                budget=followup_budget,
                screen_model=screen_model,
                screen_prompt_version=screen_prompt_version,
            )
```

The final ordering inside `activate_plan` must be: budget advisory lock → Watch lock → Plan lock → lifecycle / preview / active-run validation → followup budget resolution → monthly check → all mutations → followup Run/Job → commit.

- [ ] **Step 7: 修改 Plans API**

In `src/researchflow/api/plans.py`, add:

```python
from researchflow.services.budget import BudgetExceeded
```

Replace `_error`:

```python
def _error(
    code: str,
    status_code: int,
    *,
    message: str | None = None,
    details: dict | None = None,
) -> JSONResponse:
    content: dict = {"code": code}
    if message is not None:
        content["message"] = message
    if details:
        content.update(details)
    return JSONResponse(status_code=status_code, content=content)
```

Replace `request_plan`:

```python
@router.post("/{watch_id}/plans", status_code=202)
async def request_plan(
    watch_id: uuid.UUID,
    session: SessionDep,
    services: ServicesDep,
):
    try:
        plan = await create_plan_request(
            session, watch_id, settings=services.settings
        )
    except PlanError as exc:
        return _plan_error(exc)
    except BudgetExceeded as exc:
        return _error(
            exc.code,
            409,
            message=exc.message,
            details=exc.details,
        )
    job = await session.scalar(
        select(Job)
        .where(
            Job.kind == "generate_plan",
            Job.payload["plan_version_id"].astext == str(plan.id),
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    if job is None:
        return _error("PLAN_JOB_MISSING", 500)
    return {"plan_version": plan.version, "job_id": str(job.id)}
```

Keep `enqueue_job` import because `request_pilot` still uses it. In `approve`, pass settings and catch the budget error:

```python
    try:
        schema = await activate_plan(
            session,
            watch,
            plan,
            apply_mode=payload.apply_mode,
            preview_id=payload.preview_id,
            overlap_days=services.settings.delta_overlap_days,
            screen_model=services.settings.deepseek_flash_model,
            screen_prompt_version=SCREEN_PROMPT_VERSION,
            settings=services.settings,
        )
    except (PlanError, ApprovalError) as exc:
        return _plan_error(exc)
    except BudgetExceeded as exc:
        return _error(
            exc.code,
            409,
            message=exc.message,
            details=exc.details,
        )
```

- [ ] **Step 8: 运行本任务测试与计划回归**

Run: `uv run pytest tests/integration/test_plan_generation.py tests/integration/test_plan_budget.py tests/integration/test_plan_impact.py tests/integration/test_watch_plan_flow.py -q`

Expected: PASS（需要 `TEST_DATABASE_URL`）。计划批准的预算失败不应留下 Schema、Checkpoint、Run 或 Job。

Run: `uv run ruff check src/researchflow/services/plans.py src/researchflow/api/plans.py tests/integration/test_plan_generation.py tests/integration/test_plan_budget.py tests/integration/test_plan_impact.py`

Expected: no errors.

- [ ] **Step 9: 提交**

```bash
git add src/researchflow/services/plans.py src/researchflow/api/plans.py tests/integration/test_plan_generation.py tests/integration/test_plan_budget.py tests/integration/test_plan_impact.py
git commit -m "feat: enforce monthly budget for plan work"
```

### Task 6: Digest 内容、有效状态与告警分类

**Files:**
- Create: `src/researchflow/services/digests.py`
- Test: `tests/unit/test_digests.py`
- Test: `tests/integration/test_digest_content.py`

**Interfaces:**
- Consumes: `Run`、`RunPaper`、`Paper`、`WatchPaper`、`ScreeningDecision`、`PaperIdentifier`、`RunSource`、`Watch`、`BudgetSnapshot`。
- Produces: `ALERT_WARNING_CODES`、`NON_ALERT_WARNING_CODES`（包含 `BACKFILL_SCREENING`）、`RUN_SUMMARY="RUN_SUMMARY"`、`RUN_ALERT="RUN_ALERT"`。
- Produces: `effective_status(run_paper, watch_paper) -> str`；`actionable_content(rows, decisions_by_watch_paper, identifiers_by_paper) -> tuple[dict, list[dict]]`；`run_has_alert(run_status, warnings) -> bool`；`compute_trigger_reasons(run_status, warnings, app_settings) -> list[str]`；`build_digest_content(session, run, config, *, digest_id, now=None) -> dict`。
- `content_json.version == 1`，字段严格覆盖 spec §5.1；所有金额字符串、时间为带时区 ISO 8601；`budget` 使用 `BudgetSnapshot.as_dict()`。

- [ ] **Step 1: 写失败的纯逻辑测试**

Create `tests/unit/test_digests.py`:

```python
import uuid
from types import SimpleNamespace

from researchflow.services.digests import (
    ALERT_WARNING_CODES,
    NON_ALERT_WARNING_CODES,
    RUN_ALERT,
    RUN_SUMMARY,
    actionable_content,
    compute_trigger_reasons,
    effective_status,
    run_has_alert,
)


def run_paper(status: str):
    return SimpleNamespace(
        screening_status=status,
        paper_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
    )


def watch_paper(status: str, source: str = "AUTO"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        inclusion_status=status,
        decision_source=source,
    )


def settings(
    digest_email_enabled: bool = True,
    failure_alerts_enabled: bool = True,
):
    return SimpleNamespace(
        digest_email_enabled=digest_email_enabled,
        failure_alerts_enabled=failure_alerts_enabled,
    )


def test_effective_status_uses_human_watch_decision_and_falls_back():
    rp = run_paper("PENDING")
    assert effective_status(rp, None) == "PENDING"
    assert effective_status(rp, watch_paper("INCLUDED")) == "PENDING"
    assert (
        effective_status(rp, watch_paper("INCLUDED", "HUMAN")) == "INCLUDED"
    )


def test_alert_warning_codes_are_exact_and_backfill_is_non_alert():
    assert ALERT_WARNING_CODES == {
        "SOURCE_SEARCH_FAILED",
        "SOURCE_NOT_CONFIGURED",
        "SOURCE_SKIPPED",
        "PAGINATION_LIMIT_REACHED",
        "SCREENING_BATCH_FAILED",
        "BUDGET_LIMITED",
        "RUN_FAILED",
    }
    assert "BACKFILL_SCREENING" in NON_ALERT_WARNING_CODES
    assert not run_has_alert("COMPLETED", [{"code": "BACKFILL_SCREENING"}])
    assert not run_has_alert("COMPLETED", [{"code": "SOMETHING_NEW"}])
    assert run_has_alert("COMPLETED", [{"code": "PAGINATION_LIMIT_REACHED"}])
    assert run_has_alert("FAILED", [])


def test_compute_trigger_reasons_sends_every_terminal_run_and_merges_alerts():
    assert compute_trigger_reasons(
        "COMPLETED_WITH_WARNINGS",
        [{"code": "SOURCE_SEARCH_FAILED"}],
        app_settings=settings(),
    ) == [RUN_SUMMARY, RUN_ALERT]
    assert compute_trigger_reasons(
        "COMPLETED",
        [{"code": "BACKFILL_SCREENING"}],
        app_settings=settings(failure_alerts_enabled=True),
    ) == [RUN_SUMMARY]
    assert compute_trigger_reasons(
        "COMPLETED",
        [],
        app_settings=settings(),
    ) == [RUN_SUMMARY]
    assert compute_trigger_reasons(
        "COMPLETED",
        [],
        app_settings=settings(digest_email_enabled=False),
    ) == []
    assert compute_trigger_reasons(
        "FAILED",
        [],
        app_settings=settings(digest_email_enabled=False),
    ) == [RUN_ALERT]
    assert compute_trigger_reasons(
        "FAILED",
        [],
        app_settings=settings(failure_alerts_enabled=False),
    ) == [RUN_SUMMARY]
    assert compute_trigger_reasons(
        "CANCELLED",
        [{"code": "RUN_FAILED"}],
        app_settings=settings(),
    ) == []
    assert compute_trigger_reasons(
        "SCREENING",
        [],
        app_settings=settings(),
    ) == []


def test_actionable_content_uses_effective_status_fallback_and_order():
    included_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Zeta memory",
        authors=["Ada"],
        publication_date=None,
        venue=None,
        url="https://example.org/z",
    )
    human_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Alpha memory",
        authors=["Bob"],
        publication_date=None,
        venue=None,
        url=None,
    )
    borderline_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Beta memory",
        authors=[],
        publication_date=None,
        venue=None,
        url=None,
    )
    pending_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Pending",
        authors=[],
        publication_date=None,
        venue=None,
        url=None,
    )
    failed_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Failed",
        authors=[],
        publication_date=None,
        venue=None,
        url=None,
    )
    rows = [
        (run_paper("INCLUDED"), included_paper, None),
        (run_paper("PENDING"), human_paper, watch_paper("INCLUDED", "HUMAN")),
        (run_paper("BORDERLINE"), borderline_paper, watch_paper("PENDING")),
        (run_paper("PENDING"), pending_paper, None),
        (run_paper("FAILED"), failed_paper, None),
    ]
    decision = SimpleNamespace(
        rationale="fits scope",
        confidence_band="HIGH",
    )
    watch_paper_id = rows[1][2].id
    identifiers = {
        borderline_paper.id: {"arxiv": "2501.00001"},
    }

    counts, papers = actionable_content(
        rows,
        {watch_paper_id: decision},
        identifiers,
    )

    assert counts == {
        "candidates": 5,
        "included": 2,
        "borderline": 1,
        "excluded": 0,
        "failed": 1,
        "pending": 2,
    }
    assert [paper["title"] for paper in papers] == [
        "Alpha memory",
        "Zeta memory",
        "Beta memory",
    ]
    assert papers[0]["watch_paper_id"] == str(watch_paper_id)
    assert papers[0]["rationale"] == "fits scope"
    assert papers[0]["confidence_band"] == "HIGH"
    assert papers[2]["arxiv_id"] == "2501.00001"
    assert papers[1]["watch_paper_id"] is None
```

- [ ] **Step 2: 写失败的 digest 数据库内容测试**

Create `tests/integration/test_digest_content.py`:

```python
import uuid
from datetime import date, datetime
from decimal import Decimal

from researchflow.config import Settings
from researchflow.enums import (
    DecisionSource,
    RunStatus,
    ScreeningStatus,
)
from researchflow.models import (
    Paper,
    PaperIdentifier,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    ScreeningDecision,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.digests import build_digest_content


async def test_build_digest_content_uses_effective_status_and_full_snapshot(
    db_session,
):
    now = utcnow()
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=["openalex"],
    )
    db_session.add(watch)
    await db_session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json={},
    )
    db_session.add(plan)
    await db_session.flush()
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=RunStatus.COMPLETED_WITH_WARNINGS.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("3.0000"),
        actual_cost_usd=Decimal("0.012300"),
        warnings_json=[
            {"code": "SOURCE_SEARCH_FAILED", "message": "raw secret error"},
            {"code": "BACKFILL_SCREENING", "message": "raw backfill"},
        ],
        started_at=datetime(2026, 10, 28, 10, 0, tzinfo=now.tzinfo),
        finished_at=now,
    )
    db_session.add(run)
    await db_session.flush()

    specs = [
        ("Alpha", ScreeningStatus.EXCLUDED, "HUMAN", "INCLUDED"),
        ("Beta", ScreeningStatus.BORDERLINE, "AUTO", None),
        ("Gamma", ScreeningStatus.INCLUDED, "AUTO", None),
        ("Delta", ScreeningStatus.EXCLUDED, "HUMAN", "INCLUDED"),
        ("Epsilon", ScreeningStatus.PENDING, "AUTO", None),
        ("Zeta", ScreeningStatus.FAILED, "AUTO", None),
    ]
    created: dict[str, tuple[Paper, WatchPaper | None]] = {}
    for title, run_status, source, human_status in specs:
        paper = Paper(
            title=f"{title} memory",
            abstract="abstract",
            publication_date=date(2026, 10, 1),
            venue="Venue",
            authors=["Ada", "Bob"],
            url=f"https://example.org/{title.lower()}",
        )
        db_session.add(paper)
        await db_session.flush()
        db_session.add(
            RunPaper(
                run_id=run.id,
                paper_id=paper.id,
                screening_status=run_status.value,
            )
        )
        wp = None
        if source == "HUMAN":
            wp = WatchPaper(
                watch_id=watch.id,
                paper_id=paper.id,
                inclusion_status=human_status,
                decision_source=DecisionSource.HUMAN.value,
            )
            db_session.add(wp)
            await db_session.flush()
            db_session.add(
                ScreeningDecision(
                    watch_paper_id=wp.id,
                    run_id=run.id,
                    plan_version_id=plan.id,
                    decision="INCLUDE",
                    decision_source=DecisionSource.HUMAN.value,
                    criteria_hit=[],
                    rationale=f"{title} human rationale",
                    confidence_band="HIGH",
                )
            )
        elif human_status is None and title == "Beta":
            wp = WatchPaper(
                watch_id=watch.id,
                paper_id=paper.id,
                inclusion_status=ScreeningStatus.PENDING.value,
                decision_source=DecisionSource.AUTO.value,
            )
            db_session.add(wp)
            await db_session.flush()
            db_session.add(
                ScreeningDecision(
                    watch_paper_id=wp.id,
                    run_id=run.id,
                    plan_version_id=plan.id,
                    decision="BORDERLINE",
                    criteria_hit=["memory"],
                    rationale="needs a human look",
                    confidence_band="MEDIUM",
                )
            )
        created[title] = (paper, wp)

    db_session.add(
        PaperIdentifier(
            paper_id=created["Beta"][0].id,
            namespace="arxiv",
            identifier="2501.00001",
            is_primary=True,
        )
    )
    db_session.add(
        PaperIdentifier(
            paper_id=created["Gamma"][0].id,
            namespace="doi",
            identifier="10.1000/gamma",
            is_primary=True,
        )
    )
    db_session.add_all(
        [
            RunSource(
                run_id=run.id,
                source="openalex",
                query_hash="q1",
                status="PARTIAL",
                records_seen=50,
                records_new=6,
                records_known=20,
                coverage_gap_json={"reason": "PAGINATION_LIMIT_REACHED"},
            ),
            RunSource(
                run_id=run.id,
                source="arxiv",
                query_hash="q2",
                status="SUCCEEDED",
                records_seen=10,
                records_new=0,
                records_known=30,
                coverage_gap_json={},
            ),
        ]
    )
    await get_or_create_app_settings(db_session)
    await db_session.commit()

    digest_id = uuid.uuid4()
    content = await build_digest_content(
        db_session,
        run,
        Settings(_env_file=None),
        digest_id=digest_id,
        now=now,
    )

    assert content["version"] == 1
    assert content["watch"]["name"] == "Agent memory"
    assert content["run"]["actual_cost_usd"] == "0.012300"
    assert content["run"]["budget_limit_usd"] == "3.0000"
    assert content["counts"] == {
        "candidates": 6,
        "included": 3,
        "borderline": 1,
        "excluded": 0,
        "failed": 1,
        "pending": 1,
        "known_skipped": 50,
    }
    assert [paper["title"] for paper in content["actionable_papers"]] == [
        "Alpha memory",
        "Delta memory",
        "Gamma memory",
        "Beta memory",
    ]
    alpha, delta, gamma_result, beta = content["actionable_papers"]
    assert alpha["effective_status"] == "INCLUDED"
    assert alpha["rationale"] == "Alpha human rationale"
    assert delta["watch_paper_id"] is not None
    assert gamma_result["watch_paper_id"] is None
    assert gamma_result["effective_status"] == "INCLUDED"
    assert beta["effective_status"] == "BORDERLINE"
    assert beta["arxiv_id"] == "2501.00001"
    assert alpha["doi"] is None
    assert content["sources"] == [
        {
            "source": "arxiv",
            "status": "SUCCEEDED",
            "records_seen": 10,
            "records_new": 0,
            "records_known": 30,
            "coverage_gap": {},
        },
        {
            "source": "openalex",
            "status": "PARTIAL",
            "records_seen": 50,
            "records_new": 6,
            "records_known": 20,
            "coverage_gap": {"reason": "PAGINATION_LIMIT_REACHED"},
        },
    ]
    assert content["run"]["warnings"][0]["message"] == "raw secret error"
    assert content["budget"]["enabled"] is True
    assert content["budget"]["limit_usd"] == "30.00"
    assert content["links"]["digest"] == f"/digests/{digest_id}"
    assert content["links"]["dataset"] is None
```

- [ ] **Step 3: 运行测试确认失败**

Run: `uv run pytest tests/unit/test_digests.py tests/integration/test_digest_content.py -q`

Expected: FAIL because `researchflow.services.digests` does not exist.

- [ ] **Step 4: 实现 digest 构建**

Create `src/researchflow/services/digests.py`:

```python
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.enums import DecisionSource, RunStatus, ScreeningStatus
from researchflow.models import (
    Paper,
    PaperIdentifier,
    Run,
    RunPaper,
    RunSource,
    ScreeningDecision,
    Watch,
    WatchPaper,
)
from researchflow.services.budget import BudgetSnapshot, build_budget_snapshot

RUN_SUMMARY = "RUN_SUMMARY"
RUN_ALERT = "RUN_ALERT"

ALERT_WARNING_CODES = frozenset(
    {
        "SOURCE_SEARCH_FAILED",
        "SOURCE_NOT_CONFIGURED",
        "SOURCE_SKIPPED",
        "PAGINATION_LIMIT_REACHED",
        "SCREENING_BATCH_FAILED",
        "BUDGET_LIMITED",
        "RUN_FAILED",
    }
)
NON_ALERT_WARNING_CODES = frozenset(
    {
        "BORDERLINE_DEFERRED",
        "EXTRACTION_DEFERRED",
        "NO_INCLUDED_PAPERS",
        "NO_NEW_INCLUDED_PAPERS",
        "CANDIDATE_CAP_REACHED",
        "DUPLICATE_QUERY",
        "PLAN_WINDOW_COVERED",
        "DELTA_WINDOW_EMPTY",
        "DELTA_NO_NEW_PAPERS",
        "IDENTITY_CONFLICT",
        "SCREENING_COMPLETE",
        "BACKFILL_SCREENING",
    }
)
ACTIONABLE_STATUSES = {
    ScreeningStatus.INCLUDED.value,
    ScreeningStatus.BORDERLINE.value,
}


def _warning_code(warning: dict) -> str | None:
    code = warning.get("code")
    return str(code) if code else None


def run_has_alert(run_status: str, warnings: list[dict] | None) -> bool:
    if run_status == RunStatus.FAILED.value:
        return True
    return any(
        _warning_code(warning) in ALERT_WARNING_CODES
        for warning in (warnings or [])
        if isinstance(warning, dict)
    )


def compute_trigger_reasons(
    run_status: str,
    warnings: list[dict] | None,
    app_settings: Any,
) -> list[str]:
    if run_status not in {
        RunStatus.COMPLETED.value,
        RunStatus.COMPLETED_WITH_WARNINGS.value,
        RunStatus.FAILED.value,
    }:
        return []
    reasons: list[str] = []
    if app_settings.digest_email_enabled:
        reasons.append(RUN_SUMMARY)
    if app_settings.failure_alerts_enabled and run_has_alert(run_status, warnings):
        reasons.append(RUN_ALERT)
    return reasons


def effective_status(
    run_paper: RunPaper,
    watch_paper: WatchPaper | None,
) -> str:
    if (
        watch_paper is not None
        and watch_paper.decision_source == DecisionSource.HUMAN.value
    ):
        return watch_paper.inclusion_status
    return run_paper.screening_status


def actionable_content(
    rows: list[tuple[RunPaper, Paper, WatchPaper | None]],
    decisions_by_watch_paper: dict[uuid.UUID, ScreeningDecision],
    identifiers_by_paper: dict[uuid.UUID, dict[str, str]],
) -> tuple[dict, list[dict]]:
    counts = {
        "candidates": len(rows),
        "included": 0,
        "borderline": 0,
        "excluded": 0,
        "failed": 0,
        "pending": 0,
    }
    actionable: list[dict] = []
    for run_paper, paper, watch_paper in rows:
        status = effective_status(run_paper, watch_paper)
        if status == ScreeningStatus.INCLUDED.value:
            counts["included"] += 1
        elif status == ScreeningStatus.BORDERLINE.value:
            counts["borderline"] += 1
        elif status == ScreeningStatus.EXCLUDED.value:
            counts["excluded"] += 1
        if run_paper.screening_status == ScreeningStatus.PENDING.value:
            counts["pending"] += 1
        elif run_paper.screening_status == ScreeningStatus.FAILED.value:
            counts["failed"] += 1
        if status not in ACTIONABLE_STATUSES:
            continue
        decision = (
            decisions_by_watch_paper.get(watch_paper.id)
            if watch_paper is not None
            else None
        )
        identifiers = identifiers_by_paper.get(paper.id, {})
        actionable.append(
            {
                "paper_id": str(paper.id),
                "watch_paper_id": str(watch_paper.id) if watch_paper else None,
                "title": paper.title,
                "authors": list(paper.authors or []),
                "publication_date": (
                    paper.publication_date.isoformat()
                    if paper.publication_date
                    else None
                ),
                "venue": paper.venue,
                "doi": identifiers.get("doi"),
                "arxiv_id": identifiers.get("arxiv"),
                "url": paper.url,
                "effective_status": status,
                "rationale": decision.rationale if decision else "",
                "confidence_band": decision.confidence_band if decision else "",
            }
        )
    actionable.sort(
        key=lambda paper: (
            0 if paper["effective_status"] == ScreeningStatus.INCLUDED.value else 1,
            str(paper["title"]).casefold(),
        )
    )
    return counts, actionable


def _fixed_money(value: Any, places: int) -> str:
    amount = value if isinstance(value, Decimal) else Decimal(str(value or 0))
    return f"{amount:.{places}f}"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def build_digest_content(
    session: AsyncSession,
    run: Run,
    config: Settings,
    *,
    digest_id: uuid.UUID,
    now: datetime | None = None,
) -> dict:
    watch = await session.get(Watch, run.watch_id)
    if watch is None:
        raise RuntimeError("WATCH_NOT_FOUND")

    statement = (
        select(RunPaper, Paper, WatchPaper)
        .join(Paper, Paper.id == RunPaper.paper_id)
        .outerjoin(
            WatchPaper,
            and_(
                WatchPaper.watch_id == run.watch_id,
                WatchPaper.paper_id == Paper.id,
            ),
        )
        .where(RunPaper.run_id == run.id)
    )
    rows = list((await session.execute(statement)).all())

    decisions: dict[uuid.UUID, ScreeningDecision] = {}
    decision_rows = await session.scalars(
        select(ScreeningDecision)
        .where(ScreeningDecision.run_id == run.id)
        .order_by(ScreeningDecision.created_at, ScreeningDecision.id)
    )
    for decision in decision_rows:
        decisions[decision.watch_paper_id] = decision

    identifiers: dict[uuid.UUID, dict[str, str]] = {}
    paper_ids = {paper.id for _, paper, _ in rows}
    if paper_ids:
        identifier_rows = await session.scalars(
            select(PaperIdentifier)
            .where(PaperIdentifier.paper_id.in_(paper_ids))
            .order_by(PaperIdentifier.is_primary.desc(), PaperIdentifier.id)
        )
        for identifier in identifier_rows:
            identifiers.setdefault(identifier.paper_id, {}).setdefault(
                identifier.namespace, identifier.identifier
            )

    sources = list(
        await session.scalars(
            select(RunSource)
            .where(RunSource.run_id == run.id)
            .order_by(RunSource.source)
        )
    )
    counts, actionable = actionable_content(rows, decisions, identifiers)
    counts["known_skipped"] = sum(
        int(source.records_known or 0) for source in sources
    )
    snapshot: BudgetSnapshot = await build_budget_snapshot(
        session, config, now=now
    )
    warnings = [
        warning for warning in (run.warnings_json or []) if isinstance(warning, dict)
    ]
    links = {
        "watch": f"/watches/{watch.id}",
        "run": f"/runs/{run.id}",
        "review": f"/watches/{watch.id}/review",
        "papers": f"/watches/{watch.id}/papers",
        "dataset": (
            f"/datasets/{run.dataset_version_id}"
            if run.dataset_version_id is not None
            else None
        ),
        "settings": "/settings",
        "digest": f"/digests/{digest_id}",
    }
    return {
        "version": 1,
        "watch": {
            "id": str(watch.id),
            "name": watch.name,
            "question": watch.question,
        },
        "run": {
            "id": str(run.id),
            "mode": run.mode,
            "trigger_type": run.trigger_type,
            "status": run.status,
            "started_at": _iso(run.started_at),
            "finished_at": _iso(run.finished_at),
            "actual_cost_usd": _fixed_money(run.actual_cost_usd, 6),
            "budget_limit_usd": _fixed_money(run.budget_limit_usd, 4),
            "warnings": warnings,
        },
        "counts": counts,
        "actionable_papers": actionable,
        "sources": [
            {
                "source": source.source,
                "status": source.status,
                "records_seen": source.records_seen,
                "records_new": source.records_new,
                "records_known": source.records_known,
                "coverage_gap": source.coverage_gap_json or {},
            }
            for source in sources
        ],
        "budget": snapshot.as_dict(),
        "links": links,
    }
```

- [ ] **Step 5: 运行本任务测试与 Ruff**

Run: `uv run pytest tests/unit/test_digests.py tests/integration/test_digest_content.py -q`

Expected: PASS（`BACKFILL_SCREENING` 明确不触发告警；`Gamma` 无 WatchPaper 时回退为 INCLUDED 并进入可操作列表）。

Run: `uv run ruff check src/researchflow/services/digests.py tests/unit/test_digests.py tests/integration/test_digest_content.py`

Expected: no errors. Remove unused imports (`money_str` is not used in this task) before committing.

- [ ] **Step 6: 提交**

```bash
git add src/researchflow/services/digests.py tests/unit/test_digests.py tests/integration/test_digest_content.py
git commit -m "feat: build run digests and alert classification"
```

### Task 7: 邮件渲染、受控摘要与 HTML 安全

**Files:**
- Modify: `src/researchflow/services/digests.py`
- Create: `src/researchflow/templates/email/run_digest.html`
- Create: `src/researchflow/templates/email/run_digest.txt`
- Create: `src/researchflow/templates/email/budget_alert.html`
- Create: `src/researchflow/templates/email/budget_alert.txt`
- Create: `src/researchflow/templates/email/test_email.html`
- Create: `src/researchflow/templates/email/test_email.txt`
- Test: `tests/unit/test_email_rendering.py`

**Interfaces:**
- Consumes: Task 6 `build_digest_content` 的返回结构和告警分类。
- Produces: `WARNING_SUMMARIES: dict[str, str]`；`SOURCE_GAP_SUMMARIES`；`RenderedEmail(subject, body_text, body_html)`；`sanitize_subject(value, limit=200) -> str`；`run_digest_subject(watch_name, run_status, trigger_reasons, included, borderline, excluded) -> str`；`budget_alert_subject(period, threshold) -> str`；`display_time(value) -> str`；`absolute_links(links, base_url) -> dict`；`warning_summaries(warnings) -> list[dict]`；`source_gap_summary(source) -> str`；`render_run_email(content, trigger_reasons, config) -> RenderedEmail`；`render_budget_alert_email(period, threshold, budget, config) -> RenderedEmail`；`render_test_email(config) -> RenderedEmail`。
- 邮件模板只接收已净化的上下文：固定 warning 摘要、source 状态/受控原因、最多 20 篇论文、绝对链接；模板不直接读取 `warning.message` 或 `coverage_gap.error`。

- [ ] **Step 1: 写失败的邮件渲染测试**

Create `tests/unit/test_email_rendering.py`:

```python
from researchflow.config import Settings
from researchflow.services.digests import (
    RUN_ALERT,
    RUN_SUMMARY,
    budget_alert_subject,
    display_time,
    render_budget_alert_email,
    render_run_email,
    render_test_email,
    run_digest_subject,
    sanitize_subject,
    warning_summaries,
)


def make_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_base_url="http://127.0.0.1:8000",
    )


def make_content() -> dict:
    papers = [
        {
            "paper_id": "paper-0",
            "watch_paper_id": "wp-0",
            "title": "<script>alert(1)</script> Dangerous",
            "authors": ["Ada", "Bob", "Cara", "Dan", "Eve", "Frank"],
            "publication_date": "2026-10-01",
            "venue": "Journal & Research",
            "doi": "10.1000/abc",
            "arxiv_id": None,
            "url": "javascript:alert(1)",
            "effective_status": "INCLUDED",
            "rationale": "Fits <b>scope</b>",
            "confidence_band": "HIGH",
        }
    ]
    for index in range(1, 22):
        papers.append(
            {
                "paper_id": f"paper-{index}",
                "watch_paper_id": f"wp-{index}",
                "title": f"Paper {index:02d}",
                "authors": ["Ada"],
                "publication_date": "2026-10-02",
                "venue": None,
                "doi": None,
                "arxiv_id": f"2501.{index:05d}",
                "url": "https://example.org/paper",
                "effective_status": "BORDERLINE",
                "rationale": "Needs review",
                "confidence_band": "MEDIUM",
            }
        )
    return {
        "version": 1,
        "watch": {"id": "watch-1", "name": "Agent <Memory>", "question": "How?"},
        "run": {
            "id": "run-1",
            "mode": "DELTA",
            "trigger_type": "SCHEDULE",
            "status": "COMPLETED_WITH_WARNINGS",
            "started_at": "2026-10-28T10:00:00+00:00",
            "finished_at": "2026-10-28T10:04:00+00:00",
            "actual_cost_usd": "0.012300",
            "budget_limit_usd": "3.0000",
            "warnings": [
                {
                    "code": "SOURCE_SEARCH_FAILED",
                    "message": "RAW_SECRET_TRACE https://internal.example/error",
                },
                {"code": "BACKFILL_SCREENING", "message": "raw backfill note"},
            ],
        },
        "counts": {
            "candidates": 22,
            "included": 1,
            "borderline": 21,
            "excluded": 0,
            "failed": 0,
            "pending": 0,
            "known_skipped": 40,
        },
        "actionable_papers": papers,
        "sources": [
            {
                "source": "openalex",
                "status": "PARTIAL",
                "records_seen": 50,
                "records_new": 22,
                "records_known": 40,
                "coverage_gap": {
                    "reason": "PAGINATION_LIMIT_REACHED",
                    "error": "RAW_SOURCE_ERROR",
                },
            },
            {
                "source": "arxiv",
                "status": "FAILED",
                "records_seen": 0,
                "records_new": 0,
                "records_known": 0,
                "coverage_gap": {"error": "RAW_ARXIV_ERROR"},
            },
        ],
        "budget": {
            "enabled": True,
            "period": "2026-10",
            "limit_usd": "30.00",
            "spent_usd": "2.10",
            "reserved_usd": "13.00",
            "committed_usd": "15.10",
            "available_usd": "14.90",
        },
        "links": {
            "watch": "/watches/watch-1",
            "run": "/runs/run-1",
            "review": "/watches/watch-1/review",
            "papers": "/watches/watch-1/papers",
            "dataset": None,
            "settings": "/settings",
            "digest": "/digests/digest-1",
        },
    }


def test_subjects_cover_summary_alert_failure_and_truncation():
    assert run_digest_subject("Agent memory", "COMPLETED", [], 2, 1, 7) == (
        "[ResearchFlow] Agent memory：2 纳入、1 待审核、7 排除"
    )
    assert run_digest_subject(
        "Agent memory",
        "COMPLETED_WITH_WARNINGS",
        [RUN_SUMMARY, RUN_ALERT],
        2,
        1,
        7,
    ) == "[ResearchFlow] Agent memory：检查需注意（2 纳入、1 待审核、7 排除）"
    assert run_digest_subject("Agent memory", "FAILED", [RUN_ALERT], 0, 0, 0) == (
        "[ResearchFlow] Agent memory：运行失败"
    )
    assert len(sanitize_subject("x" * 400)) == 200
    assert sanitize_subject("Agent\r\n  memory\t") == "Agent memory"
    assert "\n" not in run_digest_subject(
        "Very\nLong " * 40, "COMPLETED", [RUN_SUMMARY], 1, 0, 0
    )


def test_display_time_uses_shanghai_and_warning_summaries_are_controlled():
    assert display_time("2026-10-28T16:30:00+00:00") == "2026-10-29 00:30"
    summaries = warning_summaries(
        [
            {"code": "SOURCE_SEARCH_FAILED", "message": "RAW_SECRET"},
            {"code": "FUTURE_CODE", "message": "RAW_FUTURE"},
        ]
    )
    assert summaries == [
        {
            "code": "SOURCE_SEARCH_FAILED",
            "summary": "来源检索失败；该来源本次覆盖可能不完整。",
        },
        {"code": "FUTURE_CODE", "summary": "FUTURE_CODE"},
    ]


def test_run_email_html_escapes_and_links_are_absolute_and_safe():
    rendered = render_run_email(
        make_content(),
        [RUN_SUMMARY, RUN_ALERT],
        make_settings(),
    )

    assert "检查需注意" in rendered.subject
    assert "2026-10-28 18:00" in rendered.body_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered.body_html
    assert "<script>alert(1)</script>" not in rendered.body_html
    assert "Fits &lt;b&gt;scope&lt;/b&gt;" in rendered.body_html
    assert 'href="javascript:' not in rendered.body_html
    assert 'href="https://example.org/paper"' in rendered.body_html
    assert (
        'href="http://127.0.0.1:8000/digests/digest-1"'
        in rendered.body_html
    )
    assert 'href="https://doi.org/10.1000/abc"' in rendered.body_html
    assert "RAW_SECRET_TRACE" not in rendered.body_html
    assert "RAW_SOURCE_ERROR" not in rendered.body_html
    assert "RAW_ARXIV_ERROR" not in rendered.body_html
    assert "来源检索失败；该来源本次覆盖可能不完整。" in rendered.body_html
    assert "部分完成；原始错误仅见站内 digest。" in rendered.body_html
    assert "检索失败；原始错误仅见站内 digest。" in rendered.body_html
    assert "另有 2 篇" in rendered.body_html
    assert "Paper 19" in rendered.body_html
    assert "Paper 20" not in rendered.body_html
    assert "文本版本" not in rendered.body_text


def test_run_email_text_has_no_raw_warning_or_errors_and_caps_papers():
    rendered = render_run_email(
        make_content(),
        [RUN_SUMMARY],
        make_settings(),
    )

    assert rendered.subject == (
        "[ResearchFlow] Agent <Memory>：1 纳入、21 待审核、0 排除"
    )
    assert "Paper 19" in rendered.body_text
    assert "Paper 20" not in rendered.body_text
    assert "另有 2 篇" in rendered.body_text
    assert "Fits <b>scope</b>" in rendered.body_text
    assert "RAW_SECRET_TRACE" not in rendered.body_text
    assert "RAW_SOURCE_ERROR" not in rendered.body_text
    assert "http://127.0.0.1:8000/digests/digest-1" in rendered.body_text
    assert "自动发送" in rendered.body_text
    assert "<html>" not in rendered.body_text


def test_run_email_renders_zero_result_summary():
    content = make_content()
    content["counts"].update(
        candidates=0,
        included=0,
        borderline=0,
        excluded=0,
        failed=0,
        pending=0,
        known_skipped=40,
    )
    content["actionable_papers"] = []
    rendered = render_run_email(content, [RUN_SUMMARY], make_settings())

    assert rendered.subject == (
        "[ResearchFlow] Agent <Memory>：0 纳入、0 待审核、0 排除"
    )
    assert "本轮没有新增纳入或待审核论文" in rendered.body_html
    assert "本轮没有新增纳入或待审核论文" in rendered.body_text
    assert "已知跳过 40" in rendered.body_text


def test_budget_alert_and_test_email_are_rendered_without_credentials():
    budget = make_content()["budget"]
    alert = render_budget_alert_email("2026-10", 100, budget, make_settings())
    warning = render_budget_alert_email("2026-10", 80, budget, make_settings())
    test_email = render_test_email(make_settings())

    assert budget_alert_subject("2026-10", 80) == (
        "[ResearchFlow] 月度预算已使用 80%（2026-10）"
    )
    assert "[ResearchFlow] 月度预算已达上限" in alert.subject
    assert "新的付费计划/付费运行已被阻止" in alert.body_text
    assert "0 预算运行与 FUTURE_ONLY 计划批准不受影响" in alert.body_text
    assert "已排队或正在运行的 Run 可以继续" in alert.body_text
    assert "http://127.0.0.1:8000/settings" in alert.body_text
    assert "新付费工作已暂停" not in warning.body_text
    assert test_email.subject == "[ResearchFlow] 测试邮件"
    assert "SMTP 配置和邮件投递链路工作正常" in test_email.body_text
    assert "password" not in test_email.body_text.lower()
    assert "用户名" not in test_email.body_html
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run pytest tests/unit/test_email_rendering.py -q`

Expected: FAIL because rendering functions and templates do not exist.

- [ ] **Step 3: 实现渲染函数和模板**

Append to `src/researchflow/services/digests.py`（保留 Task 6 已有内容）。先更新 import 区：把 Task 6 的 `from datetime import datetime` 替换为 `from datetime import UTC, datetime`（不要保留两个 datetime 导入），再补入以下新导入：

```python
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape
```

在常量区追加：

```python
SHANGHAI = ZoneInfo("Asia/Shanghai")
TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
EMAIL_ENV = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(enabled_extensions=("html", "htm")),
    trim_blocks=True,
    lstrip_blocks=True,
)
RUN_STATUS_LABELS = {
    "QUEUED": "排队中",
    "RUNNING": "运行中",
    "COMPLETED": "完成",
    "COMPLETED_WITH_WARNINGS": "完成（有警告）",
    "FAILED": "失败",
    "CANCELLED": "已取消",
}
RUN_MODE_LABELS = {
    "BASELINE": "基线",
    "DELTA": "增量",
    "BACKFILL": "重筛",
}
TRIGGER_LABELS = {
    "SCHEDULE": "自动检查",
    "MANUAL": "手动检查",
}
SCREENING_STATUS_LABELS = {
    "INCLUDED": "纳入",
    "BORDERLINE": "待审核",
    "EXCLUDED": "排除",
    "PENDING": "待筛选",
    "FAILED": "筛选失败",
}
SOURCE_STATUS_LABELS = {
    "PENDING": "待处理",
    "RUNNING": "进行中",
    "SUCCEEDED": "成功",
    "PARTIAL": "部分完成",
    "FAILED": "失败",
    "SKIPPED": "跳过",
}
WARNING_SUMMARIES = {
    "SOURCE_SEARCH_FAILED": "来源检索失败；该来源本次覆盖可能不完整。",
    "SOURCE_NOT_CONFIGURED": "来源未配置连接器，未执行检索。",
    "SOURCE_SKIPPED": "来源本次被跳过。",
    "PAGINATION_LIMIT_REACHED": "来源翻页达到上限，覆盖可能不完整。",
    "SCREENING_BATCH_FAILED": "有筛选批次失败，部分论文可能未得到结论。",
    "BUDGET_LIMITED": "单次运行达到预算上限，后续筛选未执行。",
    "RUN_FAILED": "运行失败。",
    "BORDERLINE_DEFERRED": "部分待审核论文已延后。",
    "EXTRACTION_DEFERRED": "字段抽取已延后。",
    "NO_INCLUDED_PAPERS": "本次没有纳入论文。",
    "NO_NEW_INCLUDED_PAPERS": "本次没有新增纳入论文。",
    "CANDIDATE_CAP_REACHED": "候选数量达到本次上限。",
    "DUPLICATE_QUERY": "计划中存在重复查询，已合并。",
    "PLAN_WINDOW_COVERED": "计划时间范围已全部覆盖。",
    "DELTA_WINDOW_EMPTY": "本次增量窗口为空。",
    "DELTA_NO_NEW_PAPERS": "本次增量没有新论文。",
    "IDENTITY_CONFLICT": "论文身份存在冲突，已保守合并。",
    "SCREENING_COMPLETE": "筛选已完成。",
    "BACKFILL_SCREENING": "本次为重筛运行，结果不保证是首次发现。",
}
SOURCE_GAP_SUMMARIES = {
    "CONNECTOR_NOT_CONFIGURED": "来源连接器未配置。",
    "CANDIDATE_CAP_REACHED": "候选配额已用尽。",
    "PAGINATION_LIMIT_REACHED": "翻页达到上限，覆盖可能不完整。",
    "DELTA_WINDOW_EMPTY": "增量窗口为空。",
    "PLAN_WINDOW_COVERED": "计划时间范围已全部覆盖。",
}
RUN_EMAIL_PAPER_LIMIT = 20


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    body_text: str
    body_html: str
```

追加函数：

```python
def sanitize_subject(value: str, limit: int = 200) -> str:
    cleaned = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return cleaned[:limit]


def run_digest_subject(
    watch_name: str,
    run_status: str,
    trigger_reasons: list[str],
    included: int,
    borderline: int,
    excluded: int,
) -> str:
    name = sanitize_subject(watch_name, limit=80)
    if run_status == RunStatus.FAILED.value:
        subject = f"[ResearchFlow] {name}：运行失败"
    elif RUN_ALERT in trigger_reasons:
        subject = (
            f"[ResearchFlow] {name}：检查需注意"
            f"（{included} 纳入、{borderline} 待审核、{excluded} 排除）"
        )
    else:
        subject = (
            f"[ResearchFlow] {name}："
            f"{included} 纳入、{borderline} 待审核、{excluded} 排除"
        )
    return sanitize_subject(subject)


def budget_alert_subject(period: str, threshold: int) -> str:
    if threshold == 80:
        return sanitize_subject(f"[ResearchFlow] 月度预算已使用 80%（{period}）")
    if threshold == 100:
        return sanitize_subject(
            f"[ResearchFlow] 月度预算已达上限，新付费工作已暂停（{period}）"
        )
    raise ValueError(f"unsupported budget threshold: {threshold}")


def display_time(value: str | None) -> str:
    if not value:
        return "—"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")


def absolute_links(links: dict, base_url: str) -> dict:
    base = base_url.rstrip("/")
    return {
        key: f"{base}{value}" if value else None
        for key, value in links.items()
    }


def warning_summaries(warnings: list[dict]) -> list[dict]:
    result: list[dict] = []
    for warning in warnings:
        if not isinstance(warning, dict):
            continue
        code = str(warning.get("code") or "UNKNOWN")
        result.append(
            {"code": code, "summary": WARNING_SUMMARIES.get(code, code)}
        )
    return result


def source_gap_summary(source: dict) -> str:
    coverage_gap = source.get("coverage_gap") or {}
    reason = coverage_gap.get("reason")
    if reason in SOURCE_GAP_SUMMARIES:
        return SOURCE_GAP_SUMMARIES[reason]
    if source.get("status") == "FAILED":
        return "检索失败；原始错误仅见站内 digest。"
    if source.get("status") == "PARTIAL":
        return "部分完成；原始错误仅见站内 digest。"
    return "—"


def _safe_http_url(value: str | None) -> str | None:
    if not value:
        return None
    candidate = str(value).strip()
    parsed = urlparse(candidate)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return candidate
    return None


def _paper_context(paper: dict) -> dict:
    url = _safe_http_url(paper.get("url"))
    authors = list(paper.get("authors") or [])
    displayed_authors = "、".join(authors[:5])
    if len(authors) > 5:
        displayed_authors += " 等"
    doi = paper.get("doi")
    arxiv_id = paper.get("arxiv_id")
    status = paper.get("effective_status")
    return {
        **paper,
        "authors_text": displayed_authors or "—",
        "status_label": SCREENING_STATUS_LABELS.get(status, status or "—"),
        "link": url,
        "url_text": paper.get("url") if paper.get("url") and url is None else None,
        "doi_url": f"https://doi.org/{quote(str(doi))}" if doi else None,
        "arxiv_url": (
            f"https://arxiv.org/abs/{quote(str(arxiv_id))}" if arxiv_id else None
        ),
    }


def _run_email_context(
    content: dict,
    trigger_reasons: list[str],
    config: Settings,
) -> dict:
    run = content["run"]
    watch = content["watch"]
    counts = content["counts"]
    papers = [
        _paper_context(paper)
        for paper in content["actionable_papers"][:RUN_EMAIL_PAPER_LIMIT]
    ]
    warnings = warning_summaries(run.get("warnings") or [])
    sources = [
        {
            **source,
            "status_label": SOURCE_STATUS_LABELS.get(
                source.get("status"), source.get("status") or "—"
            ),
            "gap_summary": source_gap_summary(source),
        }
        for source in content.get("sources", [])
    ]
    return {
        "subject": run_digest_subject(
            watch["name"],
            run["status"],
            trigger_reasons,
            counts["included"],
            counts["borderline"],
            counts["excluded"],
        ),
        "watch": watch,
        "run": {
            **run,
            "status_label": RUN_STATUS_LABELS.get(run["status"], run["status"]),
            "mode_label": RUN_MODE_LABELS.get(run["mode"], run["mode"]),
            "trigger_label": TRIGGER_LABELS.get(
                run["trigger_type"], run["trigger_type"]
            ),
            "started_at_display": display_time(run.get("started_at")),
            "finished_at_display": display_time(run.get("finished_at")),
        },
        "counts": counts,
        "papers": papers,
        "remaining_count": max(
            0, len(content["actionable_papers"]) - RUN_EMAIL_PAPER_LIMIT
        ),
        "warnings": warnings,
        "sources": sources,
        "budget": content["budget"],
        "links": absolute_links(content["links"], config.app_base_url),
        "run_alert": RUN_ALERT in trigger_reasons,
    }


def render_run_email(
    content: dict,
    trigger_reasons: list[str],
    config: Settings,
) -> RenderedEmail:
    context = _run_email_context(content, trigger_reasons, config)
    return RenderedEmail(
        subject=context["subject"],
        body_text=EMAIL_ENV.get_template("email/run_digest.txt").render(**context),
        body_html=EMAIL_ENV.get_template("email/run_digest.html").render(**context),
    )


def render_budget_alert_email(
    period: str,
    threshold: int,
    budget: dict,
    config: Settings,
) -> RenderedEmail:
    context = {
        "period": period,
        "threshold": threshold,
        "budget": budget,
        "settings_url": f"{config.app_base_url.rstrip('/')}/settings",
    }
    return RenderedEmail(
        subject=budget_alert_subject(period, threshold),
        body_text=EMAIL_ENV.get_template("email/budget_alert.txt").render(**context),
        body_html=EMAIL_ENV.get_template("email/budget_alert.html").render(**context),
    )


def render_test_email(config: Settings) -> RenderedEmail:
    context = {
        "settings_url": f"{config.app_base_url.rstrip('/')}/settings",
    }
    return RenderedEmail(
        subject="[ResearchFlow] 测试邮件",
        body_text=EMAIL_ENV.get_template("email/test_email.txt").render(**context),
        body_html=EMAIL_ENV.get_template("email/test_email.html").render(**context),
    )
```

Create `src/researchflow/templates/email/run_digest.html`:

```html
<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>{{ subject }}</title></head>
<body style="margin:0;padding:24px;background:#f6f7f9;color:#1f2937;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <div style="max-width:720px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;padding:24px;">
    <h1 style="font-size:22px;margin:0 0 8px;">ResearchFlow AI 检查摘要</h1>
    <p style="margin:0 0 20px;color:#6b7280;">本邮件由 ResearchFlow AI 自动发送。</p>
    {% if run_alert %}
    <div style="border-left:4px solid #d97706;background:#fffbeb;padding:12px 16px;margin-bottom:20px;">
      本次检查包含需要注意的告警，请查看摘要与站内 digest。
    </div>
    {% endif %}

    <h2 style="font-size:18px;margin:0 0 4px;">{{ watch.name }}</h2>
    <p style="margin:0 0 16px;color:#4b5563;">{{ watch.question }}</p>

    <table style="width:100%;border-collapse:collapse;margin-bottom:20px;">
      <tr><td style="padding:4px 0;color:#6b7280;">Run 状态</td><td>{{ run.status_label }}</td></tr>
      <tr><td style="padding:4px 0;color:#6b7280;">模式 / 触发</td><td>{{ run.mode_label }} / {{ run.trigger_label }}</td></tr>
      <tr><td style="padding:4px 0;color:#6b7280;">开始时间（Asia/Shanghai）</td><td>{{ run.started_at_display }}</td></tr>
      <tr><td style="padding:4px 0;color:#6b7280;">完成时间（Asia/Shanghai）</td><td>{{ run.finished_at_display }}</td></tr>
      <tr><td style="padding:4px 0;color:#6b7280;">实际成本 / 单次预算</td><td>${{ run.actual_cost_usd }} / ${{ run.budget_limit_usd }}</td></tr>
    </table>

    <h3 style="font-size:16px;margin:0 0 8px;">本次计数</h3>
    <p style="margin:0 0 20px;">
      候选 {{ counts.candidates }}，纳入 {{ counts.included }}，
      待审核 {{ counts.borderline }}，排除 {{ counts.excluded }}，
      筛选失败 {{ counts.failed }}，待筛选 {{ counts.pending }}，
      已知跳过 {{ counts.known_skipped }}。
    </p>

    <h3 style="font-size:16px;margin:0 0 8px;">本次纳入 / 待审核</h3>
    {% for paper in papers %}
    <div style="border-top:1px solid #e5e7eb;padding:12px 0;">
      <h4 style="font-size:15px;margin:0 0 4px;">{{ paper.title }}</h4>
      <p style="margin:0 0 4px;color:#4b5563;">
        {{ paper.authors_text }}
        {% if paper.publication_date %} · {{ paper.publication_date }}{% endif %}
        {% if paper.venue %} · {{ paper.venue }}{% endif %}
        · {{ paper.status_label }}
      </p>
      {% if paper.doi %}<p style="margin:0 0 4px;">DOI: <a href="{{ paper.doi_url }}">{{ paper.doi }}</a></p>{% endif %}
      {% if paper.arxiv_id %}<p style="margin:0 0 4px;">arXiv: <a href="{{ paper.arxiv_url }}">{{ paper.arxiv_id }}</a></p>{% endif %}
      {% if paper.link %}<p style="margin:0 0 4px;"><a href="{{ paper.link }}">论文链接</a></p>
      {% elif paper.url_text %}<p style="margin:0 0 4px;color:#6b7280;">{{ paper.url_text }}</p>{% endif %}
      {% if paper.rationale %}<p style="margin:0 0 4px;">理由：{{ paper.rationale }}</p>{% endif %}
      {% if paper.confidence_band %}<p style="margin:0;color:#6b7280;">置信度：{{ paper.confidence_band }}</p>{% endif %}
    </div>
    {% else %}
    <p>本轮没有新增纳入或待审核论文。</p>
    {% endfor %}
    {% if remaining_count %}
    <p style="margin:12px 0 20px;">另有 {{ remaining_count }} 篇，请查看
      <a href="{{ links.digest }}">站内 digest</a>。</p>
    {% endif %}

    <h3 style="font-size:16px;margin:20px 0 8px;">逐来源状态</h3>
    <ul style="margin:0 0 20px;padding-left:20px;">
      {% for source in sources %}
      <li>{{ source.source }}：{{ source.status_label }}（新 {{ source.records_new }}，已知 {{ source.records_known }}）{% if source.gap_summary != "—" %}；{{ source.gap_summary }}{% endif %}</li>
      {% else %}
      <li>无来源记录。</li>
      {% endfor %}
    </ul>

    <h3 style="font-size:16px;margin:0 0 8px;">警告</h3>
    <ul style="margin:0 0 20px;padding-left:20px;">
      {% for warning in warnings %}
      <li>{{ warning.code }}：{{ warning.summary }}</li>
      {% else %}
      <li>无。</li>
      {% endfor %}
    </ul>

    <h3 style="font-size:16px;margin:0 0 8px;">月度预算</h3>
    <p style="margin:0 0 20px;">
      {% if not budget.enabled %}未启用（以下仍按同一口径计算）。<br>{% endif %}
      月份 {{ budget.period }}，上限 ${{ budget.limit_usd }}，
      已花 ${{ budget.spent_usd }}，预占 ${{ budget.reserved_usd }}，
      占用 ${{ budget.committed_usd }}，可用 ${{ budget.available_usd }}。
    </p>

    <p style="margin:0;padding-top:16px;border-top:1px solid #e5e7eb;">
      <a href="{{ links.digest }}">Digest</a> ·
      <a href="{{ links.run }}">Run</a> ·
      <a href="{{ links.watch }}">主题</a> ·
      <a href="{{ links.review }}">Borderline 审核</a> ·
      <a href="{{ links.settings }}">设置</a>
    </p>
  </div>
</body>
</html>
```

Create `src/researchflow/templates/email/run_digest.txt`:

```text
ResearchFlow AI 检查摘要

本邮件由 ResearchFlow AI 自动发送。
{% if run_alert %}
注意：本次检查包含告警，请查看摘要与站内 digest。
{% endif %}

主题：{{ watch.name }}
问题：{{ watch.question }}

Run 状态：{{ run.status_label }}
模式 / 触发：{{ run.mode_label }} / {{ run.trigger_label }}
开始时间（Asia/Shanghai）：{{ run.started_at_display }}
完成时间（Asia/Shanghai）：{{ run.finished_at_display }}
实际成本 / 单次预算：${{ run.actual_cost_usd }} / ${{ run.budget_limit_usd }}

本次计数：候选 {{ counts.candidates }}，纳入 {{ counts.included }}，待审核 {{ counts.borderline }}，排除 {{ counts.excluded }}，筛选失败 {{ counts.failed }}，待筛选 {{ counts.pending }}，已知跳过 {{ counts.known_skipped }}。

本次纳入 / 待审核：
{% for paper in papers %}
- {{ paper.title }}
  作者：{{ paper.authors_text }}{% if paper.publication_date %}；日期：{{ paper.publication_date }}{% endif %}{% if paper.venue %}；期刊：{{ paper.venue }}{% endif %}；状态：{{ paper.status_label }}
{% if paper.doi %}  DOI：{{ paper.doi }}（{{ paper.doi_url }}）{% endif %}
{% if paper.arxiv_id %}  arXiv：{{ paper.arxiv_id }}（{{ paper.arxiv_url }}）{% endif %}
{% if paper.link %}  链接：{{ paper.link }}{% elif paper.url_text %}  链接文本：{{ paper.url_text }}{% endif %}
{% if paper.rationale %}  理由：{{ paper.rationale }}{% endif %}
{% if paper.confidence_band %}  置信度：{{ paper.confidence_band }}{% endif %}
{% else %}
本轮没有新增纳入或待审核论文。
{% endfor %}
{% if remaining_count %}另有 {{ remaining_count }} 篇，请查看站内 digest：{{ links.digest }}{% endif %}

逐来源状态：
{% for source in sources %}
- {{ source.source }}：{{ source.status_label }}（新 {{ source.records_new }}，已知 {{ source.records_known }}）{% if source.gap_summary != "—" %}；{{ source.gap_summary }}{% endif %}
{% else %}
- 无来源记录。
{% endfor %}

警告：
{% for warning in warnings %}
- {{ warning.code }}：{{ warning.summary }}
{% else %}
- 无。
{% endfor %}

月度预算：
{% if not budget.enabled %}未启用（以下仍按同一口径计算）。
{% endif %}月份 {{ budget.period }}，上限 ${{ budget.limit_usd }}，已花 ${{ budget.spent_usd }}，预占 ${{ budget.reserved_usd }}，占用 ${{ budget.committed_usd }}，可用 ${{ budget.available_usd }}。

Digest：{{ links.digest }}
Run：{{ links.run }}
主题：{{ links.watch }}
Borderline 审核：{{ links.review }}
设置：{{ links.settings }}
```

Create `src/researchflow/templates/email/budget_alert.html`:

```html
<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>{{ period }} 月度预算提醒</title></head>
<body style="margin:0;padding:24px;background:#f6f7f9;color:#1f2937;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <div style="max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;padding:24px;">
    <h1 style="font-size:22px;margin:0 0 16px;">
      {% if threshold == 100 %}月度预算已达上限{% else %}月度预算已使用 80%{% endif %}
    </h1>
    <p>月份：{{ period }}</p>
    <p>触发阈值：{{ threshold }}%</p>
    <p>上限：${{ budget.limit_usd }}</p>
    <p>已花：${{ budget.spent_usd }}</p>
    <p>预占：${{ budget.reserved_usd }}</p>
    <p>占用：${{ budget.committed_usd }}</p>
    <p>可用：${{ budget.available_usd }}</p>
    {% if threshold == 100 %}
    <p>新的付费计划/付费运行已被阻止。0 预算运行与 FUTURE_ONLY 计划批准不受影响；已排队或正在运行的 Run 可以继续。</p>
    {% else %}
    <p>预算尚未耗尽，但请留意后续付费工作。</p>
    {% endif %}
    <p><a href="{{ settings_url }}">打开设置页</a></p>
    <p style="color:#6b7280;">本邮件由 ResearchFlow AI 自动发送；金额为生成时的快照。</p>
  </div>
</body>
</html>
```

Create `src/researchflow/templates/email/budget_alert.txt`:

```text
ResearchFlow AI 月度预算提醒

月份：{{ period }}
触发阈值：{{ threshold }}%
上限：${{ budget.limit_usd }}
已花：${{ budget.spent_usd }}
预占：${{ budget.reserved_usd }}
占用：${{ budget.committed_usd }}
可用：${{ budget.available_usd }}
{% if threshold == 100 %}
新的付费计划/付费运行已被阻止。0 预算运行与 FUTURE_ONLY 计划批准不受影响；已排队或正在运行的 Run 可以继续。
{% else %}
预算尚未耗尽，但请留意后续付费工作。
{% endif %}

设置页：{{ settings_url }}

本邮件由 ResearchFlow AI 自动发送；金额为生成时的快照。
```

Create `src/researchflow/templates/email/test_email.html`:

```html
<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>ResearchFlow 测试邮件</title></head>
<body style="margin:0;padding:24px;background:#f6f7f9;color:#1f2937;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <div style="max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;padding:24px;">
    <h1 style="font-size:22px;margin:0 0 16px;">ResearchFlow AI 测试邮件</h1>
    <p>如果你收到这封邮件，说明 SMTP 配置和邮件投递链路工作正常。</p>
    <p>此邮件不会发起模型调用或付费工作。</p>
    <p><a href="{{ settings_url }}">打开设置页</a></p>
  </div>
</body>
</html>
```

Create `src/researchflow/templates/email/test_email.txt`:

```text
ResearchFlow AI 测试邮件

如果你收到这封邮件，说明 SMTP 配置和邮件投递链路工作正常。
此邮件不会发起模型调用或付费工作。

设置页：{{ settings_url }}
```

- [ ] **Step 4: 运行渲染测试与 Ruff**

Run: `uv run pytest tests/unit/test_digests.py tests/unit/test_email_rendering.py -q`

Expected: PASS.

Run: `uv run ruff check src/researchflow/services/digests.py tests/unit/test_email_rendering.py`

Expected: no errors.

- [ ] **Step 5: 提交**

```bash
git add src/researchflow/services/digests.py src/researchflow/templates/email tests/unit/test_email_rendering.py
git commit -m "feat: render safe digest and budget alert emails"
```

### Task 8: 通知创建、发送状态机、重发与测试邮件

**Files:**
- Create: `src/researchflow/services/notifications.py`
- Modify: `src/researchflow/services/worker_handlers.py`
- Test: `tests/integration/test_notifications.py`

**Interfaces:**
- Consumes: Task 1 `EmailSender` / `OutboundEmail` / `sanitize_delivery_error`；Task 2 ORM 与 `get_or_create_app_settings`；Task 6–7 `compute_trigger_reasons` / `render_run_email` / `render_test_email`。
- Produces: `SEND_EMAIL_KIND="send_email"`、`SEND_EMAIL_MAX_ATTEMPTS=5`、`TEST_EMAIL_COOLDOWN_SECONDS=60`。
- Produces: `NotificationError(code, message, *, details=None)`；`notification_message_id(notification_id) -> str`；`initial_delivery_skip_reason(email_sender, recipients) -> str | None`；`delivery_skip_reason(notification, app_settings, email_sender, recipients) -> str | None`。
- Produces: `create_run_notification(session, *, digest, run, content, services, app_settings) -> Notification | None`（不 commit，调用方负责提交 digest/通知/Job）；`send_notification(session, job, services) -> None`；`retry_notification(session, notification_id, services) -> Notification`；`send_test_email(session, services, *, now=None) -> None`。
- `send_notification` 用当前设置中的收件人，不使用 `recipients_json` 快照；SMTP 通过 `asyncio.to_thread` 执行；失败状态必须先提交再抛出原异常。

- [ ] **Step 1: 写失败的通知集成测试**

Create `tests/integration/test_notifications.py`:

```python
import asyncio
import smtplib
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from researchflow.config import Settings
from researchflow.enums import (
    JobStatus,
    NotificationKind,
    NotificationStatus,
    RunStatus,
)
from researchflow.models import (
    Digest,
    Job,
    Notification,
    PlanVersion,
    Run,
    Watch,
    utcnow,
)
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.digests import RUN_ALERT, RUN_SUMMARY
from researchflow.services.notifications import (
    NotificationError,
    create_run_notification,
    retry_notification,
    send_notification,
    send_test_email,
)


class FakeEmailSender:
    def __init__(self, *, configured=True, error=None):
        self.configured = configured
        self.error = error
        self.emails = []

    @property
    def status(self):
        return SimpleNamespace(
            configured=self.configured,
            host="smtp.example.com" if self.configured else "",
            port=587,
            security="starttls",
            from_address="rf@example.com",
            missing=() if self.configured else ("SMTP_HOST", "SMTP_FROM"),
        )

    def send(self, email):
        if self.error is not None:
            raise self.error
        self.emails.append(email)


def make_services(sender):
    return SimpleNamespace(
        settings=Settings(
            _env_file=None,
            app_base_url="http://127.0.0.1:8000",
        ),
        email_sender=sender,
    )


def make_content(watch, run, status):
    return {
        "version": 1,
        "watch": {
            "id": str(watch.id),
            "name": watch.name,
            "question": watch.question,
        },
        "run": {
            "id": str(run.id),
            "mode": "DELTA",
            "trigger_type": "SCHEDULE",
            "status": status,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat(),
            "actual_cost_usd": "0.012300",
            "budget_limit_usd": "3.0000",
            "warnings": [{"code": "SOURCE_SEARCH_FAILED", "message": "raw"}],
        },
        "counts": {
            "candidates": 1,
            "included": 1,
            "borderline": 0,
            "excluded": 0,
            "failed": 0,
            "pending": 0,
            "known_skipped": 2,
        },
        "actionable_papers": [
            {
                "paper_id": "paper-1",
                "watch_paper_id": "wp-1",
                "title": "Included paper",
                "authors": ["Ada"],
                "publication_date": "2026-10-01",
                "venue": "Venue",
                "doi": None,
                "arxiv_id": "2501.00001",
                "url": "https://example.org/paper",
                "effective_status": "INCLUDED",
                "rationale": "fits",
                "confidence_band": "HIGH",
            }
        ],
        "sources": [
            {
                "source": "openalex",
                "status": "PARTIAL",
                "records_seen": 2,
                "records_new": 1,
                "records_known": 2,
                "coverage_gap": {"reason": "PAGINATION_LIMIT_REACHED"},
            }
        ],
        "budget": {
            "enabled": True,
            "period": "2026-10",
            "limit_usd": "30.00",
            "spent_usd": "0.00",
            "reserved_usd": "0.00",
            "committed_usd": "0.00",
            "available_usd": "30.00",
        },
        "links": {
            "watch": f"/watches/{watch.id}",
            "run": f"/runs/{run.id}",
            "review": f"/watches/{watch.id}/review",
            "papers": f"/watches/{watch.id}/papers",
            "dataset": None,
            "settings": "/settings",
            "digest": "/digests/digest-1",
        },
    }


async def seed_run(session, status=RunStatus.COMPLETED_WITH_WARNINGS.value):
    now = utcnow()
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=["openalex"],
    )
    session.add(watch)
    await session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="VALIDATED",
        plan_json={},
    )
    session.add(plan)
    await session.flush()
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=status,
        plan_version_id=plan.id,
        budget_limit_usd=3,
        actual_cost_usd=0.0123,
        warnings_json=[{"code": "SOURCE_SEARCH_FAILED", "message": "raw"}],
        started_at=now,
        finished_at=now,
    )
    session.add(run)
    await session.flush()
    content = make_content(watch, run, status)
    digest = Digest(
        watch_id=watch.id,
        run_id=run.id,
        content_json=content,
    )
    session.add(digest)
    app_settings = await get_or_create_app_settings(session)
    app_settings.email_recipients_json = ["current@example.com"]
    await session.commit()
    return watch, run, digest, app_settings


async def add_run_notification(
    session,
    watch,
    run,
    digest,
    *,
    status=NotificationStatus.PENDING.value,
    reasons=None,
    recipients=None,
):
    notification = Notification(
        kind=NotificationKind.RUN_DIGEST.value,
        status=status,
        event_key=f"run:{run.id}",
        watch_id=watch.id,
        run_id=run.id,
        digest_id=digest.id,
        recipients_json=recipients or ["snapshot@example.com"],
        subject="[ResearchFlow] Agent memory：1 纳入、0 待审核",
        body_text="text body",
        body_html="<p>html body</p>",
        attempts=0,
        metadata_json={"trigger_reasons": reasons or [RUN_SUMMARY]},
    )
    session.add(notification)
    await session.flush()
    return notification


def send_email_job(notification, *, attempts=1, max_attempts=5):
    return Job(
        kind="send_email",
        payload={"notification_id": str(notification.id)},
        attempts=attempts,
        max_attempts=max_attempts,
    )


async def test_create_run_notification_adds_notification_and_job_without_commit(
    db_session,
    db_factory,
):
    _, run, digest, app_settings = await seed_run(db_session)
    sender = FakeEmailSender()

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(sender),
        app_settings=app_settings,
    )

    assert notification is not None
    assert notification.status == NotificationStatus.PENDING.value
    assert notification.kind == NotificationKind.RUN_DIGEST.value
    assert notification.event_key == f"run:{run.id}"
    assert notification.recipients_json == ["current@example.com"]
    assert notification.metadata_json["trigger_reasons"] == [
        RUN_SUMMARY,
        RUN_ALERT,
    ]
    assert notification.metadata_json["message_id"] == (
        f"<{notification.id}@researchflow.local>"
    )
    async with db_factory() as other:
        assert await other.scalar(select(Notification)) is None
    await db_session.commit()
    job = await db_session.scalar(
        select(Job).where(Job.kind == "send_email")
    )
    assert job is not None
    assert job.payload == {"notification_id": str(notification.id)}
    assert job.max_attempts == 5


async def test_create_run_notification_returns_none_when_triggers_are_disabled(
    db_session,
):
    _, run, digest, app_settings = await seed_run(db_session)
    app_settings.digest_email_enabled = False
    app_settings.failure_alerts_enabled = False
    await db_session.commit()

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(FakeEmailSender()),
        app_settings=app_settings,
    )

    assert notification is None
    assert await db_session.scalar(select(Job)) is None


async def test_create_run_notification_skips_smtp_not_configured(db_session):
    _, run, digest, app_settings = await seed_run(db_session)
    sender = FakeEmailSender(configured=False)

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(sender),
        app_settings=app_settings,
    )
    await db_session.commit()

    assert notification is not None
    assert notification.status == NotificationStatus.SKIPPED.value
    assert notification.skip_reason == "SMTP_NOT_CONFIGURED"
    assert await db_session.scalar(select(Job)) is None


async def test_create_run_notification_ignores_cancelled_run(db_session):
    _, run, digest, app_settings = await seed_run(
        db_session, RunStatus.CANCELLED.value
    )
    app_settings.email_recipients_json = ["current@example.com"]
    await db_session.commit()

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(FakeEmailSender()),
        app_settings=app_settings,
    )

    assert notification is None


async def test_send_notification_uses_current_recipients_and_marks_sent(db_session):
    watch, run, digest, app_settings = await seed_run(db_session)
    notification = await add_run_notification(
        db_session,
        watch,
        run,
        digest,
        recipients=["old@example.com"],
    )
    app_settings.email_recipients_json = ["new@example.com"]
    job = send_email_job(notification)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender()

    await send_notification(db_session, job, make_services(sender))

    stored = await db_session.scalar(
        select(Notification)
        .where(Notification.id == notification.id)
        .execution_options(populate_existing=True)
    )
    assert stored is not None
    assert stored.status == NotificationStatus.SENT.value
    assert stored.attempts == 1
    assert stored.sent_at is not None
    assert stored.last_error is None
    assert sender.emails[0].recipients == ("new@example.com",)
    assert sender.emails[0].message_id == (
        f"<{notification.id}@researchflow.local>"
    )


async def test_send_notification_skips_when_triggers_are_now_disabled(db_session):
    watch, run, digest, app_settings = await seed_run(db_session)
    app_settings.digest_email_enabled = False
    notification = await add_run_notification(
        db_session, watch, run, digest, reasons=[RUN_SUMMARY]
    )
    job = send_email_job(notification)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender()

    await send_notification(db_session, job, make_services(sender))

    stored = await db_session.get(Notification, notification.id)
    assert stored is not None
    assert stored.status == NotificationStatus.SKIPPED.value
    assert stored.skip_reason == "ALERTS_DISABLED"
    assert stored.attempts == 0
    assert sender.emails == []


async def test_budget_alert_send_skips_when_budget_alerts_disabled(db_session):
    _, _, _, app_settings = await seed_run(db_session)
    app_settings.budget_alerts_enabled = False
    notification = Notification(
        kind=NotificationKind.BUDGET_ALERT.value,
        status=NotificationStatus.PENDING.value,
        event_key="budget:2026-10:100",
        recipients_json=["snapshot@example.com"],
        subject="budget alert",
        body_text="text",
        body_html="<p>html</p>",
        attempts=0,
        metadata_json={"threshold": 100},
    )
    db_session.add(notification)
    await db_session.flush()
    job = send_email_job(notification)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender()

    await send_notification(db_session, job, make_services(sender))

    stored = await db_session.get(Notification, notification.id)
    assert stored is not None
    assert stored.status == NotificationStatus.SKIPPED.value
    assert stored.skip_reason == "ALERTS_DISABLED"
    assert sender.emails == []


async def test_send_failure_returns_to_pending_then_becomes_failed(db_session):
    watch, run, digest, _ = await seed_run(db_session)
    notification = await add_run_notification(db_session, watch, run, digest)
    job = send_email_job(notification, attempts=1, max_attempts=3)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender(
        error=smtplib.SMTPConnectError(421, "connection refused")
    )
    services = make_services(sender)

    with pytest.raises(smtplib.SMTPConnectError):
        await send_notification(db_session, job, services)

    stored = await db_session.scalar(
        select(Notification)
        .where(Notification.id == notification.id)
        .execution_options(populate_existing=True)
    )
    assert stored is not None
    assert stored.status == NotificationStatus.PENDING.value
    assert stored.attempts == 1
    assert stored.last_error == "SMTP_CONNECT_FAILED"

    job.attempts = 2
    job.max_attempts = 2
    await db_session.commit()
    with pytest.raises(smtplib.SMTPConnectError):
        await send_notification(db_session, job, services)

    stored = await db_session.scalar(
        select(Notification)
        .where(Notification.id == notification.id)
        .execution_options(populate_existing=True)
    )
    assert stored is not None
    assert stored.status == NotificationStatus.FAILED.value
    assert stored.attempts == 2
    assert stored.last_error == "SMTP_CONNECT_FAILED"
    assert sender.emails == []


async def test_retry_notification_guards_and_creates_one_new_job(db_session):
    watch, run, digest, _ = await seed_run(db_session)
    notification = await add_run_notification(
        db_session,
        watch,
        run,
        digest,
        status=NotificationStatus.FAILED.value,
        reasons=[RUN_ALERT],
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())

    retried = await retry_notification(db_session, notification.id, services)
    assert retried.status == NotificationStatus.PENDING.value
    assert retried.skip_reason is None
    assert retried.last_error is None
    jobs = list(
        await db_session.scalars(select(Job).where(Job.kind == "send_email"))
    )
    assert len(jobs) == 1
    assert jobs[0].max_attempts == 5

    with pytest.raises(NotificationError) as exc_info:
        await retry_notification(db_session, notification.id, services)
    assert exc_info.value.code == "RETRY_ALREADY_QUEUED"

    retried.status = NotificationStatus.SENT.value
    await db_session.commit()
    with pytest.raises(NotificationError) as exc_info:
        await retry_notification(db_session, notification.id, services)
    assert exc_info.value.code == "NOTIFICATION_ALREADY_SENT"

    retried.status = NotificationStatus.FAILED.value
    jobs[0].status = JobStatus.PENDING.value
    await db_session.commit()
    with pytest.raises(NotificationError) as exc_info:
        await retry_notification(db_session, notification.id, services)
    assert exc_info.value.code == "RETRY_ALREADY_QUEUED"

    jobs[0].status = JobStatus.SUCCEEDED.value
    await db_session.commit()
    retried = await retry_notification(db_session, notification.id, services)
    assert retried.status == NotificationStatus.PENDING.value
    jobs = list(
        await db_session.scalars(select(Job).where(Job.kind == "send_email"))
    )
    assert len(jobs) == 2


async def test_manual_retry_succeeds_after_recipients_are_configured(db_session):
    watch, run, digest, app_settings = await seed_run(db_session)
    app_settings.email_recipients_json = []
    await db_session.commit()
    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(FakeEmailSender()),
        app_settings=app_settings,
    )
    await db_session.commit()
    assert notification is not None
    assert notification.status == NotificationStatus.SKIPPED.value
    assert notification.skip_reason == "NO_RECIPIENTS"

    app_settings.email_recipients_json = ["fixed@example.com"]
    await db_session.commit()
    services = make_services(FakeEmailSender())
    retried = await retry_notification(db_session, notification.id, services)
    assert retried.status == NotificationStatus.PENDING.value
    job = await db_session.scalar(select(Job).where(Job.kind == "send_email"))
    assert job is not None

    await send_notification(db_session, job, services)
    stored = await db_session.get(Notification, notification.id)
    assert stored is not None
    assert stored.status == NotificationStatus.SENT.value
    assert services.email_sender.emails[0].recipients == ("fixed@example.com",)


async def test_test_email_success_and_cooldown(db_session):
    _, _, _, app_settings = await seed_run(db_session)
    sender = FakeEmailSender()
    services = make_services(sender)

    await send_test_email(db_session, services)
    assert len(sender.emails) == 1
    assert sender.emails[0].subject == "[ResearchFlow] 测试邮件"
    assert app_settings.last_test_email_at is not None
    assert list(await db_session.scalars(select(Notification))) == []

    with pytest.raises(NotificationError) as exc_info:
        await send_test_email(db_session, services)
    assert exc_info.value.code == "TEST_EMAIL_TOO_SOON"
    assert len(sender.emails) == 1


async def test_concurrent_test_emails_send_only_once(db_session, db_factory):
    await seed_run(db_session)
    sender = FakeEmailSender()
    services = make_services(sender)

    async def attempt():
        async with db_factory() as session:
            try:
                await send_test_email(session, services)
            except NotificationError as exc:
                return exc.code
            return "SENT"

    results = await asyncio.gather(attempt(), attempt())
    assert sorted(results) == ["SENT", "TEST_EMAIL_TOO_SOON"]
    assert len(sender.emails) == 1


async def test_test_email_failure_still_starts_cooldown(db_session):
    _, _, _, app_settings = await seed_run(db_session)
    sender = FakeEmailSender(error=RuntimeError("RAW_SMTP_SECRET"))
    services = make_services(sender)

    with pytest.raises(NotificationError) as exc_info:
        await send_test_email(db_session, services)
    assert exc_info.value.code == "TEST_EMAIL_FAILED"
    assert "RAW_SMTP_SECRET" not in str(exc_info.value)
    assert app_settings.last_test_email_at is not None

    with pytest.raises(NotificationError) as exc_info:
        await send_test_email(db_session, make_services(FakeEmailSender()))
    assert exc_info.value.code == "TEST_EMAIL_TOO_SOON"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run pytest tests/integration/test_notifications.py -q`

Expected: FAIL because `researchflow.services.notifications` does not exist（未设置 `TEST_DATABASE_URL` 时 SKIP）。

- [ ] **Step 3: 实现通知服务**

Create `src/researchflow/services/notifications.py`:

```python
import asyncio
import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import (
    JobStatus,
    NotificationKind,
    NotificationStatus,
)
from researchflow.models import (
    AppSettings,
    Digest,
    Job,
    Notification,
    Run,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.digests import (
    RUN_ALERT,
    RUN_SUMMARY,
    compute_trigger_reasons,
    render_run_email,
    render_test_email,
)
from researchflow.services.mailer import (
    EmailSender,
    OutboundEmail,
    sanitize_delivery_error,
)

logger = logging.getLogger(__name__)
SEND_EMAIL_KIND = "send_email"
SEND_EMAIL_MAX_ATTEMPTS = 5
TEST_EMAIL_COOLDOWN_SECONDS = 60
TERMINAL_NOTIFICATION_STATUSES = {
    NotificationStatus.SENT.value,
    NotificationStatus.SKIPPED.value,
    NotificationStatus.FAILED.value,
}


class NotificationError(Exception):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        details: dict | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details or {}


def notification_message_id(notification_id: uuid.UUID) -> str:
    return f"<{notification_id}@researchflow.local>"


def _trigger_reasons(notification: Notification) -> list[str]:
    reasons = (notification.metadata_json or {}).get("trigger_reasons") or []
    return [str(reason) for reason in reasons]


def initial_delivery_skip_reason(
    email_sender: EmailSender,
    recipients: list[str],
) -> str | None:
    if not email_sender.configured:
        return "SMTP_NOT_CONFIGURED"
    if not recipients:
        return "NO_RECIPIENTS"
    return None


def delivery_skip_reason(
    notification: Notification,
    app_settings: AppSettings,
    email_sender: EmailSender,
    recipients: list[str],
) -> str | None:
    if notification.kind == NotificationKind.RUN_DIGEST.value:
        reasons = _trigger_reasons(notification)
        should_send = (
            RUN_SUMMARY in reasons and app_settings.digest_email_enabled
        ) or (
            RUN_ALERT in reasons and app_settings.failure_alerts_enabled
        )
        if not should_send:
            return "ALERTS_DISABLED"
    elif notification.kind == NotificationKind.BUDGET_ALERT.value:
        if (
            not app_settings.budget_alerts_enabled
            or not app_settings.monthly_budget_enabled
        ):
            return "ALERTS_DISABLED"
    else:
        return "ALERTS_DISABLED"
    if not recipients:
        return "NO_RECIPIENTS"
    if not email_sender.configured:
        return "SMTP_NOT_CONFIGURED"
    return None


async def create_run_notification(
    session: AsyncSession,
    *,
    digest: Digest,
    run: Run,
    content: dict,
    services: Services,
    app_settings: AppSettings,
) -> Notification | None:
    reasons = compute_trigger_reasons(
        run.status,
        run.warnings_json or [],
        app_settings,
    )
    if not reasons:
        return None
    rendered = render_run_email(content, reasons, services.settings)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = initial_delivery_skip_reason(
        services.email_sender, recipients
    )
    notification = Notification(
        kind=NotificationKind.RUN_DIGEST.value,
        status=(
            NotificationStatus.SKIPPED.value
            if skip_reason
            else NotificationStatus.PENDING.value
        ),
        event_key=f"run:{run.id}",
        watch_id=run.watch_id,
        run_id=run.id,
        digest_id=digest.id,
        recipients_json=recipients,
        subject=rendered.subject,
        body_text=rendered.body_text,
        body_html=rendered.body_html,
        attempts=0,
        last_error=None,
        skip_reason=skip_reason,
        metadata_json={"trigger_reasons": reasons},
    )
    session.add(notification)
    await session.flush()
    notification.metadata_json = {
        "trigger_reasons": reasons,
        "included": content["counts"]["included"],
        "borderline": content["counts"]["borderline"],
        "excluded": content["counts"]["excluded"],
        "message_id": notification_message_id(notification.id),
    }
    logger.info(
        "run notification created notification_id=%s kind=%s event_key=%s "
        "trigger_reasons=%s skip_reason=%s",
        notification.id,
        notification.kind,
        notification.event_key,
        ",".join(reasons),
        skip_reason,
    )
    if skip_reason is None:
        session.add(
            Job(
                kind=SEND_EMAIL_KIND,
                payload={"notification_id": str(notification.id)},
                max_attempts=SEND_EMAIL_MAX_ATTEMPTS,
            )
        )
    return notification


async def _load_notification_for_update(
    session: AsyncSession,
    notification_id: uuid.UUID,
) -> Notification | None:
    return await session.scalar(
        select(Notification)
        .where(Notification.id == notification_id)
        .with_for_update()
    )


async def _active_email_job_exists(
    session: AsyncSession,
    notification_id: uuid.UUID,
) -> bool:
    job = await session.scalar(
        select(Job.id)
        .where(
            Job.kind == SEND_EMAIL_KIND,
            Job.status.in_(
                [JobStatus.PENDING.value, JobStatus.RUNNING.value]
            ),
            Job.payload["notification_id"].astext == str(notification_id),
        )
        .limit(1)
    )
    return job is not None


async def send_notification(
    session: AsyncSession,
    job: Job,
    services: Services,
) -> None:
    notification_id = uuid.UUID(str(job.payload["notification_id"]))
    notification = await _load_notification_for_update(session, notification_id)
    if notification is None:
        raise RuntimeError("NOTIFICATION_NOT_FOUND")
    if notification.status in TERMINAL_NOTIFICATION_STATUSES:
        return
    app_settings = await get_or_create_app_settings(session)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = delivery_skip_reason(
        notification,
        app_settings,
        services.email_sender,
        recipients,
    )
    if skip_reason is not None:
        notification.status = NotificationStatus.SKIPPED.value
        notification.skip_reason = skip_reason
        notification.last_error = None
        await session.commit()
        logger.info(
            "email send skipped notification_id=%s recipients=%d reason=%s",
            notification.id,
            len(recipients),
            skip_reason,
        )
        return

    notification.status = NotificationStatus.SENDING.value
    notification.attempts += 1
    notification.last_error = None
    notification.skip_reason = None
    await session.commit()
    email = OutboundEmail(
        recipients=tuple(recipients),
        subject=notification.subject,
        body_text=notification.body_text,
        body_html=notification.body_html,
        message_id=notification_message_id(notification.id),
    )
    try:
        await asyncio.to_thread(services.email_sender.send, email)
    except Exception as exc:
        error = sanitize_delivery_error(exc)
        notification.status = (
            NotificationStatus.FAILED.value
            if job.attempts >= job.max_attempts
            else NotificationStatus.PENDING.value
        )
        notification.last_error = error
        notification.skip_reason = None
        try:
            await session.commit()
        except Exception:
            await session.rollback()
        logger.warning(
            "email send failure notification_id=%s recipients=%d category=%s",
            notification.id,
            len(recipients),
            error,
        )
        raise

    notification.status = NotificationStatus.SENT.value
    notification.sent_at = utcnow()
    notification.last_error = None
    notification.skip_reason = None
    await session.commit()
    logger.info(
        "email send success notification_id=%s recipients=%d",
        notification.id,
        len(recipients),
    )


async def retry_notification(
    session: AsyncSession,
    notification_id: uuid.UUID,
    services: Services,
) -> Notification:
    notification = await _load_notification_for_update(session, notification_id)
    if notification is None:
        raise NotificationError("NOTIFICATION_NOT_FOUND", "通知不存在。")
    if notification.status == NotificationStatus.SENT.value:
        raise NotificationError(
            "NOTIFICATION_ALREADY_SENT", "该通知已经发送。"
        )
    if notification.status in {
        NotificationStatus.PENDING.value,
        NotificationStatus.SENDING.value,
    }:
        raise NotificationError(
            "RETRY_ALREADY_QUEUED", "该通知已有待发送任务。"
        )
    if await _active_email_job_exists(session, notification.id):
        raise NotificationError(
            "RETRY_ALREADY_QUEUED", "该通知已有待发送任务。"
        )

    app_settings = await get_or_create_app_settings(session)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = delivery_skip_reason(
        notification,
        app_settings,
        services.email_sender,
        recipients,
    )
    if skip_reason is not None:
        notification.status = NotificationStatus.SKIPPED.value
        notification.skip_reason = skip_reason
        notification.last_error = None
        await session.commit()
        raise NotificationError(
            skip_reason,
            f"当前配置仍无法发送：{skip_reason}",
            details={"skip_reason": skip_reason},
        )

    notification.status = NotificationStatus.PENDING.value
    notification.last_error = None
    notification.skip_reason = None
    notification.sent_at = None
    session.add(
        Job(
            kind=SEND_EMAIL_KIND,
            payload={"notification_id": str(notification.id)},
            max_attempts=SEND_EMAIL_MAX_ATTEMPTS,
        )
    )
    await session.commit()
    return notification


async def send_test_email(
    session: AsyncSession,
    services: Services,
    *,
    now: datetime | None = None,
) -> None:
    app_settings = await get_or_create_app_settings(session, for_update=True)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    if not services.email_sender.configured:
        raise NotificationError(
            "SMTP_NOT_CONFIGURED", "SMTP 尚未配置完整。"
        )
    if not recipients:
        raise NotificationError(
            "NO_RECIPIENTS", "尚未配置收件人。"
        )
    current = now or utcnow()
    if (
        app_settings.last_test_email_at is not None
        and current - app_settings.last_test_email_at
        < timedelta(seconds=TEST_EMAIL_COOLDOWN_SECONDS)
    ):
        raise NotificationError(
            "TEST_EMAIL_TOO_SOON", "测试邮件发送过于频繁，请稍后再试。"
        )
    app_settings.last_test_email_at = current
    await session.commit()

    rendered = render_test_email(services.settings)
    email = OutboundEmail(
        recipients=tuple(recipients),
        subject=rendered.subject,
        body_text=rendered.body_text,
        body_html=rendered.body_html,
        message_id=f"<test-{uuid.uuid4()}@researchflow.local>",
    )
    try:
        await asyncio.to_thread(services.email_sender.send, email)
    except Exception as exc:
        error = sanitize_delivery_error(exc)
        logger.warning(
            "test email send failure recipients=%d category=%s",
            len(recipients),
            error,
        )
        raise NotificationError(
            "TEST_EMAIL_FAILED",
            f"测试邮件发送失败：{error}",
        ) from exc
    logger.info("test email send success recipients=%d", len(recipients))
```

- [ ] **Step 4: 注册 send_email Handler**

Modify `src/researchflow/services/worker_handlers.py`:

```python
from researchflow.services.notifications import send_notification
```

在 `build_handlers` 内追加：

```python
    async def send_email(session: AsyncSession, job: Job) -> None:
        await send_notification(session, job, services)
```

将返回字典改为：

```python
    return {
        "generate_plan": generate_plan,
        "pilot_plan": pilot_plan,
        "execute_baseline": execute_baseline,
        "send_email": send_email,
    }
```

- [ ] **Step 5: 运行通知测试与 Ruff**

Run: `uv run pytest tests/integration/test_notifications.py -q`

Expected: 设置 `TEST_DATABASE_URL` 时 PASS；否则 SKIP。

Run: `uv run ruff check src/researchflow/services/notifications.py src/researchflow/services/worker_handlers.py tests/integration/test_notifications.py`

Expected: no errors.

- [ ] **Step 6: 提交**

```bash
git add src/researchflow/services/notifications.py src/researchflow/services/worker_handlers.py tests/integration/test_notifications.py
git commit -m "feat: add outbox email notifications and delivery state machine"
```

### Task 9: Worker 维护、预算阈值告警、脱节清理与领取优先级

**Files:**
- Modify: `src/researchflow/services/notifications.py`
- Modify: `src/researchflow/jobs.py`
- Modify: `src/researchflow/worker.py`
- Test: `tests/integration/test_notification_maintenance.py`
- Modify: `tests/integration/test_jobs.py`

**Interfaces:**
- Consumes: Task 3 `acquire_budget_lock` / `build_budget_snapshot` / `budget_alert_threshold`；Task 6 `build_digest_content`；Task 8 通知创建/跳过规则。
- Produces: `process_missing_digests(session, services, *, limit=20) -> int`；`ensure_budget_alerts(session, services, *, now=None) -> Notification | None`；`cleanup_disconnected_notifications(session, *, now=None) -> int`；`run_notification_maintenance(session_factory, services, *, now=None, digest_limit=20) -> None`。
- Produces: `worker.run_maintenance(session_factory, services) -> None`；`claim_job` 对已可领取 Job 按 `send_email` 优先排序。
- 维护步骤 2–4 在独立 Session 中运行，异常记录后继续；恢复孤儿 Run 的异常仍向上抛出。

- [ ] **Step 1: 写失败的维护与预算告警测试**

Create `tests/integration/test_notification_maintenance.py`:

```python
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from researchflow import worker as worker_module
from researchflow.config import Settings
from researchflow.enums import NotificationKind, NotificationStatus, RunStatus
from researchflow.models import (
    Digest,
    Job,
    Notification,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    Watch,
    utcnow,
)
from researchflow.services import notifications as notification_module
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.notifications import (
    cleanup_disconnected_notifications,
    ensure_budget_alerts,
    process_missing_digests,
    run_notification_maintenance,
)


class FakeEmailSender:
    def __init__(self, *, configured=True):
        self.configured = configured
        self.emails = []

    def send(self, email):
        self.emails.append(email)


def make_services(sender):
    return SimpleNamespace(
        settings=Settings(
            _env_file=None,
            app_base_url="http://127.0.0.1:8000",
        ),
        email_sender=sender,
    )


async def configure_notifications(
    session,
    *,
    started=None,
    monthly_budget=Decimal("30.00"),
):
    app_settings = await get_or_create_app_settings(session)
    app_settings.email_recipients_json = ["ops@example.com"]
    app_settings.notifications_started_at = (
        started or utcnow() - timedelta(hours=1)
    )
    app_settings.monthly_budget_enabled = True
    app_settings.monthly_budget_usd = monthly_budget
    app_settings.digest_email_enabled = True
    app_settings.failure_alerts_enabled = True
    app_settings.budget_alerts_enabled = True
    await session.commit()
    return app_settings


async def seed_watch_plan(session):
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=[],
    )
    session.add(watch)
    await session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="VALIDATED",
        plan_json={},
    )
    session.add(plan)
    await session.flush()
    return watch, plan


async def add_run(
    session,
    watch,
    plan,
    *,
    status,
    finished_at=None,
    warnings=None,
    budget=Decimal("3.0"),
):
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=status,
        plan_version_id=plan.id,
        budget_limit_usd=budget,
        actual_cost_usd=0,
        warnings_json=warnings or [],
        started_at=finished_at or utcnow(),
        finished_at=finished_at,
    )
    session.add(run)
    await session.flush()
    return run


async def add_included_paper(session, run):
    paper = Paper(title="Included paper", authors=[], abstract="abstract")
    session.add(paper)
    await session.flush()
    session.add(
        RunPaper(
            run_id=run.id,
            paper_id=paper.id,
            screening_status="INCLUDED",
        )
    )
    await session.flush()


def fixed_now():
    return datetime(2026, 10, 15, 12, 0, tzinfo=UTC)


async def test_missing_digest_creates_digest_notification_and_job(db_session):
    await configure_notifications(db_session)
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.COMPLETED.value,
        finished_at=utcnow(),
    )
    await add_included_paper(db_session, run)
    await db_session.commit()
    services = make_services(FakeEmailSender())

    created = await process_missing_digests(db_session, services)
    assert created == 1

    digest = await db_session.scalar(select(Digest))
    assert digest is not None
    assert digest.run_id == run.id
    assert digest.content_json["counts"]["included"] == 1
    assert digest.content_json["links"]["digest"] == f"/digests/{digest.id}"
    notification = await db_session.scalar(select(Notification))
    assert notification is not None
    assert notification.digest_id == digest.id
    assert notification.status == NotificationStatus.PENDING.value
    assert notification.event_key == f"run:{run.id}"
    job = await db_session.scalar(select(Job))
    assert job is not None
    assert job.kind == "send_email"
    assert job.payload == {"notification_id": str(notification.id)}
    assert job.max_attempts == 5

    again = await process_missing_digests(db_session, services)
    assert again == 0
    assert len(list(await db_session.scalars(select(Digest)))) == 1
    assert len(list(await db_session.scalars(select(Notification)))) == 1
    assert len(list(await db_session.scalars(select(Job)))) == 1


async def test_missing_digest_respects_cutoff_and_notifies_empty_run(
    db_session,
):
    cutoff = utcnow() - timedelta(minutes=10)
    await configure_notifications(db_session, started=cutoff)
    watch, plan = await seed_watch_plan(db_session)
    old_run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.COMPLETED.value,
        finished_at=cutoff - timedelta(minutes=1),
    )
    new_run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.COMPLETED.value,
        finished_at=utcnow(),
        warnings=[],
    )
    await db_session.commit()

    created = await process_missing_digests(
        db_session, make_services(FakeEmailSender())
    )

    assert created == 1
    digest = await db_session.scalar(select(Digest))
    assert digest is not None
    assert digest.run_id == new_run.id
    assert digest.run_id != old_run.id
    notification = await db_session.scalar(select(Notification))
    assert notification is not None
    assert notification.run_id == new_run.id
    assert notification.metadata_json["trigger_reasons"] == ["RUN_SUMMARY"]
    assert notification.metadata_json["included"] == 0
    assert notification.metadata_json["excluded"] == 0
    job = await db_session.scalar(select(Job))
    assert job is not None
    assert job.payload == {"notification_id": str(notification.id)}


async def test_missing_digest_limit_orders_failures_and_notifies_each_once(
    db_session,
):
    await configure_notifications(db_session)
    watch, plan = await seed_watch_plan(db_session)
    now = utcnow()
    first = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.FAILED.value,
        finished_at=now - timedelta(minutes=2),
    )
    second = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.FAILED.value,
        finished_at=now - timedelta(minutes=1),
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())

    assert await process_missing_digests(db_session, services, limit=1) == 1
    notifications = list(await db_session.scalars(select(Notification)))
    assert len(notifications) == 1
    assert notifications[0].run_id == first.id
    assert notifications[0].metadata_json["trigger_reasons"] == [
        "RUN_SUMMARY",
        "RUN_ALERT",
    ]

    assert await process_missing_digests(db_session, services, limit=1) == 1
    notifications = list(
        await db_session.scalars(
            select(Notification).order_by(Notification.created_at)
        )
    )
    assert len(notifications) == 2
    assert {item.run_id for item in notifications} == {first.id, second.id}
    assert len(list(await db_session.scalars(select(Digest)))) == 2
    assert len(list(await db_session.scalars(select(Job)))) == 2


async def test_budget_alert_crosses_to_100_without_late_80(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("10.00"),
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())
    now = fixed_now()

    created = await ensure_budget_alerts(db_session, services, now=now)
    assert created is not None
    assert created.event_key == "budget:2026-10:100"
    assert created.kind == NotificationKind.BUDGET_ALERT.value
    assert created.status == NotificationStatus.PENDING.value
    assert created.metadata_json["threshold"] == 100
    assert await ensure_budget_alerts(db_session, services, now=now) is None

    run.budget_limit_usd = Decimal("8.50")
    await db_session.commit()
    assert await ensure_budget_alerts(db_session, services, now=now) is None
    assert len(list(await db_session.scalars(select(Notification)))) == 1


async def test_budget_alert_creates_80_then_100_once(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("8.50"),
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())
    now = fixed_now()

    first = await ensure_budget_alerts(db_session, services, now=now)
    assert first is not None
    assert first.event_key == "budget:2026-10:80"
    assert await ensure_budget_alerts(db_session, services, now=now) is None

    run.budget_limit_usd = Decimal("10.00")
    await db_session.commit()
    second = await ensure_budget_alerts(db_session, services, now=now)
    assert second is not None
    assert second.event_key == "budget:2026-10:100"
    assert await ensure_budget_alerts(db_session, services, now=now) is None
    assert len(list(await db_session.scalars(select(Notification)))) == 2
    assert len(list(await db_session.scalars(select(Job)))) == 2


async def test_budget_alert_toggle_and_month_reset(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("9.00"),
    )
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.budget_alerts_enabled = False
    await db_session.commit()
    services = make_services(FakeEmailSender())
    october = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    november = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)

    assert await ensure_budget_alerts(db_session, services, now=october) is None
    app_settings.budget_alerts_enabled = True
    await db_session.commit()
    first = await ensure_budget_alerts(db_session, services, now=october)
    assert first is not None
    assert first.event_key == "budget:2026-10:80"

    run.status = RunStatus.COMPLETED.value
    run.finished_at = utcnow()
    next_run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("9.00"),
    )
    await db_session.commit()

    second = await ensure_budget_alerts(db_session, services, now=november)
    assert second is not None
    assert second.event_key == "budget:2026-11:80"
    assert next_run.id != run.id


async def test_budget_alert_creation_skips_smtp_and_does_not_queue(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("9.00"),
    )
    await db_session.commit()

    created = await ensure_budget_alerts(
        db_session,
        make_services(FakeEmailSender(configured=False)),
        now=fixed_now(),
    )

    assert created is not None
    assert created.status == NotificationStatus.SKIPPED.value
    assert created.skip_reason == "SMTP_NOT_CONFIGURED"
    assert await db_session.scalar(select(Job)) is None


async def test_cleanup_marks_only_stale_notifications_without_active_jobs(
    db_session,
):
    now = utcnow()
    old = now - timedelta(minutes=6)
    recent = now - timedelta(minutes=1)

    async def add_notification(
        key,
        status,
        updated_at,
        *,
        job_status=None,
    ):
        notification = Notification(
            kind=NotificationKind.BUDGET_ALERT.value,
            status=status,
            event_key=key,
            recipients_json=["ops@example.com"],
            subject="subject",
            body_text="text",
            body_html="<p>html</p>",
            attempts=0,
            metadata_json={},
            created_at=updated_at,
            updated_at=updated_at,
        )
        db_session.add(notification)
        await db_session.flush()
        if job_status is not None:
            db_session.add(
                Job(
                    kind="send_email",
                    status=job_status,
                    payload={"notification_id": str(notification.id)},
                )
            )
        return notification

    stale_pending = await add_notification(
        "stale-pending", NotificationStatus.PENDING.value, old
    )
    stale_sending = await add_notification(
        "stale-sending", NotificationStatus.SENDING.value, old
    )
    active_pending = await add_notification(
        "active-pending",
        NotificationStatus.PENDING.value,
        old,
        job_status="PENDING",
    )
    active_running = await add_notification(
        "active-running",
        NotificationStatus.SENDING.value,
        old,
        job_status="RUNNING",
    )
    recent_pending = await add_notification(
        "recent-pending", NotificationStatus.PENDING.value, recent
    )
    stale_sent = await add_notification(
        "stale-sent", NotificationStatus.SENT.value, old
    )
    await db_session.commit()

    cleaned = await cleanup_disconnected_notifications(db_session, now=now)

    assert cleaned == 2
    for notification in (stale_pending, stale_sending):
        assert notification.status == NotificationStatus.FAILED.value
        assert notification.last_error == "DELIVERY_INTERRUPTED"
    for notification in (active_pending, active_running, recent_pending):
        assert notification.status in {
            NotificationStatus.PENDING.value,
            NotificationStatus.SENDING.value,
        }
        assert notification.last_error is None
    assert stale_sent.status == NotificationStatus.SENT.value


async def test_notification_maintenance_continues_after_step_failure(
    db_factory,
    monkeypatch,
):
    calls = []

    async def fail_digests(session, services, *, limit=20):
        raise RuntimeError("digest failure")

    async def fake_budget(session, services, *, now=None):
        calls.append("budget")

    async def fake_cleanup(session, *, now=None):
        calls.append("cleanup")

    monkeypatch.setattr(
        notification_module, "process_missing_digests", fail_digests
    )
    monkeypatch.setattr(
        notification_module, "ensure_budget_alerts", fake_budget
    )
    monkeypatch.setattr(
        notification_module,
        "cleanup_disconnected_notifications",
        fake_cleanup,
    )

    await run_notification_maintenance(
        db_factory,
        make_services(FakeEmailSender()),
        now=utcnow(),
        digest_limit=5,
    )

    assert calls == ["budget", "cleanup"]


async def test_run_maintenance_propagates_orphan_recovery_failure(
    db_factory,
    monkeypatch,
):
    calls = []

    async def fail_recovery(session_factory=None):
        raise RuntimeError("recovery failed")

    async def fake_notification_maintenance(session_factory, services):
        calls.append("notifications")

    monkeypatch.setattr(
        worker_module, "recover_orphaned_runs", fail_recovery
    )
    monkeypatch.setattr(
        worker_module,
        "run_notification_maintenance",
        fake_notification_maintenance,
    )

    with pytest.raises(RuntimeError, match="recovery failed"):
        await worker_module.run_maintenance(
            db_factory, make_services(FakeEmailSender())
        )

    assert calls == []
```

- [ ] **Step 2: 在 `tests/integration/test_jobs.py` 增加领取优先级测试**

Append:

```python
@pytest.mark.asyncio
async def test_claim_job_prefers_available_send_email_over_run_job(db_factory):
    now = utcnow()
    async with db_factory() as session:
        run_job = Job(
            kind="execute_baseline",
            payload={"run_id": "run"},
            available_at=now - timedelta(minutes=2),
            created_at=now - timedelta(minutes=3),
        )
        email_job = Job(
            kind="send_email",
            payload={"notification_id": "notification"},
            available_at=now,
            created_at=now,
        )
        session.add_all([run_job, email_job])
        await session.commit()
        email_job_id = email_job.id

    async with db_factory() as session:
        claimed = await claim_job(session, worker_id="test")

    assert claimed is not None
    assert claimed.id == email_job_id
    assert claimed.kind == "send_email"


@pytest.mark.asyncio
async def test_claim_job_does_not_preempt_send_email_backoff(db_factory):
    now = utcnow()
    async with db_factory() as session:
        run_job = Job(
            kind="execute_baseline",
            payload={"run_id": "run"},
            available_at=now - timedelta(minutes=2),
            created_at=now - timedelta(minutes=3),
        )
        email_job = Job(
            kind="send_email",
            payload={"notification_id": "notification"},
            available_at=now + timedelta(minutes=5),
            created_at=now - timedelta(minutes=4),
        )
        session.add_all([run_job, email_job])
        await session.commit()
        run_job_id = run_job.id

    async with db_factory() as session:
        claimed = await claim_job(session, worker_id="test")

    assert claimed is not None
    assert claimed.id == run_job_id
    assert claimed.kind == "execute_baseline"
```

- [ ] **Step 3: 运行测试确认失败**

Run: `uv run pytest tests/integration/test_notification_maintenance.py tests/integration/test_jobs.py -q`

Expected: FAIL because maintenance functions and claim priority do not exist（未设置 `TEST_DATABASE_URL` 时 SKIP）。

- [ ] **Step 4: 扩展通知服务**

In `src/researchflow/services/notifications.py`, extend imports:

```python
import time

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from researchflow.models import (
    AppSettings,
    Digest,
    Job,
    Notification,
    Run,
    utcnow,
)
from researchflow.services.budget import (
    acquire_budget_lock,
    budget_alert_threshold,
    build_budget_snapshot,
)
from researchflow.services.digests import (
    RUN_ALERT,
    RUN_SUMMARY,
    build_digest_content,
    compute_trigger_reasons,
    render_budget_alert_email,
    render_run_email,
    render_test_email,
)
from researchflow.state import TERMINAL_RUN_STATUSES
```

> Merge with existing imports; do not import the same name twice. Task 8 already defined `logger = logging.getLogger(__name__)` and imported `logging`; do not add either again.

Append:

```python
DISCONNECTED_NOTIFICATION_GRACE = timedelta(minutes=5)


async def process_missing_digests(
    session: AsyncSession,
    services: Services,
    *,
    limit: int = 20,
) -> int:
    app_settings = await get_or_create_app_settings(session)
    cutoff = app_settings.notifications_started_at
    run_ids = list(
        await session.scalars(
            select(Run.id)
            .outerjoin(Digest, Digest.run_id == Run.id)
            .where(
                Run.status.in_(TERMINAL_RUN_STATUSES),
                Run.finished_at.is_not(None),
                Run.finished_at >= cutoff,
                Digest.id.is_(None),
            )
            .order_by(Run.finished_at, Run.id)
            .limit(limit)
        )
    )
    await session.rollback()
    created = 0
    for run_id in run_ids:
        try:
            run = await session.get(Run, run_id)
            if run is None:
                await session.rollback()
                continue
            current_settings = await get_or_create_app_settings(session)
            digest_id = uuid.uuid4()
            started = time.perf_counter()
            content = await build_digest_content(
                session,
                run,
                services.settings,
                digest_id=digest_id,
            )
            digest = Digest(
                id=digest_id,
                watch_id=run.watch_id,
                run_id=run.id,
                dataset_version_id=run.dataset_version_id,
                content_json=content,
            )
            session.add(digest)
            await session.flush()
            duration_ms = int((time.perf_counter() - started) * 1000)
            notification = await create_run_notification(
                session,
                digest=digest,
                run=run,
                content=content,
                services=services,
                app_settings=current_settings,
            )
            await session.commit()
            created += 1
            logger.info(
                "digest created run_id=%s digest_id=%s notification_id=%s "
                "duration_ms=%d",
                run.id,
                digest.id,
                notification.id if notification is not None else None,
                duration_ms,
            )
        except IntegrityError:
            await session.rollback()
            logger.info("digest already created by another worker run_id=%s", run_id)
        except Exception:
            await session.rollback()
            logger.exception("digest generation failed run_id=%s", run_id)
    return created


async def ensure_budget_alerts(
    session: AsyncSession,
    services: Services,
    *,
    now: datetime | None = None,
) -> Notification | None:
    await acquire_budget_lock(session)
    app_settings = await get_or_create_app_settings(session)
    if (
        not app_settings.monthly_budget_enabled
        or not app_settings.budget_alerts_enabled
    ):
        await session.commit()
        return None
    snapshot = await build_budget_snapshot(session, services.settings, now=now)
    threshold = budget_alert_threshold(snapshot)
    if threshold is None:
        await session.commit()
        return None
    period = snapshot.period
    existing = set(
        await session.scalars(
            select(Notification.event_key).where(
                Notification.kind == NotificationKind.BUDGET_ALERT.value,
                Notification.event_key.in_(
                    [
                        f"budget:{period}:80",
                        f"budget:{period}:100",
                    ]
                ),
            )
        )
    )
    event_key = f"budget:{period}:{threshold}"
    if threshold == 80 and f"budget:{period}:100" in existing:
        await session.commit()
        return None
    if event_key in existing:
        await session.commit()
        return None

    budget = snapshot.as_dict()
    rendered = render_budget_alert_email(
        period, threshold, budget, services.settings
    )
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = initial_delivery_skip_reason(
        services.email_sender, recipients
    )
    notification = Notification(
        kind=NotificationKind.BUDGET_ALERT.value,
        status=(
            NotificationStatus.SKIPPED.value
            if skip_reason
            else NotificationStatus.PENDING.value
        ),
        event_key=event_key,
        watch_id=None,
        run_id=None,
        digest_id=None,
        recipients_json=recipients,
        subject=rendered.subject,
        body_text=rendered.body_text,
        body_html=rendered.body_html,
        attempts=0,
        last_error=None,
        skip_reason=skip_reason,
        metadata_json={},
    )
    try:
        session.add(notification)
        await session.flush()
        notification.metadata_json = {
            "threshold": threshold,
            "period": period,
            "limit_usd": budget["limit_usd"],
            "spent_usd": budget["spent_usd"],
            "reserved_usd": budget["reserved_usd"],
            "committed_usd": budget["committed_usd"],
            "available_usd": budget["available_usd"],
            "message_id": notification_message_id(notification.id),
        }
        if skip_reason is None:
            session.add(
                Job(
                    kind=SEND_EMAIL_KIND,
                    payload={"notification_id": str(notification.id)},
                    max_attempts=SEND_EMAIL_MAX_ATTEMPTS,
                )
            )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return None
    logger.info(
        "budget alert created notification_id=%s kind=%s event_key=%s "
        "period=%s threshold=%s committed_usd=%s",
        notification.id,
        notification.kind,
        notification.event_key,
        period,
        threshold,
        budget["committed_usd"],
    )
    return notification


async def cleanup_disconnected_notifications(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    cutoff = (now or utcnow()) - DISCONNECTED_NOTIFICATION_GRACE
    notifications = list(
        await session.scalars(
            select(Notification).where(
                Notification.status.in_(
                    [
                        NotificationStatus.PENDING.value,
                        NotificationStatus.SENDING.value,
                    ]
                ),
                Notification.updated_at < cutoff,
            )
        )
    )
    cleaned = 0
    for notification in notifications:
        if await _active_email_job_exists(session, notification.id):
            continue
        notification.status = NotificationStatus.FAILED.value
        notification.last_error = "DELIVERY_INTERRUPTED"
        notification.skip_reason = None
        cleaned += 1
    await session.commit()
    if cleaned:
        logger.warning("marked disconnected notifications failed count=%s", cleaned)
    return cleaned


async def run_notification_maintenance(
    session_factory: async_sessionmaker[AsyncSession],
    services: Services,
    *,
    now: datetime | None = None,
    digest_limit: int = 20,
) -> None:
    async def execute(name, operation):
        try:
            async with session_factory() as session:
                await operation(session)
        except Exception:
            logger.exception("notification maintenance failed step=%s", name)

    await execute(
        "missing_digests",
        lambda session: process_missing_digests(
            session, services, limit=digest_limit
        ),
    )
    await execute(
        "budget_alerts",
        lambda session: ensure_budget_alerts(session, services, now=now),
    )
    await execute(
        "disconnected_notifications",
        lambda session: cleanup_disconnected_notifications(session, now=now),
    )
```

- [ ] **Step 5: 修改 Worker 维护组合**

Modify `src/researchflow/worker.py` imports:

```python
from researchflow.runtime import Services, build_services
from researchflow.services.notifications import run_notification_maintenance
```

Add module-level:

```python
async def run_maintenance(
    session_factory: async_sessionmaker[AsyncSession],
    services: Services,
) -> None:
    await recover_orphaned_runs(session_factory)
    await run_notification_maintenance(session_factory, services)
```

In `main()` replace the `run_worker(..., before_claim=recover_orphaned_runs)` call with:

```python
        async def before_claim() -> None:
            await run_maintenance(get_session_factory(), services)

        tasks.create_task(
            run_worker(
                get_session_factory(), handlers, before_claim=before_claim
            ),
            name="researchflow-worker",
        )
```

`recover_orphaned_runs` continues to allow the explicit factory parameter；恢复异常仍向上抛出。

- [ ] **Step 6: 实现 send_email 领取优先级**

Modify `src/researchflow/jobs.py` imports:

```python
from sqlalchemy import case, inspect, select, update
```

Replace the claim statement's `order_by` with:

```python
        .order_by(
            case((Job.kind == "send_email", 0), else_=1),
            Job.available_at,
            Job.created_at,
        )
```

`available_at <= now`、`skip_locked=True` 与租约处理保持不变；优先级只在已可领取任务内生效。

- [ ] **Step 7: 运行本任务测试与 Ruff**

Run: `uv run pytest tests/integration/test_notification_maintenance.py tests/integration/test_jobs.py tests/integration/test_notifications.py -q`

Expected: 设置 `TEST_DATABASE_URL` 时 PASS；否则集成测试 SKIP。

Run: `uv run ruff check src/researchflow/services/notifications.py src/researchflow/jobs.py src/researchflow/worker.py tests/integration/test_notification_maintenance.py tests/integration/test_jobs.py`

Expected: no errors.

- [ ] **Step 8: 提交**

```bash
git add src/researchflow/services/notifications.py src/researchflow/jobs.py src/researchflow/worker.py tests/integration/test_notification_maintenance.py tests/integration/test_jobs.py
git commit -m "feat: add notification maintenance and budget threshold alerts"
```

### Task 10: 设置页、通知页、Digest 页与导航集成

**Files:**
- Modify: `src/researchflow/ui.py`
- Create: `src/researchflow/templates/settings.html`
- Create: `src/researchflow/templates/notifications.html`
- Create: `src/researchflow/templates/digest.html`
- Modify: `src/researchflow/templates/base.html`
- Modify: `src/researchflow/templates/index.html`
- Modify: `src/researchflow/templates/watch.html`
- Modify: `src/researchflow/templates/run.html`
- Test: `tests/integration/test_settings_notifications_ui.py`

**Interfaces:**
- Consumes: Task 2 `get_or_create_app_settings` / `parse_recipients` / `parse_monthly_budget` / `format_recipients`；Task 3 `build_budget_snapshot`；Task 8 `retry_notification` / `send_test_email` / `NotificationError`。
- Produces: `GET /settings`、`POST /settings`、`POST /settings/test-email`、`GET /notifications`、`POST /notifications/{id}/retry`（JSON）、`GET /digests/{id}`。
- Produces: 导航新增“通知”“设置”；首页月度预算卡片；主题页摘要链接；Run 页摘要与通知状态。
- 页面只读数据库和保存设置；不调用 LLM、不发真实邮件、不修改 Run。

- [ ] **Step 1: 写失败的 UI 集成测试**

Create `tests/integration/test_settings_notifications_ui.py`:

```python
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import (
    JobStatus,
    NotificationKind,
    NotificationStatus,
    RunStatus,
)
from researchflow.main import create_app
from researchflow.models import (
    AppSettings,
    Digest,
    Job,
    Notification,
    PlanVersion,
    Run,
    Watch,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class FakeEmailSender:
    def __init__(self, *, configured=True):
        self.configured = configured
        self.emails = []

    @property
    def status(self):
        return SimpleNamespace(
            configured=self.configured,
            host="smtp.example.com" if self.configured else "",
            port=587,
            security="starttls",
            from_address="rf@example.com",
            missing=() if self.configured else ("SMTP_HOST", "SMTP_FROM"),
        )

    def send(self, email):
        self.emails.append(email)


def make_services(sender):
    return Services(
        settings=Settings(_env_file=None, app_base_url="http://test"),
        gateway=None,
        connectors={},
        email_sender=sender,
    )


def make_client(services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    )


def actionable_papers(count=21):
    return [
        {
            "paper_id": str(uuid.uuid4()),
            "watch_paper_id": str(uuid.uuid4()),
            "title": f"Paper {index:02d}",
            "authors": ["Ada", "Bob"],
            "publication_date": f"2026-10-{index:02d}",
            "venue": "Journal of Memory",
            "doi": f"10.1000/paper{index}",
            "arxiv_id": f"2401.{index:05d}",
            "url": f"https://example.org/paper/{index}",
            "effective_status": "INCLUDED",
            "rationale": "studies agent memory",
            "confidence_band": "HIGH",
        }
        for index in range(1, count + 1)
    ]


def make_content(watch, run, digest_id):
    return {
        "version": 1,
        "watch": {
            "id": str(watch.id),
            "name": watch.name,
            "question": watch.question,
        },
        "run": {
            "id": str(run.id),
            "mode": run.mode,
            "trigger_type": run.trigger_type,
            "status": run.status,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat(),
            "actual_cost_usd": "0.012300",
            "budget_limit_usd": "3.0000",
            "warnings": [
                {
                    "code": "SOURCE_SEARCH_FAILED",
                    "message": "openalex timeout",
                }
            ],
        },
        "counts": {
            "candidates": 25,
            "included": 21,
            "borderline": 0,
            "excluded": 3,
            "failed": 0,
            "pending": 1,
            "known_skipped": 40,
        },
        "actionable_papers": actionable_papers(),
        "sources": [
            {
                "source": "openalex",
                "status": "PARTIAL",
                "records_seen": 50,
                "records_new": 21,
                "records_known": 40,
                "coverage_gap": {
                    "reason": "PAGINATION_LIMIT_REACHED",
                    "error": "upstream 503",
                },
            }
        ],
        "budget": {
            "enabled": True,
            "period": "2026-10",
            "limit_usd": "30.00",
            "spent_usd": "2.10",
            "reserved_usd": "13.00",
            "committed_usd": "15.10",
            "available_usd": "14.90",
        },
        "links": {
            "watch": f"/watches/{watch.id}",
            "run": f"/runs/{run.id}",
            "review": f"/watches/{watch.id}/review",
            "papers": f"/watches/{watch.id}/papers",
            "dataset": None,
            "settings": "/settings",
            "digest": f"/digests/{digest_id}",
        },
    }


async def seed_digest_run(
    db_session,
    *,
    notification_status=NotificationStatus.FAILED.value,
    last_error="SMTP timeout",
):
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.email_recipients_json = ["ops@example.com"]
    app_settings.notifications_started_at = utcnow() - timedelta(days=1)
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=["openalex"],
        status="ACTIVE",
    )
    db_session.add(watch)
    await db_session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="VALIDATED",
        plan_json={},
    )
    db_session.add(plan)
    await db_session.flush()
    now = utcnow()
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=RunStatus.COMPLETED_WITH_WARNINGS.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("3.0000"),
        actual_cost_usd=Decimal("0.012300"),
        warnings_json=[
            {"code": "SOURCE_SEARCH_FAILED", "message": "openalex timeout"}
        ],
        started_at=now,
        finished_at=now,
    )
    db_session.add(run)
    await db_session.flush()
    digest_id = uuid.uuid4()
    digest = Digest(
        id=digest_id,
        watch_id=watch.id,
        run_id=run.id,
        dataset_version_id=None,
        content_json=make_content(watch, run, digest_id),
    )
    db_session.add(digest)
    await db_session.flush()
    notification = Notification(
        kind=NotificationKind.RUN_DIGEST.value,
        status=notification_status,
        event_key=f"run:{run.id}",
        watch_id=watch.id,
        run_id=run.id,
        digest_id=digest.id,
        recipients_json=["ops@example.com"],
        subject="ResearchFlow AI 检查摘要",
        body_text="plain body",
        body_html="<p>html body</p>",
        attempts=5,
        last_error=last_error,
        skip_reason=None,
        metadata_json={
            "trigger_reasons": ["RUN_SUMMARY", "RUN_ALERT"],
            "message_id": f"<{uuid.uuid4()}@researchflow.local>",
        },
    )
    db_session.add(notification)
    await db_session.commit()
    return watch, run, digest, notification, app_settings


async def seed_settings(db_session):
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.email_recipients_json = ["ops@example.com"]
    await db_session.commit()
    return app_settings


@pytest.mark.asyncio
async def test_settings_page_saves_settings_test_email_and_budget_card(
    db_session,
):
    sender = FakeEmailSender()
    services = make_services(sender)

    async with make_client(services, db_session) as client:
        page = await client.get("/settings")
        assert page.status_code == 200
        assert "smtp.example.com" in page.text
        assert "已配置" in page.text
        assert "每轮运行摘要邮件" in page.text
        assert "即使本轮无新增" in page.text

        saved = await client.post(
            "/settings",
            data={
                "monthly_budget_enabled": "1",
                "monthly_budget_usd": "12.50",
                "email_recipients": "A@Example.com\nb@example.com",
                "digest_email_enabled": "1",
                "failure_alerts_enabled": "1",
                "budget_alerts_enabled": "1",
            },
        )
        assert saved.status_code == 303
        assert saved.headers["location"] == "/settings?saved=1"

        app_settings = await db_session.get(AppSettings, 1)
        assert app_settings is not None
        assert app_settings.monthly_budget_enabled is True
        assert app_settings.monthly_budget_usd == Decimal("12.50")
        assert [
            value.casefold() for value in app_settings.email_recipients_json
        ] == ["a@example.com", "b@example.com"]
        assert app_settings.digest_email_enabled is True
        assert app_settings.failure_alerts_enabled is True
        assert app_settings.budget_alerts_enabled is True

        index = await client.get("/")
        assert index.status_code == 200
        assert "月度预算" in index.text
        assert "12.50" in index.text

        test_sent = await client.post("/settings/test-email")
        assert test_sent.status_code == 303
        assert test_sent.headers["location"] == "/settings?test_sent=1"
        assert len(sender.emails) == 1
        assert [
            value.casefold() for value in sender.emails[0].recipients
        ] == ["a@example.com", "b@example.com"]

        sent_page = await client.get(test_sent.headers["location"])
        assert "测试邮件已发送" in sent_page.text

        too_soon = await client.post("/settings/test-email")
        assert too_soon.status_code == 303
        assert "test_error=TEST_EMAIL_TOO_SOON" in too_soon.headers["location"]
        error_page = await client.get(too_soon.headers["location"])
        assert "发送过于频繁" in error_page.text


@pytest.mark.asyncio
async def test_settings_page_rejects_invalid_values_without_saving(db_session):
    app_settings = await seed_settings(db_session)
    services = make_services(FakeEmailSender())

    async with make_client(services, db_session) as client:
        response = await client.post(
            "/settings",
            data={
                "monthly_budget_enabled": "1",
                "monthly_budget_usd": "0",
                "email_recipients": "bad-address",
            },
        )

    assert response.status_code == 422
    assert "收件人邮箱格式无效" in response.text
    assert "月度预算必须" in response.text
    await db_session.refresh(app_settings)
    assert app_settings.monthly_budget_usd == Decimal("30.00")
    assert app_settings.email_recipients_json == ["ops@example.com"]


@pytest.mark.asyncio
async def test_settings_page_shows_missing_smtp_configuration(db_session):
    await seed_settings(db_session)
    sender = FakeEmailSender(configured=False)
    services = make_services(sender)

    async with make_client(services, db_session) as client:
        page = await client.get("/settings")
        assert page.status_code == 200
        assert "未配置" in page.text
        assert "SMTP_HOST" in page.text
        assert "SMTP_FROM" in page.text

        attempted = await client.post("/settings/test-email")
        assert attempted.status_code == 303
        assert "test_error=SMTP_NOT_CONFIGURED" in attempted.headers["location"]
        error_page = await client.get(attempted.headers["location"])
        assert "SMTP 尚未配置完整" in error_page.text

    assert sender.emails == []


@pytest.mark.asyncio
async def test_notifications_page_and_retry_action(db_session):
    _, _, _, notification, _ = await seed_digest_run(db_session)
    services = make_services(FakeEmailSender())

    async with make_client(services, db_session) as client:
        page = await client.get("/notifications")
        assert page.status_code == 200
        assert "ResearchFlow AI 检查摘要" in page.text
        assert "运行摘要" in page.text
        assert "Agent memory" in page.text
        assert "失败（重试耗尽）" in page.text
        assert "SMTP timeout" in page.text
        assert f"/notifications/{notification.id}/retry" in page.text

        retried = await client.post(
            f"/notifications/{notification.id}/retry"
        )
        assert retried.status_code == 200
        assert retried.json()["status"] == NotificationStatus.PENDING.value

        unknown = await client.post(f"/notifications/{uuid.uuid4()}/retry")
        assert unknown.status_code == 404
        assert unknown.json()["code"] == "NOTIFICATION_NOT_FOUND"

    await db_session.refresh(notification)
    assert notification.status == NotificationStatus.PENDING.value
    assert notification.last_error is None
    job = await db_session.scalar(select(Job))
    assert job is not None
    assert job.kind == "send_email"
    assert job.status == JobStatus.PENDING.value
    assert job.payload == {"notification_id": str(notification.id)}


@pytest.mark.asyncio
async def test_digest_run_and_watch_pages_link_summary(db_session):
    watch, run, digest, _notification, _ = await seed_digest_run(db_session)
    services = make_services(FakeEmailSender())

    async with make_client(services, db_session) as client:
        page = await client.get(f"/digests/{digest.id}")
        assert page.status_code == 200
        assert "Agent memory" in page.text
        assert "Paper 21" in page.text
        assert "https://doi.org/10.1000/paper21" in page.text
        assert "https://arxiv.org/abs/2401.00021" in page.text
        assert "SOURCE_SEARCH_FAILED" in page.text
        assert "upstream 503" in page.text
        assert f'href="/runs/{run.id}"' in page.text
        assert 'href="/settings"' in page.text

        missing = await client.get(f"/digests/{uuid.uuid4()}")
        assert missing.status_code == 404

        run_page = await client.get(f"/runs/{run.id}")
        assert run_page.status_code == 200
        assert f'href="/digests/{digest.id}"' in run_page.text
        assert "失败（重试耗尽）" in run_page.text
        assert "SMTP timeout" in run_page.text

        watch_page = await client.get(f"/watches/{watch.id}")
        assert watch_page.status_code == 200
        assert f'href="/digests/{digest.id}"' in watch_page.text
```

- [ ] **Step 2: 运行 UI 测试确认失败**

Run: `uv run pytest tests/integration/test_settings_notifications_ui.py -q`

Expected: FAIL with 404/500 because the routes and templates do not exist（未设置 `TEST_DATABASE_URL` 时 SKIP）。

- [ ] **Step 3: 实现 UI 服务路由与页面数据**

Modify `src/researchflow/ui.py`.

Replace the imports with:

```python
import json
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.api.watches import Schedule as ScheduleConfig
from researchflow.api.watches import WatchCreate
from researchflow.db import get_session
from researchflow.enums import NotificationKind, NotificationStatus
from researchflow.models import (
    DatasetVersion,
    Digest,
    Notification,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    RunStage,
    SourceCheckpoint,
    Watch,
    WatchPaper,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import (
    AppSettingsError,
    format_recipients,
    get_or_create_app_settings,
    parse_monthly_budget,
    parse_recipients,
)
from researchflow.services.budget import build_budget_snapshot
from researchflow.services.compiler import (
    FieldSpec,
    PlanDraft,
    PlanTimeRange,
    SourceQuery,
)
from researchflow.services.exports import load_export_papers
from researchflow.services.impact import live_decision_counts, preview_is_fresh
from researchflow.services.notifications import (
    NotificationError,
    retry_notification,
    send_test_email,
)
from researchflow.services.plans import PlanError, edit_plan
from researchflow.services.reviews import ReviewError, review_borderline_paper
from researchflow.services.runs import RUN_STAGE_NAMES
from researchflow.services.scheduling import next_occurrence, parse_schedule
```

After the `SOURCE_LABELS` constant add:

```python
NOTIFICATION_KIND_LABELS = {
    NotificationKind.RUN_DIGEST.value: "运行摘要",
    NotificationKind.BUDGET_ALERT.value: "预算告警",
}
NOTIFICATION_STATUS_LABELS = {
    NotificationStatus.PENDING.value: "待发送",
    NotificationStatus.SENDING.value: "发送中",
    NotificationStatus.SENT.value: "已发送",
    NotificationStatus.FAILED.value: "失败（重试耗尽）",
    NotificationStatus.SKIPPED.value: "已跳过",
}
SKIP_REASON_LABELS = {
    "SMTP_NOT_CONFIGURED": "SMTP 未配置",
    "NO_RECIPIENTS": "未配置收件人",
    "ALERTS_DISABLED": "相关通知开关已关闭",
    "DELIVERY_INTERRUPTED": "投递中断，已停止重试",
}
TEST_EMAIL_ERRORS = {
    "SMTP_NOT_CONFIGURED": "SMTP 尚未配置完整，请检查 .env 中的 SMTP_* 设置。",
    "NO_RECIPIENTS": "尚未配置收件人。",
    "TEST_EMAIL_TOO_SOON": "测试邮件发送过于频繁，请 60 秒后重试。",
    "TEST_EMAIL_FAILED": "测试邮件发送失败，请检查 SMTP 配置与网络。",
}
templates.env.globals["NOTIFICATION_KIND_LABELS"] = NOTIFICATION_KIND_LABELS
templates.env.globals["NOTIFICATION_STATUS_LABELS"] = NOTIFICATION_STATUS_LABELS
templates.env.globals["SKIP_REASON_LABELS"] = SKIP_REASON_LABELS
```

Add these helpers after `_lines`:

```python
def _settings_form(app_settings) -> dict:
    return {
        "monthly_budget_enabled": app_settings.monthly_budget_enabled,
        "monthly_budget_usd": f"{app_settings.monthly_budget_usd:.2f}",
        "email_recipients": format_recipients(app_settings),
        "digest_email_enabled": app_settings.digest_email_enabled,
        "failure_alerts_enabled": app_settings.failure_alerts_enabled,
        "budget_alerts_enabled": app_settings.budget_alerts_enabled,
    }


async def _settings_context(
    session: AsyncSession,
    services: Services,
    *,
    form: dict | None = None,
    errors: list[str] | None = None,
    test_error: str = "",
    test_sent: bool = False,
    saved: bool = False,
) -> dict:
    app_settings = await get_or_create_app_settings(session)
    snapshot = await build_budget_snapshot(session, services.settings)
    return {
        "form": form if form is not None else _settings_form(app_settings),
        "errors": errors or [],
        "budget": snapshot.as_dict(),
        "smtp": services.email_sender.status,
        "test_error": (
            TEST_EMAIL_ERRORS.get(
                test_error, "测试邮件发送失败，请检查 SMTP 配置与网络。"
            )
            if test_error
            else ""
        ),
        "test_sent": test_sent,
        "saved": saved,
    }


def _digest_actionable_papers(content: dict) -> list[dict]:
    papers = []
    for item in content.get("actionable_papers") or []:
        if not isinstance(item, dict):
            continue
        paper = dict(item)
        doi = str(item.get("doi") or "").strip()
        arxiv_id = str(item.get("arxiv_id") or "").strip()
        paper["doi_url"] = (
            f"https://doi.org/{quote(doi, safe='/')}" if doi else ""
        )
        paper["arxiv_url"] = (
            f"https://arxiv.org/abs/{quote(arxiv_id, safe='/')}"
            if arxiv_id
            else ""
        )
        paper["link_url"] = safe_http_url(item.get("url"))
        authors = item.get("authors") or []
        paper["authors_text"] = "、".join(str(author) for author in authors)
        papers.append(paper)
    return papers
```

Replace the `index` route body with:

```python
@router.get("/", response_class=HTMLResponse)
async def index(request: Request, session: SessionDep):
    services = request.app.state.services
    await get_or_create_app_settings(session)
    snapshot = await build_budget_snapshot(session, services.settings)
    watches = (
        await session.scalars(select(Watch).order_by(Watch.created_at.desc()))
    ).all()
    return templates.TemplateResponse(
        request,
        "index.html",
        {"watches": watches, "budget": snapshot.as_dict()},
    )
```

Insert these routes immediately after the `index` route:

```python
@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, session: SessionDep):
    context = await _settings_context(
        session,
        request.app.state.services,
        test_error=request.query_params.get("test_error", ""),
        test_sent=request.query_params.get("test_sent") == "1",
        saved=request.query_params.get("saved") == "1",
    )
    return templates.TemplateResponse(request, "settings.html", context)


@router.post("/settings")
async def save_settings_form(
    request: Request,
    session: SessionDep,
    monthly_budget_enabled: Annotated[str | None, Form()] = None,
    monthly_budget_usd: Annotated[str, Form()] = "",
    email_recipients: Annotated[str, Form()] = "",
    digest_email_enabled: Annotated[str | None, Form()] = None,
    failure_alerts_enabled: Annotated[str | None, Form()] = None,
    budget_alerts_enabled: Annotated[str | None, Form()] = None,
):
    errors: list[str] = []
    recipients: list[str] = []
    monthly_budget = None
    try:
        recipients = parse_recipients(email_recipients)
    except AppSettingsError as exc:
        errors.append(exc.message)
    try:
        monthly_budget = parse_monthly_budget(monthly_budget_usd)
    except AppSettingsError as exc:
        errors.append(exc.message)

    if errors:
        form = {
            "monthly_budget_enabled": bool(monthly_budget_enabled),
            "monthly_budget_usd": monthly_budget_usd,
            "email_recipients": email_recipients,
            "digest_email_enabled": bool(digest_email_enabled),
            "failure_alerts_enabled": bool(failure_alerts_enabled),
            "budget_alerts_enabled": bool(budget_alerts_enabled),
        }
        context = await _settings_context(
            session,
            request.app.state.services,
            form=form,
            errors=errors,
        )
        await session.rollback()
        return templates.TemplateResponse(
            request, "settings.html", context, status_code=422
        )

    app_settings = await get_or_create_app_settings(session, for_update=True)
    app_settings.monthly_budget_enabled = bool(monthly_budget_enabled)
    app_settings.monthly_budget_usd = monthly_budget
    app_settings.email_recipients_json = recipients
    app_settings.digest_email_enabled = bool(digest_email_enabled)
    app_settings.failure_alerts_enabled = bool(failure_alerts_enabled)
    app_settings.budget_alerts_enabled = bool(budget_alerts_enabled)
    await session.commit()
    return RedirectResponse("/settings?saved=1", status_code=303)


@router.post("/settings/test-email")
async def settings_test_email(request: Request, session: SessionDep):
    try:
        await send_test_email(session, request.app.state.services)
    except NotificationError as exc:
        return RedirectResponse(
            f"/settings?test_error={quote(exc.code)}",
            status_code=303,
        )
    return RedirectResponse("/settings?test_sent=1", status_code=303)


@router.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request, session: SessionDep):
    notifications = list(
        await session.scalars(
            select(Notification)
            .order_by(Notification.created_at.desc())
            .limit(100)
        )
    )
    watch_ids = {
        item.watch_id for item in notifications if item.watch_id is not None
    }
    watch_names: dict[uuid.UUID, str] = {}
    if watch_ids:
        rows = await session.execute(
            select(Watch.id, Watch.name).where(Watch.id.in_(watch_ids))
        )
        watch_names = {watch_id: name for watch_id, name in rows}
    return templates.TemplateResponse(
        request,
        "notifications.html",
        {"notifications": notifications, "watch_names": watch_names},
    )


@router.post("/notifications/{notification_id}/retry")
async def retry_notification_form(
    notification_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    try:
        notification = await retry_notification(
            session, notification_id, request.app.state.services
        )
    except NotificationError as exc:
        status_code = (
            404 if exc.code == "NOTIFICATION_NOT_FOUND" else 409
        )
        return JSONResponse(
            {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
            status_code=status_code,
        )
    return JSONResponse(
        {"id": str(notification.id), "status": notification.status}
    )


@router.get("/digests/{digest_id}", response_class=HTMLResponse)
async def digest_page(
    digest_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    digest = await session.get(Digest, digest_id)
    if digest is None:
        raise HTTPException(status_code=404, detail="digest not found")
    content = (
        digest.content_json if isinstance(digest.content_json, dict) else {}
    )
    return templates.TemplateResponse(
        request,
        "digest.html",
        {
            "digest": digest,
            "content": content,
            "papers": _digest_actionable_papers(content),
        },
    )
```

In `watch_page`, before `if runs:` add `digest_by_run: dict[uuid.UUID, Digest] = {}`. Inside `if runs:` after the two existing aggregate queries add:

```python
        digest_rows = (
            await session.scalars(
                select(Digest).where(Digest.run_id.in_(run_ids))
            )
        ).all()
        digest_by_run = {digest.run_id: digest for digest in digest_rows}
```

Add `"digest_by_run": digest_by_run` to the watch template context.

In `run_page`, after the `dataset` lookup add:

```python
    digest = await session.scalar(
        select(Digest).where(Digest.run_id == run.id)
    )
    run_notification = (
        await session.scalar(
            select(Notification)
            .where(Notification.digest_id == digest.id)
            .order_by(Notification.created_at.desc())
            .limit(1)
        )
        if digest is not None
        else None
    )
```

Add `"digest": digest` and `"run_notification": run_notification` to the run template context.

- [ ] **Step 4: 创建设置、通知与 Digest 模板**

Create `src/researchflow/templates/settings.html`:

```html
{% extends "base.html" %}
{% block title %}设置 · ResearchFlow AI{% endblock %}
{% block content %}
<h1>设置</h1>
<p><a href="/notifications">查看通知记录</a></p>

{% if saved %}<div class="notice">设置已保存。开关与收件人变更只影响后续通知。</div>{% endif %}
{% if test_sent %}<div class="notice">测试邮件已发送，请检查收件箱。</div>{% endif %}
{% if test_error %}<div class="warning error">{{ test_error }}</div>{% endif %}
{% for error in errors %}<div class="warning error">{{ error }}</div>{% endfor %}

<div class="card">
  <h2 style="margin-top:0">本月占用</h2>
  {% if budget.get("enabled") %}
    <p>月份 <strong>{{ budget.get("period", "") }}</strong> · 已花 ${{ budget.get("spent_usd", "0.00") }} · 预占 ${{ budget.get("reserved_usd", "0.00") }} · 占用 ${{ budget.get("committed_usd", "0.00") }} · 可用 ${{ budget.get("available_usd", "0.00") }} / 上限 ${{ budget.get("limit_usd", "0.00") }}</p>
    {% if budget.get("overage_usd", "0.00") != "0.00" %}
      <div class="warning">已超出月度上限 ${{ budget.get("overage_usd") }}。</div>
    {% endif %}
  {% else %}
    <div class="warning">月度预算当前未启用；以下数字仍按同一公式计算，仅用于审计。</div>
    <p>月份 {{ budget.get("period", "") }} · 已花 ${{ budget.get("spent_usd", "0.00") }} · 预占 ${{ budget.get("reserved_usd", "0.00") }} · 可用 ${{ budget.get("available_usd", "0.00") }} / 上限 ${{ budget.get("limit_usd", "0.00") }}</p>
  {% endif %}
  <p class="muted">预算按 Asia/Shanghai 自然月统计，全系统共用一个上限；修改上限不会取消已排队或已开始的运行。“预占”是未结束运行剩余预算与计划生成预留之和。</p>
</div>

<div class="card">
  <h2 style="margin-top:0">预算与邮件通知</h2>
  <form method="post" action="/settings">
    <p><label><input type="checkbox" name="monthly_budget_enabled" value="1" {% if form.get("monthly_budget_enabled") %}checked{% endif %}> 启用全系统月度预算保护</label></p>
    <p><label>月度上限（USD） <input type="text" name="monthly_budget_usd" value="{{ form.get('monthly_budget_usd', '') }}" size="10"></label></p>
    <p><label>收件人（最多 20 个，换行或逗号分隔）<br><textarea name="email_recipients" rows="4" cols="60">{{ form.get("email_recipients", "") }}</textarea></label></p>
    <p><label><input type="checkbox" name="digest_email_enabled" value="1" {% if form.get("digest_email_enabled") %}checked{% endif %}> 每轮运行摘要邮件</label></p>
    <p><label><input type="checkbox" name="failure_alerts_enabled" value="1" {% if form.get("failure_alerts_enabled") %}checked{% endif %}> 失败告警邮件</label></p>
    <p><label><input type="checkbox" name="budget_alerts_enabled" value="1" {% if form.get("budget_alerts_enabled") %}checked{% endif %}> 月度预算阈值告警邮件</label></p>
    <p class="muted">“每轮运行摘要邮件”在每个非取消终态 Run 后发送纳入/待审核/排除统计，即使本轮无新增；关闭后，失败告警仍可单独发送。开关只影响邮件触发；每次 Run 的摘要仍始终生成。收件人和开关变更不会补发已结束运行的通知。</p>
    <button type="submit" class="primary">保存设置</button>
  </form>
</div>

<div class="card">
  <h2 style="margin-top:0">SMTP 状态</h2>
  <p>
    {% if smtp.configured %}<span class="badge">已配置</span>{% else %}<span class="badge">未配置</span>{% endif %}
    host {{ smtp.host or "—" }} · port {{ smtp.port or "—" }} · {{ smtp.security }} · from {{ smtp.from_address or "—" }}
  </p>
  {% if not smtp.configured %}
    <p>缺失项：{{ smtp.missing|join(", ") }}</p>
  {% endif %}
  <p class="muted">SMTP 主机、账号和密码只能通过 .env 配置，本页不读取、不显示密码。测试邮件不受月度预算限制。</p>
  <form method="post" action="/settings/test-email">
    <button type="submit">发送测试邮件</button>
  </form>
</div>
{% endblock %}
```

Create `src/researchflow/templates/notifications.html`:

```html
{% extends "base.html" %}
{% block title %}通知 · ResearchFlow AI{% endblock %}
{% block content %}
<h1>通知</h1>
<p class="muted">最近 100 条通知，按创建时间倒序。邮件投递为至少一次语义，极端情况下可能收到重复邮件。</p>
<p><a class="button" href="/settings">通知设置</a></p>

<div class="card table-wrap">
  <table>
    <thead>
      <tr><th>类型</th><th>邮件主题</th><th>Run</th><th>主题</th><th>摘要</th><th>状态</th><th>创建 / 发送</th><th>尝试</th><th>错误 / 跳过</th><th>操作</th></tr>
    </thead>
    <tbody>
      {% for notification in notifications %}
      <tr>
        <td>{{ NOTIFICATION_KIND_LABELS.get(notification.kind, notification.kind) }}</td>
        <td>{{ notification.subject }}</td>
        <td>
          {% if notification.run_id %}<a href="/runs/{{ notification.run_id }}">Run {{ (notification.run_id|string)[:8] }}</a>{% else %}—{% endif %}
        </td>
        <td>
          {% if notification.watch_id and watch_names.get(notification.watch_id) %}<a href="/watches/{{ notification.watch_id }}">{{ watch_names.get(notification.watch_id) }}</a>{% else %}—{% endif %}
        </td>
        <td>{% if notification.digest_id %}<a href="/digests/{{ notification.digest_id }}">查看</a>{% else %}—{% endif %}</td>
        <td><span class="badge">{{ NOTIFICATION_STATUS_LABELS.get(notification.status, notification.status) }}</span></td>
        <td>{{ notification.created_at|local_time }}{% if notification.sent_at %}<br>{{ notification.sent_at|local_time }}{% endif %}</td>
        <td>{{ notification.attempts }}</td>
        <td>
          {% if notification.last_error %}<code>{{ notification.last_error }}</code>
          {% elif notification.skip_reason %}{{ SKIP_REASON_LABELS.get(notification.skip_reason, "已跳过") }} <code>{{ notification.skip_reason }}</code>
          {% else %}—{% endif %}
        </td>
        <td>
          {% if notification.status in ["FAILED", "SKIPPED"] %}
            <button type="button" data-action="/notifications/{{ notification.id }}/retry">重发</button>
          {% else %}—{% endif %}
        </td>
      </tr>
      {% else %}
      <tr><td colspan="10" class="muted">还没有通知。</td></tr>
      {% endfor %}
    </tbody>
  </table>
</div>
{% endblock %}
```

Create `src/researchflow/templates/digest.html`:

```html
{% extends "base.html" %}
{% set watch_info = content.get("watch", {}) %}
{% set run_info = content.get("run", {}) %}
{% set counts = content.get("counts", {}) %}
{% set links = content.get("links", {}) %}
{% set budget = content.get("budget", {}) %}
{% block title %}检查摘要 · {{ watch_info.get("name", "ResearchFlow AI") }}{% endblock %}
{% block content %}
<h1>{{ watch_info.get("name", "") }} · 检查摘要</h1>
<p class="muted">{{ watch_info.get("question", "") }}</p>
<p>
  <span class="badge">{{ run_info.get("status", "") }}</span>
  模式 {{ run_info.get("mode", "") }} · 触发 {{ run_info.get("trigger_type", "") }}
  · 完成 {{ run_info.get("finished_at")|local_time }}
  · 成本 ${{ run_info.get("actual_cost_usd", "") }} / 预算 ${{ run_info.get("budget_limit_usd", "") }}
</p>
<p class="muted">摘要生成于 {{ digest.created_at|local_time }}；只含元数据，不含全文。</p>
<p>
  <a class="button" href="{{ links.get("watch", "/") }}">回到主题</a>
  <a class="button" href="{{ links.get("run", "/") }}">Run 详情</a>
  <a class="button" href="{{ links.get("review", "/") }}">Borderline 审核</a>
  <a class="button" href="{{ links.get("papers", "/") }}">候选论文与导出</a>
  {% if links.get("dataset") %}<a class="button" href="{{ links.get("dataset") }}">候选数据集</a>{% endif %}
  <a class="button" href="{{ links.get("settings", "/settings") }}">设置</a>
</p>

<div class="card">
  <h2 style="margin-top:0">本次计数</h2>
  <div class="grid">
    {% for key, label in [("candidates", "候选"), ("included", "纳入"), ("borderline", "待审核"), ("excluded", "排除"), ("failed", "失败"), ("pending", "待处理"), ("known_skipped", "已知跳过")] %}
      <div><strong>{{ counts.get(key, 0) }}</strong><div class="muted">{{ label }}</div></div>
    {% endfor %}
  </div>
</div>

<div class="card">
  <h2 style="margin-top:0">本次纳入 / 待审核论文</h2>
  {% if papers %}
  <div class="table-wrap">
    <table>
      <thead><tr><th>标题</th><th>作者</th><th>日期</th><th>期刊</th><th>DOI / arXiv / URL</th><th>状态</th><th>理由</th><th>置信度</th></tr></thead>
      <tbody>
        {% for paper in papers %}
        <tr>
          <td>{{ paper.get("title", "") }}</td>
          <td>{{ paper.get("authors_text", "") }}</td>
          <td>{{ paper.get("publication_date") or "—" }}</td>
          <td>{{ paper.get("venue") or "—" }}</td>
          <td>
            {% if paper.get("doi") %}<div>DOI {{ paper.get("doi") }}{% if paper.get("doi_url") %} · <a href="{{ paper.get("doi_url") }}" rel="noreferrer">打开</a>{% endif %}</div>{% endif %}
            {% if paper.get("arxiv_id") %}<div>arXiv {{ paper.get("arxiv_id") }}{% if paper.get("arxiv_url") %} · <a href="{{ paper.get("arxiv_url") }}" rel="noreferrer">打开</a>{% endif %}</div>{% endif %}
            {% if paper.get("link_url") %}<div><a href="{{ paper.get("link_url") }}" rel="noreferrer">原文链接</a></div>{% endif %}
          </td>
          <td>{{ paper.get("effective_status", "") }}</td>
          <td>{{ paper.get("rationale") or "—" }}</td>
          <td>{{ paper.get("confidence_band") or "—" }}</td>
        </tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
  {% else %}
  <p class="muted">本次没有新纳入或待审核论文。</p>
  {% endif %}
</div>

<div class="card">
  <h2 style="margin-top:0">逐来源状态</h2>
  <table>
    <thead><tr><th>来源</th><th>状态</th><th>读取</th><th>新增</th><th>已知跳过</th><th>覆盖缺口</th></tr></thead>
    <tbody>
      {% for source in content.get("sources", []) %}
      {% set gap = source.get("coverage_gap") or {} %}
      <tr>
        <td>{{ source.get("source", "") }}</td>
        <td><span class="badge">{{ source.get("status", "") }}</span></td>
        <td>{{ source.get("records_seen", 0) }}</td>
        <td>{{ source.get("records_new", 0) }}</td>
        <td>{{ source.get("records_known", 0) }}</td>
        <td>{{ gap.get("reason") or gap.get("error") or "" }}</td>
      </tr>
      {% else %}
      <tr><td colspan="6" class="muted">没有来源记录。</td></tr>
      {% endfor %}
    </tbody>
  </table>
</div>

<div class="card">
  <h2 style="margin-top:0">警告</h2>
  {% for warning in run_info.get("warnings") or [] %}
    <div class="warning"><code>{{ warning.get("code", "") }}</code> {{ warning.get("message", "") }}</div>
  {% else %}
    <p class="muted">没有警告。</p>
  {% endfor %}
</div>

<div class="card">
  <h2 style="margin-top:0">生成时月度预算快照</h2>
  {% if not budget.get("enabled") %}<div class="warning">生成时月度预算未启用；金额仍按同一公式保留用于审计。</div>{% endif %}
  <p>月份 {{ budget.get("period", "") }} · 已花 ${{ budget.get("spent_usd", "0.00") }} · 预占 ${{ budget.get("reserved_usd", "0.00") }} · 占用 ${{ budget.get("committed_usd", "0.00") }} · 可用 ${{ budget.get("available_usd", "0.00") }} / 上限 ${{ budget.get("limit_usd", "0.00") }}</p>
  <p class="muted">这是摘要生成时的快照，不随后续消费变化。</p>
</div>
{% endblock %}
```

- [ ] **Step 5: 更新导航、首页、主题页与 Run 页**

In `src/researchflow/templates/base.html` replace the nav line with:

```html
  <nav>
    <a href="/">ResearchFlow AI</a>
    <span class="muted" style="margin-left:12px">候选库 · 人工审核 · 导出</span>
    <span style="margin-left:18px"><a href="/notifications">通知</a></span>
    <span style="margin-left:12px"><a href="/settings">设置</a></span>
  </nav>
```

In the same file replace the front-end error parsing line:

```javascript
              message = payload.code || payload.detail || message;
```

with:

```javascript
              message = payload.message || payload.code || payload.detail || message;
```

In `src/researchflow/templates/index.html`, insert after the “新建主题” paragraph:

```html
<div class="card">
  <h2 style="margin-top:0">月度预算</h2>
  {% if budget.get("enabled") %}
    <p>月份 {{ budget.get("period", "") }} · 已花 ${{ budget.get("spent_usd", "0.00") }} · 预占 ${{ budget.get("reserved_usd", "0.00") }} · 可用 ${{ budget.get("available_usd", "0.00") }} / 上限 ${{ budget.get("limit_usd", "0.00") }}</p>
    {% if budget.get("overage_usd", "0.00") != "0.00" %}
      <div class="warning">已超出月度上限 ${{ budget.get("overage_usd") }}。</div>
    {% endif %}
  {% else %}
    <p>未启用。</p>
  {% endif %}
  <p><a href="/settings">打开设置</a> · <a href="/notifications">查看通知</a></p>
</div>
```

In `src/researchflow/templates/watch.html` change the run table header from:

```html
    <thead><tr><th>时间</th><th>模式</th><th>触发</th><th>状态</th><th>本次候选</th><th>已知跳过</th><th>成本</th><th></th></tr></thead>
```

to:

```html
    <thead><tr><th>时间</th><th>模式</th><th>触发</th><th>状态</th><th>本次候选</th><th>已知跳过</th><th>成本</th><th>摘要</th><th></th></tr></thead>
```

and replace the row's detail cell:

```html
        <td><a href="/runs/{{ run.id }}">详情</a></td>
```

with:

```html
        <td>{% if digest_by_run.get(run.id) %}<a href="/digests/{{ digest_by_run.get(run.id).id }}">摘要</a>{% else %}—{% endif %}</td>
        <td><a href="/runs/{{ run.id }}">详情</a></td>
```

Also change that table's empty row `colspan="8"` to `colspan="9"`.

In `src/researchflow/templates/run.html`, insert after the first `<p class="muted">模式 ...` line:

```html
{% if digest %}
<p><a class="button" href="/digests/{{ digest.id }}">查看本次摘要</a></p>
{% endif %}
<p class="muted">
  通知：
  {% if run_notification %}
    <span class="badge">{{ NOTIFICATION_STATUS_LABELS.get(run_notification.status, run_notification.status) }}</span>
    {% if run_notification.last_error %} · {{ run_notification.last_error }}{% elif run_notification.skip_reason %} · {{ SKIP_REASON_LABELS.get(run_notification.skip_reason, run_notification.skip_reason) }}{% endif %}
    · <a href="/notifications">通知记录</a>
  {% else %}
    未触发邮件
  {% endif %}
</p>
```

- [ ] **Step 6: 运行 UI 测试与 Ruff**

Run: `uv run pytest tests/integration/test_settings_notifications_ui.py -q`

Expected: 设置 `TEST_DATABASE_URL` 时 PASS；否则 SKIP。

Run: `uv run ruff check src/researchflow/ui.py tests/integration/test_settings_notifications_ui.py`

Expected: no errors.

- [ ] **Step 7: 提交**

```bash
git add src/researchflow/ui.py src/researchflow/templates/settings.html src/researchflow/templates/notifications.html src/researchflow/templates/digest.html src/researchflow/templates/base.html src/researchflow/templates/index.html src/researchflow/templates/watch.html src/researchflow/templates/run.html tests/integration/test_settings_notifications_ui.py
git commit -m "feat: add settings, notifications, and digest pages"
```

### Task 11: 配置示例、README、全量验证与迁移往返

**Files:**
- Modify: `.env.example`
- Modify: `README.md`

**Interfaces:**
- 不新增运行时代码。
- 文档明确 SMTP 凭据只在环境变量；只在应用中配置收件人、开关和月度上限。
- 迁移往返只在一次性本地测试库执行，绝不指向真实数据库。

- [ ] **Step 1: 更新 `.env.example`**

Append these placeholder values（不要读取或修改 `.env`）:

```dotenv
APP_BASE_URL=http://127.0.0.1:8000
SMTP_HOST=
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USERNAME=
SMTP_PASSWORD=
SMTP_FROM=
SMTP_TIMEOUT_S=10.0
PLAN_GENERATION_RESERVE_USD=1.00
```

Add a comment above them:

```dotenv
# Email is optional. Configure SMTP_HOST and SMTP_FROM to enable notifications.
# Set both SMTP_USERNAME and SMTP_PASSWORD, or leave both empty for no-auth SMTP.
# APP_BASE_URL is only used to build absolute links in emails.
```

- [ ] **Step 2: 更新 README 范围与配置**

In `README.md`, replace the first scope paragraph with:

```markdown
研究小组自用的定期学术论文追踪系统。当前版本覆盖“新建主题 → 计划草案 → Pilot → 人工批准 → 基线候选数据集 → 增量检查点与 DELTA → 自动检查计划 → Borderline 人工审核 → 多格式导出 → 检查摘要与邮件通知”的完整闭环，并支持计划编辑、计划变更影响预览、失败告警与全系统月度预算保护。摘要字段抽取、证据与全文按需属于后续阶段。
```

In “范围与边界”, replace the per-run budget bullet and add notification/budget bullets:

```markdown
- 每次增量运行有独立预算（默认 $3），基线默认 $10；单次 Run 有硬预算上限。另有全系统月度预算（默认 $30/月，可在设置页修改）。
- 每次终态 Run 生成一条站内 digest，并通过 SMTP 邮件发送本轮纳入/待审核/排除统计（即使 0 新增）；失败告警合并进同一封。可在设置页关闭每轮摘要，保留失败告警。邮件投递为至少一次，极端情况下可能重复。
- 自动发布候选快照，不阻塞人工审核；Borderline 提供人工复核表，人工结论写回实时文献库，但不改写已发布的数据集快照。
```

In “前置条件”, add:

```markdown
- 可选：SMTP 服务器与发件地址（启用邮件通知时）。未配置 SMTP 时 digest、通知审计与预算保护仍正常工作，但不会实际发信。
```

In “配置”, extend the numbered steps:

```markdown
4. 如需邮件通知，填入 `SMTP_HOST`、`SMTP_FROM`，按服务器要求设置 `SMTP_PORT`、`SMTP_SECURITY`（`starttls` / `ssl` / `none`）与 `SMTP_USERNAME` / `SMTP_PASSWORD`。用户名和密码必须同时设置或同时留空。先用 `/settings` 的“发送测试邮件”验证。
5. 确认 `APP_BASE_URL` 是浏览器可访问的本机地址（默认 `http://127.0.0.1:8000`），邮件中的 digest 链接基于它生成。
6. 收件人、三个通知开关与月度预算上限在应用内 `/settings` 配置，不写入 `.env`。SMTP 密码只存在于 `.env`，设置页只显示是否已配置，不显示密码。
```

- [ ] **Step 3: 更新 README 使用流程**

After UI 使用流程第 10 条 add:

```markdown
11. 打开 `/settings` 配置月度预算上限、邮件收件人与通知开关；SMTP 配置状态只读展示，可发送测试邮件（60 秒冷却）。
12. 打开 `/notifications` 查看最近 100 条通知；`FAILED` / `SKIPPED` 可重发。邮件投递失败不会影响 Run、数据集发布或导出。
13. 每次终态 Run 都会在站内生成 digest；非取消的运行默认发送每轮摘要邮件（含纳入/待审核/排除计数）。从主题页 Run 表格的“摘要”或 Run 详情页的“查看本次摘要”进入。取消 Run 会生成 digest，但不发送运行邮件。
```

After “自动检查与增量检查点” add:

```markdown
### Digest、通知与月度预算

- 迁移后完成的每个终态 Run（`COMPLETED`、`COMPLETED_WITH_WARNINGS`、`FAILED`、`CANCELLED`）生成恰好一条 digest。迁移前的历史 Run 不补发。digest 页面展示本次计数、纳入/待审核论文全部条目、逐来源状态、覆盖缺口、全部警告和生成时的预算快照。
- 每个非取消终态 Run（包括 0 新增）都创建运行邮件，邮件含纳入/待审核/排除计数；取消的运行只生成站内 digest。关闭“每轮运行摘要邮件”后，只有应告警的 Run 创建通知。每个 Run 最多创建一条运行摘要通知，失败告警与摘要合并。
- 失败告警覆盖 Run 失败、来源失败/跳过/未配置、分页未完成、筛选批次失败和单次 Run 预算耗尽。SMTP 投递失败与调度器自身错误不会额外生成告警。
- 全局收件人最多 20 个。`PENDING` 表示待发送，`SENDING` 表示发送中，`SENT` 表示已发送，`FAILED` 表示重试耗尽，`SKIPPED` 表示按配置跳过。SMTP 未配置、无收件人或相关开关关闭时，通知仍留档但标记为 `SKIPPED`。
- 月度预算是全系统一个上限，按 `Asia/Shanghai` 自然月计算：已花 + 预占。预占包含未终态 Run 的剩余预算和待执行计划生成的固定预留（`PLAN_GENERATION_RESERVE_USD`）。达到上限后阻止新的付费计划生成、手动/定时 Run，以及会产生费用的计划批准；0 预算 Run 与 `FUTURE_ONLY` 批准仍可用，已排队/运行中的工作继续。
- 默认启用、默认上限 $30.00；迁移后若当前占用已超过上限，新的付费工作会被阻止，直到在设置页调整。预算达到 80% / 100% 时发送阈值告警（若已启用）；100% 时不会同时补发 80% 告警。
- 通知采用数据库 outbox + Worker 队列，至少一次投递；Message-ID 对同一通知稳定，但 SMTP 重试或崩溃恢复后仍可能出现重复邮件。
```

- [ ] **Step 4: 更新 README 测试、成本与排障**

Replace the automation coverage sentence in “测试” with:

```markdown
`TEST_DATABASE_URL` 未设置时数据库测试会跳过；该 URL 仅用于本机测试。自动化测试使用 FakeConnector、FakeGateway 与 FakeEmailSender，覆盖 Watch → Plan → Pilot → Approve → Baseline/DELTA Run → Candidate Dataset、检查点与已知跳过、定时调度、新建主题与计划编辑 UI、影响预览与三种应用方式、人工结论保护、CSV/RIS/BibTeX 格式、状态/标题筛选、Borderline 审核写回与审核后导出，以及 digest 内容、每轮摘要（含 0 新增）、邮件渲染安全、通知状态机、月度预算阻止、阈值告警和设置/通知/摘要页面。真实 DeepSeek、OpenAlex 与 arXiv 已用于本地手工验收，但不属于自动化测试；SMTP 需在配置后由用户通过设置页“发送测试邮件”验证，未纳入自动化测试。
```

In “成本与预算”, append after the existing per-Run budget paragraph:

```markdown
月度预算在同一自然月内全系统共享；设置页展示月份、已花、预占、占用、可用与上限。`spent` 读取本月 `model_calls` 的实际成本，`reserved` 是未终态 Run 剩余预算与待执行计划生成预留之和。预算告警邮件反映创建通知时的金额，不随后续消费改写。达到 100% 后新的付费工作会被阻止，但不会取消已开始或已排队的工作。
```

In “故障排查”, append:

```markdown
- 没有收到例行摘要邮件：确认 Worker 正在运行、`/settings` 中 SMTP 显示“已配置”、至少有一个收件人，且“每轮运行摘要邮件”或“失败告警”开关开启；再到 `/notifications` 查看状态与跳过原因。
- 测试邮件失败：检查 `SMTP_HOST`、`SMTP_PORT`、`SMTP_SECURITY`、账号密码（部分邮箱需要应用专用密码）与网络；设置页会显示受控错误提示，不会显示密码。
- 通知显示 `SMTP_NOT_CONFIGURED` / `NO_RECIPIENTS` / `ALERTS_DISABLED`：补齐 `.env` SMTP 配置、在设置页添加收件人、开启对应开关后，可在 `/notifications` 手动重发。
- 新建运行或计划被 `MONTHLY_BUDGET_EXHAUSTED` 拒绝：到 `/settings` 查看本月已花与预占，调整上限或等待未结束运行完成；该限制不会取消已排队/运行中的工作。
- 重复收到同一通知：邮件投递是至少一次语义；同一 `Message-ID` 的重试在客户端也可能显示为重复。
```

In “后续阶段”, replace the numbered list with:

```markdown
1. 摘要字段抽取、证据片段、规则/LLM 复核、风险分级、抽样审核、gold set 评测，以及导出字段扩展。
2. RETRY 策略与未审核项结转。
3. 按需全文、RECONCILE、SSRF/密钥加固和运维。
```

- [ ] **Step 5: 运行全量静态检查与测试**

Run: `uv run ruff check .`

Expected: no errors.

Run: `uv run pytest tests/unit -q`

Expected: PASS.

Run（设置 `TEST_DATABASE_URL` 指向专用本地测试库后）: `uv run pytest -q`

Expected: PASS；数据库中已存在的本地开发数据不应作为测试库。

- [ ] **Step 6: 在一次性测试库验证迁移往返**

> 以下命令只能对专用迁移测试库执行，不得使用真实开发库。用本机 PostgreSQL 管理账号创建与删除该库。

```bash
createdb -h localhost -p 5432 -U postgres researchflow_migration_check
export DATABASE_URL="postgresql+asyncpg://postgres@localhost:5432/researchflow_migration_check"
uv run alembic upgrade head
uv run alembic downgrade 0002
uv run alembic upgrade head
uv run alembic current
uv run alembic downgrade base
dropdb -h localhost -p 5432 -U postgres researchflow_migration_check
unset DATABASE_URL
```

Expected: `upgrade head` 成功；`downgrade 0002` 移除新增表并保留旧表；再次 `upgrade head` 成功；`alembic current` 输出 `0003 (head)`；`downgrade base` 成功。

如果本机 PostgreSQL 需要密码，使用 `PGPASSWORD` 环境变量或已有的本机管理连接；不要把密码写进命令历史或文档。若无法创建一次性库，记录“迁移往返未执行”，不要改用真实开发库代替。

- [ ] **Step 7: 确认没有敏感文件改动并做最终提交**

Run: `git status --short`

Expected: 只包含本功能相关文件；不得出现 `.env`、密钥、邮件日志或真实数据导出。

Run:

```bash
git add .env.example README.md
git commit -m "docs: document digest notifications and monthly budget"
```

不推送、不合并；由用户决定后续分支处理。

