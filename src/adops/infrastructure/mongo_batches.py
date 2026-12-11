"""Heavy collections read through one find() cursor per pass and loaded a Batch at a time.

The shape pass tallies every document and keeps none; the load pass reads the collection again
and hands dlt one Batch of rows at a time. Neither pages with sort/skip/limit, which is slow on
big collections and can miss or repeat documents written meanwhile.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from itertools import islice
from typing import Any

from adops.application.ports import ResolvedMongo
from adops.domain.document_shape import OBJECTID, DocumentTally, document_label
from adops.infrastructure.mongo_source import (
    ClientFactory,
    CursorBound,
    ReadDocument,
    open_collection,
)

MONGO_BATCH_SIZE = 10_000


def tally_shapes(
    documents: Iterable[ReadDocument],
    tally: DocumentTally,
    learn: Callable[[Mapping[str, Any]], None] | None = None,
) -> None:
    """Adds each document's shape to `tally` and lets `learn` walk its values."""
    for index, document in enumerate(documents, start=1):
        tally.add(document.outline, label(document, index))
        if learn is not None:
            learn(document.values)


def label(document: ReadDocument, index: int) -> str:
    id_tag = document.outline.get("_id")
    id_value = document.values.get("_id")
    return document_label(
        id_tag if isinstance(id_tag, str) else "",
        id_value if id_tag == OBJECTID else None,
        index,
    )


def in_batches[T](items: Iterable[T], size: int) -> Iterator[list[T]]:
    """Lists of `size` items, the last one shorter; the next is read only when asked for."""
    found = iter(items)
    while batch := list(islice(found, size)):
        yield batch


@dataclass(frozen=True)
class BatchedRead:
    """The load pass: the collection read again from `after`, through one cursor."""

    source: ResolvedMongo
    table: str
    after: CursorBound | None
    client_factory: ClientFactory
    batch_size: int = MONGO_BATCH_SIZE

    def batches(self) -> Iterator[list[ReadDocument]]:
        with open_collection(self.source, self.table, self.client_factory) as collection:
            yield from in_batches(
                collection.documents(self.after, self.batch_size), self.batch_size
            )
