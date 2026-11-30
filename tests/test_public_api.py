from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from fastapi.testclient import TestClient

from src import api_server
from src import admin_api
from src.api_server import create_app
from src.jmap_client import _SUMMARY_PROPERTIES


MESSAGE = {
    "id": "m1",
    "blobId": "source-1",
    "threadId": "thread-1",
    "from": [{"name": "Sender", "email": "sender@example.net"}],
    "to": [{"name": "Inbox", "email": "box@example.com"}],
    "cc": [],
    "bcc": [],
    "subject": "Hello",
    "preview": "A short preview",
    "keywords": {},
    "hasAttachment": True,
    "size": 321,
    "receivedAt": "2026-07-22T12:00:00Z",
    "verifications": ["dkim"],
    "retention": True,
    "retentionDate": "2026-08-22T12:00:00Z",
    "bodyValues": {
        "plain": {"value": "Plain body"},
        "markup": {"value": "<p>HTML body</p>"},
    },
    "textBody": [{"partId": "plain"}],
    "htmlBody": [{"partId": "markup"}],
    "attachments": [{
        "blobId": "attachment-1",
        "name": "notes.txt",
        "type": "text/plain",
        "size": 7,
        "disposition": "attachment",
        "transferEncoding": "base64",
        "related": True,
    }],
    "header:Delivered-To:asAddresses": [],
}


@pytest.fixture
def config_path(tmp_path):
    cache = tmp_path / "domains.json"
    cache.write_text('["example.com"]')
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "jmap_url": "https://mail.example/jmap",
        "jmap_token": "private-jmap-token",
        "mx_hostname": "mail.example.com",
        "catchall_address": "admin@example.com",
        "listen_addr": "127.0.0.1",
        "listen_port": 10030,
        "cache_file": str(cache),
        "api_token_secret": "s" * 32,
        "admin_password": "admin-secret",
        "state_db": str(tmp_path / "state.db"),
        "mail_account_id": "mail-account",
    }))
    return path


@pytest.fixture
def fake_jmap():
    fake = MagicMock()
    fake.discover_mail_account_id.return_value = "mail-account"
    fake.list_messages.return_value = (1, [dict(MESSAGE)])
    fake.get_message.return_value = dict(MESSAGE)
    fake.set_seen.return_value = True
    fake.delete_message.return_value = True
    fake.download_blob.side_effect = lambda _account, _blob, _name, content_type: (
        (chunk for chunk in (b"pay", b"load")), content_type
    )
    return fake


