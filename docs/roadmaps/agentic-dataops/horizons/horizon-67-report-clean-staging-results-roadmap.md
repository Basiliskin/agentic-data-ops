# Horizon 67: clean-staging reports exactly what it did

A horizon is one small, separately planned round of work.

## 🎯 What are we trying to achieve?

`adops clean-staging` tells a person which views a delete will take along, what really went, and when it had to stop. The backfill example in the promotion playbook works in a Server folder. It is done when this is proven on real Postgres and DuckDB and one pull request is green.

## 🧠 Why does this change need to happen?

The command deletes hidden staging schemas and cannot be undone. Today it can remove a view that somebody else built without naming it, go on after it lost the lock that keeps runs out, and say "not dropped" about a schema that is gone. One documented backfill command reads old settings on a Server.

## At a glance

- Phases: 3
- Complexity: Medium
- Main risk: the lock can still be lost while one drop is running. adops reports that, but cannot prevent it.
- Quality target: 100% unit coverage and all ci jobs green on one pull request
- Testing focus: a killed lock session, errors around a drop, and the named views compared with the views really gone, all on real Postgres
- The user is asked before anything is pushed and again before the merge; no version change, tag or release

## Order of work

```
Phase 1 — Stop on a lost lock, report drops truthfully
        ↓  (Phase 2 adds the views to the results that Phase 1 makes truthful)
Phase 2 — Name dependent views and possible old schemas
        ↓  (Phase 3 describes the final texts)
Phase 3 — Document the new output, open the pull request
```

```mermaid
graph TD
  P1["Stop on a lost lock, report drops truthfully (truthful-drop-results)"]
  P2["Name dependent views and possible old schemas (name-dependent-views)"]
  P3["Document the new output, open the pull request (document-clean-staging-results)"]
  P1 --> P2
  P1 --> P3
  P2 --> P3
```

### Phase 1 — Stop on a lost lock, report drops truthfully

Technical ID: `truthful-drop-results` · Staging Copy clean-up · cross-cutting · medium blast radius (how much it can affect)

**Goal** — `adops clean-staging --delete` stops dropping when it no longer holds the Warehouse lock, and reports every Staging Copy (a hidden `heavy_...` schema left by a load) as what really happened to it: dropped, not dropped or unknown. Result: A working `adops clean-staging --delete` that stops after a lost lock and reports each copy as dropped, not dropped or unknown, proven by tests on real Postgres and DuckDB.

**Why** — The Warehouse lock keeps runs out while copies are dropped. Today, if its database session is killed, adops does not notice and goes on, and a drop that succeeded just before the connection broke is shown as not dropped. This is one small slice across layers: the lock code, the use case, the database adapter and the printed text only make sense together, so it is not cut by layer.

**Changes**

- CHOICE, how the lock's state reaches the use case: make `warehouse_lock` yield a small frozen value `HeldLock` with two callables, `step_aside` (as today) and `still_held`. `for_run` passes on only `.step_aside`. `for_repair` passes `.still_held` to a private field of `RepairHandle`, which gets one new public method `lock_is_held() -> bool`. Add the same method to the `RepairWarehouse` port and to `FakeRepairHandle`, because a parity test compares their public names. The signature of `for_repair` stays the same, and drop-branch, server-rollback and the run code are not edited and never call the check.
- Code that stands in for `warehouse_lock` in a run must pass the yielded value on, or `for_run` fails on `.step_aside`. In `LOCK_PROBE` in `tests/e2e/test_demo_sync.py` write `with real_lock(*args, **kwargs) as held:` and `yield held`; do the same in the `recording` helper of `tests/unit/infrastructure/test_environment_warehouse.py`. No assertion changes. Run `test_two_stage_runs_at_once_do_not_overlap_on_the_warehouse` locally with Docker in this phase, so that a mistake does not first show in CI.
- For the Warehouse-wide Postgres lock, `still_held` runs `SELECT 1` on the lock's own connection and returns False on `psycopg.Error`, without keeping driver text. The connection's `closed` flag is not enough: it was measured to stay False after the session is killed. For the DuckDB file lock return True, because no other process can end it. Give the one-Pipeline lock the same `SELECT 1` check, so the value means the same everywhere. Do not change the connection options in `_connect`, because runs use them too.
- In `delete_staging_copies`, keep the handle from `for_repair` and pass `lock_is_held` to `_drop_proven`. Ask it before each drop. On the first False, drop nothing more and do not take the lock again.
- CHOICE, lock lost during or after the last drop: ask once more after the last drop, if at least one drop was tried. If the lock is gone, report it and exit 1, although no copy is left to handle. Staying silent would not be safe: a run could have started during that drop and lost its new Staging Copy. Reporting is safe: such a load can fail, but visible tables are not touched, and a loss just after the drop finished gives only a needless warning.
- CHOICE, what the result holds: add `lock_lost: bool = False`, `not_tried: tuple[str, ...] = ()` (the proven copies not dropped because the lock was lost) and `unknown: tuple[str, ...] = ()` to `DeletedStagingCopies`. `complete` is False when any of them is set, so the exit code is 1. The empty defaults keep today's equality tests valid.
- Print `The Warehouse lock was lost before adops finished, so a run may have started meanwhile. adops dropped nothing more after it noticed. Check the runs that started in that time, and run a failed one again.` when the lock was lost. List `not_tried` under `Not dropped, because the Warehouse lock was lost:`. Copies already dropped stay under `Dropped Staging Copies:`.
- Add `DropOutcome.UNKNOWN`. In `WarehouseStagingCopies.drop`, set a flag right before `drop_schema` is called. An error before that flag stays FAILED without another look, because then it is certain that nothing was dropped. A lock timeout from the DROP itself stays IN_USE.
- CHOICE, second look after any other error once the DROP was sent: call `marker_names(schema)` on a new connection. None means the schema is gone: report GONE, which does not cause exit code 1. Any other answer means it is still there: report FAILED. `SchemaInUse` or `WarehouseUnreachable` means adops could not look: report UNKNOWN. Use `marker_names` and not the plain schema list, because it waits up to 10 seconds for a drop that Postgres is still finishing. Keep `drop` from ever raising, and do not edit `drop_schema`, which drop-branch shares.
- Print UNKNOWN copies under `Unknown: the drop ended with an error, and adops could not check whether the schema is gone:`, and after a blank line, so that the `printed` test helper does not read it as a schema name, the line `List the copies again to see whether these are still there.` The reason must be true in every case, also when another session holds the schema at the second look. Print the existing `Run the same command again ...` line only when a copy is in use, failed or not tried. Keep every other text exactly as it is.
- Let `FakeLocks` yield a `HeldLock` and lose the lock after a named event. Test the use case with the lock lost before the first drop, between drops and during the last drop.
- Test on real Postgres: end the session named `adops-warehouse-lock` with `pg_terminate_backend` after the first of three drops, and during the last one. Check the printed groups, the schemas really left, and exit code 1. Also run the check on a real DuckDB lock.
- Test the second look with a wrapped `drop_schema`: the real drop succeeds and then raises (reported dropped, exit 0); it raises before dropping (not dropped, exit 1); it drops, raises and no new connection opens (unknown, exit 1); another session holds the schema at the second look (unknown). The existing failed-drop tests keep their expectations.

**Files / areas**

- src/adops/infrastructure/warehouse_lock.py
- src/adops/infrastructure/environment_warehouse.py
- src/adops/application/environment_warehouse.py
- src/adops/application/clean_staging.py
- src/adops/infrastructure/staging_copy_admin.py
- src/adops/interface/clean_staging_command.py
- tests/unit/application/fakes.py
- tests/unit/application/test_clean_staging.py
- tests/unit/application/test_fake_environment_warehouse.py
- tests/unit/infrastructure/test_warehouse_lock.py
- tests/unit/infrastructure/test_environment_warehouse.py
- tests/unit/infrastructure/test_staging_copy_admin.py
- tests/unit/interface/test_clean_staging_command.py
- tests/e2e/test_demo_sync.py (LOCK_PROBE wraps warehouse_lock and yields nothing today)

**How to verify**

