"""Mesh shapes beyond one producer and one consumer: chains, fan-in, fan-out,
and a producer and consumer in separate DuckDB files."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

from tests.scenario.harness import CONSUMER, PRODUCER, Scenario

THIRD = "campaigns"
FINANCE = "finance"


def _store(scenario: Scenario) -> str:
    return str(scenario.store)


def _chain(scenario: Scenario) -> None:
    """core_platform -> marketing -> campaigns, each publishing after its build."""
    scenario.add_project(THIRD)
    scenario.configure(THIRD, [CONSUMER])
    scenario.full_cycle()
    scenario.sync_and_build(THIRD)
    scenario.xref(THIRD, "publish")


def test_chain_middle_project_publishes_manifest_and_usage(scenario: Scenario) -> None:
    scenario.build_and_publish()
    scenario.sync_and_build()
    result = scenario.xref(CONSUMER, "publish")

    # One `xref publish` in marketing writes both its own manifest and its usage of core_platform.
    assert "Published 1 public model(s) from marketing (prod)" in result.output
    assert "Recorded use of 5 model(s) from core_platform (prod)" in result.output
    assert [m["name"] for m in scenario.published(CONSUMER)["models"]] == ["customer_segments"]
    assert scenario.published(CONSUMER)["models"][0]["relation_name"] == (
        '"warehouse"."marketing"."customer_segments"'
    )
    assert scenario.usage()["consumer"] == CONSUMER


def test_chain_lineage_impact_and_diff_per_hop(scenario: Scenario) -> None:
    _chain(scenario)

    # Lineage: campaigns sees marketing's model, not core_platform's; the hop is one level.
    parents = scenario.manifest(THIRD)["parent_map"]["model.campaigns.campaign_targets"]
    assert parents == ["model.marketing.customer_segments"]
    assert scenario.query("select count(*) from campaigns.campaign_targets") == [(1,)]
    # campaigns never synced core_platform, so it has no stub for it.
    assert not (scenario.projects[THIRD] / ".xref" / PRODUCER).exists()

    # Impact, hop 1: core_platform -> marketing only. campaigns is not a direct consumer.
    impact_b = scenario.xref(PRODUCER, "impact", "--store", _store(scenario)).output
    assert "marketing (prod" in impact_b
    assert "campaigns" not in impact_b
    # Impact, hop 2: marketing -> campaigns, asked from inside marketing.
    impact_a = scenario.xref(CONSUMER, "impact", "customer_segments").output
    assert "customer_segments <- model.campaigns.campaign_targets" in impact_a
    assert "1 consumer project(s) use marketing.customer_segments (prod)." in impact_a
    # ...and from anywhere with --project.
    impact_any = scenario.xref(
        PRODUCER, "impact", "--project", CONSUMER, "--store", _store(scenario)
    ).output
    assert "model.campaigns.campaign_targets" in impact_any

    # campaigns is a pure consumer: no manifest of its own.
    assert not (scenario.store / THIRD).exists()
    assert scenario.usage(CONSUMER, THIRD)["models"][0]["name"] == "customer_segments"

    # Diff in the middle project: dropping a column campaigns uses is breaking for campaigns.
    clean = scenario.xref(CONSUMER, "diff")
    assert "No changes to public models." in clean.output
    scenario.edit(
        CONSUMER,
        "models/_models.yml",
        "      - name: segment\n        data_type: varchar\n",
        "",
    )
    scenario.edit(
        CONSUMER, "models/customer_segments.sql", "    end as segment\n", "    end as seg\n"
    )
    scenario.dbt(CONSUMER, "parse")
    breaking = scenario.xref(CONSUMER, "diff", code=1).output
    assert "customer_segments: column segment removed" in breaking
    assert "used by campaigns (prod): model.campaigns.campaign_targets" in breaking
    # A change in marketing's own public model is not a change for core_platform.
    assert (
        "No changes to public models."
        in scenario.xref(PRODUCER, "diff", "--store", _store(scenario)).output
    )


def test_fan_in_consumer_with_two_upstreams(scenario: Scenario) -> None:
    scenario.add_project(THIRD)
    scenario.configure(THIRD, [CONSUMER, PRODUCER])
    scenario.write(
        THIRD,
        "models/target_orders.sql",
        "select t.customer_id, o.order_id\n"
        "from {{ ref('campaign_targets') }} as t\n"
        "join {{ ref('core_platform', 'fct_orders') }} as o using (customer_id)\n",
    )
    scenario.full_cycle()
    scenario.sync_and_build(THIRD)
    result = scenario.xref(THIRD, "publish")

    assert "Recorded use of 1 model(s) from marketing (prod)" in result.output
    assert "Recorded use of 1 model(s) from core_platform (prod)" in result.output
    packages = (scenario.projects[THIRD] / "packages.yml").read_text()
    assert "- local: .xref/marketing" in packages
    assert "- local: .xref/core_platform" in packages

    parent_map = scenario.manifest(THIRD)["parent_map"]
    assert parent_map["model.campaigns.target_orders"] == [
        "model.campaigns.campaign_targets",
        "model.core_platform.fct_orders",
    ]
    assert scenario.query("select count(*) from campaigns.target_orders") == [(2,)]

    # Each upstream gets only its own models in the report.
    assert [m["name"] for m in scenario.usage(PRODUCER, THIRD)["models"]] == ["fct_orders"]
    assert [m["name"] for m in scenario.usage(CONSUMER, THIRD)["models"]] == ["customer_segments"]

    # core_platform now has two consumers of fct_orders: marketing directly, campaigns too.
    impact = scenario.xref(PRODUCER, "impact", "fct_orders", "--store", _store(scenario)).output
    assert "fct_orders <- model.campaigns.target_orders" in impact
    assert "fct_orders <- model.marketing.customer_segments" in impact
    assert "2 consumer project(s)" in impact


def test_fan_out_two_consumers_of_one_producer(scenario: Scenario) -> None:
    scenario.add_project(FINANCE)
    scenario.configure(FINANCE, [PRODUCER])
    scenario.full_cycle()
    scenario.sync_and_build(FINANCE)
    scenario.xref(FINANCE, "publish")

    assert scenario.query("select count(*) from finance.revenue_by_customer") == [(3,)]

    impact = scenario.xref(PRODUCER, "impact", "dim_customers", "--store", _store(scenario)).output
    assert "finance (prod" in impact
    assert "marketing (prod" in impact
    assert "dim_customers <- model.finance.revenue_by_customer" in impact
    assert "2 consumer project(s) use core_platform.dim_customers (prod)." in impact
    # orders_daily is used by marketing only.
    only = scenario.xref(PRODUCER, "impact", "orders_daily", "--store", _store(scenario)).output
    assert "1 consumer project(s)" in only
    assert "finance" not in only

    # A breaking change in core_platform names both consumers.
    scenario.edit(
        PRODUCER,
        "models/marts/_marts.yml",
        "      - name: is_completed\n        data_type: boolean\n",
        "",
    )
    scenario.dbt(PRODUCER, "parse")
    out = scenario.xref(PRODUCER, "diff", "--store", _store(scenario), code=1).output
    assert "fct_orders: column is_completed removed" in out
    assert "used by finance (prod): model.finance.revenue_by_customer" in out
    assert "used by marketing (prod): model.marketing.customer_segments" in out


def _write_profile(scenario: Scenario, project: str, body: str) -> None:
    scenario.write(
        project, "profiles.yml", f"{project}:\n  target: prod\n  outputs:\n    prod:\n{body}"
    )


def test_separate_warehouses_with_attach(scenario: Scenario, tmp_path: Path) -> None:
    """Producer and consumer in different DuckDB files. The consumer's profile ATTACHes
    the producer's file under the database name the producer's relations carry.

    The dbt v2 DuckDB adapter accepts `attach:` (path, alias, type, read_only), the same
    shape as dbt-duckdb 1.x, and runs `ATTACH IF NOT EXISTS` on connect.
    """
    producer_db = tmp_path / "core_wh.duckdb"
    consumer_db = tmp_path / "mkt.duckdb"
    _write_profile(
        scenario,
        PRODUCER,
        f"      type: duckdb\n      path: '{producer_db}'\n      schema: core\n      threads: 1\n",
    )
    _write_profile(
        scenario,
        CONSUMER,
        f"      type: duckdb\n      path: '{consumer_db}'\n      schema: marketing\n      threads: 1\n"
        f"      attach:\n        - path: '{producer_db}'\n          alias: core_wh\n          read_only: true\n",
    )

    scenario.build_and_publish()
    # The producer's relations are qualified with its database name, from its file name.
    assert scenario.published()["models"][0]["relation_name"].startswith('"core_wh"."core".')

    scenario.sync_and_build()
    scenario.xref(CONSUMER, "publish")

    with duckdb.connect(str(consumer_db), read_only=True) as db:
        assert db.sql("select count(*) from marketing.customer_segments").fetchall() == [(5,)]
        # Nothing of the producer's was copied into the consumer's file.
        assert db.sql(
            "select count(*) from information_schema.tables where table_catalog = 'mkt' "
            "and table_schema <> 'marketing'"
        ).fetchall() == [(0,)]
    with duckdb.connect(str(producer_db), read_only=True) as db:
        assert db.sql(
            "select count(*) from information_schema.schemata where schema_name = 'marketing'"
        ).fetchall() == [(0,)]
    compiled = (
        scenario.consumer / "target" / "compiled" / CONSUMER / "models" / "customer_segments.sql"
    ).read_text()
    assert 'select * from "core_wh"."core"."dim_customers"' in compiled


def test_separate_warehouses_without_attach_fail_in_the_warehouse(
    scenario: Scenario, tmp_path: Path
) -> None:
    """Without ATTACH, nothing catches the missing database before the warehouse does:
    sync, deps and compile pass, and build fails on the first stub query."""
    producer_db = tmp_path / "core_wh.duckdb"
    _write_profile(
        scenario,
        PRODUCER,
        f"      type: duckdb\n      path: '{producer_db}'\n      schema: core\n      threads: 1\n",
    )
    _write_profile(
        scenario,
        CONSUMER,
        f"      type: duckdb\n      path: '{tmp_path / 'mkt.duckdb'}'\n      schema: marketing\n      threads: 1\n",
    )
    scenario.build_and_publish()
    scenario.xref(CONSUMER, "sync")
    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "compile")
    failed = scenario.dbt(CONSUMER, "build", ok=False)
    assert "core_wh" in failed.stdout + failed.stderr
    results = json.loads((scenario.consumer / "target" / "run_results.json").read_text())
    statuses = {r["unique_id"]: r["status"] for r in results["results"]}
    assert statuses["model.marketing.customer_segments"] == "error"


def _two_dim_customers(scenario: Scenario) -> None:
    """marketing and core_platform both publish a `dim_customers`; campaigns reads both."""
    scenario.write(CONSUMER, "models/dim_customers.sql", "select 7 as customer_id\n")
    scenario.write(
        CONSUMER,
        "models/_more.yml",
        "models:\n  - name: dim_customers\n    config: {access: public}\n",
    )
    scenario.add_project(THIRD)
    scenario.configure(THIRD, [CONSUMER, PRODUCER])
    scenario.write(
        THIRD,
        "models/both_dims.sql",
        "select 'marketing' as source, customer_id from {{ ref('marketing', 'dim_customers') }}\n"
        "union all\n"
        "select 'core', customer_id from {{ ref('core_platform', 'dim_customers') }}\n",
    )
    scenario.full_cycle()
    scenario.sync_and_build(THIRD)
    scenario.xref(THIRD, "publish")


def test_fan_in_upstreams_with_the_same_model_name(scenario: Scenario) -> None:
    """Two-argument refs give the right lineage and usage, and a one-argument ref
    to the shared name is a dbt error."""
    _two_dim_customers(scenario)
    assert scenario.manifest(THIRD)["parent_map"]["model.campaigns.both_dims"] == [
        "model.core_platform.dim_customers",
        "model.marketing.dim_customers",
    ]
    assert sorted(m["name"] for m in scenario.usage(CONSUMER, THIRD)["models"]) == [
        "customer_segments",
        "dim_customers",
    ]
    assert [m["name"] for m in scenario.usage(PRODUCER, THIRD)["models"]] == ["dim_customers"]

    scenario.write(THIRD, "models/ambiguous.sql", "select * from {{ ref('dim_customers') }}\n")
    failed = scenario.dbt(THIRD, "parse", ok=False)
    assert "Found ambiguous ref('dim_customers') pointing to multiple nodes" in failed.stderr


def test_same_named_stubs_in_one_query_read_their_own_relations(scenario: Scenario) -> None:
    """dbt names ephemeral CTEs `__dbt__cte__<alias>` without the package, so two
    same-named stubs in one query used to share a CTE and both read core_platform's
    table. Stubs now carry a project-prefixed alias."""
    _two_dim_customers(scenario)
    compiled = (
        scenario.projects[THIRD] / "target" / "compiled" / THIRD / "models" / "both_dims.sql"
    ).read_text()
    assert "__dbt__cte__marketing__dim_customers_32f50024" in compiled
    assert "__dbt__cte__core_platform__dim_customers_cea6218a" in compiled
    assert scenario.query(
        "select source, count(*) from campaigns.both_dims group by source order by source"
    ) == [("core", 5), ("marketing", 1)]
