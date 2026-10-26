import asyncio
import logging

from researchflow.config import get_settings
from researchflow.db import get_session_factory, init_db
from researchflow.jobs import run_worker

logger = logging.getLogger(__name__)


async def main() -> None:
    settings = get_settings()
    init_db(settings.database_url)
    logger.info("worker started without handlers")
    await run_worker(get_session_factory(), {})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
