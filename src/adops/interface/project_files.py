from importlib.resources import files
from pathlib import Path

from adops import __version__

TEMPLATES = files("adops.templates")
VERSION_MARKER = "{{ADOPS_VERSION}}"
DOCKERFILE = "Dockerfile"
COMPOSE_FILE = "docker-compose.yml"
DEMO_MARKER = "seed/01_shop.sql"
SERVER_CONFIG_FILES = ("workspace.yaml", "dagster.yaml")


def adops_owned_files() -> dict[str, bytes]:
    """The files `adops init` writes and `adops upgrade` replaces, by Project-relative path."""
    owned: dict[str, bytes] = {}
    plain = TEMPLATES / "plain"
    for skill in sorted((plain / ".claude" / "skills").iterdir(), key=lambda entry: entry.name):
        owned[f".claude/skills/{skill.name}/SKILL.md"] = (skill / "SKILL.md").read_bytes()
    owned[".mcp.json"] = (plain / ".mcp.json").read_bytes()
    server = TEMPLATES / "server"
    owned[DOCKERFILE] = _versioned(server / DOCKERFILE)
    for name in SERVER_CONFIG_FILES:
        owned[f"server/{name}"] = (server / name).read_bytes()
    workflows = TEMPLATES / "github" / "workflows"
    for template in sorted(workflows.iterdir(), key=lambda entry: entry.name):
        owned[f".github/workflows/{template.name}"] = _versioned(template)
    return owned


def compose_template(project: Path) -> str:
    """The docker-compose.yml of the template that made the Project: demo or plain."""
    origin = "demo" if (project / DEMO_MARKER).is_file() else "plain"
    return (TEMPLATES / origin / COMPOSE_FILE).read_text()


def _versioned(template) -> bytes:
    return template.read_bytes().replace(VERSION_MARKER.encode(), __version__.encode())