@pytest.fixture
def client(config_path, fake_jmap):
    app = create_app(str(config_path))
    app.state.jmap = fake_jmap
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def bearer(client):
    token = client.post("/token", json={"address": "box@example.com"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _access_credential(client, kind="password", label="Test access", password="password-secret"):
    login = client.post("/admin/api/login", json={"password": "admin-secret"})
    response = client.post("/admin/api/access-credentials", json={
        "kind": kind, "label": label, **({"password": password} if kind == "password" else {}),
    }, headers={"X-CSRF-Token": login.json()["csrfToken"]})
    assert response.status_code == 201
    return response.json(), {"X-CSRF-Token": login.json()["csrfToken"]}


def test_domains_are_a_hydra_collection(client):
    response = client.get("/domains")
    assert response.status_code == 200
    body = response.json()
    assert body["@type"] == "hydra:Collection"
    assert body["hydra:member"][0]["domain"] == "example.com"
    assert body["hydra:view"]["@type"] == "hydra:PartialCollectionView"
    assert body["hydra:view"]["hydra:first"] == "/domains?page=1"
    assert body["hydra:search"]["hydra:template"] == "/domains{?page}"
    assert body["hydra:search"]["hydra:mapping"][0]["variable"] == "page"


def test_passwordless_token_and_me(client):
    token_response = client.post("/token", json={"address": "box@example.com"})
    assert token_response.status_code == 200
    token = token_response.json()["token"]
    me = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert me.json()["address"] == "box@example.com"


def test_accounts_validate_without_persisting(client):
    first = client.post("/accounts", json={"address": "box@example.com"})
    second = client.post("/accounts", json={"address": "BOX@example.com"})
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    with sqlite3.connect(client.app.state.state_store.path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "accounts" not in tables


def test_site_exposes_only_public_settings(client):
    body = client.get("/site").json()
    assert body["appName"] == "Temporary Inbox"
    assert body["fetchSeconds"] == 5
    assert "jmapToken" not in body
    assert "adminPassword" not in body


def test_messages_require_bearer_and_return_hydra(client, bearer):
    assert client.get("/messages").status_code == 401
    response = client.get("/messages", headers=bearer)
    assert response.json()["@id"] == "/messages"


def _messages_stream_endpoint(app):
    return next(route.endpoint for route in app.routes if route.path == "/messages/stream")


def test_messages_stream_requires_bearer_token(client, bearer):
    assert client.get("/messages/stream").status_code == 401
    assert client.get("/messages/stream", headers={"Authorization": "Bearer invalid"}).status_code == 401


def test_messages_stream_emits_update_on_new_message(client, fake_jmap, monkeypatch):
    fake_jmap.list_messages.side_effect = [(1, [{"id": "old"}]), (1, [{"id": "new"}])]

    async def no_sleep(_seconds):
        pass

    async def connected():
        return False

    monkeypatch.setattr(api_server.asyncio, "sleep", no_sleep)

    async def exercise():
        request = SimpleNamespace(app=client.app, is_disconnected=connected)
        response = await _messages_stream_endpoint(client.app)(request, {"address": "box@example.com", "token": client.app.state.mailbox_auth.public_token("box@example.com")})
        # Heartbeat comment frames may interleave before the change is detected
        # (heartbeat cadence is decoupled from the poll interval); skip past
        # them like a real client does, bounded so a real regression fails fast.
        frames = []
        for _ in range(10):
            frame = await anext(response.body_iterator)
            frames.append(frame)
            if frame == b"event: update\ndata: \n\n":
                break
        await response.body_iterator.aclose()
        return frames

    frames = asyncio.run(exercise())
    assert frames[-1] == b"event: update\ndata: \n\n"
    assert all(frame == b": keep-alive\n\n" for frame in frames[:-1])


def test_messages_stream_stays_silent_when_unchanged(client, fake_jmap, monkeypatch):
    fake_jmap.list_messages.return_value = (1, [{"id": "same"}])

    async def no_sleep(_seconds):
        pass

    async def connected():
        return False

    monkeypatch.setattr(api_server.asyncio, "sleep", no_sleep)

    async def exercise():
        request = SimpleNamespace(app=client.app, is_disconnected=connected)
        response = await _messages_stream_endpoint(client.app)(request, {"address": "box@example.com", "token": client.app.state.mailbox_auth.public_token("box@example.com")})
        event = await anext(response.body_iterator)
        await response.body_iterator.aclose()
        return event

    assert asyncio.run(exercise()) == b": keep-alive\n\n"


def test_messages_stream_stops_on_disconnect(client):
    async def disconnected():
        return True

    async def exercise():
        request = SimpleNamespace(app=client.app, is_disconnected=disconnected)
        response = await _messages_stream_endpoint(client.app)(request, {"address": "box@example.com", "token": client.app.state.mailbox_auth.public_token("box@example.com")})
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(response.body_iterator), timeout=0.1)

    asyncio.run(exercise())


def test_messages_accept_null_jmap_address_names(client, bearer, fake_jmap):
    message = dict(MESSAGE)
    message["from"] = [{"name": None, "email": "sender@example.net"}]
    message["to"] = [{"name": None, "email": "box@example.com"}]
    fake_jmap.list_messages.return_value = (1, [message])

    response = client.get("/messages", headers=bearer)

    assert response.status_code == 200
    item = response.json()["hydra:member"][0]
    assert item["from"]["name"] == ""
    assert item["to"][0]["name"] == ""


def test_message_pagination_uses_configured_limit(client, bearer, fake_jmap):
    client.app.state.state_store.update_settings({"message_limit": 7})
    fake_jmap.list_messages.return_value = (15, [dict(MESSAGE)])
    response = client.get("/messages?page=3", headers=bearer)
    assert response.status_code == 200
    fake_jmap.list_messages.assert_called_once_with("mail-account", "box@example.com", 7, 14)
    assert response.json()["hydra:view"] == {
        "@id": "/messages?page=3",
        "@type": "hydra:PartialCollectionView",
        "hydra:first": "/messages?page=1",
        "hydra:last": "/messages?page=3",
        "hydra:previous": "/messages?page=2",
    }
    assert response.json()["hydra:search"]["hydra:template"] == "/messages{?page}"


def test_public_mail_request_waits_for_atomic_config_client_publication(
    client, bearer, fake_jmap, monkeypatch
):
    request = SimpleNamespace(app=client.app)
    build_started = threading.Event()
    release_build = threading.Event()
    request_done = threading.Event()
    errors = []
    responses = []
    new_jmap = MagicMock()
    new_jmap.list_messages.return_value = (1, [dict(MESSAGE)])

    def build_client(_url, _token, _catchall):
        build_started.set()
        release_build.wait(2)
        return new_jmap

    monkeypatch.setattr(admin_api, "JmapClient", build_client)

    def publish():
        try:
            admin_api.update_settings(
                request, {"mailServer": {"jmapToken": "new-token"}}, {}
            )
        except Exception as exc:
            errors.append(exc)

    def load_messages():
        try:
            responses.append(client.get("/messages", headers=bearer))
        except Exception as exc:
            errors.append(exc)
        finally:
            request_done.set()

    publisher = threading.Thread(target=publish)
    reader = threading.Thread(target=load_messages)
    publisher.start()
    assert build_started.wait(1)
    reader.start()
    request_done.wait(0.5)
    release_build.set()
    publisher.join(2)
    reader.join(2)

    assert not errors
    assert not publisher.is_alive() and not reader.is_alive()
    assert responses[0].status_code == 200
    fake_jmap.list_messages.assert_not_called()
    new_jmap.list_messages.assert_called_once_with(
        "mail-account", "box@example.com", 15, 0
    )


def test_messages_filter_jmap_overreturn_before_serialization(client, bearer, fake_jmap):
    foreign = dict(MESSAGE, id="foreign-secret", to=[{"email": "other@example.com"}])
    fake_jmap.list_messages.return_value = (2, [dict(MESSAGE), foreign])
    body = client.get("/messages", headers=bearer).json()
    assert [message["id"] for message in body["hydra:member"]] == ["m1"]
    assert body["hydra:totalItems"] == 1
    assert "foreign-secret" not in json.dumps(body)


def test_jmap_summary_projection_contains_local_ownership_fields():
    assert {"to", "cc", "bcc", "header:Delivered-To:asAddresses"} <= set(_SUMMARY_PROPERTIES)


def test_message_detail_builds_bodies_and_attachment_links(client, bearer):
    body = client.get("/messages/m1", headers=bearer).json()
    assert body["text"] == "Plain body"
    assert body["html"] == ["<p>HTML body</p>"]
    assert body["attachments"][0]["downloadUrl"] == "/messages/m1/attachments/attachment-1"
    assert body["attachments"][0]["transferEncoding"] == "base64"
    assert body["attachments"][0]["related"] is True
    assert body["verifications"] == ["dkim"]
    assert body["retention"] is True
    assert body["retentionDate"] == "2026-08-22T12:00:00Z"
    assert body["downloadUrl"] == "/sources/m1"


def test_message_id_cannot_cross_recipient(client, bearer, fake_jmap):
    fake_jmap.get_message.return_value = {
        "id": "m1",
        "to": [{"email": "other@example.com"}],
        "header:Delivered-To:asAddresses": [],
    }
    assert client.get("/messages/m1", headers=bearer).status_code == 404


@pytest.mark.parametrize(("method", "path", "body"), [
    ("patch", "/messages/m1", {"seen": True}),
    ("delete", "/messages/m1", None),
    ("get", "/messages/m1/attachments/attachment-1", None),
    ("get", "/sources/m1", None),
])
def test_message_operations_cannot_cross_recipient(client, bearer, fake_jmap, method, path, body):
    fake_jmap.get_message.return_value = {
        "id": "m1",
        "blobId": "source-1",
        "to": [{"email": "other@example.com"}],
        "attachments": [{"blobId": "attachment-1", "name": "notes.txt"}],
        "header:Delivered-To:asAddresses": [],
    }
    response = getattr(client, method)(path, headers=bearer, json=body) if body else getattr(client, method)(path, headers=bearer)
    assert response.status_code == 404
    fake_jmap.set_seen.assert_not_called()
    fake_jmap.delete_message.assert_not_called()
    fake_jmap.download_blob.assert_not_called()


def test_seen_patch_loads_owner_before_mutating(client, bearer, fake_jmap):
    response = client.patch("/messages/m1", json={"seen": True}, headers=bearer)
    assert response.status_code == 200
    assert response.json() == {"seen": True}
    assert fake_jmap.method_calls.index(call.get_message("mail-account", "m1")) < fake_jmap.method_calls.index(
        call.set_seen("mail-account", "m1", True)
    )


def test_delete_loads_owner_before_mutating(client, bearer, fake_jmap):
    response = client.delete("/messages/m1", headers=bearer)
    assert response.status_code == 204
    assert fake_jmap.method_calls.index(call.get_message("mail-account", "m1")) < fake_jmap.method_calls.index(
        call.delete_message("mail-account", "m1")
    )


def test_attachment_and_source_stream_after_owner_check(client, bearer, fake_jmap):
    attachment = client.get("/messages/m1/attachments/attachment-1", headers=bearer)
    source = client.get("/sources/m1", headers=bearer)
    assert attachment.content == source.content == b"payload"
    assert attachment.headers["content-type"] == "text/plain; charset=utf-8"
    assert source.headers["content-type"] == "message/rfc822"
    assert "notes.txt" in attachment.headers["content-disposition"]
    assert "m1.eml" in source.headers["content-disposition"]
    assert fake_jmap.get_message.call_count == 2
    assert fake_jmap.download_blob.call_args_list == [
        call("mail-account", "attachment-1", "notes.txt", "text/plain"),
        call("mail-account", "source-1", "m1.eml", "message/rfc822"),
    ]


def test_blob_download_failure_is_sanitized_before_streaming(client, bearer, fake_jmap):
    fake_jmap.download_blob.side_effect = RuntimeError("private upstream detail")

    response = client.get("/sources/m1", headers=bearer)

    assert response.status_code == 502
    assert "private upstream detail" not in response.text


def test_blob_stream_background_cleanup_runs_after_response(client, bearer, fake_jmap):
    class ClosableStream:
        def __init__(self):
            self._chunks = iter([b"payload"])
            self.close = MagicMock()

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._chunks)

    stream = ClosableStream()
    fake_jmap.download_blob.side_effect = lambda *_args: (stream, "message/rfc822")

    response = client.get("/sources/m1", headers=bearer)

    assert response.status_code == 200
    stream.close.assert_called_once_with()


def test_unknown_attachment_is_not_downloaded(client, bearer, fake_jmap):
    assert client.get("/messages/m1/attachments/guessed", headers=bearer).status_code == 404
    fake_jmap.download_blob.assert_not_called()


def test_blocked_sender_domain_is_masked(client, bearer, fake_jmap):
    client.app.state.state_store.update_settings({"blocked_sender_domains": ["example.net"]})
    body = client.get("/messages", headers=bearer).json()
    assert body["hydra:member"][0]["from"] == {"name": "Blocked sender", "address": "blocked@invalid"}
    assert "sender@example.net" not in json.dumps(body)


def test_whitelist_rejection_and_errors_use_hydra(client, fake_jmap):
    rejected = client.post("/token", json={"address": "box@other.example"})
    fake_jmap.get_message.return_value = None
    missing = client.get("/messages/missing", headers={
        "Authorization": f"Bearer {client.post('/token', json={'address': 'box@example.com'}).json()['token']}"
    })
    assert rejected.status_code == 422
    assert rejected.json()["@type"] == "hydra:Error"
    assert missing.status_code == 404
    assert missing.json()["@type"] == "hydra:Error"


def test_blacklisted_domain_is_denied_only_on_the_public_api(client, bearer):
    client.app.state.state_store.update_settings({"blacklisted_domains": ["example.com"]})

    assert client.get("/domains").json()["hydra:member"] == []
    assert client.post("/accounts", json={"address": "box@example.com"}).status_code == 422
    assert client.post("/token", json={"address": "box@example.com"}).status_code == 422
    assert client.get("/me", headers=bearer).status_code == 401
    assert client.get("/messages", headers=bearer).status_code == 401


def test_unlock_accepts_password_and_token_credentials(client):
    password, _ = _access_credential(client)
    token, _ = _access_credential(client, kind="token", label="Test token")

    unlocked_password = client.post("/unlock", json={"credential": password["secret"]})
    unlocked_token = client.post("/unlock", json={"credential": token["secret"]})

    assert unlocked_password.status_code == unlocked_token.status_code == 200
    assert unlocked_password.json()["accessToken"]
    assert unlocked_token.json()["accessToken"]


@pytest.mark.parametrize(("body", "status"), [
    ({"credential": "wrong-secret"}, 401),
    ({}, 422),
])
def test_unlock_rejects_invalid_or_missing_credentials(client, body, status):
    assert client.post("/unlock", json=body).status_code == status


def test_unlock_is_rate_limited(client):
    credential, _ = _access_credential(client)
    for _ in range(10):
        assert client.post("/unlock", json={"credential": credential["secret"]}).status_code == 200
    assert client.post("/unlock", json={"credential": credential["secret"]}).status_code == 429


def test_elevated_access_bypasses_blacklist_only_for_access_token(client):
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    headers = {"Authorization": f"Bearer {access_token}"}
    normal_token = client.post("/token", json={"address": "box@example.com"}).json()["token"]
    client.app.state.state_store.update_settings({"blacklisted_domains": ["example.com"]})

    # The negative case is the security boundary: ordinary clients never see it.
    assert client.get("/domains").json()["hydra:member"] == []
    assert client.get("/domains", headers={"Authorization": f"Bearer {normal_token}"}).json()["hydra:member"] == []
    elevated_domains = client.get("/domains", headers=headers)
    assert [item["domain"] for item in elevated_domains.json()["hydra:member"]] == ["example.com"]
    domain_id = elevated_domains.json()["hydra:member"][0]["id"]
    assert client.get(f"/domains/{domain_id}", headers=headers).status_code == 200
    assert client.post("/token", json={"address": "box@example.com"}, headers=headers).status_code == 200
    assert client.post("/accounts", json={"address": "box@example.com"}, headers=headers).status_code == 201


def test_mailbox_token_for_blacklisted_domain_grants_inbox_access(client, fake_jmap):
    # Regression: a mailbox token issued while elevated must stay usable for /me
    # and /messages afterward, or unlocking a blacklisted domain would let a
    # visitor create an inbox they can never actually read.
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    headers = {"Authorization": f"Bearer {access_token}"}
    client.app.state.state_store.update_settings({"blacklisted_domains": ["example.com"]})

    mailbox_token = client.post("/token", json={"address": "box@example.com"}, headers=headers).json()["token"]
    mailbox_headers = {"Authorization": f"Bearer {mailbox_token}"}

    assert client.get("/me", headers=mailbox_headers).status_code == 200

    fake_jmap.list_messages.return_value = (1, [dict(MESSAGE)])
    messages = client.get("/messages", headers=mailbox_headers)
    assert messages.status_code == 200
    assert len(messages.json()["hydra:member"]) == 1

    fake_jmap.get_message.return_value = dict(MESSAGE)
    assert client.get("/messages/m1", headers=mailbox_headers).status_code == 200


def test_elevated_session_outlives_deleted_credential(client):
    credential, csrf = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    client.app.state.state_store.update_settings({"blacklisted_domains": ["example.com"]})

    assert client.delete(
        f"/admin/api/access-credentials/{credential['id']}", headers=csrf
    ).status_code == 204
    assert [item["domain"] for item in client.get(
        "/domains", headers={"Authorization": f"Bearer {access_token}"}
    ).json()["hydra:member"]] == ["example.com"]


def test_elevated_access_returns_all_blacklisted_domains_when_many_exist(client):
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    many_domains = [f"domain{i:02d}.example" for i in range(35)] + ["extra.example.vn"]
    client.app.state.state_store.update_settings({
        "auto_sync_domains": False,
        "blacklisted_domains": ["*.vn", "*.example"],
    })
    client.app.state.state_store.replace_frozen_domains(many_domains)

    # Anonymous client sees nothing because of blacklisted rules
    assert client.get("/domains").json()["hydra:member"] == []

    # Elevated client sees all domains including the blacklisted .vn domain
    elevated = client.get("/domains", headers={"Authorization": f"Bearer {access_token}"}).json()
    returned_domains = [item["domain"] for item in elevated["hydra:member"]]
    assert len(returned_domains) == 36
    assert "extra.example.vn" in returned_domains

def test_lock_invalidates_session_and_is_idempotent(client):
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    headers = {"Authorization": f"Bearer {access_token}"}
    client.app.state.state_store.update_settings({"blacklisted_domains": ["example.com"]})

    assert client.delete("/lock", headers=headers).status_code == 204
    assert client.get("/domains", headers=headers).json()["hydra:member"] == []
    assert client.delete("/lock").status_code == 204
    assert client.delete("/lock", headers={"Authorization": "Bearer garbage"}).status_code == 204


def test_wildcard_blacklist_blocks_public_access_except_manual_domains(client):
    client.app.state.domain_cache.replace(["thesunk.edu.vn", "mail.thesunk.edu.vn", "other.example"])
    token = client.post("/token", json={"address": "box@thesunk.edu.vn"}).json()["token"]
    client.app.state.state_store.update_settings({
        "blacklisted_domains": ["*.thesunk.edu.vn"],
        "manual_domains": ["mail.thesunk.edu.vn"],
    })

    assert [item["domain"] for item in client.get("/domains").json()["hydra:member"]] == ["mail.thesunk.edu.vn", "other.example"]
    assert client.post("/accounts", json={"address": "box@thesunk.edu.vn"}).status_code == 422
    assert client.post("/token", json={"address": "box@thesunk.edu.vn"}).status_code == 422
    assert client.get("/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.post("/token", json={"address": "box@mail.thesunk.edu.vn"}).status_code == 200


def test_request_validation_and_jmap_failure_use_hydra(client, bearer, fake_jmap):
    invalid = client.post("/token", json={})
    fake_jmap.list_messages.side_effect = RuntimeError("private upstream detail")
    failed = client.get("/messages", headers=bearer)
    assert invalid.status_code == 422
    assert invalid.json()["@type"] == "hydra:Error"
    assert failed.status_code == 502
    assert failed.json()["@type"] == "hydra:Error"
    assert "private upstream detail" not in failed.text


def test_token_rejects_oversized_declared_body_before_json_parsing(client):
    response = client.post(
        "/token",
        content=b'{}',
        headers={"content-type": "application/json", "content-length": "9000"},
    )

    assert response.status_code == 413, response.text
    assert response.json()["@type"] == "hydra:Error"


@pytest.mark.parametrize("headers", [
    {"content-type": "application/json", "transfer-encoding": "chunked"},
    {"content-type": "application/json", "content-length": "2"},
])
def test_token_rejects_oversized_stream_with_missing_or_deceptive_length(client, headers):
    payload = b'{"address":"box@example.com","padding":"' + b"x" * 9000 + b'"}'

    response = client.post("/token", content=iter([payload[:4000], payload[4000:]]), headers=headers)

    assert response.status_code == 413, response.text
    assert response.json()["@type"] == "hydra:Error"


def test_body_limit_reads_trailing_chunks_before_dispatching_mutating_app():
    mutations = []
    sent = []
    chunks = iter([
        {"type": "http.request", "body": b'{"site":{"appName":"Changed"}}', "more_body": True},
        {"type": "http.request", "body": b" " * api_server._ADMIN_SETTINGS_BODY_LIMIT, "more_body": False},
    ])

    async def receive():
        return next(chunks)

    async def send(message):
        sent.append(message)

    async def mutating_app(_scope, downstream_receive, downstream_send):
        first = await downstream_receive()
        json.loads(first["body"])
        mutations.append("changed")
        await downstream_send({"type": "http.response.start", "status": 204, "headers": []})
        await downstream_send({"type": "http.response.body", "body": b""})

    scope = {
        "type": "http", "method": "PUT", "path": "/admin/api/settings",
        "headers": [], "http_version": "1.1", "scheme": "https",
        "query_string": b"", "root_path": "", "server": ("testserver", 443),
        "client": ("127.0.0.1", 1234),
    }

    asyncio.run(api_server._BodyLimitMiddleware(mutating_app)(scope, receive, send))

    assert mutations == []
    assert sent[0]["status"] == 413


def test_body_limit_replays_empty_requests_and_disconnects_faithfully():
    async def exercise(upstream):
        messages = iter(upstream)
        observed = []

        async def receive():
            return next(messages)

        async def send(_message):
            pass

        async def app(_scope, downstream_receive, _send):
            observed.append(await downstream_receive())

        scope = {"type": "http", "method": "POST", "path": "/token", "headers": []}
        await api_server._BodyLimitMiddleware(app)(scope, receive, send)
        return observed

    empty = asyncio.run(exercise([
        {"type": "http.request", "body": b"", "more_body": False},
    ]))
    disconnected = asyncio.run(exercise([{"type": "http.disconnect"}]))

    assert empty == [{"type": "http.request", "body": b"", "more_body": False}]
    assert disconnected == [{"type": "http.disconnect"}]


def test_security_headers_and_token_rate_limit(client):
    response = client.get("/docs")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    assert "cdn.jsdelivr.net" in response.headers["content-security-policy"]
    for _ in range(10):
        assert client.post("/token", json={"address": "box@example.com"}).status_code == 200
    limited = client.post("/token", json={"address": "box@example.com"})
    assert limited.status_code == 429
    assert limited.json()["@type"] == "hydra:Error"
    assert client.post("/admin/login").status_code == 404


def test_elevated_token_rate_limit_is_independent_from_anonymous(client):
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    headers = {"Authorization": f"Bearer {access_token}"}

    for _ in range(10):
        assert client.post("/token", json={"address": "box@example.com"}).status_code == 200
    assert client.post("/token", json={"address": "box@example.com"}).status_code == 429
    assert client.post("/token", json={"address": "box@example.com"}, headers=headers).status_code == 200


def test_elevated_passwordless_token_bypasses_rate_limit_without_affecting_anonymous(client):
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    headers = {"Authorization": f"Bearer {access_token}"}

    for _ in range(25):
        assert client.post("/token", json={"address": "box@example.com"}, headers=headers).status_code == 200
    for _ in range(10):
        assert client.post("/token", json={"address": "box@example.com"}).status_code == 200
    assert client.post("/token", json={"address": "box@example.com"}).status_code == 429
    assert client.post("/token", json={"address": "box@example.com"}, headers=headers).status_code == 200


def test_elevated_password_bearing_token_is_still_rate_limited(client):
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    headers = {"Authorization": f"Bearer {access_token}"}

    for _ in range(10):
        response = client.post(
            "/token", json={"address": "box@example.com", "password": "wrong-password-123"}, headers=headers,
        )
        assert response.status_code != 429
    assert client.post(
        "/token", json={"address": "box@example.com", "password": "wrong-password-123"}, headers=headers,
    ).status_code == 429


def test_revoked_elevated_token_no_longer_bypasses_rate_limit(client):
    credential, _ = _access_credential(client)
    access_token = client.post("/unlock", json={"credential": credential["secret"]}).json()["accessToken"]
    headers = {"Authorization": f"Bearer {access_token}"}

    assert client.delete("/lock", headers=headers).status_code == 204
    for _ in range(10):
        assert client.post("/token", json={"address": "box@example.com"}, headers=headers).status_code == 200
    assert client.post("/token", json={"address": "box@example.com"}, headers=headers).status_code == 429


def test_invalid_elevated_token_shares_anonymous_rate_limit_bucket(client):
    for _ in range(10):
        assert client.post("/token", json={"address": "box@example.com"}).status_code == 200
    assert client.post(
        "/token", json={"address": "box@example.com"}, headers={"Authorization": "Bearer invalid"},
    ).status_code == 429


def test_spa_csp_allows_data_images_and_sandbox_frames_without_inline_parent_code(client):
    csp = client.get("/").headers["content-security-policy"]

    assert "img-src 'self' data:" in csp
    assert "frame-src 'self'" in csp
    assert "unsafe-inline" not in csp


def test_sandbox_document_has_isolated_inline_policy_and_bootstrap(client):
    response = client.get("/sandbox")
    csp = response.headers["content-security-policy"]

    assert response.status_code == 200
    assert response.headers["x-frame-options"] == "SAMEORIGIN"
    assert csp == api_server._SANDBOX_CSP
    assert "default-src 'none'" in csp
    assert "script-src 'unsafe-inline' 'unsafe-eval'" in csp
    assert "https://pagead2.googlesyndication.com" in csp
    assert "https://googleads.g.doubleclick.net" in csp
    assert "https://tpc.googlesyndication.com" in csp
    assert "style-src 'unsafe-inline'" in csp
    assert "connect-src " in csp
    assert "frame-src " in csp
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'self'" in csp
    assert "base-uri 'none'" in csp
    assert "form-action 'none'" in csp
    assert "script-src 'unsafe-inline' https:" not in csp
    assert "tmail:sandbox-content" in response.text
    assert "tmail:sandbox-ready" in response.text
    assert "tmail:sandbox-height" in response.text
    assert "once: true" not in response.text
    # The page's scheme is reduced to one of two literals before it reaches the document.
    assert 'value.colorScheme === "dark" ? "dark" : "light"' in response.text
    assert '<meta name="color-scheme" content="${scheme}">' in response.text


def test_message_sandbox_allows_email_styles_but_only_its_nonce_script(client):
    first = client.get("/message-sandbox")
    second = client.get("/message-sandbox")
    csp = first.headers["content-security-policy"]
    nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)

    assert first.status_code == 200
    assert first.headers["x-frame-options"] == "SAMEORIGIN"
    assert f'nonce="{nonce}"' in first.text
    assert first.text != second.text
    assert "style-src 'unsafe-inline'" in csp
    assert "img-src data: https: http:" in csp
    assert "form-action 'none'" in csp
    assert "object-src 'none'" in csp
    assert "script-src 'unsafe-inline'" not in csp
    assert "allow-same-origin" not in first.text
    assert "tmail:sandbox-ready" in first.text
    assert "once: true" not in first.text
    assert '<base target="_blank">' in first.text


def test_redoc_csp_allows_only_generated_redoc_assets(client):
    csp = client.get("/redoc").headers["content-security-policy"]
    assert "script-src 'self' https://cdn.jsdelivr.net" in csp
    assert "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com" in csp
    assert "font-src https://fonts.gstatic.com" in csp
    assert "img-src 'self' https://fastapi.tiangolo.com" in csp
    assert "*" not in csp


def test_admin_login_path_is_rate_limited(client):
    for _ in range(10):
        assert client.post("/admin/login").status_code == 404
    limited = client.post("/admin/login")
    assert limited.status_code == 429
    assert limited.json()["@type"] == "hydra:Error"


def test_accounts_path_is_rate_limited(client):
    for _ in range(10):
        assert client.post("/accounts", json={"address": "box@example.com"}).status_code == 201
    limited = client.post("/accounts", json={"address": "box@example.com"})
    assert limited.status_code == 429
    assert limited.json()["@type"] == "hydra:Error"


def test_cf_connecting_ip_gets_independent_rate_limit_budgets(client):
    for ip in ("198.51.100.1", "198.51.100.2"):
        for _ in range(10):
            assert client.post(
                "/token", json={"address": "box@example.com"}, headers={"CF-Connecting-IP": ip},
            ).status_code == 200
    assert client.post(
        "/token", json={"address": "box@example.com"}, headers={"CF-Connecting-IP": "198.51.100.1"},
    ).status_code == 429


def test_client_ip_without_cf_connecting_ip_falls_back_to_peer():
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="192.0.2.1"))
    assert api_server._client_ip(request) == "192.0.2.1"


