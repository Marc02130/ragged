"""Provider keys must stay short secrets in user_llm_settings.

An ordinary account, created through open registration, can PUT /api/settings/llm.
A key of a few hundred characters is a normal secret and must still be stored
encrypted. A key that fits under the 64 KiB JSON body cap but is past the
key-length cap must be rejected with 422 before encrypt_secret runs, and the
settings row must be unchanged. A body over that cap is rejected earlier with
413; that also leaves the row unchanged and does not encrypt the value. Both
apply to a value whose stripped form is short but whose raw form is not.
Spending the document upload quota does not make a long key acceptable, and it
must not block a short one.
"""

from __future__ import annotations

import json
import uuid

import pytest

pytestmark = [pytest.mark.unit]

# Inclusive bound a fix must still accept. Real provider keys fit in this.
ACCEPTED_KEY_CHARS = 256
# Past the key-length cap, still under the 64 KiB JSON body cap.
REJECTED_KEY_CHARS = 1000
# Larger than the 64 KiB JSON body cap. The body is refused with 413
# before the key-length check. Still under the document-upload proxy cap.
LARGE_KEY_CHARS = 1_000_000
JSON_BODY_CAP = 65_536

PROVIDER_FIELDS = ("openai_api_key", "xai_api_key", "anthropic_api_key")
COLUMNS = {
    "openai_api_key": "openai_key_enc",
    "xai_api_key": "xai_key_enc",
    "anthropic_api_key": "anthropic_key_enc",
}


def _body_size(payload: dict) -> int:
    return len(json.dumps(payload).encode())


def _email() -> str:
    return f"keylen-{uuid.uuid4().hex[:12]}@example.com"


def _placeholder(length: int) -> str:
    return "k" * length


