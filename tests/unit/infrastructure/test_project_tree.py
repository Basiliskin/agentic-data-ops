from pathlib import Path

from adops.application.ports import ProjectFiles
from adops.application.run_pipeline import current_fingerprints
from adops.domain.branch_environment import canonical_step_json, step_fingerprint
from adops.domain.environment import CommunitySourceConnection
from adops.domain.loader import load_pipeline
from adops.domain.redaction import BUILTIN_RULES
from adops.domain.transform import TransformStep
from adops.infrastructure.project_tree import ProjectTree, read_project_tree


def write(root: Path, relative: str, content: bytes = b"x") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_project_tree_skips_what_dbt_and_adops_generate(tmp_path):
    for relative in [
        "transform/models/a.sql",
        "transform/dbt_project.yml",
        "transform/models/target_customers.sql",
        "transform/models/logs_daily.sql",
        "transform/target/manifest.json",
        "transform/logs/dbt.log",
        "transform/dbt_packages/x/y.sql",
        "transform/dbt_packages/x/target/run.sql",
        "transform/.adops/s",
        "transform/macros/__pycache__/m.cpython-313.pyc",
    ]:
        write(tmp_path, relative)

    assert list(read_project_tree(tmp_path, "transform")) == [
        "dbt_project.yml",
        "models/a.sql",
        "models/logs_daily.sql",
        "models/target_customers.sql",
    ]


def test_project_tree_keys_are_relative_posix_paths_with_their_bytes(tmp_path):
    write(tmp_path, "transform/models/staging/b.sql", b"select 2")
    write(tmp_path, "transform/models/a.sql", b"select 1")

    tree = read_project_tree(tmp_path, "transform")

    assert tree == {"models/a.sql": b"select 1", "models/staging/b.sql": b"select 2"}
    assert all(not key.startswith("/") and "\\" not in key for key in tree)
    assert list(tree) == sorted(tree)


def test_a_missing_project_folder_reads_as_empty(tmp_path):
    assert read_project_tree(tmp_path, "missing") == {}


def test_a_dbt_run_does_not_change_a_transform_fingerprint(tmp_path):
    write(tmp_path, "transform/models/a.sql", b"select 1")
    step = TransformStep.model_validate(
        {"type": "transform", "name": "transform", "project": "transform"}
    )
    files = ProjectTree(tmp_path)

    before = step_fingerprint(canonical_step_json(step), files.read_tree("transform"))
    write(tmp_path, "transform/target/manifest.json", b"{}")
    write(tmp_path, "transform/logs/dbt.log", b"ran")
    after = step_fingerprint(canonical_step_json(step), files.read_tree("transform"))
    write(tmp_path, "transform/models/a.sql", b"select 2")
    edited = step_fingerprint(canonical_step_json(step), files.read_tree("transform"))

    assert before == after
    assert edited != before


def test_project_tree_implements_the_project_files_port(tmp_path):
    assert isinstance(ProjectTree(tmp_path), ProjectFiles)


def test_a_file_path_reads_only_that_file_keyed_by_its_name(tmp_path):
    write(tmp_path, "connectors/api.yaml", b"version: 1")
    write(tmp_path, "connectors/notes.md")

    assert read_project_tree(tmp_path, "connectors/api.yaml") == {"api.yaml": b"version: 1"}


FAKER_STEPS = load_pipeline(
    "name: shop\nsteps:\n  - name: people\n    source: faker\n    tables:\n"
    "      - {name: users, mode: full_refresh, primary_key: id}\n"
).steps


def manifest_fingerprint(root: Path, manifest: str) -> str:
    source = CommunitySourceConnection.model_validate(
        {"type": "airbyte", "manifest": manifest, "version": "6.48.0"}
    )
    [(_, fingerprint)] = current_fingerprints(
        FAKER_STEPS, ProjectTree(root), BUILTIN_RULES, {"faker": source}
    )
    return fingerprint


def test_a_file_beside_the_manifest_does_not_change_the_fingerprint(tmp_path):
    write(tmp_path, "connectors/api.yaml", b"version: 1")
    write(tmp_path, "connectors/notes.md", b"first")
    before = manifest_fingerprint(tmp_path, "connectors/api.yaml")

    write(tmp_path, "connectors/notes.md", b"second")
    unchanged = manifest_fingerprint(tmp_path, "connectors/api.yaml")
    write(tmp_path, "connectors/api.yaml", b"version: 2")

    assert unchanged == before
    assert manifest_fingerprint(tmp_path, "connectors/api.yaml") != before


def test_a_root_level_manifest_leaves_the_other_project_files_out(tmp_path):
    write(tmp_path, "api.yaml", b"version: 1")
    write(tmp_path, "adops.yaml", b"environments: {}")
    before = manifest_fingerprint(tmp_path, "api.yaml")

    write(tmp_path, "warehouse.duckdb", b"a large Warehouse file")
    write(tmp_path, "adops.yaml", b"environments: {dev: {}}")

    assert manifest_fingerprint(tmp_path, "api.yaml") == before
