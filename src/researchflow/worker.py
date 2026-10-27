import asyncio
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from researchflow.config import get_settings
from researchflow.db import get_session_factory, init_db
from researchflow.jobs import run_worker
from researchflow.runtime import build_services
from researchflow.services.runs import reconcile_orphaned_runs
from researchflow.services.worker_handlers import build_handlers

logger = logging.getLogger(__name__)


async def recover_orphaned_runs(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> list[uuid.UUID]:
    factory = session_factory or get_session_factory()
    async with factory() as session:
        recovered = await reconcile_orphaned_runs(session)
    if recovered:
        logger.warning(
            "recovered %d orphaned baseline run(s): %s",
            len(recovered),
            ", ".join(str(run_id) for run_id in recovered),
        )
    return recovered


async def main() -> None:
    settings = get_settings()
    init_db(settings.database_url)
    services = build_services(settings)
    handlers = build_handlers(services)
    logger.info("worker started")
    await run_worker(
        get_session_factory(), handlers, before_claim=recover_orphaned_runs
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