- A lost Warehouse lock stops further drops: A test in tests/unit/infrastructure/test_staging_copy_admin.py runs the real command on Postgres with three proven copies, ends the session whose application name is `adops-warehouse-lock` with `pg_terminate_backend` after the first drop, and asserts: one copy under `Dropped Staging Copies:`, the other two under `Not dropped, because the Warehouse lock was lost:`, both still in the database, exit code 1.
- Each copy is reported as what really happened: Real-Postgres test: the DROP succeeds and then an error is raised. The copy is under `Dropped Staging Copies:` and, with no other problem, the exit code is 0.
- Output and exit codes without a new problem stay the same: `git diff main -- tests/unit/interface/test_clean_staging_command.py` changes no expected text or exit code in a test that existed before, including `test_delete_drops_the_proven_copies_and_says_what_it_kept`.
- Runs, drop-branch and rollback behave as before: `git diff main --stat` shows no change to src/adops/application/run_lifecycle.py, src/adops/interface/drop_branch_command.py, src/adops/interface/rollback_command.py or src/adops/infrastructure/warehouse_schemas.py.
- The use case asks a port and sees no driver detail: `lock_is_held` is on `RepairWarehouse`, `RepairHandle` and `FakeRepairHandle`, and `uv run pytest tests/unit/application/test_fake_environment_warehouse.py` passes.

**Done when** — A working `adops clean-staging --delete` that stops after a lost lock and reports each copy as dropped, not dropped or unknown, proven by tests on real Postgres and DuckDB. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards** (checks the repo already enforces)

- g3: the use case gets the lock check as a method of the existing port; the application layer imports no database driver.
- g4: every new branch has a test, including the DuckDB check and both failed second looks; coverage stays at 100% without exclusions.
- g6: run `uv run ruff check` on the changed files; lines stay within 100 characters.
- g8: only the lock probe in tests/e2e/test_demo_sync.py is edited, to pass the yielded value on; that test runs locally with Docker in this phase, and the CI jobs confirm it on the pull request.

<details><summary>Reference: full acceptance criteria</summary>


#### A lost Warehouse lock stops further drops (`lost-lock-stops-drops`, minimum 8/10)

When the database session holding the Warehouse lock is killed during `--delete`, adops drops nothing more after its next check, says so and exits 1. 8 = proven on real Postgres for a loss between drops and during the last drop; 10 = also proven before the first drop, and every printed group is compared with the schemas really left.

Pass criteria:

- A test in tests/unit/infrastructure/test_staging_copy_admin.py runs the real command on Postgres with three proven copies, ends the session whose application name is `adops-warehouse-lock` with `pg_terminate_backend` after the first drop, and asserts: one copy under `Dropped Staging Copies:`, the other two under `Not dropped, because the Warehouse lock was lost:`, both still in the database, exit code 1.
- A second real-Postgres test ends that session during the last drop and asserts that all copies are listed as dropped, the lost-lock message is printed and the exit code is 1.
- A test in tests/unit/application/test_clean_staging.py loses the lock before the first drop and asserts that no drop was called.
- The Postgres check runs a query on the lock's own connection (see `still_held` in src/adops/infrastructure/warehouse_lock.py); it does not rely on the connection's `closed` flag.
- After a lost lock the code never asks for the lock again: the test records one lock entry only.

Failure examples:

- The check reads `connection.closed`, which stays False after the server kills the session, so only the tests with a fake lock pass.
- The lock is checked before each drop but not after the last one, so a loss during the last drop ends with exit code 0.
- The remaining copies are left out of the output, so the person cannot see what was not dropped.

#### Each copy is reported as what really happened (`result-matches-database`, minimum 8/10)

After an error once the DROP was sent, adops looks again and reports dropped, not dropped or unknown to match what it saw. 8 = the four cases below are tested on real Postgres; 10 = each test also compares the output with the schemas left and shows that the other copies were still tried.

Pass criteria:

- Real-Postgres test: the DROP succeeds and then an error is raised. The copy is under `Dropped Staging Copies:` and, with no other problem, the exit code is 0.
- Real-Postgres test: an error is raised before the DROP takes effect. The copy is under `Not dropped, because the Warehouse did not complete the drop:`, is still in the database, and the exit code is 1.
- Real-Postgres test: the DROP is sent, an error follows and no new connection opens. The copy is under the `Unknown:` heading and the exit code is 1.
- Real-Postgres test: another session holds the schema during the second look. The copy is under `Unknown:`, not under `In use`.
- A lock timeout raised by the DROP itself is still reported as in use, and an error before the DROP was sent is reported as not dropped without a second look.

Failure examples:

- The second look reuses the broken connection, so every dropped copy becomes unknown.
- A failure to open the first connection is reported as unknown, although it is certain that nothing was dropped.
- A SchemaInUse raised by the second look falls into the existing handler and the copy is reported as in use.

#### Output and exit codes without a new problem stay the same (`existing-output-kept`, minimum 8/10)

A run that meets no lost lock and no unknown result prints exactly what it printed before. 8 = all earlier exact-text expectations pass unedited; 10 = the retry line is also tested for each new combination of groups.

Pass criteria:

- `git diff main -- tests/unit/interface/test_clean_staging_command.py` changes no expected text or exit code in a test that existed before, including `test_delete_drops_the_proven_copies_and_says_what_it_kept`.
- `test_a_failed_drop_is_named_and_the_others_still_go` and `test_a_connection_lost_after_a_drop_still_names_what_was_dropped` pass with their assertions unchanged.
- `Run the same command again to try the ones that were not dropped.` is printed when a copy is in use, failed or not tried, and is absent when the only problem is an unknown result; a test asserts both.
- For an unknown result the output tells the person to list the copies again.

Failure examples:

- The retry line is still tied to `not result.complete`, so it also appears when every copy was dropped and only the lock was lost at the end.
- An old test was edited to accept a reworded heading.

#### Runs, drop-branch and rollback behave as before (`other-lock-users-unchanged`, minimum 8/10)

The shared lock carries the new check, but only clean-staging uses it. 8 = the other commands' code is unedited and their tests pass; 10 = the check is also tested for the one-Pipeline lock and a real DuckDB lock.

Pass criteria:

- `git diff main --stat` shows no change to src/adops/application/run_lifecycle.py, src/adops/interface/drop_branch_command.py, src/adops/interface/rollback_command.py or src/adops/infrastructure/warehouse_schemas.py.
- `grep -rn "lock_is_held" src` shows only the port method in src/adops/application/environment_warehouse.py, the RepairHandle method in src/adops/infrastructure/environment_warehouse.py, and uses in src/adops/application/clean_staging.py.
- `uv run pytest tests/unit/infrastructure/test_warehouse_lock.py tests/unit/infrastructure/test_environment_warehouse.py tests/unit/interface/test_drop_branch_command.py tests/unit/interface/test_rollback_command.py` passes with ADOPS_TEST_POSTGRES_DSN set and no test skipped for a missing database.
- A test shows that a run's `step_aside` still lets a Warehouse-wide holder in and then takes the lock back, and the Docker test `test_two_stage_runs_at_once_do_not_overlap_on_the_warehouse` passes locally.
- The connection options in `_connect` in src/adops/infrastructure/warehouse_lock.py and the 5-minute and 10-second waits are unchanged.

Failure examples:

- `for_run` passes the whole new lock value as `step_aside`, so a run fails only when it must wait for a heavy read.
- A keepalive or timeout option is added to `_connect` for the check and silently changes ordinary runs.

#### The use case asks a port and sees no driver detail (`check-behind-the-port`, minimum 7/10)

The rule about when to stop lives in the use case; the query and its errors stay in the infrastructure layer. 8 = the port, the real handle and the fake agree and no driver text leaks; 10 = the secrecy of both new error paths is tested.

Pass criteria:

- `lock_is_held` is on `RepairWarehouse`, `RepairHandle` and `FakeRepairHandle`, and `uv run pytest tests/unit/application/test_fake_environment_warehouse.py` passes.
- The decision to stop is in src/adops/application/clean_staging.py, not in the adapter or the command.
- `WarehouseStagingCopies.drop` returns an outcome in every tested error case and does not raise for a failed second look.
- A test puts a secret text in the error raised after the DROP and asserts that the text is not in the output.

Failure examples:

- The adapter checks the lock itself, so the use case cannot tell a lost lock from a failed drop.
- The second look runs inside the `except` block without its own handling, so its error escapes and hides the results of all other copies.

If a check fails: The likeliest failure is a check or second look that works only with fakes; run a query on the lock's own session, look again on a new connection, and prove both on real Postgres with `pg_terminate_backend`.

</details>

### Phase 2 — Name dependent views and possible old schemas

Technical ID: `name-dependent-views` · Staging Copy clean-up · cross-cutting · medium blast radius (how much it can affect)

**Goal** — Before deleting, the plain list shows which views each drop would also remove and which copies may be old shared schemas. After deleting, the result names the views that went with each dropped copy. Result: `adops clean-staging` output that names dependent views in the list and the delete result and marks possible old shared schemas in the list, proven by tests on real Postgres and DuckDB.

