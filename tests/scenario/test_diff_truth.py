"""Is `xref diff` right? Each producer change is judged twice: by `xref diff`
against the published manifest, and by really publishing it and rebuilding the
consumer. Both outcomes are asserted.

Where the two legitimately disagree, the test says so. Usage is model-level, so
diff cannot know which columns a consumer selects, and some changes break or
spare a consumer for reasons diff does not model.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import duckdb
import pytest

from tests.scenario.harness import CONSUMER, PRODUCER, Scenario
from xref.cli import app

MARTS = "models/marts/_marts.yml"
SEGMENTS = "model.marketing.customer_segments"
CHURN = "exposure.marketing.churn_dashboard"
DAILY = "model.marketing.daily_revenue"
TIERS = "model.marketing.tier_migration"


@dataclass
class Verdict:
    """What `xref diff` said."""

    code: int
    output: str
    breaking: list[str] = field(default_factory=list[str])
    """Lines under `Breaking:`, without the indent."""
    used_by: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    """Breaking line -> consumer resource ids named under it."""
    other: list[str] = field(default_factory=list[str])
    build: str = ""
    """The consumer's `dbt build` output after publishing and resyncing."""


def run_diff(scenario: Scenario, *extra: str) -> Verdict:
    result = scenario.runner.invoke(
        app,
        ["diff", "--store", str(scenario.store), "--project-dir", str(scenario.producer), *extra],
    )
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    verdict = Verdict(code=result.exit_code, output=result.output)
    section: list[str] | None = None
    current = ""
    for line in result.output.splitlines():
        if line == "Breaking:":
            section = verdict.breaking
        elif line == "Other changes:":
            section = verdict.other
        elif line.startswith("    used by ") and section is verdict.breaking:
            consumer, _, ids = line.removeprefix("    used by ").partition(": ")
            assert consumer == f"{CONSUMER} (prod)", line
            verdict.used_by.setdefault(current, set()).update(ids.split(", "))
        elif line.startswith("  ") and section is not None:
            current = line.strip()
            section.append(current)
        else:
            section = None
    return verdict


def judge(scenario: Scenario, *, consumer_builds: bool, parse_only: bool = False) -> Verdict:
    """Build (or parse) the edited producer, diff it, then publish and rebuild the consumer."""
    scenario.dbt(PRODUCER, "parse" if parse_only else "build")
    verdict = run_diff(scenario)
    if parse_only:
        scenario.dbt(PRODUCER, "build")
    scenario.xref(PRODUCER, "publish", "--store", str(scenario.store))
    verdict.build = rebuild_consumer(scenario, ok=consumer_builds)
    return verdict


def rebuild_consumer(scenario: Scenario, *, ok: bool) -> str:
    scenario.xref(CONSUMER, "sync")
    scenario.dbt(CONSUMER, "deps")
    result = scenario.dbt(CONSUMER, "build", ok=ok)
    return result.stdout + result.stderr


def drop_column(scenario: Scenario, column: str) -> None:
    """Remove a column from dim_customers' SQL and its YAML (the contract is enforced)."""
    scenario.edit(PRODUCER, "models/marts/dim_customers.sql", f"    c.{column},\n", "")
    scenario.edit(PRODUCER, MARTS, f"      - name: {column}\n        data_type: varchar\n", "")


# --- columns ------------------------------------------------------------------


def test_remove_selected_column(scenario: Scenario) -> None:
    scenario.full_cycle()
    drop_column(scenario, "email")

    verdict = judge(scenario, consumer_builds=False)

    assert verdict.code == 1
    assert verdict.breaking == ["dim_customers: column email removed"]
    assert verdict.used_by == {"dim_customers: column email removed": {SEGMENTS, CHURN}}
    assert 'Values list "c" does not have a column named "email"' in verdict.build


def test_remove_unselected_column(scenario: Scenario) -> None:
    scenario.full_cycle()
    drop_column(scenario, "first_name")

    verdict = judge(scenario, consumer_builds=True)

    # Diff is model-level: it cannot know customer_segments never selects
    # first_name, so it flags the change and names every user of the model.
    # The consumer build passes. This false positive is documented behaviour.
    assert verdict.code == 1
    assert verdict.breaking == ["dim_customers: column first_name removed"]
    assert verdict.used_by == {"dim_customers: column first_name removed": {SEGMENTS, CHURN}}


