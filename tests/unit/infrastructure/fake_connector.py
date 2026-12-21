"""A stand-in Airbyte connector: `<python> fake_connector.py <verb> --config <file> [...]`.

The config's `mode` picks the behaviour; `pid_file`, when set, receives the process id first.
With `streams` ({name: {"schema": <JSON Schema>, "records": [...]}}) discover lists those streams
and read emits the wanted stream's records, or exits 3 after printing the `api_key` and the state
it was given when `read_mode` is "crash", or after every record and STATE when it is
"crash-late", and discover when `discover_mode` is "crash". A stream's `catalog` adds its fields
(supported_sync_modes, source_defined_primary_key, default_cursor_field) to the discovered stream.
`seen_file` receives the read's arguments, catalog and state. After each record, read emits one
STATE message of `state_kind` (see `state_message`) whose position is that record's number.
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
                **stream.get("catalog", {}),
            }
            for name, stream in streams.items()
        ]
        emit({"type": "CATALOG", "catalog": {"streams": listed}})
    else:
        catalog = json.loads(open(sys.argv[sys.argv.index("--catalog") + 1]).read())
        given = sys.argv[sys.argv.index("--state") + 1] if "--state" in sys.argv else None
        state = json.loads(open(given).read()) if given else None
        if "seen_file" in config:
            seen = {"argv": sys.argv[1:], "catalog": catalog, "state": state}
            with open(config["seen_file"], "w") as handle:
                json.dump(seen, handle)
        if config.get("read_mode") == "crash":
            print(f"crashed reading with {config.get('api_key')} {state}", file=sys.stderr)
            return 3
        wanted = catalog["streams"][0]["stream"]
        for number, data in enumerate(streams[wanted["name"]]["records"], start=1):
            record(wanted["name"], data)
            message = state_message(config.get("state_kind"), wanted, number)
            if message is not None:
                emit({"type": "STATE", "state": message})
        if config.get("read_mode") == "crash-late":
            return 3
    return 0


def state_message(kind: str | None, stream: dict, number: int) -> dict | None:
    moment = f"2026-01-0{number}T00:00:00Z"
    stream_states = {
        "datetime": {"updated_at": moment},
        "date": {"day": moment[:10]},
        "number": {"id": number},
        "multi-key": {"updated_at": moment, "id": number},
        "nested": {"cursor": {"updated_at": moment}},
    }
    descriptor = {"name": stream["name"]}
    if "namespace" in stream:
        descriptor["namespace"] = stream["namespace"]
    if kind in stream_states:
        per_stream = {"stream_descriptor": descriptor, "stream_state": stream_states[kind]}
        return {"type": "STREAM", "stream": per_stream}
    if kind == "foreign":
        other = {"stream_descriptor": {"name": "other"}, "stream_state": {"id": number}}
        return {"type": "STREAM", "stream": other}
    if kind == "global":
        streams = [{"stream_descriptor": descriptor, "stream_state": {"id": number}}]
        shared = {"shared_state": {"lsn": number}, "stream_states": streams}
        return {"type": "GLOBAL", "global": shared}
    if kind == "legacy":
        return {"type": "LEGACY", "data": {stream["name"]: {"id": number}}}
    if kind == "untyped-legacy":
        return {"data": {stream["name"]: {"id": number}}}
    return None


if __name__ == "__main__":
    sys.exit(main())
