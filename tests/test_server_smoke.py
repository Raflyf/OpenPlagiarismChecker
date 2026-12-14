"""Server smoke tests: health surface, metrics token gate, CSRF enforcement.

Importing server starts its cleanup thread and creates runtime folders;
all of that is side-effect-safe under pytest.
"""
import io

import pytest


@pytest.fixture(scope="module")
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_health_is_minimal(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok"}


def test_metrics_token_gate(client, monkeypatch):
    monkeypatch.setenv("METRICS_TOKEN", "test-token-123")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"X-Metrics-Token": "salah"}).status_code == 401
    assert client.get("/metrics", headers={"X-Metrics-Token": "test-token-123"}).status_code == 200


def test_upload_requires_csrf(client):
    r = client.post(
        "/upload",
        data={"file": (io.BytesIO(b"%PDF-1.4 uji"), "uji.pdf")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 403


def test_status_unknown_job_404(client):
    assert client.get("/status/job-tidak-ada-123").status_code == 404
