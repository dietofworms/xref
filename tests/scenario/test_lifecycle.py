"""The happy path end to end: B publishes, A syncs, builds and reports usage."""

from __future__ import annotations

from tests.scenario.harness import CONSUMER, PRODUCER, Scenario


def test_baseline_mesh(scenario: Scenario) -> None:
    scenario.full_cycle()

    published = scenario.published()
    assert sorted({m["name"] for m in published["models"]}) == [
        "customer_tiers",
        "dim_customers",
        "fct_orders",
        "orders_daily",
    ]

    manifest = scenario.manifest(CONSUMER)
    assert set(manifest["parent_map"]["model.marketing.customer_segments"]) == {
        f"model.{PRODUCER}.dim_customers",
        f"model.{PRODUCER}.fct_orders",
    }
    assert scenario.query("select count(*) from marketing.customer_segments") == [(5,)]
    assert scenario.query("select count(*) from marketing.daily_revenue") != [(0,)]
    # Stubs create nothing in the consumer's schema.
    assert scenario.query(
        "select count(*) from information_schema.tables where table_schema = 'marketing' "
        "and table_name in ('dim_customers', 'fct_orders', 'orders_daily')"
    ) == [(0,)]

    usage = scenario.usage()
    used = {(m["name"], m["version"]) for m in usage["models"]}
    assert used == {
        ("dim_customers", None),
        ("fct_orders", None),
        ("orders_daily", None),
        ("customer_tiers", 1),
        ("customer_tiers", 2),
    }

    impact = scenario.xref(PRODUCER, "impact", "dim_customers", "--store", str(scenario.store))
    assert "dim_customers <- exposure.marketing.churn_dashboard" in impact.output
    assert "dim_customers <- model.marketing.customer_segments" in impact.output

    clean = scenario.xref(PRODUCER, "diff", "--store", str(scenario.store))
    assert "No changes to public models." in clean.output
