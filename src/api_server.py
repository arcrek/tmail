from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote
import xml.sax.saxutils

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from src.api_auth import (
    AddressToken,
    AddressValidationError,
    MailboxAuth,
    MailboxConflict,
    PasswordBusy,
    PasswordServiceError,
    _domain,
    _domain_matches_rule,
    _domain_rule,
    _matches_normalized_rule,
    _safe_domain,
    _token_address,
    active_domains,
    mailbox_operation,
    normalize_address,
)
from src.admin_api import (
    _rebuild_jmap_if_stale,
    refresh_domains,
    router as admin_router,
    schedule_background_domain_refresh,
)
from src.api_models import (
    AccountResource,
    AddressRequest,
    AttachmentResource,
    DomainResource,
    EmailAddress,
    HydraDomains,
    HydraError,
    HydraMessages,
    HydraSearch,
    HydraView,
    MessageResource,
    MessageSummary,
    PasswordRequest,
    RemovePasswordRequest,
    SeenPatch,
    SiteResource,
    TokenRequest,
    TokenResponse,
)
from src.api_state import StateStore
from src.config import Config, ConfigStore, validate_web_config
from src.deleted_mail import DeletedMailStore, MAX_EML_BACKUP_BYTES
from src.domain_cache import DomainCache
from src.jmap_client import JmapClient
import zlib


