"""A stand-in for FireBoard's side of the connection: it answers from a table, and remembers what it was sent."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2

FIXTURES = Path(__file__).parent / "fixtures"

# Placeholders only: this repository is public.
TOKEN = "marker-token-value-0123456789"
UUID = "00000000-0000-0000-0000-000000000001"
Answer = httpx2.Response | Exception | Callable[[httpx2.Request], Any]


def payload(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))["payload"]


class FakeCloud:
    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.answers: dict[str, Answer] = {}  # by path; "" answers every other path

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.answers.get(request.url.path, self.answers.get("", httpx2.Response(200, json={})))
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx2.Response):
            # A new one each time, since a response can be read only once.
            return httpx2.Response(answer.status_code, headers=answer.headers, content=answer.content)
        found = answer(request)
        return found if isinstance(found, httpx2.Response) else await found

    @property
    def sent(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.raw_path.decode()) for r in self.requests]

    @property
    def bodies(self) -> list[Any]:
        return [json.loads(r.content) if r.content else None for r in self.requests]