**Why** — On Postgres, dropping a Staging Copy also removes every view that reads from it, and this cannot be undone. Today adops names none of them, and a person must spot by eye a schema that an older adops version may still use. This is one small slice across layers: a name rule, one query and the lines printed under a copy, so it is not cut by layer.

**Changes**

- Add `dependent_views(schema) -> Sequence[str]` to the `StagingCopies` port, its adapter and its fake. It returns sorted `<schema>.<view>` names of normal and materialized views outside the copy that read from it, directly or through other views. Return nothing for DuckDB, where such a view is not removed but only stops working.
- Write the Postgres query in `staging_copy_admin.py` next to `_marker_names`: a recursive query over `pg_depend`, `pg_rewrite`, `pg_class` and `pg_namespace`, starting from every relation in the schema. This form was measured on Postgres 17 to name exactly the views that the drop removes, also for a user without rights on them. Do not use `information_schema.view_table_usage`, which hides views of other owners.
- Call `dependent_views` only from `list_staging_copies`, for each proven copy. Do not put it in `find_staging_copies`, which a delete runs twice. If the query fails in the plain list, let the command fail as it does today for any other failed read.
- CHOICE, how the results hold views: add `views: Mapping[str, tuple[str, ...]]`, with an empty default, to `FoundStagingCopies` and `DeletedStagingCopies`. It maps a copy to its views and has an entry only where there are some. The name tuples stay as they are.
- Change `StagingCopies.drop` to return a small frozen `DropResult(outcome, views=())`. The adapter reads the views on the drop's own connection, after the proof check and right before the DROP. The use case takes them from this result, never from an earlier list. Existing assertions on what `drop` returns change to `.outcome` with the same expected outcomes, and `FakeStagingCopies.drop` changes with them.
- CHOICE, no shared transaction for the reading and the DROP: reading the catalogue does not stop another session from creating a view, so a transaction would not close the short gap. It would also move the commit to the end of the block and make the first phase's rule for errors after the DROP wrong. Keep two statements one after the other.
- Fill `views` in the drop result only when the outcome is GONE through this drop, including a drop confirmed by the second look. A copy that is failed, in use or unknown names no removed views. If the views cannot be read, the DROP is not sent and the copy is reported as not dropped.
- Print views as extra lines with a deeper indent under their copy, only where there are any: `    would also remove the view <schema>.<view>` in the list and `    also removed the view <schema>.<view>` in the delete result. Output without views stays exactly as today. A view that reads two copies appears under both in the list, but only under the first dropped copy in the result.
- Add a pure function `may_be_old_shared_schema(schema) -> bool` to `leftover_staging.py`. It is True when a Staging Copy name does not fit `heavy_<something>_<five characters a-z or 2-7>` after the optional Branch prefix. Something must stand before the token, so the one-word Source name `heavy_users` gets the note. `heavy_shop_users` cannot be told apart and gets none.
- Define the token length once, as `STAGING_TOKEN_LENGTH` in `leftover_staging.py`, and import it in `staging_load.py` in place of its own `TOKEN_LENGTH`. Test that names made by `staging_schema()`, with a Branch prefix and with a 63-character Source too, never get the note.
- In the plain list only, print `    may be an old shared schema, which adops before 0.16.0 used for several Steps; do not use --delete while an older adops still loads into this Warehouse` under a proven copy for which the function is True. It does not change which copies are proven or dropped, and Not Proven schemas never get it.
- Test on real Postgres: a view on a view, a materialized view, a view owned by another role, one view on two copies, a view inside the copy, a name that needs quotes, a view created after the list, and a failed view query that keeps the copy. Compare the named views with those really gone. On DuckDB show that no view is named.
- Update the `printed` test helper so that it does not read the deeper-indented lines as schema names.

**Files / areas**

- src/adops/domain/leftover_staging.py
- src/adops/application/clean_staging.py
- src/adops/infrastructure/staging_copy_admin.py
- src/adops/infrastructure/staging_load.py
- src/adops/interface/clean_staging_command.py
- tests/unit/application/fakes.py
- tests/unit/application/test_clean_staging.py
- tests/unit/domain/test_leftover_staging.py
- tests/unit/infrastructure/test_staging_copy_admin.py
- tests/unit/interface/test_clean_staging_command.py

**How to verify**

- The plain list names exactly the views a drop removes: A real-Postgres test reads the names from the plain list, runs the delete, and asserts that the named views are exactly the views that disappeared.
- The delete result names only views that went with a dropped copy: A real-Postgres test creates a view after the first listing and before the drop, and the delete result names it.
- A copy whose views cannot be read is not deleted: A real-Postgres test makes the view query fail for one of several copies and asserts that this copy is still in the database, is under `Not dropped, because the Warehouse did not complete the drop:`, and the exit code is 1.
- The old-schema note is only a hint in the plain list: Tests of `may_be_old_shared_schema` give True for `heavy_shop`, `heavy_users` and `br_feature_x__heavy_shop`, and False for `heavy_shop_abcde` and `heavy_shop_users`.
- Output without views, DuckDB and the command's options stay as they were: The expected texts in `listing()` and `test_delete_drops_the_proven_copies_and_says_what_it_kept` in tests/unit/interface/test_clean_staging_command.py are unchanged against main.

**Done when** — `adops clean-staging` output that names dependent views in the list and the delete result and marks possible old shared schemas in the list, proven by tests on real Postgres and DuckDB. Every check under *How to verify* passes its bar.

**Depends on** — Stop on a lost lock, report drops truthfully

**Guards** (checks the repo already enforces)

- g2: the name rule uses only `re`, which the domain file already imports; `staging_load.py` imports the constant from the domain, never the other way round.
- g3: the view query stays in the adapter behind the existing port; the application layer sees only names.
- g4: tests cover both database types and every new branch; coverage stays at 100% without exclusions.
- g6: run `uv run ruff check` on the changed files; lines stay within 100 characters.
- g8: no e2e or connector test is edited; the CI jobs run on the pull request in the last phase.

<details><summary>Reference: full acceptance criteria</summary>


#### The plain list names exactly the views a drop removes (`list-names-what-postgres-removes`, minimum 8/10)

For each proven copy the plain list names every normal and materialized view outside it that the drop would also remove, direct or indirect. 8 = the named views equal the views really gone on real Postgres; 10 = all the special cases below are also covered.

Pass criteria:

- A real-Postgres test reads the names from the plain list, runs the delete, and asserts that the named views are exactly the views that disappeared.
- That test, or others beside it, covers a view on a view, a materialized view, a view owned by another database role, and a schema or view name that needs quotes.
- A view inside the copy itself is not named.
- A view that reads from two copies is listed under both, with its schema, on a line starting `    would also remove the view `.
- The plain list changes nothing: a test compares schemas and views before and after it.

Failure examples:

- The query reads `information_schema.view_table_usage`, so a view owned by another role is missing without any warning.
- Only relation kind `v` is followed, so a materialized view and every view built on it are missing.
- The query finds direct views only.

#### The delete result names only views that went with a dropped copy (`delete-names-what-went`, minimum 8/10)

The views in the delete result are read at the drop and shown only for a copy that this drop removed. 8 = proven on real Postgres for a changed view and for a view on two copies; 10 = every other drop outcome is also shown to name no views.

Pass criteria:

- A real-Postgres test creates a view after the first listing and before the drop, and the delete result names it.
- A view that reads from two copies is named once in the delete result, under the copy dropped first.
- A drop that raised an error but is confirmed as gone by the second look names its views on lines starting `    also removed the view `.
- Tests show that a copy reported as failed, in use or unknown has no `also removed the view` line.
- Copies that have dependent views are still dropped, with exit code 0 when nothing else went wrong.

Failure examples:

- The result reuses the views from the listing under the lock, so a view that is already gone is claimed twice.
- The views are dropped from the result when the second look confirms the drop, so the person never learns they went.

#### A copy whose views cannot be read is not deleted (`unreadable-views-keep-copy`, minimum 8/10)

If adops cannot tell what would go with a copy, it does not send the DROP for it. 8 = proven on real Postgres with the copy still there and exit code 1; 10 = the other copies are also shown to be dropped, and the lock limit and secrecy of the new query are tested.

Pass criteria:

- A real-Postgres test makes the view query fail for one of several copies and asserts that this copy is still in the database, is under `Not dropped, because the Warehouse did not complete the drop:`, and the exit code is 1.
- The same test asserts that the other proven copies were dropped.
- The views are read after the proof check, on the drop's own connection, and that connection still has the 10-second lock limit when the DROP is sent.
- An error text holding a secret, raised by the view query, does not appear in the output.
- The view query is in src/adops/infrastructure/staging_copy_admin.py; the use case receives only names through the port.

Failure examples:

