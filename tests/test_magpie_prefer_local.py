import contextlib
import http.client
import json
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


CONFIG = Path(__file__).resolve().parents[1] / "deploy" / "magpie_prefer_local.conf"
NGINX = shutil.which("nginx")


def reserve_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextlib.contextmanager
def upstream(status=200, delay=0):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append((self.path, self.headers.get("Authorization"), body))
            time.sleep(delay(len(requests)) if callable(delay) else delay)
            response = json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@contextlib.contextmanager
def router(tmp_path, primary_port, backup_port):
    if not NGINX:
        pytest.skip("nginx is required for live failover verification")
    port = reserve_port()
    configuration = CONFIG.read_text(encoding="utf-8")
    configuration = configuration.replace("127.0.0.1:13425", "127.0.0.1:{0}".format(primary_port))
    configuration = configuration.replace("127.0.0.1:3425", "127.0.0.1:{0}".format(backup_port))
    configuration = configuration.replace("127.0.0.1:13426", "127.0.0.1:{0}".format(port))
    configuration = configuration.replace("proxy_read_timeout 25s", "proxy_read_timeout 100ms")
    configuration = configuration.replace("proxy_read_timeout 150s", "proxy_read_timeout 600ms")
    configuration = configuration.replace("/var/log/nginx/", tmp_path.as_posix() + "/")
    config_path = tmp_path / "nginx.conf"
    config_path.write_text(
        "pid {0}/nginx.pid;\nerror_log {0}/main.log;\nevents {{}}\nhttp {{\n{1}\n}}".format(
            tmp_path.as_posix(), configuration,
        ), encoding="utf-8",
    )
    process = subprocess.Popen(
        [NGINX, "-p", str(tmp_path), "-c", str(config_path), "-g", "daemon off; master_process off;"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 5
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError("nginx failed to start")
                time.sleep(0.02)
        yield port
    finally:
        process.terminate()
        process.communicate(timeout=5)


def request(port, path="/v1/chat/completions", content="OK"):
    payload = json.dumps({"model": "group/artetabot", "messages": [{"role": "user", "content": content}]})
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", path, body=payload, headers={
            "Authorization": "Bearer test-gateway-key", "Content-Type": "application/json",
        })
        response = connection.getresponse()
        return response.status, response.read(), payload.encode()
    finally:
        connection.close()


def test_gateway_configuration_is_private_and_has_bounded_failover():
    configuration = CONFIG.read_text(encoding="utf-8")
    assert "listen 127.0.0.1:13426;" in configuration
    assert "proxy_next_upstream off;" in configuration
    assert "proxy_request_buffering on;" in configuration
    assert "error_page 429 500 502 503 504 = @arteta_magpie_ecs;" in configuration
    primary, fallback = configuration.split("location @arteta_magpie_ecs {")
    assert "proxy_pass http://127.0.0.1:13425;" in primary
    assert "proxy_read_timeout 25s;" in primary
    assert "proxy_pass http://127.0.0.1:3425;" in fallback
    assert "proxy_read_timeout 150s;" in fallback
    assert "proxy_intercept_errors off;" in fallback
    assert "$request_body" not in configuration
    assert "$http_authorization" not in configuration


@pytest.mark.parametrize("status,delay", [(200, 0), (429, 0), (500, 0), (502, 0), (503, 0), (504, 0), (200, 0.4)])
def test_local_preference_and_post_failover_preserve_request(tmp_path, status, delay):
    with upstream(status, delay) as (primary_port, primary_requests):
        with upstream() as (backup_port, backup_requests):
            with router(tmp_path, primary_port, backup_port) as port:
                returned_status, body, payload = request(port)
    assert returned_status == 200
    assert json.loads(body)["choices"]
    assert len(primary_requests) == 1
    needs_backup = status != 200 or delay != 0
    assert len(backup_requests) == int(needs_backup)
    for received in primary_requests + backup_requests:
        assert received == ("/v1/chat/completions", "Bearer test-gateway-key", payload)


def test_missing_tunnel_uses_ecs_and_blocks_management_api(tmp_path):
    primary_port = reserve_port()
    with upstream() as (backup_port, backup_requests):
        with router(tmp_path, primary_port, backup_port) as port:
            assert request(port)[0] == 200
            assert request(port, "/v1/magpie/admin/providers")[0] == 404
    assert len(backup_requests) == 1


def test_slow_ecs_reply_survives_primary_timeout_with_buffered_post(tmp_path):
    with upstream(delay=0.4) as (primary_port, primary_requests):
        with upstream(delay=0.3) as (backup_port, backup_requests):
            with router(tmp_path, primary_port, backup_port) as port:
                status, body, payload = request(port, content="OK" * 65536)
    assert status == 200
    assert json.loads(body)["choices"]
    assert len(primary_requests) == 1
    assert primary_requests == backup_requests
    assert backup_requests[0][2] == payload


def test_ecs_timeout_does_not_block_immediate_bot_retry(tmp_path):
    primary_port = reserve_port()
    with upstream(delay=lambda attempt: 1 if attempt == 1 else 0) as (backup_port, requests):
        with router(tmp_path, primary_port, backup_port) as port:
            first = request(port)[0]
            retry = request(port)[0]
    assert (first, retry) == (504, 200)
    assert len(requests) == 2


def test_ecs_error_is_returned_without_another_replay(tmp_path):
    with upstream(502) as (primary_port, primary_requests):
        with upstream(429) as (backup_port, backup_requests):
            with router(tmp_path, primary_port, backup_port) as port:
                assert request(port)[0] == 429
    assert len(primary_requests) == len(backup_requests) == 1


@pytest.mark.parametrize("status", [400, 401, 403])
def test_authentication_and_request_errors_do_not_replay(tmp_path, status):
    with upstream(status) as (primary_port, primary_requests):
        with upstream() as (backup_port, backup_requests):
            with router(tmp_path, primary_port, backup_port) as port:
                assert request(port)[0] == status
    assert len(primary_requests) == 1
    assert backup_requests == []


def test_both_gateways_unavailable_report_error(tmp_path):
    with router(tmp_path, reserve_port(), reserve_port()) as port:
        assert request(port)[0] == 502
