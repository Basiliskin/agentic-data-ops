# A Sync table's pii: setting drops or hashes personal data before it is loaded

Raw tables are copied into every Environment, Branch Environments included, and anyone who can read the Warehouse can read them. A column of personal data (an email, a phone number, a card number) should not land there raw unless the person who owns the Pipeline says so, and when it lands hashed it should still join across tables and Sources. So a Sync table can mark columns with `pii:`, and the Sync applies the setting to each row **before** dlt loads it. Nothing downstream (dbt, Reverse Sync, an Assistant's query) ever sees the raw value of a dropped or hashed column.

```yaml
# adops.yaml
pii_salt_env: PII_SALT          # in .env: PII_SALT=<a long random string>

# pipelines/shop.yaml
tables:
  - name: customers
    mode: incremental
    primary_key: id
    cursor: updated_at
    pii:
      email: hash
      phone: drop
      full_name: keep
      orders__items.card_last4: hash   # a MongoDB Child-table column
```

**The three settings, per Environment.** `drop` never loads the column. `hash` loads the HMAC-SHA256 of the value, as 64 lowercase hex characters, in a `text` column; NULL stays NULL. `keep` loads the value raw in `stage` and `prod` only. In `dev`, in every Branch Environment (even though it runs with stage's settings), and in any Environment with another name (`qa`, `perf`, …) `keep` is hashed like `hash`. `drop` and `hash` do the same in every Environment.

**One salt, from a Secret Reference.** The hash is keyed by one salt named by the top-level `pii_salt_env` in `adops.yaml` and read from `.env` or the process environment. The same salt is used in every Environment, so a hashed `email` in `dev` matches the same `email` hashed in a Branch, and a customer hashed from MySQL matches the same customer hashed from MongoDB. Every value is hashed as its text form (`str(value)`; a MongoDB object or list as compact JSON with sorted keys), so equal values give equal hashes. The salt is looked up only when a column in the run hashes, is passed to the Sync with the run's PII Plan, never printed, and redacted from errors. When it is needed and `pii_salt_env` is missing or its variable is unset or empty, the run stops before any Step starts, so no row is written. Rotating the salt is not supported: a new salt changes every hash, and old rows would keep the old ones.

**Refused keys.** `pii:` is refused on a table's primary key, its Incremental cursor and a MongoDB `_id`, because merging and Incremental reads need those values as they are. It is also refused on a column with a type pin in `columns:` and on the new name of a `rename:`. `adops validate` names the table and the column.

**Branch re-sync.** A Branch Environment normally defers every Step before its first Changed Step to stage, reading stage's raw tables. stage's tables hold `keep` columns raw, so a Branch that runs at all starts no later than the first Sync Step with a `keep` column and loads that Step itself, hashed. A Branch where no Step changed still runs nothing.

**A pii change is a Breaking Change on the loaded shape.** Each Environment saves the shape a table *landed with* after `pii:` was applied, so the comparison is per Environment: the same `keep` column is its Source type in stage and `text` in dev. Adding `drop` to a loaded column reads as `<column> dropped`, and adding `hash` to a loaded non-text column (`bigint`, `date`, `varchar(100)`…) as `<column> retyped (<old> -> text)`. Like any Breaking Change the Step halts until it is accepted: by an accepted-change record outside dev, or with `adops accept-schema` in dev. A `keep` column that was loaded raw in dev before is a retype there too and is accepted once by hand; it is never accepted automatically.

**Accepting a pii change reloads the table.** dlt never retypes a loaded column, and a merge never rewrites old rows. So when an accepted change was caused by the table's `pii:` setting, the run (at the accepted-change record) or `accept-schema` (in dev) drops the table, its Child tables, its dlt stored schema and its saved cursor, and the Sync loads the whole table again from the Source. No row loaded before keeps the raw value. A run that reloads a table notes `<table>: reloaded from the Source because a pii change was accepted`, and the reloaded table skips the volume anomaly Check (ADR-0021) for that run. **Rows that only the Warehouse still held, because the Source has since deleted them, are lost by the reload.**

**A treatment that tightens reloads the table without asking.** Adding `hash` to a column that already loads as `text` (a MySQL or Postgres `TEXT`, a MongoDB string) changes no type, so no Breaking Change shows. To catch it, each snapshot also saves the treatment every column got (`pii_json` in the snapshot table). When a column's treatment is now stricter than the saved one (raw to hashed, raw or hashed to dropped) and no Breaking Change already covers it, the run drops and reloads the table the same way, with no record and no `accept-schema`. Loosening (hashed to raw, dropped to hashed) never reloads: the rows already loaded stay as they were. A `redact:` column (ADR-0023) is the exception: any change to its redaction, loosening included, reloads the table. A table saved with no treatment record, which is every table loaded before this feature, counts as having had no treatment, so **the first run after an upgrade reloads every table whose current `pii:` setting tightens it**. A table with no snapshot at all (a first load, a new Branch) has nothing to reload.

**Unfinished loads.** A load package extracted earlier but not yet loaded may hold values read under other `pii:` settings, possibly raw. Each package is marked with the treatments it was read under (never the salt), and a package whose mark differs from the current run's is thrown away before the Sync reads again, with a note saying so. A table reload throws away any unfinished load first.

**Likely-PII names only warn.** `adops validate` warns about column names the YAML writes down (primary key, cursor, pins, renames, Check columns, Child keys) that look like personal data (`email`, `phone`, `address`, `birth_date`, `client_ip`, `first_name`, …) and have no `pii:` entry. Each Sync run adds one note listing the Source's columns that look like personal data and have no `pii:` entry, by name only. Neither is a Check and neither changes the exit code.

**Sampled PII Warning.** A Sync also samples the first 1,000 rows it loads into each table (main and Child tables alike) and checks the values of every Unmarked Column, a column with no `pii:` entry that is not the primary key, the cursor or `_id`, against the Built-in Rules (`email`, `phone`, `card`, `ip`, `iban`). The run adds one note with counts only, such as `orders.memo email 3 of 1000`: column, rule and how many sampled rows matched, never a value. A rule that hits its time limit on a column is reported as skipped for that column. The warning never fails a run and changes no exit code. An Incremental run samples only the rows it loads. Approved in decisions.md (horizon 41, counts-only value sampling).

**What this does not do.**

- Raw values already in a table with no accepted pii change and no tightened treatment stay there. Adding `pii:` to such a column first loads raw values, then reloads under the change above, but nothing scrubs a table `pii:` never touched.
- Warehouse backups, time travel or snapshots, and dlt's load history and load packages already loaded, are not scrubbed.
- Values are not searched beyond the Sampled PII Warning above, which reads only the first 1,000 rows per table and reports counts, and a `redact:` column (ADR-0023), whose values are searched by the Redaction Rules its owner named.
- dbt models, Transform outputs and Reverse Sync payloads are not masked separately: they read the already-protected raw tables.
- REST API and CDC Sources are not built yet; they get `pii:` when they are.
- Community Source tables take `pii:` from 0.13.0.
- On a Community Source table (ADR-0024) `pii:` names top-level columns only, as dlt writes them; a field inside a nested object is not addressable.
- A hash is taken of the value's text. An Airbyte connector sends numbers as JSON, so a Community `number` column holding `10.0` hashes differently from a SQL `DECIMAL` column holding `10.00`: hashed decimals from a Community Source and a SQL Source do not join. Integers and text hash the same.
- Column-level Warehouse access control, salt rotation, reversible tokenization and compliance reporting are out of scope.
