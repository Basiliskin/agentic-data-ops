# Horizon 20 — DuckDB Server trial on AWS

## 🎯 What are we trying to achieve?

Show that adops really works with a DuckDB Warehouse (a single local database file instead of a Postgres server) on a real Linux Server, not only in CI. One cheap AWS machine runs stage and then prod, goes through every promotion step (pull request, merge, release), survives a forced crash and a schema change, and is measured so the playbooks can say how big a DuckDB Server must be. Small bugs the trial finds are fixed here; big ones are recorded for later.

## 🧠 Why does this change need to happen?

Every Promotion trial so far used a Postgres Warehouse. DuckDB has one real difference: only one process may write to its file at a time, so adops guards it with a file lock (`flock` on `<file>.lock`). CI tests that lock, but nobody has seen a scheduled run and a pull-request run fight over the same DuckDB file on a real machine, nor killed a run that holds the lock. Nobody can yet say how much memory, CPU and disk a DuckDB Server needs. This must be settled before the MongoDB Source work, so DuckDB problems are not mixed up with Mongo ones.

## At a glance

- **Phases:** 2
- **Complexity:** Medium — little code, but a long manual trial on real cloud resources
- **Main risk:** the Schedule/Branch collision never truly overlaps (demo runs take ~20 s), proving nothing — the Source is bulk-loaded to make runs long
- **Target:** all 7 checks pass (or a failure is recorded as a big bug), each with peak memory, CPU and disk; nothing left tagged `adops-trial` in AWS afterwards
- **Testing focus:** refuse-before-spending checks, complete teardown, real lock evidence, secrets-free records

# Implementation plan

## Order of work

```
Phase 1 — Add trial machine script with credit guard
        ↓  (Phase 2 needs the trial machine this script creates)
Phase 2 — Run the 7 DuckDB Server trial checks on AWS
```

```mermaid
graph TD
  A["Add trial machine script with credit guard (add-trial-machine-script)"] --> B["Run the 7 DuckDB Server trial checks on AWS (run-duckdb-server-trial-on-aws)"]
```

### Phase 1 — Add trial machine script with credit guard

Technical ID: `add-trial-machine-script` · Trial machine tooling · infrastructure · small blast radius

**Goal** — Give the user one throwaway command, scripts/trial-ec2.sh up|down, that creates the single adops-trial tagged Trial machine (AWS m7i-flex.large, Ubuntu 24.04, 20 GB gp3, eu-north-1) for the DuckDB Server trial and later deletes everything it made, with the Credit guard built in.

**Why** — The repo has no scripts/ folder and no way to make or remove an AWS machine, and the user's AWS account runs on Free-plan credits, so a mistake costs credits. One script that checks the account first, tags everything, stops the machine after 72 hours and deletes everything tagged on down keeps the trial cheap and repeatable. It is a trial helper, not a supported provisioning tool, and it is not shipped in the adops wheel.

**Changes**
- Create scripts/trial-ec2.sh (bash, set -euo pipefail) with subcommands up and down; default AWS_PROFILE=adops-trial and AWS_REGION=eu-north-1, both overridable by environment variable.
- In up, first run `aws sts get-caller-identity` and stop with a clear message if it fails or the credentials have expired (tell the user to run `aws login --profile adops-trial`).
- In up, check the On-Demand standard vCPU quota (Service Quotas L-1216C47A) is at least 2 and that m7i-flex.large is listed as free-tier eligible in the region (`aws ec2 describe-instance-types --filters Name=free-tier-eligible,Values=true`); if either check fails, stop with a clear message and do not fall back to another instance type.
- In up, create a key pair (private key saved under a git-ignored local path with mode 600), a security group allowing SSH only from the user's current public IP /32, and the instance from the latest Canonical Ubuntu 24.04 AMI with a 20 GB gp3 root volume; tag every resource Project=adops-trial.
- In up, pass user-data that schedules `shutdown -h +4320` (72 hours) and installs Docker, the compose plugin and git; print the ssh command at the end.
- In up, ask before creating an AWS Budget named adops-trial with a $15 limit and an email alert (the email is typed by the user at the prompt, never stored in the repo); skip it if the user says no.
- In down, terminate tagged instances and wait for termination, then delete the tagged security group, key pair (and the local private key) and the adops-trial Budget if it exists; finish by listing anything still tagged adops-trial and exit non-zero if anything remains.
- Make both subcommands safe to rerun: up refuses to start if a running adops-trial instance already exists; down succeeds when nothing is left.
- Print no account id, IP or key material into any file inside the repo; add the local key path to .gitignore if it lives under the repo.
- Check the script with `bash -n scripts/trial-ec2.sh`; grep the script and the .gitignore change for 12-digit account ids, IPv4 literals and AKIA/ghp_ tokens before committing (no repo guard enforces this).

**Files / areas**
- `scripts/trial-ec2.sh`
- `.gitignore`

**How to verify**
- **Identity, quota and free-tier checks refuse before anything is created** — `AWS_PROFILE=does-not-exist scripts/trial-ec2.sh up; echo $?` prints a non-zero code and a message that tells the user to run `aws login --profile adops-trial`. It creates nothing (no key file appears under the local key path).
- **Everything up creates is tagged, and down deletes it and proves nothing is left** — Every create call in up (run-instances, create-key-pair, create-security-group) passes `--tag-specifications` with `Key=Project,Value=adops-trial`. For run-instances this includes ResourceType=volume as well as instance, so the EBS volume is tagged too. Check by reading each `grep -n 'create-\|run-instances'` hit.
- **up refuses a second instance; down works when there is nothing to delete** — up has a describe-instances call filtered by `tag:Project=adops-trial` and `instance-state-name=pending,running` (also stopping/stopped is better). When it finds an instance, up exits non-zero with a message before any create call. Check by reading the code path.
- **The 72-hour shutdown, opt-in Budget and exact machine shape are in the script** — `grep -n 'shutdown -h +4320'` hits inside the user-data, and the same user-data installs docker, the compose plugin and git.
- **No account data in the repo, and the private key is git-ignored with mode 600** — `grep -nE '\b[0-9]{12}\b|\b([0-9]{1,3}\.){3}[0-9]{1,3}\b|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}' scripts/trial-ec2.sh .gitignore` returns no hits. Allowed exceptions are the Canonical owner id 099720685477 and a 0.0.0.0-style CIDR placeholder, each clearly a constant and not a user value.

**Done when** — scripts/trial-ec2.sh exists, passes `bash -n`, and implements up (identity, vCPU-quota and free-tier checks, adops-trial tags, 72-hour shutdown, opt-in $15 Budget) and down (deletes everything tagged adops-trial and fails if anything remains). Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g2: scripts/ is outside src/adops, so coverage does not count it; checked with bash -n instead.
- g3: the script is not under src/adops/templates and is not in the wheel.
- g10: the script creates no git tags.

