"""Identifier Guard: keep machine identifiers and local .env values out of committed docs.

Default mode scans every tracked file in scope; `--staged` scans the staged content of the
files about to be committed and also blocks values taken from git-ignored `.env` files.
Exits 1 on any hit. Matched values are always masked in the output.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import PurePosixPath

# Canonical's public Ubuntu AMI owner id, and the variant quoted in the horizon-20 trial docs.
CANONICAL_AMI_OWNERS = {"099720109477", "099720685477"}

IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?!\w|\.\d)")
VERSION_PREFIX = re.compile(r"(?:\bv|\bversion\s*|[=<>~!]=)$", re.IGNORECASE)
EC2_HOSTNAME = re.compile(r"\bec2-\d{1,3}(?:-\d{1,3}){3}\b", re.IGNORECASE)
PRIVATE_DNS = re.compile(r"\bip-\d{1,3}(?:-\d{1,3}){3}\b", re.IGNORECASE)
COMPUTE_HOSTNAME = re.compile(
    r"\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.compute(?:-\d+)?\.(?:amazonaws\.com|internal)\b",
    re.IGNORECASE,
)
ACCOUNT_ID = re.compile(r"(?<![\w.])\d{12}(?!\w|\.\d)")

ENV_MIN_LENGTH = 8
NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?")
IGNORED_ENV_DIRS = {".venv", "node_modules"}
SITE_TEXT_SUFFIXES = {".html", ".css", ".js", ".json", ".txt", ".xml", ".svg"}


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    kind: str
    value: str

    def report(self) -> str:
        return f"{self.path}:{self.line}: {self.kind} ({mask(self.value)})"


def mask(value: str) -> str:
    return value[:2] + "…" if len(value) > 2 else "…"


def in_scope(path: str) -> bool:
    parts = PurePosixPath(path)
    if parts.suffix == ".md":
        return True
    top = parts.parts[:1]
    if top == ("site",):
        return parts.suffix in SITE_TEXT_SUFFIXES
    return top == ("docs",) and parts.suffix == ".json"


def _is_public_ip(text: str, match: re.Match[str]) -> bool:
    octets = match.group(1).split(".")
    if any(int(o) > 255 for o in octets):
        return False
    if VERSION_PREFIX.search(text[: match.start()]):
        return False
    return ipaddress.IPv4Address(match.group(1)).is_global


def scan_line(line: str) -> list[tuple[str, str]]:
    found = [("public-ipv4", m.group(1)) for m in IPV4.finditer(line) if _is_public_ip(line, m)]
    found += [("ec2-hostname", m.group(0)) for m in EC2_HOSTNAME.finditer(line)]
    found += [("aws-private-dns", m.group(0)) for m in PRIVATE_DNS.finditer(line)]
    found += [("aws-compute-hostname", m.group(0)) for m in COMPUTE_HOSTNAME.finditer(line)]
    found += [
        ("aws-account-id", m.group(0))
        for m in ACCOUNT_ID.finditer(line)
        if m.group(0) not in CANONICAL_AMI_OWNERS
    ]
    return found


def scan_text(path: str, text: str, env_values: dict[str, str] | None = None) -> list[Hit]:
    hits = []
    for number, line in enumerate(text.splitlines(), start=1):
        hits += [Hit(path, number, kind, value) for kind, value in scan_line(line)]
        for key, value in (env_values or {}).items():
            if value in line:
                hits.append(Hit(path, number, f"env-value {key}", value))
    return hits


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _split_z(output: str) -> list[str]:
    return [p for p in output.split("\0") if p]


def tracked_files() -> list[tuple[str, str]]:
    files = []
    for path in _split_z(_git("ls-files", "-z")):
        if in_scope(path):
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    files.append((path, handle.read()))
            except FileNotFoundError:
                continue
    return files


def staged_files() -> list[tuple[str, str]]:
    paths = _split_z(_git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"))
    return [(path, _git("show", f":{path}")) for path in paths if in_scope(path)]


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _is_trivial(value: str) -> bool:
    return (
        len(value) < ENV_MIN_LENGTH
        or value.lower() in {"true", "false"}
        or NUMBER.fullmatch(value) is not None
    )


def parse_env(text: str) -> dict[str, str]:
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = _unquote(value.strip())
        if not _is_trivial(value):
            values[key.strip()] = value
    return values


def env_values() -> dict[str, str]:
    listed = _git(
        "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", ":(glob)**/.env"
    )
    values: dict[str, str] = {}
    for path in _split_z(listed):
        if IGNORED_ENV_DIRS.intersection(PurePosixPath(path).parts):
            continue
        with open(path, encoding="utf-8", errors="replace") as handle:
            values.update(parse_env(handle.read()))
    return values


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--staged", action="store_true", help="scan staged content and block .env values"
    )
    args = parser.parse_args(argv)
    os.chdir(_git("rev-parse", "--show-toplevel").strip())

    if args.staged:
        secrets = env_values()
        hits = [hit for path, text in staged_files() for hit in scan_text(path, text, secrets)]
    else:
        hits = [hit for path, text in tracked_files() for hit in scan_text(path, text)]

    for hit in hits:
        print(hit.report())
    if hits:
        print(f"Identifier Guard: {len(hits)} hit(s); redact them first.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