def test_fixed_window_prunes_expired_keys_and_separates_paths(monkeypatch):
    monkeypatch.setattr(api_server.time, "monotonic", MagicMock(side_effect=[0, 0, 61]))
    limiter = api_server._FixedWindowLimiter(limit=1, seconds=60)
    assert limiter.allow(("/token", "192.0.2.1"))
    assert limiter.allow(("/admin/login", "192.0.2.1"))
    assert limiter.allow(("/token", "192.0.2.2"))
    assert set(limiter._windows) == {("/token", "192.0.2.2")}


def test_openapi_documents_passwordless_bearer_contract(client):
    schema = client.get("/openapi.json").json()
    assert "/token" in schema["paths"]
    assert "/messages/{message_id}" in schema["paths"]
    assert schema["paths"]["/messages"]["get"]["security"] == [{"HTTPBearer": []}]
    assert "413" in schema["paths"]["/token"]["post"]["responses"]
    assert "429" in schema["paths"]["/token"]["post"]["responses"]
    assert "429" in schema["paths"]["/accounts"]["post"]["responses"]
    attachment = schema["paths"]["/messages/{message_id}/attachments/{blob_id}"]["get"]
    assert attachment["responses"]["200"]["content"]["application/octet-stream"]["schema"] == {
        "type": "string", "format": "binary",
    }
    source = schema["paths"]["/sources/{message_id}"]["get"]
    assert source["responses"]["200"]["content"]["message/rfc822"]["schema"] == {
        "type": "string", "format": "binary",
    }
    address_schema = schema["components"]["schemas"]["AddressRequest"]
    assert set(address_schema["properties"]) == {"address"}
    assert "box@example.com" in json.dumps(address_schema)


