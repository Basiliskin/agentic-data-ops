# Upgrade a Server

Use this playbook when a stage or prod deploy stops with
`This commit changes the Server config: <files>`. That happens after you merge the pull request
that `adops upgrade` made, or any commit that changes `Dockerfile`, `docker-compose.yml` or a
`server/*.yaml` file.

Those files sit at the root of `<your-server-folder>`. Every release folder shares them, and Docker
reads them only when it builds and starts the containers. A deploy never changes them, because that
would restart the Server under a run in progress. So `adops server-release` stops, changes no file,
and you rebuild the Server once by hand. The `Dockerfile` holds the adops version the Server runs
(`ARG ADOPS_PACKAGE=adops==<version>`), so a new version reaches the Server only through this
rebuild.

## Before you start

- The Server folder must already use release folders: it has a `releases/` folder and a `current`
  link. If the deploy stopped with `... has the old layout ...` or `... is half moved ...`, first do
  [One-time move to release folders](promotion.md#one-time-move-to-release-folders), then come back.
- Find `<commit>`: the commit the stopped deploy was deploying. It is the merge commit of the pull
  request, shown at the top of the deploy's run page under **Actions**.
- When the upgrade goes to a stricter adops release, check that the version the Server runs now
  passes it. For 0.10.0 to 0.11.0, look for `heavy:` lines whose reason is still `...` in the
  Pipelines the Server has now, quoted or not:
  `grep -rnE "reason: *[\"']?\.\.\.[\"']?(,|\}| *$)" <your-server-folder>/current/pipelines/`.
  If there are any, do not rebuild at `<commit>`: the upgrade is already merged, so go to
  [If the upgrade is merged and the Server's version breaks the new rules](#if-the-upgrade-is-merged-and-the-servers-version-breaks-the-new-rules).
  Next time, [fix them before the upgrade](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0100-fix-sample-reasons-first)
  and the rebuild needs no detour.
- For 0.11.0 to 0.12.0 there is nothing to fix first. A Project without Community Sources gets no
  extra full rerun from the upgrade. If the Project has Community Sources (`type: airbyte`), the
  Server container needs access to PyPI the first time it runs each pinned connector version: that
  run installs it into its own virtual environment under `.adops/connectors/`, and later runs of the
  same pin reuse it. Editing a Community Source entry reruns only the Steps that read it, because
  those entries are not part of the Settings Marker.
- For 0.12.0 to 0.13.0 there is nothing to fix first, and a Project with no `pii:` on Community
  Source tables gets no reload from the upgrade. Add `pii:` lines on Community tables only after this
  rebuild, in a pull request: a 0.12.0 Server refuses them. In each Environment, the first run with a
  new `drop`, `hash` or `redact:` line on a Community table drops that table and its dlt state and reads the whole stream
  again, with no `heavy:` approval (a `keep` line reloads nothing in stage or prod, where the column
  stays raw); if that reload fails, the table stays missing until the next good
  run. A `hash` on a column loaded as a number halts the run until `adops accept-schema` writes a
  record, then the table reloads with that column as text. The details are in the README's
  [Upgrading from 0.12.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0120-pii-on-community-tables).
- For 0.13.0 to 0.14.0 there is nothing to fix first, and a Project that adds no `mode: incremental`
  on a Community table and accepts no Community primary-key retype gets no reload from the upgrade.
  Add the `mode: incremental` and `cursor:` lines, or a key-retype record, only after this rebuild,
  in a pull request: a 0.13.0 Server refuses them. The first Incremental run of a table loaded by
  Full Refresh reads the whole stream and replaces it, then later runs merge new rows by primary key.
  A key retype is applied by `adops accept-schema` in dev and with `--branch`, and by the
  accepted-change record in stage, prod and a Branch Environment: the first run after it drops that
  table and its dlt state, bookmark included, and reads the whole stream again, with no `heavy:`
  approval. Any reload (a `pii:` change, a key retype, a Warehouse switch) clears the bookmark the
  same way. If that reload fails, the table stays missing until the next good run. A key retype
  accepted with 0.13.0 or earlier is never reloaded. The details are in the README's
  [Upgrading from 0.13.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0130-incremental-community-tables).
- For 0.14.0 to 0.15.0 there is nothing to fix first, nothing to edit before this rebuild, and no
  reload on upgrade: a Project that edits no `warehouse:` block gets no change. After a Warehouse
  Switch, each SQL or MongoDB table a Step reads whole is a Heavy Read with the reason "reloaded
  whole because the Warehouse changed" (0.14.0 called it a first run). In dev, a Branch Environment
  and any other Environment except stage and prod, such a table over `heavy_limit` is refused until
  a person agrees and the usual `heavy:` line is merged in a pull request; stage and prod run on and
  the Server sends a Heavy Read Alert before the read. Community tables are still not judged. A Step
  whose dlt folder already exists in the new State Folder gets the plain first-run reason. The
  details are in the README's
  [Upgrading from 0.14.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0140-the-warehouse-switch-reason).
- For 0.15.0 to 0.16.0 rebuild the Server first; there is nothing to edit before this rebuild and no
  reload on upgrade, but a table can change without an edit. New values of a type change you accepted
  earlier now always go to `<column>__v_<type>`, even when they fit the old column; the
  primary key of a SQL or Community table is the exception and keeps its own column. To see which
  columns this touches before the rebuild, run `grep -rn retyped pipelines/accepted/` in the Project.
  After the first runs, point dbt models and declared Checks at the new column: a `not_null` Check on
  the old one fails (on an Incremental table from the first run that loads new rows), and an
  `accepted_values` Check on it passes without judging the new values. Two things may need a
  clean-up, once. An old shared `heavy_<source>` schema may remain, because a Step's next heavy load
  drops only its own tables from it. Once every Server and Project that uses the Warehouse runs
  0.19.0 or later, the first release with `adops clean-staging`, drop it as in
  [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies). A dev table stuck on an
  accepted `pii: hash` of a number column, which only a heavy load had ever filled, needs
  `DROP TABLE raw_<source>.<table>`; the next run loads it hashed. The known limits: a renamed,
  removed or no longer heavy Step leaves its last Staging Copy behind (the same command drops it);
  removing `pii: hash` from a number column sends new values to a new column; a MongoDB cursor
  retyped with a `columns:` pin is read again from the change on every run; and a MongoDB field such
  as `Region__c` still gets an extra empty `region_c` column. The details are in the README's
  [Upgrading from 0.15.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0150-staged-loads-and-type-changes).
- For 0.16.0 to 0.17.0 there is nothing to edit before this rebuild
  and no reload on upgrade. Small Full Refresh tables of SQL and MongoDB Sources now load through a
  hidden Staging Copy, so a failed run keeps yesterday's rows. On a DuckDB Warehouse, check the free
  disk before the rebuild: a Step now stops with `not enough free disk to read ...` before it reads
  the Source unless 1.5 times the Source size of all its Full Refresh tables together is free, on the
  disk with the DuckDB file and on the one with the Project's `.adops` folder. Free some disk, or
  split the Step into smaller ones. If a dbt model joins `_dlt_load_id` to `_dlt_loads`, change it: a
  swapped row has no match there. After the upgrade, a Step you rename or remove can leave a
  `heavy_<source>_<token>` schema: from 0.19.0, `adops clean-staging --delete` drops it, as in
  [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies). On Postgres the old copies of
  small tables in `raw_<source>_staging` can be emptied by hand. The details, with the SQL, are in
  the README's
  [Upgrading from 0.16.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0160-small-tables-keep-yesterdays-rows).
- For 0.17.0 to 0.18.0 there is nothing to edit before this rebuild and no reload on upgrade. A
  small `adops backfill` of a table over `heavy_limit` can
  newly stop in every Environment except stage and prod, when the table has no valid `heavy:`
  approval and its only cursor index cannot find the changed rows, such as a hash or most partial
  indexes. Add a usable index on the Source, or a `heavy:` approval that a person agreed to. The
  details are in the README's
  [Upgrading from 0.17.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0170-fewer-whole-table-counts).
- For 0.18.0 to 0.19.0 there is nothing to edit before this rebuild and no reload on upgrade. After
  the rebuild the Server has a new command, `adops clean-staging`. It lists Staging Copies that
  renamed or removed Steps left behind, and with `--delete` it drops every copy adops can prove it
  made, without asking. That cannot be undone, so read
  [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies) before you use it. The
  details are in the README's
  [Upgrading from 0.18.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0180-clean-up-leftover-staging-copies).
- For 0.19.0 to 0.20.0 there is nothing to edit before this rebuild and no reload on upgrade. No
  command or option is new. After the rebuild `adops clean-staging` says more about what a delete
  removes and what happened, and exit code 1 can now also mean an unknown result or, on Postgres, a
  lost lock. `--delete` still drops every copy adops can prove it made, without asking, so read
  [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies) before you use it. The
  details are in the README's
  [Upgrading from 0.19.0](https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0190-clearer-clean-staging-results).

## Rebuild the Server at the merged commit

Run these on the Server machine, not on your own checkout.

1. Make sure no run is in progress: on the Dagster page, open **Runs**; nothing may be Queued,
   Starting or Started. A rebuild restarts the Server, and a restart kills runs in progress.
2. Bring the Server config files to that commit. `git restore` also deletes a `server/*.yaml` file
   the commit removed:

   ```sh
   cd <your-server-folder>
   sudo -u <runner-user> git fetch origin
   sudo -u <runner-user> git restore --source=<commit> --worktree -- Dockerfile docker-compose.yml server
   ```

3. Build the new image and restart the Server. `--build` is what installs the new adops version;
   without it the old image keeps running and the next deploy stops again. `--wait` returns once
   every container is running and healthy, and fails if one is not:

   ```sh
   sudo -u <runner-user> COMPOSE_PROFILES=server docker compose up -d --build --wait
   ```

   If you also run Grafana on this Server, use `COMPOSE_PROFILES=server,grafana`.
4. Check it worked. Every service shows `running` (and `healthy` for `dagster_meta`), and the
   version printed is the one on the `ARG ADOPS_PACKAGE` line of the `Dockerfile`:

   ```sh
   sudo -u <runner-user> docker compose --profile server ps
   sudo -u <runner-user> docker compose --profile server exec dagster_daemon adops --version
   grep ADOPS_PACKAGE= Dockerfile
   ```

## Re-run the deploy

Open the deploy that stopped (under **Actions** in the Project repository) and click
**Re-run jobs**. The files now match, so `adops server-release` goes on; its log ends with
`current: releases/<commit>`.

## If the upgrade is merged and the Server's version breaks the new rules

Use this when the upgrade is already merged and the version on the Server breaks a rule of the new
release, such as a `heavy:` reason left as `...` for 0.11.0, whether or not you have rebuilt yet.

After a rebuild, the Server first loads `current`, the last version you deployed. If that version
breaks a rule of the new release, every Pipeline on the Server stops loading. Running containers and
the right `adops --version` from step 4 do not prove the Pipelines loaded: on the Dagster page, the
code location shows an error. From the rebuild until the fixed version is deployed, nothing is
scheduled on that Server, so do steps 2 and 3 one right after the other. Re-running the deploy that
first stopped does not help: it checks out the old commit again, and the new adops refuses it at
**Validate the new version**. Deploying the fix before the rebuild does not work either: the deploy
stops with `This commit changes the Server config`, because the fix commit holds the new
`Dockerfile`.

1. Put the fix on main: write the real reasons in place of `...` and merge it. Call that merge
   commit `<fix-commit>`. It already contains the upgrade, so its `Dockerfile` is the new one.
2. If you have not rebuilt yet, rebuild at `<fix-commit>`, not at the upgrade commit: follow
   [Rebuild the Server at the merged commit](#rebuild-the-server-at-the-merged-commit) with
   `<fix-commit>` as `<commit>`. If you already rebuilt at the upgrade commit, skip this; the
   Server config files are the same.
3. Deploy `<fix-commit>`:
   - **stage**: the merge in step 1 started a deploy of `<fix-commit>`. If it stopped with
     `This commit changes the Server config`, because it ran before the rebuild, open that run and
     click **Re-run jobs**. Do not re-run the deploy of the upgrade commit.
   - **prod**: a prod deploy starts only when a GitHub release is published. Publish a new release
     at `<fix-commit>` (a release of the upgrade commit still has the sample reason), rebuild prod at
     `<fix-commit>` as in step 2, and re-run that release's deploy if it stopped before the
     rebuild.
4. The deploy's **Reload the Server's Pipelines and Schedules** step passes only when the Server
   loaded them. From then on the Server is scheduling again.

## Clean up leftover Staging Copies

`adops clean-staging` comes with 0.19.0, so rebuild the Server for 0.19.0 or later first. Run it on
the Server machine. These are the stage commands; on a prod Server write `--env prod`
(without `--env` the command looks at dev). First list what is there; this changes nothing:

```sh
cd <your-server-folder>
sudo -u <runner-user> docker compose --profile server run --rm --no-deps dagster_daemon adops clean-staging --env stage --project /project/current
```

Before you delete, read the list. `--delete` drops **every** copy adops can prove it made, does not
ask, cannot leave one out and cannot be undone:

- It covers the whole Warehouse, so copies of other Environments and Projects go too.
- It takes everything in a copy, including tables people added. On Postgres it also removes any view
  elsewhere that reads from a dropped copy. The output of 0.19.0 does not name that view; from 0.20.0
  it does.
- Do not use it yet while the list shows an old shared schema, `heavy_<source>` without the
  five-character token at the end, and any Server or Project on that Warehouse is older than 0.19.0.
  An older adops may still be loading there.

It waits up to 5 minutes for running Pipelines and holds back new runs meanwhile:

```sh
sudo -u <runner-user> docker compose --profile server run --rm --no-deps dagster_daemon adops clean-staging --env stage --project /project/current --delete
```

The output says more from 0.20.0; 0.19.0 does not do this. Rebuild the Server for 0.20.0 or later to
get it:

- On Postgres, the list names the views elsewhere that read from a copy and would go with it, and the
  delete result names the ones that went. A few rare kinds of view go unnamed. A copy whose views
  cannot be read is not dropped, and the list stops with exit code 1 if it cannot read them.
- The list marks a proven copy that `may be an old shared schema`. A missing mark is no proof that a
  schema is new.
- On Postgres, if the Warehouse lock is lost during a delete, adops drops nothing more once it
  notices, lists the copies it did not try and ends with exit code 1. Check the runs that started in
  that time, and run a failed one again.
- After an error, adops looks again and reports the copy as dropped, not dropped or unknown. Unknown
  also gives exit code 1; list the copies again to see whether it is still there.

What each group in the output means, and what the output cannot promise, is in the README's
[Clean up leftover Staging Copies](https://github.com/Basiliskin/agentic-data-ops#clean-up-leftover-staging-copies).
