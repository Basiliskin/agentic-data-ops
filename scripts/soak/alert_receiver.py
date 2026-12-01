"""Soak alert receiver: stands in for the Slack webhook on the Trial Machine.

Appends every POSTed body, with the UTC time it arrived, as one line of a JSONL file. It logs
only the time, path and size of each request, never the body, which may hold secrets.
"""

import argparse
import json
import sys
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def received(body: bytes) -> dict:
    record: dict = {"received_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    try:
        record["body"] = json.loads(body)
    except ValueError:
        record["raw"] = body.decode("utf-8", "replace")
    return record


def handler_for(out: Path) -> type[BaseHTTPRequestHandler]:
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            with out.open("a") as alerts:
                alerts.write(json.dumps(received(body)) + "\n")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            sys.stderr.write(f"received {self.path} {len(body)} bytes\n")

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Receiver


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    HTTPServer(("127.0.0.1", args.port), handler_for(args.out)).serve_forever()


if __name__ == "__main__":
    main()
