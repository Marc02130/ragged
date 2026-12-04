"""Dogfood: upload a PDF; local MiniLM marks it ready."""

import uuid

import httpx
import pytest

from tests.paths import ROOT
from tests import compose_support

pytestmark = [pytest.mark.dogfood]

SAMPLE_PDF = ROOT / "api" / "tests" / "fixtures" / "sample.pdf"


def test_operator_upload_uses_local_minilm(compose_stack: str) -> None:
    email = f"dogfood-embed-{uuid.uuid4().hex[:8]}@example.com"
    with httpx.Client(base_url=compose_stack, timeout=120.0) as client:
        client.post(
            "/api/auth/register",
            json={"email": email, "password": "correct-horse-battery"},
        )
        thread_id = client.post("/api/threads", json={"title": "MiniLM"}).json()["id"]
        uploaded = client.post(
            f"/api/threads/{thread_id}/documents",
            files=[("files", ("sample.pdf", SAMPLE_PDF.read_bytes(), "application/pdf"))],
        )
        doc = compose_support.settle_upload(client, thread_id, uploaded)[0]
        assert doc["status"] == "ready"
        assert "MiniLM" in doc["embedding_model"]
