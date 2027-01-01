from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from adops.application.clean_staging import (
    DeletedStagingCopies,
    FoundStagingCopies,
    StagingCopies,
    delete_staging_copies,
    list_staging_copies,
)
from adops.application.connection_check import WAREHOUSE_BUSY, WAREHOUSE_UNREACHABLE
from adops.application.environment_warehouse import EnvironmentWarehouse, Opener
from adops.application.ports import (
    ResolvedWarehouse,
    WarehouseBusy,
    WarehouseLocked,
    WarehouseUnreachable,
)
from adops.application.run_pipeline import pick_environment
from adops.application.secrets import MissingSecretError
from adops.domain.assistant_access import DEV
from adops.domain.errors import PipelineValidationError
from adops.domain.leftover_staging import may_be_old_shared_schema
from adops.domain.loader import load_project_settings
from adops.infrastructure.staging_copy_admin import SCHEMA_LOCK_SECONDS, WarehouseStagingCopies
from adops.interface import run_command
from adops.interface.run_command import ProjectFileError, fail

# Shorter than a run's own wait for the lock, so runs queued behind a delete outlast it.
DELETE_LOCK_SECONDS = 5 * 60

NO_WAREHOUSE = (
    "The {environment} Warehouse file does not exist yet, so there is nothing to {action}."
)
SCOPE = (
    "Looked through the whole {environment} Warehouse, including schemas of other Environments "
    "and Projects that share it."
)
NONE_PROVEN = (
    "No leftover Staging Copy that adops can prove it made was found among the schemas this "
    "database user can see."
)
PROVEN = "Staging Copies that adops can prove it made:"
MAY_BE_LOADING = (
    "A listed copy may be in use by a load that is running now. Add --delete to drop the ones no "
    "run is using."
)
WOULD_REMOVE_VIEW = "would also remove the view {view}"
OLD_SHARED_SCHEMA = (
    "may be an old shared schema, which adops before 0.16.0 used for several Steps; do not use "
    "--delete while an older adops still loads into this Warehouse"
)
DROPPED = "Dropped Staging Copies:"
REMOVED_VIEW = "also removed the view {view}"
NOT_PROVEN = (
    "Not proven: named like a Staging Copy, but adops cannot prove it made them, or this database "
    "user may not read the proof. adops never deletes these, so check them yourself:"
)
IN_USE = (
    f"In use: another database session kept these locked for {SCHEMA_LOCK_SECONDS:g} seconds, "
    "so adops could not check them:"
)
IN_USE_NOT_DROPPED = (
    "In use and not dropped: another database session kept these locked for "
    f"{SCHEMA_LOCK_SECONDS:g} seconds:"
)
DROP_FAILED = "Not dropped, because the Warehouse did not complete the drop:"
LOCK_LOST = (
    "The Warehouse lock was lost before adops finished, so a run may have started meanwhile. "
    "adops dropped nothing more after it noticed. Check the runs that started in that time, and "
    "run a failed one again."
)
NOT_TRIED = "Not dropped, because the Warehouse lock was lost:"
UNKNOWN = (
    "Unknown: the drop ended with an error, and adops could not check whether the schema is gone:"
)
LIST_AGAIN = "List the copies again to see whether these are still there."
TRY_AGAIN = "Run the same command again to try the ones that were not dropped."


def clean_staging(
    env: Annotated[str, typer.Option("--env", help="Environment from adops.yaml.")] = DEV,
    delete: Annotated[
        bool,
        typer.Option(
            "--delete",
            help="Drop the copies adops can prove it made, and any view that reads from them, "
            "without asking. Waits up to 5 minutes for running Pipelines.",
        ),
    ] = False,
    project: Annotated[Path, typer.Option(help="Project folder.")] = Path("."),
) -> None:
    """List Staging Copies left in a Warehouse by renamed or removed Steps.

    A Staging Copy is the hidden heavy_... schema a table loads into before its rows become
    visible. Nothing is changed without --delete. --env stage covers Branch Environments too.
    """
    try:
        copies = open_project_staging(project.resolve(), env)
        result = copies.delete(DELETE_LOCK_SECONDS) if delete else copies.list()
    except PipelineValidationError as error:
        fail(*error.problems)
    except (ProjectFileError, MissingSecretError, WarehouseLocked) as error:
        fail(str(error))
    except WarehouseBusy:
        fail(f"Environment {env}: {WAREHOUSE_BUSY}")
    except WarehouseUnreachable:
        fail(f"Environment {env}: {WAREHOUSE_UNREACHABLE}")
    except Exception as error:
        # Only the type: an unexpected error was never redacted and may hold a secret.
        doing = "deleting" if delete else "listing"
        fail(f"unexpected {type(error).__name__} while {doing} Staging Copies")
    if result is None:
        typer.echo(NO_WAREHOUSE.format(environment=env, action="delete" if delete else "list"))
        return
    if isinstance(result, FoundStagingCopies):
        _echo(env, _listed(result))
        return
    _echo(env, _deleted(result))
    if not result.complete:
        raise typer.Exit(1)


