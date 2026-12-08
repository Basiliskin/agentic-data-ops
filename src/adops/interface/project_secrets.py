from pathlib import Path

from adops.application.secrets import SET, secret_reference_status, secret_references
from adops.domain.loader import load_project_settings
from adops.infrastructure.heartbeat import HEARTBEAT_URL_VARIABLE
from adops.interface import run_command


def project_secret_values(project: Path) -> list[str]:
    """The values of adops.yaml's set Secret References, the PII salt's among them, and of the
    Heartbeat URL, for redaction."""
    settings = load_project_settings(run_command.read_settings(project))
    references = [
        reference
        for reference in (settings.alert_webhook_env, settings.pii_salt_env)
        if reference is not None
    ]
    for environment in settings.environments.values():
        references += secret_references(
            environment.warehouse,
            list(environment.sources.values()),
            list(environment.targets.values()),
        )
    env = run_command.project_env(project)
    status = secret_reference_status(env, references)
    values = [env[name] for name, state in status.items() if state == SET]
    heartbeat = env.get(HEARTBEAT_URL_VARIABLE)
    return [*values, heartbeat] if heartbeat else values
