from pathlib import Path

import pytest

from adops.domain.pipeline import Pipeline
from adops.domain.pipeline_dependency import (
    RunGroup,
    dbt_source_reads,
    first_transform_index,
    run_all_order,
    synced_tables,
)

REPO = Path(__file__).resolve().parents[3]


def pipeline(name: str, *steps: dict) -> Pipeline:
    return Pipeline.model_validate({"name": name, "steps": list(steps)})


def sync(source: str, *tables: str, name: str = "sync") -> dict:
    return {
        "name": name,
        "source": source,
        "tables": [
            {"name": table, "mode": "full_refresh", "primary_key": "id"} for table in tables
        ],
    }


def transform(project: str = "dbt", name: str = "transform") -> dict:
    return {"name": name, "type": "transform", "project": project}


def sources_yml(text: str) -> dict[str, bytes]:
    return {"models/sources.yml": text.encode()}


def test_synced_tables_lists_each_source_table_pair_of_the_sync_steps():
    p = pipeline("p", sync("shop", "orders", "customers"), sync("crm", "leads", name="s2"))

    assert synced_tables(p) == {("shop", "orders"), ("shop", "customers"), ("crm", "leads")}


def test_first_transform_index_finds_the_first_transform_or_none():
    assert first_transform_index(pipeline("p", sync("shop", "a"), transform())) == 1
    assert first_transform_index(pipeline("p", sync("shop", "a"))) is None


@pytest.mark.parametrize(
    "schema",
    [
        "\"{{ var('adops_raw_schema_shop') }}\"",
        "\"{{ var('adops_raw_schema_shop', 'raw_shop') }}\"",
        "'{{ var(\"adops_raw_schema_shop\") }}'",
        "\"{{ var( 'adops_raw_schema_shop' , 'raw_shop' ) }}\"",
    ],
)
def test_a_jinja_var_schema_maps_to_its_source(schema):
    files = sources_yml(
        f"sources:\n  - name: anything\n    schema: {schema}\n    tables:\n      - name: orders\n"
    )

    assert dbt_source_reads(files) == {("shop", "orders")}


def test_a_literal_raw_schema_maps_to_its_source():
    files = sources_yml("sources:\n  - name: s\n    schema: raw_app_db\n    tables: [{name: a}]\n")

    assert dbt_source_reads(files) == {("app_db", "a")}


def test_without_a_schema_key_the_dbt_source_name_is_the_schema():
    files = sources_yml("sources:\n  - name: raw_shop\n    tables: [{name: orders}]\n")

    assert dbt_source_reads(files) == {("shop", "orders")}


def test_identifier_wins_over_name_and_tables_are_lower_cased():
    files = sources_yml(
        "sources:\n  - name: raw_shop\n    tables:\n"
        "      - {name: shop_events, identifier: Events}\n      - {name: Orders}\n"
    )

    assert dbt_source_reads(files) == {("shop", "events"), ("shop", "orders")}


@pytest.mark.parametrize(
    "schema", ["analytics", "my_raw_shop", "raw_", "\"{{ var('other_var') }}\"", "42"]
)
def test_a_schema_that_names_no_adops_raw_schema_is_ignored(schema):
    files = sources_yml(f"sources:\n  - name: s\n    schema: {schema}\n    tables: [{{name: a}}]\n")

    assert dbt_source_reads(files) == set()


@pytest.mark.parametrize(
    "files",
    [
        {"target/manifest.yml": b"sources: [{name: raw_shop, tables: [{name: a}]}]"},
        {"dbt_packages/x/models/s.yml": b"sources: [{name: raw_shop, tables: [{name: a}]}]"},
        {"logs/s.yaml": b"sources: [{name: raw_shop, tables: [{name: a}]}]"},
        {"models/s.sql": b"sources: [{name: raw_shop, tables: [{name: a}]}]"},
        {"models/empty.yml": b""},
        {"models/list.yml": b"- just a list"},
        {"dbt_project.yml": b"name: x\nversion: '1.0'\n"},
        {"models/broken.yml": b"sources: [unclosed"},
        {"models/s.yml": b"sources: {name: raw_shop}"},
        {"models/s.yml": b"sources: [just_a_string]"},
        {"models/s.yml": b"sources: [{name: raw_shop}]"},
        {"models/s.yml": b"sources: [{name: raw_shop, tables: orders}]"},
        {"models/s.yml": b"sources: [{name: raw_shop, tables: [orders, {name: 7}, {}]}]"},
    ],
)
def test_files_that_declare_no_readable_source_contribute_nothing(files):
    assert dbt_source_reads(files) == set()