_BEARER = HTTPBearer(auto_error=False)
_STREAM_SLOTS = threading.BoundedSemaphore(8)
_STREAM_AUTH_SLOTS = threading.BoundedSemaphore(8)
_STREAM_AUTH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="stream-auth")
_STREAM_TICK = 5.0
_STREAM_AUTH_TIMEOUT = 5.0
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SPA_RESERVED = {
    "accounts", "admin", "api", "assets", "docs", "domains", "favicon.ico", "me",
    "messages", "openapi.json", "redoc", "settings", "site", "sources", "token",
    "robots.txt", "sitemap.xml", "llms.txt", "llms-full.txt", "index.md", "index.html.md",
}
_POST_ONLY_ROUTES = {"accounts", "token"}
_ERROR_RESPONSES = {
    401: {"model": HydraError},
    404: {"model": HydraError},
    409: {"model": HydraError},
    422: {"model": HydraError},
    429: {"model": HydraError},
    502: {"model": HydraError},
    503: {"model": HydraError},
}
_TOKEN_RESPONSES = {**_ERROR_RESPONSES, 413: {"model": HydraError}}
_ATTACHMENT_RESPONSES = {
    **_ERROR_RESPONSES,
    200: {"description": "Attachment bytes", "content": {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
    }},
}
_SOURCE_RESPONSES = {
    **_ERROR_RESPONSES,
    200: {"description": "RFC 822 message source", "content": {
        "message/rfc822": {"schema": {"type": "string", "format": "binary"}},
    }},
}
_PUBLIC_BODY_LIMIT = 8 * 1024
_ADMIN_SETTINGS_BODY_LIMIT = 4 * 1024 * 1024
_SANDBOX_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline' 'unsafe-eval' "
    "https://pagead2.googlesyndication.com https://partner.googleadservices.com "
    "https://tpc.googlesyndication.com https://googleads.g.doubleclick.net "
    "https://adservice.google.com https://ep1.adtrafficquality.google "
    "https://ep2.adtrafficquality.google; "
    "style-src 'unsafe-inline'; "
    "img-src data: https: http:; "
    "font-src data: https: http:; "
    "connect-src https://pagead2.googlesyndication.com https://googleads.g.doubleclick.net "
    "https://tpc.googlesyndication.com https://ep1.adtrafficquality.google "
    "https://ep2.adtrafficquality.google https://csi.gstatic.com "
    "https://fundingchoicesmessages.google.com; "
    "frame-src https://googleads.g.doubleclick.net https://tpc.googlesyndication.com "
    "https://www.google.com https://ep2.adtrafficquality.google "
    "https://fundingchoicesmessages.google.com; "
    "object-src 'none'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
)
_SANDBOX_DOCUMENT = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="color-scheme" content="light dark"><title>Sandboxed content</title></head><body>
<script>
"use strict";
function onMessage(event) {
  const value = event.data;
  if (event.source !== parent || !value || value.type !== "tmail:sandbox-content") return;
  if (typeof value.html !== "string" || typeof value.css !== "string") return;
  if (value.mode !== "content") return;
  removeEventListener("message", onMessage);
  // Match the embedding page's scheme so the browser keeps the frame transparent instead of
  // painting an opaque light canvas behind it in dark mode. Only two literal values pass.
  const scheme = value.colorScheme === "dark" ? "dark" : "light";
  const heightScript = '<script>(function(){var last=-1,pending=false;function measure(){var b=document.body;if(!b)return 0;var r=b.getBoundingClientRect();return Math.min(4096,Math.ceil(Math.max(b.scrollHeight,r.height)));}function post(){pending=false;var h=measure();if(h!==last){last=h;try{parent.postMessage({type:"tmail:sandbox-height",height:h},"*");}catch(e){}}}function schedule(){if(!pending){pending=true;requestAnimationFrame(post);}}addEventListener("load",schedule);if(typeof ResizeObserver==="function"&&document.body){new ResizeObserver(schedule).observe(document.body);}if(typeof MutationObserver==="function"&&document.body){new MutationObserver(schedule).observe(document.body,{childList:true,subtree:true,attributes:true});}schedule();setTimeout(schedule,150);setTimeout(schedule,800);})();<\\/script>';
  document.open();
  document.write(`<!doctype html><html><head><meta name="color-scheme" content="${scheme}"><base target="_blank"><style>:root{color-scheme:${scheme}}html,body{margin:0;padding:0;background:transparent}</style><style>${value.css}</style></head><body>`);
  document.write(value.html);
  document.write(heightScript);
  document.write("</body></html>");
  document.close();
}
addEventListener("message", onMessage);
try { parent.postMessage({ type: "tmail:sandbox-ready" }, "*"); } catch (e) {}
</script>
</body></html>
"""


def _message_sandbox(nonce: str) -> str:
    return f'''<!doctype html>
<html><head><meta charset="utf-8"><title>Message content</title></head><body>
<script nonce="{nonce}">
"use strict";
function onMessage(event) {{
  const value = event.data;
  if (event.source !== parent || !value || value.type !== "tmail:sandbox-content") return;
  if (value.mode !== "message" || typeof value.html !== "string") return;
  removeEventListener("message", onMessage);
  const content = new DOMParser().parseFromString(value.html, "text/html");
  for (const meta of content.querySelectorAll("meta[http-equiv]")) {{
    if (meta.httpEquiv.toLowerCase() === "refresh") meta.remove();
  }}
  var bodyAttrs = "";
  if (content.body) {{
    for (var i = 0; i < content.body.attributes.length; i++) {{
      var attr = content.body.attributes[i];
      if (!attr.name.toLowerCase().startsWith("on")) {{
        bodyAttrs += ' ' + attr.name + '="' + attr.value.replace(/"/g, '&quot;') + '"';
      }}
    }}
  }}
  document.open();
  document.write('<!doctype html><html><head><meta charset="utf-8">');
  document.write('<meta name="viewport" content="width=device-width,initial-scale=1">');
  document.write('<base target="_blank">');
  document.write('<style>html,body{{margin:0;padding:0;max-width:100%;overflow-wrap:anywhere}}body{{padding:16px}}img{{max-width:100%;height:auto}}table{{max-width:100%}}</style>');
  if (content.head) {{
    document.write(content.head.innerHTML);
  }}
  document.write('</head><body' + bodyAttrs + '>');
  document.write(content.body ? content.body.innerHTML : value.html);
  document.write('</body></html>');
  document.close();
  for (const link of document.links) {{
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  }}
}}
addEventListener("message", onMessage);
try {{ parent.postMessage({{ type: "tmail:sandbox-ready" }}, "*"); }} catch (e) {{}}
</script></body></html>'''


class _BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        limit = (
            _ADMIN_SETTINGS_BODY_LIMIT
            if path == "/admin/api/settings" and scope["method"] == "PUT"
            else _PUBLIC_BODY_LIMIT
        )
        content_lengths = [
            value for key, value in scope.get("headers", []) if key.lower() == b"content-length"
        ]
        try:
            declared = int(content_lengths[0]) if len(content_lengths) == 1 else None
            invalid_length = len(content_lengths) > 1 or (declared is not None and declared < 0)
        except (ValueError, UnicodeDecodeError):
            invalid_length = True
            declared = None
        if invalid_length or (declared is not None and declared > limit):
            await self._reject(scope, receive, send)
            return

        body = bytearray()
        saw_request = False
        complete = False
        terminal = None
        while True:
            message = await receive()
            if message["type"] != "http.request":
                terminal = message
                break
            saw_request = True
            chunk = message.get("body", b"")
            remaining = limit + 1 - len(body)
            body.extend(chunk[:remaining])
            if len(body) > limit or len(chunk) > remaining:
                await self._reject(scope, receive, send)
                return
            if not message.get("more_body", False):
                complete = True
                break

        replayed = False

        async def buffered_receive():
            nonlocal replayed, terminal
            if not replayed:
                replayed = True
                if saw_request:
                    return {
                        "type": "http.request",
                        "body": bytes(body),
                        "more_body": not complete,
                    }
            if terminal is not None:
                message = terminal
                terminal = None
                return message
            return await receive()

        await self.app(scope, buffered_receive, send)

    @staticmethod
    async def _reject(scope, receive, send):
        if scope.get("path", "").startswith("/admin/api/"):
            response = JSONResponse({"detail": "Request body too large"}, status_code=413)
        else:
            response = _error(413, "Request too large", "Request body too large")
        _set_security_headers(Request(scope), response)
        await response(scope, receive, send)


class _JsonLdResponse(JSONResponse):
    media_type = "application/ld+json"


class _FixedWindowLimiter:
    def __init__(self, limit: int, seconds: float):
        self._limit = limit
        self._seconds = seconds
        self._windows: dict[tuple[str, str], tuple[float, int]] = {}
        self._lock = threading.Lock()

    def allow(self, key: tuple[str, str]) -> bool:
        now = time.monotonic()
        with self._lock:
            # ponytail: process-local O(n) pruning; use a shared limiter if distributed traffic makes this hot.
            self._windows = {
                item: window for item, window in self._windows.items()
                if now - window[0] < self._seconds
            }
            started, count = self._windows.get(key, (now, 0))
            if count >= self._limit:
                return False
            self._windows[key] = (started, count + 1)
            return True


def _client_ip(request: Request) -> str:
    """Client IP for rate-limit bucketing.

    Trusts Cloudflare's CF-Connecting-IP header unconditionally (no allowlist/config
    gate) — see plan.md "Design decisions" for the accepted trade-off. This app is
    published through Cloudflare's DNS proxy (orange-clouded record), not Cloudflare
    Tunnel, so the origin still has a public listening port; safe only when the origin
    firewall accepts inbound traffic solely from Cloudflare's published IP ranges (see
    README "Running behind Cloudflare"). Without that firewall, a client can reach the
    origin directly, spoof an arbitrary CF-Connecting-IP value per request, and bypass
    rate limiting entirely on every limited path.
    """
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip and cf_ip.strip():
        return cf_ip.strip()
    return request.client.host if request.client else "unknown"


def _stable_id(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()[:24]


def current_domains(
    request: Request,
    config: Config | None = None,
    elevated: bool = False,
    *,
    settings: dict[str, object] | None = None,
) -> list[str]:
    if settings is None:
        settings = request.app.state.state_store.get_settings()
    domains = active_domains(
        request.app.state.domain_cache,
        request.app.state.state_store,
        settings=settings,
    )
    if elevated:
        return domains
    manual = {_domain(value) for value in settings["manual_domains"]}
    blacklisted_rules = [_domain_rule(rule) for rule in settings["blacklisted_domains"]]
    if not blacklisted_rules:
        return domains
    return [
        domain for domain in domains
        if domain in manual or not any(_matches_normalized_rule(domain, rule) for rule in blacklisted_rules)
    ]


def _address(
    request: Request,
    value: str,
    config: Config | None = None,
    elevated: bool = False,
    *,
    settings: dict[str, object] | None = None,
) -> str:
    if settings is None:
        settings = request.app.state.state_store.get_settings()
    domains = current_domains(request, config, elevated=elevated, settings=settings)
    try:
        raw_domain = value.rsplit("@", 1)[1] if value.count("@") == 1 else ""
        raw_domain = _domain(raw_domain)
        missing = raw_domain not in domains and not any(
            _domain_matches_rule(raw_domain, rule) for rule in settings["blacklisted_domains"]
        )
    except AddressValidationError:
        missing = False
    if missing and settings["auto_sync_domains"]:
        try:
            refresh_domains(request, require_auto=True, settings=settings, return_domains=False)
        except Exception:
            pass
        domains = current_domains(request, config, elevated=elevated, settings=settings)
    return normalize_address(value, domains, settings)


def _resolve_mailbox_access(request: Request, token: str) -> dict:
    try:
        access = request.app.state.mailbox_auth.resolve(token)
        settings = request.app.state.state_store.get_settings()
        access["address"] = _address(request, access["address"], elevated=access["elevated"], settings=settings)
        access["token"] = token
        access["_settings"] = settings
        return access
    except (AddressValidationError, ValueError):
        raise HTTPException(401, {"code": "invalid_token", "description": "Invalid bearer token"}) from None


def mailbox_access(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_BEARER)) -> dict:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(401, {"code": "invalid_token", "description": "Bearer token required"})
    return _resolve_mailbox_access(request, credentials.credentials)


def bearer_address(access: dict = Depends(mailbox_access)) -> str:
    return access["address"]


def bearer_elevated(access: dict = Depends(mailbox_access)) -> bool:
    return access["elevated"]


def mailbox_metadata(request: Request, address: str, access: dict | None = None) -> dict:
    if access is not None and "protected" in access and "protected_until" in access:
        return {
            "protected": bool(access["protected"]),
            "protectedUntil": access["protected_until"],
            "accessKind": access["kind"],
            "sessionExpiresAt": access["expires_at"],
        }
    security = request.app.state.state_store.mailbox_security(address)
    return {
        "protected": security["password_hash"] is not None,
        "protectedUntil": security["protected_until"],
        "accessKind": access["kind"] if access else None,
        "sessionExpiresAt": access["expires_at"] if access else None,
    }


def mailbox_token_response(request: Request, address: str, token: str) -> TokenResponse:
    try:
        access = request.app.state.mailbox_auth.resolve(token)
    except ValueError:
        raise MailboxConflict("Mailbox protection changed") from None
    return TokenResponse(
        id=_stable_id("account", address),
        token=token,
        **mailbox_metadata(request, address, access),
    )


def _elevated_token_hash(request: Request, token: str | None) -> str | None:
    """Hash of `token` if it's a currently-valid elevated-access bearer token, else None."""
    if not token:
        return None
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    if request.app.state.state_store.get_access_session(token_hash, datetime.now(timezone.utc)):
        return token_hash
    return None


