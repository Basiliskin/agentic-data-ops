"""`adops server-rollback`: switch a Server back to the release before the current one."""

from contextlib import ExitStack
from pathlib import Path
from typing import Annotated

import typer

from adops.application.ports import WarehouseLocked, WarehouseUnreachable
from adops.application.run_pipeline import pick_environment
from adops.domain.loader import load_project_settings
from adops.infrastructure.dagster_server import DagsterInstance, unfinished_runs
from adops.infrastructure.release_folders import (
    CURRENT,
    RELEASES,
    current_release,
    previous_release,
    switch_current,
)
from adops.interface.release_command import (
    CONFIG_SECTION,
    UPGRADE_PLAYBOOK,
    changed_server_config,
    see,
)
from adops.interface.run_command import (
    RUN_ERRORS,
    build_deploy_state_store,
    build_fingerprint_store,
    build_warehouse_lock,
    error_lines,
    fail,
    project_env,
    read_settings,
    resolve_environment_warehouse,
)

NOTHING_CHANGED = "Nothing was changed."
RELOAD_NOTE = (
    "Restart the Server's dagster_daemon and dagster_webserver so they load this release; "
    "the rollback workflow does this for you."
)


def server_rollback(
    server_dir: Annotated[
        Path,
        typer.Option(
            exists=True, file_okay=False, help="The Server folder that holds releases/ and current."
        ),
    ],
    env: Annotated[str, typer.Option("--env", help="The Environment this Server serves.")] = "prod",
) -> None:
    """Point current at the previous kept release and clear the Environment's deploy state.

    The next deploy then reruns every Pipeline. Starts no run, deletes no release folder, and
    changes nothing when there is no previous release, the previous release needs different
    Server config, a run is in progress or the Warehouse is locked. Warehouse data is not
    rolled back.
    """
    current = current_release(server_dir)
    previous = previous_release(server_dir)
    if current is None or previous is None:
        fail(
            f"{server_dir} has no release older than the current one to roll back to. "
            + NOTHING_CHANGED
        )
    changed = changed_server_config(server_dir, server_dir / RELEASES / previous)
    if changed:
        fail(
            f"Release {previous} needs different Server config: {', '.join(changed)}. "
            f"Rebuild the Server at that commit instead: {see(CONFIG_SECTION, UPGRADE_PLAYBOOK)} "
            + NOTHING_CHANGED
        )
    project = server_dir / CURRENT
    try:
        settings = pick_environment(load_project_settings(read_settings(project)).environments, env)
        warehouse = resolve_environment_warehouse(settings, project_env(project))
    except RUN_ERRORS as error:
        fail(*error_lines(error), NOTHING_CHANGED)
    unfinished = _unfinished_runs(env)
    if unfinished:
        fail(
            f"{unfinished} run(s) of the {env} Environment, or with no recorded Environment, "
            f"are not finished. Wait for them, then roll back again. {NOTHING_CHANGED}"
        )
    kind = settings.warehouse.type
    with ExitStack() as held:
        try:
            held.enter_context(build_warehouse_lock(warehouse, project, env, timeout=0))
        except WarehouseLocked:
            fail(f"Another run is using the {env} Warehouse; roll back later. {NOTHING_CHANGED}")
        except WarehouseUnreachable:
            fail(f"Could not reach the {env} Warehouse. {NOTHING_CHANGED}")
        try:
            build_fingerprint_store(project, env, kind, warehouse).clear()
            build_deploy_state_store(project, env, kind, warehouse).clear()
        except WarehouseUnreachable:
            fail(
                f"Could not clear the {env} deploy state; current still points at "
                f"{RELEASES}/{current}. Run the rollback again."
            )
        switch_current(server_dir, previous)
    typer.echo(f"rolled back: {RELEASES}/{current} -> {RELEASES}/{previous}")
    typer.echo(
        f"Step Fingerprints and Deploy State of {env} were cleared: "
        "the next deploy reruns every Pipeline."
    )
    typer.echo(RELOAD_NOTE)


def _unfinished_runs(env: str) -> int:
    with DagsterInstance.get() as instance:
        return unfinished_runs(instance, env)
