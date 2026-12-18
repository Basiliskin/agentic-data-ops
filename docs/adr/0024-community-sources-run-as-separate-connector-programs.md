# Community Sources run pinned Airbyte connectors as separate programs, without PyAirbyte

Ships in 0.12.0. Community Source tables take `pii:` from 0.13.0.

ADR-0012 planned Community Sources (Airbyte connectors that run without Docker: Python connectors and YAML-manifest connectors) through the PyAirbyte library. That library cannot share adops's lock file: PyAirbyte 0.71.3 pins `duckdb==1.4.3`, `opentelemetry-sdk==1.39.1`, `rich<14`, `sqlalchemy==2.0.43` and `uv<0.9`, while adops's lock holds duckdb 1.5.6, opentelemetry-sdk 1.45.2, rich 15 and sqlalchemy 2.1.9, and its CI runs uv 0.11. An optional extra does not help, because uv locks every extra together. So adops does not import PyAirbyte. It installs each pinned connector into its own virtual environment and runs it as a separate program over the Airbyte protocol (`check`, `discover`, `read`, one JSON message per line), behind the same Sync port as dlt.

```yaml
# adops.yaml, under an Environment
    sources:
      faker:
        type: airbyte
        connector: source-faker        # an Airbyte registry connector
        version: 7.2.4                 # the connector's exact version
        config: {count: 1000, seed: 7}
      shop_api:
        type: airbyte
        manifest: connectors/shop.yaml # a YAML-manifest connector in the Project
        version: 7.51.0                # the airbyte-cdk version that runs it
        config:
          base_url: https://api.example.com
          api_token_env: SHOP_API_TOKEN
```

**Exact version pins.** A Community Source names exactly one of `connector` (a name like `source-faker`) or `manifest` (a `.yaml` or `.yml` file inside the Project, without `..`), and an exact `version` such as `7.2.4`. That is the Connector Version Pin: the connector package's version for `connector`, the `airbyte-cdk` version for `manifest`. `adops validate` refuses a missing version, a range or a partial one like `7.2`.

**Connector Installs.** A pin installs into `.adops/connectors/<package>-<version>-py<major>.<minor>/`, where the package is `airbyte-<connector>` or `airbyte-cdk`, and the Python is the one adops runs on. The install is built with `python -m venv` and `pip install <package>==<version>` in a sibling folder and renamed into place, so a half-built install is never used. It happens on the first run that needs it, so that run needs PyPI (or the proxy and index set by the usual `PIP_*`, proxy and certificate variables, which are the only ones pip gets). `adops validate` and test-connection never install: test-connection answers `Source <name>: connector <label> <version> is not installed yet; it installs on the first run`. A manifest runs through the CDK's own `source-declarative-manifest` program with `--manifest-path <file>`. No Docker, and no new adops dependency.

**Pruning old installs.** Every `check`, `discover` and `read` holds a shared lock on its install and marks it used. After a new install, the other installs of the same package are deleted only when no run holds them and they were last used more than 30 days ago. An install with no last-used mark is kept. So bumping a pin leaves the old install in place for a month, and a run that is still using it is never broken.

**How a Sync reads.** At preflight the run installs the pin if needed, runs `check` (a `FAILED` status means the Source is unreachable), and runs `discover`. Each discovered stream's JSON Schema gives the table's Source facts: column names as dlt writes them (snake_case), and types (`string` as text, `date-time` and `date` strings as timestamp and date, `integer` as bigint, `number` as double, `boolean` as bool). An `object` or `array`, an untyped property and a property with more than one type become one JSON column: nested objects are not split into columns or child tables. A table not in the catalog fails the `source_tables_exist` Check. Each table is read by `read` as a Full Refresh and replaced. The usual Full Refresh Checks and Breaking Change rules apply, measured against the discovered schema before anything is loaded. A Community table has no measured size, so it is never judged as a heavy read.

**What validate refuses on a Community table.** `mode: incremental`, a `cursor`, `heavy:`, the MongoDB document settings (`columns`, `rename`, `max_depth`, `child_keys`), and skipping `cursor_field_present`.

**Personal data on a Community table.** `pii:` takes `drop`, `hash`, `keep` and `{redact: [rules]}` as on a SQL table (ADR-0022, ADR-0023), applied to each record before it is loaded. Its keys name top-level columns as dlt writes them (`firstName` is written `first_name`); a field inside a nested object is not addressable, and a JSON column is not searched by `redact:`. A pii change that needs a reload drops the table and its dlt state first and reads the whole stream again, with no `heavy:` approval and no heavy note, since a Community table is never judged as a heavy read and every run already reads the whole stream. A pii change that changes a loaded column's type (`hash` on a `bigint` column) halts as a Breaking Change until an accepted-change record, then reloads the table: the column comes back as text, with no variant column beside it. A variant column is only for an accepted retype that comes from the Source. Community tables get the likely-PII name warning and the Sampled PII Warning like SQL tables.

**Secrets.** A config key ending in `_env` names a Secret Reference at any depth (`api_token_env: SHOP_API_TOKEN` becomes `api_token: <value>`). A literal `password`, `secret`, `token`, `api_key`, `client_secret` or `access_key` key is refused. The resolved config is written to a file only the user can read, in a private temporary folder that is deleted after each call. The connector gets only `PATH`, `HOME` and `TMPDIR` (that folder), `LANG` and `DO_NOT_TRACK=1`. Its stderr is discarded and its errors are reported in fixed words (`connector <label> <version> check timed out after 10 s`), never by quoting its output. Every secret value is masked in install errors, Run Logs and replies.

**Time limits.** Install: 15 minutes. `check`: 10 s, which also bounds test-connection. `discover`: 120 s. `read`: 6 hours per table. At a limit the connector's whole process group is killed.

**Step Fingerprint.** A Sync Step that reads a Community Source folds into its Step Fingerprint the Source's settings as written (connector or manifest, version and config, with `_env` values left as names, so no secret enters the digest) and, for a manifest, the manifest file's bytes. Community Source entries are left out of the Settings Marker (ADR-0006), because these fingerprints already cover them. So a manifest edit, a version bump or a config change reruns a deploy or a Branch run from that Sync Step, and the Steps before it stay unchanged.

**Proof.** Unit tests use a fake connector program. The Connector Job `connector-community` (no services, `-k community`) installs the real `airbyte-source-faker` 7.2.4 and `airbyte-cdk` 7.51.0 once, and proves the Full Refresh load, the Checks, a Breaking Change halted until an accepted-change record, test-connection (ok, unreachable within 10 s, not installed yet), that the API token appears in no output, Run Log or reply, the 30-day prune, `drop`/`hash`/`redact` before load, a `hash` on the loaded `bigint` `amount` column halted until an accepted record and then reloaded as text with no variant column, and the Sampled PII Warning on faker's `users.email`. The manifest connector reads from a local test HTTP server.

**Considered Options:** PyAirbyte in an optional extra (its pins still break the shared lock); PyAirbyte in its own virtual environment called as a program (a second protocol layer on top of the one adops already needs); Docker images for connectors (rejected in ADR-0004); dlt's REST API source only (no ready-made connectors).