def elevated_access(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_BEARER),
) -> bool:
    if credentials is None:
        return False
    return _elevated_token_hash(request, credentials.credentials) is not None


def mail_runtime(request: Request) -> tuple[Config, JmapClient]:
    lock = getattr(request.app.state, "jmap_lock", request.app.state.admin_lock)
    with lock:
        return _rebuild_jmap_if_stale(request)


def mail_account_id(config: Config, jmap: JmapClient) -> str:
    return config.mail_account_id or jmap.discover_mail_account_id()


def _email_value(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        candidate = value.get("email") or value.get("address")
        return candidate if isinstance(candidate, str) else None
    return None


def _message_belongs_to_address(
    request: Request, address: str, message: object, config: Config | None = None, elevated: bool = False
) -> bool:
    if not isinstance(message, dict):
        return False
    try:
        expected = _token_address(address)
    except (AddressValidationError, ValueError):
        return False
    recipients = []
    for field in ("to", "cc", "bcc", "header:Delivered-To:asAddresses"):
        recipients.extend(message.get(field) or [])
    for recipient in recipients:
        value = _email_value(recipient)
        if value is None:
            continue
        try:
            if _token_address(value) == expected:
                return True
        except (AddressValidationError, ValueError):
            pass
    return False


def message_for_address(
    request: Request, address: str, message_id: str, config: Config, jmap: JmapClient, elevated: bool = False
) -> tuple[str, dict]:
    account_id = mail_account_id(config, jmap)
    message = jmap.get_message(account_id, message_id)
    if _message_belongs_to_address(request, address, message, config, elevated=elevated):
        return account_id, message
    raise HTTPException(404, "Message not found")


def _resource_time(message: dict) -> object:
    return message.get("receivedAt") or _EPOCH


def _emails(values: object) -> list[EmailAddress]:
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        address = _email_value(value)
        if address:
            name = value.get("name") if isinstance(value, dict) else ""
            result.append(EmailAddress(name=name if isinstance(name, str) else "", address=address))
    return result


def _sender(message: dict, blocked_domains: set[str]) -> EmailAddress:
    senders = _emails(message.get("from"))
    sender = senders[0] if senders else EmailAddress(name="", address="unknown@invalid")
    domain = _safe_domain(sender.address.rpartition("@")[2]) if "@" in sender.address else ""
    if domain and domain in blocked_domains:
        return EmailAddress(name="Blocked sender", address="blocked@invalid")
    return sender


def _summary(message: dict, account_id: str, blocked_domains: set[str]) -> MessageSummary:
    message_id = str(message.get("id", ""))
    created = _resource_time(message)
    keywords = message.get("keywords") or {}
    return MessageSummary(
        iri=f"/messages/{message_id}",
        type="Message",
        id=message_id,
        account_id=account_id,
        msgid=str(message.get("messageId") or message_id),
        from_=_sender(message, blocked_domains),
        to=_emails(message.get("to")),
        subject=str(message.get("subject") or ""),
        intro=str(message.get("preview") or ""),
        seen=bool(keywords.get("$seen")),
        has_attachments=bool(message.get("hasAttachment") or message.get("attachments")),
        size=int(message.get("size") or 0),
        download_url=f"/sources/{message_id}",
        created_at=created,
        updated_at=created,
    )


def _body_parts(message: dict, field: str) -> list[str]:
    values = message.get("bodyValues") or {}
    result = []
    for part in message.get(field) or []:
        if not isinstance(part, dict):
            continue
        body = values.get(part.get("partId"), {})
        if isinstance(body, dict) and isinstance(body.get("value"), str):
            result.append(body["value"])
    return result


def _message(message: dict, account_id: str, blocked_domains: set[str]) -> MessageResource:
    summary = _summary(message, account_id, blocked_domains)
    created = _resource_time(message)
    attachments = []
    for attachment in message.get("attachments") or []:
        if not isinstance(attachment, dict) or not attachment.get("blobId"):
            continue
        blob_id = str(attachment["blobId"])
        attachments.append(AttachmentResource(
            iri=f"/messages/{summary.id}/attachments/{blob_id}",
            type="Attachment",
            id=blob_id,
            filename=str(attachment.get("name") or "attachment"),
            content_type=str(attachment.get("type") or "application/octet-stream"),
            disposition=str(attachment.get("disposition") or "attachment"),
            transfer_encoding=str(
                attachment.get("transferEncoding")
                or attachment.get("header:Content-Transfer-Encoding:asText")
                or "binary"
            ),
            related=bool(attachment.get("related") or attachment.get("cid")),
            size=int(attachment.get("size") or 0),
            download_url=f"/messages/{summary.id}/attachments/{blob_id}",
            created_at=created,
            updated_at=created,
        ))
    return MessageResource(
        **summary.model_dump(),
        cc=_emails(message.get("cc")),
        bcc=_emails(message.get("bcc")),
        flagged=bool((message.get("keywords") or {}).get("$flagged")),
        verifications=[str(value) for value in message.get("verifications") or []],
        retention=bool(message.get("retention")),
        retention_date=message.get("retentionDate"),
        text="\n".join(_body_parts(message, "textBody")),
        html=_body_parts(message, "htmlBody"),
        attachments=attachments,
    )


def _compress_message_source(
    jmap: JmapClient, account_id: str, message_id: str, message: dict
) -> bytes | None:
    blob_id = message.get("blobId")
    size = int(message.get("size") or 0)
    if not blob_id or size > MAX_EML_BACKUP_BYTES:
        return None
    stream, _content_type = jmap.download_blob(
        account_id, str(blob_id), f"{message_id}.eml", "message/rfc822"
    )
    compressor = zlib.compressobj(level=6)
    compressed_chunks: list[bytes] = []
    total_bytes = 0
    try:
        for chunk in stream:
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > MAX_EML_BACKUP_BYTES:
                return None
            part = compressor.compress(chunk)
            if part:
                compressed_chunks.append(part)
        tail = compressor.flush()
        if tail:
            compressed_chunks.append(tail)
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()
    return b"".join(compressed_chunks)


def _archive_deleted_message(
    request: Request,
    account_id: str,
    address: str,
    message_id: str,
    message: dict,
    jmap: JmapClient,
) -> None:
    senders = _emails(message.get("from"))
    sender = senders[0] if senders else EmailAddress(name="", address="unknown@invalid")
    attachments: list[dict[str, object]] = []
    for attachment in message.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        attachments.append({
            "id": str(attachment.get("blobId") or attachment.get("id") or "attachment"),
            "filename": str(attachment.get("name") or "attachment"),
            "contentType": str(attachment.get("type") or "application/octet-stream"),
            "disposition": str(attachment.get("disposition") or "attachment"),
            "size": int(attachment.get("size") or 0),
        })
    raw_eml_zlib = _compress_message_source(jmap, account_id, message_id, message)
    request.app.state.deleted_mail_store.archive(
        message_id=message_id,
        account_id=account_id,
        msgid=str(message.get("messageId") or message_id),
        mailbox_address=address,
        from_name=sender.name,
        from_address=sender.address,
        to_list=[{"name": item.name, "address": item.address} for item in _emails(message.get("to"))],
        cc_list=[{"name": item.name, "address": item.address} for item in _emails(message.get("cc"))],
        bcc_list=[{"name": item.name, "address": item.address} for item in _emails(message.get("bcc"))],
        subject=str(message.get("subject") or ""),
        intro=str(message.get("preview") or ""),
        has_attachments=bool(message.get("hasAttachment") or attachments),
        size=int(message.get("size") or 0),
        text_body="\n".join(_body_parts(message, "textBody")),
        html_body=_body_parts(message, "htmlBody"),
        attachments=attachments,
        raw_eml_zlib=raw_eml_zlib,
        received_at=message.get("receivedAt") or _EPOCH,
    )


def _account(address: str, **metadata) -> AccountResource:
    account_id = _stable_id("account", address)
    return AccountResource(
        iri=f"/accounts/{account_id}",
        type="Account",
        id=account_id,
        address=address,
        **metadata,
        created_at=_EPOCH,
        updated_at=_EPOCH,
    )


def _error(status_code: int, title: str, description: str, code: str | None = None) -> JSONResponse:
    body = HydraError(title=title, description=description, code=code).model_dump(by_alias=True, mode="json")
    return JSONResponse(status_code=status_code, content=body, headers={"Cache-Control": "no-store"})


def _download_headers(filename: str) -> dict[str, str]:
    safe_name = Path(filename.replace("\r", "").replace("\n", "")).name or "download"
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_name, safe='')}"}