- A failed view query is caught and treated as `no views`, and the copy is dropped.
- The view query is caught inside the connection block, dlt resets the connection, and the DROP then waits without a limit.

#### The old-schema note is only a hint in the plain list (`old-schema-note-is-a-hint`, minimum 8/10)

A proven copy whose name lacks the five-character token is marked `may be an old shared schema` in the plain list and nowhere else. 8 = the rule is a tested pure domain function and the output is correct; 10 = names from the real naming function are also tested at their limits.

Pass criteria:

- Tests of `may_be_old_shared_schema` give True for `heavy_shop`, `heavy_users` and `br_feature_x__heavy_shop`, and False for `heavy_shop_abcde` and `heavy_shop_users`.
- Names made by `staging_schema()`, with a Branch prefix and with a 63-character Source too, never get the note.
- The function is in src/adops/domain/leftover_staging.py, and the token length is defined once: `grep -rn "TOKEN_LENGTH = " src` prints one line.
- The printed note says `may be`, appears only under proven copies in the plain list, and is absent from the delete result and from Not Proven schemas such as `heavy_users_daily`; tests assert this.
- A proven copy with the note is still dropped by `--delete`.

Failure examples:

- The pattern allows an empty Source part, so `heavy_users` counts as having a token and gets no note.
- The pattern allows all digits, although the token holds only a to z and 2 to 7.
- The note is printed for a Not Proven schema of the user's own.

#### Output without views, DuckDB and the command's options stay as they were (`nothing-else-changes`, minimum 8/10)

People without dependent views or old schemas see the same text as before, and nothing new must be answered or typed. 8 = earlier exact-text tests pass unedited and DuckDB is tested with a real view; 10 = the DuckDB test also shows that the view remains and no longer works.

Pass criteria:

- The expected texts in `listing()` and `test_delete_drops_the_proven_copies_and_says_what_it_kept` in tests/unit/interface/test_clean_staging_command.py are unchanged against main.
- A real DuckDB test with a view that reads from a proven copy shows no view line in the list or the delete result, and the copy is dropped.
- `uv run adops clean-staging --help` lists the same options as before: `--env`, `--delete`, `--project`; no question is asked.
- `uv run pytest tests/unit/interface/test_drop_branch_command.py tests/unit/interface/test_rollback_command.py` passes and `git diff main -- src/adops/infrastructure/warehouse_schemas.py` is empty.
- The test helper that reads printed schema names skips the deeper-indented lines, and its existing callers keep their assertions.

Failure examples:

- The Postgres catalogue query is also sent to DuckDB, which has a partial `pg_catalog`, and the list fails or names a view that is not removed.
- An empty line or a `no views` line is printed under every copy and breaks the earlier text.

If a check fails: The likeliest failure is a view list that differs from what CASCADE removes; compare the named views with those really gone on Postgres, including materialized, indirect and other-owner views, and never treat a failed query as no views.

</details>

### Phase 3 — Document the new output, open the pull request

Technical ID: `document-clean-staging-results` · Staging Copy clean-up · cross-cutting · small blast radius (how much it can affect)

**Goal** — The docs describe the new `clean-staging` behaviour, say that 0.19.0 does not have it, and show a backfill command that works in a Server folder. The whole change is in one open pull request with green CI. Result: One open pull request, not merged, that holds the code and the matching docs, with every CI job green.

**Why** — The docs still say that views are not named and that a lost lock goes unnoticed. One backfill example also reads an old settings file when it is run on a Server. Playbooks, design records (ADRs) and the glossary go live on merge, before any release has the new behaviour, so they must say which version has it.

**Changes**

- In README's `Clean up leftover Staging Copies`, describe the view lines, the old-schema note, the lost lock, the unknown result and exit code 1. Mark each as `from the release after 0.19.0; 0.19.0 does not do this`. Keep what is true for 0.19.0, and keep all heading anchors, because other pages link to them.
- State the limits plainly: after an error, `not dropped` is what adops saw at that moment, and Postgres may still finish the drop later, so list again before trusting it; a view created between the reading and the drop can go unnamed; the named views are not everything a drop can remove; a missing old-schema note is no proof that a schema is new (`heavy_shop_users`); and on DuckDB a view that reads a dropped copy stays but stops working.
- Say that adops checks the lock before each drop and once after the last, so a loss during a drop is reported but not prevented. Say that after an unknown result the person lists again and compares with the views in the earlier list, because adops does not name views it cannot confirm as removed.
- In README's upgrade notes for 0.19.0, leave the text as it is, because it is true for that version. Add only a pointer to the section above.
- In the clean-up section of `upgrade-a-server.md`, add the same behaviour in short form, and say that the Server must be rebuilt for the release after 0.19.0 to get it.
- In ADR-0018, rewrite `Its limits` for the release after 0.19.0 and keep what 0.19.0 does. Add one more limit: the lock check has no time limit of its own, so on a silently dead network `--delete` can hang there, because the connection settings are shared with ordinary runs and stay as they are. Record the choices: a query on the lock's session before each drop and after the last; a second look only after the DROP was sent; views read right before the DROP and not in one transaction with it.
- In GLOSSARY, add entries for a dependent view and an old shared schema near `Staging Copy`, and one sentence about a lost lock under `Warehouse lock`, each with the version note.
- In `promotion.md`, replace the backfill example with the Server form the same page already uses: `cd <your-server-folder>`, then `sudo -u <runner-user> docker compose --profile server run --rm --no-deps dagster_daemon adops backfill shop_sync orders --from 2026-02-01 --env stage --project /project/current`. Add one line that in your own checkout the plain `adops backfill ... --env dev` is right.
- Run the full unit tests with coverage, ruff, the Identifier Guard and the site build. Check that `src/adops/__init__.py` still says 0.19.0.
- Put the work on a branch and commit only the files of this change; the working tree also holds unrelated changes such as `.DS_Store` files. Ask the user before pushing the branch, and ask again before opening the pull request. Then wait until all its CI jobs are green. Do not merge without a separate yes, and make no tag, version bump or release.

**Files / areas**

- README.md
- docs/playbooks/upgrade-a-server.md
- docs/playbooks/promotion.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- GLOSSARY.md

**How to verify**

- The docs describe what the command now prints: README's `Clean up leftover Staging Copies` covers: views named in the list and in the delete result, materialized and indirect views included; the old-schema note; the lost lock; the unknown result; and exit code 1 for a lost lock or an unknown result.
- Readers on 0.19.0 are not misled: `grep -c "from the release after 0.19.0" README.md docs/playbooks/upgrade-a-server.md docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md GLOSSARY.md` gives at least 1 for each file.
- The docs say what the output cannot promise: README says that the lock is checked before each drop and once after the last, so a loss during a drop is reported but not prevented.
- The backfill example works in a Server folder: The `Backfill one table` section of docs/playbooks/promotion.md shows `cd <your-server-folder>` and then `sudo -u <runner-user> docker compose --profile server run --rm --no-deps dagster_daemon adops backfill shop_sync orders --from 2026-02-01 --env stage --project /project/current`.
- One clean, green pull request and no release: `gh pr view --json state,baseRefName` shows an open pull request to main, and `gh pr checks` shows every ci job as passed, with none skipped or pending.

**Done when** — One open pull request, not merged, that holds the code and the matching docs, with every CI job green. Every check under *How to verify* passes its bar.

**Depends on** — Stop on a lost lock, report drops truthfully, Name dependent views and possible old schemas

**Guards** (checks the repo already enforces)

- g1: examples use placeholders such as `<your-server-folder>`, so the staged docs hold no address, account id or secret; the hook stays on.
- g4: no code changes in this phase; the full unit run with 100% coverage is repeated before the push and in CI.
- g5: heading anchors stay, and the new commands use only options that exist; `backfill` has `--from`, `--env` and `--project`.
- g7: run `uv run python scripts/identifier_guard.py` before the push.
- g8: the Docker e2e and connector jobs run on the pull request and must be green.
- g9: run `uv run python scripts/build_site.py` before the push; each new behaviour carries its version note, because these pages go live on merge.
- g10: no tag is pushed and the version file is not edited, so nothing is published.

**Rollback** — Before the merge, close the pull request and delete its branch. After a merge, revert the merge commit; the site then publishes the earlier docs again. No stored data changes its format.

<details><summary>Reference: full acceptance criteria</summary>


#### The docs describe what the command now prints (`docs-match-command`, minimum 8/10)

A reader of README.md, docs/playbooks/upgrade-a-server.md, ADR-0018 or GLOSSARY.md learns the same behaviour that the code has. 8 = all new behaviour is described without contradiction; 10 = quoted output also matches the code word for word.

