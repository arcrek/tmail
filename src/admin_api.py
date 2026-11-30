from __future__ import annotations

import base64
import binascii
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from src.api_auth import (
    AddressValidationError,
    MailboxConflict,
    _LOCAL_PART,
    _domain,
    _domain_rule,
    active_domains,
    mailbox_operation,
)
from src.api_models import AddressRequest, AdminPasswordRequest, HydraError, MailboxMetadata, TokenResponse
from src.config import Config
from src.jmap_client import JmapClient


SITE_KEYS = {
    "app_name", "logo_data_url", "favicon_data_url", "primary_color", "accent_color", "language",
    "cookie_enabled", "cookie_text", "auto_sync_domains", "fetch_seconds",
    "message_limit", "local_part_min", "local_part_max", "forbidden_ids",
    "blocked_sender_domains", "blacklisted_domains", "manual_domains", "header_html", "footer_html", "content_css", "ad_slots",
}
MAIL_KEYS = {"jmap_url", "jmap_token", "catchall_address", "mail_account_id", "retention_days"}
MASKED_SECRET = "********"
MAX_IMAGE_BYTES = 1024 * 1024
MAX_CONTENT_LENGTH = 100_000
# Leave room for transport whitespace and framing beneath the 4 MiB ASGI body limit.
MAX_SETTINGS_PAYLOAD_BYTES = 3_750_000

router = APIRouter(prefix="/admin/api", tags=["admin"])
_MAILBOX_RESPONSES = {
    status: {"model": HydraError}
    for status in (401, 403, 409, 413, 422, 429, 503)
}


def _rebuild_jmap_if_stale(request: Request) -> tuple[Config, JmapClient]:
    """Return current config and a JmapClient, rebuilding it if the connection fields changed.

    ConfigStore hot-reloads config.json on every read, but the JmapClient instance held in
    app.state does not track that on its own — mirrors policy_daemon._runtime()'s fingerprint
    check so a config.json edit (not just a PUT /admin/api/settings save) takes effect without
    a process restart. Synchronized via request.app.state.jmap_lock.
    """
    state = request.app.state
    lock = getattr(state, "jmap_lock", state.admin_lock)
    with lock:
        config = state.config_store.get()
        fingerprint = (config.jmap_url, config.jmap_token, config.catchall_address)
        if state.jmap_fingerprint != fingerprint:
            state.jmap = JmapClient(*fingerprint)
            state.jmap_fingerprint = fingerprint
        return config, state.jmap


def _camel(key: str) -> str:
    head, *tail = key.split("_")
    return head + "".join(part.title() for part in tail)


def _session_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _session(request: Request) -> dict[str, object]:
    token = request.cookies.get("tmail_admin")
    if not token:
        raise HTTPException(401, "Admin session required")
    token_hash = _session_hash(token)
    session = request.app.state.state_store.get_admin_session(token_hash, datetime.now(timezone.utc))
    if session is None:
        raise HTTPException(401, "Invalid admin session")
    return {**session, "token_hash": token_hash}


def _csrf(
    session: dict[str, object] = Depends(_session),
    csrf_token: str | None = Header(None, alias="X-CSRF-Token"),
) -> dict[str, object]:
    expected = session["csrf_token"]
    if not isinstance(csrf_token, str) or not isinstance(expected, str) or not secrets.compare_digest(csrf_token, expected):
        raise HTTPException(403, "CSRF token mismatch")
    return session


def _section(body: dict[str, object], name: str, keys: set[str]) -> dict[str, object]:
    value = body.get(name, {})
    if not isinstance(value, dict):
        raise HTTPException(422, f"{name} must be an object")
    aliases = {_camel(key): key for key in keys} | {key: key for key in keys}
    unknown = set(value) - set(aliases)
    if unknown:
        raise HTTPException(422, f"Unknown {name} settings")
    return {aliases[key]: item for key, item in value.items()}