def test_the_shipped_demo_sources_file_maps_to_the_demo_sync_tables():
    path = REPO / "src/adops/templates/demo/dbt/models/sources.yml"

    reads = dbt_source_reads({"models/sources.yml": path.read_bytes()})

    assert reads == {("shop", "customers"), ("shop", "orders")}


def test_the_soak_sources_file_maps_to_the_soak_sync_tables():
    path = REPO / "scripts/soak/project/dbt/models/sources.yml"

    reads = dbt_source_reads({"models/sources.yml": path.read_bytes()})

    assert reads == {("shop", "customers"), ("shop", "orders"), ("shop", "events")}


def test_a_dependency_beats_name_order():
    pipelines = {
        "a_report": pipeline("a_report", transform("report_dbt")),
        "z_load": pipeline("z_load", sync("shop", "orders")),
    }

    order = run_all_order(pipelines, {"report_dbt": {("shop", "orders")}})

    assert order == (RunGroup(("z_load",), False), RunGroup(("a_report",), False))


def test_independent_pipelines_keep_name_order():
    pipelines = {stem: pipeline(stem, sync(stem, "t")) for stem in ("c", "a", "b")}

    order = run_all_order(pipelines, {})

    assert order == tuple(RunGroup((stem,), False) for stem in ("a", "b", "c"))


def test_the_soak_pipelines_sharing_one_dbt_project_form_one_loads_first_group():
    pipelines = {
        "shop_sync": pipeline("shop_sync", sync("shop", "customers", "orders"), transform()),
        "events_sync": pipeline("events_sync", sync("shop", "events"), transform()),
    }
    reads = {"dbt": {("shop", "customers"), ("shop", "orders"), ("shop", "events")}}

    assert run_all_order(pipelines, reads) == (RunGroup(("events_sync", "shop_sync"), True),)


def test_a_three_member_cycle_is_one_group_and_its_dependent_runs_after_it():
    pipelines = {
        "a": pipeline("a", sync("s", "ta"), transform("pa")),
        "b": pipeline("b", sync("s", "tb"), transform("pb")),
        "c": pipeline("c", sync("s", "tc"), transform("pc")),
        "0_report": pipeline("r", transform("pr")),
        "zz_alone": pipeline("zz_alone", sync("s", "tz")),
    }
    reads = {
        "pa": {("s", "tb")},
        "pb": {("s", "tc")},
        "pc": {("s", "ta")},
        "pr": {("s", "ta")},
    }

    assert run_all_order(pipelines, reads) == (
        RunGroup(("a", "b", "c"), True),
        RunGroup(("0_report",), False),
        RunGroup(("zz_alone",), False),
    )


def test_the_plain_starter_transform_runs_after_the_sync_it_reads():
    sources = REPO / "src/adops/templates/plain/dbt/models/sources.yml.example"
    pipelines = {
        "starter": pipeline("starter", transform()),
        "app_db_sync": pipeline("app_db_sync", sync("app_db", "customers", "orders"), transform()),
    }
    reads = {"dbt": dbt_source_reads({"models/sources.yml": sources.read_bytes()})}

    assert run_all_order(pipelines, reads) == (
        RunGroup(("app_db_sync",), False),
        RunGroup(("starter",), False),
    )


def test_groups_hold_file_stems_not_pipeline_names():
    pipelines = {
        "loader_file": pipeline("loader", sync("shop", "orders")),
        "a_report_file": pipeline("report", transform()),
    }

    order = run_all_order(pipelines, {"dbt": {("shop", "orders")}})

    assert order == (RunGroup(("loader_file",), False), RunGroup(("a_report_file",), False))


def test_a_self_read_an_unowned_source_and_a_pipeline_without_transform_add_no_dependency():
    pipelines = {
        "a": pipeline("a", sync("shop", "Orders"), transform()),
        "b": pipeline("b", sync("crm", "leads")),
        "c": pipeline("c", transform("unknown_project")),
    }
    reads = {"dbt": {("shop", "orders"), ("billing", "invoices")}}

    assert run_all_order(pipelines, reads) == (
        RunGroup(("a",), False),
        RunGroup(("b",), False),
        RunGroup(("c",), False),
    )


def test_a_dependency_reached_through_an_already_finished_component_is_not_a_cycle():
    pipelines = {
        "a": pipeline("a", transform("pa")),
        "b": pipeline("b", transform("pb")),
        "z": pipeline("z", sync("s", "t")),
    }
    reads = {"pa": {("s", "t")}, "pb": {("s", "t")}}

    assert run_all_order(pipelines, reads) == (
        RunGroup(("z",), False),
        RunGroup(("a",), False),
        RunGroup(("b",), False),
    )
