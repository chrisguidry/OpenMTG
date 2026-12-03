"""AUTH_PROXY_HEADER: nginx passes the header to the backend only from a TRUSTED_PROXIES sender.

The nginx behaviour is exercised end to end in test_trusted_proxies_nginx.py (needs Docker)."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import auth_proxy
import trusted_proxies
from auth_proxy import AuthProxyHeaderError

BACKEND = Path(__file__).resolve().parent.parent
REPO = BACKEND.parent
SCRIPT = BACKEND / "auth_proxy.py"


def directives(conf: str) -> list[str]:
    return [line.strip() for line in conf.splitlines() if line.strip() and not line.strip().startswith("#")]


class TestHeaderName:
    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_unset(self, value):
        assert auth_proxy.parse(value) is None

    @pytest.mark.parametrize("value, variable", [
        ("Remote-User", "$http_remote_user"),
        ("X-Forwarded-User", "$http_x_forwarded_user"),
        (" Remote-User ", "$http_remote_user"),
    ])
    def test_nginx_variable(self, value, variable):
        assert auth_proxy.header_variable(auth_proxy.parse(value)) == variable

    # nginx drops client headers with underscores, and the others are not header names.
    @pytest.mark.parametrize("value", ["Remote_User", "Remote User", "Remote-User;", "X-User:"])
    def test_invalid_names_are_refused(self, value):
        with pytest.raises(AuthProxyHeaderError, match="AUTH_PROXY_HEADER"):
            auth_proxy.parse(value)

    # nginx.conf already sets the first three, and the rest frame the request to the backend.
    @pytest.mark.parametrize("value", [
        "Host", "x-forwarded-for", "X-Real-IP", "X-FORWARDED-PROTO",
        "Connection", "Content-Length", "transfer-encoding",
    ])
    def test_headers_nginx_sets_or_frames_with_are_refused(self, value):
        with pytest.raises(AuthProxyHeaderError, match="choose another header"):
            auth_proxy.parse(value)


class TestGeneratedConfig:
    def test_unset_writes_no_directives(self):
        http, location = auth_proxy.nginx_configs(None, trusted_proxies.parse("172.30.0.2"))
        assert directives(http) == []
        assert directives(location) == []

    def test_header_passes_only_from_trusted_proxies(self):
        http, location = auth_proxy.nginx_configs("Remote-User", trusted_proxies.parse("172.30.0.2, fd00::/64"))
        assert directives(http) == [
            "geo $realip_remote_addr $openmtg_from_trusted_proxy {",
            "default 0;",
            "172.30.0.2/32 1;",
            "fd00::/64 1;",
            "}",
            "map $openmtg_from_trusted_proxy $openmtg_auth_proxy_user {",
            "1 $http_remote_user;",
            'default "";',
            "}",
        ]
        assert directives(location) == ["proxy_set_header Remote-User $openmtg_auth_proxy_user;"]

    def test_header_without_trusted_proxies_is_always_removed(self):
        http, location = auth_proxy.nginx_configs("Remote-User", [])
        assert directives(http) == []
        assert directives(location) == ['proxy_set_header Remote-User "";']


class TestStartupScript:
    def _run(self, tmp_path, header, proxies):
        env = {k: v for k, v in os.environ.items() if k not in ("AUTH_PROXY_HEADER", "TRUSTED_PROXIES")}
        if header is not None:
            env["AUTH_PROXY_HEADER"] = header
        if proxies is not None:
            env["TRUSTED_PROXIES"] = proxies
        return subprocess.run([sys.executable, str(SCRIPT), str(tmp_path / "openmtg")], env=env,
                              capture_output=True, text=True, timeout=30)

    def test_unset_writes_empty_includes_quietly(self, tmp_path):
        result = self._run(tmp_path, None, "172.30.0.2")
        assert result.returncode == 0
        assert result.stderr == ""
        assert directives((tmp_path / "openmtg" / auth_proxy.HTTP_INCLUDE).read_text()) == []
        assert directives((tmp_path / "openmtg" / auth_proxy.LOCATION_INCLUDE).read_text()) == []

    def test_trusted_proxy_is_announced(self, tmp_path):
        result = self._run(tmp_path, "Remote-User", "172.30.0.2")
        assert result.returncode == 0
        assert "Remote-User" in result.stderr and "172.30.0.2" in result.stderr
        assert "WARNING" not in result.stderr
        assert "$http_remote_user" in (tmp_path / "openmtg" / auth_proxy.HTTP_INCLUDE).read_text()

    def test_no_trusted_proxies_warns_and_removes_the_header(self, tmp_path):
        result = self._run(tmp_path, "Remote-User", None)
        assert result.returncode == 0
        assert "WARNING: AUTH_PROXY_HEADER" in result.stderr
        assert "TRUSTED_PROXIES" in result.stderr
        location = (tmp_path / "openmtg" / auth_proxy.LOCATION_INCLUDE).read_text()
        assert directives(location) == ['proxy_set_header Remote-User "";']

    @pytest.mark.parametrize("header, proxies, message", [
        ("Remote_User", "172.30.0.2", "ERROR: AUTH_PROXY_HEADER"),
        ("Remote-User", "0.0.0.0/0", "ERROR: TRUSTED_PROXIES"),
    ])
    def test_invalid_settings_refuse_to_start_and_write_nothing(self, tmp_path, header, proxies, message):
        result = self._run(tmp_path, header, proxies)
        assert result.returncode == 1
        assert message in result.stderr
        assert not (tmp_path / "openmtg").exists()


class TestContainerWiring:
    """The files that apply the setting in the container agree with auth_proxy.py."""

    def test_nginx_includes_the_http_level_file_outside_the_server(self):
        conf = (REPO / "nginx.conf").read_text()
        include = f"include {auth_proxy.NGINX_DIR}/{auth_proxy.HTTP_INCLUDE};"
        assert include in conf
        assert conf.index(include) < conf.index("server {")

    def test_every_proxied_location_sets_the_header(self):
        conf = (REPO / "nginx.conf").read_text()
        blocks = re.findall(r"location[^{]*\{([^}]*)\}", conf)
        proxied = [b for b in blocks if "proxy_pass" in b]
        assert proxied, "no proxied locations found"
        for block in proxied:
            assert f"include {auth_proxy.NGINX_DIR}/{auth_proxy.LOCATION_INCLUDE};" in block

    def test_image_has_empty_defaults_for_both_files(self):
        dockerfile = (REPO / "Dockerfile").read_text()
        assert auth_proxy.HTTP_INCLUDE in dockerfile
        assert auth_proxy.LOCATION_INCLUDE in dockerfile

    @pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.sqlite.yml"])
    def test_compose_files_pass_the_setting(self, compose):
        assert "AUTH_PROXY_HEADER: ${AUTH_PROXY_HEADER:-}" in (REPO / compose).read_text()

    def test_env_example_lists_the_setting(self):
        assert "\nAUTH_PROXY_HEADER=\n" in (REPO / ".env.example").read_text()

    def test_entrypoint_applies_the_setting_before_starting(self):
        script = (REPO / "entrypoint.sh").read_text()
        apply = f"python auth_proxy.py {auth_proxy.NGINX_DIR}"
        assert apply in script
        assert script.index(apply) < script.index("exec /usr/bin/supervisord")
