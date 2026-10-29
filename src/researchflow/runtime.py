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
