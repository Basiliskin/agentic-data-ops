"""Which Community tables an accepted primary-key retype forces to reload from the Source.

A Community table's retyped primary key keeps its column (no Variant Column), and dlt never
retypes a loaded column, so the new type only takes effect once the whole table is loaded again.
"""

from collections.abc import Iterable, Mapping

from adops.application.pii_cleanup import RELOADED_NOTE
from adops.domain.document_shape import snake_case
from adops.domain.heavy_read import ReadKind
from adops.domain.pipeline import SyncStep
from adops.domain.schema_snapshot import BreakingChange, BreakingChangeKind

KEY_RETYPE_RELOADED_NOTE = (
    "{table}: reloaded from the Source because its primary key was retyped "
    "({previous} -> {current})"
)


def tables_to_reload_for_key_retype(
    step: SyncStep, accepted: Mapping[str, Iterable[BreakingChange]]
) -> dict[str, BreakingChange]:
    """The Step's tables, in Step order, whose accepted changes retype their primary key.

    `accepted` is keyed by loaded table; each table found comes with its key's retype.
    """
    found: dict[str, BreakingChange] = {}
    for table in step.tables:
        key = snake_case(table.primary_key)
        for change in accepted.get(table.name, ()):
            if change.kind is BreakingChangeKind.RETYPED and change.column == key:
                found[table.name] = change
                break
    return found


def reload_notes(
    causes: Mapping[str, ReadKind], key_retypes: Mapping[str, BreakingChange]
) -> tuple[str, ...]:
    """One note per cause of each reloaded table; a table with a pii cause and a key retype
    gets both, though `causes` keeps only its first."""
    notes: list[str] = []
    for table, kind in causes.items():
        if kind is not ReadKind.RELOAD_KEY_RETYPE:
            notes.append(RELOADED_NOTE.format(table=table))
        change = key_retypes.get(table)
        if change is not None:
            notes.append(
                KEY_RETYPE_RELOADED_NOTE.format(
                    table=table, previous=change.previous_type, current=change.current_type
                )
            )
    return tuple(notes)