def test_domains_refresh_from_stalwart_when_auto_sync_is_on(client, fake_jmap, config_path):
    fake_jmap.list_domains.return_value = ["example.com", "new.example"]

    response = client.get("/domains")

    assert response.status_code == 200
    assert [item["domain"] for item in response.json()["hydra:member"]] == [
        "example.com", "new.example",
    ]
    assert json.loads((config_path.parent / "domains.json").read_text()) == [
        "example.com", "new.example",
    ]


def test_token_refreshes_once_for_a_new_valid_domain(client, fake_jmap):
    fake_jmap.list_domains.return_value = ["example.com", "new.example"]

    response = client.post("/token", json={"address": "box@new.example"})

    assert response.status_code == 200
    fake_jmap.list_domains.assert_called_once_with()


def test_auto_refresh_failure_keeps_last_valid_domains(client, fake_jmap):
    fake_jmap.list_domains.side_effect = TimeoutError

    response = client.get("/domains")

    assert response.status_code == 200
    assert [item["domain"] for item in response.json()["hydra:member"]] == ["example.com"]


def test_frozen_domains_never_query_stalwart(client, fake_jmap):
    client.app.state.state_store.replace_frozen_domains(["frozen.example"])
    client.app.state.state_store.update_settings({"auto_sync_domains": False})

    response = client.get("/domains")

    assert response.status_code == 200
    assert response.json()["hydra:member"][0]["domain"] == "frozen.example"
    fake_jmap.list_domains.assert_not_called()