def _register(client) -> str:
    response = client.post(
        "/api/auth/register",
        json={"email": _email(), "password": "placeholder-password"},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _snapshot(user_id: str) -> dict[str, str | None] | None:
    from app import db
    from app.models import UserLlmSettings

    with db.SessionLocal() as session:
        row = session.get(UserLlmSettings, uuid.UUID(user_id))
        if row is None:
            return None
        return {
            "openai_key_enc": row.openai_key_enc,
            "xai_key_enc": row.xai_key_enc,
            "anthropic_key_enc": row.anthropic_key_enc,
        }


def _lengths(snapshot: dict[str, str | None] | None) -> dict[str, int | None] | None:
    if snapshot is None:
        return None
    return {key: None if value is None else len(value) for key, value in snapshot.items()}


def _watch_encrypt(monkeypatch) -> list[int]:
    from app import crypto
    from app.services import llm_keys

    lengths: list[int] = []
    real = crypto.encrypt_secret

    def wrapped(plain: str) -> str:
        lengths.append(len(plain))
        return real(plain)

    monkeypatch.setattr(crypto, "encrypt_secret", wrapped)
    monkeypatch.setattr(llm_keys, "encrypt_secret", wrapped)
    return lengths


def _assert_refused(
    response, before, after, lengths: list[int], *, expected_status: int
) -> None:
    problems: list[str] = []
    if response.status_code != expected_status:
        problems.append(f"status {response.status_code}, expected {expected_status}")
    if before != after:
        problems.append(f"row changed from {_lengths(before)} to {_lengths(after)}")
    oversized = [length for length in lengths if length > ACCEPTED_KEY_CHARS]
    if oversized:
        problems.append(f"encrypt_secret called with lengths {oversized}")
    assert not problems, "; ".join(problems)


def test_provider_key_of_a_few_hundred_characters_is_stored(client) -> None:
    user_id = _register(client)
    body = {field: _placeholder(ACCEPTED_KEY_CHARS) for field in PROVIDER_FIELDS}
    body["chat_provider"] = "openai"
    response = client.put("/api/settings/llm", json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    for name in ("openai", "xai", "anthropic"):
        assert payload[name]["configured"] is True
        assert _placeholder(ACCEPTED_KEY_CHARS) not in response.text

    stored = _snapshot(user_id)
    assert stored is not None
    for column in COLUMNS.values():
        ciphertext = stored[column]
        assert ciphertext is not None
        assert _placeholder(ACCEPTED_KEY_CHARS) not in ciphertext
        assert len(ciphertext) < 2000


@pytest.mark.parametrize("field", PROVIDER_FIELDS)
def test_provider_key_past_a_few_hundred_characters_is_not_stored(
    client, monkeypatch, field: str
) -> None:
    user_id = _register(client)
    lengths = _watch_encrypt(monkeypatch)
    before = _snapshot(user_id)
    payload = {field: _placeholder(REJECTED_KEY_CHARS)}
    assert _body_size(payload) <= JSON_BODY_CAP
    response = client.put("/api/settings/llm", json=payload)
    _assert_refused(response, before, _snapshot(user_id), lengths, expected_status=422)


@pytest.mark.parametrize("field", PROVIDER_FIELDS)
def test_megabyte_provider_key_under_the_proxy_body_cap_is_not_stored(
    client, monkeypatch, field: str
) -> None:
    user_id = _register(client)
    lengths = _watch_encrypt(monkeypatch)
    before = _snapshot(user_id)
    payload = {field: _placeholder(LARGE_KEY_CHARS)}
    assert _body_size(payload) > JSON_BODY_CAP
    response = client.put("/api/settings/llm", json=payload)
    _assert_refused(response, before, _snapshot(user_id), lengths, expected_status=413)


@pytest.mark.parametrize("field", PROVIDER_FIELDS)
def test_trailing_whitespace_past_the_key_cap_is_not_stored(
    client, monkeypatch, field: str
) -> None:
    """Length is the raw string. strip() only decides whether the value is empty.

    This body stays under the 64 KiB JSON cap, so the key-length check is what
    refuses it.
    """
    raw = _placeholder(ACCEPTED_KEY_CHARS) + (" " * (REJECTED_KEY_CHARS - ACCEPTED_KEY_CHARS))
    assert len(raw.strip()) == ACCEPTED_KEY_CHARS
    assert ACCEPTED_KEY_CHARS < len(raw) <= REJECTED_KEY_CHARS
    payload = {field: raw}
    assert _body_size(payload) <= JSON_BODY_CAP

    user_id = _register(client)
    lengths = _watch_encrypt(monkeypatch)
    before = _snapshot(user_id)
    response = client.put("/api/settings/llm", json=payload)
    _assert_refused(response, before, _snapshot(user_id), lengths, expected_status=422)


@pytest.mark.parametrize("field", PROVIDER_FIELDS)
def test_trailing_whitespace_cannot_carry_an_oversized_key_into_encryption(
    client, monkeypatch, field: str
) -> None:
    """A megabyte of trailing spaces is refused by the JSON body cap first."""
    raw = _placeholder(ACCEPTED_KEY_CHARS) + (" " * LARGE_KEY_CHARS)
    assert len(raw.strip()) == ACCEPTED_KEY_CHARS
    assert len(raw) > ACCEPTED_KEY_CHARS
    payload = {field: raw}
    assert _body_size(payload) > JSON_BODY_CAP

    user_id = _register(client)
    lengths = _watch_encrypt(monkeypatch)
    before = _snapshot(user_id)
    response = client.put("/api/settings/llm", json=payload)
    _assert_refused(response, before, _snapshot(user_id), lengths, expected_status=413)


def test_one_oversized_key_does_not_commit_the_other_fields(client, monkeypatch) -> None:
    user_id = _register(client)
    saved = client.put(
        "/api/settings/llm",
        json={
            "openai_api_key": _placeholder(ACCEPTED_KEY_CHARS),
            "chat_provider": "openai",
        },
    )
    assert saved.status_code == 200, saved.text
    before = _snapshot(user_id)
    lengths = _watch_encrypt(monkeypatch)
    payload = {
        "openai_api_key": _placeholder(32),
        "xai_api_key": _placeholder(LARGE_KEY_CHARS),
        "anthropic_api_key": _placeholder(32),
        "chat_provider": "openai",
    }
    assert _body_size(payload) > JSON_BODY_CAP
    response = client.put("/api/settings/llm", json=payload)
    _assert_refused(response, before, _snapshot(user_id), lengths, expected_status=413)


def test_document_quota_does_not_allow_or_block_provider_keys(client, monkeypatch) -> None:
    from app import db
    from app.config import settings
    from app.models import Document

    user_id = _register(client)
    created = client.post("/api/threads", json={"title": "quota"})
    assert created.status_code == 201, created.text
    thread_id = created.json()["id"]
    doc_id = None
    try:
        with db.SessionLocal() as session:
            document = Document(
                thread_id=uuid.UUID(thread_id),
                user_id=uuid.UUID(user_id),
                file_path=f"{user_id}/{thread_id}/quota.txt",
                file_name="quota.txt",
                file_size=settings.MAX_TOTAL_SIZE_PER_USER,
                file_type="text/plain",
                title="quota.txt",
                status="ready",
            )
            session.add(document)
            session.flush()
            assert document.id is not None
            doc_id = document.id
            session.commit()

        lengths = _watch_encrypt(monkeypatch)
        short = client.put(
            "/api/settings/llm",
            json={"openai_api_key": _placeholder(ACCEPTED_KEY_CHARS), "chat_provider": "openai"},
        )
        assert short.status_code == 200, short.text
        before = _snapshot(user_id)
        assert before is not None
        assert before["openai_key_enc"] is not None
        lengths.clear()

        payload = {"xai_api_key": _placeholder(LARGE_KEY_CHARS)}
        assert _body_size(payload) > JSON_BODY_CAP
        response = client.put("/api/settings/llm", json=payload)
        _assert_refused(response, before, _snapshot(user_id), lengths, expected_status=413)
    finally:
        # The seeded file is the entire per-user quota, which equals the host
        # ceiling. Drop it so later document tests do not share a full database.
        if doc_id is not None:
            with db.SessionLocal() as session:
                row = session.get(Document, doc_id)
                if row is not None:
                    session.delete(row)
                    session.commit()