**Rollback** — If up fails midway or credentials expire, the user re-runs `aws login --profile adops-trial` and then `scripts/trial-ec2.sh down`, which deletes every adops-trial tagged resource and reports anything left; the 72-hour shutdown stops the instance even if down is forgotten (the EBS volume still costs until down).

<details><summary>Reference — full rubric</summary>

#### Identity, quota and free-tier checks refuse before anything is created (`preflight-refuses-before-spending`, minScore 8)

up must check the caller's identity, the vCPU quota and whether m7i-flex.large is free-tier eligible before any AWS create call. If any check fails it must exit non-zero with a clear message and must not try another instance type. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `AWS_PROFILE=does-not-exist scripts/trial-ec2.sh up; echo $?` prints a non-zero code and a message that tells the user to run `aws login --profile adops-trial`. It creates nothing (no key file appears under the local key path).
- In scripts/trial-ec2.sh, `grep -n 'get-caller-identity'` shows a line number lower than every `grep -n 'run-instances\|create-key-pair\|create-security-group\|create-budget'` hit inside the up code path.
- `grep -n 'L-1216C47A'` and `grep -n 'free-tier-eligible'` both hit, and each check exits non-zero when it fails (read the branch: a value below 2 vCPU, or m7i-flex.large missing from the list, leads to `exit` with a message).
- `grep -oE '[a-z][0-9][a-z-]*\.(nano|micro|small|medium|large|xlarge)' scripts/trial-ec2.sh | sort -u` returns only m7i-flex.large. There is no fallback list and no retry with another type.
- AWS_PROFILE and AWS_REGION default to adops-trial and eu-north-1 and can be overridden (`grep -n 'AWS_PROFILE:-adops-trial\|AWS_REGION:-eu-north-1'`).

Failure examples:
- Plausible implementation: the identity check exists, but `set -e` combined with `$(aws sts ...)` inside a `local` assignment hides the failure, so up goes on to create-key-pair with expired credentials.
- Plausible implementation: the quota check reads the quota value but compares it as a string (`[[ "16.0" > 2 ]]`), so a quota of 1 is wrongly accepted.
- When the free-tier query comes back empty, the script quietly uses t3.micro.

#### Everything up creates is tagged, and down deletes it and proves nothing is left (`tagged-and-complete-teardown`, minScore 8)

Every resource up creates carries Project=adops-trial. down terminates instances and waits for them to finish, then deletes the security group, the key pair, the local private key and the adops-trial Budget. It finishes by listing anything still tagged and exits non-zero if anything remains. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- Every create call in up (run-instances, create-key-pair, create-security-group) passes `--tag-specifications` with `Key=Project,Value=adops-trial`. For run-instances this includes ResourceType=volume as well as instance, so the EBS volume is tagged too. Check by reading each `grep -n 'create-\|run-instances'` hit.
- down calls `aws ec2 wait instance-terminated` (or polls until terminated) before `delete-security-group`, because the SG cannot be deleted while an instance still uses it.
- down removes the local private key file and deletes the budget named adops-trial when it exists (`grep -n 'delete-budget'`).
- down ends with a tag-based listing (`resourcegroupstaggingapi get-resources --tag-filters Key=Project,Values=adops-trial`, or describe-* calls with a tag filter) and exits non-zero when that listing is not empty. Read the final branch to confirm.
- down finds resources by tag filter, not by ids saved in a local state file, so it still works after a half-finished up.

Failure examples:
- Plausible implementation: run-instances tags only ResourceType=instance, so the 20 GB root volume is untagged and gets past the final tag check.
- Plausible implementation: down calls terminate-instances and then delete-security-group straight away, which fails with DependencyViolation.
- The final listing prints what is left but always exits 0.

#### up refuses a second instance; down works when there is nothing to delete (`rerun-safety`, minScore 7)

Both subcommands are safe to run again. up refuses to start while a pending or running adops-trial instance exists. down succeeds, exiting 0, when nothing tagged adops-trial is left, and it does not abort part way through because one resource is already gone. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- up has a describe-instances call filtered by `tag:Project=adops-trial` and `instance-state-name=pending,running` (also stopping/stopped is better). When it finds an instance, up exits non-zero with a message before any create call. Check by reading the code path.
- up also deals with an existing adops-trial key pair or security group, by reusing it or refusing with a message, so a second up after a half-finished one does not crash on Duplicate errors. Check by reading.
- Each delete in down is guarded: an existence check, or `|| true` limited to the not-found case, so under `set -euo pipefail` a missing resource does not stop the deletes that follow.
- An unknown subcommand, or no argument, prints usage and exits non-zero (`scripts/trial-ec2.sh; echo $?`, and `scripts/trial-ec2.sh bogus; echo $?`).
- `bash -n scripts/trial-ec2.sh` exits 0, and the file starts with `set -euo pipefail`.

Failure examples:
- Plausible implementation: up checks only for state running, so a second up during the pending state of the first creates a second instance.
- Plausible implementation: down runs delete-key-pair while the key pair is already gone and aborts under set -e, leaving the Budget in place.
- Running down with no resources exits 1 because the empty describe output breaks a jq or --query pipeline.

#### The 72-hour shutdown, opt-in Budget and exact machine shape are in the script (`credit-guard-and-machine-shape`, minScore 8)

The Credit guard and the machine shape are written into the script. The user-data shuts the machine down after 72 hours. The root volume is 20 GB gp3 from the latest Canonical Ubuntu 24.04 AMI. SSH is open only from the caller's /32. The $15 Budget is created only after the user says yes at a prompt, and the alert email is read from that prompt and never written to a file. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `grep -n 'shutdown -h +4320'` hits inside the user-data, and the same user-data installs docker, the compose plugin and git.
- The block device mapping has `VolumeSize=20` and `VolumeType=gp3`, and the AMI is chosen by a Canonical owner id (099720685477) plus an ubuntu 24.04 (noble) name filter sorted by CreationDate, or by the Canonical SSM parameter. There is no hard-coded ami- id (`grep -c 'ami-[0-9a-f]\{8,\}'` returns 0).
- The security group ingress is tcp/22 with a CIDR built as `${ip}/32` from a runtime lookup of the public IP. There is no 0.0.0.0/0 (`grep -c '0.0.0.0/0'` returns 0).
- The Budget code runs only after a `read` prompt whose answer is checked for yes. Its limit is 15 USD and it is named adops-trial. The email exists only in a shell variable: there is no `>`/`tee` of it and it is not in git (`grep -n 'read .*email'` and inspect).
- At the end, up prints an ssh command with the key path and the public DNS name or IP.

Failure examples:
- Plausible implementation: user-data runs `shutdown -h +72`, which is 72 minutes rather than 72 hours.
- Plausible implementation: the Budget is created without asking, or the email is passed as a command-line argument and ends up in shell history or a saved config file.
- The AMI filter matches ubuntu-*-24.04* without the Canonical owner, so a marketplace image could be chosen.

#### No account data in the repo, and the private key is git-ignored with mode 600 (`no-secrets-and-ignored-key`, minScore 9)

