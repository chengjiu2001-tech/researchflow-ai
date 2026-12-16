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
