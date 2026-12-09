"""The PII Plan: what a run's Sync drops, hashes or redacts, and the salt it hashes with."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from adops.application.secrets import resolve_secret_references
from adops.domain.errors import PipelineValidationError
from adops.domain.pii import ColumnTreatment, PiiTreatment, environment_kind, table_treatments
from adops.domain.pipeline import Step, SyncStep
from adops.domain.redaction import (
    HashStyle,
    Redaction,
    RedactionRule,
    UnknownRedactionRule,
    merge_rules,
)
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

    tables: Mapping[TableKey, Mapping[str, ColumnTreatment]] = field(default_factory=dict)
    salt: str | None = field(default=None, repr=False)

    def treatments(self, step: str, table: str) -> Mapping[str, ColumnTreatment]:
        return self.tables.get((step, table), {})

    @property
    def hashes(self) -> bool:
        """A column hashes whole, or a redact column uses a rule that hashes its matches."""
        return any(
            _hashes(done) for columns in self.tables.values() for done in columns.values()
        )


def _hashes(done: ColumnTreatment) -> bool:
    if isinstance(done, Redaction):
        return any(isinstance(rule.replace, HashStyle) for _, rule in done.rules)
    return done is PiiTreatment.HASH


def build_pii_plan(
    steps: Sequence[Step],
    environment: str,
    is_branch: bool,
    salt_env: SecretReference | None,
    env: Mapping[str, str],
    pii_rules: Mapping[str, RedactionRule] | None = None,
) -> PiiPlan:
    """The plan for `steps` in this Environment; the salt is looked up only when a column hashes.

    `pii_rules` is adops.yaml's own rule library, merged over the Built-in Rules. Raises
    MissingSecretError when the salt's variable is unset or empty, and PipelineValidationError
    when adops.yaml names no pii_salt_env or a redact column names a rule that does not exist.
    """
    kind = environment_kind(environment, is_branch)
    library, _ = merge_rules(pii_rules)
    tables = {}
    for step in steps:
        if not isinstance(step, SyncStep):
            continue
        for table in step.tables:
            try:
                treatments = table_treatments(table, kind, library)
            except UnknownRedactionRule as error:
                raise PipelineValidationError(
                    [f"Step {step.name}, table {table.name}: pii: {error}"]
                ) from None
            if treatments:
                tables[(step.name, table.name)] = treatments
    plan = PiiPlan(tables)
    if not plan.hashes:
        return plan
    if salt_env is None:
        raise PipelineValidationError([NO_SALT_SETTING])
    salt = resolve_secret_references(env, [salt_env])[salt_env.name]
    return PiiPlan(tables, salt)
