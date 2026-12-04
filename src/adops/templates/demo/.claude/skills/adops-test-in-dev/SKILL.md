---
name: adops-test-in-dev
description: Try a Pipeline in the dev Environment - checks the dev connections, runs it once, shows what it would change in its targets and explains any failure in plain words using the Run Logs. Use it after building or changing a Pipeline, or when someone asks why a dev run failed.
---

# Try a Pipeline in dev

dev is the person's own sandbox: running there changes only their local dev databases, so it is
the safe place to try a change. Every call in this Skill passes `environment="dev"` explicitly,
because the adops tools refuse a call that names no Environment. The stage and prod Environments
are never reached from here; they are reached only through Git, once the change is shared.

Before each step, say in one plain sentence what you are doing and why. Explain results in plain
words rather than pasting the raw reply.

## 1. Check the dev connections

Say: "First I'm checking that adops can reach the dev databases, so a failure later is about
the Pipeline and not about a stopped database."

- Call `mcp__adops__test_connection` with `environment="dev"`. It only opens and closes each
  connection; it reads and writes nothing.
- For each failed connection, say which database it is (the Warehouse, a Source or a target) and
  the likely fix: the database is not running (`docker compose up --wait`), a wrong password in
  `.env`, or a host or port in `adops.yaml` that does not match. Stop here until it passes.

## 2. Run the Pipeline in dev

Say: "Now I'm running the Pipeline in dev. This loads the dev Warehouse and runs every Step. In
dev, a Step that writes back to another database only shows what it would change, without
writing it."

- Call `mcp__adops__run` with the Pipeline's name and `environment="dev"`, once. Do not also
  call `mcp__adops__preview`: it runs the whole Pipeline again and its reply holds nothing the
  run's reply does not.
- The run goes on in the background: the reply is only a `run_id` and the state `running`.
  Keep the `run_id` and call `mcp__adops__run_status` with it. Each call waits up to about 25
  seconds for the run to finish. While the `state` is `running`, call `mcp__adops__run_status`
  again right away with the same `run_id`, and do not end your turn or tell the person a
  result: `running` is not a result. Stop calling once the `state` is `succeeded` or `failed`.
  Its `result` then holds the fields read below.
- If `result` holds only an `error`, the run could not run at all: explain that error as in
  step 3. "busy with another run; try again later" means another run is using the dev
  Warehouse right now; wait for it to finish, then start this run once more.
- If `succeeded` is true, tell the person which Steps ran and how many rows each loaded
  (`rows_loaded`).
- For each Step with a `preview`, tell the person in plain numbers how many rows it would
  insert, update and delete in the target, and show a few of the sample keys.
- adops builds the dbt models into the `analytics` schema, so when you suggest a query for the
  person to look at a model's rows, name it as `analytics.<model>`, for example
  `select * from analytics.top_customers`.
- Then say the change is ready to share with the adops-share Skill.

## 3. Explain a failure


When `succeeded` is false, do not just say "it failed". Read the reply and explain it:

- Look through `steps`. A Step whose `status` is not a success has its reason in `error`. Say
  which Step failed and what the error means in plain words. For example: "The Sync Step could
  not find the `refunds` table in the shop database, so either the table name is mistyped or
  the table does not exist there yet."
- Look at each Step's `checks`. Each one names a `table`, the `check`, its `status` and a
  `message`. Explain every failed check, for example: "The check says `customer_id` is empty in
  3 rows of `orders`, which the Pipeline does not allow."
- For more detail, call `mcp__adops__read_logs` with `environment="dev"` to list the Run Logs,
  newest first, then call it again with `environment="dev"` and the `name` of the newest log to
  read it.
- If an `error` mentions a Breaking Change (a Source column was removed or changed type), do not
  try to fix it here. Explain which table and column changed, and point the person to the
  adops-breaking-change Skill, which handles that change.
- If the fix is in a Pipeline file, go back to the adops-build Skill, then come back and run
  step 2 again.

## When a run takes a long time

A long run stays `running` in `mcp__adops__run_status` for a while. That is not a failure, and
you must not start the run again, because two runs would then work on the same tables. Tell the
person the run is still going and call `mcp__adops__run_status` again right away with the same
`run_id`; it waits on its own. Do not end your turn while the state is `running`. If it ends `failed` with "the run stopped without a result", the run ended
without finishing, for example because the computer went to sleep; say so and offer to run it
once more.
