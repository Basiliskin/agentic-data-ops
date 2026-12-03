# Horizon 29 — Single-VM production operations

## 🎯 What are we trying to achieve?

Make a one-machine production Server something a user can run safely. Commit a guard so trial notes never leak machine identifiers into the repo. Have the Server ping an outside service each minute, so a dead Server gets noticed, and warn once when its disk fills. Add a one-click, approval-gated way to roll prod back to the previous release. Then write the single-VM production playbook and prove it on a real AWS machine.

## 🧠 Why does this change need to happen?

Vision criterion 11 asks for a single-VM production playbook, and nothing yet covers the cases that kill a one-machine Server quietly. A Server cannot report its own death, a full disk stops everything, a bad release has no way back, and trial records have so far been checked for leaked hostnames, IPs and account ids by hand only.

## At a glance

- **Phases:** 7 (over the 3–5 target by the user's choice; hard ceiling 7)
- **Complexity:** High — 4 code features plus a real AWS trial
- **Main risk:** Rollback switches code but not Warehouse data, and refuses across Server-config changes. The rules for which release counts as previous, and the refusal order, must be exactly right.
- **Testing focus:** exactly-once alerts across restarts, secrets never shown (heartbeat URL, `.env` values), refusals that change nothing, no guard false positives, and trial evidence a command can check

## Order of work

```
Phase 1 — Add Identifier Guard scan, hook and CI step
        ↓  (Phase 2: independent; ordered for review)
Phase 2 — Send Server Heartbeat pings from a sensor
        ↓  (Phase 3: independent; ordered for review)
Phase 3 — Send one Disk Alert and Recovery Notice
        ↓  (Phase 4: independent; ordered for review)
Phase 4 — Add clear() to Deploy State stores
        ↓  (Phase 5: needs Add clear() to Deploy State stores)
Phase 5 — Add adops server-rollback command
        ↓  (Phase 6: needs Add adops server-rollback command)
Phase 6 — Add the prod rollback workflow template
        ↓  (Phase 7: needs Add Identifier Guard scan, hook and CI step, Send Server Heartbeat pings from a sensor, Send one Disk Alert and Recovery Notice, Add adops server-rollback command, Add the prod rollback workflow template)
Phase 7 — Write and prove the single-VM production playbook
```

```mermaid
graph TD
  identifier_guard_scan["Add Identifier Guard scan, hook and CI step (identifier-guard-scan)"]
  server_heartbeat_sensor["Send Server Heartbeat pings from a sensor (server-heartbeat-sensor)"]
  disk_alert_sensor["Send one Disk Alert and Recovery Notice (disk-alert-sensor)"]
  deploy_state_clear["Add clear() to Deploy State stores (deploy-state-clear)"]
  server_rollback_command["Add adops server-rollback command (server-rollback-command)"]
  rollback_workflow_template["Add the prod rollback workflow template (rollback-workflow-template)"]
  single_vm_playbook_trial["Write and prove the single-VM production playbook (single-vm-playbook-trial)"]
  deploy_state_clear --> server_rollback_command
  server_rollback_command --> rollback_workflow_template
  identifier_guard_scan --> single_vm_playbook_trial
  server_heartbeat_sensor --> single_vm_playbook_trial
  disk_alert_sensor --> single_vm_playbook_trial
  server_rollback_command --> single_vm_playbook_trial
  rollback_workflow_template --> single_vm_playbook_trial
```

### Phase 1 — Add Identifier Guard scan, hook and CI step

Technical ID: `identifier-guard-scan` · Repo tooling / Identifier Guard · cross-cutting · small

**Goal** — Stop public IPs, EC2 hostnames, 12-digit AWS account ids and local .env values from reaching this tool repo's committed docs. The Identifier Guard runs in CI right after Lint and in a committed local pre-commit hook, and the current tree passes it.

**Why** — Later phases write playbooks and trial results from a real AWS machine, so the guard has to exist before any trial evidence can be committed. Nothing in the repo checks for these identifiers today. The repo has no hook setup, and .env is not in the root .gitignore.

**Changes**
- Write scripts/identifier_guard.py using only the standard library. With no arguments it scans every tracked file (from `git ls-files`) under docs/ (.md and .json) plus every tracked *.md file. With `--staged` it scans only staged files in that scope and reads their staged content with `git show :<path>`.
- Flag public IPv4 addresses, `ec2-<d>-<d>-<d>-<d>` hostnames, `*.compute.amazonaws[.]com` / `*.compute.internal` hostnames, and 12-digit numbers with word boundaries on both sides. Word boundaries let compact timestamps such as `T<12 digits>Z` pass.
- Also flag AWS private DNS names `ip-<d>-<d>-<d>-<d>` (e.g. in `*.ec2.internal`), which `df` and shell prompts on a Trial Machine print.
- Add an allowlist: loopback 127.0.0.0/8, 0.0.0.0, private 10/8, 172.16/12 and 192.168/16, the documentation ranges 192.0.2/24, 198.51.100/24 and 203.0.113/24, version-shaped dotted numbers (preceded by 'v', 'version' or '==', or with a part above 255), and the public Canonical AMI owner id. Regex text that describes the patterns (it contains backslashes or letters in place of digits) must not trip the guard.
- With `--staged`, also read every git-ignored `.env` file in the checkout (found with `git ls-files --others --ignored --exclude-standard`). Block staged text that contains any of their values, skipping values shorter than 8 characters and plain true/false/number values.
- Print each hit as `<path>:<line>: <kind>` with the matched value masked, never in full. Exit 1 on any hit and 0 otherwise.
- Add .githooks/pre-commit (POSIX sh) that runs `uv run python scripts/identifier_guard.py --staged`. Document the one-time `git config core.hooksPath .githooks` in README.md's development section.
- Add an 'Identifier Guard' step to the ci.yml unit job, right after 'Lint', running `uv run python scripts/identifier_guard.py`. Add no new `uses:` actions.
- Add `.env` to the root .gitignore.
- Write tests/unit/test_identifier_guard.py. Load the script by file path and pin every rule: each identifier kind is caught, each allowlist entry passes, a timestamp passes, a pattern description passes, .env values are blocked and short values are skipped. Add one test that the current tracked tree passes.
- Add an 'Identifier Guard' entry to GLOSSARY.md.
- Planted test values quoted in this roadmap are written defanged (e.g. `8.8.8[.]8`, `12345678901[2]`) so the roadmap itself passes the guard; the tests build the real forms at runtime (e.g. by joining parts) so test files stay clean too.

**Files / areas**
- `scripts/identifier_guard.py`
- `tests/unit/test_identifier_guard.py`
- `.githooks/pre-commit`
- `.github/workflows/ci.yml`
- `.gitignore`
- `README.md`
- `GLOSSARY.md`

**How to verify**
- **Catches every planted identifier kind** — In a scratch branch, add a tracked docs/x.md with the line `host 8.8.8[.]8` and run `uv run python scripts/identifier_guard.py`. It exits 1 and prints `docs/x.md:1: <kind>`.
- **Allowlist and pattern text pass** — `uv run python scripts/identifier_guard.py; echo $?` on a clean checkout of the phase commit prints 0.
- **.env values blocked and never echoed** — Create a git-ignored `.env` with `ADOPS_HEARTBEAT_URL=https://hc.example/abcd1234efgh`, stage a doc containing that URL, and run `uv run python scripts/identifier_guard.py --staged 2>&1 | tee out.txt; echo $?`. It exits 1, and `grep -c 'abcd1234efgh' out.txt` prints 0.
- **--staged checks what will be committed** — Stage a doc containing `8.8.8[.]8`, then remove the IP in the working copy without restaging. `uv run python scripts/identifier_guard.py --staged` still exits 1.
- **Hook and CI step actually run the guard** — `git ls-files -s .githooks/pre-commit` shows mode 100755, and `sh -n .githooks/pre-commit` exits 0.

**Done when** — scripts/identifier_guard.py exits 0 on the current tree and exits 1 on a planted public IP, EC2 hostname, account id or .env value; CI runs it after Lint, and .githooks/pre-commit runs it on staged files., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: scripts/identifier_guard.py and its test are ruff-clean, because ruff lints the whole repo.
- g2: the script sits outside the src/adops coverage source, so it does not affect the 100% gate. Its rules are pinned by tests/unit/test_identifier_guard.py, which runs in the unit job. The test_init_command action-pin parse of ci.yml stays green because the new step adds no `uses:` line.
- g7: the guard enforces the written no-identifiers rule mechanically and does not relax it.

**Rollback** — Revert the commit. The CI step, the hook and the .gitignore line are independent, so any one can be dropped alone. Nothing outside the repo changes.

<details><summary>Reference — full rubric</summary>

#### Catches every planted identifier kind (`detects-every-identifier-kind`, minScore 8)

scripts/identifier_guard.py exits 1 and names the file, line and kind for each identifier kind in scope: public IPv4, ec2-<d>-<d>-<d>-<d> hostnames, *.compute.amazonaws.com and *.compute.internal hostnames, and 12-digit numbers with a word boundary on both sides. 10 = every kind is caught in both default and --staged mode, including mid-sentence, inside backticks, inside markdown links and in .json files under docs/. 8 = every kind is caught in the common positions. minScore is the acceptable bar.

Pass:
- In a scratch branch, add a tracked docs/x.md with the line `host 8.8.8[.]8` and run `uv run python scripts/identifier_guard.py`. It exits 1 and prints `docs/x.md:1: <kind>`.
- Repeat once each with `ec2-3-91-20[-]7.compute-1.amazonaws[.]com`, `ip-172-31-5[-]9.ec2[.]internal` and `foo.compute[.]internal`, and `account 12345678901[2]`. Each run exits 1 and the kind it prints differs by identifier type.
- Put a public IP in a tracked docs/x.json and in a tracked root-level NOTES.md. Both are flagged, which shows the scan scope covers docs/**/*.json and every tracked *.md.
- Stage (`git add`) a file that contains `8.8.8[.]8` and run `uv run python scripts/identifier_guard.py --staged`. It exits 1.

Fails:
- The IP regex is anchored with ^/$ or needs spaces around the value, so `(8.8.8[.]8)` or `` `8.8.8[.]8` `` inside backticks is missed.
- The hostname pattern matches `ec2-1-2-3[-]4` only when it is followed by `.compute`, so a bare `ec2-3-91-20[-]7` in prose passes.
- The scan lists files with os.walk instead of `git ls-files`, so it misses tracked .json under docs/ or scans untracked scratch files.

#### Allowlist and pattern text pass (`no-false-positives`, minScore 8)

The guard exits 0 on the current tracked tree and on every allowlisted shape. Nothing that is not a real identifier blocks a commit. 10 = every allowlist entry in the phase plus edge cases (172.15.x is flagged and 172.16.x passes, 3-part versions next to IPs) behave correctly and are pinned by tests. 8 = the tree passes and each listed allowlist shape passes. minScore is the acceptable bar.

Pass:
- `uv run python scripts/identifier_guard.py; echo $?` on a clean checkout of the phase commit prints 0.
- A docs file with each of these lines makes the guard exit 0: `127.0.0.1`, `0.0.0.0`, `10.1.2.3`, `172.20.0.5`, `192.168.1.1`, `192.0.2.10`, `198.51.100.7`, `203.0.113.9`, `v1.2.3.4`, `version 2.10.0.1`, `pkg==1.2.3.4`, `1.2.300.4`, the Canonical AMI owner id, and `T202612031200Z`-style compact timestamps (letter directly before the 12 digits).
- A docs file containing the regex text `\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}` and `ec2-N-N-N-N` makes the guard exit 0.
- A docs file with `172.32.0[.]1` (just outside 172.16/12) makes the guard exit 1, which shows the private range is not widened to all of 172/8.

Fails:
- The private-range check is `startswith('172.')`, so a public 172.217.x Google address passes.
- The 12-digit rule uses \d{12} without word boundaries, so a 14-digit compact timestamp or a long build id in a doc blocks the commit.
- Version detection only checks a 'v' prefix, so `pkg==1.2.3.4` in an install line is flagged.

#### .env values blocked and never echoed (`env-value-secret-safety`, minScore 9)

In --staged mode, staged text containing a value from any git-ignored .env file is blocked, and no guard output ever shows a matched value in full, whether it is a .env value or an identifier. 10 = the masking keeps at most a short prefix or suffix, .env files in subfolders are found, and the skip rules (short, true/false, numeric) are exact. 8 = values are blocked and masked, and short or boolean values are skipped. minScore is the acceptable bar.

Pass:
- Create a git-ignored `.env` with `ADOPS_HEARTBEAT_URL=https://hc.example/abcd1234efgh`, stage a doc containing that URL, and run `uv run python scripts/identifier_guard.py --staged 2>&1 | tee out.txt; echo $?`. It exits 1, and `grep -c 'abcd1234efgh' out.txt` prints 0.
- Plant `8.8.8[.]8` and run the guard. `grep -c '8.8.8[.]8' out.txt` on the output prints 0, so identifier hits are masked too.
- With `.env` lines `DEBUG=true`, `PORT=5432` and `NAME=short`, staged docs containing `true`, `5432` or `short` pass (exit 0).
- `git check-ignore .env` prints `.env`.

Fails:
- The hit line prints the matched substring for debugging, which leaks the very URL the guard protects.
- .env files are found with Path('.env') only, so a project-level `examples/demo/.env` that is git-ignored is never read.
- Values are compared after stripping quotes on one side only, so `KEY="secretvalue123"` never matches the staged text.

#### --staged checks what will be committed (`staged-mode-reads-index`, minScore 8)

--staged scans only staged files in scope, and reads their content from the index (`git show :<path>`), not from the working tree. 10 = both directions are proven and deleted or renamed staged paths do not crash the guard. 8 = it reads index content for added and modified files. minScore is the acceptable bar.

Pass:
- Stage a doc containing `8.8.8[.]8`, then remove the IP in the working copy without restaging. `uv run python scripts/identifier_guard.py --staged` still exits 1.
- Stage a clean doc, then add `8.8.8[.]8` to the working copy without staging. `--staged` exits 0.
- Stage the deletion of a tracked doc (`git rm docs/some.md`) and run `--staged`. It exits 0 with no traceback.

Fails:
- --staged takes file names from `git diff --cached --name-only` but opens them from disk, so an unstaged fix hides a staged leak.
- Deleted paths from `--name-only` are passed to `git show :path`, which fails, and the guard crashes with a CalledProcessError instead of passing.

#### Hook and CI step actually run the guard (`hook-and-ci-wiring`, minScore 8)

The committed .githooks/pre-commit blocks a bad commit once hooksPath is set, and ci.yml runs the guard in the unit job right after Lint with no new `uses:`. 10 = the hook is executable in git (mode 100755), POSIX-sh clean, and propagates the exit code, and README gives the exact one-time command. 8 = the hook blocks and CI runs the step. minScore is the acceptable bar.

Pass:
- `git ls-files -s .githooks/pre-commit` shows mode 100755, and `sh -n .githooks/pre-commit` exits 0.
- After `git config core.hooksPath .githooks`, `git commit` of a staged doc containing `8.8.8[.]8` is refused (non-zero exit, no new commit in `git log -1`).
- In .github/workflows/ci.yml, the step after the one named 'Lint' in the unit job is named 'Identifier Guard' and runs `uv run python scripts/identifier_guard.py`, and `git diff` of ci.yml adds no `uses:` line.
- README.md's development section contains `git config core.hooksPath .githooks`.

Fails:
- The hook file is committed as 100644, so git silently skips it and the leak is committed.
- The hook pipes the guard into another command (`... | tee`) without `set -o pipefail`-equivalent handling, so the hook always exits 0.
- The CI step is added to a different job, or before checkout, so it fails or never scans the tree.

Healer hint: If the current tree fails or an allowlisted shape is flagged, fix the number-boundary and allowlist logic in identifier_guard.py (use (?<![\w.]) and (?![\w.]) lookarounds and ipaddress.ip_address(...).is_private/is_loopback plus the three TEST-NET ranges) rather than adding file-level exclusions.

</details>

### Phase 2 — Send Server Heartbeat pings from a sensor

Technical ID: `server-heartbeat-sensor` · Server monitoring / Heartbeat · cross-cutting · small

**Goal** — A running Server pings the URL in ADOPS_HEARTBEAT_URL about once a minute from a Dagster sensor. If the URL is unset, nothing is sent. A failed ping stays silent and reports only its error type. The URL is masked everywhere secret values are masked.

**Why** — An outside dead-man's-switch service can only report a dead Server (dead daemon, container or VM) if the Server pings it while alive. This is one small slice across layers: an HTTP GET adapter, a sensor in the Server definitions, and the .env wiring with masking. No other phase uses any of it.

**Changes**
- Add infrastructure/heartbeat.py with a HeartbeatPinger. It sends a GET with urllib.request, the same http/https scheme check and 10 s timeout as WebhookAlertSender, catches every error, and returns only the error type name. No new dependency.
- In dagster_server.py add a HEARTBEAT_SENSOR constant and an optional `heartbeat=` parameter (default None) to build_server_definitions. When it is given, register a SensorDefinition with minimum_interval_seconds=60 and DefaultSensorStatus.RUNNING that returns SkipReason text: 'heartbeat sent', 'no heartbeat URL set' or 'heartbeat failed: <ErrorType>'. The URL never appears in the text.
- In interface/server.py, pass a heartbeat callable that reads ADOPS_HEARTBEAT_URL on every tick with project_env(project), as the webhook URL is read today, so the URL never enters Dagster config.
- In project_secrets.py, add the ADOPS_HEARTBEAT_URL value (when set) to project_secret_values, so redact_secret_values masks it in run logs, OTel export and MCP file reads.
- Unit-test the three cases (URL unset, ping succeeds, ping fails or is unreachable) and the masking. Keep the existing assertion that only HISTORY_PURGE_SENSOR is registered when no option is passed (test_dagster_history_purge.py).
- In GLOSSARY.md, add a 'Heartbeat' entry and amend the Run Liveness Lock '_Avoid_: heartbeat' line so the two terms no longer clash.

**Files / areas**
- `src/adops/infrastructure/heartbeat.py`
- `src/adops/infrastructure/dagster_server.py`
- `src/adops/interface/server.py`
- `src/adops/interface/project_secrets.py`
- `GLOSSARY.md`
- `tests/unit/infrastructure/test_heartbeat.py`
- `tests/unit/infrastructure/test_dagster_server.py`
- `tests/unit/interface/test_server.py`
- `tests/unit/interface/test_mcp_server.py`

**How to verify**
- **Unset, success and failure behave as specified** — `uv run pytest tests/unit/infrastructure/test_heartbeat.py tests/unit/infrastructure/test_dagster_server.py -k heartbeat -v` passes and includes tests named for the unset, success and failure cases.
- **Heartbeat URL never appears in output or logs** — A unit test raises an exception whose str() contains the URL from the fake opener and asserts that the URL is not a substring of the returned SkipReason text.
- **Read on every tick; registered only when wired** — A test in tests/unit/interface/test_server.py ticks the wired callable twice, changing the .env value between ticks, and asserts that the second ping goes to the new URL.

**Done when** — A HEARTBEAT_SENSOR in the Server definitions that GETs ADOPS_HEARTBEAT_URL once a minute, sends nothing when the URL is unset, reports only the error type on failure, and never shows the URL; all three cases and the masking are unit-tested., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g2: unit tests cover every branch of HeartbeatPinger, the sensor and the per-tick wiring at 100% line and branch coverage, with no pragma.
- g6: the HTTP and .env reading stay in infrastructure and interface; no domain or application code imports urllib or os.environ.
- g4: the sensor starts no run and sends nothing when the URL is unset, so the e2e matrix is unchanged and stays within its 20-minute jobs.

<details><summary>Reference — full rubric</summary>

#### Unset, success and failure behave as specified (`three-outcomes-exact`, minScore 8)

The heartbeat sensor gives exactly one of three outcomes per tick: no request and 'no heartbeat URL set' when the URL is unset or empty; one GET and 'heartbeat sent' on a 2xx; 'heartbeat failed: <ErrorType>' on any error, without raising. 10 = non-2xx responses, timeouts, DNS failures and a non-http(s) scheme each map to a failure text and are pinned by tests. 8 = the three cases are pinned and no exception escapes the sensor. minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/infrastructure/test_heartbeat.py tests/unit/infrastructure/test_dagster_server.py -k heartbeat -v` passes and includes tests named for the unset, success and failure cases.
- Point the pinger at a local http.server that returns 500, and at a port with nothing listening. Each call returns an error type name (e.g. `HTTPError`, `URLError`) and raises nothing.
- Pass `file:///etc/passwd` or `ftp://x` as the URL. No request is made and a failure text is returned (scheme rejected, as WebhookAlertSender does).
- With the URL unset, a test asserts that urlopen (or the pinger) was never called, not just that the text matches.

Fails:
- Only urllib.error.URLError is caught, so a socket.timeout or ConnectionResetError raised during read fails the sensor tick and Dagster marks the sensor as errored.
- An empty string `ADOPS_HEARTBEAT_URL=` is treated as set, and the sensor reports 'heartbeat failed: ValueError' every minute instead of 'no heartbeat URL set'.
- A 404 response counts as 'heartbeat sent' because the status code is never checked.

#### Heartbeat URL never appears in output or logs (`url-never-exposed`, minScore 9)

The ADOPS_HEARTBEAT_URL value appears in no sensor SkipReason, exception text, Dagster config, run log, OTel export or MCP file read, and project_secret_values includes it so redact_secret_values masks it. 10 = a test asserts its absence from the failure text even when the underlying exception message contains the URL, and from the Definitions/config objects. 8 = the SkipReason texts and masking are tested. minScore is the acceptable bar.

Pass:
- A unit test raises an exception whose str() contains the URL from the fake opener and asserts that the URL is not a substring of the returned SkipReason text.
- A unit test sets ADOPS_HEARTBEAT_URL in a Project .env and asserts that `project_secret_values(project)` contains it and that `redact_secret_values` replaces it in a sample log line.
- `grep -rn 'HEARTBEAT_URL' src/adops/infrastructure/dagster_server.py` shows no read of the env var there. The URL only enters through the callable from interface/server.py.
- With the URL unset, project_secret_values does not contain an empty string, so redaction does not mangle every line.

Fails:
- The failure text is `f'heartbeat failed: {exc}'`, and URLError's message includes the full URL with its secret token.
- The URL is resolved once at definition build time and passed as a sensor tag or config value, so it shows in the Dagster UI.
- An unset URL adds '' to the secret set, and every log line becomes redacted noise.

#### Read on every tick; registered only when wired (`per-tick-read-and-registration`, minScore 8)

The URL is read from the Project .env on every tick, so a change takes effect without a daemon restart. HEARTBEAT_SENSOR is registered with minimum_interval_seconds=60 and DefaultSensorStatus.RUNNING only when heartbeat= is passed. 10 = both properties are pinned by tests, and the default build still registers only HISTORY_PURGE_SENSOR. 8 = registration and per-tick reading are tested. minScore is the acceptable bar.

Pass:
- A test in tests/unit/interface/test_server.py ticks the wired callable twice, changing the .env value between ticks, and asserts that the second ping goes to the new URL.
- A test asserts that the sensor in build_server_definitions(heartbeat=...) has minimum_interval_seconds == 60 and default_status == DefaultSensorStatus.RUNNING.
- The existing assertion in test_dagster_history_purge.py that only HISTORY_PURGE_SENSOR is registered with no options still passes, unchanged.
- `grep -rn 'urllib\|os.environ' src/adops/domain src/adops/application` prints nothing new.

Fails:
- interface/server.py reads the URL once in build and closes over the string, so rotating the dead-man's-switch URL needs a Server restart.
- The sensor is registered as STOPPED by default, so a fresh Server never pings until someone turns it on in the UI.
- The heartbeat sensor is always registered, so the 'only history purge' test is edited to expect two sensors.

Healer hint: If the URL leaks or a tick errors, make HeartbeatPinger catch BaseException subclasses of Exception broadly and return only type(exc).__name__, never str(exc), and read the .env inside the per-tick callable rather than at build time.

</details>

### Phase 3 — Send one Disk Alert and Recovery Notice

Technical ID: `disk-alert-sensor` · Server monitoring / Disk Alert · cross-cutting · medium

**Goal** — A Dagster sensor reads disk use for the filesystem that holds the Server folder (/project). When use crosses the threshold (ADOPS_DISK_ALERT_PERCENT, default 85), it sends exactly one Disk Alert through the existing alert webhook. Later ticks stay silent until use drops back below, which sends exactly one Recovery Notice. The alerted state is kept in the sensor cursor, so a daemon restart does not alert again.

**Why** — A filling disk is the most likely way a one-machine Server dies quietly, and the existing webhook already reaches the user. This is one slice across layers: a pure transition rule, two alert types with their webhook payloads, and a sensor that stores state in its cursor. It needs no Warehouse lock, so it works while the Warehouse is busy or unreachable.

**Changes**
- Add domain/disk_alert.py with a pure rule: decide_disk_alert(alerted: bool, used_percent: int, threshold: int). At or above the threshold and not yet alerted, it returns SEND_ALERT. Below the threshold and alerted, it returns SEND_RECOVERY. Otherwise it returns NOTHING. It reads no clock and does no I/O.
- Add DiskAlert and DiskRecoveredNotice dataclasses (used percent and threshold only, with no paths or hostnames) to the Alert union in application/alerts.py. Add a payload() case for each in webhook_alerts.py so the assert_never exhaustiveness check still passes.
- In dagster_server.py add a DISK_SENSOR constant and an optional `check_disk=` parameter (default None). The sensor reads the alerted flag from context.cursor, measures disk use, applies decide_disk_alert, sends through new public notify_disk_alert / notify_disk_recovered functions in application/alerts.py (the existing notify_* pattern, which wraps the private _notify), and updates the cursor only after a successful send. A failed send is retried on the next tick and reported by error type only.
- Measure with shutil.disk_usage on the Server folder (/project, the parent of ADOPS_PROJECT), not the container root. Compute use as used/(used+free), rounded up, to match the host's df Use% column.
- In interface/server.py, read ADOPS_DISK_ALERT_PERCENT with _whole_number (default 85) and add a 1-99 range check that raises ServerConfigError. Always pass the disk-check callable, like the freshness, worker-lost and dead-run callables in server.py; when no alert webhook URL is set, a tick measures nothing and returns a 'no alert webhook set' SkipReason.
- Unit-test every transition (cross, stay above, recover, stay below), the restart case (a cursor already saying 'alerted' sends nothing), a failed send, both payloads, and knob parsing including out-of-range values.
- Add a 'Disk Alert' entry to GLOSSARY.md.

**Files / areas**
- `src/adops/domain/disk_alert.py`
- `src/adops/application/alerts.py`
- `src/adops/infrastructure/webhook_alerts.py`
- `src/adops/infrastructure/dagster_server.py`
- `src/adops/interface/server.py`
- `GLOSSARY.md`
- `tests/unit/domain/test_disk_alert.py`
- `tests/unit/infrastructure/test_webhook_alerts.py`
- `tests/unit/infrastructure/test_dagster_server.py`
- `tests/unit/interface/test_server.py`

**How to verify**
- **One alert on crossing, one notice on recovery** — `uv run pytest tests/unit/domain/test_disk_alert.py -v` passes and covers (alerted=False, 85, 85) → SEND_ALERT, (True, 90, 85) → NOTHING, (True, 84, 85) → SEND_RECOVERY and (False, 50, 85) → NOTHING.
- **Cursor survives restart; failed sends retry** — A test builds the sensor context with cursor set to the 'alerted' value and use at 95%, ticks once, and asserts that zero alerts were sent.
- **Measures the Server folder's disk like df** — A test patches shutil.disk_usage to return total=100, used=80, free=15 and asserts that the measured value is 85 (ceil(80/95*100)), not 80.
- **Threshold knob validated; payloads carry no identifiers** — Tests in tests/unit/interface/test_server.py show that unset gives 85, '70' gives 70, and '0', '100', '-5' and 'abc' each raise ServerConfigError naming ADOPS_DISK_ALERT_PERCENT.

**Done when** — A DISK_SENSOR that sends exactly one Disk Alert when use of the Server folder's filesystem crosses ADOPS_DISK_ALERT_PERCENT, then exactly one Recovery Notice when use drops below, with no repeat after a restart; every transition is unit-tested., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g2: the domain rule, the payload cases, the sensor's cursor handling and the knob parsing are covered at 100% line and branch coverage.
- g6: domain/disk_alert.py is pure (no shutil, dagster or os.environ), and application/alerts.py gains only dataclasses. The disk reading stays in infrastructure, so test_domain_purity and test_application_purity stay green.
- g4: the sensor starts no run, and on CI runners disk use stays below 85%, so the e2e matrix is unchanged.

<details><summary>Reference — full rubric</summary>

#### One alert on crossing, one notice on recovery (`exactly-once-transitions`, minScore 8)

decide_disk_alert and the sensor send exactly one Disk Alert when use reaches the threshold and exactly one Recovery Notice when it drops below. Ticks that stay on the same side send nothing. 10 = the boundary (used == threshold alerts, threshold-1 recovers) and a flapping sequence (85, 84, 85) are pinned by tests. 8 = all four transitions are tested through the sensor with a fake sender. minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/domain/test_disk_alert.py -v` passes and covers (alerted=False, 85, 85) → SEND_ALERT, (True, 90, 85) → NOTHING, (True, 84, 85) → SEND_RECOVERY and (False, 50, 85) → NOTHING.
- A sensor test feeds disk readings 50, 86, 90, 95, 70, 60 into successive ticks with a recording sender and asserts that the sender received exactly [DiskAlert, DiskRecoveredNotice].
- `grep -n 'import' src/adops/domain/disk_alert.py` shows no shutil, os, dagster or datetime import.

Fails:
- The rule uses `used_percent > threshold`, so a disk at exactly 85% with the default threshold never alerts.
- The sensor sends a Disk Alert on every tick above the threshold because it re-reads the alerted flag from a local variable instead of the cursor.

#### Cursor survives restart; failed sends retry (`cursor-durability-and-retry`, minScore 8)

The alerted state lives in the sensor cursor. A restart with a cursor saying 'alerted' sends nothing while use stays high, and the cursor changes only after a successful send, so a failed send is retried on the next tick and reported by error type only. 10 = a missing or garbage cursor is treated as 'not alerted' without crashing, and is tested. 8 = the restart and failed-send cases are tested. minScore is the acceptable bar.

Pass:
- A test builds the sensor context with cursor set to the 'alerted' value and use at 95%, ticks once, and asserts that zero alerts were sent.
- A test makes the sender fail on the first tick and succeed on the second at 90% use. It asserts two send attempts, one delivered DiskAlert, and that the cursor is still 'not alerted' after tick one.
- The failed-tick SkipReason text contains the error type name and no URL or path (assert the webhook URL is not a substring).
- A test with cursor=None and one with cursor='garbage' each tick without raising.

Fails:
- The cursor is set to 'alerted' before the send, so a webhook outage swallows the only Disk Alert.
- The state is kept in a module-level variable, so a daemon restart at 90% sends a second Disk Alert.
- An unexpected cursor value raises json.JSONDecodeError, and the sensor errors on every tick after a Dagster upgrade changes the cursor format.

#### Measures the Server folder's disk like df (`measurement-matches-df`, minScore 8)

Use is measured with shutil.disk_usage on the Server folder (/project, the parent of ADOPS_PROJECT), not '/', as ceil(used*100/(used+free)), which matches df's Use% column. 10 = a test pins the rounding with values where total-based and used+free-based percentages differ, and pins the path passed. 8 = path and formula are tested. minScore is the acceptable bar.

Pass:
- A test patches shutil.disk_usage to return total=100, used=80, free=15 and asserts that the measured value is 85 (ceil(80/95*100)), not 80.
- A test patches shutil.disk_usage to return used=841, free=159 (84.1%) and asserts 85, which shows rounding up.
- A test asserts that disk_usage was called with the parent folder of ADOPS_PROJECT, not '/'.
- On any Linux or Mac host, a one-line script calling the measuring function on a folder prints a value within 1 of `df -P <folder> | awk 'NR==2{print $5}'`.

Fails:
- Use is computed as used/total, so on ext4 with 5% reserved blocks the sensor reads 80% while df says 85% and never alerts.
- round() is used instead of ceil, so 84.6% reads 85 while df says 85 but 85.2% also reads 85 when df says 86.
- disk_usage('/') is measured inside the container, which is the overlay root and not the bind-mounted /project volume.

#### Threshold knob validated; payloads carry no identifiers (`knob-and-payload-safety`, minScore 8)

ADOPS_DISK_ALERT_PERCENT defaults to 85, accepts 1-99, and raises ServerConfigError otherwise. DiskAlert and DiskRecoveredNotice payloads contain only used percent and threshold, with no path, hostname or mount point. 10 = non-numeric, 0, 100, negative and whitespace-padded inputs are each tested, and the payload keys are asserted exactly. 8 = default, out-of-range values and both payloads are tested. minScore is the acceptable bar.

Pass:
- Tests in tests/unit/interface/test_server.py show that unset gives 85, '70' gives 70, and '0', '100', '-5' and 'abc' each raise ServerConfigError naming ADOPS_DISK_ALERT_PERCENT.
- Tests in tests/unit/infrastructure/test_webhook_alerts.py assert the exact payload dict for DiskAlert and for DiskRecoveredNotice, and neither contains '/' or the substring 'project'.
- A test shows that with no alert webhook URL set, a disk-sensor tick sends nothing and returns a 'no alert webhook set' SkipReason, matching how the existing alert sensors behave.

Fails:
- The knob is parsed with int() and no range check, so ADOPS_DISK_ALERT_PERCENT=100 silently disables alerts.
- The payload message includes the measured path ('/project is 91% full'), which puts a Server path into chat channels and trial evidence.

Healer hint: If a restart or a failed webhook produces a second or missing alert, move the cursor update to after a successful _notify call and treat an unknown cursor as 'not alerted'.

</details>

### Phase 4 — Add clear() to Deploy State stores

Technical ID: `deploy-state-clear` · Deploy State · infrastructure · small

**Goal** — Add clear() to WarehouseDeployStateStore and WarehouseFingerprintStore. Each deletes every saved row for the Environment and does nothing when the table is missing. After both are cleared, the next deploy plans FULL for every Pipeline.

**Why** — Rollback needs to forget prod's saved Step Fingerprints and Deploy State so the next deploy reruns everything, and neither store can do that today. Doing it as its own phase keeps the Postgres and DuckDB store tests apart from the Rollback command.

**Changes**
- Add WarehouseDeployStateStore.clear(). It deletes every row of adops._adops_deploy_state (the marker and the seen record ids), does nothing when the table is missing, and wraps driver errors as WarehouseUnreachable.
- Add WarehouseFingerprintStore.clear(). It deletes every saved Step Fingerprint for the Environment, does nothing when the table is missing, and wraps driver errors as WarehouseUnreachable.
- Leave the application ports unchanged. Only the interface-level Rollback command calls clear(), so no use case needs it through a port.
- Test both methods on DuckDB and on Postgres (ADOPS_TEST_POSTGRES_DSN): rows are gone, a missing table is a no-op, and an unreachable Warehouse raises WarehouseUnreachable. Add one test that saves state, clears both stores, and asserts that plan_deploy returns FULL for every Pipeline.

**Files / areas**
- `src/adops/infrastructure/deploy_state_store.py`
- `src/adops/infrastructure/step_fingerprint_store.py`
- `tests/unit/infrastructure/test_deploy_state_store.py`
- `tests/unit/infrastructure/test_step_fingerprint_store.py`

**How to verify**
- **Cleared stores make the next deploy plan FULL** — `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_deploy_state_store.py tests/unit/infrastructure/test_step_fingerprint_store.py -k clear -v` passes, with parametrized duckdb and postgres cases.
- **Missing table and repeat clears are no-ops** — A test calls clear() on a fresh DuckDB file and a fresh Postgres database with no adops schema. Neither raises.
- **Driver errors wrapped; only this Environment cleared** — A test points the Postgres store at an unreachable DSN (e.g. port 1) and asserts that clear() raises WarehouseUnreachable. A DuckDB test with a locked or unreadable file does the same.

**Done when** — clear() on WarehouseDeployStateStore and WarehouseFingerprintStore, with DuckDB and Postgres tests showing that a deploy after both are cleared plans FULL for every Pipeline., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g2: both methods are covered on both engines at 100% line and branch coverage, which needs the Postgres service through ADOPS_TEST_POSTGRES_DSN, as the unit gate already does.
- g6: no domain or application file changes.

<details><summary>Reference — full rubric</summary>

#### Cleared stores make the next deploy plan FULL (`clear-forces-full-rerun`, minScore 8)

After clear() on both WarehouseDeployStateStore and WarehouseFingerprintStore, plan_deploy returns FULL for every Pipeline that previously planned a changed-only or skip result. 10 = shown on both DuckDB and Postgres with at least two Pipelines, one of which would otherwise be SKIP or CHANGED_ONLY before the clear. 8 = shown on one engine with a before/after contrast. minScore is the acceptable bar.

Pass:
- `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_deploy_state_store.py tests/unit/infrastructure/test_step_fingerprint_store.py -k clear -v` passes, with parametrized duckdb and postgres cases.
- The FULL-after-clear test first asserts that plan_deploy is not FULL for some Pipeline with saved state, then clears both stores, then asserts FULL for every Pipeline.
- After clear(), `load()` on each store returns the same empty value as a never-written store.

Fails:
- The test only asserts FULL after clear without first showing a non-FULL plan, so it would pass even if save() never stored anything.
- Only the marker row is deleted from _adops_deploy_state, and the seen record ids stay, so the next deploy skips Load Records it should reload.

#### Missing table and repeat clears are no-ops (`idempotent-and-missing-table-safe`, minScore 8)

clear() on a Warehouse where the table or the adops schema does not exist does nothing and raises nothing, and calling clear() twice is safe. It never creates the table as a side effect. 10 = the missing-schema and missing-table cases are both tested on both engines, and a test asserts the table still does not exist afterwards. 8 = missing table and double clear are tested. minScore is the acceptable bar.

Pass:
- A test calls clear() on a fresh DuckDB file and a fresh Postgres database with no adops schema. Neither raises.
- The same test then queries information_schema and asserts that _adops_deploy_state and the fingerprint table were not created.
- A test calls clear() twice in a row after saving state and asserts no exception and empty loads.

Fails:
- clear() calls the store's ensure-table helper first, so rolling back on a Warehouse that never deployed creates empty adops tables.
- On Postgres the missing-table check catches UndefinedTable but leaves the transaction aborted, so the next statement on the same connection fails.

#### Driver errors wrapped; only this Environment cleared (`error-wrapping-and-scope`, minScore 8)

Driver errors from either engine surface as WarehouseUnreachable, never as raw duckdb or psycopg exceptions. clear() removes only the rows that belong to the store's Environment where the table holds more than one Environment. 10 = unreachable is tested on both engines and a second Environment's rows provably survive. 8 = unreachable is tested and scope is correct for the table layout. minScore is the acceptable bar.

Pass:
- A test points the Postgres store at an unreachable DSN (e.g. port 1) and asserts that clear() raises WarehouseUnreachable. A DuckDB test with a locked or unreadable file does the same.
- If the fingerprint table carries an environment column, a test saves fingerprints for 'stage' and 'prod' in one Warehouse, clears the prod store, and asserts that the stage rows remain.
- `git diff --stat` for the phase touches no file under src/adops/domain or src/adops/application.

Fails:
- clear() runs `DELETE FROM adops._adops_step_fingerprints` with no environment filter, so rolling back prod wipes stage's fingerprints in a shared Warehouse.
- psycopg.OperationalError escapes from clear(), so the Rollback command later shows a raw traceback instead of a refusal.

Healer hint: If the Postgres missing-table test fails or leaves the connection aborted, check for the table with an information_schema query (or to_regclass) before the DELETE instead of catching the driver error after it.

</details>

### Phase 5 — Add adops server-rollback command

Technical ID: `server-rollback-command` · Server releases / Rollback · interface · medium

**Goal** — Running `adops server-rollback --server-dir <dir> --env prod` points the relative 'current' link at the previous kept release folder and clears the Environment's Step Fingerprints and Deploy State under the Warehouse-wide lock. It starts no run and never runs release cleanup. It refuses with a clear message, and changes nothing, when there is no previous release, when the previous release needs different Server config, or when any run is in progress.

**Why** — The Server can deploy forward but has no way back from a bad release. The release folders kept by cleanup already hold the previous code, so Rollback only needs to switch the link safely and force the next deploy to rerun fully.

**Changes**
- In release_folders.py, add a pure select_previous_release(entries, current) next to select_releases_to_delete, reusing _entry/ReleaseEntry stamps. It returns the newest entry whose stamp is older than current's, or None. Test the case where an old commit was redeployed, so 'current' is the oldest stamp and None is returned.
- Make _changed_server_config in release_command.py public (changed_server_config) so Rollback reuses it with the previous release folder standing in for the checkout. Keep server-release's behaviour and messages unchanged.
- Add interface/rollback_command.py with server_rollback(--server-dir, --env). Run the checks in this order: a previous release exists; changed_server_config(server_dir, releases/<prev>) is empty (otherwise refuse with the existing _see(...) form quoting an exact '## ' heading of upgrade-a-server.md); no run tagged for this Environment is NOT_FINISHED in DagsterInstance.get() (filter by the Environment the Server serves, so a shared metadata database's other Environment does not block it); then take build_warehouse_lock(warehouse, project, env, timeout=0) with no pipeline and refuse if it is busy.
- While holding the lock, call clear() on WarehouseFingerprintStore and WarehouseDeployStateStore, then switch_current(server_dir, prev). Clearing first is safe, because a cleared store alone only forces a full rerun. Print the commit rolled back from and to, say that the next deploy reruns every Pipeline, and say that the Dagster code location must be reloaded (the workflow does it; by hand, restart the daemon/webserver or use the reload step from the playbook). Never call release cleanup.
- Register server_rollback in cli.py so it appears as `server-rollback`, and update test_cli.py's command listing.
- Extend the playbook-anchor tests in test_release_command.py (or mirror them in test_rollback_command.py) so every 'see "<section>" in <playbook>.' in a Rollback refusal must be an exact '## ' heading.
- Test each refusal (no previous release, Server config changed, run in progress, lock busy) and check that 'current' and both stores are untouched after each. Test the success path: 'current' moves back, both stores are empty, and no run is launched.
- Add a 'Rollback' entry to GLOSSARY.md that says code is switched back but Warehouse data is not.

**Files / areas**
- `src/adops/infrastructure/release_folders.py`
- `src/adops/interface/release_command.py`
- `src/adops/interface/rollback_command.py`
- `src/adops/interface/cli.py`
- `GLOSSARY.md`
- `tests/unit/infrastructure/test_release_folders.py`
- `tests/unit/interface/test_rollback_command.py`
- `tests/unit/interface/test_release_command.py`
- `tests/unit/interface/test_cli.py`

**How to verify**
- **Every refusal leaves link and stores untouched** — `uv run pytest tests/unit/interface/test_rollback_command.py -v` passes and has one test per refusal: no previous release, config changed, run in progress, lock busy.
- **Picks the right previous release** — `uv run pytest tests/unit/infrastructure/test_release_folders.py -k previous -v` passes and includes a three-release case returning the middle one and a redeployed-oldest case returning None.
- **Success switches code, clears state, starts nothing** — A success test asserts that 'current' resolves to the previous release, that both stores load empty, and that the output contains both commit ids and the word 'rerun' (or the exact rerun sentence).
- **Refusal messages point at real playbook headings** — `uv run pytest tests/unit/interface/test_release_command.py -k 'anchor or heading' -v` passes, and the test collects at least one message from rollback_command.py (check by temporarily changing a cited heading in a scratch copy: the test fails).

**Done when** — An `adops server-rollback` command that switches 'current' to the previous kept release and clears that Environment's Step Fingerprints and Deploy State, or refuses with a clear message and no change in each of the three unsafe cases; all paths are unit-tested., and every check under *How to verify* passes its bar.

**Depends on** — Add clear() to Deploy State stores

**Guards**
- g2: every refusal branch and the success path are covered at 100% line and branch coverage. The playbook-anchor tests (test_stop_message_anchors_are_headings_in_the_playbooks and test_every_section_a_stop_message_quotes_is_a_heading_in_its_playbook) are extended to cover Rollback refusals, which cite only existing upgrade-a-server.md '## ' headings, and no heading is renamed.
- g6: select_previous_release is a pure function over ReleaseEntry values; the Dagster, lock and filesystem calls stay in infrastructure and interface.

<details><summary>Reference — full rubric</summary>

#### Every refusal leaves link and stores untouched (`refusals-change-nothing`, minScore 9)

For each unsafe case (no previous release, Server config changed, a NOT_FINISHED run, Warehouse lock busy) server-rollback exits non-zero with a clear message. The 'current' link target, both stores' rows and the release folders are byte-for-byte unchanged. 10 = every case asserts all three of link, stores and folder listing, and the checks run in the stated order (cheap filesystem checks before Dagster and lock). 8 = every case asserts the link and stores are unchanged. minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/interface/test_rollback_command.py -v` passes and has one test per refusal: no previous release, config changed, run in progress, lock busy.
- Each refusal test records `os.readlink(server_dir/'current')`, both stores' load() results and `sorted(os.listdir(server_dir/'releases'))` before the call, and asserts all three are equal afterwards.
- Each refusal test asserts a non-zero exit code from the CliRunner result.
- The lock-busy test holds the Warehouse lock from another holder and asserts that the command returns at once (timeout=0) rather than waiting.

Fails:
- The stores are cleared before the run-in-progress check, so a refused rollback still forces the next deploy to rerun everything.
- The lock is taken with the default timeout, so rollback hangs for minutes behind a running deploy instead of refusing.
- The config-changed refusal exits 0 with a warning, so the workflow step goes green.

#### Picks the right previous release (`previous-release-selection`, minScore 8)

select_previous_release returns the newest kept release whose stamp is older than current's, or None. When an old commit was redeployed and current is the oldest stamp, it returns None. The link stays relative. 10 = ties, non-release entries in releases/ and the redeploy case are each tested, and the new link is asserted relative. 8 = the normal and redeploy cases are tested and the link is relative. minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/infrastructure/test_release_folders.py -k previous -v` passes and includes a three-release case returning the middle one and a redeployed-oldest case returning None.
- A test puts a stray file (e.g. `.DS_Store`) or a non-stamp folder in releases/ and asserts that it is ignored.
- After a successful rollback test, `os.readlink(server_dir/'current')` does not start with '/'.

Fails:
- The previous release is chosen by directory listing order or mtime instead of the release stamp, so on a restored backup it picks the wrong folder.
- The function returns the second-newest entry overall, so when current is an old redeployed commit, rollback moves forward to a newer release.

#### Success switches code, clears state, starts nothing (`success-path-side-effects`, minScore 8)

On success the command clears both stores under the Warehouse-wide lock, switches 'current' to the previous release, prints the commit rolled back from and to plus a note that the next deploy reruns every Pipeline, launches no run and runs no release cleanup. 10 = the test proves the lock was held during the clear and switch, and that the release folder count is unchanged. 8 = the link moves, the stores are empty, and no run or cleanup happens. minScore is the acceptable bar.

Pass:
- A success test asserts that 'current' resolves to the previous release, that both stores load empty, and that the output contains both commit ids and the word 'rerun' (or the exact rerun sentence).
- The success test asserts that the fake Dagster instance received no submit_run or launch_run call.
- The success test asserts that the releases/ listing has the same entries before and after (no cleanup).
- `uv run adops server-rollback --help` lists `--server-dir` and `--env`, and `uv run adops --help` lists `server-rollback`.

Fails:
- The command reuses server-release's switch helper, which also runs select_releases_to_delete, so rolling back deletes the release you might roll forward to.
- switch_current runs before the stores are cleared and the clear then fails, which leaves old code running with new fingerprints that skip Steps it should rerun.

#### Refusal messages point at real playbook headings (`refusal-anchors-are-real-headings`, minScore 8)

Every 'see "<section>" in <playbook>.' in a Rollback refusal names an exact existing '## ' heading, enforced by the extended anchor tests. No existing heading was renamed. 10 = the anchor test discovers Rollback messages automatically rather than from a hand-kept list. 8 = the anchor tests include Rollback refusals. minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/interface/test_release_command.py -k 'anchor or heading' -v` passes, and the test collects at least one message from rollback_command.py (check by temporarily changing a cited heading in a scratch copy: the test fails).
- `git diff <phase-base> -- docs/playbooks/upgrade-a-server.md docs/playbooks/promotion.md | grep '^-## '` prints nothing.

Fails:
- The config-changed refusal cites 'Upgrade the Server' when the heading is 'Upgrade a Server', and the anchor test only scans release_command.py, so the broken pointer ships.

Healer hint: If a refusal test finds a changed store or link, reorder server_rollback so every check (previous release, config diff, NOT_FINISHED runs, lock with timeout=0) runs before any clear() or switch_current call.

</details>

### Phase 6 — Add the prod rollback workflow template

Technical ID: `rollback-workflow-template` · Generated Project workflows · interface · small

**Goal** — adops init and adops upgrade write an approval-gated adops-prod-rollback.yml workflow. It runs `adops server-rollback` on the prod runner and then reloads the Dagster code location.

**Why** — Prod changes in an adops Project go through GitHub workflows guarded by the 'prod' environment's reviewers, so Rollback needs a button there too. Files in templates/github/workflows are picked up by init and upgrade automatically, so only the template and its tests change.

**Changes**
- Add templates/github/workflows/adops-prod-rollback.yml modelled on adops-prod.yml: on workflow_dispatch only; runs-on [self-hosted, adops-prod]; environment prod; concurrency group adops-prod (the same as the prod deploy, so the two never overlap); permissions contents: read.
- Make its main step run `docker compose --project-directory "$ADOPS_SERVER_DIR" --profile server run --rm --no-deps -T dagster_daemon adops server-rollback --server-dir /project --env prod`, then copy adops-prod.yml's GraphQL code-location reload step.
- In test_init_command.py, add the file to WORKFLOW_FILES. Update test_only_the_prod_deploy_waits_for_reviewer_approval so both adops-prod.yml and adops-prod-rollback.yml must carry environment prod and no other workflow may. Add a content test for workflow_dispatch, the runner labels, the concurrency group, the server-rollback command and the reload step.
- Update any exact file-set listing in test_init_command.py and test_upgrade_command.py so upgrade is shown to write the new workflow.
- Add github/workflows/adops-prod-rollback.yml to the 'Project templates ship in the wheel' file list in ci.yml.

**Files / areas**
- `src/adops/templates/github/workflows/adops-prod-rollback.yml`
- `tests/unit/interface/test_init_command.py`
- `tests/unit/interface/test_upgrade_command.py`
- `.github/workflows/ci.yml`

**How to verify**
- **Gated by prod reviewers and manual only** — `uv run pytest tests/unit/interface/test_init_command.py -k 'reviewer or rollback' -v` passes, and test_only_the_prod_deploy_waits_for_reviewer_approval names both adops-prod.yml and adops-prod-rollback.yml.
- **Shares the prod deploy concurrency group** — A test in test_init_command.py loads both templates and asserts that their `concurrency.group` values are equal and `cancel-in-progress` is equal (and not true).
- **Runs server-rollback, then reloads only on success** — A content test asserts that the rollback step's run text contains the compose command above with `"$ADOPS_SERVER_DIR"` quoted.
- **init and upgrade both deliver the file** — `uv run pytest tests/unit/interface/test_upgrade_command.py -v` passes and includes an assertion that `.github/workflows/adops-prod-rollback.yml` appears after upgrading a Project that lacked it.

**Done when** — A generated adops-prod-rollback.yml (workflow_dispatch, runs-on adops-prod, environment prod, adops-prod concurrency group, server-rollback then code-location reload) that init and upgrade write, asserted by the template tests and shipped in the wheel., and every check under *How to verify* passes its bar.

**Depends on** — Add adops server-rollback command

**Guards**
- g3: the new template is added to ci.yml's 'Project templates ship in the wheel' list in this same phase.
- g2: WORKFLOW_FILES and the prod-approval test in test_init_command.py are updated to expect the rollback workflow with environment prod, not weakened. The generic workflow checks (no ${{ in run, no secrets., pinned actions, quoted $ADOPS_SERVER_DIR) apply to the new file unchanged.

**Rollback** — Delete the template and revert the test and ci.yml lines. Projects that already ran adops upgrade keep the file and can delete it by hand; it does nothing until someone dispatches it.

<details><summary>Reference — full rubric</summary>

#### Gated by prod reviewers and manual only (`approval-gated-manual-only`, minScore 9)

adops-prod-rollback.yml triggers only on workflow_dispatch and declares `environment: prod` on its job. Only it and adops-prod.yml carry environment prod among the generated workflows. 10 = the test parses the YAML (not substring match) and asserts the `on:` keys are exactly {workflow_dispatch}. 8 = the trigger and environment are asserted. minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/interface/test_init_command.py -k 'reviewer or rollback' -v` passes, and test_only_the_prod_deploy_waits_for_reviewer_approval names both adops-prod.yml and adops-prod-rollback.yml.
- `python -c "import yaml,sys; d=yaml.safe_load(open('src/adops/templates/github/workflows/adops-prod-rollback.yml')); print(list((d.get('on') or d.get(True)).keys()))"` prints `['workflow_dispatch']`.
- The same parse shows `permissions: {contents: read}` and `runs-on: [self-hosted, adops-prod]`.

Fails:
- The template copies adops-prod.yml's `on: push` block, so every push to main also rolls prod back.
- environment: prod is placed at the workflow top level instead of on the job, where GitHub ignores it, so no reviewer approval is asked.

#### Shares the prod deploy concurrency group (`no-overlap-with-deploy`, minScore 8)

The rollback workflow uses the same concurrency group as adops-prod.yml with the same cancel-in-progress setting, so a rollback and a deploy never run at the same time and neither cancels the other mid-run. 10 = the test reads the group from adops-prod.yml and compares, rather than hard-coding a string. 8 = the group string and cancel-in-progress are asserted. minScore is the acceptable bar.

Pass:
- A test in test_init_command.py loads both templates and asserts that their `concurrency.group` values are equal and `cancel-in-progress` is equal (and not true).
- `grep -n 'concurrency' -A2 src/adops/templates/github/workflows/adops-prod-rollback.yml` shows group adops-prod.

Fails:
- The group is `adops-prod-rollback`, so a rollback can switch 'current' while the deploy job is still running Steps from the newer release.
- cancel-in-progress: true is set, so dispatching a rollback kills a half-finished deploy.

#### Runs server-rollback, then reloads only on success (`rollback-then-reload-commands`, minScore 8)

The main step runs exactly `docker compose --project-directory "$ADOPS_SERVER_DIR" --profile server run --rm --no-deps -T dagster_daemon adops server-rollback --server-dir /project --env prod`. It is followed by adops-prod.yml's code-location reload step, which runs only if the rollback step succeeded. 10 = the reload step is asserted identical to adops-prod.yml's and the test asserts it has no `if: always()` or continue-on-error. 8 = both commands are asserted. minScore is the acceptable bar.

Pass:
- A content test asserts that the rollback step's run text contains the compose command above with `"$ADOPS_SERVER_DIR"` quoted.
- A test asserts that the reload step's `run` equals the reload step's `run` in adops-prod.yml.
- A test asserts that neither step has `if:` set to always() and neither has `continue-on-error: true`.
- The existing generic workflow checks (no `${{` inside run, no `secrets.`, pinned actions) run over the new file: `uv run pytest tests/unit/interface/test_init_command.py -v` passes with the file in WORKFLOW_FILES.

Fails:
- The reload step is marked `if: always()` (copied from a cleanup step), so after a refused rollback Dagster still reloads, which hides the refusal under a green run.
- The command omits `-T`, so `docker compose run` asks for a TTY on the self-hosted runner and fails.

#### init and upgrade both deliver the file (`init-and-upgrade-write-it`, minScore 8)

`adops init` writes the rollback workflow into a new Project, and `adops upgrade` adds it to a Project created before it existed. The wheel contains it. 10 = the upgrade test starts from a Project without the file and asserts it is reported as written. 8 = both commands are tested to write it. minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/interface/test_upgrade_command.py -v` passes and includes an assertion that `.github/workflows/adops-prod-rollback.yml` appears after upgrading a Project that lacked it.
- In a temp folder, `uv run adops init demo` then `ls demo/.github/workflows/adops-prod-rollback.yml` succeeds.
- The CI 'Project templates ship in the wheel' step lists `github/workflows/adops-prod-rollback.yml` and passes (guard g3).

Fails:
- The upgrade test's exact file set is updated, but the starting Project in the test already contains the file, so upgrade adding it is never proved.

Healer hint: If the approval or concurrency tests fail, copy the job header (runs-on, environment, concurrency, permissions) verbatim from adops-prod.yml, change only the trigger to workflow_dispatch and the run command, and assert by YAML parse instead of substring.

</details>

### Phase 7 — Write and prove the single-VM production playbook

Technical ID: `single-vm-playbook-trial` · Operations playbooks / Single-VM production · cross-cutting · medium

**Goal** — A new docs/playbooks/run-production-on-one-vm.md takes a user from an empty machine to an operated prod Server, with Heartbeat, Disk Alert and Rollback set up. It has been followed end to end on the AWS Trial Machine, and only hand-checked, guard-clean results are recorded in it.

**Why** — Production operations are only trustworthy once tried on a real machine. The trial proves the reboot, the dead-Server Heartbeat alert, the disk reading against host df, and the rollback-then-full-rerun cycle. The playbook links to the existing promotion, backup and upgrade playbooks instead of repeating them.

**Changes**
- Write run-production-on-one-vm.md with '## ' sections: Before you start; Install the Server (link promotion.md for the runner and the prod environment, and tell users to set required reviewers on 'prod' because Rollback is a one-click prod button); Set up the Heartbeat (ADOPS_HEARTBEAT_URL in .env, the user's own dead-man's-switch service, a grace period of a few minutes, and that a stuck-but-ticking daemon is not caught); Set up the Disk Alert (ADOPS_DISK_ALERT_PERCENT, measures the disk holding the Server folder); Roll back a bad release (the workflow and the CLI, with the code-location reload step for the manual CLI path, refusal cases, data is not rolled back, the next deploy reruns fully); After a reboot; Back up and upgrade (links to back-up-and-restore-a-server.md and upgrade-a-server.md); Recorded trial.
- Add one link from promotion.md to the new playbook. Do not rename any existing '## ' heading, because the release-command anchor tests quote them.
- Run the trial on the AWS Trial Machine over SSH: install from the playbook; reboot and confirm the Server returns by itself (re-arm the scheduled shutdown as in h25); stop the daemon and confirm the outside service alerts on missed Heartbeats; fill the disk with scripts/soak/faults.sh disk-full, compare the sensor's reading with host df, and confirm one Disk Alert in alert_receiver.py, then one Recovery Notice after the file is removed; deploy a new release, run server-rollback, then deploy again and confirm every Pipeline reruns in full.
- Keep raw evidence in the git-ignored soak-evidence/ folder. Record only hand-checked outcomes in 'Recorded trial', with no hostnames, IPs, account ids or .env values.
- Run `uv run python scripts/identifier_guard.py` before committing, and record any fix the trial forced as its own small code change with tests. A trial-forced fix larger than a small, tested change stops the phase and goes to replan instead of being folded in.

**Files / areas**
- `docs/playbooks/run-production-on-one-vm.md`
- `docs/playbooks/promotion.md`

**How to verify**
- **Committed docs carry no identifiers** — `uv run python scripts/identifier_guard.py; echo $?` prints 0 on the phase commit.
- **Each recorded outcome has checkable raw evidence** — Count the Disk Alert and Recovery Notice in the receiver log by the exact message text phase 2's payload() produces (e.g. `grep -cF '<disk alert text>' soak-evidence/<subfolder>/alert_receiver.log`): each count is 1 over the whole disk-full run (no repeats).
- **Every command and knob in the playbook exists** — For each `ADOPS_*` name in the playbook, `grep -rn <name> src/adops` finds at least one hit (at least ADOPS_HEARTBEAT_URL and ADOPS_DISK_ALERT_PERCENT).
- **AWS resources removed after the trial** — After `scripts/trial-ec2.sh down`, `scripts/trial-ec2.sh status` (or a describe-instances filter on the trial tag) reports no running or stopped trial instance.

**Done when** — docs/playbooks/run-production-on-one-vm.md, whose 'Recorded trial' section records a guard-clean, hand-checked AWS run covering install, reboot recovery, a missed-Heartbeat alert, one Disk Alert then one Recovery Notice, and rollback followed by a full-rerun deploy., and every check under *How to verify* passes its bar.

**Depends on** — Add Identifier Guard scan, hook and CI step, Send Server Heartbeat pings from a sensor, Send one Disk Alert and Recovery Notice, Add adops server-rollback command, Add the prod rollback workflow template

**Guards**
- g7: raw trial output stays in git-ignored soak-evidence/; only hand-checked results go into the playbook, and identifier_guard.py must pass on it before commit.
- g2: existing '## ' headings in upgrade-a-server.md and promotion.md are not renamed, so the playbook-anchor tests in test_release_command.py and the Rollback refusal anchors stay valid; any first-run fix keeps 100% coverage.
- g4: if a first-run fix touches the Server, the e2e matrix must stay green within its 20-minute jobs.

**Rollback** — The user runs scripts/trial-ec2.sh down to remove every AWS resource; the $15 budget and the scheduled 72 h shutdown cap cost if teardown is missed. A failed trial records nothing in the playbook.

<details><summary>Reference — full rubric</summary>

#### Committed docs carry no identifiers (`playbook-guard-clean`, minScore 9)

The committed playbook, the promotion.md change and any trial-forced code change contain no hostname, IP, account id or .env value, and raw trial output exists only in the git-ignored soak-evidence/ folder. 10 = the guard passes and no soak-evidence path is tracked, with the guard run on staged content at commit time. 8 = the guard exits 0 on the tree. minScore is the acceptable bar.

Pass:
- `uv run python scripts/identifier_guard.py; echo $?` prints 0 on the phase commit.
- `git ls-files soak-evidence | wc -l` prints 0, and `git check-ignore soak-evidence/x` prints the path.
- `grep -nE 'ec2-|amazonaws|\b[0-9]{12}\b' docs/playbooks/run-production-on-one-vm.md` prints nothing (except the allowlisted Canonical owner id if it is quoted).

Fails:
- The Recorded trial pastes a `df -h` excerpt whose Filesystem column shows the instance's private DNS name ip-172-31-x-x.ec2.internal; the guard misses it only if the compute.internal pattern was skipped.
- The heartbeat check URL from the dead-man's-switch service is quoted in the 'Set up the Heartbeat' example instead of a placeholder.

#### Each recorded outcome has checkable raw evidence (`trial-evidence-backs-claims`, minScore 8)

Each outcome in 'Recorded trial' (install, reboot recovery, missed-Heartbeat alert, one Disk Alert then one Recovery Notice, rollback then full-rerun deploy) is backed by a file in soak-evidence/<subfolder> that a command can check. 10 = the counts are exact and the disk reading matches host df within 1 point. 8 = every outcome has a matching evidence file. minScore is the acceptable bar.

Pass:
- Count the Disk Alert and Recovery Notice in the receiver log by the exact message text phase 2's payload() produces (e.g. `grep -cF '<disk alert text>' soak-evidence/<subfolder>/alert_receiver.log`): each count is 1 over the whole disk-full run (no repeats).
- A captured `df -P /project`-equivalent output and the sensor's SkipReason or alert payload in soak-evidence/<subfolder> show used percents that differ by at most 1.
- The post-rollback deploy log in soak-evidence/<subfolder> shows FULL (or the full-rerun wording) for every Pipeline, and `grep -c` for changed-only or skipped Steps in that log prints 0.
- soak-evidence/<subfolder> holds a capture of the dead-man's-switch service's alert (screenshot or email/notification text) timestamped after the daemon was stopped, and the Dagster sensor ticks resume after the reboot capture.

Fails:
- The disk was filled, one Disk Alert arrived, and the trial was recorded as passed, but the file was removed and the Recovery Notice was never checked, so the receiver log shows 1 alert and 0 recoveries.
- After rollback the next deploy was run against an unchanged release, and the log shows Steps skipped, but the playbook still says 'every Pipeline reran in full'.
- The reboot step ran but the scheduled shutdown was not re-armed, and that is not noticed until the instance outlives the 72 h cap.

#### Every command and knob in the playbook exists (`playbook-matches-shipped-code`, minScore 8)

Every env var, CLI command, flag, workflow file name and linked playbook section the playbook names exists in the shipped code and docs, and it states the operating limits: a stuck-but-ticking daemon is not caught, Rollback does not roll back Warehouse data, the next deploy reruns fully, and reviewers must be set on 'prod'. 10 = a reader can copy each command as written, and every link resolves to an existing file and '## ' heading. 8 = the names and links are correct and the limits are stated. minScore is the acceptable bar.

Pass:
- For each `ADOPS_*` name in the playbook, `grep -rn <name> src/adops` finds at least one hit (at least ADOPS_HEARTBEAT_URL and ADOPS_DISK_ALERT_PERCENT).
- Every flag in the playbook's `adops server-rollback` example appears in `uv run adops server-rollback --help`, and `ls src/adops/templates/github/workflows/adops-prod-rollback.yml` succeeds.
- Each relative link in run-production-on-one-vm.md points to an existing file, and each `#anchor` matches a '## ' heading in that file (check with a short script or by grep).
- `grep -niE 'stuck|not rolled back|data is not|required reviewers' docs/playbooks/run-production-on-one-vm.md` finds the limit statements, and promotion.md contains a link to run-production-on-one-vm.md.
- `git diff <phase-base> -- docs/playbooks | grep '^-## '` prints nothing, so the anchor tests (guard g2) stay green.

Fails:
- The playbook tells users to set `ADOPS_DISK_ALERT_PCT`, a name the Server never reads, so the alert silently stays at 85%.
- The rollback section claims the command 'restores the previous data', which contradicts the Rollback glossary entry and misleads an operator after a bad Load.

#### AWS resources removed after the trial (`trial-machine-torn-down`, minScore 8)

The trial ends with scripts/trial-ec2.sh down, and no Trial Machine resource is left running. 10 = the teardown output and an empty resource listing are both captured in soak-evidence/. 8 = the resource listing after teardown is empty. minScore is the acceptable bar.

Pass:
- After `scripts/trial-ec2.sh down`, `scripts/trial-ec2.sh status` (or a describe-instances filter on the trial tag) reports no running or stopped trial instance.
- The teardown output is saved in soak-evidence/<subfolder>/teardown.txt and contains no error line (`grep -ci error` prints 0).

Fails:
- The instance is terminated, but the security group or EBS snapshot made for the disk-full test is left behind and keeps billing against the $15 budget.

Healer hint: If the Disk Alert or Recovery Notice counts are not exactly 1, rerun only the disk-full fault with alert_receiver.py capturing from before the fill until after the file is removed and the next sensor tick fires, then record the counts from that one log.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: alert webhook sender | present. WebhookAlertSender POSTs Slack-style JSON through stdlib urllib (urlopen, 10s timeout, http/https only). payload() is a `match` over the Alert union with assert_never. _notify returns only the error type, never the URL. | src/adops/infrastructure/webhook_alerts.py | Add DiskAlert and DiskRecoveredNotice dataclasses to the Alert union in application/alerts.py, plus a payload() case for each, or assert_never fails the type check. Send them through the existing _notify so a failure is reported by error type only. |
| needs: HTTP client for Heartbeat | present. There is no requests or httpx dependency; urllib.request is the only HTTP client. WebhookAlertSender is POST-only and tied to the Alert type. | src/adops/infrastructure/webhook_alerts.py | Write a small infrastructure HeartbeatPinger that sends a GET with urllib (same scheme check and timeout). Do not add a dependency. Catch every error and report only its type, because the URL is a secret. |
| needs: sensor registration | present. build_server_definitions always adds _history_purge_sensor. It adds the freshness, worker-lost and dead-run sensors only when their callable is passed. Each sensor is SensorDefinition(minimum_interval_seconds, DefaultSensorStatus.RUNNING) returning SkipReason, with names in constants such as DEAD_RUN_SENSOR. | src/adops/infrastructure/dagster_server.py | Add optional heartbeat=/check_disk= parameters (default None) and HEARTBEAT_SENSOR/DISK_SENSOR constants following the same pattern. test_dagster_history_purge.py:297 asserts the sensor list equals [HISTORY_PURGE_SENSOR] when no option is given, so the new sensors must stay optional. |
| needs: .env knob parsing | present. load_definitions(environ) reads ADOPS_FRESHNESS_CHECK_SECONDS, ADOPS_DEAD_RUN_CHECK_SECONDS and ADOPS_RUN_HISTORY_DAYS from os.environ through _whole_number(), which raises ServerConfigError. Compose passes .env to the container with env_file, so os.environ changes only when the container is recreated. Secrets (the webhook URL) are read per tick with project_env(project). | src/adops/interface/server.py | Read the disk threshold and heartbeat interval with _whole_number (the threshold also needs a 1-99 check). Read ADOPS_HEARTBEAT_URL per tick with project_env(project), like the webhook URL, so it never enters Dagster config. |
| needs: restart-proof one-alert state (Disk Alert) | present, but tied to the Warehouse. The Stale Alert state lives in adops._adops_freshness_state inside the Environment's Warehouse (WarehouseFreshnessStore, with an AlertedState domain type). On DuckDB a tick needs the Warehouse file lock (timeout=0, skipped while busy). No sensor in the repo uses a Dagster sensor cursor today. | src/adops/infrastructure/freshness_state_store.py | Settle where Disk Alert state is kept. Options are a Dagster sensor cursor (in the metadata Postgres, survives restarts, needs no Warehouse lock) or a small file under the shared .adops/. Warehouse state would make the disk check depend on the DuckDB lock and on the Warehouse being reachable. |
| needs: domain pattern for one-alert-then-recovery | present. domain/freshness.py holds AlertedState, and application/freshness_check.py decides the alert and recovery transitions with an injected Clock. The domain reads no clock (g6). | src/adops/application/freshness_check.py | Model the Disk Alert as a pure domain decision, (previous state, usage %, threshold) → alert, recover or nothing, with a thin application function. Reading the disk (shutil.disk_usage on /project) stays in infrastructure or interface, behind a port. |
| needs: disk path in the container | present. The dagster_daemon service bind-mounts ./ (the Server folder) at /project, with ADOPS_PROJECT=/project/current. shutil.disk_usage('/project') therefore reads the host filesystem that holds the Server folder. | src/adops/templates/plain/docker-compose.yml | Measure the parent of the ADOPS_PROJECT folder, or /project, not the container's overlay root. The trial must compare the reading with the host's df. |
| needs: masking of a new .env URL | missing. project_secret_values() returns only adops.yaml Secret Reference values (alert_webhook_env plus warehouse, source and target passwords). A plain ADOPS_HEARTBEAT_URL in .env would not be redacted by redact_secret_values in run logs, OTel export or MCP file reads. | src/adops/interface/project_secrets.py | Either add the heartbeat env value to project_secret_values (unit-tested), or make the heartbeat a Secret Reference (e.g. heartbeat_url_env in adops.yaml, like alert_webhook_env). Never put the URL in a SkipReason or print it. |
| needs: release folders and previous-release ordering | present. releases/<commit> plus a relative 'current' link. current_release() reads the link, switch_current() swaps it atomically, and select_releases_to_delete keeps the newest 3 plus current plus in-use folders. Age comes from the lstat mtime of each release's .adops symlink (_entry), not from the folder mtime or the commit. | src/adops/infrastructure/release_folders.py | Pick 'previous' as the newest entry whose stamp is older than current's, by reusing _entry/ReleaseEntry; add a pure function next to select_releases_to_delete. Caveat: prepare_release leaves an existing folder (and its stamp) untouched, so redeploying an old commit leaves 'current' older than the others. Define and test that case. |
| needs: Server-config refusal reuse | present. In release_command, _changed_server_config(server_dir, checkout) compares Dockerfile, docker-compose.yml and server/*.yaml at the Server folder root with a checkout. Release folders are full copies (minus .git, .env and .adops), so the previous release folder can stand in for the checkout. The refusal text quotes upgrade-a-server.md headings. | src/adops/interface/release_command.py | Have Rollback call _changed_server_config(server_dir, server_dir/releases/<prev>) and refuse with the same 'see "<heading>" in <playbook>.' form. Move the helper to a shared spot or make it public rather than duplicating it. |
| needs: in-progress-run safety | present. in_use_release_folders(instance, releases) returns the folder names unfinished runs are reading, from the adops/release tag, plus an untagged_run_in_progress flag. server-release uses it only to limit cleanup, never to refuse. | src/adops/infrastructure/dagster_server.py | Rollback can refuse when any NOT_FINISHED run exists (or when current is in use, or an untagged run exists), using DagsterInstance.get(); DAGSTER_HOME=/project/server in the container. It should also take the Warehouse-wide lock while clearing state. |
| needs: clear Deploy State / Step Fingerprints | missing. WarehouseDeployStateStore has load, save_seen_records and save_marker, with no clear. WarehouseFingerprintStore has load, save and forget(pipeline, steps) only. There is no method to clear an Environment. | src/adops/infrastructure/deploy_state_store.py | Add clear() to both stores (DELETE all rows, or a no-op when the table is missing), add them to the DeployStateStore and StepFingerprintStore ports in application/ports.py, and cover both with Postgres and DuckDB unit tests. Errors must be wrapped as WarehouseUnreachable. |
| needs: deploy with no saved state reruns fully | present. plan_deploy returns FULL when the marker changed (a missing marker counts as changed), when there are unseen record ids, or when no fingerprints are saved. _load returns DeployState(None) when the table is missing. Dropped seen ids just look unseen, which also means FULL; the record files are not reapplied. | src/adops/domain/deploy_rerun.py | Clearing both stores is enough to force a full rerun, with no domain change. Add a test that a deploy after the clear plans FULL for every Pipeline. |
| needs: locks deploy takes | present. Each Pipeline run holds warehouse_lock(..., pipeline=name): a per-Pipeline advisory lock on Postgres, a file flock on DuckDB. save_settings_marker takes the Warehouse-wide lock (pipeline=None), which excludes every run. The default wait is 30 min. | src/adops/infrastructure/warehouse_lock.py | Rollback should clear state under build_warehouse_lock(warehouse, project, 'prod', timeout) with no pipeline, preferably a short or zero timeout so it refuses rather than waits. |
| needs: CLI home for Rollback | present. interface/cli.py registers each command function with app.command(), and function names become dashed commands (server_release → server-release, server_recover → server-recover). Each command lives in its own interface/*_command.py. | src/adops/interface/cli.py | Add interface/rollback_command.py, e.g. server_rollback(--server-dir, --env prod), registered in cli.py. test_cli.py likely lists the commands and should be checked. |
| needs: workflow template conventions | present. adops-prod.yml runs `docker compose --project-directory "$ADOPS_SERVER_DIR" --profile server run --rm --no-deps -T dagster_daemon adops ...` with --server-dir /project and --project /project/current. It sets runs-on [self-hosted, adops-prod], environment prod, concurrency group adops-prod and permissions contents: read, and reloads the code location through the GraphQL curl step. | src/adops/templates/github/workflows/adops-prod.yml | Model adops-rollback(-prod).yml on this: workflow_dispatch, the same runner, environment, concurrency group (so it serialises with deploys) and permissions. After the switch, reload the code location (copy the reload step), or Dagster keeps serving the old release. |
| needs: adops upgrade owned-file listing | present. adops_owned_files() adds every file in templates/github/workflows automatically. Both init and upgrade write it, so a new template is picked up with no code change. | src/adops/interface/project_files.py | Just drop the new yml into templates/github/workflows/. Name it adops-*.yml so the upgrade docstring's 'adops-*.yml workflows' stays true. |
| conflict: template tests pin the workflow set | test_init_command.py hard-codes WORKFLOW_FILES = {pull-request, stage, prod}. test_only_the_prod_deploy_waits_for_reviewer_approval asserts the files equal that set and that only adops-prod.yml jobs have environment prod. Listing tests (line ~778) also compare exact file sets. | tests/unit/interface/test_init_command.py | Update WORKFLOW_FILES and the approval test so the rollback workflow is also expected to carry environment prod. Add rollback-specific content tests (workflow_dispatch, runner, command). The generic tests (no ${{ in run, no secrets., pinned actions, quoted $ADOPS_SERVER_DIR) will apply automatically. |
| guard g3: templates ship in wheel | The ci.yml 'Project templates ship in the wheel' step lists github/workflows/adops-pull-request.yml, adops-stage.yml and adops-prod.yml explicitly. | .github/workflows/ci.yml | Add the new rollback workflow file to that list in ci.yml in the same phase that adds the template. |
| guard g2: coverage scope | Coverage has source=["adops"] with fail_under 100 and branch coverage, and there are no unit tests for scripts/. Ruff lints the whole repo, scripts/ included. | pyproject.toml | The new sensors, pinger, store clear() methods and Rollback command need 100% branch coverage. An Identifier Guard script in scripts/ escapes the coverage gate but not ruff; give it its own tests (e.g. tests/unit/test_identifier_guard.py) so false-positive rules are pinned. |
| guard g6: domain/application purity | The domain and application layers import no dagster, typer, os.environ or clock; the existing freshness logic uses an injected Clock. shutil.disk_usage and urllib are I/O. | src/adops/application/alerts.py | Keep disk reading, HTTP pings and env reading in infrastructure or interface. Threshold and transition rules, and the 'previous release' choice if domain-worthy, stay pure. |
| guard playbook-anchor test (missing from guards file) | test_release_command.py has test_stop_message_anchors_are_headings_in_the_playbooks and test_every_section_a_stop_message_quotes_is_a_heading_in_its_playbook. They assert that every 'see "<section>" in <playbook>.' quoted by a refusal is a '## ' heading in that playbook. | tests/unit/interface/test_release_command.py | Rollback refusal messages that cite playbook sections must match exact '## ' headings in the new single-VM playbook or upgrade-a-server.md, with a matching test. Renaming the existing headings breaks this guard. |
| guard g7: no identifiers in playbooks | soak-evidence/ is git-ignored (.gitignore line 11) and already holds h25 evidence. .env is NOT in this repo's root .gitignore; only the Project templates' gitignore lists it. No .env exists in the tool repo checkout today. | .gitignore | Add .env (and any heartbeat evidence) to the root .gitignore. Decide which local .env paths the pre-commit hook reads values from, since none exist in the repo by default (e.g. a configurable path list). |
| needs: git hooks / pre-commit setup | missing. There is no .pre-commit-config.yaml, no .githooks/, core.hooksPath is unset, and .git/hooks holds only samples. | .git/hooks | Ship a committed hook script (e.g. .githooks/pre-commit calling the guard script) plus a documented one-time `git config core.hooksPath .githooks`. Do not add a pre-commit framework dependency. |
| needs: CI slot for Identifier Guard | present. The ci.yml 'unit' job runs checkout → setup-uv → uv sync --locked → 'Lint' (uv run ruff check) → unit tests → wheel check. There is no separate lint job. | .github/workflows/ci.yml | Add an 'Identifier Guard' step right after Lint in the unit job (e.g. uv run python scripts/identifier_guard.py). test_init_command parses ci.yml for action pins, so keep any new uses: pinned the same way. |
| conflict: existing identifier-like strings in docs | There are 165 tracked md/docs files. IPv4: only 127.x (193) and 0.x (19) in ~20 files. 12-digit numbers: 7 hits in horizon-20 roadmap md/json and archive/discoveries-through-horizon-21.md, all the public Canonical AMI owner id. One compact 'T<12 digits>Z' timestamp in run-stage-and-prod-on-a-mac.md. Partial 'ec2-N-N-…' examples and ec2/amazonaws regex text in horizon-20/25 roadmap md/json. Values redacted. | docs/roadmaps/agentic-dataops/horizons/horizon-20-duckdb-server-trial-on-aws-roadmap.md | The guard needs an allowlist for the Canonical owner id (or the docs must reword it) and word-boundary rules so timestamps pass. Regex text in roadmaps describing the guard itself must not trip it. Run the guard over the current tree in the same phase that adds it. |
| conflict: guard scope includes JSON roadmaps | docs/** includes 86 tracked roadmap .json/.status.json files, and the stage .tmp files are untracked but not ignored. 'Committed docs (docs/** and markdown)' therefore covers JSON plans that quote grep patterns and AMI ids. | docs/roadmaps/agentic-dataops | Decide whether the guard scans all files under docs/ or only *.md, and whether the hook checks staged docs/roadmaps/.tmp files. Either way the allowlist must handle the roadmaps. |
| conflict: glossary bans 'heartbeat' | GLOSSARY.md's Run Liveness Lock entry says '_Avoid_: heartbeat, run lock'. The task introduces 'Heartbeat' as a new term with a different meaning. | GLOSSARY.md | Add glossary entries for Heartbeat, Disk Alert, Rollback and Identifier Guard. Amend the Run Liveness Lock _Avoid_ line so it does not contradict the new term, which avoids reviewer confusion. |
| needs: playbooks for single-VM production | present but partial. promotion.md covers runner setup, prod environment with required reviewers (Step 5), release folders, Server-config changes, 'After a reboot' and recorded trials. run-stage-and-prod-on-a-mac.md documents the knobs (Freshness, Dead run alerts, Run history retention). run-a-trial-server-on-aws.md covers the trial and soak faults. Nothing mentions rollback. | docs/playbooks/promotion.md | The new single-VM playbook should link to promotion.md and back-up-and-restore rather than repeat them. Document the Heartbeat and Disk knobs next to the existing alert sections, and state the reviewer requirement for rollback and that Rollback does not roll back data. |
| needs: AWS Trial Machine | present. trial-ec2.sh up/down creates m7i-flex.large Ubuntu 24.04 with a 20 GB gp3 root disk, SSH open only to your IP, a $15 budget, and user-data that installs docker and compose and schedules `shutdown -h +4320`. scripts/soak/faults.sh already has disk-full (fallocate on the root disk, driven from the Mac) and reboot faults, and alert_receiver.py logs webhook POSTs. | scripts/trial-ec2.sh | The trial can host this run. The 20 GB disk makes an 85% fill cheap. Reuse faults.sh disk-full and alert_receiver for the Disk Alert check. A reboot clears the scheduled 72 h shutdown (h25 re-arms it), and the outside heartbeat service must be reachable from the VM. |
| needs: server-release cannot double as rollback | present. server-release needs --from <checkout> and re-copies it; there is no option to switch to an existing folder. switch_current(server_dir, commit) already refuses when the folder is missing. | src/adops/infrastructure/release_folders.py | Rollback calls switch_current directly on the chosen previous folder. It must not run release cleanup, or it could delete the newer release it is rolling back from. |

## Repo guards this plan works under

| Id | Enforces | When | Where | Phases |
|---|---|---|---|---|
| g1 | ruff check must pass on the whole repo. | on push / pull request | `.github/workflows/ci.yml` | 1 |
| g2 | Unit tests pass with 100% line+branch coverage of src/adops (needs a Postgres service via ADOPS_TEST_POSTGRES_DSN). | on push / pull request | `.github/workflows/ci.yml + pyproject.toml coverage config` | 1, 2, 3, 4, 5, 6, 7 |
| g3 | Project templates must ship in the built wheel. | on push / pull request | `.github/workflows/ci.yml` | 6 |
| g4 | Docker demo e2e runs as a 2-job matrix (sync + Server on DuckDB; Server on Postgres), each capped at timeout-minutes 20. | on push / pull request | `.github/workflows/ci.yml` | 2, 3, 7 |
| g5 | Connector Test Suite jobs (MySQL 8.4, MariaDB 11.4, SQL Server 2022) must pass. | on push / pull request | `.github/workflows/ci.yml` | all (repo-wide) |
| g6 | No pragma: no cover except TYPE_CHECKING; domain/application import no framework (dagster, dlt, typer, os.environ); engines sit behind ports; domain never reads the clock. | on review | `docs/roadmaps/agentic-dataops/decisions.md (h1)` | 2, 3, 4, 5 |
| g7 | Raw trial evidence stays in git-ignored soak-evidence/; only hand-checked results go into docs/playbooks, never hostnames, IPs or .env values. | on review | `docs/roadmaps/agentic-dataops/decisions.md (h25)` | 1, 7 |

## Out of Scope

- A backup command or automated backups — the binding h25 decision keeps backups as a playbook only.
- Rolling back Warehouse data, dbt-built tables or dlt state — Rollback only switches the release link and clears fingerprints/Deploy State.
- Running Pipelines right after Rollback — the user chose 'next deploy reruns fully'.
- Rolling back Server config (Dockerfile Pin, compose blocks, Docker image) — that is the upgrade-a-server playbook's procedure; Rollback refuses across such changes.
- A Rollback workflow for stage or Branch Environments — the user asked for prod rollback.
- An MCP tool or Skill for Rollback — the Assistant acts only in dev/Branch Environments.
- Hosting, bundling or choosing a specific dead-man's-switch vendor — adops only pings a URL the user supplies.
- Memory, CPU or other host metrics, and Grafana alert rules — only dead-Server and filling-disk signals.
- Multi-VM, high-availability or managed-cloud production layouts — one-machine Server only.
- Running the Identifier Guard on user Projects or in adops init templates — scoped to this tool repo.
- Rewriting git history to purge identifiers already committed — the guard protects the current tree and future commits only.
- Scanning source code, tests or fixtures for identifiers — the guard targets committed docs.
- Provisioning tooling beyond scripts/trial-ec2.sh — the playbook is a manual install guide, proven once.
- A new multi-day soak test — h25 already ran it.
- Settling the open h24/h26 blocker questions — the MAP routes them to #31.
- Backup command or automated backups - gate 1 (asked for): the binding h25 decision keeps backups as a playbook only.
- clear() on the DeployStateStore and StepFingerprintStore application ports (and fakes) - gate 4 (ceremony): only the interface-level Rollback command calls clear(), and no use case goes through the port.
- Configurable Heartbeat interval or disk-check interval .env knobs - gate 3 (speculative): a fixed once-a-minute tick meets the requirement, and nobody has asked to change it.
- Disk Alert state in a file under .adops/ or in the Warehouse - gate 3: the user chose the Dagster sensor cursor, and a second store would be an unused alternative.
- Rollback workflow for stage or Branch Environments - gate 1: only prod rollback was asked for.
- MCP tool or Skill for Rollback - gate 1: the Assistant acts only in dev and Branch Environments.
- Identifier Guard in user Projects or adops init templates - gate 1: scoped to this tool repo.
- Purging identifiers from git history - gate 1: the guard protects the current tree and future commits only.
- pre-commit framework dependency (.pre-commit-config.yaml) - gate 4: a plain committed .githooks/pre-commit plus core.hooksPath does the same with no new dependency.
- Grafana alert rules or memory/CPU metrics - gate 1: only dead-Server and filling-disk signals are in scope.

## Required Materials

| Name | Kind | Why | How to get it |
|---|---|---|---|
| AWS Trial Machine session | credential | single-vm-playbook-trial: the playbook is proven on a real VM; the user runs scripts/trial-ec2.sh up before and down after (CLI profile adops-trial, Free-plan credits, $15 budget alert). | User runs `aws login` for the adops-trial profile, then `scripts/trial-ec2.sh up`; Claude drives checks over SSH. |
| Dead-man's-switch check URL | credential | single-vm-playbook-trial: the Heartbeat must ping a real outside service so a stopped daemon produces a real missed-ping alert. | User creates a check (e.g. a free healthchecks.io-style check) and puts its ping URL in the Trial Machine's .env as ADOPS_HEARTBEAT_URL; never committed. |
| View of the outside service's alert | tool | single-vm-playbook-trial: the missed-Heartbeat alert must be captured as evidence in soak-evidence/. | User shares the alert notification text or a screenshot (with identifiers removed) after the daemon is stopped. |

## Success Criteria

- Done when ALL of these hold. (1) A Server whose .env sets a heartbeat URL pings that URL about once a minute from the running Dagster daemon. With the URL unset, nothing is sent and nothing fails. A failed or unreachable ping is silent and never fails a run or crashes the daemon. Unit tests cover all three cases. (2) A Disk Alert sensor reads disk use for the filesystem that holds the Server folder. When use crosses the threshold (default 85%, settable in .env), it sends exactly one alert through the existing webhook named by alert_webhook_env. Later ticks above the threshold send nothing. When use drops back below, it sends exactly one Recovery Notice. The sensor state survives a daemon restart, so a restart does not send the alert again. Unit tests cover these transitions. (3) An adops Rollback CLI command, run on a prod Server, switches the relative 'current' link to the previous release folder that release cleanup kept. It clears prod's saved Step Fingerprints and Deploy State (adops._adops_deploy_state), so the next deploy reruns every Pipeline in full. It starts no run. It refuses with a clear message, and changes nothing, when there is no previous release, when the previous release needs different Server config (Dockerfile/compose), or when it cannot run safely next to an in-progress run. (4) adops init / adops upgrade generate a rollback workflow (workflow_dispatch, runs-on adops-prod, environment prod) that calls the Rollback command. Template and init tests assert its contents. (5) The repo's CI runs an Identifier Guard step over committed docs that fails on public IPv4 addresses, ec2-… / *.compute.amazonaws.com hostnames and 12-digit AWS account ids. An allowlist covers loopback/unspecified/documentation addresses and version strings. A local git pre-commit hook in this tool repo runs the same scan and also blocks staged doc text that contains any non-trivial value from the local .env file(s). The current tree passes the guard. (6) A new single-VM production playbook in docs/playbooks/ has been followed end to end on the AWS Trial Machine (trial-ec2.sh up/down run by the user, checks driven over SSH). The run covers: install from the playbook, reboot with the Server returning by itself, kill the daemon with the outside service alerting on missed Heartbeats, fill the disk with one Disk Alert and then one Recovery Notice after the file is removed, deploy a new release then roll back with the next deploy rerunning in full, and teardown. Only hand-checked, guard-clean results are recorded in the playbook. (7) Every repo gate stays green: unit tests at 100% branch coverage, lint, the existing e2e matrix within its 20-minute jobs, and the existing template/Skill/playbook tests.
- Add Identifier Guard scan, hook and CI step: scripts/identifier_guard.py exits 0 on the current tree and exits 1 on a planted public IP, EC2 hostname, account id or .env value; CI runs it after Lint, and .githooks/pre-commit runs it on staged files.
- Send Server Heartbeat pings from a sensor: A HEARTBEAT_SENSOR in the Server definitions that GETs ADOPS_HEARTBEAT_URL once a minute, sends nothing when the URL is unset, reports only the error type on failure, and never shows the URL; all three cases and the masking are unit-tested.
- Send one Disk Alert and Recovery Notice: A DISK_SENSOR that sends exactly one Disk Alert when use of the Server folder's filesystem crosses ADOPS_DISK_ALERT_PERCENT, then exactly one Recovery Notice when use drops below, with no repeat after a restart; every transition is unit-tested.
- Add clear() to Deploy State stores: clear() on WarehouseDeployStateStore and WarehouseFingerprintStore, with DuckDB and Postgres tests showing that a deploy after both are cleared plans FULL for every Pipeline.
- Add adops server-rollback command: An `adops server-rollback` command that switches 'current' to the previous kept release and clears that Environment's Step Fingerprints and Deploy State, or refuses with a clear message and no change in each of the three unsafe cases; all paths are unit-tested.
- Add the prod rollback workflow template: A generated adops-prod-rollback.yml (workflow_dispatch, runs-on adops-prod, environment prod, adops-prod concurrency group, server-rollback then code-location reload) that init and upgrade write, asserted by the template tests and shipped in the wheel.
- Write and prove the single-VM production playbook: docs/playbooks/run-production-on-one-vm.md, whose 'Recorded trial' section records a guard-clean, hand-checked AWS run covering install, reboot recovery, a missed-Heartbeat alert, one Disk Alert then one Recovery Notice, and rollback followed by a full-rerun deploy.

## Alignment Preview

The user accepted the first preview and chose to keep all 7 phases. Before the preview the user settled 9 decisions in three question rounds: heartbeat to an outside URL, AWS proof, rollback clears state, disk alert by webhook, workflow button plus CLI, CI step plus local hook, sensor-cursor state, ADOPS_HEARTBEAT_URL in .env, and docs/ plus *.md scope. The optional concerns critique call was skipped because the user had already confirmed scope in those rounds.

## Quality Gate

- Path: full, 1 gate iteration
- Critic: 0 blockers, 2 majors (an undefanged test hostname in phase 1's rubric; requiredMaterials empty despite 3 external trial inputs), 9 passes with minor notes
- Healed directly by the orchestrator, with no healer call and no scope change: defanged all planted test values, added 3 required materials, made phase 7's evidence grep use the exact alert text, made the disk sensor follow server.py's always-wired pattern with public notify_disk_* functions, filtered the rollback run-in-progress check by Environment, added a code-location reload note for the manual CLI path, capped trial-forced fixes, and removed duplicate deferred entries
- Also fixed mechanically before the gate: the guard now also flags `ip-<d>-<d>-<d>-<d>` private DNS names
- Accepted debt: none open
- Verify call: not needed (no blockers)
- Verdict: **passed**

## Cost

Agent calls: 5 (Stage 1, Discovery, Stage 3, Stage 4, critic) against a budget of 7–9. The concerns, next-round brief, verify and healer calls were not needed.

## Full analysis

**Domain shape:** technical — The objective is operations machinery for a deployed Server (heartbeat, disk monitoring, release-link rollback, a CI/pre-commit scanning guard, an install playbook) rather than DataOps business rules about Pipelines, Sources or Environments.

| Term | Meaning |
|---|---|
| Server | The one-machine Dagster daemon, webserver and metadata Postgres in docker compose that serves stage or prod from <Server folder>/releases/<commit> via the relative 'current' link. |
| Heartbeat | A periodic push ping from the running Server daemon to an outside dead-man's-switch URL kept in .env; the outside service alerts when the pings stop. |
| Disk Alert | One webhook alert sent when disk use crosses the threshold (default 85%), followed by silence until one Recovery Notice is sent when use drops back below. |
| Rollback | The adops command (and its generated approval-gated prod workflow) that points 'current' back to the previous kept release folder and clears prod's Step Fingerprints and Deploy State so the next deploy reruns fully. |
| Release folder | A copied release under <Server folder>/releases/<commit>; release cleanup keeps the newest 3, the current one, and any folder an in-progress run names. |
| Deploy State | Prod's saved Step Fingerprints plus the adops._adops_deploy_state marker and seen record ids that decide which Steps a deploy reruns. |
| Identifier Guard | The CI scan plus local pre-commit hook that block IPs, cloud hostnames, AWS account ids and local .env values from committed docs in this repo. |
| Single-VM Playbook | The docs/playbooks guide for installing and operating a production Server on one machine, proven by a fault trial on the AWS Trial Machine. |

**Assumptions**
- The Heartbeat is sent by a Dagster sensor (or an equivalent daemon-hosted loop) inside the Server, so a dead daemon, a dead container or a dead VM all stop the pings. A hung-but-alive daemon that still ticks counts as alive.
- The heartbeat URL is a secret-like value kept in the Server's .env (for example ADOPS_HEARTBEAT_URL), never in adops.yaml or GitHub secrets (h8 rule).
- The outside dead-man's-switch service is chosen and configured by the user; adops only sends a plain HTTP GET to a URL, with no vendor-specific API.
- The Disk Alert measures the filesystem holding the Server folder as seen from inside the daemon container; on a one-machine Server this is the VM root disk in the default playbook layout. The playbook states this.
- Disk Alert state is kept so a restart does not re-alert, like the h21 Stale Alert one-alert-then-silence pattern; wording is name-only and secret-free.
- 'Previous release' means the newest kept release folder older than the one 'current' points to; keep-newest-3 guarantees it exists after at least two deploys.
- Rollback uses the release-folder link switch (h17), not git.
- Clearing prod's Step Fingerprints and Deploy State is enough to make the next deploy rerun fully (h17/h18 rerun everything when no fingerprints are saved).
- Rollback is prod-focused; the CLI does not need to block stage, but only prod gets a generated workflow.
- The Rollback workflow is generated alongside the existing workflow templates and adops upgrade treats it as an adops-owned file.
- The Identifier Guard is a small script in this tool repo, run by CI and a plain git pre-commit hook with no new runtime dependency; it scans committed docs (docs/** and markdown), not code or test fixtures.
- Values from .env are checked only by the local pre-commit hook; very short or generic values are skipped.
- The AWS trial reuses scripts/trial-ec2.sh; the user runs up/down and Claude runs checks over SSH, as in h20/h25.
- The h25 decision stands: no backup command and no automated backups.

**Risks**
- Rollback switches code but not data; the Warehouse keeps tables the newer release built until the next full deploy. The playbook must say this.
- Rollback across a Server-config change (Dockerfile Pin or compose blocks, h17/h28) cannot just flip 'current'; the command must detect this and refuse.
- Rollback while a run is in progress could switch code under a live run, or race release cleanup; it needs the same safety rules as deploy and cleanup.
- Clearing Deploy State also drops seen Accepted-Change Record ids; the next deploy must treat that as 'rerun everything', not an error or duplicate record application.
- A sensor-tick heartbeat only proves the daemon ticks; tick delays need a documented grace period, and a stuck-but-ticking daemon is not caught.
- The heartbeat URL is itself a secret; leaking it into logs, OTel export or docs weakens the monitor. It must be masked like other .env values.
- Measuring disk from inside a container can read the wrong filesystem; the trial must prove the reading matches the host's df.
- When the disk is truly full, the alert POST or the daemon itself may fail; the 85% threshold reduces but does not remove this.
- Identifier Guard false positives (version strings, documentation IPs, dates, 12-digit numbers) could block normal commits and get the guard disabled.
- Existing committed docs may already hold real IPs, hostnames or account ids; the first guard run fails, and cleaning the tree does not clean git history.
- The pre-commit hook works only if each clone installs it; .env-value protection depends on local setup.
- The real AWS trial costs money and time and depends on the user and SSH; a reboot or disk-fill fault can break the Trial Machine mid-trial (h25 needed overrides).
- A new sensor and CLI command must keep 100% branch coverage and domain/application purity (g2, g6) green.
- A generated prod-rollback workflow is a powerful button; if the 'prod' GitHub environment has no required reviewers, anyone with write access can roll prod back. The playbook must tell users to set required reviewers.