The script and the .gitignore change contain no account ids, IP literals or tokens. The private key is written with mode 600 to a path that git ignores. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `grep -nE '\b[0-9]{12}\b|\b([0-9]{1,3}\.){3}[0-9]{1,3}\b|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}' scripts/trial-ec2.sh .gitignore` returns no hits. Allowed exceptions are the Canonical owner id 099720685477 and a 0.0.0.0-style CIDR placeholder, each clearly a constant and not a user value.
- The key is written with `umask 077` or `chmod 600`. After a dry read of the code path, the file mode comes out as 600.
- If the key path is inside the repo, `git check-ignore -v <key path>` names the .gitignore rule. If it is outside the repo (for example ~/.ssh), no .gitignore entry is needed and the script never writes under the repo.
- `git status --porcelain` after running the refusal test from the first dimension shows no new untracked file apart from intended edits.

Failure examples:
- Plausible implementation: the key goes to ./trial-key.pem with chmod 600, but .gitignore lists `*.pem` under a different directory pattern, so `git check-ignore` reports nothing and the key can be committed.
- A sample of real output (account id or public IP) is pasted into a comment in the script.

Healer hint: The most likely failure is down aborting under set -euo pipefail on the first resource that is already gone, or deleting the security group before termination finishes; guard each delete with an existence check by tag filter and add `aws ec2 wait instance-terminated` before delete-security-group.

</details>

### Phase 2 — Run the 7 DuckDB Server trial checks on AWS

Technical ID: `run-duckdb-server-trial-on-aws` · DuckDB Server promotion trial · cross-cutting · medium blast radius

**Goal** — Prove the DuckDB Warehouse end to end on the Trial machine: one self-hosted runner with labels adops-stage and adops-prod, one DuckDB Server switched between stage and prod by ADOPS_ENVIRONMENT, all 7 Trial checks passing, a Resource sample per check, small bugs the trial finds fixed with unit tests, and the result written as the Trial record plus the Minimum DuckDB Server size in the playbooks.

**Why** — This is one small slice across layers: a manual trial plus a ~40-line sampler and whatever small fixes the trial forces. Unit and CI e2e tests already run DuckDB Server cases, but none promotes through real GitHub workflows, forces a real Schedule/Branch collision on one DuckDB file, or kills a process that holds the Warehouse lock, and no playbook says how big a DuckDB Server must be. Only a real run on a Linux machine can show that. The user runs up and down; Claude drives the checks over SSH and writes the record.

**Changes**
- Add scripts/trial-sample.sh: a small bash loop (checked with bash -n) that every 2 s appends free -m, vmstat CPU, df -h /, `sudo du -sh` of the Server .adops folder and `docker stats --no-stream` to a log, and on stop prints the peak memory, CPU and disk; start it before and stop it after every Trial check.
- Build the wheel with `uv build --wheel`, scp it to the Trial machine, run `adops init --demo` from that wheel in a fresh EMPTY private trial repo, switch on the stage and prod DuckDB blocks in adops.yaml (paths kept under .adops/) and delete the Postgres Warehouse blocks before the first push; build the Server image there with --build-arg ADOPS_PACKAGE=/build/adops-<ver>-py3-none-any.whl and record df -h and `docker system df` after the build.
- Register one runner on the Trial machine with labels adops-stage,adops-prod; set ADOPS_SERVER_DIR as a repo variable and as a prod environment variable.
- While the Server runs as stage: check 1 PR Branch run green; check 2 merge -> stage deploy green; check 4 add an every-minute Schedule and see two Scheduled stage runs succeed; check 5 bulk-load the shop Source (generate_series) to lengthen runs, then open a PR so a Branch run and a Scheduled run overlap, and show they were serialized by the Warehouse lock (Dagster run times against GitHub step times, or /proc/locks on warehouse_stage.duckdb.lock), recording row counts.
- Check 6: during a run that holds the Warehouse lock mid-Sync or dbt, `sudo kill -9` the run worker PID from the host (found with docker top); show the lock is free with a flock probe, the DuckDB file still opens, and the next run succeeds after a daemon restart runs server-recover; a run stuck in STARTED or a corrupt DuckDB file is recorded as a big bug, not fixed here.
- Check 7: first run the Pipeline in dev to set dev's baseline, then drop a column the demo models do not use on the shared Source, show stage halts with a Breaking Change, accept it in dev with accept-schema, push the record in a PR (Branch green), merge (stage green).
- Check 3: cleanly stop the Server, switch ADOPS_ENVIRONMENT to prod, up -d --no-build, publish a release in the trial repo only, and confirm prod deploys green (including the accepted record).
- Fix each small bug the trial hits in src/adops (for example the lock-free DuckDB read_only opens in accept-schema and MCP test-connection, if a check trips on them) with unit tests at 100% line+branch coverage, run with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres; record big bugs in docs/roadmaps/agentic-dataops/blockers.md for a later horizon.
- Add a dated row to the 'Recorded trials' table in docs/playbooks/promotion.md (bold result lead, wheel file and commit, per-check pass/fail and peak memory/CPU/disk, 'Not tried:'); add a 'Minimum DuckDB Server size' statement and the one-switched-Linux-machine trial/small-team option to promotion.md 'Before you start', note that stage/prod DuckDB paths must stay under .adops/, and mention the size from run-stage-and-prod-on-a-mac.md.
- In docs/roadmaps/agentic-dataops/blockers.md mark the DuckDB single-writer lock and dlt DuckDB type-mapping blockers resolved citing the trial row (or record type-mapping failure as a big bug).
- Before committing, grep every changed doc and script for 12-digit account ids, IPv4 addresses, runner tokens, ghp_/AKIA tokens and .env values, and remove any hit (no repo guard enforces this).
- Ask the user to run `scripts/trial-ec2.sh down` after the record is written and confirm it reports nothing left tagged adops-trial.

**Files / areas**
- `scripts/trial-sample.sh`
- `docs/playbooks/promotion.md`
- `docs/playbooks/run-stage-and-prod-on-a-mac.md`
- `docs/roadmaps/agentic-dataops/blockers.md`

**How to verify**
- **The Trial record lists all 7 checks with pass/fail and per-check peak memory, CPU and disk** — `git diff main -- docs/playbooks/promotion.md` (or the phase commit diff) adds a row under the 'Recorded trials' heading with a 2026 date and a bold result lead.
- **The collision and kill -9 checks show real evidence, not just a claim that they passed** — The check 5 entry in promotion.md gives two run windows (start and end times, or durations with one waiting) showing that the second writer started only after the first released the lock, or names the /proc/locks or flock evidence. It also gives the bulk-loaded row count.
- **The Minimum DuckDB Server size is stated, derived from the samples, and referenced by both playbooks** — `grep -n 'Minimum DuckDB Server size' docs/playbooks/promotion.md` hits inside or under the 'Before you start' section, with a vCPU count, a memory figure in GB and a disk figure in GB.
- **scripts/trial-sample.sh samples every 2 s and prints peaks on stop** — `bash -n scripts/trial-sample.sh` exits 0.
- **Each small src/adops fix has a unit test that would fail without it** — `git diff --stat <phase-base>..HEAD -- src/adops tests/unit` shows at least one tests/unit file changed for every src/adops file changed.
- **No secrets in changed files, no release tag in this repo, nothing left tagged in AWS** — `git diff <phase-base>..HEAD --name-only | xargs grep -nE '\b[0-9]{12}\b|\b([0-9]{1,3}\.){3}[0-9]{1,3}\b|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|A[A-Z0-9]{28}'` returns no hits. Version strings like 0.3.2 do not match, and any other hit must be explained as a constant.