Pass criteria:

- README's `Clean up leftover Staging Copies` covers: views named in the list and in the delete result, materialized and indirect views included; the old-schema note; the lost lock; the unknown result; and exit code 1 for a lost lock or an unknown result.
- The docs say that a copy whose views cannot be read is not deleted, and that an error after a successful drop counts as dropped.
- `grep -rn "does not name that view" README.md docs GLOSSARY.md --include=*.md --exclude-dir=roadmaps` finds only text that is clearly about 0.19.0.
- ADR-0018 no longer says without a version that adops does not notice a killed lock session or that a dropped copy is reported as not dropped.
- Every clean-staging output text that this change adds to or edits in these files matches the text in src/adops/interface/clean_staging_command.py, with placeholders and source line breaks allowed.

Failure examples:

- README is updated, but the same sentence in the clean-up section of upgrade-a-server.md still says that the output does not name the view.
- The docs say exit code 1 means a copy could not be dropped, although a lock lost during the last drop also gives 1.

#### Readers on 0.19.0 are not misled (`release-note-on-each-behaviour`, minimum 8/10)

These pages go live on merge, before a release, so each new behaviour says which version has it. 8 = every file with new behaviour carries the note; 10 = no new statement can be read as true for 0.19.0.

Pass criteria:

- `grep -c "from the release after 0.19.0" README.md docs/playbooks/upgrade-a-server.md docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md GLOSSARY.md` gives at least 1 for each file.
- README or the playbook says plainly that 0.19.0 does not do this.
- `git diff main -- README.md docs/playbooks docs/adr GLOSSARY.md` adds no number for a version later than 0.19.0.
- The README upgrade notes for 0.19.0 keep their statements and gain only a pointer to the clean-up section.
- upgrade-a-server.md says that the Server must be rebuilt for the release after 0.19.0 to get the new behaviour.

Failure examples:

- The note is at the top of the README section, but the new GLOSSARY entry states the behaviour as if every version had it.
- The 0.19.0 upgrade notes are rewritten with the new behaviour and become untrue for that release.

#### The docs say what the output cannot promise (`limits-stated`, minimum 7/10)

A person deciding on a delete that cannot be undone can read where the output may be incomplete. 8 = all limits below are stated in README or ADR-0018; 10 = each one also says what to do or what to expect.

Pass criteria:

- README says that the lock is checked before each drop and once after the last, so a loss during a drop is reported but not prevented.
- README says that `not dropped` after an error is what adops saw at that moment, and that the person should list again.
- README says that the named views are not everything a drop can remove, and that a view created just before the drop can go unnamed.
- README says that a missing old-schema note is no proof that a schema is new, with `heavy_shop_users` as the example.
- README says that on DuckDB no view is named, and that a view reading a dropped copy stays but stops working.
- ADR-0018 says that the lock check has no time limit of its own and can hang on a silently dead network.

Failure examples:

- The text says adops guarantees that no run loses its copy, although the lock can be lost during a drop.
- DuckDB is left out, so its users take the missing view lines to mean that no view is affected.

#### The backfill example works in a Server folder (`server-backfill-example`, minimum 8/10)

Someone who copies the stage example on a Server reads the current release's settings. 8 = the complete Server command is shown; 10 = the form for a person's own checkout is also clear.

Pass criteria:

- The `Backfill one table` section of docs/playbooks/promotion.md shows `cd <your-server-folder>` and then `sudo -u <runner-user> docker compose --profile server run --rm --no-deps dagster_daemon adops backfill shop_sync orders --from 2026-02-01 --env stage --project /project/current`.
- The bare command `adops backfill shop_sync orders --from 2026-02-01 --env stage` is no longer shown as a command to run on its own.
- One line says that in your own checkout the plain `adops backfill` form with `--env dev` is right.
- The new command differs from the `drop-branch` Server command on the same page only from the word after `adops`.

Failure examples:

- Only `--project /project/current` is added to the bare command, a path that exists only inside the container.
- `--no-deps` or `sudo -u <runner-user>` is left out, so the copied command starts other services or runs as the wrong user.

#### One clean, green pull request and no release (`one-green-unreleased-pr`, minimum 8/10)

All the work is in one open pull request that holds only this change and publishes nothing. 8 = open, green and free of unrelated files; 10 = its description also tells a reviewer what changes for users, what stays the same and that no release is included.

Pass criteria:

- `gh pr view --json state,baseRefName` shows an open pull request to main, and `gh pr checks` shows every ci job as passed, with none skipped or pending.
- `gh pr diff --name-only` lists the code, tests and docs of this change and no `.DS_Store` or `docs/roadmaps/.tmp` file.
- `git diff main -- src/adops/__init__.py` is empty, so the version is still 0.19.0, and `git tag --points-at HEAD` prints nothing.
- `uv run python scripts/build_site.py` succeeds on the pull request's last commit; it is run by hand because the pages workflow does not run on pull requests.
- The user's yes for the push and for the pull request came before each was done; one yes counts for both if the question named both.

Failure examples:

- `git add -A` was used, so the changed `tests/.DS_Store` and scratch files are in the pull request.
- CI was green, then a docs fix was pushed and the new run was never checked.
- The site build was assumed to be part of CI, and a broken link would show only after the merge.

