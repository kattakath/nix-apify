"""Threaded loopback stub of the Apify API for tests. Paths are relative to the /v2 base."""

from __future__ import annotations

import json
import threading
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Recorded:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]  # lower-cased names
    body: Any  # parsed JSON, or None when empty


@dataclass
class _Canned:
    status: int
    body: Any  # JSON value, or callable(Recorded) -> JSON value
    headers: dict[str, str] = field(default_factory=dict)


class StubApi:
    def __init__(self) -> None:
        self.requests: list[Recorded] = []
        self._routes: dict[tuple[str, str], list[_Canned]] = {}
        self._defaults: dict[tuple[str, str], _Canned] = {}  # served only when no route is registered
        self._lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # silence
                pass

            def _serve(self) -> None:
                parts = urllib.parse.urlsplit(self.path)
                path = urllib.parse.unquote(parts.path).removeprefix("/v2")
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                rec = Recorded(
                    self.command,
                    path,
                    dict(urllib.parse.parse_qsl(parts.query)),
                    {k.lower(): v for k, v in self.headers.items()},
                    json.loads(raw) if raw else None,
                )
                with stub._lock:
                    stub.requests.append(rec)
                    queue = stub._routes.get((self.command, path))
                    canned = (queue.pop(0) if len(queue) > 1 else queue[0]) if queue else None
                    canned = canned or stub._defaults.get((self.command, path))
                if canned is None:
                    canned = _Canned(404, {"error": {"type": "record-not-found", "message": "no stub"}})
                body = canned.body(rec) if callable(canned.body) else canned.body
                data = json.dumps(body).encode()
                self.send_response(canned.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in canned.headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _serve  # noqa: N815

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v2"

    def start(self) -> StubApi:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def register(
        self,
        method: str,
        path: str,
        body: Any,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Queue a response for (method, path). Repeated calls queue in order; the last one repeats.

        `body` may be a callable taking the Recorded request (e.g. to page by its query)."""
        with self._lock:
            self._routes.setdefault((method.upper(), path), []).append(_Canned(status, body, headers or {}))

    def default(self, method: str, path: str, body: Any, status: int = 200) -> None:
        """A fallback response for (method, path): any `register` for it takes precedence."""
        with self._lock:
            self._defaults[(method.upper(), path)] = _Canned(status, body)

    def calls(self, method: str, path: str) -> list[Recorded]:
        return [r for r in self.requests if r.method == method.upper() and r.path == path]


def fixture(name: str) -> Any:
    from pathlib import Path

    return json.loads((Path(__file__).parent / "fixtures" / "api" / name).read_text())