**Done when** — A new dated row under 'Recorded trials' in docs/playbooks/promotion.md recording each of the 7 DuckDB Server Trial checks as pass or fail (any fail backed by a big-bug entry in blockers.md) with per-check peak memory, CPU and disk, alongside a stated Minimum DuckDB Server size in that playbook. Every check under *How to verify* passes its bar.

**Depends on** — Add trial machine script with credit guard

**Guards**
- g10: no v* tag is created or pushed in this repo; adops comes from a local wheel and releases are published only in the throwaway trial repo.
- g2: every small fix in src/adops ships unit tests at 100% line+branch coverage.
- g5: no pragma: no cover in any fix.
- g6: a fix touching domain/application keeps flock and DuckDB behind the existing infrastructure modules.
- g7: a fix to a generated workflow adds YAML-parsing assertions in tests/unit/interface/test_init_command.py.
- g8: a fix to a Skill quotes no banned command.
- g11: a fix to a Skill edits both template copies byte-identically.
- g4: the trial is manual and adds no e2e case.

**Rollback** — The user runs `scripts/trial-ec2.sh down` (re-login first if credentials expired) and confirms nothing tagged adops-trial remains; the runner is unregistered and the private trial repo deleted; nothing in this repo or on PyPI needs undoing.

<details><summary>Reference — full rubric</summary>

#### The Trial record lists all 7 checks with pass/fail and per-check peak memory, CPU and disk (`seven-checks-recorded-with-samples`, minScore 8)

docs/playbooks/promotion.md has a new dated row under Recorded trials. The row names the wheel file and commit and gives a pass/fail and numeric peak memory, CPU and disk for each of the 7 checks: PR Branch run, merge to stage, release to prod, two Scheduled stage runs, Schedule/Branch collision, kill -9 recovery, and Breaking Change accepted. It also has a 'Not tried:' note. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `git diff main -- docs/playbooks/promotion.md` (or the phase commit diff) adds a row under the 'Recorded trials' heading with a 2026 date and a bold result lead.
- The row names an `adops-<ver>-py3-none-any.whl` file and a short commit sha that `git cat-file -t <sha>` resolves to a commit.
- All 7 checks appear, each marked pass or fail. Each has a memory figure with a unit (MiB/GB), a CPU figure (% or cores) and a disk figure (GB). Check by reading; count 7 sets of figures.
- The figures are plausible for an 8 GB, 2 vCPU, 20 GB host: memory at or below 8 GB, CPU at or below 200% (or 2 cores), disk at or below 20 GB. No check is missing numbers or shows 'n/a' unless the row explains why.
- The row has a 'Not tried:' clause.

Failure examples:
- Plausible implementation: the row gives one overall peak for the whole trial instead of one per check, so you cannot see which check drives the size.
- Plausible implementation: check 3 (release to prod) is marked passed, but its figures were copied from the stage checks because the sampler was not restarted after the ADOPS_ENVIRONMENT switch.
- The row reports 6 checks and leaves out the two-Scheduled-runs check.

#### The collision and kill -9 checks show real evidence, not just a claim that they passed (`lock-and-crash-evidence`, minScore 8)

For check 5, the record shows that the Branch and Scheduled runs on one DuckDB file were serialized by the Warehouse lock, with non-overlapping hold times or a /proc/locks capture, and gives row counts. For check 6, it shows that after kill -9 the lock was free in a flock probe, the DuckDB file opened, and the next run succeeded after server-recover. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- The check 5 entry in promotion.md gives two run windows (start and end times, or durations with one waiting) showing that the second writer started only after the first released the lock, or names the /proc/locks or flock evidence. It also gives the bulk-loaded row count.
- The check 5 runs actually overlapped in wall-clock request time: the second run was queued while the first held the lock. The record states this, for example 'Branch run waited N s'.
- The check 6 entry says which step held the lock when the process was killed (Sync or dbt), that a `flock -n` probe on the .lock file succeeded afterwards, that the DuckDB file opened, and that the following run was green.
- If a run was left stuck in STARTED or the DuckDB file was corrupt, check 6 is marked failed in promotion.md, and `grep -n 'STARTED\|corrupt' docs/roadmaps/agentic-dataops/blockers.md` shows it was recorded rather than hidden.

Failure examples:
- Plausible implementation: the collision check is reported as passed, but the two runs were short enough that they never overlapped, so the lock was never contended and nothing was proven.
- Plausible implementation: kill -9 hit the container's PID 1 or the daemon instead of the run worker, so the lock was released by the container restart and recovery of a killed lock holder was never tested.
- The record says 'lock worked' with no times, no probe and no row count.

#### The Minimum DuckDB Server size is stated, derived from the samples, and referenced by both playbooks (`minimum-size-statement`, minScore 7)

promotion.md 'Before you start' states a Minimum DuckDB Server size in vCPU, GB memory and GB disk. Each figure is at least the observed peak plus stated headroom. The same section gives the one-switched-Linux-machine option and says stage and prod DuckDB paths must stay under .adops/. run-stage-and-prod-on-a-mac.md mentions the size. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `grep -n 'Minimum DuckDB Server size' docs/playbooks/promotion.md` hits inside or under the 'Before you start' section, with a vCPU count, a memory figure in GB and a disk figure in GB.
- Each stated figure is at least the highest per-check peak in the Trial record, including disk used after the image build (from the recorded `df -h` and `docker system df`).
- `grep -n '\.adops/' docs/playbooks/promotion.md` shows a statement that the stage and prod DuckDB paths must stay under .adops/.
- `grep -n 'Minimum DuckDB Server size\|DuckDB Server size' docs/playbooks/run-stage-and-prod-on-a-mac.md` hits.

Failure examples:
- Plausible implementation: the stated minimum is '2 vCPU, 8 GB, 20 GB', which just repeats the trial machine, even though the recorded disk peak after the image build plus release folders was 19 GB, leaving no headroom and with no explanation.
- The size is given only for memory, or only in the Mac playbook.

#### scripts/trial-sample.sh samples every 2 s and prints peaks on stop (`sampler-works`, minScore 7)

