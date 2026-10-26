from fastapi import APIRouter

from researchflow.api import watches

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(watches.router)
