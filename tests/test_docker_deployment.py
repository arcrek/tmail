from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def test_api_entrypoint_seeds_runtime_config_once(tmp_path):
    seed = tmp_path / "seed.json"
    runtime = tmp_path / "runtime.json"
    marker = tmp_path / "ran"
    seed.write_text('{"version": 1}\n')
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "TMAIL_CONFIG": str(runtime),
        "TMAIL_CONFIG_SEED": str(seed),
    }
    command = [
        "sh",
        str(ROOT / "docker/api-entrypoint.sh"),
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ok')",
    ]

    subprocess.run(command, cwd=ROOT, env=env, check=True)
    assert runtime.read_text() == '{"version": 1}\n'
    assert stat.S_IMODE(runtime.stat().st_mode) == 0o600
    assert marker.read_text() == "ok"

    seed.write_text('{"version": 2}\n')
    subprocess.run(command, cwd=ROOT, env=env, check=True)
    assert runtime.read_text() == '{"version": 1}\n'


def test_compose_exposes_only_frontend_and_persists_runtime():
    compose = (ROOT / "compose.yaml").read_text()

    assert "${TMAIL_HTTP_BIND:-127.0.0.1}:${TMAIL_HTTP_PORT:-8081}:80" in compose
    assert "TMAIL_API_HOST: 0.0.0.0" in compose
    assert 'TMAIL_API_PORT: "8000"' in compose
    assert 'FORWARDED_ALLOW_IPS: "*"' in compose
    assert "tmail-data:/var/lib/tmail-policy" in compose
    assert "./config.json:/run/tmail/config.json:ro" in compose
    assert "8000:8000" not in compose
    assert "TMAIL_TRUST_FORWARD_HEADERS: ${TMAIL_TRUST_FORWARD_HEADERS:-off}" in compose
    assert 'NGINX_ENVSUBST_FILTER: "^TMAIL_TRUST_FORWARD_HEADERS$$"' in compose


def test_docker_janitor_uses_the_api_container_runtime_config():
    override = (ROOT / "deploy/tmail-janitor-docker.conf").read_text()

    assert "User=root\n" in override
    assert "WorkingDirectory=/\n" in override
    assert "Environment=TMAIL_API_CONTAINER=tmail-api-1\n" in override
    assert (
        "ExecStart=\n"
        "ExecStart=/usr/bin/docker exec ${TMAIL_API_CONTAINER} python -m src.email_janitor\n"
    ) in override
    assert "--env" not in override  # Inherit the API's live TMAIL_CONFIG, not the host config.


def test_nginx_keeps_spa_and_backend_routes_same_origin():
    nginx = (ROOT / "docker/nginx.conf.template").read_text()

    assert "try_files $uri /index.html;" in nginx
    assert "proxy_pass http://api:8000;" in nginx
    for route in (
        "domains", "accounts", "token", "unlock", "lock", "me", "messages", "sources", "site",
        "admin/api", "docs", "redoc", "openapi\\.json", "sandbox",
        "message-sandbox", "robots\\.txt", "sitemap\\.xml", "llms\\.txt", "index\\.md",
    ):
        assert route in nginx


def test_vite_dev_proxy_forwards_the_unlock_routes_to_the_api():
    vite_config = (ROOT / "frontend/vite.config.ts").read_text()

    for route in ("'/unlock': proxy", "'/lock': proxy"):
        assert route in vite_config


def test_nginx_preserves_https_without_trusting_client_ip_headers():
    nginx = (ROOT / "docker/nginx.conf.template").read_text()

    assert 'map "${TMAIL_TRUST_FORWARD_HEADERS}:$http_x_forwarded_for" $tmail_forwarded_for' in nginx
    assert '"~^on:(.+)$" $1;' in nginx
    assert 'map "${TMAIL_TRUST_FORWARD_HEADERS}:$http_x_forwarded_proto" $tmail_forwarded_proto' in nginx
    assert "default $scheme;" in nginx
    assert '"on:http" http;' in nginx
    assert '"on:https" https;' in nginx
    assert "proxy_set_header Host $http_host;" in nginx
    assert "proxy_set_header X-Forwarded-For $tmail_forwarded_for;" in nginx
    assert "proxy_set_header X-Forwarded-Proto $tmail_forwarded_proto;" in nginx
    assert "$proxy_add_x_forwarded_for" not in nginx


