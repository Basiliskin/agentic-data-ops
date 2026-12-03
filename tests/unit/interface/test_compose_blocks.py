from importlib.resources import files
from pathlib import Path

import pytest

from adops.interface.compose_blocks import Refused, upgraded_compose, uses_project_root_layout

FIXTURES = Path(__file__).parent / "fixtures" / "compose"
TEMPLATES = files("adops.templates")
BLOCK_KEYS = ("x-logging:", "  dagster_meta:", "  dagster_daemon:", "  dagster_webserver:")
HISTORY = ["plain-before-h17", "plain-before-h26", "demo-before-h17", "demo-before-h26"]


def fixture(name):
    return (FIXTURES / f"{name}.yml").read_text()


def template_for(name):
    return (TEMPLATES / name.split("-")[0] / "docker-compose.yml").read_text()


def template_of(name):
    return template_for("plain" if name == "plain-user-edited" else name)


def split(text):
    """The text outside the four blocks, and each block's lines, keyed by its key line."""
    lines = text.splitlines(keepends=True)
    outside, blocks, key, kept = [], {}, None, []
    for line in lines:
        stripped = line.strip()
        content = stripped and not stripped.startswith("#")
        starts = next((k for k in BLOCK_KEYS if line.startswith(k)), None)
        if starts:
            outside.extend(kept)
            key, kept = starts, []
            blocks[key] = []
        elif key and content and len(line) - len(line.lstrip(" ")) <= _indent(key):
            outside.extend(kept)
            key, kept = None, []
        if key:
            if content or starts:
                blocks[key].extend(kept)
                blocks[key].append(line)
                kept = []
            else:
                kept.append(line)
        else:
            outside.append(line)
    outside.extend(kept)
    return outside, blocks


def _indent(key):
    return len(key) - len(key.lstrip(" "))


def upgraded(name):
    result = upgraded_compose(fixture(name), template_of(name))
    assert isinstance(result, str), result
    return result


@pytest.mark.parametrize("name", [*HISTORY, "plain-user-edited"])
def test_only_the_four_blocks_change_and_take_the_template_text(name):
    before_outside, _ = split(fixture(name))
    after_outside, after_blocks = split(upgraded(name))
    _, template_blocks = split(template_of(name))

    assert after_blocks == template_blocks
    expected = list(before_outside)
    if "x-logging:" not in split(fixture(name))[1]:
        expected.insert(expected.index("services:\n"), "\n")
    assert after_outside == expected


@pytest.mark.parametrize("name", [*HISTORY, "plain-user-edited"])
def test_a_second_upgrade_changes_nothing(name):
    once = upgraded(name)

    assert upgraded_compose(once, template_of(name)) == once


@pytest.mark.parametrize("name", ["plain-before-h26", "demo-before-h17"])
def test_a_missing_x_logging_is_inserted_right_before_services(name):
    result = upgraded(name).splitlines(keepends=True)
    services = result.index("services:\n")
    logging = "".join(split(template_of(name))[1]["x-logging:"])

    assert "".join(result[:services]).endswith(logging + "\n")
    assert "".join(result[services:]).count("x-logging:") == 0


@pytest.mark.parametrize("flavour", ["plain", "demo"])
def test_the_template_itself_is_unchanged(flavour):
    template = template_for(flavour)

    assert upgraded_compose(template, template) == template


def test_a_demo_project_gets_the_demo_blocks_with_their_anchor():
    result = upgraded("demo-before-h26")
    meta = "".join(split(result)[1]["  dagster_meta:"])

    assert "healthcheck: *pg_ready" in meta
    assert split(result)[1] == split(template_for("demo"))[1]


def test_user_services_and_comments_survive_byte_for_byte():
    result = upgraded("plain-user-edited")

    for kept in [
        "# Our team's services; ask #data before changing ports.\n",
        "services:\n  # Keep the Dagster metadata on the shared SSD.\n  dagster_meta:\n",
        "    # - --read-only\n\n  # Nightly export for finance.\n  finance_export:\n"
        '    image: busybox:1.37\n    command: ["sh", "-c", "echo export"]\n\n'
        "    volumes:\n      - ./exports:/exports\n    # depends_on: [dagster_meta]\n",
    ]:
        assert kept in result


