"""One strict web-address check for everything in the customer report that decides "is this link safe to show"
(security audit 2026-11-27, finding 1).

`urllib.parse.urlsplit` and a browser disagree on `\\` and `@`: `https://evil.example\\@customer.example/x` has the host
`customer.example` for urlsplit and the host `evil.example` for a mail client. So an address passes only when its text
is plain ASCII with no `\\`, the scheme is http or https, the authority holds nothing but the host and an optional
port (no `@`, no `%`), and the host is a normal dotted name. Anything else has no host here.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

PRINTABLE_ASCII = re.compile(r"[\x21-\x7e]+")
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def strict_host(url) -> str | None:
    """The lowercase host of `url`, or None when the address is not a plain http(s) address."""
    if not isinstance(url, str) or not PRINTABLE_ASCII.fullmatch(url) or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    netloc = parts.netloc
    if parts.scheme.lower() not in ("http", "https") or any(c in netloc for c in "@%\\"):
        return None
    host = parts.hostname
    if not host or not HOST.fullmatch(host):
        return None
    return host if netloc.lower() == (host if port is None else f"{host}:{port}") else None


def bare_host(token: str) -> str | None:
    """The host of an address written without a scheme (`name.example/path`), under the same rules."""
    return strict_host("http://" + token) if isinstance(token, str) and "://" not in token else strict_host(token)


def email_host(address: str) -> str | None:
    """The host of one plain `local@host` address (ASCII, one `@`, a normal dotted host), without `www.`; None
    otherwise."""
    if not isinstance(address, str) or address.count("@") != 1 or not PRINTABLE_ASCII.fullmatch(address):
        return None
    local, host = address.split("@")
    host = host.lower().removeprefix("www.")
    return host if local and HOST.fullmatch(host) else None


def site_host(site) -> str:
    """The customer's own host (no `www.`) from the configured site address; '' when it is not a plain address."""
    return (strict_host(site) or "").removeprefix("www.")


def is_own(url, site) -> bool:
    """True when `url` is a plain address on the customer's own host."""
    host = (strict_host(url) or "").removeprefix("www.")
    return bool(host) and host == site_host(site)