def test_nginx_adds_spa_security_headers():
    nginx = (ROOT / "docker/nginx.conf.template").read_text()

    for header in (
        'Content-Security-Policy "default-src \'self\'; script-src \'self\'; '
        'style-src-elem \'self\' \'nonce-$request_id\'; style-src-attr \'unsafe-inline\'; '
        'img-src \'self\' data:; frame-src \'self\'; frame-ancestors \'none\'" always;',
        'Content-Security-Policy "default-src \'self\'; img-src \'self\' data:; '
        'frame-src \'self\'; frame-ancestors \'none\'" always;',
        'X-Frame-Options "DENY" always;',
        'X-Content-Type-Options "nosniff" always;',
        'Referrer-Policy "no-referrer" always;',
    ):
        assert f"add_header {header}" in nginx
    assert "sub_filter '__CSP_NONCE__' '$request_id';" in nginx


def test_images_build_without_copying_runtime_secrets():
    api = (ROOT / "Dockerfile.api").read_text()
    frontend = (ROOT / "Dockerfile.frontend").read_text()
    ignored = (ROOT / ".dockerignore").read_text().splitlines()

    assert "gosu" in api
    assert "exec gosu tmail" in (ROOT / "docker/api-entrypoint.sh").read_text()
    assert "requirements-dev.txt" not in api
    assert "npm ci" in frontend
    assert "npm run build" in frontend
    assert "FROM nginx:1.30.4-alpine" in frontend
    assert "COPY docker/nginx.conf.template /etc/nginx/templates/default.conf.template" in frontend
    assert "config.json" in ignored


def test_nested_mailbox_routes_reach_api_instead_of_spa():
    import re
    nginx = (ROOT / "docker/nginx.conf.template").read_text()
    pattern = re.search(r"location ~ (.+?) \{", nginx).group(1)
    for path in ("/me", "/me/password", "/me/logout", "/admin/api/mailboxes/token"):
        assert re.match(pattern, path), path
    assert not re.match(pattern, "/meet")
    vite = (ROOT / "frontend/vite.config.ts").read_text()
    assert "'/me': proxy" in vite and "'/admin/api': proxy" in vite


def test_requirements_dev_does_not_reference_bogus_httpx2():
    req_dev = (ROOT / "requirements-dev.txt").read_text()
    assert "httpx2" not in req_dev
    assert "-r requirements.txt" in req_dev


def test_nginx_validates_host_adds_asset_security_headers_and_forwards_non_mailbox_paths():
    import re

    nginx = (ROOT / "docker/nginx.conf.template").read_text()
    assert "map $http_host $tmail_safe_host" in nginx
    assert "sub_filter '__BASE_URL__' '$tmail_forwarded_proto://$tmail_safe_host';" in nginx

    assets_block = re.search(r"location \^~ /assets/ \{([^}]+)\}", nginx).group(1)
    for header in (
        'X-Frame-Options "DENY" always;',
        'X-Content-Type-Options "nosniff" always;',
        'Referrer-Policy "no-referrer" always;',
    ):
        assert header in assets_block

    spa_guard = re.search(r'if \(\$uri !~ "([^"]+)"\)', nginx).group(1)
    for spa_path in ("/", "/index.html", "/favicon.ico", "/admin", "/box@example.com"):
        assert re.search(spa_guard, spa_path), spa_path
    for non_spa_path in ("/settings", "/meet", "/@", "/a@@b", "/foo/bar"):
        assert not re.search(spa_guard, non_spa_path), non_spa_path


def test_nginx_uses_keepalive_upstream_for_rest_api_routes():
    nginx = (ROOT / "docker/nginx.conf.template").read_text()

    assert "upstream tmail_api {" in nginx
    assert "keepalive 32;" in nginx
    assert "keepalive_timeout 4s;" in nginx
    assert "proxy_pass http://tmail_api;" in nginx
    assert 'proxy_set_header Connection "";' in nginx

