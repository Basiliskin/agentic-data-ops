# dlt syncs Verified Sources; PyAirbyte only for Docker-free Community Sources

**Status:** Accepted. Superseded in part by ADR-0024 (2026-12-14): Community Sources do not use the PyAirbyte library; adops runs each pinned connector as a separate program over the Airbyte protocol.

PyAirbyte 0.71.3 can run `source-postgres` (a Java connector) only as a Docker image, which would require giving Sync jobs the Docker socket, rejected in ADR-0004. Verified Sources (Postgres, CSV/Parquet files) therefore sync through dlt, a pure-Python Apache-2.0 loader with incremental loads and merge into Postgres and DuckDB. PyAirbyte is kept for Community Sources whose connectors run without Docker (Python or YAML-manifest connectors, which covers most SaaS APIs). Both engines sit behind one project-owned Sync port.

**Considered Options:** mounting the Docker socket (host-level control, heavier setup); dlt only (fewer ready-made SaaS connectors).

**Amended by ADR-0017 (2026-11-28):** MongoDB is also a Verified Source, read by a small project-owned `pymongo` reader handed to dlt (dlt's own Mongo source is not in the `dlt` package).
