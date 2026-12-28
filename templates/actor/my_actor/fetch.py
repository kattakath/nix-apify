"""Bounded fetching, SDK-free (nix-apify overlay): the address check, hand-followed redirects and bounded
reads. httpx2 (python-start's HTTP client, requirements.txt) is the only network library; the Apify SDK is
never imported here, so tests/ drive this with httpx2.MockTransport offline.

- Redirects are followed by hand, at most MAX_HOPS. EVERY hop (the start URL included) must be http(s) and
  must resolve only to public addresses (no loopback, private, link-local such as 169.254.169.254,
  reserved, multicast or unspecified) before it is requested, and the request connects to the address
  that was checked (pinned_request), never to a second lookup of the name: a DNS answer that changes
  between the check and the connect (rebinding) cannot reach a private address.
- Each request is streamed inside a REQUEST_DEADLINE_S deadline; a body stops at MAX_PAGE_BYTES (a larger
  page is refused, not truncated into a record); only HTML is read.

Not here (add them when the Actor crawls more than its start URL): robots.txt and a request-rate ceiling,
as kattakath/apify-structured-data's my_actor/polite.py does.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx2

USER_AGENT = "my-actor/0.1 (Apify Actor)"  # rename with the Actor
MAX_HOPS = 5
REQUEST_DEADLINE_S = 60.0
MAX_PAGE_BYTES = 5 * 1000 * 1000
HTML_TYPES = ("text/html", "application/xhtml+xml")
REDIRECTS = (301, 302, 303, 307, 308)

Resolver = Callable[[str, int], Awaitable[list[str]]]


async def resolve(host: str, port: int) -> list[str]:
    """Every address `host` resolves to (the system resolver, off the event loop)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast  # is_global excludes private, shared, reserved, link-local


class Refused(Exception):
    """A hop that must not be requested: its scheme or one of its addresses."""


async def check_target(url: str, resolver: Resolver) -> str:
    """Raise Refused unless `url` is http(s) and every address its host has is public; return the address
    to connect to (the first one checked), so the request cannot re-resolve to another (DNS rebinding)."""
    parsed = httpx2.URL(url)
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise Refused(f"refused: not an http(s) URL ({parsed.scheme or 'no'} scheme)")
    try:
        addresses = [str(ipaddress.ip_address(parsed.host))]
    except ValueError:
        try:
            addresses = await resolver(parsed.host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except OSError as e:
            raise Refused(f"fetch failed: cannot resolve {parsed.host} ({e})") from None
    bad = [a for a in addresses if not public_address(a)]
    if bad or not addresses:
        raise Refused(f"refused: {parsed.host} resolves to a non-public address ({', '.join(bad) or 'none'})")
    return addresses[0].split("%", 1)[0]


def pinned_request(client: httpx2.AsyncClient, url: str, address: str) -> httpx2.Request:
    """A GET of `url` sent to the checked `address`: the URL's host becomes the address, while the Host
    header and the TLS server name (SNI, and the certificate's hostname check: httpcore2 passes
    `sni_hostname` to the TLS handshake as `server_hostname`) stay the URL's own host.

    The client now sees only the address, so two things keyed by host are switched off:
    - `Connection: close`: httpcore2's pool reuses a connection by origin alone (scheme, host, port), so
      a kept-alive connection verified for one name would serve another name on the same address;
    - cookies: the jar would file them under the address (shared by every site on it), so it is emptied
      before each request and none is sent. A site that needs a cookie across redirects is not supported."""
    parsed = httpx2.URL(url)
    extensions = {}
    try:
        ipaddress.ip_address(parsed.host)
    except ValueError:
        extensions["sni_hostname"] = parsed.host
    client.cookies.clear()
    return client.build_request(
        "GET",
        parsed.copy_with(host=address),
        headers={"Host": parsed.netloc.decode("ascii"), "Connection": "close"},
        extensions=extensions,
    )


def make_client(transport: httpx2.AsyncBaseTransport | None = None) -> httpx2.AsyncClient:
    """The one HTTP client: NO automatic redirects (each hop is checked by hand), 30 s per phase."""
    return httpx2.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,
        timeout=httpx2.Timeout(30.0),
        transport=transport,
    )


@dataclass
class Page:
    """A fetch: `text` and `final_url` when the page may be extracted, else `status` (0: no response) and
    `error`."""

    status: int
    text: str | None = None
    final_url: str | None = None
    error: str | None = None


def _html(content_type: str) -> bool:
    return not content_type or content_type.split(";", 1)[0].strip().lower() in HTML_TYPES


async def _get(
    client: httpx2.AsyncClient, url: str, address: str
) -> tuple[int, str | None, str, bytes, bool, str | None]:
    """One GET to the checked address, streamed inside the deadline; the body is read only for a final HTML
    response."""
    async with asyncio.timeout(REQUEST_DEADLINE_S):
        r = await client.send(pinned_request(client, url, address), stream=True)
        try:
            ctype = r.headers.get("content-type", "")
            body, too_big = bytearray(), False
            if r.status_code not in REDIRECTS and r.status_code < 400 and _html(ctype):
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_PAGE_BYTES:
                        too_big = True
                        break
            return r.status_code, r.headers.get("location"), ctype, bytes(body), too_big, r.charset_encoding
        finally:
            await r.aclose()


async def fetch_page(client: httpx2.AsyncClient, url: str, resolver: Resolver = resolve) -> Page:
    """Fetch `url`, following at most MAX_HOPS redirects, each hop checked (see the module doc)."""
    target = url
    try:
        for hop in range(MAX_HOPS + 1):
            address = await check_target(target, resolver)
            status, location, ctype, body, too_big, charset = await _get(client, target, address)
            if status in REDIRECTS and location:
                if hop == MAX_HOPS:
                    return Page(status, error=f"too many redirects (more than {MAX_HOPS})")
                target = urljoin(target, location)
                continue
            if status in REDIRECTS:
                return Page(status, error="redirect without Location")
            if status >= 400:
                return Page(status, error=f"HTTP {status}")
            if not _html(ctype):
                return Page(status, error=f"not HTML: {ctype}")
            if too_big:
                return Page(status, error=f"page larger than {MAX_PAGE_BYTES} bytes (not extracted)")
            try:
                text = body.decode(charset or "utf-8", errors="replace")
            except LookupError:  # an unknown charset name
                text = body.decode("utf-8", errors="replace")
            return Page(status, text=text, final_url=target)
    except Refused as e:
        return Page(0, error=str(e))
    except TimeoutError:
        return Page(0, error=f"fetch failed: no complete response within {REQUEST_DEADLINE_S:g} s")
    except (httpx2.HTTPError, httpx2.InvalidURL) as e:
        return Page(0, error=f"fetch failed: {type(e).__name__}: {e}")
    raise AssertionError("unreachable")  # pragma: no cover
