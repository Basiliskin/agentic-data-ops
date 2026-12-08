"""The PII Plan: what a run's Sync drops or hashes, and the salt it hashes with."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from adops.application.secrets import resolve_secret_references
from adops.domain.errors import PipelineValidationError
from adops.domain.pii import PiiTreatment, environment_kind, table_treatments
from adops.domain.pipeline import Step, SyncStep
from adops.domain.secret_reference import SecretReference

NO_SALT_SETTING = (
    "adops.yaml: pii_salt_env: pii: hashes columns in this run; add pii_salt_env naming "
    "the environment variable that holds the PII salt"
)

TableKey = tuple[str, str]


@dataclass(frozen=True)
class PiiPlan:
    """Per (Step name, table name), the columns that do not load as they are.

    `salt` is None when nothing hashes; it never prints.
    """

    tables: Mapping[TableKey, Mapping[str, PiiTreatment]] = field(default_factory=dict)
    salt: str | None = field(default=None, repr=False)

    def treatments(self, step: str, table: str) -> Mapping[str, PiiTreatment]:
        return self.tables.get((step, table), {})

    @property
    def hashes(self) -> bool:
        return any(PiiTreatment.HASH in columns.values() for columns in self.tables.values())


def build_pii_plan(
    steps: Sequence[Step],
    environment: str,
    is_branch: bool,
    salt_env: SecretReference | None,
    env: Mapping[str, str],
) -> PiiPlan:
    """The plan for `steps` in this Environment; the salt is looked up only when a column hashes.

    Raises MissingSecretError when the salt's variable is unset or empty, and
    PipelineValidationError when adops.yaml names no pii_salt_env.
    """
    kind = environment_kind(environment, is_branch)
    tables = {
        (step.name, table.name): treatments
        for step in steps
        if isinstance(step, SyncStep)
        for table in step.tables
        if (treatments := table_treatments(table, kind))
    }
    plan = PiiPlan(tables)
    if not plan.hashes:
        return plan
    if salt_env is None:
        raise PipelineValidationError([NO_SALT_SETTING])
    salt = resolve_secret_references(env, [salt_env])[salt_env.name]
    return PiiPlan(tables, salt)