scripts/trial-sample.sh passes bash -n. It appends memory, CPU, root disk, .adops size and docker stats to a log every 2 seconds, and when stopped it prints peak memory, CPU and disk, even if it was stopped with Ctrl-C or SIGTERM. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `bash -n scripts/trial-sample.sh` exits 0.
- `grep -n 'trap' scripts/trial-sample.sh` shows an INT/TERM (or EXIT) handler that computes and prints the peaks.
- On a Linux host or `docker run --rm -v $PWD/scripts:/s ubuntu:24.04 bash -c 'apt-get -qq update >/dev/null; apt-get -qq install -y procps >/dev/null; timeout -s INT 7 bash /s/trial-sample.sh /tmp/x.log; tail -5 /tmp/x.log'`, the run leaves at least 3 samples and prints peak memory, CPU and disk lines with numbers. A missing docker or .adops folder is tolerated rather than crashing.
- The sleep interval is 2 seconds (`grep -n 'sleep 2'`).

Failure examples:
- Plausible implementation: the loop runs under `set -e` and `sudo du -sh` of a missing .adops folder returns non-zero, so the sampler dies after the first sample and the peaks reflect only idle state.
- Plausible implementation: the peaks are computed only after the loop ends normally, so stopping it with Ctrl-C prints nothing.

#### Each small src/adops fix has a unit test that would fail without it (`fixes-have-failing-first-tests`, minScore 7)

