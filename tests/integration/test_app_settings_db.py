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
