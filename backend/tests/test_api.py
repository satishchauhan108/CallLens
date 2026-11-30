from fastapi.testclient import TestClient

from backend.app.main import app


def test_health_companies_and_websocket_handshake():
    with TestClient(app) as client:
        health = client.get("/api/health")
        companies = client.get("/api/companies")
        assert health.status_code == 200
        assert health.json()["database"] == "connected"
        assert health.json()["companies_configured"] == 8
        assert companies.status_code == 200
        assert len(companies.json()) == 8

        with client.websocket_connect("/ws/events") as websocket:
            event = websocket.receive_json()
            assert event["type"] == "connection.ready"
            assert event["data"]["message"] == "Connected to CallLens event stream"


def test_transcript_process_endpoint_rejects_missing_announcement():
    with TestClient(app) as client:
        response = client.post("/api/announcements/987654/process")
        assert response.status_code == 404


def test_api_returns_empty_lists_not_fixture_records():
    with TestClient(app) as client:
        assert client.get("/api/announcements").json() == []
        assert client.get("/api/transcripts").json() == []
