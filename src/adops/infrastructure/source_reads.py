from datetime import date, datetime

import sqlalchemy as sa

from adops.application.ports import SourceUnreachable
from adops.application.run_pipeline import SyncFailedError
from adops.domain.checks import SourceFacts
from adops.domain.pipeline import SyncTable
from adops.domain.schema_snapshot import DLT_COLUMN_PREFIX, normalize_column_type


def _cursor_start(engine: sa.Engine, table: SyncTable, start: datetime) -> date | datetime:
    columns = {c["name"]: c["type"] for c in sa.inspect(engine).get_columns(table.name)}
    cursor_type = columns[table.cursor].python_type
    if cursor_type is datetime:
        return start
    if cursor_type is date:
        return start.date()
    raise SyncFailedError(
        f"{table.name}: its cursor column is not a date or timestamp, "
        "so it cannot be backfilled from a date"
    )


def _reach_source(engine: sa.Engine, table: SyncTable) -> None:
    try:
        engine.connect().close()
    except Exception:
        pass
    else:
        return
    raise SourceUnreachable(table.name)


def _source_facts(engine: sa.Engine, sync_table: SyncTable) -> SourceFacts:
    _reach_source(engine, sync_table)
    table = sync_table.name
    inspector = sa.inspect(engine)
    if not inspector.has_table(table):
        return SourceFacts(table_exists=False, columns=frozenset())
    columns = [
        column
        for column in inspector.get_columns(table)
        if not column["name"].startswith(DLT_COLUMN_PREFIX)
    ]
    return SourceFacts(
        table_exists=True,
        columns=frozenset(column["name"] for column in columns),
        column_types={
            column["name"]: normalize_column_type(column["type"].compile(dialect=engine.dialect))
            for column in columns
        },
        has_rows=_source_has_rows(engine, table),
    )


def _source_has_rows(engine: sa.Engine, table: str) -> bool:
    with engine.connect() as connection:
        one_row = sa.select(sa.literal_column("1")).select_from(sa.table(table)).limit(1)
        return connection.execute(one_row).first() is not None


def _source_row_count(engine: sa.Engine, table: str) -> int:
    with engine.connect() as connection:
        count = sa.select(sa.func.count()).select_from(sa.table(table))
        return connection.execute(count).scalar_one()
