"""A stand-in Airbyte connector: `<python> fake_connector.py <verb> --config <file> [...]`.

The config's `mode` picks the behaviour; `pid_file`, when set, receives the process id first.
With `streams` ({name: {"schema": <JSON Schema>, "records": [...]}}) discover lists those streams
and read emits the wanted stream's records, or exits 3 after printing the `api_key` when
`read_mode` is "crash", and discover when `discover_mode` is "crash".
"""

import json
import os
import subprocess
import sys
import time

STREAM = {"name": "users", "json_schema": {}, "supported_sync_modes": ["full_refresh"]}


def emit(message: dict) -> None:
    print(json.dumps(message), flush=True)


def log(text: str) -> None:
    emit({"type": "LOG", "log": {"level": "INFO", "message": text}})


def record(stream: str, data: dict) -> None:
    emit({"type": "RECORD", "record": {"stream": stream, "data": data, "emitted_at": 0}})


def main() -> int:
    verb = sys.argv[1]
    config = json.loads(open(sys.argv[sys.argv.index("--config") + 1]).read())
    mode = config.get("mode", "ok")
    if "pid_file" in config:
        with open(config["pid_file"], "w") as handle:
            handle.write(str(os.getpid()))
    if mode == "hang":
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        time.sleep(600)
    if mode == "crash":
        return 3
    if mode == "not-json":
        print("Starting connector...", flush=True)
        return 0
    if mode == "silent":
        return 0
    if mode == "echo-secret":
        secret = config["api_key"]
        print(f"auth failed for {secret}", file=sys.stderr, flush=True)
        log(f"using key {secret}")
        emit(
            {
                "type": "TRACE",
                "trace": {
                    "type": "ERROR",
                    "emitted_at": 0,
                    "error": {"message": f"bad key {secret}", "stack_trace": secret},
                },
            }
        )
        return 1
    if "streams" in config:
        return catalog_streams(verb, config)
    log("starting")
    emit({"type": "TRACE", "trace": {"type": "STREAM_STATUS", "emitted_at": 0}})
    if verb == "check":
        status = "FAILED" if mode == "refused" else "SUCCEEDED"
        emit({"type": "CONNECTION_STATUS", "connectionStatus": {"status": status}})
    elif verb == "discover":
        emit({"type": "CATALOG", "catalog": {"streams": [STREAM]}})
    else:
        catalog = json.loads(open(sys.argv[sys.argv.index("--catalog") + 1]).read())
        wanted = catalog["streams"][0]["stream"]["name"]
        record(wanted, {"id": 1})
        if mode == "slow-read":
            time.sleep(600)
        record("other", {"id": 99})
        emit({"type": "STATE", "state": {"type": "STREAM", "stream": {}}})
        emit({"type": "RECORD", "record": {"stream": wanted, "emitted_at": 0}})
        record(wanted, {"id": 2})
    return 0


def catalog_streams(verb: str, config: dict) -> int:
    streams = config["streams"]
    if verb == "check":
        emit({"type": "CONNECTION_STATUS", "connectionStatus": {"status": "SUCCEEDED"}})
    elif verb == "discover" and config.get("discover_mode") == "crash":
        return 3
    elif verb == "discover":
        listed = [
            {
                "name": name,
                "json_schema": stream["schema"],
                "supported_sync_modes": ["full_refresh"],
            }
            for name, stream in streams.items()
        ]
        emit({"type": "CATALOG", "catalog": {"streams": listed}})
    elif config.get("read_mode") == "crash":
        print(f"crashed reading with {config.get('api_key')}", file=sys.stderr, flush=True)
        return 3
    else:
        catalog = json.loads(open(sys.argv[sys.argv.index("--catalog") + 1]).read())
        wanted = catalog["streams"][0]["stream"]["name"]
        for data in streams[wanted]["records"]:
            record(wanted, data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