If a check fails: The likeliest failure is one place that still states the old behaviour or lacks its version note; search all four docs for `does not name that view`, `does not notice` and `from the release after 0.19.0`, then wait for CI on the last commit.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| 1 lost lock: smallest change | present: only two places in src use the value warehouse_lock yields: for_run (src/adops/infrastructure/environment_warehouse.py:273-296, passes it to RunHandle) and nothing else; for_repair (:332) and _try_lock (:415-419) discard it. StepAside itself is a bare callable (warehouse_lock.py:35); _warehouse_wide_lock yields `nullcontext` (:208), _file_lock too (:280). FakeLocks.build yields None (tests/unit/application/fakes.py:948-956). | src/adops/infrastructure/warehouse_lock.py | Suggested: yield a small frozen value with `step_aside` and `still_held`; for_run takes .step_aside, for_repair passes .still_held to RepairHandle. This changes src sites warehouse_lock.py:49,75-76,150,187,201,208,269,280 and environment_warehouse.py:279,296,332-335. Tests that use the yielded value: test_warehouse_lock.py:707,753,765 and test_environment_warehouse.py:899-909. Do not add the check to heavy_read_slot's own StepAside (heavy_read_slot.py:40). |
| 1 lost lock: port and fakes | RepairWarehouse has four properties (src/adops/application/environment_warehouse.py:142-155). A parity test requires identical public names on FakeRepairHandle, RepairHandle and RepairWarehouse (tests/unit/application/test_fake_environment_warehouse.py:36-46). RunHandle already shows the pattern: private `_step_aside` field plus public method (src/adops/infrastructure/environment_warehouse.py:184, 201-202). | tests/unit/application/test_fake_environment_warehouse.py | Add e.g. `lock_is_held() -> bool` to all three in one change, with a private field on RepairHandle, and a FakeLocks switch such as 'lost after the event X' so use-case tests can lose the lock between drops. delete_staging_copies must bind the handle (`with opening.for_repair(wait) as repair`, clean_staging.py:100) and pass the check into _drop_proven (:104-115). The signature of for_repair stays the same. |
| 1 lost lock: other for_repair callers | Other callers: interface/drop_branch_command.py:63 (handle unused), interface/rollback_command.py:92 (uses fingerprints, deploy_state), application/run_lifecycle.py:463 (deploy_state). test_rollback_command.py:318-322 wraps the real handle with dataclasses.replace, which keeps working with an added field. | src/adops/infrastructure/environment_warehouse.py | An additive method needs no edit in these three callers, so drop-branch, rollback and run_lifecycle keep their behaviour. Only clean-staging calls the check. |
| 1 lost lock: no pattern to reuse | missing: no code asks whether a lock is still held. Heartbeat is an HTTP ping to an outside monitor (src/adops/infrastructure/heartbeat.py:21). A run notices a dead lock session only by accident, when step_aside runs a query and _query_flag raises WarehouseUnreachable (warehouse_lock.py:162-165, 254-261). run_liveness.probe_dead tests another process's lock, not one's own. psycopg does not notice a killed idle session until it is used. | src/adops/infrastructure/warehouse_lock.py | The check must run a query on the lock connection (SELECT 1 is enough: a session lock lives exactly as long as its session) and turn psycopg.Error into False without driver text. _connect (:235-246) has no keepalives, unlike run_liveness.py:22-27, so with a silently dead network this query could hang; adding KEEPALIVES would also affect run locks, so decide that explicitly. Inferred, not run. |
| 1 lost lock: DuckDB and exit | flock belongs to the file handle this process keeps open (warehouse_lock.py:270-282), so no outside session can end it. Losing the Postgres connection inside the block already exits cleanly, for both lock kinds (tests/unit/infrastructure/test_warehouse_lock.py:415-424). Kill examples: pg_terminate_backend by application_name, test_warehouse_lock.py:402-412 and test_run_liveness.py:45. | tests/unit/infrastructure/test_warehouse_lock.py | DuckDB needs only a constant True, but a test must run it for 100% coverage. For the real test, wrap staging_copy_admin.drop_schema (as test_staging_copy_admin.py:795-811 does) and terminate the backend with APPLICATION_NAME 'adops-warehouse-lock' after the first drop. Check before each drop; also decide whether to check once after the last one, when every copy is already handled. |
| 2 drop outcome: when the DROP commits | dlt puts the connection in autocommit on open and after each reset (.venv dlt/destinations/impl/postgres/sql_client.py:54, 122-125). drop_schema is one execute_sql with no begin_transaction (src/adops/infrastructure/warehouse_schemas.py:181-183), so the server commits before execute_sql returns. On a psycopg2 error dlt resets, or reconnects, and re-raises (same dlt file :107-113). | src/adops/infrastructure/warehouse_schemas.py | An error can follow a committed DROP when the reply is lost, when closing the client fails, or when the scratch folder clean-up fails (warehouse_schemas.py:39-47). A backend killed mid-statement rolls back. If the views read and the DROP are put in one begin_transaction, the commit moves to the end of the block and this reasoning changes. |
| 2 drop outcome: what WarehouseUnreachable covers | _in_warehouse turns every error except WarehouseBusy and LockNotAvailable into WarehouseUnreachable (src/adops/infrastructure/staging_copy_admin.py:86-100). So FAILED covers: connect failed, set_config failed, marker read failed, no permission, connection lost in the DROP, clean-up failed after it, and the `_exists` look itself (:76). WarehouseBusy is a subclass of WarehouseUnreachable (application/ports.py:135), so a held DuckDB file is FAILED too. | src/adops/infrastructure/staging_copy_admin.py | Look again only if the DROP was actually sent (set a flag just before drop_schema); before that, 'not dropped' is certain. Otherwise 'cannot look' would turn plain connect failures into 'unknown'. Add DropOutcome.UNKNOWN, a DeletedStagingCopies field, `complete` (clean_staging.py:65-67) and a CLI group. |
| 2 drop outcome: tests that pin today | test_staging_copy_admin.py:439-455 (no permission: FAILED), :458-467 (held DuckDB: FAILED), :773-792 (error before the DROP: 'Not dropped'), :795-818 (connections fail after heavy_a is dropped: heavy_b and heavy_c under 'Not dropped'). test_clean_staging.py:150-163 pins FAILED and IN_USE in the use case. No test has an error after a committed DROP of the same schema. | tests/unit/infrastructure/test_staging_copy_admin.py | With the 'DROP was sent' flag all four stay true. With a plain look-again, :458 and :795 would become 'unknown' and need new expectations. New tests: the real drop succeeds and then raises (reported dropped); the same plus no new connection (unknown, exit 1). |
| 2 drop outcome: in-flight drop | _exists reads information_schema.schemata (warehouse_schemas.py:173-178), which shows a schema as present while another backend's DROP is not committed yet. marker_names instead selects from the copy's _dlt_version table, returns None when the schema is gone and raises SchemaInUse after the lock limit (staging_copy_admin.py:67-69, 130-142). | src/adops/infrastructure/staging_copy_admin.py | Consider marker_names for the second look: inferred, not run, it should wait up to 10 s for an unfinished drop instead of printing an outdated 'not dropped'. SchemaInUse there must be reported as unknown, not as 'in use and not dropped'. Each look opens a new connection, which keeps the 10-second limit set (:86-91, 116-119). |
| 3 views: needs: a dependency reader | missing: no code reads view dependencies; src has no pg_depend or pg_rewrite. Precedents for Postgres catalog queries: staging_load.py:42-47 (pg_attribute, pg_class, pg_namespace) and source_statistics.py:35. The other look-ups use information_schema. | src/adops/infrastructure/staging_copy_admin.py | Put a Postgres-only recursive query (pg_depend + pg_rewrite + pg_class relkind v/m) beside _marker_names in staging_copy_admin.py, guarded by isinstance(client, Psycopg2SqlClient) as at :117, and return () for DuckDB. Avoid information_schema.view_table_usage: it hides views of other owners. Leave drop_schema alone, drop-branch shares it (warehouse_schemas.py:119-120). Return schema and name from the catalog and leave out views inside the copy itself. |
| 3 views: types that change | StagingCopies.drop returns a bare DropOutcome (application/clean_staging.py:42), and results are tuples of names (:51-67). About 30 test lines mention DropOutcome, FoundStagingCopies or DeletedStagingCopies, and test_staging_copy_admin.py has 11 lines with `.drop(`. | src/adops/application/clean_staging.py | Cheapest: keep the name tuples and add a `views` mapping (copy to view names) with an empty default to both results, so existing equality tests hold. drop() must return outcome plus views, because they must be read on the drop's own connection just before the DROP; its `is DropOutcome.X` tests then change. Add a port method for the list and call it only from list_staging_copies, since find_staging_copies also runs twice in a delete (:96, :106). Report views only when the copy is really gone. |
| 3 views: messages and exact-text tests | _group prints one indented name per line (interface/clean_staging_command.py:167-172). Exact text is pinned at tests/unit/interface/test_clean_staging_command.py:93-107, 154-157, 186-190, 297-309. The `printed` helper treats every line under a heading as a schema name (test_staging_copy_admin.py:583-589). | src/adops/interface/clean_staging_command.py | If views are extra, deeper-indented lines only where they exist, the current exact texts stay the same. `printed` must skip or separate those lines. The --delete help (:73) already mentions views and stays true. The list can name a view under two copies; the delete result names it once, because the second drop's own reading no longer finds it. |
| 3 views: how tests make views today | missing: no test makes a view that depends on a Staging Copy, and none makes a materialized view. CREATE VIEW appears only in test_warehouse_schemas.py:147-148, test_raw_tables.py:84, test_staging_load.py:284 and test_source_statistics.py:434. | tests/unit/infrastructure/test_staging_copy_admin.py | Use Warehouse.execute and .create (:58-84) on real Postgres. Cases: view on view, materialized view, view owned by another role (role set-up at :441-452), one view on two copies, view inside the copy, quoted name, failing read keeps the copy. On DuckDB, show that the view is not named. |
| 4 old layout: where the token is defined | present: TOKEN_LENGTH = 5 and the token (lower-case base32, so a-z and 2-7) are in infrastructure (src/adops/infrastructure/staging_load.py:31, 136-146). The domain knows only the name regex and the marker (src/adops/domain/leftover_staging.py:5-7). | src/adops/domain/leftover_staging.py | guard g2 and g3: a plain regex function in the domain is allowed (`re` is already imported there), but domain must not import staging_load. Put the constant and shape in the domain and let staging_load import it, or add a test that staging_schema() output always matches. test_leftover_staging.py:6, 17-22 already imports staging_schema for this. |
| 4 old layout: Branch and cut names | staging_schema cuts `<prefix>heavy_<source>` to 57 characters and then adds `_<token>` (staging_load.py:143-146). test_staging_load.py:205-211 and 498-507 prove the 63-byte length and that Postgres keeps the name whole. The Branch prefix is matched in front of heavy_ (leftover_staging.py:5). | src/adops/infrastructure/staging_load.py | Branch and long ASCII names keep the token, so they are not misjudged. Exception (inferred): the cut counts characters, not bytes, so a long non-ASCII Source name can lose its token in Postgres and get the note; 'may be' still covers it. Test br_x__heavy_shop, br_x__heavy_shop_abcde and a 63-character Source. |
| conflict: 4 old layout: one-word Sources | A rule that only looks for `_` plus five token characters at the end accepts `heavy_users` or `heavy_sales`, because the `_` of `heavy_` itself matches. That is the old schema of a Source with a five-letter name. | src/adops/domain/leftover_staging.py | Require something before the token: after the optional Branch prefix, `heavy_.+_[a-z2-7]{5}`, with DOTALL as today. `heavy_users` then gets the note. `heavy_shop_users` still gets none, as the analysis says; the docs must say that a missing note proves nothing. |
| 5 docs: passages that change | README.md:541-547 (old shared schema found by eye; view not named), :553 (exit code). upgrade-a-server.md:200-204 (same two). ADR-0018:191: all four of its limits (view not named, lock loss not noticed, error after a drop shown as not dropped; the CASCADE part stays true). README.md:584-589 are the 0.19.0 upgrade notes: true for 0.19.0, so add a pointer only. | README.md | guard g5, g7, g9: edit these and keep the heading anchors, which are linked from README.md:593, 677, 724, 741 and upgrade-a-server.md:78, 95, 110, 213. README.md:526-535 (the groups) and upgrade-a-server.md:187-213 can hold the new output. Playbooks, ADR and GLOSSARY go live on merge. |
| 5 docs: passages that stay true | GLOSSARY.md:197, 417 and 421 contain nothing that becomes false. promotion.md:380-391 (lock waits) stays true. site/index.html:130 and site/llms-summary.md:67 only say that clean-staging lists and drops copies when a person runs it. | GLOSSARY.md | GLOSSARY needs additions only: old shared schema and dependent view near 417-421, and one sentence on a lost lock at 197. No site/ edit is needed. In promotion.md only the backfill example must change. |
| 5 docs: style for unreleased behaviour | Before the release, commit f499b29 wrote 'comes with the release after 0.18.0; 0.18.0 and earlier do not have it' (README section note in italics) and '(from the release after 0.18.0)' inline in GLOSSARY, ADR and playbooks. Release commit c532af8 then replaced these with 0.19.0. | README.md | Follow it: 'from the release after 0.19.0; 0.19.0 does not do this'. This fits the analysis's wording and is easy to search for at the next release. For the Server playbook, say that the Server needs a rebuild for that release. |
| 6 backfill example | promotion.md:441 is a bare `adops backfill shop_sync orders --from 2026-02-01 --env stage`. Neighbours use `docker compose --profile server run --rm --no-deps dagster_daemon adops ... --project /project/current` (:41 without sudo, :524 with `cd <your-server-folder>` and `sudo -u <runner-user>`). backfill's --project defaults to '.' (src/adops/interface/backfill_command.py:38), and the container's WORKDIR is /project (templates/server/Dockerfile:8), whose root adops.yaml is no longer read (promotion.md:323-325). | docs/playbooks/promotion.md | Use the :522-525 form with `adops backfill shop_sync orders --from 2026-02-01 --env stage --project /project/current`. The ADOPS_PROJECT variable is not read by the command, so the option is needed. Success criterion 5 can be tested by parsing the example for that option. |
| 6 backfill: laptop readers and docs test | The section also serves people on a laptop: :454 advises `--env dev`, and README.md:321-322 shows the plain form. The docs test finds `adops` anywhere in a command and checks the command and option names after it (tests/unit/test_docs_links_and_commands.py:118-148); a `docker compose run --rm adops run` case is already tested (:231). | tests/unit/test_docs_links_and_commands.py | Say that the block runs in the Server folder, and add one line that in your own checkout the plain `adops backfill ... --env dev` is right. By reading the test code, the docker compose form passes (not run): backfill has --from, --env and --project. No change to the docs test is needed. |
| 7 size and phases | Rough estimate, changed lines src / tests: views 70-90 / 120-160; lost lock 45-60 / 80-110; drop outcome 25-35 / 60-80; old-layout note 15-20 / 30-40. Total about 155-205 / 290-390, plus about 50-70 docs lines. All four touch application/clean_staging.py (135 lines), interface/clean_staging_command.py (172) and their tests. For scale, clean-staging itself was merged with about 515 src lines (PR #21). | src/adops/application/clean_staging.py | One phase could hold all four, but it would be large and hard to review. Better: phase 1 lost lock plus drop outcome (result type, exit code), phase 2 views plus old-layout note (list output), phase 3 docs and the backfill example. Run them one after another, because they edit the same files. guard g4: each phase needs 100% branch coverage with a real Postgres. |
| measured: Postgres views | Measured on Postgres 17 on 2027-01-01: a recursive query over pg_depend (classid pg_rewrite, refclassid pg_class), pg_rewrite and pg_class (relkind v, m), starting from every relation in the schema, named exactly the views that DROP SCHEMA ... CASCADE then removed: views on views, materialized views, a view with only count(*), and one that reads two copies. A role without any rights saw the same rows, while information_schema.view_table_usage showed it none. Query and DROP ran in one transaction. | — | The query is proven; use it. It needs no extra rights. |
| measured: DuckDB views | Measured on DuckDB 1.5.6: DROP SCHEMA ... CASCADE leaves a view in another schema in place, and selecting from it then fails. | — | On DuckDB no view is removed, so none may be named as removed. |
| measured: killed lock session | Measured with psycopg on Postgres 17: after pg_terminate_backend the connection's closed flag is still False, and SELECT 1 on it raises AdminShutdown at once. | — | The lock check must run a query; the closed flag is not enough. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Blocks staged docs holding a public IP, EC2/AWS hostname, 12-digit account id or a value from a git-ignored .env file. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) | 3 |
| g2 | Domain imports only stdlib, pydantic, yaml and itself; not os, sys, io, pathlib, random, time, subprocess, socket or sqlite3; never reads the clock. | pull request and push to main | tests/unit/domain/test_domain_purity.py | 2 |
| g3 | Application imports only stdlib, adops.domain and adops.application; not os, sys, io, pathlib, subprocess, socket or sqlite3. | pull request and push to main | tests/unit/application/test_application_purity.py | 1, 2 |
| g4 | Unit tests pass with 100% line and branch coverage of adops; CI supplies Postgres 17 through ADOPS_TEST_POSTGRES_DSN. | pull request and push to main | .github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage] | 1, 2, 3 |
| g5 | README and playbook links into this repo must resolve; adops commands and options in inline code and sh/bash blocks must exist in the CLI. Site files get the link check only. | pull request and push to main (unit job) | tests/unit/test_docs_links_and_commands.py | 3 |
| g6 | ruff rules E, F, W, I, B, UP; line length 100; py312. | pull request and push to main | pyproject.toml [tool.ruff] | 1, 2 |
| g7 | Identifier Guard over every tracked doc in scope. | pull request and push to main | .github/workflows/ci.yml, pages.yml | 3 |
| g8 | Two Docker e2e jobs (30 min each) and the connector jobs pass. | pull request and push to main | .github/workflows/ci.yml (e2e, connector-*) | 1, 2, 3 |
| g9 | Site build and link check pass; playbooks, ADRs and GLOSSARY then go live at once. | push to main | .github/workflows/pages.yml | 3 |
| g10 | Refuses to publish unless ci and pages are green on the tagged commit and the tag matches the package version. | push of a v* tag | .github/workflows/release.yml | 3 |

