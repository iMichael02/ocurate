from fastapi.testclient import TestClient

from app.app import create_app
from app.config import Settings


def test_health_endpoint_answers_ok():

    client = TestClient(create_app(Settings()))

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
