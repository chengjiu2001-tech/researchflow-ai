from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from researchflow.api.router import api_router
from researchflow.config import get_settings
from researchflow.db import dispose_db, init_db
from researchflow.runtime import Services, build_services


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    init_db(app.state.services.settings.database_url)
    try:
        yield
    finally:
        await dispose_db()


def create_app(services: Services | None = None) -> FastAPI:
    app = FastAPI(title=get_settings().app_name, lifespan=lifespan)
    app.state.services = services or build_services()
    app.include_router(api_router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