## Out of Scope

- Version bump, tag, PyPI release or a dated upgrade section for a new version: the user chose one pull request and no release.
- Merging the pull request: it is merged only after asking the user.
- A yes/no question, a force or opt-out option, or keeping copies that have dependent views: earlier decisions exclude these, and such copies are still dropped.
- Automatic clean-up by a run, deploy or Schedule: leftovers are removed only by command.
- Any change to the proof rule or the lock waits: they are binding, and the old-layout note is only information.
- Naming views or checking the lock in `adops drop-branch`, server-rollback or ordinary runs: the task is about clean-staging only.
- Naming dependent objects other than views, or tables people put inside a copy: not asked for; the docs keep the general warning.
- Restoring dropped views or printing their SQL: the task is to name them, not to rebuild them.
- Cleaning `raw_<source>_staging` or local `.adops/dlt` folders: clean-staging does not cover them today.
- Making `adops backfill` find the current release by itself in a Server folder: only the example is wrong.
- Widening the docs command test for quoted remote commands or `psql -U adops`: the docker compose form is already used in the playbooks it checks, so do this only if the new text needs it.
- Testing quoted adops messages in the docs: the user limited the docs tests to links and commands.
- Keepalive settings on the lock connection, so that a silently dead network is noticed sooner: fails gate 1 (asked for). The task is about a killed session, and the setting would also change the locks of ordinary runs. Until then the lock check can hang on such a network.
- Reading the views and dropping the copy in one transaction: fails gate 2 (needed now). It does not stop another session from creating a view in between, and it moves the commit.
- Taking the lost lock again and going on with the delete: fails gate 1. The agreed behaviour is to stop, report and exit 1; the person runs the command again.
- Naming views or checking the lock in `adops drop-branch`, server-rollback or ordinary runs: fails gate 1. The task covers clean-staging only.
- Naming other objects that a drop removes, such as functions, foreign keys or tables people added: fails gate 1. The docs keep the general warning.
- Docs tests for quoted adops messages, quoted remote commands or `psql -U adops`: fails gate 2. The new example already passes the existing command test by reading its code, and the user limited the docs tests to links and commands.
- Version bump, dated upgrade section, tag and PyPI release: fails gate 1. The user chose one pull request without a release.

