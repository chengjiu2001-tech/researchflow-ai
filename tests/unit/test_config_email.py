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