def test_missing_token_domain_does_not_query_stalwart_when_auto_sync_is_off(client, fake_jmap):
    client.app.state.state_store.replace_frozen_domains(["example.com"])
    client.app.state.state_store.update_settings({"auto_sync_domains": False})

    response = client.post("/token", json={"address": "box@new.example"})

    assert response.status_code == 422
    fake_jmap.list_domains.assert_not_called()


@pytest.mark.parametrize(
    "sender_email,expected_address",
    [
        ("user@", "user@"),
        ("no-at-symbol", "no-at-symbol"),
        ("user@a..b", "user@a..b"),
        ("user@.example.com", "user@.example.com"),
        ("user@bücher.example.", "blocked@invalid"),
    ],
)
def test_messages_and_detail_handle_malformed_and_idn_sender_domains(
    client, bearer, fake_jmap, sender_email, expected_address
):
    client.app.state.state_store.update_settings(
        {"blocked_sender_domains": ["xn--bcher-kva.example.", "a..b.invalid"]}
    )
    msg = dict(MESSAGE)
    msg["from"] = [{"name": "Sender", "email": sender_email}]
    fake_jmap.list_messages.return_value = (1, [msg])
    fake_jmap.get_message.return_value = msg

    list_resp = client.get("/messages", headers=bearer)
    assert list_resp.status_code == 200
    assert list_resp.json()["hydra:member"][0]["from"]["address"] == expected_address

    detail_resp = client.get("/messages/m1", headers=bearer)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["from"]["address"] == expected_address