def _media_type(value: object) -> str:
    if not isinstance(value, str):
        return "application/octet-stream"
    candidate = value.split(";", 1)[0].strip().lower()
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", candidate):
        return "application/octet-stream"
    return candidate


def _collection_metadata(path: str, page: int, total: int, page_size: int) -> tuple[HydraView, HydraSearch]:
    last_page = max(1, (total + page_size - 1) // page_size)
    return HydraView(
        iri=f"{path}?page={page}",
        first=f"{path}?page=1",
        last=f"{path}?page={last_page}",
        previous=f"{path}?page={page - 1}" if page > 1 else None,
        next=f"{path}?page={page + 1}" if page < last_page else None,
    ), HydraSearch(template=f"{path}{{?page}}")


def register_public_routes(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _exc: RequestValidationError):
        return _error(422, "Validation error", "The request is invalid")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException):
        descriptions = {401: "Authentication required", 404: "Resource not found", 429: "Too many requests"}
        description = exc.detail if isinstance(exc.detail, str) else descriptions.get(exc.status_code, "Request failed")
        code = None
        if isinstance(exc.detail, dict):
            code = exc.detail.get("code")
            description = exc.detail.get("description", "Request failed")
        return _error(exc.status_code, descriptions.get(exc.status_code, "Request error"), description, code)

    @app.exception_handler(Exception)
    async def upstream_error(_request: Request, _exc: Exception):
        return _error(502, "Mail service error", "The mail service is unavailable")

    @app.exception_handler(MailboxConflict)
    async def mailbox_conflict(_request: Request, _exc: MailboxConflict):
        return _error(409, "Conflict", "Mailbox protection changed", "mailbox_conflict")

    @app.exception_handler(PasswordBusy)
    async def password_busy(_request: Request, _exc: PasswordBusy):
        return _error(429, "Too many requests", "Password service busy", "password_busy")

    @app.exception_handler(PasswordServiceError)
    @app.exception_handler(sqlite3.Error)
    async def password_error(_request: Request, _exc: Exception):
        return _error(503, "Service unavailable", "Mailbox service unavailable")

    @app.get(
        "/domains", response_model=HydraDomains, response_model_exclude_none=True,
        response_class=_JsonLdResponse,
    )
    def domains(
        request: Request, page: int = Query(1, ge=1), elevated: bool = Depends(elevated_access)
    ):
        settings = request.app.state.state_store.get_settings()
        if settings["auto_sync_domains"]:
            if not schedule_background_domain_refresh(request, settings=settings):
                last_sync_before = getattr(request.app.state, "_last_auto_sync_time", None)
                try:
                    refresh_domains(request, require_auto=True, settings=settings, return_domains=False)
                except Exception:
                    pass
                if getattr(request.app.state, "_last_auto_sync_time", None) != last_sync_before:
                    settings = None
        all_domains = current_domains(request, elevated=elevated, settings=settings)
        total = len(all_domains)
        view, search = _collection_metadata("/domains", page, total, 100)
        start = (page - 1) * 100
        members = []
        for domain in all_domains[start:start + 100]:
            domain_id = _stable_id("domain", domain)
            members.append(DomainResource(
                iri=f"/domains/{domain_id}",
                type="Domain",
                id=domain_id,
                domain=domain,
                created_at=_EPOCH,
                updated_at=_EPOCH,
            ))
        return HydraDomains(total_items=total, member=members, view=view, search=search)

    @app.get("/domains/{domain_id}", response_model=DomainResource, responses=_ERROR_RESPONSES)
    def domain(request: Request, domain_id: str, elevated: bool = Depends(elevated_access)):
        for name in current_domains(request, elevated=elevated):
            if _stable_id("domain", name) == domain_id:
                return DomainResource(
                    iri=f"/domains/{domain_id}", type="Domain", id=domain_id, domain=name,
                    created_at=_EPOCH, updated_at=_EPOCH,
                )
        raise HTTPException(404, "Domain not found")

    @app.get("/site", response_model=SiteResource)
    def site(request: Request):
        settings = request.app.state.state_store.get_settings()
        return SiteResource(**{key: settings[key] for key in (
            "app_name", "logo_data_url", "favicon_data_url", "primary_color", "accent_color",
            "language", "cookie_enabled", "cookie_text", "fetch_seconds", "message_limit",
            "header_html", "footer_html", "content_css", "ad_slots",
        )})

    @app.post("/accounts", status_code=201, response_model=AccountResource, responses=_TOKEN_RESPONSES)
    def accounts(body: AddressRequest, request: Request, elevated: bool = Depends(elevated_access)):
        try:
            address = _address(request, body.address, elevated=elevated)
            return _account(address, **mailbox_metadata(request, address))
        except AddressValidationError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post(
        "/token",
        response_model=TokenResponse,
        responses=_TOKEN_RESPONSES,
        summary="Issue a mailbox token",
        description="Public mailboxes use signed tokens; protected mailboxes require their password.",
    )
    async def token(body: TokenRequest, request: Request, elevated: bool = Depends(elevated_access)):
        try:
            address = await run_in_threadpool(_address, request, body.address, elevated=elevated)
        except AddressValidationError as exc:
            raise HTTPException(422, str(exc)) from None
        try:
            if body.password is None:
                value = await run_in_threadpool(request.app.state.mailbox_auth.login, address, elevated=elevated)
            else:
                value = await mailbox_operation(request.app.state.mailbox_auth.login, address, body.password, elevated=elevated)
        except MailboxConflict:
            raise
        except ValueError:
            code = "password_required" if body.password is None else "invalid_credentials"
            raise HTTPException(401, {"code": code, "description": "Mailbox password required" if body.password is None else "Invalid mailbox credentials"}) from None
        return await run_in_threadpool(mailbox_token_response, request, address, value)

    @app.post("/unlock")
    def unlock(request: Request, body: dict[str, object]):
        credential = body.get("credential")
        if not isinstance(credential, str) or not credential:
            raise HTTPException(422, "credential must be a non-empty string")
        credential_hash = hashlib.sha256(credential.encode()).hexdigest()
        if request.app.state.state_store.find_access_credential_by_hash(credential_hash) is None:
            raise HTTPException(401, "Invalid credential")
        token = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(days=30)
        request.app.state.state_store.create_access_session(
            hashlib.sha256(token.encode()).hexdigest(), expires
        )
        return {"accessToken": token, "expiresAt": expires.isoformat()}

    @app.delete("/lock", status_code=204)
    def lock(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_BEARER),
    ):
        if credentials is not None:
            request.app.state.state_store.delete_access_session(
                hashlib.sha256(credentials.credentials.encode()).hexdigest()
            )
        return Response(status_code=204)

    @app.get("/me", response_model=AccountResource, responses=_ERROR_RESPONSES)
    def me(request: Request, access: dict = Depends(mailbox_access)):
        return _account(access["address"], **mailbox_metadata(request, access["address"], access))

    @app.put("/me/password", response_model=TokenResponse, responses=_TOKEN_RESPONSES)
    async def set_password(body: PasswordRequest, request: Request, access: dict = Depends(mailbox_access)):
        if access["kind"] == "admin":
            raise HTTPException(401, "Use the admin password endpoint")
        security = await run_in_threadpool(request.app.state.state_store.mailbox_security, access["address"])
        if security["password_hash"] is not None and body.current_password is None:
            raise HTTPException(401, {"code": "password_required", "description": "Current password required"})
        try:
            value = await mailbox_operation(request.app.state.mailbox_auth.set_password,
                access["address"], body.password, body.current_password, elevated=access["elevated"])
        except MailboxConflict:
            raise
        except ValueError:
            raise HTTPException(401, "Invalid mailbox credentials") from None
        return await run_in_threadpool(mailbox_token_response, request, access["address"], value)

    @app.delete("/me/password", response_model=TokenResponse, responses=_TOKEN_RESPONSES)
    async def remove_password(body: RemovePasswordRequest, request: Request, access: dict = Depends(mailbox_access)):
        if access["kind"] != "visitor" or body.current_password is None:
            raise HTTPException(401, {"code": "password_required", "description": "Current password required"})
        try:
            value = await mailbox_operation(request.app.state.mailbox_auth.remove_password,
                access["address"], body.current_password, elevated=access["elevated"])
        except MailboxConflict:
            raise
        except ValueError:
            raise HTTPException(401, "Invalid mailbox credentials") from None
        return await run_in_threadpool(mailbox_token_response, request, access["address"], value)

    @app.post("/me/logout", status_code=204)
    def mailbox_logout(request: Request, access: dict = Depends(mailbox_access)):
        if access["kind"] == "public":
            raise HTTPException(401, "Secured session required")
        request.app.state.mailbox_auth.logout(access["token"])
        return Response(status_code=204)

    @app.get(
        "/messages", response_model=HydraMessages, response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
    )
    def messages(
        request: Request, page: int = Query(1, ge=1), access: dict = Depends(mailbox_access),
    ):
        address = access["address"]
        elevated = access["elevated"]
        config, jmap = mail_runtime(request)
        settings = access.get("_settings") or request.app.state.state_store.get_settings()
        limit = int(settings["message_limit"])
        account_id = mail_account_id(config, jmap)
        total, values = jmap.list_messages(account_id, address, limit, (page - 1) * limit)
        blocked = {_safe_domain(value) for value in settings["blocked_sender_domains"]}
        owned = [
            value for value in values
            if _message_belongs_to_address(request, address, value, config, elevated=elevated)
        ]
        safe_total = max(0, total - (len(values) - len(owned)))
        view, search = _collection_metadata("/messages", page, safe_total, limit)
        return HydraMessages(
            total_items=safe_total,
            member=[_summary(value, account_id, blocked) for value in owned],
            view=view,
            search=search,
        )

    @app.get("/messages/stream", responses=_ERROR_RESPONSES)
    async def messages_stream(request: Request, access: dict = Depends(mailbox_access)):
        config, jmap = await run_in_threadpool(mail_runtime, request)
        settings = access.get("_settings") or await run_in_threadpool(request.app.state.state_store.get_settings)
        interval = int(settings["fetch_seconds"])

        def poll():
            try:
                account_id = mail_account_id(config, jmap)
                return jmap.list_messages(account_id, access["address"], 1, 0)
            finally:
                # Disconnecting cannot cancel a thread: capacity belongs to the real worker.
                _STREAM_SLOTS.release()

        async def authorized() -> bool:
            slots = _STREAM_AUTH_SLOTS
            if not slots.acquire(blocking=False):
                return False

            def check():
                try:
                    return _resolve_mailbox_access(request, access["token"])
                finally:
                    # Timeout/disconnect leaves capacity with the actual worker.
                    slots.release()

            try:
                future = _STREAM_AUTH_POOL.submit(check)
            except Exception:
                slots.release()
                return False
            pending = asyncio.wrap_future(future)
            pending.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            try:
                current = await asyncio.wait_for(asyncio.shield(pending), _STREAM_AUTH_TIMEOUT)
                return current["address"] == access["address"]
            except Exception:
                return False

        async def events():
            pending = None
            last_id = None
            first_tick = True
            tick = min(_STREAM_TICK, max(1, interval))
            since_check = float(interval)
            since_heartbeat = 0.0
            while True:
                if await request.is_disconnected():
                    return
                if not await authorized():
                    return
                if pending is None and since_check >= interval:
                    if _STREAM_SLOTS.acquire(blocking=False):
                        pending = asyncio.create_task(asyncio.to_thread(poll))
                        pending.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                        since_check = 0.0
                if pending is not None:
                    done, _ = await asyncio.wait({pending}, timeout=tick)
                    if not done:
                        since_check += tick
                        since_heartbeat += tick
                        continue
                    try:
                        _total, values = pending.result()
                    except Exception:
                        values = None
                    pending = None
                    if not await authorized():
                        return
                    if values is not None:
                        newest = values[0]["id"] if values else None
                        if first_tick:
                            first_tick = False
                            last_id = newest
                        elif newest != last_id:
                            last_id = newest
                            yield b"event: update\ndata: \n\n"
                            since_heartbeat = 0.0
                if since_heartbeat >= 15:
                    yield b": keep-alive\n\n"
                    since_heartbeat = 0.0
                await asyncio.sleep(tick)
                since_check += tick
                since_heartbeat += tick

        return StreamingResponse(events(), media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })

    @app.get("/messages/{message_id}", response_model=MessageResource, responses=_ERROR_RESPONSES)
    def message(
        message_id: str, request: Request, access: dict = Depends(mailbox_access),
    ):
        address = access["address"]
        elevated = access["elevated"]
        config, jmap = mail_runtime(request)
        account_id, value = message_for_address(request, address, message_id, config, jmap, elevated=elevated)
        settings = access.get("_settings") or request.app.state.state_store.get_settings()
        blocked = {_safe_domain(item) for item in settings["blocked_sender_domains"]}
        return _message(value, account_id, blocked)

    @app.patch("/messages/{message_id}", response_model=SeenPatch, responses=_ERROR_RESPONSES)
    def patch_message(
        body: SeenPatch, message_id: str, request: Request, address: str = Depends(bearer_address),
        elevated: bool = Depends(bearer_elevated),
    ):
        config, jmap = mail_runtime(request)
        account_id, _value = message_for_address(request, address, message_id, config, jmap, elevated=elevated)
        if not jmap.set_seen(account_id, message_id, body.seen):
            raise HTTPException(502, "Could not update message")
        return body

    @app.delete("/messages/{message_id}", status_code=204, response_class=Response, responses=_ERROR_RESPONSES)
    def delete_message(
        message_id: str, request: Request, address: str = Depends(bearer_address),
        elevated: bool = Depends(bearer_elevated),
    ):
        config, jmap = mail_runtime(request)
        account_id, value = message_for_address(request, address, message_id, config, jmap, elevated=elevated)
        _archive_deleted_message(request, account_id, address, message_id, value, jmap)
        if not jmap.delete_message(account_id, message_id):
            raise HTTPException(502, "Could not delete message")
        return Response(status_code=204)

    @app.get(
        "/messages/{message_id}/attachments/{blob_id}", response_class=StreamingResponse,
        responses=_ATTACHMENT_RESPONSES,
    )
    def attachment(
        message_id: str, blob_id: str, request: Request, access: dict = Depends(mailbox_access),
    ):
        config, jmap = mail_runtime(request)
        account_id, value = message_for_address(
            request,
            access["address"],
            message_id,
            config,
            jmap,
            elevated=access["elevated"],
        )
        match = next((item for item in value.get("attachments") or [] if item.get("blobId") == blob_id), None)
        if match is None:
            raise HTTPException(404, "Attachment not found")
        name = str(match.get("name") or "attachment")
        content_type = _media_type(match.get("type"))
        content, _content_type = jmap.download_blob(
            account_id, blob_id, name, content_type
        )
        try:
            _resolve_mailbox_access(request, access["token"])
        except Exception:
            content.close()
            raise
        return StreamingResponse(
            content, media_type=content_type, headers=_download_headers(name),
            background=BackgroundTask(content.close),
        )

    @app.get("/sources/{message_id}", response_class=StreamingResponse, responses=_SOURCE_RESPONSES)
    def source(
        message_id: str, request: Request, access: dict = Depends(mailbox_access),
    ):
        config, jmap = mail_runtime(request)
        account_id, value = message_for_address(
            request,
            access["address"],
            message_id,
            config,
            jmap,
            elevated=access["elevated"],
        )
        blob_id = value.get("blobId")
        if not blob_id:
            raise HTTPException(404, "Message source not found")
        name = f"{message_id}.eml"
        content, _content_type = jmap.download_blob(
            account_id, str(blob_id), name, "message/rfc822"
        )
        try:
            _resolve_mailbox_access(request, access["token"])
        except Exception:
            content.close()
            raise
        return StreamingResponse(
            content, media_type="message/rfc822", headers=_download_headers(name),
            background=BackgroundTask(content.close),
        )