def test_rename_column(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.edit(
        PRODUCER, "models/marts/dim_customers.sql", "    c.email,", "    c.email as email_address,"
    )
    scenario.edit(PRODUCER, MARTS, "      - name: email\n", "      - name: email_address\n")

    verdict = judge(scenario, consumer_builds=False)

    assert verdict.code == 1
    assert verdict.breaking == ["dim_customers: column email removed"]
    assert verdict.used_by["dim_customers: column email removed"] == {SEGMENTS, CHURN}
    assert "dim_customers: column email_address added" in verdict.other
    assert 'Values list "c" does not have a column named "email"' in verdict.build


def test_change_data_type(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.edit(
        PRODUCER,
        "models/marts/dim_customers.sql",
        "as decimal(12, 2)) as lifetime_value",
        "as varchar) as lifetime_value",
    )
    scenario.edit(PRODUCER, MARTS, "data_type: decimal(12, 2)", "data_type: varchar")

    verdict = judge(scenario, consumer_builds=False)

    line = "dim_customers: column lifetime_value type changed from decimal(12, 2) to varchar"
    assert verdict.code == 1
    assert verdict.breaking == [line]
    assert verdict.used_by == {line: {SEGMENTS, CHURN}}
    # customer_segments compares lifetime_value with a number.
    assert "Cannot compare values of type VARCHAR and type INTEGER_LITERAL" in verdict.build


def test_reformat_data_type_only(scenario: Scenario) -> None:
    """`decimal(12, 2)` to `decimal(12,2)` is the same type; nothing changes in the warehouse."""
    scenario.full_cycle()
    scenario.edit(PRODUCER, MARTS, "data_type: decimal(12, 2)", "data_type: decimal(12,2)")

    verdict = judge(scenario, consumer_builds=True)

    assert verdict.code == 0, verdict.output
    assert verdict.breaking == []


def test_add_column(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.edit(
        PRODUCER,
        "models/marts/dim_customers.sql",
        "    c.signup_date,\n",
        "    c.signup_date,\n    c.first_name || ' ' || c.last_name as full_name,\n",
    )
    scenario.edit(
        PRODUCER,
        MARTS,
        "      - name: signup_date\n",
        "      - name: full_name\n        data_type: varchar\n      - name: signup_date\n",
    )

    verdict = judge(scenario, consumer_builds=True)

    assert verdict.code == 0
    assert verdict.breaking == []
    assert verdict.other == ["dim_customers: column full_name added"]


def test_edit_descriptions_only(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.edit(
        PRODUCER, MARTS, "One row per customer with order totals.", "Customers, one row each."
    )
    scenario.edit(PRODUCER, MARTS, "description: Primary key.", "description: The customer key.")

    verdict = judge(scenario, consumer_builds=True)

    # Descriptions are not compared at all; consumers get them on the next sync.
    assert verdict.code == 0
    assert "No changes to public models." in verdict.output
    stub = (scenario.consumer / ".xref" / PRODUCER / "models" / "_xref_models.yml").read_text()
    assert "Customers, one row each." in stub


def test_parse_is_enough_for_diff(scenario: Scenario) -> None:
    """The README's CI flow runs `dbt parse`, not `dbt build`, before `xref diff`."""
    scenario.full_cycle()
    drop_column(scenario, "email")

    verdict = judge(scenario, consumer_builds=False, parse_only=True)

    assert verdict.code == 1
    assert verdict.breaking == ["dim_customers: column email removed"]


# --- relations and access -----------------------------------------------------


def test_move_model_to_another_schema(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.edit(
        PRODUCER,
        MARTS,
        "      access: public\n      contract:",
        "      access: public\n      schema: customers\n      contract:",
    )
    scenario.dbt(PRODUCER, "build")
    # Drop the old table, so the consumer can only pass by reading the new relation.
    with duckdb.connect(str(scenario.db)) as db:
        db.execute("drop table core.dim_customers")

    verdict = run_diff(scenario)
    scenario.xref(PRODUCER, "publish", "--store", str(scenario.store))
    scenario.sync_and_build(ok=True)

    assert verdict.code == 0
    assert verdict.breaking == []
    assert any("dim_customers: relation moved from" in line for line in verdict.other)
    assert any("core_customers" in line for line in verdict.other), verdict.other


@pytest.mark.parametrize("access", ["protected", "private"])
def test_model_no_longer_public(scenario: Scenario, access: str) -> None:
    scenario.full_cycle()
    group = "      group: crm\n" if access == "private" else ""
    scenario.edit(
        PRODUCER,
        MARTS,
        "    config:\n      access: public\n      contract:",
        f"    config:\n      access: {access}\n{group}      contract:",
    )
    if access == "private":
        scenario.write(
            PRODUCER,
            "models/groups.yml",
            "groups:\n  - name: crm\n    owner:\n      name: CRM\n",
        )

    verdict = judge(scenario, consumer_builds=False)

    line = "dim_customers: model removed or no longer public"
    assert verdict.code == 1
    assert verdict.breaking == [line]
    assert verdict.used_by == {line: {SEGMENTS, CHURN}}
    assert "Ref 'dim_customers' not found" in verdict.build


def test_delete_public_model(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.remove(PRODUCER, "models/marts/orders_daily.sql")
    scenario.edit(
        PRODUCER,
        MARTS,
        "  - name: orders_daily\n"
        "    description: Orders and revenue per day (a view).\n"
        "    config:\n"
        "      access: public\n"
        "    columns:\n"
        "      - name: order_date\n"
        "        data_type: date\n"
        "      - name: order_count\n"
        "        data_type: bigint\n"
        "      - name: revenue\n"
        "        data_type: decimal(38, 2)\n",
        "",
    )

    verdict = judge(scenario, consumer_builds=False)

    line = "orders_daily: model removed or no longer public"
    assert verdict.code == 1
    assert verdict.breaking == [line]
    assert verdict.used_by == {line: {DAILY}}
    assert "Ref 'orders_daily' not found" in verdict.build


# --- versions -----------------------------------------------------------------

V3_SQL = "select customer_id, 'gold' as tier\nfrom {{ ref('stg_customers') }}\n"
V3_NO_TIER_SQL = "select customer_id\nfrom {{ ref('stg_customers') }}\n"
TIER_VERSIONS = "    versions:\n      - v: 1\n        deprecation_date: 2027-06-30\n      - v: 2\n"


def test_add_version_without_moving_latest(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.write(PRODUCER, "models/marts/customer_tiers_v3.sql", V3_SQL)
    scenario.edit(PRODUCER, MARTS, TIER_VERSIONS, TIER_VERSIONS + "      - v: 3\n")

    verdict = judge(scenario, consumer_builds=True)

    assert verdict.code == 0
    assert verdict.breaking == []
    assert verdict.other == ["customer_tiers (v3, pinned refs): version added"]


def test_move_latest_to_version_without_tier(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.write(PRODUCER, "models/marts/customer_tiers_v3.sql", V3_NO_TIER_SQL)
    scenario.edit(
        PRODUCER,
        MARTS,
        TIER_VERSIONS,
        TIER_VERSIONS + "      - v: 3\n        columns:\n          - include: all\n"
        "            exclude: [tier]\n",
    )
    scenario.edit(PRODUCER, MARTS, "latest_version: 2", "latest_version: 3")

    verdict = judge(scenario, consumer_builds=False)

    # tier_migration selects v2.tier through its unpinned ref, which now
    # resolves to v3. Its pinned v=1 ref is unaffected, and diff says so by
    # naming only the unpinned use.
    line = "customer_tiers: column tier removed"
    assert verdict.code == 1
    assert verdict.breaking == [line]
    assert verdict.used_by == {line: {TIERS}}
    assert "customer_tiers: refs by name now resolve to v3 (was v2)" in verdict.other
    assert 'Values list "v2" does not have a column named "tier"' in verdict.build


def remove_v1(scenario: Scenario, deprecation_date: str) -> None:
    scenario.remove(PRODUCER, "models/marts/customer_tiers_v1.sql")
    scenario.edit(
        PRODUCER, MARTS, f"      - v: 1\n        deprecation_date: {deprecation_date}\n", ""
    )


def test_remove_version_before_deprecation_date(scenario: Scenario) -> None:
    scenario.full_cycle()
    remove_v1(scenario, "2027-06-30")

    verdict = judge(scenario, consumer_builds=False)

    line = "customer_tiers (v1, pinned refs): version removed"
    assert verdict.code == 1
    assert verdict.breaking == [line]
    assert verdict.used_by == {line: {TIERS}}
    assert "Ref 'customer_tiers.v1' not found" in verdict.build


def test_remove_version_after_deprecation_date(scenario: Scenario) -> None:
    scenario.edit(PRODUCER, MARTS, "deprecation_date: 2027-06-30", "deprecation_date: 2026-01-31")
    scenario.full_cycle()
    before = rebuild_consumer(scenario, ok=True)
    # dbt itself warned the consumer that its pinned ref is past the date.
    assert "DeprecatedReference" in before
    remove_v1(scenario, "2026-01-31")

    verdict = judge(scenario, consumer_builds=False)

    # Removing a version after its deprecation date is agreed, so diff does not
    # fail, even though tier_migration still pins v=1 and its build now fails.
    # Diff names no consumer for non-breaking changes, so the report does not
    # show that tier_migration is hit.
    assert verdict.code == 0
    assert verdict.breaking == []
    assert len(verdict.other) == 1
    assert verdict.other[0].startswith(
        "customer_tiers (v1, pinned refs): version removed after its deprecation date 2026-01-31"
    )
    assert "Ref 'customer_tiers.v1' not found" in verdict.build


def test_unversioned_model_becomes_versioned(scenario: Scenario) -> None:
    scenario.full_cycle()
    sql = (scenario.producer / "models/marts/dim_customers.sql").read_text()
    scenario.remove(PRODUCER, "models/marts/dim_customers.sql")
    scenario.write(PRODUCER, "models/marts/dim_customers_v1.sql", sql)
    scenario.edit(
        PRODUCER,
        MARTS,
        "    description: One row per customer with order totals.\n",
        "    description: One row per customer with order totals.\n"
        "    latest_version: 1\n    versions:\n      - v: 1\n",
    )

    verdict = judge(scenario, consumer_builds=True)

    assert verdict.code == 0, verdict.output
    assert verdict.breaking == []
    assert "dim_customers: refs by name now resolve to v1 (was the unversioned model)" in (
        verdict.other
    )
    usage = {(m["name"], m["version"]) for m in scenario.usage()["models"]}
    assert ("dim_customers", None) in usage  # not republished yet
    scenario.xref(CONSUMER, "publish")
    usage = {(m["name"], m["version"]) for m in scenario.usage()["models"]}
    assert ("dim_customers", 1) in usage


# --- flags and publish warnings -------------------------------------------------


def test_allow_breaking_and_publish_warnings(scenario: Scenario) -> None:
    scenario.full_cycle()
    drop_column(scenario, "email")
    scenario.dbt(PRODUCER, "build")

    verdict = run_diff(scenario, "--allow-breaking")
    assert verdict.code == 0
    assert verdict.breaking == ["dim_customers: column email removed"]
    assert "1 breaking change(s)." in verdict.output

    published = scenario.xref(PRODUCER, "publish", "--store", str(scenario.store))
    assert (
        "Warning: breaking for consumers: dim_customers: column email removed" in published.stderr
    )
    assert "Run `xref diff` before publishing to catch these in CI." in published.stderr
    assert "Published 5 public model(s)" in published.stdout

    # Once published, the change is the baseline: diff is clean again.
    assert run_diff(scenario).code == 0


def test_used_by_after_latest_moves_before_consumer_rebuilds(scenario: Scenario) -> None:
    """Producers often publish several times between two consumer runs."""
    scenario.full_cycle()
    # Release 1: add v3 (same columns) and make it latest. Not breaking.
    scenario.write(PRODUCER, "models/marts/customer_tiers_v3.sql", V3_SQL)
    scenario.edit(PRODUCER, MARTS, TIER_VERSIONS, TIER_VERSIONS + "      - v: 3\n")
    scenario.edit(PRODUCER, MARTS, "latest_version: 2", "latest_version: 3")
    scenario.build_and_publish()
    # marketing has not run since: its usage report still says it uses v2 by name.
    # Release 2: drop tier from v3, which marketing's unpinned ref now resolves to.
    scenario.write(PRODUCER, "models/marts/customer_tiers_v3.sql", V3_NO_TIER_SQL)
    scenario.edit(
        PRODUCER,
        MARTS,
        "      - v: 3\n",
        "      - v: 3\n        columns:\n          - include: all\n            exclude: [tier]\n",
    )

    verdict = judge(scenario, consumer_builds=False)

    line = "customer_tiers (v3): column tier removed"
    assert verdict.code == 1
    assert verdict.breaking == [line]
    assert verdict.used_by == {line: {TIERS}}