def test_messages_external_recipient_does_not_trigger_domain_auto_sync(client, bearer, fake_jmap):
    msg = dict(MESSAGE)
    msg["to"] = [
        {"name": "External", "email": "friend@gmail.com"},
        {"name": "Box", "email": "box@example.com"},
    ]
    fake_jmap.list_messages.return_value = (1, [msg])
    fake_jmap.list_domains.reset_mock()

    response = client.get("/messages", headers=bearer)

    assert response.status_code == 200
    assert response.json()["hydra:totalItems"] == 1
    fake_jmap.list_domains.assert_not_called()


def test_domains_endpoints_set_cache_control_no_store(client):
    collection = client.get("/domains")
    assert collection.status_code == 200
    assert collection.headers.get("cache-control") == "no-store"

    domain_id = collection.json()["hydra:member"][0]["id"]
    detail = client.get(f"/domains/{domain_id}")
    assert detail.status_code == 200
    assert detail.headers.get("cache-control") == "no-store"


def test_delete_message_archives_to_deleted_mail_db_before_jmap_destroy(client, bearer, fake_jmap):
    client.app.state.state_store.update_settings({"blocked_sender_domains": ["example.net"]})

    response = client.delete("/messages/m1", headers=bearer)

    assert response.status_code == 204
    fake_jmap.delete_message.assert_called_once_with("mail-account", "m1")
    archived = client.app.state.deleted_mail_store.get_message("m1")
    assert archived is not None
    assert archived["mailboxAddress"] == "box@example.com"
    # Admin archive must preserve real unmasked sender even when sender domain is blocked publicly
    assert archived["from"] == {"name": "Sender", "address": "sender@example.net"}
    assert archived["subject"] == "Hello"
    assert archived["text"] == "Plain body"
    assert archived["html"] == ["<p>HTML body</p>"]
    assert archived["hasSource"] is True
    assert client.app.state.deleted_mail_store.get_source("m1") == b"payload"


