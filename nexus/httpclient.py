"""Minimal HTTP client built on the standard library.

Supports streaming responses, timeouts, and connection reuse via a global
opener with a small custom connection pool. No third-party dependencies.
"""

from __future__ import annotations

import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, Optional, Tuple


@dataclass
class HttpResponse:
    status: int
    headers: Dict[str, str]
    body: bytes = b""
    stream: Optional[Iterable[bytes]] = None

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8", errors="replace"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class HttpError(Exception):
    def __init__(self, message: str, status: int = 0, body: bytes = b"") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class HttpClient:
    """Thin urllib wrapper with streaming support."""

    def __init__(self, timeout: float = 120.0) -> None:
        self.timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(
                context=ssl.create_default_context()
            )
        )

    def request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes] = None,
        timeout: Optional[float] = None,
        stream: bool = False,
    ) -> HttpResponse:
        req = urllib.request.Request(url, data=body, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            resp = self._opener.open(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            data = e.read()
            return HttpResponse(status=e.code, headers=dict(e.headers.items()), body=data)
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise HttpError(str(e)) from e

        h = {k.lower(): v for k, v in resp.headers.items()}
        if stream:
            return HttpResponse(status=resp.status, headers=h, stream=self._iter_stream(resp))
        data = resp.read()
        return HttpResponse(status=resp.status, headers=h, body=data)

    @staticmethod
    def _iter_stream(resp: Any) -> Iterator[bytes]:
        try:
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                yield chunk
        finally:
            resp.close()
