"""AUTH_PROXY_HEADER: the header an authenticating reverse proxy uses to name the signed-in user.

The backend signs in whoever this header names (security.py), so the header must come only from
your reverse proxy. nginx passes it to the backend only when the request arrived from an address
in TRUSTED_PROXIES. It checks the address that connected ($realip_remote_addr), not the client
address taken from X-Forwarded-For, because a client chooses what X-Forwarded-For says. From any
other sender nginx replaces the header with an empty value, which removes it.

With AUTH_PROXY_HEADER set and TRUSTED_PROXIES empty, nginx removes the header from every request
and OpenMTG logs a warning at start: nobody can sign in through the proxy, but nobody can forge
a sign-in either. Token login works either way.

entrypoint.sh runs this at container start, after trusted_proxies.py has checked TRUSTED_PROXIES:

    python auth_proxy.py /etc/nginx/openmtg

It refuses to start on an invalid value and writes two nginx includes: one at http level that
decides whether the sender is trusted, and one inside each proxied location that sets the header.
The header name is part of the proxy_set_header directive, which cannot take it from a variable,
so the location include has to be generated too.
"""
import os
import re
import sys

import trusted_proxies
from trusted_proxies import Network, TrustedProxiesError

NGINX_DIR = "/etc/nginx/openmtg"
HTTP_INCLUDE = "auth_proxy_http.conf"
LOCATION_INCLUDE = "auth_proxy_location.conf"

_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]+$")
# nginx.conf sets the first three itself, and a second proxy_set_header for one of them would
# let a trusted proxy's value replace the address nginx decided on. The rest describe how the
# request to the backend is framed; nginx manages them and passing a client's value would let
# it split or truncate the request.
_RESERVED = frozenset({
    "host", "x-forwarded-for", "x-real-ip",
    "x-forwarded-proto", "connection", "content-length", "transfer-encoding",
})
_HEADER = "# Written at container start from AUTH_PROXY_HEADER and TRUSTED_PROXIES by entrypoint.sh. Do not edit."


class AuthProxyHeaderError(ValueError):
    """AUTH_PROXY_HEADER is not a usable header name; the message says why."""


def parse(value: str | None) -> str | None:
    """The header name in an AUTH_PROXY_HEADER value, or None when it is unset."""
    name = (value or "").strip()
    if not name:
        return None
    # nginx ignores client headers whose names contain underscores, so such a name would never
    # reach the backend from the proxy either.
    if not _HEADER_NAME.match(name):
        raise AuthProxyHeaderError(
            f"AUTH_PROXY_HEADER {name!r} is not a header name nginx can pass on: use only letters, "
            "digits, and hyphens, e.g. AUTH_PROXY_HEADER=Remote-User.")
    if name.lower() in _RESERVED:
        raise AuthProxyHeaderError(
            f"AUTH_PROXY_HEADER {name!r} is a header nginx sets or uses to frame the request: "
            "choose another header, e.g. AUTH_PROXY_HEADER=Remote-User.")
    return name


def header_variable(name: str) -> str:
    """The nginx variable that holds the request's value of this header."""
    return "$http_" + name.lower().replace("-", "_")


def nginx_configs(name: str | None, networks: list[Network]) -> tuple[str, str]:
    """The http-level include and the location-level include, in that order."""
    if name is None:
        note = "# AUTH_PROXY_HEADER is unset: no header signs anyone in."
        return f"{_HEADER}\n{note}\n", f"{_HEADER}\n{note}\n"
    if not networks:
        note = f"# TRUSTED_PROXIES is empty: {name} is removed from every request."
        return f"{_HEADER}\n{note}\n", f'{_HEADER}\n{note}\nproxy_set_header {name} "";\n'
    http = [
        _HEADER,
        "geo $realip_remote_addr $openmtg_from_trusted_proxy {",
        "    default 0;",
        *(f"    {n} 1;" for n in networks),
        "}",
        "map $openmtg_from_trusted_proxy $openmtg_auth_proxy_user {",
        f"    1 {header_variable(name)};",
        '    default "";',
        "}",
    ]
    location = [_HEADER, f"proxy_set_header {name} $openmtg_auth_proxy_user;"]
    return "\n".join(http) + "\n", "\n".join(location) + "\n"


def main(argv: list[str]) -> int:
    nginx_dir = argv[1] if len(argv) > 1 else NGINX_DIR
    try:
        name = parse(os.environ.get("AUTH_PROXY_HEADER"))
        networks = trusted_proxies.parse(os.environ.get("TRUSTED_PROXIES"))
    except (AuthProxyHeaderError, TrustedProxiesError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    http, location = nginx_configs(name, networks)
    os.makedirs(nginx_dir, exist_ok=True)
    with open(os.path.join(nginx_dir, HTTP_INCLUDE), "w") as f:
        f.write(http)
    with open(os.path.join(nginx_dir, LOCATION_INCLUDE), "w") as f:
        f.write(location)

    if name is not None and not networks:
        print(f"WARNING: AUTH_PROXY_HEADER is set but TRUSTED_PROXIES is empty, so the {name} header "
              "is removed from every request and nobody can sign in through your reverse proxy. "
              "Set TRUSTED_PROXIES to the address or network your reverse proxy connects from.",
              file=sys.stderr)
    elif name is not None:
        print(f"Trusting {name} only from: " + ", ".join(str(n) for n in networks), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