Every change under src/adops made in this phase comes with a unit test that fails on the code before the change and passes after it, and keeps DuckDB and flock access inside infrastructure modules. If the phase made no src/adops change, the Trial record must say no small bugs were found. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `git diff --stat <phase-base>..HEAD -- src/adops tests/unit` shows at least one tests/unit file changed for every src/adops file changed.
- Stash only the src/adops part of the diff (`git stash push -- src/adops`), run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit -q` and see the new tests fail; unstash and they pass.
- `git diff <phase-base>..HEAD -- src/adops/domain src/adops/application | grep -nE 'import (duckdb|fcntl)|from (duckdb|fcntl)'` returns nothing.
- With no src/adops change, the promotion.md row says no small bugs needed a fix.

Failure examples:
- Plausible implementation: accept-schema is changed to open DuckDB with read_only=True, and the only new test asserts that the connect kwarg was passed. That test passes even after the change is reverted, because it mocks the code path it is meant to check.
- The fix is applied by hand on the Trial machine's installed wheel and never committed to src/adops.

#### No secrets in changed files, no release tag in this repo, nothing left tagged in AWS (`secrets-free-and-torn-down`, minScore 9)

The changed docs and scripts contain no account ids, IPv4 addresses, runner or GitHub tokens, or AWS keys. No new v* tag exists in this repo. After down, AWS reports nothing tagged adops-trial. 10 means no reviewer could ask for more; 8 is the expected score for a competent, complete implementation; minScore is the bar for acceptable.

Pass criteria:
- `git diff <phase-base>..HEAD --name-only | xargs grep -nE '\b[0-9]{12}\b|\b([0-9]{1,3}\.){3}[0-9]{1,3}\b|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|A[A-Z0-9]{28}'` returns no hits. Version strings like 0.3.2 do not match, and any other hit must be explained as a constant.
- `git tag --list 'v*'` is the same before and after the phase (the latest is still v0.3.2).
- After the user runs down, `aws resourcegroupstaggingapi get-resources --region eu-north-1 --tag-filters Key=Project,Values=adops-trial --profile adops-trial --query 'ResourceTagMappingList' --output text` prints nothing, and `aws budgets describe-budgets` shows no adops-trial budget.
- The private key file named in scripts/trial-ec2.sh no longer exists locally after down.

Failure examples:
- Plausible implementation: the Trial record pastes the Trial machine's `ssh ubuntu@ec2-13-48-...` command or a `df -h` block that includes the public IP.
- Plausible implementation: down is run, but a terminated instance's leftover security group failed to delete with DependencyViolation, and the record was committed without checking the tag listing.

Healer hint: The most likely failure is a check 5 collision that never really overlapped, because demo runs finish in seconds; bulk-load enough rows that one run holds the Warehouse lock for at least 30 s, start the PR while the Scheduled run is in Sync, and record both run windows plus a /proc/locks capture.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: scripts/ folder and trial tooling | missing. No scripts/ folder; no resource sampler anywhere. pyproject.toml builds only src/adops, so scripts/ is not in the wheel and g2/g3 do not apply. | pyproject.toml | Create scripts/trial-ec2.sh and a small sampler (e.g. scripts/trial-sample.sh) from scratch, checked with bash -n; keep them out of src/adops/templates. |
| needs: DuckDB Warehouse lock | present. warehouse_lock() takes fcntl.flock LOCK_EX/LOCK_NB on <duckdb file>.lock, polls 1 s, waits 30 min, raises WarehouseLocked. Every writer takes it; Branch runs take STAGE's lock. Unit tests cover waiting/timeout/release; no test SIGKILLs a real holder. Waiting prints nothing. | src/adops/infrastructure/warehouse_lock.py | No new lock code. Collision evidence must come from outside the run: Dagster run times vs GitHub step times, or /proc/locks / lsof on the .lock file. |
| needs: DuckDB blocks in the demo adops.yaml | present, commented out under each of dev/stage/prod (path .adops/warehouse[_stage/_prod].duckdb). tests/e2e/demo_project.py:use_shipped_duckdb_warehouse() shows the switch (uncomment, delete the Postgres block). | src/adops/templates/demo/adops.yaml | In the trial repo switch on stage and prod DuckDB blocks before the first push; keep paths under .adops/. |
| conflict: relative DuckDB path outside .adops/ resolves into releases/<commit>/ | duckdb_file() is project_dir/path. Releases get a symlink .adops -> ../../.adops, so .adops/ paths resolve to one shared host file for deploy, Server and Branch runs. A path outside .adops/ (e.g. warehouse.duckdb) would get a fresh empty file per release folder while Branch runs write to the checkout. | src/adops/infrastructure/release_folders.py | Trial keeps paths under .adops/. Candidate small fix: adops validate refuses (or warns on) a stage/prod DuckDB path outside .adops/, and playbooks state the rule. |
| needs: Server docker-compose | present. dagster_daemon/webserver: profile server, build ., network_mode host, ADOPS_PROJECT=/project/current, volume ./:/project, depend on dagster_meta postgres; daemon runs adops server-recover && exec dagster-daemon run. Containers run as root, so .adops files are root-owned. | src/adops/templates/demo/docker-compose.yml | No compose change. Runner user in docker group; read root-owned .adops via sudo when sampling disk. |
| needs: Server image from a local wheel | present. Project Dockerfile (python:3.12-slim) takes ARG ADOPS_PACKAGE; build with --build-arg ADOPS_PACKAGE=/build/adops-<v>-py3-none-any.whl after copying the wheel into the Server folder, as the 2026-11-28 Mac trial did. Repo at 0.3.2. Image has no ps/pkill. | src/adops/templates/server/Dockerfile | Build wheel locally with uv build --wheel, scp to the trial machine, build there; kill -9 from the host. |
| needs: generated workflows on one runner with both labels | present. PR workflow runs on [self-hosted, adops-stage]; stage (push to main, skips first push) and prod (release published, environment prod) run validate, server-release, reload, adops run --all --changed via docker compose run --rm dagster_daemon. Deploy/Branch runs execute in one-off containers regardless of ADOPS_ENVIRONMENT. One runner runs one job at a time. | src/adops/templates/github/workflows/adops-stage.yml | Runner labels adops-stage,adops-prod; ADOPS_SERVER_DIR as repo variable and prod environment variable. Collision must be Schedule (daemon) vs Branch run (runner). |
| conflict: promotion.md says one machine per Server | promotion.md 'Before you start' says one machine for stage and a separate one for prod; only run-stage-and-prod-on-a-mac.md Step 4 documents switching ADOPS_ENVIRONMENT (Mac, Postgres). Map decision says two runners. | docs/playbooks/promotion.md | Record decisions line that one runner + one switched Server supersedes 'two runners'; playbook presents a single switched Linux machine as a trial/small-team option, not a rewrite. |
| conflict: switching the Server between stage and prod | Switch = clean stop, edit ADOPS_ENVIRONMENT, up -d --no-build. Run history and Schedule state shared; server-recover fails every STARTED run whichever Environment made it and alerts as the new one. | docs/playbooks/run-stage-and-prod-on-a-mac.md | Run collision, two Scheduled runs and kill -9 while in stage; switch to prod only after a clean stop for release->prod. |
| conflict: horizon 12's crash E2E does not kill a lock holder | tests/e2e/test_server.py crash_and_restart uses docker compose kill on whole services while the test itself held the lock; it does not prove a killed holder releases the lock. | tests/e2e/test_server.py | Trial kill -9 must kill a run holding the lock mid-Sync/dbt, then show the lock is free (flock probe) and the DuckDB file still opens. |
| needs: a way to kill -9 the run process and recover | unknown. Run worker is a subprocess in dagster_daemon (DefaultRunLauncher, max_concurrent_runs 1); host-side sudo kill -9 <pid> via docker top works. No worker health check, so after killing only the worker the run may stay STARTED holding the run slot until a restart runs server-recover. | src/adops/templates/server/dagster.yaml | Kill the worker PID from the host, observe whether the run sticks in STARTED, then restart the daemon; a stuck run is recorded as a big bug unless a small fix fits. |
| needs: Schedule/Branch collision on one DuckDB file | present as mechanism: Branch run and scheduled stage run lock the same <server>/.adops/warehouse_stage.duckdb.lock. Demo runs take ~17-33 s; demo pipeline has no schedule (trials add one). DuckDB has no sleep. tests/e2e/test_demo_sync.py LOCK_PROBE is a reusable probe pattern. | tests/e2e/test_server.py | Force collision with an every-minute schedule plus a bulk-loaded shop Source (generate_series) to lengthen runs; record row counts with the sampled sizes. |
| conflict: lock-free DuckDB read-only opens | DriverConnectionProbe.duckdb() (MCP test-connection) and accept-schema for non-dev Environments open DuckDB read_only with no flock; DuckDB refuses a second-process open while a writer holds the file. adops validate is offline. | src/adops/infrastructure/connection_probe.py | Likely small bug (take the lock or report busy), fixable here with unit tests at 100% coverage; for the Breaking Change check accept in dev. |
| needs: Breaking Change accepted-by-record flow | present. accept-schema in dev writes pipelines/accepted/<id>.yaml; stage/prod apply records on next run; plan_deploy reruns that Pipeline in full on a new record. e2e trigger drops orders.customer_id on the shared Source, which also breaks demo dbt models. | src/adops/interface/accept_schema_command.py | Dev needs a baseline first; pick a column the models do not use (or edit models in the same PR); sequence: drop column, stage halts, accept in dev, PR with record, Branch green, merge, stage green, release, prod green. |
| needs: horizon 18's postgres-only stage e2e case | present. tests/e2e/test_demo_sync.py:506 test_a_changed_deploy_reruns_only_from_the_edited_model is parametrized ['postgres'] only; every Server e2e case already runs on duckdb too. Last budget record 17:11 of 20 min after h17. | tests/e2e/test_demo_sync.py | Adding 'duckdb' costs ~3 in-process stage runs; add only if the e2e job stays under 20 min (g4), else defer. |
| needs: CI e2e already exercises DuckDB on a Server | present. ci.yml e2e job runs scheduled run, crash recovery and held-run deploy Server cases for both postgres and duckdb on ubuntu-latest. | .github/workflows/ci.yml | No new DuckDB Server e2e cases; the trial adds real promotion, real collision, SIGKILL of the holder and sizing. |
| needs: Recorded trials table and minimum Server size | present table at promotion.md line 402 (rows 2026-11-26/27/28); no playbook states a minimum Server size; both say DuckDB Server must be Linux. | docs/playbooks/promotion.md | Add a trial row (no IPs/account ids/tokens) and a 'Minimum DuckDB Server size' statement in promotion.md 'Before you start', mentioned from run-stage-and-prod-on-a-mac.md. |
| needs: blockers to close | present open lines: DuckDB single-writer lock with dlt+snapshot store+dbt-duckdb in one run; dlt DuckDB type mapping/normalization. dbt_transform.render_duckdb_profile uses absolute path and threads 1. | docs/roadmaps/agentic-dataops/blockers.md | Mark both resolved citing trial evidence and existing duckdb e2e cases; type-mapping trouble would be a big bug recorded instead. |
| needs: AWS account facts for trial-ec2.sh | present as settled decisions: profile adops-trial, eu-north-1, Free plan until 2027-05-27 ~$120 credits, vCPU quota 16, m7i-flex.large eligible; sts get-caller-identity first; 72 h shutdown, opt-in $15 Budget, down deletes everything tagged adops-trial. 2026-11-27 trial ran Ubuntu 24.04 on this type. | docs/roadmaps/agentic-dataops/decisions.md | Script defaults profile/region, fails clearly with no fallback type, prints nothing committed with account id or IP. |
| guard g4: e2e 20-minute job | applies only if the h18 case gets a duckdb param. | .github/workflows/ci.yml | Measure e2e wall time before/after; defer if over 20 min. |
| guard g2/g5: 100% coverage, no pragma | applies to every small fix in src/adops, not scripts/*.sh. | pyproject.toml | Each fix ships unit tests at 100% line+branch coverage, run with ADOPS_TEST_POSTGRES_DSN set. |
| guard g7: workflows verified by parsing YAML | applies if a trial bug changes a generated workflow; tests in tests/unit/interface/test_init_command.py. | src/adops/templates/github/workflows/adops-prod.yml | Workflow fixes add YAML-parsing assertions. |
| guard g8/g11: Skill text bans and byte-identical Skills | applies if the trial changes a Skill. | src/adops/templates/demo/.claude/skills/adops-breaking-change/SKILL.md | Edit both template copies identically, avoid banned commands. |
| guard g10: v* tags publish to PyPI | release->prod creates v* releases in the throwaway trial repo only. | .github/workflows/release.yml | Never tag or push tags in this repository. |
| guard missing: no secrets or identifiers in trial records | No hook or CI check stops account ids, IPs, runner tokens or .env values reaching committed docs. | docs/playbooks/promotion.md | Plan a grep step before commit (12-digit ids, IPv4, ghp_/AKIA tokens) over changed docs and scripts. |
| needs: room on the 20 GB disk | unknown. No recorded Server image size; ~4 release copies kept, 3 postgres containers plus the Server image. | src/adops/infrastructure/release_folders.py | Sample df -h / and docker system df per check, including after the image build; up chooses 20 GB gp3 explicitly. |

## Repo guards this plan works under

| Id | What it enforces | Where defined | Phases touching it |
|---|---|---|---|
| g1 | ruff check passes (E,F,W,I,B,UP, line length 100) | `.github/workflows/ci.yml` | repo-wide gate |
| g2 | unit tests pass with 100% line+branch coverage of the adops package | `.github/workflows/ci.yml + pyproject.toml [tool.coverage]` | 1, 2 |
| g3 | project templates ship in the built wheel | `.github/workflows/ci.yml` | 1 |
| g4 | demo Project end to end in Docker passes within the 20-minute e2e job | `.github/workflows/ci.yml` | 2 |
| g5 | no pragma: no cover except TYPE_CHECKING | `docs/roadmaps/agentic-dataops/decisions.md (horizon 1)` | 2 |
| g6 | domain and application layers import no framework (dlt, dagster, typer, os.environ); engines sit behind ports | `docs/roadmaps/agentic-dataops/decisions.md (horizon 1)` | 2 |
| g7 | generated workflows are verified by parsing the generated YAML in unit tests | `docs/roadmaps/agentic-dataops/decisions.md (horizon 8)` | 2 |
| g8 | Skills never quote a banned command (git add -A, --env stage/prod, gh release), even inside a warning | `docs/roadmaps/agentic-dataops/decisions.md (horizon 15) + tests/unit Skill text checks` | 2 |
| g9 | Run Log text equals the CLI's printed text through one shared result_lines, masked with Secret values; store/driver errors report only the error type | `docs/roadmaps/agentic-dataops/decisions.md (horizon 11)` | repo-wide gate |
| g10 | pushing a v* tag publishes the adops package to PyPI; phases must not create or push tags | `.github/workflows/release.yml` | 1, 2 |
| g11 | demo and plain templates ship byte-identical Skills | `tests/unit/interface/test_assistant_skills.py:134` | 2 |

Not enforced by any guard: keeping account ids, IPs and tokens out of committed files — both phases grep for them before commit.

## Out of Scope
- Separate stage and prod machines, or two Servers/runners on one machine — user chose one Server switched by ADOPS_ENVIRONMENT
- A Postgres-Warehouse trial on AWS — already proven 2026-11-26/27/28
- DuckDB Heavy-read path (ADR-0018) — checked inside the Mongo work (MAP #23)
- MongoDB Source — later horizon
- Big-data Warehouse or DuckDB scaling beyond demo data — ADR-0019
- Freshness alerts — MAP #21
- Making trial-ec2.sh a supported provisioning tool (Terraform/CDK, HA) — throwaway trial helper
- Big bugs found by the trial — recorded, become a later horizon
- A deploy while a run is in progress on DuckDB — not one of the 7 checks
- Required reviewers / prod approval gates — refused on private GitHub Free repos
- Claude running up/down or approving AWS spend — the user does
- Marking other stale blockers resolved — PLAN housekeeping, not this horizon's phases
- Separate phase for the resource sampler script - fails the one-deliverable-worth-a-phase gate: ~40 lines used only by the trial, a step inside the trial phase
- Separate phase to fix lock-free DuckDB read_only opens in accept-schema and MCP test-connection - fails the needed-now gate: the 7 checks accept in dev and do not call test-connection; fixed inside the trial phase only if a check hits it, else stays a recorded known bug
- adops validate refusing a stage/prod DuckDB path outside .adops/ - fails the needed-now gate: the trial keeps paths under .adops/; this horizon only states the rule in the playbook
- Adding 'duckdb' to the h18 postgres-only test_a_changed_deploy_reruns_only_from_the_edited_model e2e case - fails the needed-now gate and risks the g4 20-minute e2e budget (17:11 recorded); not one of the 7 checks
- A status subcommand for trial-ec2.sh - speculative: down already lists and fails on anything left tagged
- Fixing a run stuck in STARTED after kill -9, DuckDB corruption after kill -9, or DuckDB type-mapping failures - big bugs by the user's rule: recorded in blockers.md for a later horizon

## Required Materials

| Name | Kind | Why | How to get it |
|---|---|---|---|
| adops-trial AWS login | credential | Run the 7 DuckDB Server trial checks on AWS / Add trial machine script with credit guard: up and down need fresh short-lived credentials for the trial account | The user runs `aws login --profile adops-trial` before `scripts/trial-ec2.sh up` and again before `down` if they expired |
| Empty private GitHub trial repo | tool | Run the 7 DuckDB Server trial checks on AWS: PR, merge and release checks need a fresh repo whose first push is the adops init --demo Project | The user creates it empty on GitHub (no README) and shares the name; deleted after the trial |
| Self-hosted runner registration token | credential | Run the 7 DuckDB Server trial checks on AWS: register one runner with labels adops-stage,adops-prod on the Trial machine | Trial repo Settings > Actions > Runners > New self-hosted runner (or `gh api -X POST repos/<owner>/<repo>/actions/runners/registration-token`); never written to any file |
| GitHub prod environment with ADOPS_SERVER_DIR | tool | Run the 7 DuckDB Server trial checks on AWS: the release -> prod workflow runs under environment prod and reads ADOPS_SERVER_DIR | Create with `gh api -X PUT repos/<owner>/<repo>/environments/prod` and set the variable for the repo and the environment |

## Success Criteria
- See stage-1 report: (1) scripts/trial-ec2.sh up/down with identity, vCPU-quota and free-tier checks, adops-trial tags, 72h shutdown, opt-in $15 Budget, down leaves nothing tagged; bash -n passes. (2) user ran up and down. (3) over SSH on one machine, one runner with both labels, one Server switched by ADOPS_ENVIRONMENT, DuckDB Warehouse: all 7 checks pass, or a check failed by a recorded big bug is reported as failed (PR Branch run, merge->stage, release->prod, two Scheduled stage runs, Schedule/Branch collision serialized by flock, kill -9 with lock release and recovery, Breaking Change halted then accepted by record). (4) per-check peak memory/CPU/disk kept. (5) promotion.md Recorded trials row + minimum DuckDB Server size in the playbooks. (6) DuckDB lock and type-mapping blockers resolved, or the failure recorded in blockers.md as a big bug. (7) small bugs fixed with unit tests, 100% coverage gates green; big bugs recorded. (8) no secrets, account ids, IPs or tokens in records/commits.
- Add trial machine script with credit guard: scripts/trial-ec2.sh exists, passes `bash -n`, and implements up (identity, vCPU-quota and free-tier checks, adops-trial tags, 72-hour shutdown, opt-in $15 Budget) and down (deletes everything tagged adops-trial and fails if anything remains).
- Run the 7 DuckDB Server trial checks on AWS: A new dated row under 'Recorded trials' in docs/playbooks/promotion.md recording each of the 7 DuckDB Server Trial checks as pass or fail (any fail backed by a big-bug entry in blockers.md) with per-check peak memory, CPU and disk, alongside a stated Minimum DuckDB Server size in that playbook.

## Map-time decisions this horizon carries (full text)

The 2026-11-28 MAP lines in decisions.md were truncated to 240 characters and point here.

- 2026-11-28 | map | Full DuckDB support must be proven by a real run: a DuckDB Server trial (MAP #20) runs right after horizon 19 and before the Mongo Source; the DuckDB Heavy-read path (ADR-0018) gets its own check inside the Mongo work — user choice
- 2026-11-28 | map | The DuckDB Server trial runs on one AWS m7i-flex.large (2 vCPU, 8 GB; Ubuntu, 20 GB disk, nearest region) hosting both stage and prod with two runners, tagged adops-trial, created and deleted by scripts/trial-ec2.sh up|down that the user runs; no VM on the Mac — user choice
- 2026-11-28 | map | The user's AWS account is on the Free plan (credits, no card charges; t3.medium/t3.large not allowed): a t3.small (2 GB) would run out of memory at the estimated 3-4.5 GB peak of the collision check, so the Free-plan-eligible m7i-flex.large is used; script re-checks the console's free-tier-eligible list when it runs — user choice
- 2026-11-28 | map | Credit guard: `up` schedules a shutdown 72 hours after start and, after asking, creates an AWS Budget alert at $15 of credit use; `down` deletes everything tagged adops-trial — user choice
- 2026-11-28 | map | The trial samples memory, CPU and disk during each of its 7 checks, and the playbooks then state a minimum DuckDB Server size — user choice
- 2026-11-28 | map | The DuckDB trial passes only with all 7 checks: PR Branch run, merge to stage, release to prod, two Scheduled stage runs, a Schedule/Branch collision on one DuckDB file, a kill -9 crash with lock release, and a Breaking Change accepted by record — user choice
- 2026-11-28 | map | The trial AWS account was opened 2026-11-27, so it is on the new Free plan (m7i-flex.large eligible); trial-ec2.sh must first confirm with `aws sts get-caller-identity` that the local credentials belong to that account, and fail clearly if the account's On-Demand vCPU quota is below 2 — user fact
- 2026-11-28 | map | Trial AWS access checked: CLI profile adops-trial (aws login, short-lived credentials), region eu-north-1, Free plan ACTIVE until 2027-05-27 with ~$120 credits, On-Demand standard vCPU quota 16, m7i-flex.large free-tier eligible in eu-north-1; trial-ec2.sh uses AWS_PROFILE=adops-trial — fact


Superseded by the user on 2026-11-28 (horizon 20 planning): 'two runners' → one runner with both labels and one Server switched between stage and prod by ADOPS_ENVIRONMENT.

## Quality Gate

Lite path, one critic pass. 0 blockers raised. 1 major (requiredMaterials empty although phase 2 had EXTERNAL inputs) — fixed mechanically by lifting those inputs into Required Materials (a step the orchestrator had skipped). 10 minors; four cheap ones applied as wording fixes (phase 2 'Done when' allows a recorded failed check; dev baseline before check 7; success criterion 6 allows a recorded big bug; dropped a stale e2e assumption). Accepted debt (6 minors): open-ended size of trial-forced fixes; collision overlap criterion has no minimum wait; no g9 note; plus three pass-level remarks. No verification or healer call. Verdict: **passed**.

## Cost

Budget stated before Stage 1: 5–7 Agent calls (lite path). Actual: 5 (analyze, discovery, decompose, rubrics, critic). No patch calls, no Stage 3.5 (nothing size-cut).

## Full analysis

**Domain shape:** technical — Infrastructure and operational proof (VM provisioning, self-hosted CI promotion, file locking, crash recovery, sizing) with no new business rule.

| Term | Meaning |
|---|---|
| Trial machine | The single adops-trial tagged AWS m7i-flex.large created by scripts/trial-ec2.sh up, deleted by down, auto-stopped after 72 hours. |
| DuckDB Server | The adops Server plus self-hosted runner on a Linux host whose Warehouse is a DuckDB file, run as stage or prod by switching ADOPS_ENVIRONMENT. |
| Warehouse lock | The per-run flock on <duckdb file>.lock serializing writers, waiting 30 minutes then failing without retry. |
| Trial check | One of the 7 required pass/fail scenarios. |
| Resource sample | Peak memory, CPU and disk measured on the Trial machine while a Trial check runs. |
| Minimum DuckDB Server size | Smallest vCPU, memory and disk the playbooks recommend, from the Resource samples. |
| Trial record | The dated row in promotion.md Recorded trials. |
| Credit guard | 72-hour shutdown, opt-in $15 Budget alert, and delete-everything-tagged down. |

**Assumptions**
- confirmed: one Server per machine switched by ADOPS_ENVIRONMENT, one runner with both labels (supersedes map 'two runners')
- confirmed: small trial bugs fixed in this horizon, big ones recorded
- confirmed: user runs up/down; Claude drives checks over SSH
- Trial follows the 2026-11-28 Mac trial shape: fresh empty private demo repo, adops init --demo, Server image from the local wheel, demo DuckDB warehouse blocks switched on for stage and prod
- Resource sampling uses standard Linux tools (vmstat/free/df/docker stats loop to a file); no new adops feature
- SSH security group limited to the user's current public IP; key pair made by up and deleted by down; both tagged adops-trial
- kill -9 targets the run process inside the Server container, as in horizon 12's crash E2E
- Breaking Change check uses the existing accepted-change record flow
- No shellcheck: script checked with bash -n and by running it

**Risks**
- Map decision says two runners; user's newer answer (one runner, one Server switched) must be recorded as superseding
- 20 GB disk may fill during the Server image build plus release folders and DuckDB files
- Collision peak (est. 3-4.5 GB) plus Dagster/Docker overhead may approach 8 GB; an OOM kill would muddy the kill -9 check
- Short-lived aws login credentials may expire mid up/down, leaving tagged resources billing credits
- 72-hour shutdown only stops the instance; EBS keeps costing until down
- Free plan may refuse m7i-flex.large; script must fail clearly with no fallback type
- Forcing a Schedule/Branch collision needs timing control since demo runs take ~10-25 s
- kill -9 mid-write could corrupt the DuckDB file — a big bug, recorded not fixed
- DuckDB type mapping differences may break sources.yml/models/Check measurements beyond a small fix
- Runner token, IP, account id or .env values could leak into the trial record or commits
- Switching one Server between stage and prod may leave schedules or root-owned .adops files from the other Environment
