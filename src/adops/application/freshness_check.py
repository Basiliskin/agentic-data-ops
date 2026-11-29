from collections.abc import Sequence
from datetime import datetime, timedelta

from adops.application.alerts import AlertSender, notify_table_recovered, notify_table_stale
from adops.application.ports import AlertedStateStore, Clock, LastLoadedReader
from adops.domain.freshness import (
    AlertedState,
    FreshnessVerdict,
    after_sent,
    first_seen,
    judge_freshness,
)
from adops.domain.pipeline import Pipeline, SyncStep


def check_freshness(
    pipelines: Sequence[Pipeline],
    environment: str,
    reader: LastLoadedReader,
    state_store: AlertedStateStore,
    sender: AlertSender | None,
    clock: Clock,
) -> list[str]:
    """One Freshness Checker pass; returns problem lines and never raises for a failed send."""
    now = clock.now()
    problems: list[str] = []
    for pipeline in pipelines:
        problems += _check_pipeline(pipeline, environment, reader, state_store, sender, now)
    return problems


def _stale_limits(pipeline: Pipeline) -> dict[str, tuple[str, timedelta]]:
    return {
        table.name: (str(table.stale_after), limit)
        for step in pipeline.steps
        if isinstance(step, SyncStep)
        for table in step.tables
        if (limit := table.stale_limit) is not None
    }


def _check_pipeline(
    pipeline: Pipeline,
    environment: str,
    reader: LastLoadedReader,
    state_store: AlertedStateStore,
    sender: AlertSender | None,
    now: datetime,
) -> list[str]:
    limits = _stale_limits(pipeline)
    stored = state_store.load(pipeline.name)
    unlimited = [table for table in stored if table not in limits]
    if unlimited:
        state_store.forget(pipeline.name, unlimited)
    if not limits:
        return []
    last_loaded = reader.last_loaded(pipeline.name, list(limits))
    problems = []
    for table, (stale_after, limit) in limits.items():
        state = stored.get(table)
        if state is None:
            state = first_seen(pipeline.name, table, now)
            state_store.save(state)
        loaded = last_loaded.get(table)
        verdict = judge_freshness(loaded, state, limit, now)
        if verdict is FreshnessVerdict.NOTHING or sender is None:
            continue
        problem = _send(verdict, state, environment, loaded, stale_after, sender)
        if problem is None:
            state_store.save(after_sent(state, verdict, now))
        else:
            problems.append(f"freshness of {pipeline.name}.{table}: {problem}")
    return problems


def _send(
    verdict: FreshnessVerdict,
    state: AlertedState,
    environment: str,
    loaded: datetime | None,
    stale_after: str,
    sender: AlertSender,
) -> str | None:
    notify = (
        notify_table_stale
        if verdict is FreshnessVerdict.SEND_STALE_ALERT
        else notify_table_recovered
    )
    return notify(state.pipeline, state.table, environment, loaded, stale_after, sender)
