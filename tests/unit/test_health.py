import pytest
from httpx import ASGITransport, AsyncClient

from researchflow.main import create_app


@pytest.mark.asyncio
async def test_health_returns_ok_without_database():
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
