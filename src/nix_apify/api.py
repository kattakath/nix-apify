"""Stdlib-only Apify REST client. Auth is the Authorization header ONLY; never a URL, never a message."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from nix_apify.errors import EXIT_FAILURE, EXIT_USAGE, HarnessError

DEFAULT_BASE = "https://api.apify.com/v2"
BASE_ENV = "NIX_APIFY_API_BASE"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_WAIT_S = 60  # documented waitForFinish maximum
ATTEMPTS = 3  # retries after the first try, on 429/5xx
TIMEOUT_S = 30.0


def api_base_from_env(environ: Mapping[str, str]) -> str:
    """Default base, or NIX_APIFY_API_BASE when its host is loopback (the token must never leave it)."""
    value = environ.get(BASE_ENV)
    if not value:
        return DEFAULT_BASE
    try:
        host = urllib.parse.urlsplit(value).hostname
    except ValueError:
        host = None
    if host not in LOOPBACK_HOSTS:
        raise HarnessError(EXIT_USAGE, f"{BASE_ENV} must point at 127.0.0.1, localhost or ::1")
    return value


def input_schema_of(build: dict[str, Any]) -> dict[str, Any]:
    """actorDefinition.input (object), else the deprecated JSON-string inputSchema."""
    definition = build.get("actorDefinition") or {}
    parsed = definition.get("input")
    if isinstance(parsed, dict):
        return parsed
    raw = build.get("inputSchema")
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
        except ValueError as exc:
            raise HarnessError(EXIT_FAILURE, "build inputSchema is not valid JSON") from exc
        if isinstance(loaded, dict):
            return loaded
    raise HarnessError(EXIT_FAILURE, "build carries no input schema")


def _quote(segment: str) -> str:
    return urllib.parse.quote(segment, safe="~")


class ApifyApi:
    def __init__(
        self,
        token: str,
        base: str = DEFAULT_BASE,
        *,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = TIMEOUT_S,
    ) -> None:
        self._token = token
        self._base = base.rstrip("/")
        self._sleep = sleep
        self._timeout = timeout

    # --- transport -------------------------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        body: Any = None,
        *,
        wait: float = 0.0,
    ) -> Any:
        url = self._base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(ATTEMPTS + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self._timeout + wait) as resp:  # noqa: S310
                    raw = resp.read()
                break
            except urllib.error.HTTPError as err:
                status, payload = err.code, err.read()
                err.close()
                if (status == 429 or status >= 500) and attempt < ATTEMPTS:
                    self._sleep(0.5 * 2**attempt)
                    continue
                raise HarnessError(EXIT_FAILURE, _http_message(status, payload)) from None
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                if attempt < ATTEMPTS:
                    self._sleep(0.5 * 2**attempt)
                    continue
                reason = type(getattr(err, "reason", err)).__name__
                raise HarnessError(EXIT_FAILURE, f"Apify API unreachable ({reason})") from None
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            raise HarnessError(EXIT_FAILURE, "Apify API returned a non-JSON body") from None

    def _data(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        out = self._request(*args, **kwargs)
        if not isinstance(out, dict) or not isinstance(out.get("data"), dict):
            raise HarnessError(EXIT_FAILURE, "Apify API response lacks a data object")
        return out["data"]

    # --- endpoints -------------------------------------------------------------------------
    def actor(self, full_name: str) -> dict[str, Any]:
        return self._data("GET", f"/acts/{_quote(full_name.replace('/', '~'))}")

    def build(self, build_id: str) -> dict[str, Any]:
        return self._data("GET", f"/actor-builds/{_quote(build_id)}")

    def start_run(
        self, actor_id: str, input: dict[str, Any], build: str, max_total_charge_usd: float
    ) -> dict[str, Any]:
        query = {"build": build, "maxTotalChargeUsd": max_total_charge_usd}
        return self._data("POST", f"/acts/{_quote(actor_id.replace('/', '~'))}/runs", query, input)

    def get_run(self, run_id: str, wait_s: int = MAX_WAIT_S) -> dict[str, Any]:
        wait = max(0, min(int(wait_s), MAX_WAIT_S))
        return self._data("GET", f"/actor-runs/{_quote(run_id)}", {"waitForFinish": wait}, wait=float(wait))

    def dataset_items(self, dataset_id: str, offset: int, limit: int) -> list[dict[str, Any]]:
        query = {"clean": "true", "format": "json", "offset": offset, "limit": limit}
        out = self._request("GET", f"/datasets/{_quote(dataset_id)}/items", query)
        if not isinstance(out, list):
            raise HarnessError(EXIT_FAILURE, "Apify dataset response is not a JSON array")
        return out

    def iter_dataset_items(self, dataset_id: str, page_size: int = 1000) -> Iterator[dict[str, Any]]:
        offset = 0
        while True:
            page = self.dataset_items(dataset_id, offset, page_size)
            yield from page
            if len(page) < page_size:
                return
            offset += page_size


def _http_message(status: int, payload: bytes) -> str:
    etype = None
    try:
        err = json.loads(payload).get("error")
        if isinstance(err, dict) and isinstance(err.get("type"), str):
            etype = err["type"]
    except (ValueError, AttributeError):
        pass
    return f"Apify API HTTP {status}" + (f" ({etype})" if etype else "")
