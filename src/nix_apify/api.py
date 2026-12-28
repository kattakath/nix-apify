"""Stdlib-only Apify REST client. Auth is the Authorization header ONLY; never a URL, never a message."""

from __future__ import annotations

import copy
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from nix_apify.compute import check_size
from nix_apify.errors import EXIT_FAILURE, EXIT_PRICING, EXIT_USAGE, HarnessError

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
        parts = urllib.parse.urlsplit(value)
        host, _port = parts.hostname, parts.port
    except ValueError:
        parts, host = None, None
    if parts is None or parts.scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
        raise HarnessError(EXIT_USAGE, f"{BASE_ENV} must be an http(s) URL on 127.0.0.1, localhost or ::1")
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every 3xx: urllib would forward the Authorization header to the new host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
_ERROR_TYPE = re.compile(r"[a-z0-9-]{1,64}")
_UNKNOWN = ": outcome unknown, check the Apify console before re-running"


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
        token = token.strip()
        if not token or any(ord(c) < 33 or ord(c) == 127 for c in token):
            raise HarnessError(EXIT_USAGE, "API token is empty or malformed")
        self._token = token
        self._base = base.rstrip("/")
        self._sleep = sleep
        self._timeout = timeout
        self._me: dict[str, Any] | None = None  # the token's user, read once per client (issue #3)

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
        safe = method != "POST"  # a POST may have been processed: retry only provably-unprocessed ones
        for attempt in range(ATTEMPTS + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with _OPENER.open(req, timeout=self._timeout + wait) as resp:
                    raw = resp.read()
                break
            except urllib.error.HTTPError as err:
                status, payload = err.code, err.read()
                err.close()
                retriable = status == 429 or (status >= 500 and safe)
                if retriable and attempt < ATTEMPTS:
                    self._sleep(0.5 * 2**attempt)
                    continue
                msg = _http_message(status, payload)
                if status >= 500 and not safe:
                    msg += _UNKNOWN
                # a 4xx (bar 408/429) was rejected before any run could start
                rejected = 400 <= status < 500 and status not in (408, 429)
                raise HarnessError(EXIT_FAILURE, msg, unprocessed=rejected, status=status) from None
            except (urllib.error.URLError, http.client.HTTPException, ValueError, OSError) as err:
                reason = getattr(err, "reason", err)
                refused = isinstance(reason, ConnectionRefusedError)
                if (safe or refused) and attempt < ATTEMPTS and not isinstance(err, ValueError):
                    self._sleep(0.5 * 2**attempt)
                    continue
                msg = f"Apify API unreachable ({type(reason).__name__})"
                raise HarnessError(
                    EXIT_FAILURE, msg + ("" if safe or refused else _UNKNOWN), unprocessed=refused
                ) from None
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

    def iter_builds(self, actor_id: str, page_size: int = 1000) -> Iterator[dict[str, Any]]:
        """An Actor's builds, newest first (`GET /acts/{id}/builds?desc=1`; docs.apify.com/api/v2/actors-builds-get
        names the path /actors/{id}/builds, /acts is the alias every other call here uses)."""
        offset = 0
        while True:
            data = self._data(
                "GET",
                f"/acts/{_quote(actor_id)}/builds",
                query={"desc": "1", "offset": str(offset), "limit": str(page_size)},
            )
            items = data.get("items")
            if not isinstance(items, list) or not items:
                return
            yield from (i for i in items if isinstance(i, dict))
            offset += len(items)
            total = data.get("total")
            if isinstance(total, int) and offset >= total:
                return

    def iter_runs_started(
        self, started_after: str, started_before: str, page_size: int = 1000
    ) -> Iterator[dict[str, Any]]:
        """The token user's runs that started in [started_after, started_before], both inclusive
        (`GET /actor-runs?startedAfter=&startedBefore=`, docs.apify.com/api/v2/actor-runs-get; ISO 8601 UTC)."""
        offset = 0
        while True:
            data = self._data(
                "GET",
                "/actor-runs",
                query={
                    "startedAfter": started_after,
                    "startedBefore": started_before,
                    "offset": str(offset),
                    "limit": str(page_size),
                },
            )
            items = data.get("items")
            if not isinstance(items, list) or not items:
                return
            yield from (i for i in items if isinstance(i, dict))
            offset += len(items)
            total = data.get("total")
            if isinstance(total, int) and offset >= total:
                return

    def me(self) -> dict[str, Any]:
        """The token's user (`GET /users/me`): its `id` is matched against an Actor's `userId`. Read once per
        client, so once per process for the CLI (one client per command); kept in memory only, never on
        disk. A failed read is not kept: the next call asks again. Callers get a copy.

        A 401/403 is a token whose scope cannot read the account: the owner check stays fail-closed (operator
        ruling 2026-12-21, review I1) and exits 4 naming the scope (issue #4), not 1."""
        if self._me is None:
            try:
                self._me = self._data("GET", "/users/me")
            except HarnessError as exc:
                if exc.status in (401, 403):
                    raise HarnessError(
                        EXIT_PRICING, "token cannot read /users/me (scope); the owner check needs it"
                    ) from None
                raise
        return copy.deepcopy(self._me)

    def start_run(
        self,
        actor_id: str,
        input: dict[str, Any],
        build: str,
        max_total_charge_usd: float | None = None,
        *,
        memory_mbytes: int | None = None,
        timeout_secs: int | None = None,
    ) -> dict[str, Any]:
        """Start a CAPPED run: pay-per-event sends `maxTotalChargeUsd`; compute sends `memory` and `timeout`
        (both). Anything else (no cap, half a compute cap, or both kinds) is refused before any request."""
        sized = memory_mbytes is not None and timeout_secs is not None
        priced = max_total_charge_usd is not None
        if priced == sized or (not sized and (memory_mbytes is not None or timeout_secs is not None)):
            raise HarnessError(  # refused before any request: provably no run (a caller may cancel)
                EXIT_USAGE,
                "a run needs exactly one cap: maxTotalChargeUsd, or memory and timeout",
                unprocessed=True,
            )
        if sized:  # never 0, negative, a bool or an off-size memory: the timeout is the only bound
            try:
                check_size(memory_mbytes, timeout_secs)
            except HarnessError as err:
                raise HarnessError(err.code, err.msg, unprocessed=True) from None
        query: dict[str, Any] = {"build": build}
        if priced:
            query["maxTotalChargeUsd"] = max_total_charge_usd
        else:
            query.update(memory=memory_mbytes, timeout=timeout_secs)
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
            if not page:  # clean=true may shorten a page mid-dataset; only an empty page ends it
                return
            yield from page
            offset += page_size


def _http_message(status: int, payload: bytes) -> str:
    etype = None
    try:
        err = json.loads(payload).get("error")
        if isinstance(err, dict) and isinstance(err.get("type"), str) and _ERROR_TYPE.fullmatch(err["type"]):
            etype = err["type"]
    except (ValueError, AttributeError):
        pass
    return f"Apify API HTTP {status}" + (f" ({etype})" if etype else "")
