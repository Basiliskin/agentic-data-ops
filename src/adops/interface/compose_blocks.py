import re
from dataclasses import dataclass

import yaml

LOGGING_KEY = "x-logging"
SERVER_SERVICES = ("dagster_meta", "dagster_daemon", "dagster_webserver")
SERVICES_LINE = re.compile(r"services:\s*$")
PROJECT_ROOT_LAYOUT = re.compile(r"\s*ADOPS_PROJECT:\s*/project\s*$")


@dataclass(frozen=True)
class Refused:
    reason: str


def upgraded_compose(current: str, template: str) -> str | Refused:
    """Replace x-logging and the adops Server services in `current` with `template`'s text.

    Every other line stays as it is. A missing x-logging is inserted before `services:`.
    """
    try:
        compose = _Compose(current)
        source = _Compose(template)
        if compose.service_indent != source.service_indent:
            raise _Unclean(
                f"its services are indented by {compose.service_indent} spaces,"
                f" not {source.service_indent} like adops's"
            )
        replacements = [
            (compose.block(key), source.text_of(source.block(key))) for key in SERVER_SERVICES
        ]
        logging = source.text_of(source.block(LOGGING_KEY))
        current_logging = compose.find_top_level(LOGGING_KEY)
    except _Unclean as unclean:
        return Refused(str(unclean))
    if current_logging is None:
        replacements.append(((compose.services, compose.services), [*logging, "\n"]))
    else:
        replacements.append((current_logging, logging))

    result = list(compose.lines)
    for (start, end), new_lines in sorted(replacements, reverse=True):
        result[start:end] = new_lines
    text = "".join(result)
    problem = _yaml_problem(text)
    return Refused(problem) if problem else text


def uses_project_root_layout(current: str) -> bool:
    """Whether the Server reads the Project from /project rather than /project/current."""
    try:
        compose = _Compose(current)
        daemon = compose.text_of(compose.block("dagster_daemon"))
    except _Unclean:
        return False
    return any(PROJECT_ROOT_LAYOUT.match(line) for line in daemon)


class _Unclean(Exception):
    pass


class _Compose:
    def __init__(self, text: str) -> None:
        self.lines = text.splitlines(keepends=True)
        found = [index for index, line in enumerate(self.lines) if SERVICES_LINE.match(line)]
        if len(found) != 1:
            raise _Unclean("it does not have exactly one top-level `services:` line")
        self.services = found[0]
        self.services_end = self._end(self.services, 0)
        self.service_indent = self._service_indent()

    def text_of(self, span: tuple[int, int]) -> list[str]:
        return self.lines[span[0] : span[1]]

    def find_top_level(self, key: str) -> tuple[int, int] | None:
        return self._find(0, len(self.lines), 0, key)

    def block(self, key: str) -> tuple[int, int]:
        if key == LOGGING_KEY:
            span = self.find_top_level(key)
        else:
            span = self._find(self.services + 1, self.services_end, self.service_indent, key)
        if span is None:
            raise _Unclean(f"it has no `{key}:` block")
        return span

    def _service_indent(self) -> int:
        for line in self.lines[self.services + 1 : self.services_end]:
            if _is_content(line):
                return _indent(line)
        raise _Unclean("its `services:` section is empty")

    def _find(self, start: int, stop: int, indent: int, key: str) -> tuple[int, int] | None:
        pattern = re.compile(" " * indent + re.escape(key) + r":(\s|$)")
        found = [index for index in range(start, stop) if pattern.match(self.lines[index])]
        if len(found) > 1:
            raise _Unclean(f"it has more than one `{key}:` block")
        return (found[0], self._end(found[0], indent)) if found else None

    def _end(self, key_line: int, indent: int) -> int:
        """One past the block's last content line; trailing comments belong to what follows."""
        end = key_line + 1
        for index in range(key_line + 1, len(self.lines)):
            line = self.lines[index]
            if not _is_content(line):
                continue
            if _indent(line) <= indent:
                break
            end = index + 1
        return end


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _yaml_problem(text: str) -> str | None:
    try:
        defined: set[str] = set()
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent) and event.anchor not in defined:
                anchor = event.anchor
                return f"after the update `*{anchor}` would refer to an anchor no longer defined"
            anchor = getattr(event, "anchor", None)
            if anchor is not None:
                defined.add(anchor)
        yaml.safe_load(text)
    except yaml.YAMLError as error:
        return f"after the update it would not be valid YAML ({str(error).splitlines()[0]})"
    return None