def test_a_blank_line_inside_a_server_service_does_not_cut_it_short():
    current = fixture("plain-before-h26").replace(
        "    build: .\n", "    build: .\n\n    # user note\n", 1
    )

    result = upgraded_compose(current, template_for("plain"))

    assert result == upgraded("plain-before-h26")


def test_services_indented_other_than_the_template_are_refused():
    current = "".join(
        "  " + line if line.startswith("  ") else line
        for line in fixture("plain-user-edited").splitlines(keepends=True)
    )

    assert "indented by 4 spaces, not 2" in refusal(current)


def refusal(current, template=None):
    result = upgraded_compose(current, template or template_for("plain"))
    assert isinstance(result, Refused), result
    assert result.reason
    return result.reason


def test_a_missing_server_service_is_refused():
    current = fixture("plain-before-h26").replace("  dagster_meta:\n", "  meta_db:\n", 1)

    assert "`dagster_meta:`" in refusal(current)


def test_a_duplicated_server_service_is_refused():
    current = fixture("plain-before-h26").replace(
        "\nvolumes:\n", "\n  dagster_webserver:\n    image: busybox:1.37\n\nvolumes:\n", 1
    )

    assert "more than one `dagster_webserver:`" in refusal(current)


def test_a_duplicated_x_logging_is_refused():
    once = upgraded("plain-before-h26")
    current = once + "x-logging: &logging\n  driver: local\n"

    assert "more than one `x-logging:`" in refusal(current)


@pytest.mark.parametrize(
    "current",
    ["services: {}\n", "volumes:\n  data:\n", "services:\nservices:\n", "services:\n# none\n"],
    ids=["inline", "none", "twice", "empty"],
)
def test_a_file_without_one_readable_services_section_is_refused(current):
    assert refusal(current)


def test_a_result_that_is_not_valid_yaml_is_refused():
    current = fixture("plain-before-h26").replace(
        "\nvolumes:\n", "\n  broken:\n    image: [unclosed\n\nvolumes:\n", 1
    )

    assert "not be valid YAML" in refusal(current)


def test_an_alias_used_before_its_anchor_is_refused():
    current = fixture("plain-before-h26").replace(
        "\nvolumes:\n", "\n  odd:\n    <<: *scalar\nx-scalar: &scalar plain\n\nvolumes:\n", 1
    )

    assert "`*scalar`" in refusal(current)


def test_a_merge_of_a_scalar_is_refused_as_invalid_yaml():
    current = "x-scalar: &scalar plain\n" + fixture("plain-before-h26").replace(
        "\nvolumes:\n", "\n  odd:\n    <<: *scalar\n\nvolumes:\n", 1
    )

    assert "not be valid YAML" in refusal(current)


def test_a_user_service_using_an_anchor_the_template_drops_is_refused():
    current = (
        fixture("plain-before-h26")
        .replace("  dagster_webserver:\n", "  dagster_webserver: &web\n", 1)
        .replace("\nvolumes:\n", "\n  my_web:\n    <<: *web\n\nvolumes:\n", 1)
    )

    assert "`*web`" in refusal(current)


def test_a_demo_service_needs_the_anchor_the_demo_template_uses():
    current = fixture("demo-before-h26").replace("healthcheck: &pg_ready", "healthcheck:", 1)
    current = current.replace("    healthcheck: *pg_ready\n", "", 1)

    assert "`*pg_ready`" in refusal(current, template_for("demo"))


@pytest.mark.parametrize(
    ("name", "expected"),
    [("plain-before-h17", True), ("demo-before-h17", True), ("plain-before-h26", False)],
)
def test_the_project_root_layout_is_found_in_the_daemon_block(name, expected):
    assert uses_project_root_layout(fixture(name)) is expected


def test_a_project_mount_outside_the_daemon_is_not_the_old_layout():
    current = fixture("plain-before-h26").replace(
        "\nvolumes:\n",
        "\n  tools:\n    environment:\n      ADOPS_PROJECT: /project\n\nvolumes:\n",
        1,
    )

    assert uses_project_root_layout(current) is False


def test_a_file_without_a_daemon_is_not_the_old_layout():
    assert uses_project_root_layout("volumes: {}\n") is False