def test_delete_message_fails_closed_when_backup_archive_fails(client, bearer, fake_jmap, monkeypatch):
    def fail_archive(**_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(client.app.state.deleted_mail_store, "archive", fail_archive)

    response = client.delete("/messages/m1", headers=bearer)

    assert response.status_code == 503
    assert response.json()["@type"] == "hydra:Error"
    fake_jmap.delete_message.assert_not_called()


def test_delete_message_skips_source_blob_when_message_exceeds_size_cap(client, bearer, fake_jmap):
    oversized = dict(MESSAGE, size=11 * 1024 * 1024)
    fake_jmap.get_message.return_value = oversized

    response = client.delete("/messages/m1", headers=bearer)

    assert response.status_code == 204
    fake_jmap.download_blob.assert_not_called()
    archived = client.app.state.deleted_mail_store.get_message("m1")
    assert archived is not None
    assert archived["hasSource"] is False
    assert client.app.state.deleted_mail_store.get_source("m1") is None


def test_domains_reads_settings_once_when_auto_sync_debounced(client, monkeypatch):
    client.app.state.state_store.update_settings({
        "auto_sync_domains": True,
        "blacklisted_domains": ["*.blocked.example"],
        "manual_domains": ["keep.blocked.example"],
    })
    client.app.state.domain_cache.replace([
        "alpha.example",
        "drop.blocked.example",
        "keep.blocked.example",
    ])
    client.app.state._last_auto_sync_time = time.monotonic()

    real_get_settings = client.app.state.state_store.get_settings
    calls = 0

    def counting_get_settings():
        nonlocal calls
        calls += 1
        return real_get_settings()

    monkeypatch.setattr(client.app.state.state_store, "get_settings", counting_get_settings)

    response = client.get("/domains")

    assert response.status_code == 200
    assert calls == 1
    assert [m["domain"] for m in response.json()["hydra:member"]] == [
        "alpha.example",
        "keep.blocked.example",
    ]


def test_domains_pagination_slices_across_pages(client):
    client.app.state.state_store.update_settings({"auto_sync_domains": False})
    all_domains = [f"d{i:03d}.example" for i in range(105)]
    client.app.state.state_store.replace_frozen_domains(all_domains)

    page1 = client.get("/domains?page=1")
    page2 = client.get("/domains?page=2")
    page3 = client.get("/domains?page=3")

    assert page1.status_code == 200
    body1 = page1.json()
    assert body1["hydra:totalItems"] == 105
    assert len(body1["hydra:member"]) == 100
    assert body1["hydra:member"][0]["domain"] == "d000.example"
    assert body1["hydra:member"][-1]["domain"] == "d099.example"
    assert body1["hydra:view"]["hydra:next"] == "/domains?page=2"

    assert page2.status_code == 200
    body2 = page2.json()
    assert body2["hydra:totalItems"] == 105
    assert [m["domain"] for m in body2["hydra:member"]] == [
        f"d{i:03d}.example" for i in range(100, 105)
    ]

    assert page3.status_code == 200
    assert page3.json()["hydra:member"] == []


def test_domains_warm_cache_refreshes_in_background_without_blocking(client, fake_jmap):
    client.app.state.state_store.update_settings({"auto_sync_domains": True})
    client.app.state.domain_cache.replace(["cached.example"])
    client.app.state._last_auto_sync_time = time.monotonic() - 120.0

    entered = threading.Event()
    release = threading.Event()

    def slow_list_domains():
        entered.set()
        release.wait(2)
        return ["cached.example", "fresh.example"]

    fake_jmap.list_domains.side_effect = slow_list_domains

    response = client.get("/domains")

    assert response.status_code == 200
    assert [m["domain"] for m in response.json()["hydra:member"]] == ["cached.example"]
    assert entered.wait(1), "Background domain refresh should start asynchronously"

    release.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and "fresh.example" not in client.app.state.domain_cache.domains():
        time.sleep(0.02)
    assert "fresh.example" in client.app.state.domain_cache.domains()


def test_messages_reads_settings_once_per_request(client, bearer, fake_jmap, monkeypatch):
    fake_jmap.list_messages.return_value = (1, [MESSAGE])
    real_get_settings = client.app.state.state_store.get_settings
    calls = 0

    def counting_get_settings():
        nonlocal calls
        calls += 1
        return real_get_settings()

    monkeypatch.setattr(client.app.state.state_store, "get_settings", counting_get_settings)

    response = client.get("/messages", headers=bearer)

    assert response.status_code == 200
    assert calls == 1


def test_background_domain_refresh_recovers_if_thread_start_fails(client, monkeypatch):
    from src import admin_api

    client.app.state.state_store.update_settings({"auto_sync_domains": True})
    client.app.state.domain_cache.replace(["cached.example"])
    client.app.state._last_auto_sync_time = time.monotonic() - 120.0

    def fail_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)

    request = SimpleNamespace(app=client.app)
    assert admin_api.schedule_background_domain_refresh(request) is False
    assert client.app.state._auto_sync_in_flight is False