def _integer(value: object, minimum: int, maximum: int, name: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise HTTPException(422, f"{name} must be between {minimum} and {maximum}")
    return value


def _string(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise HTTPException(422, f"{name} must be a string")
    return value


def _image(value: object, name: str) -> str:
    value = _string(value, name)
    if not value:
        return value
    match = re.fullmatch(r"data:image/[A-Za-z0-9.+-]+;base64,([A-Za-z0-9+/]*={0,2})", value)
    try:
        decoded = base64.b64decode(match.group(1), validate=True) if match else b""
    except (binascii.Error, ValueError):
        decoded = b""
    if not match or not decoded or len(decoded) > MAX_IMAGE_BYTES:
        raise HTTPException(422, f"{name} must be an image data URL no larger than 1 MiB")
    return value


def _list(value: object, name: str, normalize) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise HTTPException(422, f"{name} must be a list of strings")
    try:
        normalized = [normalize(item.strip()) for item in value]
    except (AddressValidationError, UnicodeError):
        raise HTTPException(422, f"{name} contains an invalid value") from None
    if any(not item for item in normalized):
        raise HTTPException(422, f"{name} contains an empty value")
    return sorted(set(normalized))


def _validate_site(values: dict[str, object]) -> dict[str, object]:
    result = dict(values)
    for key in ("app_name", "language", "cookie_text"):
        result[key] = _string(result[key], key)
    for key in ("cookie_enabled", "auto_sync_domains"):
        if type(result[key]) is not bool:
            raise HTTPException(422, f"{key} must be a boolean")
    result["fetch_seconds"] = _integer(result["fetch_seconds"], 5, 300, "fetch_seconds")
    result["message_limit"] = _integer(result["message_limit"], 1, 100, "message_limit")
    result["local_part_min"] = _integer(result["local_part_min"], 1, 64, "local_part_min")
    result["local_part_max"] = _integer(result["local_part_max"], 1, 64, "local_part_max")
    if result["local_part_min"] > result["local_part_max"]:
        raise HTTPException(422, "local_part_min must not exceed local_part_max")
    for key in ("primary_color", "accent_color"):
        color = _string(result[key], key).lower()
        if not re.fullmatch(r"#[0-9a-f]{6}", color):
            raise HTTPException(422, f"{key} must be a six-digit hex color")
        result[key] = color
    for key in ("logo_data_url", "favicon_data_url"):
        result[key] = _image(result[key], key)
    result["forbidden_ids"] = _list(result["forbidden_ids"], "forbidden_ids", str.lower)
    result["blocked_sender_domains"] = _list(result["blocked_sender_domains"], "blocked_sender_domains", _domain)
    result["blacklisted_domains"] = _list(result["blacklisted_domains"], "blacklisted_domains", _domain_rule)
    result["manual_domains"] = _list(result["manual_domains"], "manual_domains", _domain)
    for key in ("header_html", "footer_html", "content_css"):
        value = _string(result[key], key)
        if len(value) > MAX_CONTENT_LENGTH:
            raise HTTPException(422, f"{key} exceeds {MAX_CONTENT_LENGTH} characters")
        result[key] = value
    slots = result["ad_slots"]
    if not isinstance(slots, dict) or any(
        not isinstance(key, str) or not key.strip() or not isinstance(value, str) or len(value) > MAX_CONTENT_LENGTH
        for key, value in slots.items()
    ):
        raise HTTPException(422, f"ad_slots values must not exceed {MAX_CONTENT_LENGTH} characters")
    result["ad_slots"] = {key.strip(): value for key, value in slots.items()}
    return result


def _validate_mail(values: dict[str, object]) -> dict[str, object]:
    result = dict(values)
    result["jmap_url"] = _string(result["jmap_url"], "jmap_url")
    for key in ("jmap_token", "catchall_address", "mail_account_id"):
        result[key] = _string(result[key], key).strip()
    try:
        parsed_url = urlsplit(result["jmap_url"])
        port = parsed_url.port
        valid_url = (
            parsed_url.scheme in {"http", "https"}
            and bool(parsed_url.hostname)
            and not any(character.isspace() or ord(character) < 32 or ord(character) == 127
                        for character in result["jmap_url"])
            and not parsed_url.netloc.rsplit("@", 1)[-1].endswith(":")
            and (port is None or 1 <= port <= 65535)
        )
    except ValueError:
        valid_url = False
    if not valid_url or not result["jmap_token"]:
        raise HTTPException(422, "JMAP URL and token are required")
    if result["catchall_address"].count("@") != 1:
        raise HTTPException(422, "catchall_address must be an email address")
    local, domain = result["catchall_address"].split("@")
    local = local.lower()
    if not _LOCAL_PART.fullmatch(local):
        raise HTTPException(422, "catchall_address must be an email address")
    try:
        result["catchall_address"] = f"{local}@{_domain(domain)}"
    except AddressValidationError:
        raise HTTPException(422, "catchall_address must be an email address") from None
    result["retention_days"] = _integer(result["retention_days"], 1, 3650, "retention_days")
    return result


def _validate_access_credential(body: dict[str, object]) -> tuple[str, str, str | None]:
    kind = _string(body.get("kind"), "kind")
    if kind not in {"password", "token"}:
        raise HTTPException(422, "kind must be password or token")
    label = _string(body.get("label"), "label").strip()
    if not label or len(label) > 100:
        raise HTTPException(422, "label must be a non-empty string no longer than 100 characters")
    password = body.get("password")
    if kind == "password":
        password = _string(password, "password").strip()
        if len(password) < 8:
            raise HTTPException(422, "password must be at least 8 characters")
    elif password not in (None, ""):
        raise HTTPException(422, "password must be empty for token credentials")
    return kind, label, password


def _active_domains(request: Request, settings: dict[str, object] | None = None) -> list[str]:
    return active_domains(
        request.app.state.domain_cache,
        request.app.state.state_store,
        settings=settings,
    )


@router.post("/login")
def login(request: Request, body: dict[str, object] = Body(...)):
    password = body.get("password")
    expected = request.app.state.config_store.get().admin_password
    if not isinstance(password, str) or not secrets.compare_digest(password, expected):
        raise HTTPException(401, "Invalid password")
    session_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    request.app.state.state_store.create_admin_session(
        _session_hash(session_token), csrf_token, datetime.now(timezone.utc) + timedelta(hours=12)
    )
    response = JSONResponse({"csrfToken": csrf_token})
    response.set_cookie(
        "tmail_admin", session_token, max_age=12 * 60 * 60,
        httponly=True, secure=request.url.scheme == "https", samesite="strict", path="/admin",
    )
    return response


@router.get("/session")
def resume_session(session: dict[str, object] = Depends(_session)):
    return JSONResponse(
        {"csrfToken": session["csrf_token"]},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/logout", status_code=204)
def logout(request: Request, session: dict[str, object] = Depends(_csrf)):
    request.app.state.state_store.delete_admin_session(session["token_hash"])
    response = Response(status_code=204)
    response.delete_cookie("tmail_admin", path="/admin")
    return response


@router.post("/mailboxes/token", response_model=TokenResponse, responses=_MAILBOX_RESPONSES)
def mailbox_token(
    body: AddressRequest, request: Request, session: dict[str, object] = Depends(_csrf)
):
    from src.api_server import _address, mailbox_token_response

    try:
        address = _address(request, body.address, elevated=True)
        token = request.app.state.mailbox_auth.admin_token(address, session["token_hash"])
    except AddressValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    except MailboxConflict:
        raise
    except ValueError:
        raise HTTPException(401, "Invalid administrator session") from None
    return mailbox_token_response(request, address, token)


@router.put("/mailboxes/password", response_model=MailboxMetadata, responses=_MAILBOX_RESPONSES)
async def reset_mailbox_password(
    body: AdminPasswordRequest,
    request: Request,
    session: dict[str, object] = Depends(_csrf),
):
    from src.api_server import _address, mailbox_metadata

    try:
        address = await run_in_threadpool(_address, request, body.address, elevated=True)
        await mailbox_operation(
            request.app.state.mailbox_auth.set_password,
            address,
            body.password,
            admin_session_hash=session["token_hash"],
        )
    except AddressValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    except MailboxConflict:
        raise
    except ValueError:
        raise HTTPException(401, "Invalid administrator session") from None
    return await run_in_threadpool(mailbox_metadata, request, address)


@router.delete("/mailboxes/password", response_model=MailboxMetadata, responses=_MAILBOX_RESPONSES)
def remove_mailbox_password(
    body: AddressRequest, request: Request, session: dict[str, object] = Depends(_csrf)
):
    from src.api_server import _address, mailbox_metadata

    try:
        address = _address(request, body.address, elevated=True)
        request.app.state.mailbox_auth.remove_password(address, admin_session_hash=session["token_hash"])
    except AddressValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    except MailboxConflict:
        raise
    except ValueError:
        raise HTTPException(401, "Invalid administrator session") from None
    return mailbox_metadata(request, address)


@router.get("/settings")
def settings(request: Request, _session_value: dict[str, object] = Depends(_session)):
    site = request.app.state.state_store.get_settings()
    config = request.app.state.config_store.get()
    mail = {key: getattr(config, key) for key in MAIL_KEYS}
    mail["jmap_token"] = MASKED_SECRET
    return {
        "site": {_camel(key): site[key] for key in SITE_KEYS},
        "mailServer": {_camel(key): mail[key] for key in MAIL_KEYS},
        "domains": _active_domains(request, site),
        **request.app.state.state_store.sync_history(),
    }


@router.put("/settings")
def update_settings(
    request: Request,
    body: dict[str, object] = Body(...),
    _session_value: dict[str, object] = Depends(_csrf),
):
    payload_size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
    if payload_size > MAX_SETTINGS_PAYLOAD_BYTES:
        raise HTTPException(422, "Aggregate settings payload exceeds the size limit")
    if set(body) - {"site", "mailServer"}:
        raise HTTPException(422, "Unknown settings section")
    site_updates = _section(body, "site", SITE_KEYS)
    mail_updates = _section(body, "mailServer", MAIL_KEYS)
    state = request.app.state.state_store
    with request.app.state.admin_lock:
        current_site = state.get_settings()
        validated_site = _validate_site(current_site | site_updates)

        current_config = request.app.state.config_store.get()
        current_mail = {key: getattr(current_config, key) for key in MAIL_KEYS}
        if mail_updates.get("jmap_token") in {"", MASKED_SECRET}:
            mail_updates.pop("jmap_token")
        validated_mail = _validate_mail(current_mail | mail_updates)

        if mail_updates:
            request.app.state.config_store.update({key: validated_mail[key] for key in mail_updates})
            _rebuild_jmap_if_stale(request)
        if site_updates:
            if current_site["auto_sync_domains"] and not validated_site["auto_sync_domains"]:
                state.replace_frozen_domains(request.app.state.domain_cache.domains())
            state.update_settings({key: validated_site[key] for key in site_updates})
    return settings(request, _session_value)


_AUTO_SYNC_DEBOUNCE_SECONDS = 60.0


def schedule_background_domain_refresh(
    request: Request,
    *,
    settings: dict[str, object] | None = None,
) -> bool:
    """Serve warm domain caches immediately and refresh Stalwart asynchronously.

    Returns True if the request can return immediately (fresh within debounce window,
    refresh already in flight, or background refresh scheduled). Returns False on cold
    start (no prior auto-sync or empty cache) so the caller performs an initial sync.
    """
    app = request.app
    current_settings = settings if settings is not None else app.state.state_store.get_settings()
    if not current_settings["auto_sync_domains"]:
        return True
    last_sync = getattr(app.state, "_last_auto_sync_time", None)
    if last_sync is None:
        return False
    now = time.monotonic()
    if now - last_sync < _AUTO_SYNC_DEBOUNCE_SECONDS:
        return True
    if not app.state.domain_cache.domains():
        return False
    with app.state.admin_lock:
        last_sync = getattr(app.state, "_last_auto_sync_time", None)
        if last_sync is None:
            return False
        if time.monotonic() - last_sync < _AUTO_SYNC_DEBOUNCE_SECONDS:
            return True
        if getattr(app.state, "_auto_sync_in_flight", False):
            return True
        app.state._auto_sync_in_flight = True

    def _worker() -> None:
        try:
            refresh_domains(SimpleNamespace(app=app), require_auto=True, return_domains=False)
        except Exception:
            pass
        finally:
            with app.state.admin_lock:
                app.state._auto_sync_in_flight = False

    try:
        threading.Thread(target=_worker, name="domain-auto-sync", daemon=True).start()
    except Exception:
        with app.state.admin_lock:
            app.state._auto_sync_in_flight = False
        return False
    return True


def refresh_domains(
    request: Request,
    *,
    require_auto: bool = False,
    settings: dict[str, object] | None = None,
    return_domains: bool = True,
) -> list[str]:
    state = request.app.state.state_store
    if require_auto:
        current_settings = settings if settings is not None else state.get_settings()
        if not current_settings["auto_sync_domains"]:
            return _active_domains(request, current_settings) if return_domains else []
        now = time.monotonic()
        last_sync = getattr(request.app.state, "_last_auto_sync_time", None)
        if last_sync is not None and now - last_sync < _AUTO_SYNC_DEBOUNCE_SECONDS:
            return _active_domains(request, current_settings) if return_domains else []
    if not require_auto:
        with request.app.state.admin_lock:
            _config, jmap = _rebuild_jmap_if_stale(request)
    try:
        for _attempt in range(3):
            generation = request.app.state.domain_cache.generation()
            if require_auto:
                with request.app.state.admin_lock:
                    if not state.get_settings()["auto_sync_domains"]:
                        return _active_domains(request) if return_domains else []
                    if _attempt == 0:
                        now = time.monotonic()
                        last_sync = getattr(request.app.state, "_last_auto_sync_time", None)
                        if last_sync is not None and now - last_sync < _AUTO_SYNC_DEBOUNCE_SECONDS:
                            return _active_domains(request) if return_domains else []
                        request.app.state._last_auto_sync_time = now
                    _config, jmap = _rebuild_jmap_if_stale(request)
                values = jmap.list_domains()
            else:
                values = jmap.list_domains()
            if not values or not isinstance(values, list):
                raise ValueError("Stalwart returned no domains")
            domains: list[str] = []
            for item in values:
                if isinstance(item, str):
                    try:
                        domains.append(_domain(item.strip().rstrip(".")))
                    except AddressValidationError:
                        pass
            domains = list(dict.fromkeys(domains))
            if not domains:
                raise ValueError("Stalwart returned no valid domains")
            with request.app.state.admin_lock:
                if request.app.state.jmap is not jmap:
                    raise RuntimeError("JMAP client changed during sync")
                if require_auto and not state.get_settings()["auto_sync_domains"]:
                    return _active_domains(request) if return_domains else []
                if not request.app.state.domain_cache.replace(
                    domains, expected_generation=generation
                ):
                    continue
                if not state.get_settings()["auto_sync_domains"]:
                    state.replace_frozen_domains(domains)
                state.record_sync(True, f"{len(domains)} domains")
                if require_auto:
                    request.app.state._last_auto_sync_time = time.monotonic()
                return domains
        raise RuntimeError("Domain cache changed during sync")
    except Exception as exc:
        if require_auto:
            request.app.state._last_auto_sync_time = time.monotonic()
        state.record_sync(False, type(exc).__name__)
        raise


@router.post("/sync-domains")
def sync_domains(request: Request, _session_value: dict[str, object] = Depends(_csrf)):
    try:
        domains = refresh_domains(request)
    except Exception:
        raise HTTPException(502, "Domain sync failed") from None
    return {"domains": domains, "lastSync": request.app.state.state_store.last_sync()}


@router.post("/test-mail")
def test_mail(request: Request, _session_value: dict[str, object] = Depends(_csrf)):
    with request.app.state.admin_lock:
        config, jmap = _rebuild_jmap_if_stale(request)
    try:
        domains = jmap.list_domains()
        if domains is None:
            raise ValueError("Invalid domain response")
        account_id = config.mail_account_id or jmap.discover_mail_account_id()
        messages = jmap.message_counts(account_id)
    except Exception:
        raise HTTPException(502, "Mail connection failed") from None
    return {"ok": True, "domainCount": len(domains), "messages": messages}


@router.get("/access-credentials")
def access_credentials(request: Request, _session_value: dict[str, object] = Depends(_session)):
    credentials = request.app.state.state_store.list_access_credentials()
    return {"credentials": [{_camel(key): value for key, value in credential.items()} for credential in credentials]}


@router.post("/access-credentials")
def create_access_credential(
    request: Request,
    body: dict[str, object] = Body(...),
    _session_value: dict[str, object] = Depends(_csrf),
):
    kind, label, password = _validate_access_credential(body)
    secret = password if kind == "password" else secrets.token_urlsafe(32)
    id = secrets.token_hex(12)
    created_at = datetime.now(timezone.utc)
    state = request.app.state.state_store
    try:
        state.create_access_credential(id, kind, label, hashlib.sha256(secret.encode()).hexdigest(), created_at)
    except sqlite3.IntegrityError:
        raise HTTPException(422, "Credential already exists") from None
    state.record_event("access_credential_created", detail=f"{kind}:{label}")
    return JSONResponse(status_code=201, content={
        "id": id, "kind": kind, "label": label, "createdAt": created_at.isoformat(), "secret": secret,
    })


@router.delete("/access-credentials/{id}")
def delete_access_credential(
    request: Request, id: str, _session_value: dict[str, object] = Depends(_csrf)
):
    state = request.app.state.state_store
    if not state.delete_access_credential(id):
        raise HTTPException(404, "Credential not found")
    state.record_event("access_credential_revoked", detail=id)
    return Response(status_code=204)


@router.get("/mx-failures")
def mx_failures(request: Request, _session_value: dict[str, object] = Depends(_session)):
    return request.app.state.state_store.mx_failures_24h()


@router.get("/dashboard")
def dashboard(request: Request, _session_value: dict[str, object] = Depends(_session)):
    with request.app.state.admin_lock:
        config, jmap = _rebuild_jmap_if_stale(request)
    account_id = config.mail_account_id or jmap.discover_mail_account_id()
    site = request.app.state.state_store.get_settings()
    domains = {
        "active": len(_active_domains(request, site)),
        **request.app.state.state_store.activity_summary(),
    }
    return {
        "messages": jmap.message_counts(account_id),
        "domains": domains,
        "autoSyncDomains": site["auto_sync_domains"],
        **request.app.state.state_store.sync_history(),
    }


def _download_headers(filename: str) -> dict[str, str]:
    safe_name = Path(filename.replace("\r", "").replace("\n", "")).name or "download"
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_name, safe='')}"}


@router.get("/deleted-messages")
def list_deleted_messages(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    q: str = Query("", max_length=200),
    _session_value: dict[str, object] = Depends(_session),
):
    total, items = request.app.state.deleted_mail_store.list_messages(
        page=page, limit=limit, query=q
    )
    return {
        "totalItems": total,
        "page": page,
        "limit": limit,
        "member": items,
    }


@router.get("/deleted-messages/{message_id}")
def get_deleted_message(
    request: Request,
    message_id: str,
    _session_value: dict[str, object] = Depends(_session),
):
    item = request.app.state.deleted_mail_store.get_message(message_id)
    if item is None:
        raise HTTPException(404, "Deleted message not found")
    return item


@router.get("/deleted-messages/{message_id}/source")
def get_deleted_message_source(
    request: Request,
    message_id: str,
    _session_value: dict[str, object] = Depends(_session),
):
    raw_eml = request.app.state.deleted_mail_store.get_source(message_id)
    if raw_eml is None:
        raise HTTPException(404, "Deleted message source not found")
    return Response(
        content=raw_eml,
        media_type="message/rfc822",
        headers=_download_headers(f"{message_id}.eml"),
    )


@router.delete("/deleted-messages/{message_id}", status_code=204)
def delete_deleted_message(
    request: Request,
    message_id: str,
    _session_value: dict[str, object] = Depends(_csrf),
):
    if not request.app.state.deleted_mail_store.delete_message(message_id):
        raise HTTPException(404, "Deleted message not found")
    return Response(status_code=204)

