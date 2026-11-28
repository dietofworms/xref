"""Environments, stores and consumer configuration, end to end with real dbt.

The producer gets extra dbt targets (`dev`, `staging`) that build into their own
schemas. After each producer build, rows are deleted from that schema's
dim_customers, so the consumer's customer_segments row count says which producer
schema it actually read: prod 5, staging 3, dev 2.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import boto3
import duckdb
import pytest
from moto.server import ThreadedMotoServer
from mypy_boto3_s3 import S3Client

from tests.scenario.harness import CONSUMER, PRODUCER, Scenario
from xref.cli import app

ROWS = {"prod": 5, "staging": 3, "dev": 2}
SCHEMAS = {"prod": "core", "staging": "core_staging", "dev": "core_dev"}

PRODUCER_PROFILE = """\
core_platform:
  target: prod
  outputs:
"""
OUTPUT = """\
    {target}:
      type: duckdb
      path: "{{{{ env_var('XREF_SCENARIO_DB') }}}}"
      schema: {schema}
      threads: 1
"""


# --- helpers ---------------------------------------------------------------


def add_producer_targets(scenario: Scenario) -> None:
    """Give core_platform a dbt target per environment, each in its own schema."""
    profile = PRODUCER_PROFILE + "".join(
        OUTPUT.format(target=t, schema=s) for t, s in SCHEMAS.items()
    )
    scenario.write(PRODUCER, "profiles.yml", profile)


def execute(scenario: Scenario, sql: str) -> None:
    with duckdb.connect(str(scenario.db)) as db:
        db.execute(sql)


def publish_producer(scenario: Scenario, env: str, store: str | None = None) -> None:
    """Build core_platform into its `env` schema, mark the data, and publish `env`."""
    scenario.dbt(PRODUCER, "build", "--target", env)
    execute(
        scenario,
        f"delete from {SCHEMAS[env]}.dim_customers where customer_id > {ROWS[env]}",
    )
    scenario.xref(PRODUCER, "publish", "--env", env, "--store", store or str(scenario.store))


def segments(scenario: Scenario) -> int:
    rows = scenario.query("select count(*) from marketing.customer_segments")
    return int(rows[0][0])


def stub_sql(scenario: Scenario, model: str = "dim_customers", mesh_dir: str = ".xref") -> str:
    return (scenario.consumer / mesh_dir / PRODUCER / "models" / f"{model}.sql").read_text()


def marker(scenario: Scenario, mesh_dir: str = ".xref") -> dict[str, str]:
    return json.loads((scenario.consumer / mesh_dir / PRODUCER / ".xref.json").read_text())


def assert_reads(scenario: Scenario, env: str, mesh_dir: str = ".xref") -> None:
    """The consumer's stub, marker and built table all point at the producer's `env`."""
    assert f'"{SCHEMAS[env]}"."dim_customers"' in stub_sql(scenario, mesh_dir=mesh_dir)
    assert marker(scenario, mesh_dir)["environment"] == env
    assert segments(scenario) == ROWS[env]


def history(store: Path, project: str = PRODUCER, env: str = "prod") -> list[Path]:
    return sorted((store / project / env / "history").glob("*.json"))


# --- environment routing ---------------------------------------------------


def test_dev_falls_back_to_prod_then_prefers_dev(scenario: Scenario) -> None:
    add_producer_targets(scenario)
    publish_producer(scenario, "prod")

    scenario.sync_and_build(env="dev")
    assert_reads(scenario, "prod")

    publish_producer(scenario, "dev")
    scenario.sync_and_build(env="dev")
    assert_reads(scenario, "dev")

    # prod keeps reading prod even though dev is published.
    scenario.sync_and_build(env="prod")
    assert_reads(scenario, "prod")


def test_environments_routing_dev_reads_staging_then_prod(scenario: Scenario) -> None:
    add_producer_targets(scenario)
    scenario.configure(CONSUMER, [PRODUCER], "environments:\n  dev: [staging, prod]\n")
    publish_producer(scenario, "prod")
    publish_producer(scenario, "dev")  # published, but routing skips it

    scenario.sync_and_build(env="dev")
    assert_reads(scenario, "prod")

    publish_producer(scenario, "staging")
    scenario.sync_and_build(env="dev")
    assert_reads(scenario, "staging")

    # Environments without a routing entry keep the default (own name, then prod).
    scenario.sync_and_build(env="ci")
    assert_reads(scenario, "prod")


def test_pinned_upstream_environment_ignores_env(scenario: Scenario) -> None:
    add_producer_targets(scenario)
    scenario.configure(
        CONSUMER,
        f"\n  - name: {PRODUCER}\n    environment: prod\n",
        "environments:\n  dev: [dev, staging]\n",
    )
    for env in ("prod", "staging", "dev"):
        publish_producer(scenario, env)

    scenario.sync_and_build(env="dev")
    assert_reads(scenario, "prod")
    # Usage goes under the pinned environment it read.
    scenario.xref(CONSUMER, "publish", "--env", "dev")
    assert (scenario.store / PRODUCER / "prod" / "consumers" / CONSUMER / "dev.json").exists()
    assert not (scenario.store / PRODUCER / "dev" / "consumers").exists()


def test_empty_environment_route_is_a_config_error(scenario: Scenario) -> None:
    scenario.configure(CONSUMER, [PRODUCER], "environments:\n  dev: []\n")
    scenario.build_and_publish()
    result = scenario.xref(CONSUMER, "sync", "--env", "dev", code=1)
    assert "environments.dev lists no upstream environments" in result.output


def test_branch_style_environment_names(scenario: Scenario) -> None:
    scenario.build_and_publish()
    scenario.build_and_publish(env="feature/x")
    scenario.sync_and_build(env="feature/x")
    assert marker(scenario)["environment"] == "feature/x"
    scenario.xref(CONSUMER, "publish", "--env", "feature/x")
    report = scenario.store / PRODUCER / "feature/x" / "consumers" / CONSUMER / "feature/x.json"
    assert report.exists()
    impact = scenario.xref(PRODUCER, "impact", "--env", "feature/x", "--store", str(scenario.store))
    assert f"{CONSUMER} (feature/x, reported" in impact.output


def test_pinned_environment_missing_does_not_fall_back(scenario: Scenario) -> None:
    add_producer_targets(scenario)
    scenario.configure(CONSUMER, f"\n  - name: {PRODUCER}\n    environment: staging\n")
    publish_producer(scenario, "prod")

    result = scenario.xref(CONSUMER, "sync", "--env", "prod", code=1)
    assert f"{PRODUCER}/staging/manifest.json" in result.output
    assert f"{PRODUCER}/prod/manifest.json" not in result.output


def test_xref_env_and_xref_store_from_environment(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    add_producer_targets(scenario)
    other = tmp_path / "env-store"
    # xref.yml points at a store that is never published to; $XREF_STORE wins.
    scenario.write(CONSUMER, "xref.yml", f"store: {tmp_path / 'unused'}\nprojects: [{PRODUCER}]\n")
    monkeypatch.setenv("XREF_STORE", str(other))
    monkeypatch.setenv("XREF_ENV", "dev")

    scenario.dbt(PRODUCER, "build", "--target", "dev")
    scenario.xref(PRODUCER, "publish")  # env and store both from the environment
    assert (other / PRODUCER / "dev" / "manifest.json").exists()
    assert not (other / PRODUCER / "prod").exists()

    scenario.xref(CONSUMER, "sync")
    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")
    assert marker(scenario)["environment"] == "dev"
    assert '"core_dev"."dim_customers"' in stub_sql(scenario)

    scenario.xref(CONSUMER, "publish")
    assert (other / PRODUCER / "dev" / "consumers" / CONSUMER / "dev.json").exists()
    assert not (tmp_path / "unused").exists()

    # --env and --store beat the environment variables.
    publish_producer(scenario, "prod")
    scenario.xref(CONSUMER, "sync", "--env", "prod", "--store", str(scenario.store))
    scenario.dbt(CONSUMER, "build")
    assert_reads(scenario, "prod")


# --- usage and impact per environment --------------------------------------


def test_usage_reports_per_consumer_environment(scenario: Scenario) -> None:
    add_producer_targets(scenario)
    publish_producer(scenario, "prod")

    # A dev consumer that falls back to prod reports under prod.
    scenario.sync_and_build(env="dev")
    scenario.xref(CONSUMER, "publish", "--env", "dev")
    dev_report = scenario.store / PRODUCER / "prod" / "consumers" / CONSUMER / "dev.json"
    assert dev_report.exists()
    report = json.loads(dev_report.read_text())
    assert (report["consumer_environment"], report["upstream_environment"]) == ("dev", "prod")

    scenario.sync_and_build(env="prod")
    scenario.xref(CONSUMER, "publish", "--env", "prod")
    assert scenario.usage()["consumer_environment"] == "prod"

    impact = scenario.xref(
        PRODUCER, "impact", "dim_customers", "--env", "prod", "--store", str(scenario.store)
    )
    assert f"{CONSUMER} (dev, reported" in impact.output
    assert f"{CONSUMER} (prod, reported" in impact.output
    assert "2 consumer project(s)" in impact.output

    # Once dev is published, the dev consumer reads and reports under dev instead.
    publish_producer(scenario, "dev")
    scenario.sync_and_build(env="dev")
    scenario.xref(CONSUMER, "publish", "--env", "dev")
    assert (scenario.store / PRODUCER / "dev" / "consumers" / CONSUMER / "dev.json").exists()
    dev_impact = scenario.xref(PRODUCER, "impact", "--env", "dev", "--store", str(scenario.store))
    assert f"{CONSUMER} (dev, reported" in dev_impact.output
    assert f"{CONSUMER} (prod" not in dev_impact.output

    # Stale: the old dev report under prod stays until something removes it, so
    # prod impact still lists marketing (dev) although dev now reads dev.
    impact = scenario.xref(
        PRODUCER, "impact", "dim_customers", "--env", "prod", "--store", str(scenario.store)
    )
    assert f"{CONSUMER} (dev, reported" in impact.output


def test_impact_after_consumer_stops_using_a_model(scenario: Scenario) -> None:
    scenario.full_cycle()
    store = ["--store", str(scenario.store)]
    before = scenario.xref(PRODUCER, "impact", "orders_daily", *store)
    assert "orders_daily <- model.marketing.daily_revenue" in before.output

    scenario.remove(CONSUMER, "models/daily_revenue.sql")
    scenario.sync_and_build()
    scenario.xref(CONSUMER, "publish")

    after = scenario.xref(PRODUCER, "impact", "orders_daily", *store)
    assert "No consumer has reported using core_platform.orders_daily (prod)" in after.output
    still = scenario.xref(PRODUCER, "impact", "dim_customers", *store)
    assert "dim_customers <- model.marketing.customer_segments" in still.output


def test_impact_after_consumer_drops_its_only_upstream(scenario: Scenario) -> None:
    """Documents stale-report behaviour: dropping core_platform from xref.yml does not
    retract the consumer's last usage report, so impact and diff keep listing it."""
    scenario.full_cycle()
    store = ["--store", str(scenario.store)]

    # The consumer stops using core_platform entirely.
    for model in ("customer_segments", "daily_revenue", "tier_migration"):
        scenario.remove(CONSUMER, f"models/{model}.sql")
    scenario.remove(CONSUMER, "models/_models.yml")
    scenario.write(CONSUMER, "xref.yml", f"store: {scenario.store}\nprojects: []\n")
    # sync refuses to run without upstreams, so it cannot clean the stub package either.
    refused = scenario.xref(CONSUMER, "sync", code=1)
    assert "No upstream projects listed" in refused.output
    scenario.dbt(CONSUMER, "build")
    scenario.xref(CONSUMER, "publish")

    # Stale: the report from the last publish that listed core_platform remains.
    impact = scenario.xref(PRODUCER, "impact", "dim_customers", *store)
    assert f"{CONSUMER} (prod, reported" in impact.output
    assert scenario.usage()["models"] != []


