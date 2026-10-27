import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.db import get_session
from researchflow.models import DatasetVersion, Watch

router = APIRouter(tags=["datasets"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


def dataset_out(dataset: DatasetVersion, *, include_manifest: bool = False) -> dict:
    payload = {
        "id": str(dataset.id),
        "watch_id": str(dataset.watch_id),
        "version_number": dataset.version_number,
        "run_id": str(dataset.run_id),
        "kind": dataset.kind,
        "status": dataset.status,
        "counts": dataset.counts_json,
        "created_at": dataset.created_at.isoformat(),
        "reviewed_at": dataset.reviewed_at.isoformat() if dataset.reviewed_at else None,
    }
    if include_manifest:
        payload["manifest"] = dataset.manifest_json
    return payload


@router.get("/watches/{watch_id}/datasets")
async def list_datasets(
    watch_id: uuid.UUID,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return JSONResponse(status_code=404, content={"code": "WATCH_NOT_FOUND"})
    datasets = (
        await session.scalars(
            select(DatasetVersion)
            .where(DatasetVersion.watch_id == watch_id)
            .order_by(DatasetVersion.version_number.desc())
        )
    ).all()
    return [dataset_out(dataset) for dataset in datasets]


@router.get("/datasets/{dataset_id}")
async def get_dataset(
    dataset_id: uuid.UUID,
    session: SessionDep,
):
    dataset = await session.get(DatasetVersion, dataset_id)
    if dataset is None:
        return JSONResponse(status_code=404, content={"code": "DATASET_NOT_FOUND"})
    return dataset_out(dataset, include_manifest=True)
