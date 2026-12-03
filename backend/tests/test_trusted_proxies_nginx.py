"""End to end: the repo's nginx.conf plus the generated includes, in front of uvicorn run with
the generated trust list, decides which address the backend sees and whether the
AUTH_PROXY_HEADER sign-in header reaches it.

Needs Docker on Linux (nginx runs in a container on the host network) and is opt-in:

    OPENMTG_DOCKER_TESTS=1 pytest tests/test_trusted_proxies_nginx.py

Requests are sent from two loopback source addresses: 127.0.0.2 plays an untrusted client and
127.0.0.3 the reverse proxy.

OPENMTG_NGINX_IMAGE picks the nginx to run (default nginx:stable). To test the nginx the OpenMTG
image ships, build it and name it:

    docker build -t openmtg-test . && OPENMTG_DOCKER_TESTS=1 OPENMTG_NGINX_IMAGE=openmtg-test pytest ...
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

import auth_proxy
import trusted_proxies

pytestmark = pytest.mark.skipif(
    os.environ.get("OPENMTG_DOCKER_TESTS") != "1" or not shutil.which("docker") or sys.platform != "linux",
    reason="Set OPENMTG_DOCKER_TESTS=1 (Docker on Linux) to run the nginx end-to-end check",
)

REPO = Path(__file__).resolve().parent.parent.parent
NGINX_IMAGE = os.environ.get("OPENMTG_NGINX_IMAGE", "nginx:stable")
UNTRUSTED_CLIENT = "127.0.0.2"
PROXY = "127.0.0.3"
CLIENT = "203.0.113.9"
FORGED = "198.51.100.1"
AUTH_HEADER = "Remote-User"

ECHO_APP = '''
import json

async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    headers = dict(scope["headers"])
    body = json.dumps({
        "client": scope["client"][0],
        "x_forwarded_for": headers.get(b"x-forwarded-for", b"").decode(),
        # Every header the backend could read as Remote-User, whatever its case or separator.
        "remote_user": [v.decode() for k, v in scope["headers"]
                        if k.decode().lower().replace("_", "-") == "remote-user"],
    }).encode()
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(port, source, xff=None, path="/api/whoami", user=None, user_headers=None):
    """user sends one Remote-User header; user_headers sends each (name, value) pair as written."""
    headers = [("X-Forwarded-For", xff)] if xff else []
    if user:
        headers.append((AUTH_HEADER, user))
    headers += user_headers or []
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5, source_address=(source, 0))
    try:
        conn.putrequest("GET", path)
        for name, value in headers:
            conn.putheader(name, value)
        conn.endheaders()
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _wait(check, what, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"timed out waiting for {what}")


@contextmanager
def _stack(workdir: Path, setting: str, auth_header: str | None = None):
    networks = trusted_proxies.parse(setting)
    uport, nport = _free_port(), _free_port()

    (workdir / "echo_app.py").write_text(ECHO_APP)
    includes = workdir / "openmtg"
    includes.mkdir()
    (includes / "real_ip.conf").write_text(trusted_proxies.nginx_config(networks))
    http_conf, location_conf = auth_proxy.nginx_configs(auth_proxy.parse(auth_header), networks)
    (includes / auth_proxy.HTTP_INCLUDE).write_text(http_conf)
    (includes / auth_proxy.LOCATION_INCLUDE).write_text(location_conf)
    conf = (REPO / "nginx.conf").read_text()
    assert "listen 80;" in conf and "127.0.0.1:8000" in conf
    conf = conf.replace("listen 80;", f"listen {nport};").replace("127.0.0.1:8000", f"127.0.0.1:{uport}")
    (workdir / "default.conf").write_text(conf)

    # Same flags as supervisord.conf, with the list entrypoint.sh would export.
    uvicorn = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "echo_app:app", "--app-dir", str(workdir),
         "--host", "127.0.0.1", "--port", str(uport), "--proxy-headers",
         f"--forwarded-allow-ips={trusted_proxies.forwarded_allow_ips(networks)}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    name = f"openmtg-realip-test-{uuid.uuid4().hex[:8]}"
    try:
        subprocess.run(
            ["docker", "run", "-d", "--rm", "--name", name, "--network", "host",
             "-v", f"{workdir / 'default.conf'}:/etc/nginx/conf.d/default.conf:ro",
             "-v", f"{includes}:{auth_proxy.NGINX_DIR}:ro",
             "--entrypoint", "nginx", NGINX_IMAGE, "-g", "daemon off;"],
            check=True, capture_output=True, timeout=300,
        )
        _wait(lambda: socket.create_connection(("127.0.0.1", uport), timeout=1).close() or True, "uvicorn")
        _wait(lambda: _get(nport, "127.0.0.1")[0] == 200, "nginx")
        yield nport
    finally:
        subprocess.run(["docker", "stop", name], capture_output=True, timeout=60)
        uvicorn.terminate()
        uvicorn.wait(timeout=10)


def seen(port, source, xff=None, user=None, user_headers=None):
    status, body = _get(port, source, xff, user=user, user_headers=user_headers)
    assert status == 200
    return json.loads(body)


@pytest.fixture(scope="module")
def with_proxy_trusted(tmp_path_factory):
    with _stack(tmp_path_factory.mktemp("trusted"), PROXY) as port:
        yield port


@pytest.fixture(scope="module")
def with_default_setting(tmp_path_factory):
    with _stack(tmp_path_factory.mktemp("default"), "") as port:
        yield port


class TestProxyListed:
    def test_forged_header_from_untrusted_client_is_ignored(self, with_proxy_trusted):
        got = seen(with_proxy_trusted, UNTRUSTED_CLIENT, xff=FORGED)
        assert got["client"] == UNTRUSTED_CLIENT
        assert got["x_forwarded_for"] == UNTRUSTED_CLIENT  # the client's header never reaches the backend

    def test_address_reported_by_trusted_proxy_is_used(self, with_proxy_trusted):
        assert seen(with_proxy_trusted, PROXY, xff=CLIENT)["client"] == CLIENT

    def test_entries_a_client_added_before_the_proxy_are_ignored(self, with_proxy_trusted):
        # The client sent "X-Forwarded-For: <forged>", and the proxy appended the real address.
        got = seen(with_proxy_trusted, PROXY, xff=f"{FORGED}, {CLIENT}")
        assert got["client"] == CLIENT
        assert got["x_forwarded_for"] == CLIENT

    def test_trusted_proxy_without_header_is_itself(self, with_proxy_trusted):
        assert seen(with_proxy_trusted, PROXY)["client"] == PROXY


class TestDefaultSetting:
    def test_header_is_ignored_even_from_the_proxy(self, with_default_setting):
        assert seen(with_default_setting, PROXY, xff=CLIENT)["client"] == PROXY

    def test_forged_header_from_client_is_ignored(self, with_default_setting):
        assert seen(with_default_setting, UNTRUSTED_CLIENT, xff=FORGED)["client"] == UNTRUSTED_CLIENT


@pytest.fixture(scope="module")
def with_auth_proxy_trusted(tmp_path_factory):
    with _stack(tmp_path_factory.mktemp("auth-trusted"), PROXY, auth_header=AUTH_HEADER) as port:
        yield port


class TestAuthProxyFromTrustedProxy:
    def test_header_from_trusted_proxy_reaches_the_backend(self, with_auth_proxy_trusted):
        assert seen(with_auth_proxy_trusted, PROXY, xff=CLIENT, user="alice")["remote_user"] == ["alice"]

    def test_header_from_untrusted_client_is_removed(self, with_auth_proxy_trusted):
        assert seen(with_auth_proxy_trusted, UNTRUSTED_CLIENT, user="alice")["remote_user"] == []

    @pytest.mark.parametrize("user_headers", [
        [("remote-user", "alice")],
        [("REMOTE-USER", "alice")],
        [("Remote_User", "alice")],
        [("remote_user", "alice")],
        [("Remote-User", "alice"), ("Remote-User", "bob")],
        [("Remote-User", "alice"), ("remote_user", "bob")],
    ])
    def test_other_spellings_from_untrusted_client_are_removed(self, with_auth_proxy_trusted, user_headers):
        assert seen(with_auth_proxy_trusted, UNTRUSTED_CLIENT, user_headers=user_headers)["remote_user"] == []

    def test_duplicates_from_trusted_proxy_reach_the_backend_as_one(self, with_auth_proxy_trusted):
        user_headers = [("Remote-User", "alice"), ("Remote-User", "bob")]
        assert len(seen(with_auth_proxy_trusted, PROXY, user_headers=user_headers)["remote_user"]) == 1

    def test_forged_forwarded_address_does_not_make_a_client_trusted(self, with_auth_proxy_trusted):
        # The client claims to be the proxy in X-Forwarded-For; nginx judges the address that connected.
        assert seen(with_auth_proxy_trusted, UNTRUSTED_CLIENT, xff=PROXY, user="alice")["remote_user"] == []

    def test_photo_upload_location_removes_it_too(self, with_auth_proxy_trusted):
        status, body = _get(with_auth_proxy_trusted, UNTRUSTED_CLIENT, path="/api/collection/1/photos/front",
                            user="alice")
        assert status == 200
        assert json.loads(body)["remote_user"] == []


@pytest.fixture(scope="module")
def with_auth_proxy_and_no_trusted_proxies(tmp_path_factory):
    with _stack(tmp_path_factory.mktemp("auth-untrusted"), "", auth_header=AUTH_HEADER) as port:
        yield port


class TestAuthProxyWithoutTrustedProxies:
    @pytest.mark.parametrize("source", [PROXY, UNTRUSTED_CLIENT])
    def test_header_is_removed_from_every_sender(self, with_auth_proxy_and_no_trusted_proxies, source):
        assert seen(with_auth_proxy_and_no_trusted_proxies, source, user="alice")["remote_user"] == []


class TestAuthProxyUnset:
    def test_header_is_passed_through_untouched(self, with_proxy_trusted):
        # The backend ignores it when AUTH_PROXY_HEADER is unset (security.py).
        assert seen(with_proxy_trusted, UNTRUSTED_CLIENT, user="alice")["remote_user"] == ["alice"]