@dataclass(frozen=True)
class ProjectStaging:
    """The Staging Copies in the Warehouse of one of the Project's Environments."""

    opening: EnvironmentWarehouse
    copies: StagingCopies

    def list(self) -> FoundStagingCopies | None:
        return list_staging_copies(self.opening, self.copies)

    def delete(self, wait: float) -> DeletedStagingCopies | None:
        return delete_staging_copies(self.opening, self.copies, wait)


def open_project_staging(project: Path, environment: str) -> ProjectStaging:
    settings = load_project_settings(run_command.read_settings(project))
    env = run_command.project_env(project)
    opening = run_command.build_environment_warehouse(
        project, settings, environment, None, Opener.PERSON, env=env
    )
    owner = pick_environment(settings.environments, environment)
    warehouse = run_command.resolve_environment_warehouse(owner, env)
    copies = build_staging_copies(project, owner.warehouse.type, warehouse, environment=environment)
    return ProjectStaging(opening, copies)


def build_staging_copies(
    project: Path,
    warehouse_kind: str,
    warehouse: ResolvedWarehouse,
    *,
    environment: str,
) -> StagingCopies:
    return WarehouseStagingCopies(project, warehouse_kind, warehouse, environment=environment)


def _echo(environment: str, parts: list[str]) -> None:
    typer.echo("\n\n".join([SCOPE.format(environment=environment), *parts]))


def _listed(found: FoundStagingCopies) -> list[str]:
    if found.proven:
        entries = tuple(_entry(schema, _hints(found, schema)) for schema in found.proven)
        proven = f"{_group(PROVEN, entries)}\n{MAY_BE_LOADING}"
    else:
        proven = NONE_PROVEN
    return [proven, *_groups((NOT_PROVEN, found.not_proven), (IN_USE, found.in_use))]


def _hints(found: FoundStagingCopies, schema: str) -> list[str]:
    views = [WOULD_REMOVE_VIEW.format(view=view) for view in found.views.get(schema, ())]
    return [*views, OLD_SHARED_SCHEMA] if may_be_old_shared_schema(schema) else views


def _deleted(result: DeletedStagingCopies) -> list[str]:
    dropped = tuple(
        _entry(schema, (REMOVED_VIEW.format(view=view) for view in result.views.get(schema, ())))
        for schema in result.dropped
    )
    parts = _groups(
        (DROPPED, dropped),
        (NOT_PROVEN, result.not_proven),
        (IN_USE_NOT_DROPPED, result.in_use),
        (DROP_FAILED, result.failed),
        (NOT_TRIED, result.not_tried),
        (UNKNOWN, result.unknown),
    )
    if result.complete:
        return parts if result.dropped else [NONE_PROVEN, *parts]
    if result.lock_lost:
        parts.insert(0, LOCK_LOST)
    if result.unknown:
        parts.append(LIST_AGAIN)
    if result.some_not_dropped:
        parts.append(TRY_AGAIN)
    return parts


def _entry(schema: str, notes: Iterable[str]) -> str:
    return "\n    ".join([schema, *notes])


def _groups(*groups: tuple[str, tuple[str, ...]]) -> list[str]:
    return [_group(heading, entries) for heading, entries in groups if entries]


def _group(heading: str, entries: tuple[str, ...]) -> str:
    return "\n".join([heading, *(f"  {entry}" for entry in entries)])
