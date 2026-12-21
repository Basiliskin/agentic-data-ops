"""A stand-in PyPI for Community Source tests: `pip install` places fake_connector.py as the
connector's script, and every connector verb really runs it."""

import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

from adops.application.ports import ResolvedCommunitySource
from adops.infrastructure.airbyte_connector import ProgramCall, popen_runner

FAKE = Path(__file__).with_name("fake_connector.py")
SECRET = "c0mmunity-api-key-value"
MANIFEST_SCRIPT = "source-declarative-manifest"

USERS = {
    "schema": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "createdAt": {"type": ["null", "string"], "format": "date-time"},
            "name": {"type": ["null", "string"]},
            "address": {"type": ["null", "object"]},
            "tags": {"type": "array"},
        },
    },
    "records": [
        {
            "id": 1,
            "createdAt": "2026-01-02T03:04:05Z",
            "name": "Ada",
            "address": {"city": "Haifa", "zip": {"code": "31000"}},
            "tags": ["a", "b"],
        },
        {"id": 2, "createdAt": "2026-02-03T04:05:06Z", "name": None, "address": None, "tags": []},
    ],
}
PURCHASES = {
    "schema": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "amount": {"type": "number"},
            "paid": {"type": "boolean"},
            "day": {"type": "string", "format": "date"},
        },
    },
    "records": [
        {"id": 1, "amount": 9.5, "paid": True, "day": "2026-01-02"},
        {"id": 2, "amount": 1.25, "paid": False, "day": "2026-01-03"},
        {"id": 3, "amount": 4.0, "paid": True, "day": "2026-01-04"},
    ],
}
PEOPLE = {
    "schema": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "firstName": {"type": ["null", "string"]},
            "phone": {"type": ["null", "string"]},
            "notes": {"type": ["null", "string"]},
            "age": {"type": ["null", "integer"]},
        },
    },
    "records": [
        {
            "id": 1,
            "firstName": "Ada",
            "phone": "+972-50-000-0001",
            "notes": "mail ada@example.com now",
            "age": 36,
        },
        {"id": 2, "firstName": None, "phone": None, "notes": None, "age": None},
    ],
}
STREAMS = {"users": USERS, "purchases": PURCHASES}
INCREMENTAL_CATALOG = {
    "supported_sync_modes": ["full_refresh", "incremental"],
    "source_defined_primary_key": [["id"]],
    "source_defined_cursor": True,
    "default_cursor_field": ["createdAt"],
}


def incremental(stream: dict, **catalog) -> dict:
    """`stream` as a connector that reads it Incrementally lists it."""
    return {**stream, "catalog": {**INCREMENTAL_CATALOG, **catalog}}


def faker(streams=STREAMS, **config) -> ResolvedCommunitySource:
    config = {"streams": streams, "api_key": SECRET, **config}
    return ResolvedCommunitySource(
        connector="source-faker",
        manifest=None,
        version="7.2.4",
        config=config,
        secrets=(SECRET,),
    )


class FakePyPI:
    """Counts the pip installs it serves and the connector reads it runs."""

    def __init__(self, pip_error: Exception | None = None) -> None:
        self.installs = 0
        self.reads = 0
        self.pip_error = pip_error

    def __call__(self, call: ProgramCall) -> Iterator[str]:
        if call.argv[1:3] == ("-m", "venv"):
            bin_folder = Path(call.argv[3]) / "bin"
            bin_folder.mkdir(parents=True)
            (bin_folder / "python").symlink_to(sys.executable)
            return iter(())
        if call.argv[1:3] == ("-m", "pip"):
            return self._pip(call)
        self.reads += call.argv[2:3] == ("read",)
        return popen_runner(call)

    def _pip(self, call: ProgramCall) -> Iterator[str]:
        self.installs += 1
        if self.pip_error is not None:
            raise self.pip_error
        package = call.argv[-1].split("==")[0]
        script = MANIFEST_SCRIPT if package == "airbyte-cdk" else package.removeprefix("airbyte-")
        shutil.copy(FAKE, Path(call.argv[0]).parent / script)
        return iter(())
