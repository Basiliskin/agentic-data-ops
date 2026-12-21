"""A small shop API on a local port that the YAML-manifest connector reads.

GET /customers?page=<n>&per_page=<size>&updated_since=<time> answers pages of the customers
updated at or after that time (PAGE_SIZE unless per_page is given) as
{"data": [...], "next_page": n} and only with the Bearer token it was started with. Every
request is kept, and `last_read` tells what the last read asked for and got. A test can add or
update a customer, serve amount as text, add a customer whose id repeats, serve ids as text with
one that is no number, or stop the server.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit

PAGE_SIZE = 2
TEXT_ID = "A-9"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
CUSTOMERS = tuple(
    {
        "id": number,
        "name": name,
        "amount": number * 10,
        "address": {"city": city},
        "note": f"write to {name.lower()}@example.com",
        "updated_at": f"2026-01-0{number}T08:00:00Z",
    }
    for number, (name, city) in enumerate(
        [("Ada", "Haifa"), ("Bo", "Lyon"), ("Cy", "Oslo"), ("Di", "Kyiv"), ("Ed", "Lima")], 1
    )
)


@dataclass(frozen=True)
class CustomersRequest:
    page: int
    updated_since: str | None
    ids: tuple[Any, ...]


@dataclass(frozen=True)
class Read:
    """One pass over every page: what it asked from and the ids it got."""

    since: frozenset[str | None]
    ids: list[Any]


@dataclass
class ShopApi:
    token: str
    amount_as_text: bool = False
    duplicate_id: bool = False
    ids_as_text: bool = False
    changed: dict[int, dict[str, Any]] = field(default_factory=dict)
    requests: list[CustomersRequest] = field(default_factory=list)

    def upsert(self, number: int, name: str) -> str:
        """Adds customer `number`, or renames it, updated now; returns its updated_at."""
        updated_at = datetime.now(UTC).strftime(TIME_FORMAT)
        known = {row["id"]: row for row in CUSTOMERS} | self.changed
        new = {"id": number, "amount": number * 10, "address": None, "note": None}
        self.changed[number] = {**known.get(number, new), "name": name, "updated_at": updated_at}
        return updated_at

    def last_read(self) -> Read:
        """The last pass from page 1 since the previous call; the connector's check, which reads
        only page 1, comes before the read in a run, so it is never the last pass."""
        starts = [index for index, request in enumerate(self.requests) if request.page == 1]
        last = self.requests[starts[-1] :] if starts else []
        self.requests.clear()
        return Read(
            frozenset(request.updated_since for request in last),
            [number for request in last for number in request.ids],
        )

    def customers(self) -> list[dict[str, Any]]:
        current = {row["id"]: dict(row) for row in CUSTOMERS} | self.changed
        rows = [dict(row) for row in current.values()]
        if self.duplicate_id:
            rows.append({**rows[0], "name": "Ada again"})
        if self.ids_as_text:
            rows = [{**row, "id": str(row["id"])} for row in rows]
            rows.append({**rows[0], "id": TEXT_ID, "name": "Al"})
        if self.amount_as_text:
            rows = [{**row, "amount": f"{row['amount']} EUR"} for row in rows]
        return rows

    def page(
        self, number: int, size: int = PAGE_SIZE, updated_since: str | None = None
    ) -> dict[str, Any]:
        rows = [
            row
            for row in self.customers()
            if updated_since is None or row["updated_at"] >= updated_since
        ]
        start = (number - 1) * size
        has_more = start + size < len(rows)
        served = rows[start : start + size]
        ids = tuple(row["id"] for row in served)
        self.requests.append(CustomersRequest(number, updated_since, ids))
        return {"data": served, "next_page": number + 1 if has_more else None}


def _handler(api: ShopApi) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if self.headers.get("Authorization") != f"Bearer {api.token}":
                self._reply(401, {"error": "unauthorized"})
            elif url.path != "/customers":
                self._reply(404, {"error": "not found"})
            else:
                query = parse_qs(url.query)
                page = int(query.get("page", ["1"])[0])
                size = int(query.get("per_page", [str(PAGE_SIZE)])[0])
                since = query.get("updated_since", [None])[0]
                self._reply(200, api.page(page, size, since))

        def _reply(self, status: int, body: dict[str, Any]) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Handler


@dataclass
class RunningShopApi:
    api: ShopApi
    server: ThreadingHTTPServer
    thread: Thread

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        if self.thread.is_alive():
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()


@contextmanager
def running_shop_api(token: str) -> Iterator[RunningShopApi]:
    api = ShopApi(token)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(api))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    running = RunningShopApi(api, server, thread)
    try:
        yield running
    finally:
        running.stop()