## Success Criteria

- All of these hold, shown by tests on real Postgres and DuckDB where the Warehouse behaviour matters. (1) On Postgres the plain list names, under each proven Staging Copy, every view outside that copy that its drop would also remove, views built on those views included; the `--delete` result names the views removed with each dropped copy. The copies are still dropped, with no question and no new option. (2) If the session holding the Warehouse lock is killed during `--delete`, adops notices before the next drop, drops nothing more, says that the lock was lost, names what was dropped and what was not, and exits 1. (3) After an error in a drop, adops looks again: a schema that is gone is reported as dropped, one still there as not dropped, and if adops cannot look, the output says the result is unknown and exits 1. (4) The plain list says that a proven schema whose name lacks the five-character token may be an old shared schema, and never says that it is one; the note changes nothing about what is dropped. (5) The stage backfill example in docs/playbooks/promotion.md, run in a Server folder, reads /project/current/adops.yaml. (6) README.md, docs/playbooks/upgrade-a-server.md, docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md and GLOSSARY.md match the new behaviour and say that 0.19.0 does not have it. The proof rule and its re-check at the drop, the 5-minute and 10-second waits, and asking for the Postgres lock only when a leftover exists are unchanged. 100% line and branch coverage, ruff, the docs tests, the Identifier Guard, the site build and all CI jobs pass on one open pull request; `src/adops/__init__.py` still says 0.19.0 and no tag is made.
- Stop on a lost lock, report drops truthfully: A working `adops clean-staging --delete` that stops after a lost lock and reports each copy as dropped, not dropped or unknown, proven by tests on real Postgres and DuckDB.
- Name dependent views and possible old schemas: `adops clean-staging` output that names dependent views in the list and the delete result and marks possible old shared schemas in the list, proven by tests on real Postgres and DuckDB.
- Document the new output, open the pull request: One open pull request, not merged, that holds the code and the matching docs, with every CI job green.

## Candid Review

Verdict: Go. Biggest worry: The 'Unknown, because the connection failed...' heading can be untrue: phase 1 also uses it when the second look hits another session's lock, or after a non-connection error. That is a false reason in a plan about truthful output. Fixed in the plan: the heading now gives a reason that is always true.

Size checks:

- Time the Warehouse-wide lock is held by --delete (not storage; nothing accumulates): Estimate, no real count exists: 50 leftovers (one per renamed or removed Step) x 2 connections (find, drop) x ~30 ms = ~3 s. 30 ms was measured on DuckDB, 20 copies; Postgres not measured. The plan adds 1 SELECT 1 and 1 view query per copy. Limit: A run waits 30 min for the lock (DEFAULT_LOCK_TIMEOUT, warehouse_lock.py). Rare stuck case: each failed drop can add about 10 s for the second look, more if several tables are locked in turn. OK.
- Connections and catalogue queries of the plain list, which holds no lock on Postgres: Same estimate: 1 + 50 marker reads + 50 view reads = 101 connections x ~30 ms = ~3 s, against ~1.5 s today. A few views per copy is a few hundred short lines at most. Limit: A person waiting at a terminal. One query per copy is fine; batching is not worth the code. OK.

## Alignment Preview

No redirect. Four wording points from the review were fixed before the user saw the plan. The user accepted the plan and its eight assumptions.

## Quality Gate

Lite path. Blockers: 1 raised, 1 confirmed in the code and fixed: a Docker test replaces the lock with a stand-in that yields nothing, so runs in it would have failed after Phase 1. Major: 1 raised and fixed: two pass criteria could not be met as written. The orchestrator applied the exact proposed wording, so no healer call was needed. Four minor points were fixed too. Accepted debt: Phase 1 touches 14 files, more than the usual 10 for one small slice. The plan was not checked a second time. Verdict: passed.

## Cost

7 helper calls: memory, analysis, discovery, steps, candid review, acceptance criteria, quality review. The budget was 7 to 9.

## Full analysis

Domain shape: business — The work is about rules a data-engineering expert recognizes: which Staging Copies may be dropped, what goes with them, and what must be true while the Warehouse lock is held.

| Term | Meaning |
|---|---|
| Staging Copy | The hidden `heavy_...` schema that a Full Refresh table loads into before its rows become visible; clean-staging lists and drops the leftover ones. |
| Staging Marker | The pipeline names in a schema's `_dlt_version` table that, together with the schema's name, prove adops made it as a Staging Copy. |
| Staging Copy clean-up | The `adops clean-staging` command and its rules: list leftover Staging Copies, or drop the proven ones. Copies without proof are Not Proven: listed, never dropped. |
| Dependent View | A view outside a Staging Copy that reads from it, directly or through another view, and that Postgres removes when the copy is dropped. |
| Warehouse lock | The lock that `clean-staging --delete` holds on the whole Warehouse so that no run can load into a Staging Copy while copies are dropped. |
| Lost lock | The Warehouse lock ended during `--delete` because its database session was killed, so adops must stop dropping. |
| Drop result | What adops reports for each Staging Copy after `--delete`: dropped, not dropped, in use, Not Proven or unknown. |
| Old shared schema | `heavy_<source>` without the five-character token, which the Steps of adops before 0.16.0 shared; the name only suggests it, so the output says 'may be'. |

**Assumptions**

- confirmed: Both normal and materialized views are named, with their schema, also when they read from the copy only through another view.
- confirmed: View names are a Postgres matter. DuckDB does not remove such a view, it only stops working, so the DuckDB output does not name it.
- confirmed: If the views of a copy cannot be read during `--delete`, that copy is not dropped and is reported, because adops could not say what would go with it.
- confirmed: When the lock is lost, adops stops, lists the copies it did not drop, and exits with code 1. It does not take the lock again by itself.
- confirmed: If a drop ends with an error but the schema is gone, it counts as dropped and does not cause exit code 1. If adops cannot check, it says the result is unknown and exits with code 1.
- confirmed: The 'may be an old shared schema' note appears only in the plain list, and only on copies adops can prove it made. A schema of your own, such as `heavy_users_daily`, does not get it.
- confirmed: The docs say 'in releases after 0.19.0' and '0.19.0 does not do this'. They name no new version number, because none is published yet. The upgrade notes for 0.19.0 stay true for 0.19.0 and point to the new text.
- confirmed: The backfill example becomes the `docker compose ... --project /project/current` form that the same playbook already uses for other Server commands.
- confirmed: Views are named both in the plain list and in the delete result.
- confirmed: This round ends as one tested pull request, with no release.

**Risks**

- The lock check and the drop use different database sessions, so the lock can still be lost in the short time between them or while one drop is running. The docs must say adops stops before the next drop, not that the loss of a copy is impossible. The plan must also decide what is reported when the lock is lost during the last drop.
- The lock session is idle while drops run, and nothing exposes its state today: `_warehouse_wide_lock` yields only `nullcontext`, and RepairHandle has no check (src/adops/infrastructure/warehouse_lock.py, src/adops/infrastructure/environment_warehouse.py). `for_repair` is shared with drop-branch, server-rollback and run_lifecycle, whose behaviour must not change.
- A view can be created or removed between the plain list and `--delete`, or between reading the views and the drop. The delete result must come from a reading made at the drop, as close to it as possible, and not from the earlier list.
- After a drop with an error, the views read before it may be reported as removed only if the schema is really gone; otherwise the output becomes untrue in a new way.
- After a broken connection, Postgres may still be finishing the drop when adops looks again, so 'not dropped' could be out of date a moment later. The wording should state what adops saw.
- One view can read from two copies: the plain list names it under both, but only the first drop removes it. The result must not claim it was removed twice.
- CASCADE can also remove other dependent objects, such as foreign keys or functions. Only views are in the task, so the text must not suggest that the named views are everything that goes.
- Reading the views must see those that belong to other database users, because CASCADE removes them too. A source that shows only what the user may access would leave some out without saying so.
- The name alone cannot settle the old layout: `heavy_shop_users` (Source `shop_users`) looks as if it has a token. The docs must say that a missing note is no proof that the schema is new.
- drop-branch shares `drop_schema` (src/adops/infrastructure/warehouse_schemas.py); a change there could alter it by accident.
- New queries must keep the 10-second lock limit, which dlt clears when it resets a connection after an error, and must not put driver text in the output, because it can hold secrets.
- Playbooks, ADRs and GLOSSARY.md go live when the pull request is merged, before any release has the behaviour, so a missing 'not in 0.19.0' note would mislead people at once.
- Existing tests check the exact CLI text and the fake port must match the real one, so a small message or port change touches several test files.