_HOST_RE = re.compile(r"^[a-zA-Z0-9.-]+(:[0-9]{1,5})?$")


def _site_base_url(request: Request) -> str:
    scheme = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").lower()
    if scheme not in ("http", "https"):
        scheme = "http"

    raw_host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc or "localhost"
    host = raw_host.split(",")[0].strip()
    if not _HOST_RE.match(host):
        host = "localhost"

    return f"{scheme}://{host}".rstrip("/")


def _robots_content(base: str) -> str:
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /sandbox\n"
        "Disallow: /message-sandbox\n\n"
        "# Training crawlers disallowed; AI search and retrieval crawlers allowed\n"
        "User-agent: GPTBot\n"
        "Disallow: /\n\n"
        "User-agent: ClaudeBot\n"
        "Disallow: /\n\n"
        "User-agent: CCBot\n"
        "Disallow: /\n\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )


def _sitemap_content(base: str) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    escaped_base = xml.sax.saxutils.escape(base)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        '  <url>\n'
        f'    <loc>{escaped_base}/</loc>\n'
        f'    <lastmod>{today}</lastmod>\n'
        '    <changefreq>daily</changefreq>\n'
        '  </url>\n'
        '</urlset>\n'
    )


def _llms_content(base: str) -> str:
    return (
        "# TMail\n\n"
        "> Temporary email service with optional mailbox password protection, custom domain support, automatic verification code extraction, and REST API access.\n\n"
        "TMail provisions short-lived email addresses fronting Postfix and Stalwart JMAP. Inboxes are public by default without registration. Any visitor can claim the first password; protected inboxes require that password or explicit administrator access.\n\n"
        "## Documentation\n"
        f"- [Overview]({base}/index.md): System architecture, mailbox lifecycle, verification code extraction, and privacy policy.\n"
        f"- [API Documentation]({base}/docs): Interactive OpenAPI documentation for mailbox token issuance, message streaming, and domain management.\n"
    )


