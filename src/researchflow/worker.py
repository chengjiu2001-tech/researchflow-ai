import asyncio
import logging

from researchflow.config import get_settings
from researchflow.db import get_session_factory, init_db
from researchflow.jobs import run_worker
from researchflow.runtime import build_services
from researchflow.services.worker_handlers import build_handlers

logger = logging.getLogger(__name__)


async def main() -> None:
    settings = get_settings()
    init_db(settings.database_url)
    services = build_services(settings)
    handlers = build_handlers(services)
    logger.info("worker started")
    await run_worker(get_session_factory(), handlers)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
