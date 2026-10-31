import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import RunStatus
from researchflow.jobs import Handler
from researchflow.models import Job
from researchflow.runtime import Services
from researchflow.services.notifications import send_notification
from researchflow.services.pilot import run_pilot
from researchflow.services.plans import generate_plan_for_version
from researchflow.services.publisher import publish_candidate_run
from researchflow.services.runs import BaselineRunner, mark_run_failed


def build_handlers(services: Services) -> dict[str, Handler]:
    async def generate_plan(session: AsyncSession, job: Job) -> None:
        plan_id = uuid.UUID(job.payload["plan_version_id"])
        research_brief = job.payload.get("research_brief")
        await generate_plan_for_version(
            session,
            plan_id,
            services.gateway,
            research_brief=(
                research_brief if isinstance(research_brief, str) else None
            ),
            model=services.settings.deepseek_plan_model,
        )

    async def pilot_plan(session: AsyncSession, job: Job) -> None:
        plan_id = uuid.UUID(job.payload["plan_version_id"])
        await run_pilot(session, plan_id, services.connectors)

    async def execute_baseline(session: AsyncSession, job: Job) -> None:
        run_id = uuid.UUID(job.payload["run_id"])
        try:
            run = await BaselineRunner(services).run(session, run_id)
            if run.status == RunStatus.SCREENING.value:
                await publish_candidate_run(session, run.id)
        except Exception as exc:
            await mark_run_failed(session, run_id, f"{type(exc).__name__}: {exc}")
            raise

    async def send_email(session: AsyncSession, job: Job) -> None:
        await send_notification(session, job, services)

    return {
        "generate_plan": generate_plan,
        "pilot_plan": pilot_plan,
        "execute_baseline": execute_baseline,
        "send_email": send_email,
    }