def _llms_full_content(base: str) -> str:
    return (
        "# TMail — Full Documentation for Language Models\n\n"
        "> Temporary email service with optional mailbox password protection, custom domain support and instant verification code extraction.\n\n"
        "## Architecture Overview\n"
        "TMail sits in front of Postfix and Stalwart JMAP mail server. It consists of:\n"
        "1. Policy Daemon: A high-performance daemon Postfix checks on SMTP delivery to verify MX ownership and cache domains.\n"
        "2. Web API Server: FastAPI service providing public mailbox endpoints, Server-Sent Events (SSE) message streams, and admin management.\n"
        "3. Janitor Service: Periodic retention cleanup deleting messages older than configured retention days.\n\n"
        "## Public Mailbox API\n"
        f"- Base URL: {base}\n"
        "- GET /domains: Lists active receiving domains available for address creation.\n"
        "- POST /token: Issues a signed public token or, with a protected mailbox password, a revocable visitor token valid for 90 days.\n"
        "- GET /me: Reports protected, protectedUntil, accessKind, and sessionExpiresAt.\n"
        "- PUT /me/password: Claims or changes protection; protected visitors must supply currentPassword.\n"
        "- DELETE /me/password: Removes protection with currentPassword.\n"
        "- POST /me/logout: Revokes only the current secured mailbox session.\n"
        "- Administrator exchange/reset/removal use CSRF-protected /admin/api/mailboxes routes. Site unlock never bypasses mailbox protection.\n"
        "- GET /messages: Retrieves message summaries for the authenticated address.\n"
        "- GET /messages/{id}: Retrieves message details with sandboxed HTML and plain text bodies.\n"
        "- GET /sources/{id}: Downloads raw RFC 822 message source (.eml).\n"
        "- GET /messages/stream: Real-time Server-Sent Events stream for new incoming messages.\n\n"
        "## Privacy & Retention Policy\n"
        "- Inboxes are public by default. The first visitor to claim a password can lock out earlier visitors. Protection expires 90 days after creation, change, reset, or successful visitor password login; reads and administrator access do not renew it. Expiry makes the mailbox public without deleting mail.\n"
        "- Do not use temporary inboxes for sensitive, banking, or permanent personal accounts.\n"
        "- Messages are automatically expunged after server retention days expire.\n"
        "- No personal tracking or user profiling cookies are used.\n"
    )


