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


def test_report_document_viewer_marks_phrases(client):
    import server

    with client.session_transaction() as s:
        s["session_id"] = "viewer-sess"
    phrase = "frasa unik dokumen pengujian"
    server.results_db["viewerjob"] = {
        "status": "completed",
        "session_id": "viewer-sess",
        "data": {
            "filename": "uji",
            "total_similarity": 10,
            "ngram_similarity": 8.0,
            "semantic_similarity": 2.0,
            "fooled_similarity": None,
            "doc_text": f"Pembuka dokumen. {phrase} penutup dokumen.",
            "sources": [{"url": "https://contoh.ac.id/artikel", "percentage": 1.2, "matched_words": 5}],
            "plagiarized_sentences": [
                {"text": phrase, "source_id": 1, "matched_source": "https://contoh.ac.id/artikel", "detection_method": "ngram"}
            ],
            "section_scores": [],
            "matched_snippets": [],
            "manipulation_warnings": [],
            "self_excluded_sources": [],
            "hidden_spans": [],
        },
    }
    r = client.get("/report/viewerjob")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert '<mark class="docmark" data-badge="1">' in html
    assert 'href="#src-1"' in html
    assert 'id="src-1"' in html
