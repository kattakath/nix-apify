"""my_actor/fetch.py, offline: every redirect hop is checked, a non-public address is never requested, a
body and a request are bounded, and only HTML is read (httpx2.MockTransport; no network, no DNS)."""

import asyncio

import httpx2
import pytest

from my_actor import fetch

PUBLIC = "93.184.215.14"  # a global address (TEST-NET ranges are not global)
HTML = {"content-type": "text/html; charset=utf-8"}


async def public(host, port):
    return [PUBLIC]


def run(handler, url="https://example.invalid/start", resolver=public):
    seen = []

    def recorded(request):
        # the URL the fetch meant: the request itself goes to the checked address, with the name in Host
        seen.append(str(request.url.copy_with(netloc=request.headers["host"].encode("ascii"))))
        return handler(request)

    async def go():
        async with fetch.make_client(httpx2.MockTransport(recorded)) as client:
            return await fetch.fetch_page(client, url, resolver)

    return asyncio.run(go()), seen


def test_a_plain_html_page_is_read():
    page, seen = run(lambda r: httpx2.Response(200, headers=HTML, content=b"<h1>Widgets</h1>"))
    assert (page.status, page.text, page.final_url) == (
        200,
        "<h1>Widgets</h1>",
        "https://example.invalid/start",
    )
    assert seen == ["https://example.invalid/start"]


def test_the_request_connects_to_the_checked_address_not_a_second_lookup():
    sent = []
    answers = iter([[PUBLIC], ["127.0.0.1"]])  # a rebinding resolver: public at the check, loopback after

    async def rebinding(host, port):
        return next(answers)

    def handler(request):
        sent.append((request.url.host, request.headers["host"], request.extensions.get("sni_hostname")))
        return httpx2.Response(200, headers=HTML, content=b"<p>ok</p>")

    page, _ = run(handler, url="https://example.invalid:8443/start", resolver=rebinding)
    assert page.text == "<p>ok</p>" and page.final_url == "https://example.invalid:8443/start"
    assert sent == [(PUBLIC, "example.invalid:8443", "example.invalid")]


def test_a_pinned_request_never_reuses_a_connection_or_carries_a_cookie():
    sent = []

    def handler(request):
        sent.append((request.headers.get("connection"), request.headers.get("cookie")))
        if request.url.path == "/start":
            headers = {"location": "https://other.example.invalid/end", "set-cookie": "s=1; Path=/"}
            return httpx2.Response(302, headers=headers)
        return httpx2.Response(200, headers=HTML, content=b"<p>end</p>")

    page, _ = run(handler)  # both names resolve to the same PUBLIC address
    assert page.text == "<p>end</p>"
    assert sent == [("close", None), ("close", None)]


def test_an_ip_literal_url_is_sent_without_a_server_name():
    sent = []

    def handler(request):
        sent.append((request.url.host, request.extensions.get("sni_hostname")))
        return httpx2.Response(200, headers=HTML, content=b"x")

    run(handler, url=f"http://{PUBLIC}/start")
    assert sent == [(PUBLIC, None)]


def test_redirects_are_followed_by_hand_and_each_hop_is_checked():
    checked = []

    async def resolver(host, port):
        checked.append(host)
        return [PUBLIC]

    def handler(request):
        if request.url.path == "/start":
            return httpx2.Response(302, headers={"location": "https://other.example.invalid/end"})
        return httpx2.Response(200, headers=HTML, content=b"<h2>end</h2>")

    page, seen = run(handler, resolver=resolver)
    assert page.text == "<h2>end</h2>" and page.final_url == "https://other.example.invalid/end"
    assert checked == ["example.invalid", "other.example.invalid"] and len(seen) == 2


@pytest.mark.parametrize(
    "location",
    ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1/", "http://[::1]/", "http://10.0.0.1/"],
)
def test_a_redirect_to_a_non_public_address_is_never_requested(location):
    def handler(request):
        if request.url.path == "/start":
            return httpx2.Response(301, headers={"location": location})
        raise AssertionError(f"requested {request.url}")

    page, seen = run(handler)
    assert page.text is None and "non-public address" in page.error
    assert seen == ["https://example.invalid/start"]


def test_a_start_host_resolving_to_a_private_address_is_refused():
    async def private(host, port):
        return [PUBLIC, "192.168.1.10"]

    page, seen = run(lambda r: httpx2.Response(200, headers=HTML, content=b"x"), resolver=private)
    assert page.status == 0 and "192.168.1.10" in page.error and seen == []


def test_a_non_http_scheme_is_refused():
    page, seen = run(lambda r: httpx2.Response(200), url="file:///etc/passwd")
    assert "not an http(s) URL" in page.error and seen == []


def test_too_many_redirects_stop():
    page, seen = run(lambda r: httpx2.Response(302, headers={"location": "/start"}))
    assert "too many redirects" in page.error and len(seen) == fetch.MAX_HOPS + 1


def test_a_body_over_the_size_bound_is_refused(monkeypatch):
    monkeypatch.setattr(fetch, "MAX_PAGE_BYTES", 10)
    page, _ = run(lambda r: httpx2.Response(200, headers=HTML, content=b"<p>" + b"x" * 50 + b"</p>"))
    assert page.text is None and "larger than 10 bytes" in page.error


def test_a_request_over_the_deadline_is_abandoned(monkeypatch):
    monkeypatch.setattr(fetch, "REQUEST_DEADLINE_S", 0.05)

    class Slow(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b"<p>"
            await asyncio.sleep(5)
            yield b"</p>"

    page, _ = run(lambda r: httpx2.Response(200, headers=HTML, stream=Slow()))
    assert page.text is None and "no complete response within" in page.error


def test_a_non_html_response_is_refused_unread():
    page, _ = run(
        lambda r: httpx2.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")
    )
    assert page.text is None and page.error == "not HTML: application/pdf"


def test_an_http_error_is_a_page_error():
    page, _ = run(lambda r: httpx2.Response(404, headers=HTML))
    assert (page.status, page.error) == (404, "HTTP 404")