def _index_md_content(base: str) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return (
        "# TMail — Disposable Temporary Email\n\n"
        f"Canonical URL: {base}/\n"
        f"Last Updated: {today}\n\n"
        "## Overview\n"
        "TMail is a privacy-first temporary email service designed for instant disposable mailboxes.\n\n"
        "### Key Features\n"
        "- **Optional Password Protection**: Inboxes are public by default. Any visitor can claim the first password; protected inboxes require password or administrator access.\n"
        "- **Instant Verification Codes**: Automatically extracts OTP codes and confirmation links directly in the message overview.\n"
        "- **Custom Domain Support**: Multi-domain receiving backed by Postfix MX routing and Stalwart JMAP mail delivery.\n"
        "- **Developer REST API**: Full programmatic access to generate addresses, stream messages via Server-Sent Events (SSE), and download raw `.eml` sources.\n\n"
        "### How It Works\n"
        "1. Choose or generate an address across available domains.\n"
        "2. Provide the address to third-party services.\n"
        "3. Incoming emails appear immediately in the web inbox with one-click verification code copying.\n\n"
        "### Retention & Privacy Policy\n"
        "- Unprotected mailboxes are public. Protection expires after 90 days without creation, change, reset, or successful visitor password login, making mail public again; reads do not renew it.\n"
        "- Messages are automatically deleted according to server retention policy.\n"
        "- SQLite retains password hashes, hashed secured sessions, and revocation generations. Browsers remember visitor tokens; passwords are never stored in browser storage. No tracking cookies are used.\n"
    )


