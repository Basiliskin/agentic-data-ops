"""A small shop API on a local port that the YAML-manifest connector reads.

GET /customers?page=<n>&per_page=<size> answers pages of customers (PAGE_SIZE unless
per_page is given) as {"data": [...], "next_page": n}
and only with the Bearer token it was started with. A test can serve amount as text, add a
customer whose id repeats, serve ids as text with one that is no number, or stop the server.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit

PAGE_SIZE = 2
TEXT_ID = "A-9"
CUSTOMERS = tuple(
    {
        "id": number,
        "name": name,
        "amount": number * 10,
        "address": {"city": city},
        "note": f"write to {name.lower()}@example.com",
    }
    for number, (name, city) in enumerate(
        [("Ada", "Haifa"), ("Bo", "Lyon"), ("Cy", "Oslo"), ("Di", "Kyiv"), ("Ed", "Lima")], 1
    )
)


@dataclass
class ShopApi:
    token: str
    amount_as_text: bool = False
    duplicate_id: bool = False
    ids_as_text: bool = False

    def customers(self) -> list[dict[str, Any]]:
        rows = [dict(row) for row in CUSTOMERS]
        if self.duplicate_id:
            rows.append({**rows[0], "name": "Ada again"})
        if self.ids_as_text:
            rows = [{**row, "id": str(row["id"])} for row in rows]
            rows.append({**rows[0], "id": TEXT_ID, "name": "Al"})
        if self.amount_as_text:
            rows = [{**row, "amount": f"{row['amount']} EUR"} for row in rows]
        return rows

    def page(self, number: int, size: int = PAGE_SIZE) -> dict[str, Any]:
        rows = self.customers()
        start = (number - 1) * size
        has_more = start + size < len(rows)
        return {
            "data": rows[start : start + size],
            "next_page": number + 1 if has_more else None,
        }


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
                self._reply(200, api.page(page, size))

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
