"""Awkward dbt projects end to end: odd names, materializations, descriptions and
versions; name collisions; what stubs leave out; and a producer with hundreds of
public models."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import pytest

from tests.scenario.harness import CONSUMER, PRODUCER, Scenario

ODD = "oddities"
ODD_CONSUMER = "oddities_consumer"


def _odd_mesh(scenario: Scenario) -> str:
    """Build and publish oddities, then sync and build its consumer. Returns publish output."""
    scenario.add_project(ODD)
    scenario.add_project(ODD_CONSUMER)
    scenario.configure(ODD_CONSUMER, [ODD])
    published = scenario.build_and_publish(ODD).output
    scenario.sync_and_build(ODD_CONSUMER)
    scenario.xref(ODD_CONSUMER, "publish")
    return published


def _relations(scenario: Scenario) -> dict[tuple[str, Any], str]:
    return {
        (m["name"], m["version"]): m["relation_name"] for m in scenario.published(ODD)["models"]
    }


def test_awkward_public_models(scenario: Scenario) -> None:
    output = _odd_mesh(scenario)

    # A public ephemeral model has no relation: publish warns and skips it.
    assert "model.oddities.eph is public but has no relation (ephemeral?)" in output
    relations = _relations(scenario)
    assert ("eph", None) not in relations
    # A disabled public model is not in the manifest's nodes at all, so it is skipped silently.
    assert ("switched_off", None) not in relations
    assert "switched_off" not in output

    # Custom alias and schema: the relation follows generate_schema_name (<target>_<custom>).
    assert relations[("aliased", None)] == '"warehouse"."oddities_custom"."renamed_relation"'
    # Mixed case, reserved words and dbt keywords are quoted in the relation name.
    assert relations[("MixedCase", None)] == '"warehouse"."oddities"."MixedCase"'
    assert relations[("order", None)] == '"warehouse"."oddities"."order"'
    assert relations[("ref", None)] == '"warehouse"."oddities"."ref"'
    # dbt writes float and string versions as strings, and `1.5` and `1.50` are different
    # versions; the relation replaces the dot.
    assert relations[("fv", "1.5")] == '"warehouse"."oddities"."fv_v1_5"'
    assert relations[("fv", "1.50")] == '"warehouse"."oddities"."fv_v1_50"'
    assert relations[("fv", 2)] == '"warehouse"."oddities"."fv_v2"'
    assert relations[("sv", "beta")] == '"warehouse"."oddities"."sv_vbeta"'

    stubs = scenario.projects[ODD_CONSUMER] / ".xref" / ODD / "models"
    assert {p.name for p in stubs.glob("*.sql")} >= {
        "ref.sql",
        "config.sql",
        "order.sql",
        "MixedCase.sql",
        "fv_v1.5.sql",
        "fv_v1.50.sql",
        "sv_vbeta.sql",
    }

    # Every stub resolved and every query ran against the producer's relations.
    counts = dict(scenario.query("select source, n from oddities_consumer.uses_oddities"))
    assert counts == {
        "aliased": 1,
        "MixedCase": 1,
        "order": 1,
        "ref": 1,
        "config": 1,
        "undocumented": 1,
        "a_view": 1,
        "events": 2,
        "fancy_docs": 1,
    }
    assert scenario.query(
        'select "Id", "select", "Order Total" from oddities_consumer.quoted_columns'
    ) == [(1, "x", 2)]
    assert dict(scenario.query("select which, label from oddities_consumer.versions")) == {
        "fv latest": "two",
        "fv 1.5": "one point five",
        "fv 1.50": "one point fifty",
        "sv latest": "gamma",
        "sv beta": "beta",
    }

    # Braces survive as literal text, and unicode is kept, through publish, stub YAML and parse.
    node = scenario.manifest(ODD_CONSUMER)["nodes"]["model.oddities.fancy_docs"]
    assert node["description"] == (
        "Literal {{ not_jinja }}, {% if %} and {# comment #} braces { } plus unicode: Café — 顧客 🚀"
    )
    assert node["columns"]["id"]["description"] == "Column with {{ braces }} and ünïcödé"
    # The undocumented model has a stub with no columns.
    assert scenario.manifest(ODD_CONSUMER)["nodes"]["model.oddities.undocumented"]["columns"] == {}

    # Usage keeps 1.5 and 1.50 apart and knows which refs are pinned.
    used = {
        (m["name"], m["version"]): [u["pinned"] for u in m["used_by"]]
        for m in scenario.usage(ODD, ODD_CONSUMER)["models"]
    }
    assert used[("fv", "1.5")] == [True]
    assert used[("fv", "1.50")] == [True]
    assert used[("fv", 2)] == [False]
    assert used[("sv", "beta")] == [True]
    assert used[("sv", "gamma")] == [False]


def test_removing_a_string_pinned_version_is_breaking(scenario: Scenario) -> None:
    _odd_mesh(scenario)
    scenario.edit(
        ODD, "models/_models.yml", '      - v: "1.50"  # a different version from 1.5 to dbt\n', ""
    )
    scenario.remove(ODD, "models/fv_v1.50.sql")
    scenario.dbt(ODD, "parse")
    out = scenario.xref(ODD, "diff", "--store", str(scenario.store), code=1).output
    assert "fv (v1.50, pinned refs): version removed" in out
    assert "used by oddities_consumer (prod): model.oddities_consumer.versions" in out
    # v1.5 is untouched, so it is not reported.
    assert "v1.5," not in out


def test_undocumented_model_changes_are_invisible_to_diff(scenario: Scenario) -> None:
    """Column checks need YAML columns: dropping a column the consumer may use goes unseen."""
    _odd_mesh(scenario)
    scenario.edit(ODD, "models/undocumented.sql", ", 'a' as label", "")
    scenario.dbt(ODD, "parse")
    assert (
        "No changes to public models."
        in scenario.xref(ODD, "diff", "--store", str(scenario.store)).output
    )


def test_incremental_and_view_rebuild_without_changes(scenario: Scenario) -> None:
    _odd_mesh(scenario)
    # Second producer run: the incremental model runs incrementally; nothing changes for consumers.
    again = scenario.build_and_publish(ODD).output
    assert "Warning: breaking" not in again
    assert (
        "No changes to public models."
        in scenario.xref(ODD, "diff", "--store", str(scenario.store)).output
    )
    scenario.sync_and_build(ODD_CONSUMER)
    assert (
        dict(scenario.query("select source, n from oddities_consumer.uses_oddities"))["events"] == 2
    )


@pytest.mark.parametrize("model", ["eph", "switched_off"])
def test_ref_to_unpublished_public_model_fails_at_parse(scenario: Scenario, model: str) -> None:
    _odd_mesh(scenario)
    scenario.write(
        ODD_CONSUMER, "models/bad.sql", f"select * from {{{{ ref('oddities', '{model}') }}}}\n"
    )
    failed = scenario.dbt(ODD_CONSUMER, "parse", ok=False)
    assert f"Ref '{model}' not found" in failed.stdout + failed.stderr


def test_custom_generate_schema_name(scenario: Scenario) -> None:
    """A producer macro that uses the custom schema verbatim: the stub follows the relation."""
    scenario.add_project(ODD)
    scenario.write(
        ODD,
        "macros/generate_schema_name.sql",
        "{% macro generate_schema_name(custom_schema_name, node) -%}\n"
        "{{ custom_schema_name if custom_schema_name else target.schema }}\n"
        "{%- endmacro %}\n",
    )
    scenario.add_project(ODD_CONSUMER)
    scenario.configure(ODD_CONSUMER, [ODD])
    scenario.build_and_publish(ODD)
    assert _relations(scenario)[("aliased", None)] == '"warehouse"."custom"."renamed_relation"'
    scenario.sync_and_build(ODD_CONSUMER)
    assert (
        dict(scenario.query("select source, n from oddities_consumer.uses_oddities"))["aliased"]
        == 1
    )


# --- name collisions ------------------------------------------------------


def test_consumer_model_named_like_an_upstream_model(scenario: Scenario) -> None:
    """marketing has its own dim_customers. One-argument refs resolve to marketing's
    own model; two-argument refs to the stub. Both coexist in one build."""
    scenario.write(CONSUMER, "models/dim_customers.sql", "select 42 as customer_id\n")
    scenario.write(
        CONSUMER,
        "models/both.sql",
        "select 'own' as which, customer_id from {{ ref('dim_customers') }}\n"
        "union all\n"
        "select 'upstream', customer_id from {{ ref('core_platform', 'dim_customers') }}\n",
    )
    scenario.full_cycle()

    parents = scenario.manifest(CONSUMER)["parent_map"]["model.marketing.both"]
    assert parents == ["model.core_platform.dim_customers", "model.marketing.dim_customers"]
    rows = scenario.query(
        "select which, count(*) from marketing.both group by which order by which"
    )
    assert rows == [("own", 1), ("upstream", 5)]
    # The consumer's own model is a table in its schema; the stub is not.
    assert scenario.query("select customer_id from marketing.dim_customers") == [(42,)]
    # Usage only counts the upstream one.
    used_by = {
        u["unique_id"]
        for m in scenario.usage()["models"]
        if m["name"] == "dim_customers"
        for u in m["used_by"]
    }
    assert "model.marketing.both" in used_by
    assert "model.marketing.dim_customers" not in used_by


def test_one_argument_ref_to_an_upstream_model(scenario: Scenario) -> None:
    """dbt resolves `ref('fct_orders')` to the stub package when the consumer has no
    model of that name, so usage still records it (unpinned)."""
    scenario.write(
        CONSUMER, "models/loose.sql", "select count(*) as n from {{ ref('fct_orders') }}\n"
    )
    scenario.full_cycle()
    assert scenario.manifest(CONSUMER)["parent_map"]["model.marketing.loose"] == [
        "model.core_platform.fct_orders"
    ]
    assert scenario.query("select n from marketing.loose") == [(8,)]
    used = [m for m in scenario.usage()["models"] if m["name"] == "fct_orders"]
    assert {"unique_id": "model.marketing.loose", "pinned": False} in used[0]["used_by"]


def test_consumer_project_named_like_its_upstream(scenario: Scenario) -> None:
    scenario.build_and_publish()
    scenario.edit(CONSUMER, "dbt_project.yml", "name: marketing", "name: core_platform")
    result = scenario.xref(CONSUMER, "sync", code=1)
    assert "core_platform is this project's own name" in result.output
    assert not (scenario.consumer / ".xref").exists()


# --- what stubs leave out -------------------------------------------------


def test_stubs_carry_no_tests_and_build_as_no_op(scenario: Scenario) -> None:
    scenario.full_cycle()
    manifest = scenario.manifest(CONSUMER)
    # The producer's unique/not_null tests on dim_customers and fct_orders are not in the consumer.
    tests = [n for n in manifest["nodes"].values() if n["resource_type"] == "test"]
    assert tests == []
    stub_yaml = (scenario.consumer / ".xref" / PRODUCER / "models" / "_xref_models.yml").read_text()
    assert "data_tests" not in stub_yaml
    assert "contract" not in stub_yaml

    build = scenario.dbt(CONSUMER, "build").stdout
    assert "3 success | 5 no-op" in build
    results = json.loads((scenario.consumer / "target" / "run_results.json").read_text())
    statuses = {r["unique_id"]: r["status"] for r in results["results"]}
    stubs = {k: v for k, v in statuses.items() if k.startswith(f"model.{PRODUCER}.")}
    assert set(stubs) == {
        "model.core_platform.dim_customers",
        "model.core_platform.fct_orders",
        "model.core_platform.orders_daily",
        "model.core_platform.customer_tiers.v1",
        "model.core_platform.customer_tiers.v2",
    }
    # The console says no-op; run_results.json records the stubs as `skipped`.
    assert set(stubs.values()) == {"skipped"}
    assert not any(k.startswith("test.") for k in statuses)

    # Only marketing's own models are in its schema.
    tables = scenario.query(
        "select table_name from information_schema.tables where table_schema = 'marketing' "
        "order by table_name"
    )
    assert tables == [("customer_segments",), ("daily_revenue",), ("tier_migration",)]


# --- scale ----------------------------------------------------------------

BIG = "big_producer"
BIG_CONSUMER = "big_consumer"


def _big_mesh(scenario: Scenario, models: int, used: int = 5) -> dict[str, float]:
    """A producer with `models` public views and a consumer refing `used` of them.
    Returns seconds per step."""
    for name, schema in ((BIG, "big"), (BIG_CONSUMER, "big_consumer")):
        scenario.projects[name] = scenario.root / f"{name}_{models}"
        scenario.write(
            name,
            "dbt_project.yml",
            f"name: {name}\nversion: '1.0.0'\nprofile: {name}\nmodel-paths: ['models']\n"
            f"models:\n  {name}:\n    +materialized: view\n",
        )
        scenario.write(
            name,
            "profiles.yml",
            f"{name}:\n  target: prod\n  outputs:\n    prod:\n      type: duckdb\n"
            f"      path: \"{{{{ env_var('XREF_SCENARIO_DB') }}}}\"\n      schema: {schema}\n"
            "      threads: 8\n",
        )
    yaml = ["models:"]
    for i in range(models):
        scenario.write(BIG, f"models/m_{i:04d}.sql", f"select {i} as id, 'model {i}' as label\n")
        yaml += [
            f"  - name: m_{i:04d}",
            f"    description: Public model {i}.",
            "    config: {access: public}",
            "    columns:",
            "      - {name: id, data_type: integer, description: Key.}",
            "      - {name: label, data_type: varchar}",
        ]
    scenario.write(BIG, "models/_models.yml", "\n".join(yaml) + "\n")
    step = models // used
    union = "\nunion all\n".join(
        f"select id from {{{{ ref('{BIG}', 'm_{i:04d}') }}}}" for i in range(0, models, step)
    )
    scenario.write(BIG_CONSUMER, "models/sample.sql", union + "\n")
    scenario.configure(BIG_CONSUMER, [BIG])

    timings: dict[str, float] = {}

    def timed(label: str, run: Callable[[], object]) -> None:
        start = time.perf_counter()
        run()
        timings[label] = time.perf_counter() - start

    timed("producer build", lambda: scenario.dbt(BIG, "build"))
    timed("publish", lambda: scenario.xref(BIG, "publish", "--store", str(scenario.store)))
    timed("sync", lambda: scenario.xref(BIG_CONSUMER, "sync"))
    timed("deps", lambda: scenario.dbt(BIG_CONSUMER, "deps"))
    timed("parse", lambda: scenario.dbt(BIG_CONSUMER, "parse"))
    timed("build", lambda: scenario.dbt(BIG_CONSUMER, "build"))
    timed("usage publish", lambda: scenario.xref(BIG_CONSUMER, "publish"))
    timed("diff", lambda: scenario.xref(BIG, "diff", "--store", str(scenario.store)))
    return timings


def test_scale_hundreds_of_public_models(scenario: Scenario) -> None:
    small = _big_mesh(scenario, 30)
    large = _big_mesh(scenario, 300)
    report = "\n".join(
        f"  {label:15} {small[label]:6.2f}s (30)  {large[label]:6.2f}s (300)  x{large[label] / max(small[label], 1e-3):.1f}"
        for label in large
    )
    print(f"\nScale timings:\n{report}")

    assert len(scenario.published(BIG)["models"]) == 300
    stubs = list((scenario.projects[BIG_CONSUMER] / ".xref" / BIG / "models").glob("*.sql"))
    assert len(stubs) == 300
    assert scenario.query("select count(*) from big_consumer.sample") == [(5,)]
    usage = scenario.usage(BIG, BIG_CONSUMER)
    assert len(usage["models"]) == 5

    # xref's own steps stay fast and roughly linear (10x the models, well under 100x the time).
    for label in ("publish", "sync", "usage publish", "diff"):
        assert large[label] < 5, f"{label} took {large[label]:.2f}s for 300 models"
        assert large[label] < 30 * max(small[label], 0.05), f"{label} looks super-linear\n{report}"


def test_consumer_ephemeral_model_named_like_a_stub(scenario: Scenario) -> None:
    """A consumer's own ephemeral dim_customers and the stub in one query: the same
    CTE name collision as two upstreams, avoided by the stub's alias."""
    scenario.write(
        CONSUMER,
        "models/dim_customers.sql",
        "{{ config(materialized='ephemeral') }}\nselect 42 as customer_id\n",
    )
    scenario.write(
        CONSUMER,
        "models/both.sql",
        "select 'own' as which, customer_id from {{ ref('dim_customers') }}\n"
        "union all\n"
        "select 'upstream', customer_id from {{ ref('core_platform', 'dim_customers') }}\n",
    )
    scenario.full_cycle()
    rows = scenario.query(
        "select which, count(*) from marketing.both group by which order by which"
    )
    assert rows == [("own", 1), ("upstream", 5)]