def create_app(config_path: str) -> FastAPI:
    config_store = ConfigStore(config_path)
    cfg = validate_web_config(config_store.get())
    state = StateStore(cfg.state_db)
    deleted_mail_store = DeletedMailStore(cfg.deleted_mail_db)
    signer = AddressToken(cfg.api_token_secret)
    app = FastAPI(title="Temporary Mail API", docs_url="/docs", redoc_url="/redoc")
    app.state.config_store = config_store
    app.state.state_store = state
    app.state.deleted_mail_store = deleted_mail_store
    app.state.signer = signer
    app.state.mailbox_auth = MailboxAuth(state, signer)
    jmap_fingerprint = (cfg.jmap_url, cfg.jmap_token, cfg.catchall_address)
    app.state.jmap = JmapClient(*jmap_fingerprint)
    app.state.jmap_fingerprint = jmap_fingerprint
    app.state.domain_cache = DomainCache(cfg.cache_file)
    app.state.domain_cache.load()
    app.state.admin_lock = threading.Lock()
    app.state.jmap_lock = threading.RLock()

    limiter = _FixedWindowLimiter(limit=10, seconds=60)
    logging.getLogger(__name__).warning(
        "Rate limiter trusts the CF-Connecting-IP header unconditionally for client-IP "
        "bucketing; ensure the origin firewall accepts inbound traffic only from Cloudflare's "
        "published IP ranges (published through Cloudflare DNS proxy, not Tunnel)."
    )

    @app.middleware("http")
    async def security(request: Request, call_next):
        if request.url.path in {"/accounts", "/token", "/unlock", "/me/password", "/me/logout", "/admin/api/mailboxes/token", "/admin/api/mailboxes/password", "/admin/login", "/admin/api/login"}:
            client_ip = _client_ip(request)
            key = (request.url.path, client_ip)
            password_bearing = False
            if request.url.path == "/token":
                try:
                    payload = await request.json()
                    password_bearing = isinstance(payload, dict) and payload.get("password") is not None
                except ValueError:
                    pass
            bypass_rate_limit = False
            if request.url.path == "/token" and not password_bearing:
                scheme, raw_token = get_authorization_scheme_param(request.headers.get("Authorization"))
                if scheme.lower() == "bearer":
                    token_hash = await run_in_threadpool(_elevated_token_hash, request, raw_token)
                    if token_hash:
                        bypass_rate_limit = True
            if not bypass_rate_limit and not limiter.allow(key):
                response = _error(429, "Too many requests", "Try again later")
                _set_security_headers(request, response)
                return response
        response = await call_next(request)
        if request.url.path.startswith("/assets/") and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        _set_security_headers(request, response)
        return response

    app.add_middleware(_BodyLimitMiddleware)
    register_public_routes(app)
    app.include_router(admin_router)

    frontend_dist = Path(cfg.frontend_dist)
    index_file = frontend_dist / "index.html"
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets", check_dir=False), name="assets")

    _index_cache: tuple[float, str] | None = None

    def _get_index_content() -> str:
        nonlocal _index_cache
        try:
            mtime = index_file.stat().st_mtime
        except OSError:
            return index_file.read_text(encoding="utf-8")
        if _index_cache is not None and _index_cache[0] == mtime:
            return _index_cache[1]
        text = index_file.read_text(encoding="utf-8")
        _index_cache = (mtime, text)
        return text

    def spa_index(request: Request | None = None):
        if not index_file.is_file():
            return PlainTextResponse("Frontend is not installed\n", status_code=503)
        if request is None:
            return FileResponse(index_file, headers={"Vary": "Accept"})
        base = _site_base_url(request)
        nonce = secrets.token_urlsafe(16)
        content = _get_index_content()
        if "__BASE_URL__" in content:
            content = content.replace("__BASE_URL__", base)
        if "__CSP_NONCE__" in content:
            content = content.replace("__CSP_NONCE__", nonce)
        return HTMLResponse(
            content,
            headers={
                "Vary": "Accept",
                "Cache-Control": "no-store",
                "Content-Security-Policy": _spa_csp(nonce),
            },
        )

    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt(request: Request):
        return PlainTextResponse(_robots_content(_site_base_url(request)), media_type="text/plain; charset=utf-8")

    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap_xml(request: Request):
        return Response(_sitemap_content(_site_base_url(request)), media_type="application/xml; charset=utf-8")

    @app.get("/llms.txt", include_in_schema=False)
    def llms_txt(request: Request):
        return PlainTextResponse(
            _llms_content(_site_base_url(request)),
            media_type="text/plain; charset=utf-8",
            headers={"X-Robots-Tag": "noindex"},
        )

    @app.get("/llms-full.txt", include_in_schema=False)
    def llms_full_txt(request: Request):
        return PlainTextResponse(
            _llms_full_content(_site_base_url(request)),
            media_type="text/plain; charset=utf-8",
            headers={"X-Robots-Tag": "noindex"},
        )

    @app.get("/index.md", include_in_schema=False)
    @app.get("/index.html.md", include_in_schema=False)
    def index_markdown(request: Request):
        return Response(
            _index_md_content(_site_base_url(request)),
            media_type="text/markdown; charset=utf-8",
            headers={"X-Robots-Tag": "noindex", "Vary": "Accept"},
        )

    @app.get("/", include_in_schema=False)
    def spa_home(request: Request):
        accept = request.headers.get("accept", "").lower()
        if "text/markdown" in accept:
            return Response(
                _index_md_content(_site_base_url(request)),
                media_type="text/markdown; charset=utf-8",
                headers={"X-Robots-Tag": "noindex", "Vary": "Accept"},
            )
        return spa_index(request)

    @app.get("/admin", include_in_schema=False)
    def spa_admin(request: Request):
        return spa_index(request)

    @app.get("/sandbox", include_in_schema=False, response_class=HTMLResponse)
    def sandbox_document():
        return HTMLResponse(_SANDBOX_DOCUMENT)

    @app.get("/message-sandbox", include_in_schema=False, response_class=HTMLResponse)
    def message_sandbox_document():
        nonce = secrets.token_urlsafe(24)
        response = HTMLResponse(_message_sandbox(nonce))
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; "
            f"script-src 'nonce-{nonce}'; "
            "style-src 'unsafe-inline'; img-src data: https: http:; "
            "font-src data: https: http:; connect-src 'none'; frame-src 'none'; "
            "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
        )
        return response

    @app.get("/{address}", include_in_schema=False)
    def spa_address(address: str, request: Request):
        if address in _POST_ONLY_ROUTES:
            raise HTTPException(405, "Method Not Allowed")
        if (
            address in _SPA_RESERVED
            or address.count("@") != 1
            or address.startswith("@")
            or address.endswith("@")
        ):
            raise HTTPException(404, "Resource not found")
        return spa_index(request)

    return app


def _spa_csp(nonce: str) -> str:
    return (
        "default-src 'self'; "
        "script-src 'self'; "
        f"style-src-elem 'self' 'nonce-{nonce}'; "
        "style-src-attr 'unsafe-inline'; "
        "img-src 'self' data:; "
        "frame-src 'self'; "
        "frame-ancestors 'none'"
    )


def _set_security_headers(request: Request, response: Response) -> None:
    if request.url.path.split("/")[1] in {"accounts", "token", "me", "messages", "sources", "unlock", "lock", "admin", "domains"}:
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = (
        "SAMEORIGIN" if request.url.path in {"/sandbox", "/message-sandbox"} else "DENY"
    )
    if request.url.path == "/sandbox":
        response.headers["Content-Security-Policy"] = _SANDBOX_CSP
    elif request.url.path == "/message-sandbox":
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; frame-ancestors 'self'",
        )
    elif request.url.path == "/docs":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: https://cdn.jsdelivr.net; "
            "frame-ancestors 'none'"
        )
    elif request.url.path == "/redoc":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' https://fastapi.tiangolo.com; "
            "frame-ancestors 'none'"
        )
    else:
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; frame-src 'self'; "
            "frame-ancestors 'none'",
        )


def main() -> None:
    config_path = os.environ.get("TMAIL_CONFIG", "/var/lib/tmail-policy/config.json")
    app = create_app(config_path)
    cfg = app.state.config_store.get()
    host = os.environ.get("TMAIL_API_HOST", cfg.api_listen_addr)
    port = int(os.environ.get("TMAIL_API_PORT", cfg.api_listen_port))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
