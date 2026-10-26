import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.jobs import Handler
from researchflow.models import Job
from researchflow.runtime import Services
from researchflow.services.pilot import run_pilot
from researchflow.services.plans import generate_plan_for_version


def build_handlers(services: Services) -> dict[str, Handler]:
    async def generate_plan(session: AsyncSession, job: Job) -> None:
        plan_id = uuid.UUID(job.payload["plan_version_id"])
        await generate_plan_for_version(
            session,
            plan_id,
            services.gateway,
            model=services.settings.deepseek_plan_model,
        )

    async def pilot_plan(session: AsyncSession, job: Job) -> None:
        plan_id = uuid.UUID(job.payload["plan_version_id"])
        await run_pilot(session, plan_id, services.connectors)

    return {
        "generate_plan": generate_plan,
        "pilot_plan": pilot_plan,
    }