@pytest.mark.xfail(
    strict=True,
    reason="BUG: removing the last upstream from xref.yml leaves its stub package and "
    "packages entry; sync refuses to run with no projects",
)
def test_removing_the_last_upstream_cleans_its_package(scenario: Scenario) -> None:
    scenario.full_cycle()
    for model in ("customer_segments", "daily_revenue", "tier_migration"):
        scenario.remove(CONSUMER, f"models/{model}.sql")
    scenario.remove(CONSUMER, "models/_models.yml")
    scenario.write(CONSUMER, "xref.yml", f"store: {scenario.store}\nprojects: []\n")
    scenario.xref(CONSUMER, "sync")
    assert not (scenario.consumer / ".xref" / PRODUCER).exists()
    assert PRODUCER not in (scenario.consumer / "packages.yml").read_text()


# --- stores ----------------------------------------------------------------

BUCKET = "xref-scenario"


def _s3_client() -> S3Client:
    return boto3.client("s3")  # pyright: ignore[reportUnknownMemberType]


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A moto S3 server, as in tests/test_s3_store.py."""
    server = ThreadedMotoServer(port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    monkeypatch.setenv("AWS_ENDPOINT_URL", f"http://{host}:{port}")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    _s3_client().create_bucket(Bucket=BUCKET)
    import s3fs  # pyright: ignore[reportMissingTypeStubs]

    s3fs.S3FileSystem.clear_instance_cache()
    yield f"s3://{BUCKET}/xref"
    server.stop()


def _s3_keys() -> list[str]:
    listing = _s3_client().list_objects_v2(Bucket=BUCKET)
    return sorted(o.get("Key", "") for o in listing.get("Contents", []))


def test_full_cycle_over_s3(scenario: Scenario, s3: str) -> None:
    add_producer_targets(scenario)
    scenario.write(CONSUMER, "xref.yml", f"store: {s3}\nprojects: [{PRODUCER}]\n")
    publish_producer(scenario, "prod", store=s3)

    scenario.sync_and_build(env="dev")  # falls back to prod over S3
    assert_reads(scenario, "prod")
    scenario.xref(CONSUMER, "publish", "--env", "dev")
    scenario.sync_and_build(env="prod")
    scenario.xref(CONSUMER, "publish", "--env", "prod")

    keys = _s3_keys()
    assert f"xref/{PRODUCER}/prod/manifest.json" in keys
    assert f"xref/{PRODUCER}/prod/consumers/{CONSUMER}/dev.json" in keys
    assert f"xref/{PRODUCER}/prod/consumers/{CONSUMER}/prod.json" in keys
    assert any(k.startswith(f"xref/{PRODUCER}/prod/history/") for k in keys)
    assert not (scenario.store).exists()

    impact = scenario.xref(PRODUCER, "impact", "dim_customers", "--store", s3)
    assert f"{CONSUMER} (dev, reported" in impact.output
    assert f"{CONSUMER} (prod, reported" in impact.output

    # A breaking change: drop the email column; diff names both consumer envs.
    scenario.edit(PRODUCER, "models/marts/dim_customers.sql", "    c.email,\n", "")
    scenario.edit(
        PRODUCER, "models/marts/_marts.yml", "      - name: email\n        data_type: varchar\n", ""
    )
    scenario.dbt(PRODUCER, "parse")
    result = scenario.xref(PRODUCER, "diff", "--store", s3, code=1)
    assert f"s3://{BUCKET}/xref/{PRODUCER}/prod/manifest.json" in result.output
    assert "dim_customers: column email removed" in result.output
    assert f"used by {CONSUMER} (dev): " in result.output
    assert f"used by {CONSUMER} (prod): " in result.output
    assert "exposure.marketing.churn_dashboard" in result.output


@pytest.fixture
def memory_store() -> Iterator[str]:
    import fsspec  # pyright: ignore[reportMissingTypeStubs]

    fs = fsspec.filesystem("memory")  # pyright: ignore[reportUnknownMemberType]
    fs.store.clear()  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
    yield "memory://xref"
    fs.store.clear()  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]


def test_full_cycle_over_memory_store(scenario: Scenario, memory_store: str) -> None:
    scenario.write(CONSUMER, "xref.yml", f"store: {memory_store}\nprojects: [{PRODUCER}]\n")
    scenario.dbt(PRODUCER, "build")
    scenario.xref(PRODUCER, "publish", "--store", memory_store)
    scenario.sync_and_build()
    assert segments(scenario) == 5
    scenario.xref(CONSUMER, "publish")

    impact = scenario.xref(PRODUCER, "impact", "dim_customers", "--store", memory_store)
    assert "dim_customers <- model.marketing.customer_segments" in impact.output
    assert "1 consumer project(s)" in impact.output


def test_relative_store_and_store_override(scenario: Scenario, tmp_path: Path) -> None:
    # Relative to the consumer project, not the cwd.
    scenario.write(CONSUMER, "xref.yml", f"store: ../store\nprojects: [{PRODUCER}]\n")
    scenario.build_and_publish()
    scenario.sync_and_build()
    assert segments(scenario) == 5
    scenario.xref(CONSUMER, "publish")
    assert scenario.usage()["consumer"] == CONSUMER

    # --store overrides xref.yml: an empty store fails, naming where it looked.
    empty = tmp_path / "empty-store"
    result = scenario.xref(CONSUMER, "sync", "--store", str(empty), code=1)
    assert str(empty / PRODUCER / "prod" / "manifest.json") in result.output


def test_store_root_with_other_files(scenario: Scenario) -> None:
    store = scenario.store
    junk = {
        "README.md": "shared bucket\n",
        "other_project/notes.txt": "not xref\n",
        f"{PRODUCER}/prod/notes.txt": "hand-written\n",
        f"{PRODUCER}/prod/consumers/README.md": "who reads us\n",
        f"{PRODUCER}/prod/consumers/broken/prod.json": "{not json",
        f"{PRODUCER}/prod/consumers/future/prod.json": json.dumps({"format_version": 99}),
        f"{PRODUCER}/prod/consumers/{CONSUMER}/.DS_Store": "x",
    }
    for rel, text in junk.items():
        path = store / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    scenario.full_cycle()
    assert segments(scenario) == 5
    impact = scenario.xref(PRODUCER, "impact", "--store", str(store))
    assert "1 consumer project(s)" in impact.output
    scenario.xref(PRODUCER, "diff", "--store", str(store))
    for rel, text in junk.items():
        assert (store / rel).read_text() == text


# --- consumer packaging ----------------------------------------------------

UTILS_PACKAGE = {
    "vendor/utils/dbt_project.yml": 'name: utils\nversion: "1.0.0"\nconfig-version: 2\n'
    'macro-paths: ["macros"]\n',
    "vendor/utils/macros/shout.sql": "{% macro shout(x) %}upper({{ x }}){% endmacro %}\n",
}


def add_utils_package(scenario: Scenario) -> None:
    for rel, text in UTILS_PACKAGE.items():
        scenario.write(CONSUMER, rel, text)
    scenario.write(
        CONSUMER,
        "models/shouted.sql",
        "select {{ utils.shout('email') }} as email\n"
        "from {{ ref('core_platform', 'dim_customers') }}\n",
    )


def test_existing_packages_yml_keeps_entries_and_comments(scenario: Scenario) -> None:
    add_utils_package(scenario)
    original = (
        "# Our packages. Keep this comment.\n"
        "packages:\n"
        "    # shared macros\n"
        "    - local: vendor/utils  # pinned locally\n"
    )
    scenario.write(CONSUMER, "packages.yml", original)
    scenario.build_and_publish()

    first = scenario.xref(CONSUMER, "sync")
    assert "run `dbt deps` next" in first.output
    text = (scenario.consumer / "packages.yml").read_text()
    assert "# Our packages. Keep this comment.\n" in text
    assert "# shared macros\n" in text
    assert "- local: vendor/utils  # pinned locally\n" in text
    assert "    - local: .xref/core_platform\n" in text

    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")
    assert scenario.query("select count(*) from marketing.shouted") == [(5,)]

    # Re-running sync is idempotent and does not ask for dbt deps again.
    second = scenario.xref(CONSUMER, "sync")
    assert "dbt deps" not in second.output
    assert (scenario.consumer / "packages.yml").read_text() == text
    scenario.dbt(CONSUMER, "build")


def test_dependencies_yml_instead_of_packages_yml(scenario: Scenario) -> None:
    add_utils_package(scenario)
    scenario.write(CONSUMER, "dependencies.yml", "packages:\n  - local: vendor/utils\n")
    scenario.build_and_publish()
    scenario.sync_and_build()

    assert not (scenario.consumer / "packages.yml").exists()
    text = (scenario.consumer / "dependencies.yml").read_text()
    assert "  - local: .xref/core_platform\n" in text
    assert scenario.query("select count(*) from marketing.shouted") == [(5,)]


def test_custom_mesh_dir(scenario: Scenario) -> None:
    scenario.configure(CONSUMER, [PRODUCER], "mesh_dir: vendor/xref\n")
    scenario.build_and_publish()
    scenario.sync_and_build()

    assert not (scenario.consumer / ".xref").exists()
    assert_reads(scenario, "prod", mesh_dir="vendor/xref")
    assert "- local: vendor/xref/core_platform" in (scenario.consumer / "packages.yml").read_text()
    scenario.xref(CONSUMER, "publish")  # finds the marker under the custom mesh_dir
    assert scenario.usage()["models"] != []


def test_changing_mesh_dir_moves_the_package(scenario: Scenario) -> None:
    scenario.build_and_publish()
    scenario.sync_and_build()
    scenario.configure(CONSUMER, [PRODUCER], "mesh_dir: vendor/xref\n")
    result = scenario.xref(CONSUMER, "sync")
    assert "Removed old stub package .xref/core_platform" in result.output
    assert not (scenario.consumer / ".xref" / PRODUCER).exists()
    packages = (scenario.consumer / "packages.yml").read_text()
    assert ".xref/core_platform" not in packages.replace("vendor/xref/core_platform", "")
    # Before the fix: dbt deps failed with "Found conflicting package paths for package core_platform".
    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")
    assert_reads(scenario, "prod", mesh_dir="vendor/xref")


def add_finance_producer(scenario: Scenario) -> None:
    """A second producer: a copy of core_platform named finance, in schema finance."""
    scenario.add_project("finance", PRODUCER)
    scenario.edit("finance", "dbt_project.yml", "core_platform", "finance")
    scenario.write(
        "finance",
        "profiles.yml",
        PRODUCER_PROFILE.replace("core_platform", "finance")
        + OUTPUT.format(target="prod", schema="finance"),
    )


def test_removing_an_upstream_cleans_its_package(scenario: Scenario) -> None:
    add_finance_producer(scenario)
    scenario.configure(CONSUMER, [PRODUCER, "finance"])
    scenario.write(
        CONSUMER,
        "models/finance_customers.sql",
        "select * from {{ ref('finance', 'dim_customers') }}\n",
    )
    scenario.build_and_publish()
    scenario.build_and_publish("finance")
    scenario.sync_and_build()
    assert scenario.query("select count(*) from marketing.finance_customers") == [(5,)]
    assert (scenario.consumer / ".xref" / "finance").exists()

    scenario.remove(CONSUMER, "models/finance_customers.sql")
    scenario.configure(CONSUMER, [PRODUCER])
    result = scenario.xref(CONSUMER, "sync")
    assert "Removed stub package for finance" in result.output
    assert not (scenario.consumer / ".xref" / "finance").exists()
    packages = (scenario.consumer / "packages.yml").read_text()
    assert "finance" not in packages
    assert ".xref/core_platform" in packages

    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")
    assert segments(scenario) == 5
    assert "model.finance.dim_customers" not in json.dumps(scenario.manifest(CONSUMER))


def test_sync_from_another_cwd(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scenario.write(CONSUMER, "xref.yml", f"store: ../store\nprojects: [{PRODUCER}]\n")
    scenario.build_and_publish()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    # Absolute --project-dir from an unrelated cwd.
    scenario.xref(CONSUMER, "sync")
    assert not (elsewhere / ".xref").exists()
    assert not (elsewhere / "packages.yml").exists()

    # Relative --project-dir from the parent directory.
    monkeypatch.chdir(tmp_path)
    result = scenario.runner.invoke(app, ["sync", "--project-dir", CONSUMER])
    assert result.exit_code == 0, result.output
    assert "-> .xref/core_platform" in result.output
    assert (scenario.consumer / "packages.yml").read_text().count(".xref/core_platform") == 1

    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")
    assert segments(scenario) == 5


# --- history ---------------------------------------------------------------


def test_publish_history_accumulates(scenario: Scenario) -> None:
    for _ in range(3):
        scenario.build_and_publish()
    entries = history(scenario.store)
    assert len(entries) == 3
    latest = (scenario.store / PRODUCER / "prod" / "manifest.json").read_bytes()
    assert entries[-1].read_bytes() == latest
    stamps = [json.loads(e.read_text())["published_at"] for e in entries]
    assert stamps == sorted(stamps) and len(set(stamps)) == 3

    # Other environments keep their own history.
    add_producer_targets(scenario)
    publish_producer(scenario, "dev")
    assert len(history(scenario.store, env="dev")) == 1
    assert len(history(scenario.store)) == 3


def test_consumer_with_public_models_keeps_history_per_env(scenario: Scenario) -> None:
    scenario.full_cycle()
    scenario.xref(CONSUMER, "publish")
    entries = history(scenario.store, CONSUMER)
    assert len(entries) == 2
    latest = (scenario.store / CONSUMER / "prod" / "manifest.json").read_bytes()
    assert entries[-1].read_bytes() == latest
    assert os.listdir(scenario.store / PRODUCER / "prod" / "consumers" / CONSUMER) == ["prod.json"]
