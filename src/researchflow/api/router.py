from fastapi import APIRouter

from researchflow.api import plans, runs, watches

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(watches.router)
api_router.include_router(plans.router)
api_router.include_router(runs.router)
