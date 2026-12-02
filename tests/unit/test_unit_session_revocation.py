"""Copied session cookies must be rejected after sign-out.

Logout only tells the browser to drop ragged_session. These tests send that
same cookie again, the way a copy taken before sign-out would, and require
every signed-in route to answer 401 without writing.

They fail until a revoked token is rejected. Password change is not covered:
the API has no password-change route. A second live sign-in is not required
to replace the first; the attack is reuse of the session that was signed out.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

pytestmark = pytest.mark.unit

_PASSWORD = "placeholder-password"
_MARKER = "privatemarker"
_ORIGIN = {"Origin": "http://localhost:8080"}


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _open_session(client, via: str) -> tuple[str, dict]:
    email = _email()
    registered = client.post(
        "/api/auth/register",
        json={"email": email, "password": _PASSWORD},
    )
    assert registered.status_code == 201, registered.text
    user = registered.json()
    if via == "register":
        return email, user
    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 204, logged_out.text
    logged_in = client.post(
        "/api/auth/login",
        json={"email": email, "password": _PASSWORD},
    )
    assert logged_in.status_code == 200, logged_in.text
    return email, logged_in.json()


def _copy_cookie(client) -> str:
    from app.config import settings

    copied = client.cookies.get(settings.COOKIE_NAME)
    assert copied
    return copied


def _install_cookie(client, copied: str) -> None:
    from app.config import settings

    client.cookies.clear()
    client.cookies.set(settings.COOKIE_NAME, copied)


def _snapshot(user_id: str) -> dict:
    from app import db
    from app.config import settings
    from app.models import Conversation, Document, Thread, UserLlmSettings

    uid = uuid.UUID(user_id)
    with db.SessionLocal() as session:
        threads = session.scalars(select(Thread).where(Thread.user_id == uid)).all()
        documents = session.scalars(select(Document).where(Document.user_id == uid)).all()
        conversations = session.scalars(
            select(Conversation).where(Conversation.user_id == uid)
        ).all()
        llm = session.get(UserLlmSettings, uid)
        llm_row = None
        if llm is not None:
            llm_row = (
                llm.chat_provider,
                llm.openai_key_enc is not None,
                llm.xai_key_enc is not None,
                llm.anthropic_key_enc is not None,
            )
    root = Path(settings.UPLOAD_ROOT)
    files: tuple[str, ...] = ()
    if root.exists():
        files = tuple(sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()))
    return {
        "threads": tuple(sorted((str(row.id), row.title, row.status) for row in threads)),
        "documents": tuple(
            sorted((str(row.id), row.title, row.file_path, row.status) for row in documents)
        ),
        "conversations": tuple(
            sorted((str(row.id), row.role, row.content) for row in conversations)
        ),
        "llm": llm_row,
        "files": files,
    }


def _seed_private_records(user_id: str, thread_id: str) -> str:
    """Rows and a file the signed-in user can read. Returns the document id."""
    from app import db
    from app.config import settings
    from app.models import Conversation, Document, VectorChunk
    from app.services import files as files_service

    uid = uuid.UUID(user_id)
    tid = uuid.UUID(thread_id)
    relative = files_service.new_relative_path(uid, tid, "txt")
    files_service.write_bytes(relative, b"private document bytes")
    vector = [0.01] * settings.EMBEDDING_DIM
    with db.SessionLocal() as session:
        document = Document(
            thread_id=tid,
            user_id=uid,
            file_path=relative,
            file_name="private.txt",
            file_size=len(b"private document bytes"),
            file_type="text/plain",
            title=f"{_MARKER}-doc",
            status="ready",
            embedding_model=settings.EMBEDDING_MODEL,
            chunk_count=1,
            content=f"{_MARKER} document body",
        )
        session.add(document)
        session.flush()
        session.add(
            VectorChunk(
                document_id=document.id,
                thread_id=tid,
                user_id=uid,
                content=f"{_MARKER} chunk",
                embedding=vector,
                embedding_model=settings.EMBEDDING_MODEL,
                chunk_index=0,
            )
        )
        session.add(
            Conversation(
                thread_id=tid,
                user_id=uid,
                role="user",
                content=f"{_MARKER} chat",
                extra={},
            )
        )
        session.commit()
        return str(document.id)


def _prepare(client, monkeypatch, tmp_path: Path, via: str) -> tuple[str, str, dict]:
    from app.config import settings

    monkeypatch.setattr(settings, "UPLOAD_ROOT", str(tmp_path))
    email, user = _open_session(client, via)
    user_id = user["id"]

    active = client.post("/api/threads", json={"title": f"{_MARKER}-active"})
    archived = client.post("/api/threads", json={"title": f"{_MARKER}-archived"})
    doomed = client.post("/api/threads", json={"title": f"{_MARKER}-doomed"})
    assert active.status_code == 201, active.text
    assert archived.status_code == 201, archived.text
    assert doomed.status_code == 201, doomed.text
    active_id = active.json()["id"]
    archived_id = archived.json()["id"]
    doomed_id = doomed.json()["id"]
    assert client.post(f"/api/threads/{archived_id}/archive").status_code == 200

    document_id = _seed_private_records(user_id, active_id)
    saved = client.put(
        "/api/settings/llm",
        json={
            "openai_api_key": "placeholder-not-a-real-key",
            "chat_provider": "openai",
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["openai"]["configured"] is True

    me = client.get("/api/auth/me")
    threads = client.get("/api/threads?include_archived=true")
    documents = client.get(f"/api/threads/{active_id}/documents")
    messages = client.get(f"/api/threads/{active_id}/messages")
    assert me.status_code == 200
    assert me.json()["email"] == email
    assert threads.status_code == 200
    assert _MARKER in threads.text
    assert documents.status_code == 200
    assert f"{_MARKER}-doc" in documents.text
    assert messages.status_code == 200
    assert f"{_MARKER} chat" in messages.text

    return email, _copy_cookie(client), {
        "user_id": user_id,
        "active_id": active_id,
        "archived_id": archived_id,
        "doomed_id": doomed_id,
        "document_id": document_id,
    }


def _replay(
    client, monkeypatch, copied: str, ids: dict
) -> tuple[dict[str, int], list, dict, dict, list[str]]:
    from app.config import settings
    from app.services import chat as chat_service
    from app.services import embeddings as embeddings_service

    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 204, logged_out.text
    assert "max-age=0" in logged_out.headers.get("set-cookie", "").lower()

    client.cookies.clear()
    assert client.get("/api/auth/me").status_code == 401

    before = _snapshot(ids["user_id"])
    _install_cookie(client, copied)
    calls: list[dict] = []

    def _capture(prompt: str, user, llm) -> str:
        calls.append({"user_id": str(user.id), "provider": llm.chat_provider if llm else None})
        if "CURRENT QUESTION" in prompt:
            return '{"rewrite":"private notes","aliases":[],"hyde":["a lede","a note"]}'
        return "answer from the saved provider"

    monkeypatch.setattr(chat_service, "complete", _capture)
    monkeypatch.setattr(embeddings_service, "uses_stub_embeddings", lambda *_a, **_k: False)
    monkeypatch.setattr(
        embeddings_service,
        "embed_texts",
        lambda texts, **_k: [[0.01] * settings.EMBEDDING_DIM for _ in texts],
    )

    active_id = ids["active_id"]
    document_id = ids["document_id"]
    probes = {
        "me": client.get("/api/auth/me", headers=_ORIGIN),
        "threads": client.get("/api/threads", headers=_ORIGIN),
        "documents": client.get(f"/api/threads/{active_id}/documents", headers=_ORIGIN),
        "document": client.get(
            f"/api/threads/{active_id}/documents/{document_id}", headers=_ORIGIN
        ),
        "messages": client.get(f"/api/threads/{active_id}/messages", headers=_ORIGIN),
        "settings": client.get("/api/settings/llm", headers=_ORIGIN),
        "create_thread": client.post(
            "/api/threads",
            json={"title": "should-not-land"},
            headers=_ORIGIN,
        ),
        "archive": client.post(f"/api/threads/{active_id}/archive", headers=_ORIGIN),
        "restore": client.post(
            f"/api/threads/{ids['archived_id']}/restore", headers=_ORIGIN
        ),
        "delete_thread": client.delete(f"/api/threads/{ids['doomed_id']}", headers=_ORIGIN),
        "delete_document": client.delete(
            f"/api/threads/{active_id}/documents/{document_id}", headers=_ORIGIN
        ),
        "upload": client.post(
            f"/api/threads/{active_id}/documents",
            files={"files": ("note.txt", b"should not be stored", "text/plain")},
            headers=_ORIGIN,
        ),
        "create_message": client.post(
            f"/api/threads/{active_id}/messages",
            json={"content": "question after sign-out"},
            headers=_ORIGIN,
        ),
        "put_settings": client.put(
            "/api/settings/llm",
            json={
                "xai_api_key": "placeholder-not-a-real-key",
                "chat_provider": "xai",
            },
            headers=_ORIGIN,
        ),
    }
    after = _snapshot(ids["user_id"])
    statuses = {name: response.status_code for name, response in probes.items()}
    leaked = [name for name, response in probes.items() if _MARKER in response.text]
    return statuses, calls, before, after, leaked


def _assert_rejected(
    statuses: dict[str, int],
    calls: list,
    before: dict,
    after: dict,
    leaked: list[str],
) -> None:
    expected = {name: 401 for name in statuses}
    assert statuses == expected, {
        "statuses": statuses,
        "provider_calls": len(calls),
        "data_unchanged": after == before,
        "leaked": leaked,
    }
    assert calls == []
    assert leaked == []
    assert after == before


def _assert_account_still_usable(client, email: str, copied: str) -> None:
    """A revocation fix must leave a new sign-in and other accounts working."""
    from app.config import settings

    client.cookies.clear()
    again = client.post(
        "/api/auth/login",
        json={"email": email, "password": _PASSWORD},
    )
    assert again.status_code == 200, again.text
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == email
    threads = client.get("/api/threads?include_archived=true")
    assert threads.status_code == 200
    assert "should-not-land" not in threads.text
    assert f"{_MARKER}-doomed" in threads.text

    client.cookies.clear()
    _install_cookie(client, copied)
    assert client.get("/api/auth/me").status_code == 401

    client.cookies.clear()
    other_email = _email()
    other = client.post(
        "/api/auth/register",
        json={"email": other_email, "password": _PASSWORD},
    )
    assert other.status_code == 201, other.text
    assert client.get("/api/auth/me").json()["email"] == other_email
    _install_cookie(client, copied)
    assert client.get("/api/auth/me").status_code == 401
    assert settings.COOKIE_NAME == "ragged_session"


@pytest.mark.parametrize("via", ["register", "login"])
def test_should_reject_copied_session_after_sign_out(client, monkeypatch, tmp_path, via: str) -> None:
    email, copied, ids = _prepare(client, monkeypatch, tmp_path, via)
    statuses, calls, before, after, leaked = _replay(client, monkeypatch, copied, ids)
    _assert_rejected(statuses, calls, before, after, leaked)
    _assert_account_still_usable(client, email, copied)
