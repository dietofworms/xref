"""Failure modes end to end: what breaks, the exit code, and whether the message says
what went wrong and what to do next."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import Result

from tests.scenario.harness import CONSUMER, PRODUCER, Scenario
from xref import operations
from xref.config import load_config
from xref.errors import XrefError
from xref.store import LocalStore, ManifestStore

V12 = "https://schemas.getdbt.com/dbt/manifest/v12.json"
V20 = "https://schemas.getdbt.com/dbt/manifest/v20.json"


def publish(scenario: Scenario, project: str = PRODUCER, code: int = 0) -> Result:
    return scenario.xref(project, "publish", "--store", str(scenario.store), code=code)


def producer_cmd(scenario: Scenario, *args: str, code: int = 0) -> Result:
    return scenario.xref(PRODUCER, *args, "--store", str(scenario.store), code=code)


def snapshot(root: Path) -> dict[str, bytes]:
    """Every file under root (dotfiles included), by relative path."""
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def stub_sql(scenario: Scenario, model: str = "dim_customers") -> str:
    path = scenario.consumer / ".xref" / PRODUCER / "models" / f"{model}.sql"
    return path.read_text()


def rename_email(scenario: Scenario) -> None:
    """The producer renames dim_customers.email (a breaking change for marketing)."""
    scenario.edit(
        PRODUCER, "models/marts/dim_customers.sql", "c.email,", "c.email as email_address,"
    )
    scenario.edit(PRODUCER, "models/marts/_marts.yml", "- name: email\n", "- name: email_address\n")


def deny_writes(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    """Make the store directory read-only. Root ignores file modes, so simulate it there."""
    if os.geteuid() != 0:
        for path in [store, *store.rglob("*")]:
            if path.is_dir():
                path.chmod(0o555)
        return

    def refuse(path: Path, data: bytes) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(LocalStore, "_write", staticmethod(refuse))


def allow_writes(store: Path) -> None:
    for path in [store, *store.rglob("*")]:
        if path.is_dir():
            path.chmod(0o755)


# --- publish -----------------------------------------------------------------


def test_publish_before_any_build(scenario: Scenario) -> None:
    result = publish(scenario, code=1)
    assert "No manifest at" in result.output
    assert "Run `dbt parse` or `dbt build` first" in result.output
    assert not scenario.store.exists()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("{not json", "is not valid JSON"),
        ('{"metadata": {"dbt_schema_version": "', "is not valid JSON"),  # truncated
        ("[]", "is not a dbt manifest"),
        ('{"nodes": {}}', "has no usable metadata block"),
    ],
)
def test_publish_with_corrupt_manifest(scenario: Scenario, content: str, expected: str) -> None:
    scenario.write(PRODUCER, "target/manifest.json", content)
    result = publish(scenario, code=1)
    assert expected in result.output
    assert "target/manifest.json" in result.output
    assert not scenario.store.exists()


def test_publish_with_v20_manifest(scenario: Scenario) -> None:
    scenario.dbt(PRODUCER, "parse")
    scenario.edit(PRODUCER, "target/manifest.json", V12, V20)
    result = publish(scenario, code=1)
    assert "manifest schema " + V20 in result.output
    assert "xref supports " + V12 in result.output
    assert not scenario.store.exists()


# --- sync and xref.yml -------------------------------------------------------------


def test_sync_before_producer_published(scenario: Scenario) -> None:
    result = scenario.xref(CONSUMER, "sync", code=1)
    assert "No published manifest for core_platform" in result.output
    assert str(scenario.store / PRODUCER / "prod" / "manifest.json") in result.output
    assert "Has core_platform run `xref publish`?" in result.output
    assert not (scenario.consumer / ".xref").exists()
    assert not (scenario.consumer / "packages.yml").exists()


def test_upstream_name_typo(scenario: Scenario) -> None:
    scenario.build_and_publish()
    scenario.configure(CONSUMER, ["core_platfrom"])
    result = scenario.xref(CONSUMER, "sync", code=1)
    assert "No published manifest for core_platfrom" in result.output
    assert not (scenario.consumer / ".xref").exists()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("store: [unclosed\n", "is not valid YAML"),
        ("store: x\nproject: [core_platform]\n", "Extra inputs are not permitted"),
        ("store: x\nprojects: core_platform\n", "projects"),
        ("store: x\nprojects: [core-platform]\n", "is not a valid dbt project name"),
        ("store: x\nprojects: [core_platform]\nmesh_dir: ../shared\n", "mesh_dir must be"),
        ("- core_platform\n", "valid dictionary"),
    ],
)
def test_invalid_xref_yml(scenario: Scenario, text: str, expected: str) -> None:
    scenario.write(CONSUMER, "xref.yml", text)
    result = scenario.xref(CONSUMER, "sync", code=1)
    assert "xref.yml" in result.output
    assert expected in result.output
    assert not (scenario.consumer / ".xref").exists()


# --- corrupt objects in the store ---------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [b"{not json", b'{"format_version": 1, "project_name": "core_pl', b"null"],
    ids=["garbage", "truncated", "null"],
)
def test_corrupt_published_manifest(scenario: Scenario, content: bytes) -> None:
    scenario.build_and_publish()
    manifest = scenario.store / PRODUCER / "prod" / "manifest.json"
    manifest.write_bytes(content)

    sync = scenario.xref(CONSUMER, "sync", code=1)
    assert f"{manifest} is not a manifest xref can read" in sync.output
    assert not (scenario.consumer / ".xref").exists()

    # CI diff cannot compare, so it must not pass silently.
    diff = producer_cmd(scenario, "diff", code=1)
    assert "is not a manifest xref can read" in diff.output

    # Publishing replaces it, with a warning.
    replaced = publish(scenario)
    assert "Replacing a manifest xref cannot compare with" in replaced.output
    scenario.sync_and_build()


def test_empty_published_manifest_fails_diff(scenario: Scenario) -> None:
    """A zero-byte manifest (a truncated upload) is corrupt, not 'nothing published'."""
    scenario.build_and_publish()
    (scenario.store / PRODUCER / "prod" / "manifest.json").write_bytes(b"")
    rename_email(scenario)
    scenario.dbt(PRODUCER, "parse")
    diff = producer_cmd(scenario, "diff", code=1)
    assert "is not a manifest xref can read" in diff.output
    assert "Nothing published" not in diff.output
    scenario.xref(CONSUMER, "sync", code=1)


def test_published_manifest_from_newer_xref(scenario: Scenario) -> None:
    scenario.build_and_publish()
    path = scenario.store / PRODUCER / "prod" / "manifest.json"
    data = json.loads(path.read_text())
    data["format_version"] = 2
    path.write_text(json.dumps(data))
    result = scenario.xref(CONSUMER, "sync", code=1)
    assert "is not a manifest xref can read" in result.output
    assert "format_version" in result.output


def test_corrupt_history_entry_is_harmless(scenario: Scenario) -> None:
    scenario.full_cycle()
    for entry in (scenario.store / PRODUCER / "prod" / "history").iterdir():
        entry.write_bytes(b"{trunc")
    publish(scenario)
    scenario.sync_and_build()
    producer_cmd(scenario, "diff")


def corrupt_usage(scenario: Scenario, content: bytes) -> None:
    path = scenario.store / PRODUCER / "prod" / "consumers" / CONSUMER / "prod.json"
    path.write_bytes(content)


@pytest.mark.xfail(
    strict=True,
    reason="BUG: an unreadable usage report is skipped silently, so impact and diff "
    "report no consumers with no warning",
)
def test_corrupt_usage_report_is_reported(scenario: Scenario) -> None:
    scenario.full_cycle()
    corrupt_usage(scenario, b'{"format_version": 1, "consumer": "mark')
    result = producer_cmd(scenario, "impact")
    assert "consumers/marketing/prod.json" in result.output


@pytest.mark.xfail(
    strict=True,
    reason="BUG: a usage report from a newer xref is skipped silently instead of "
    "asking the producer to upgrade xref",
)
def test_usage_report_from_newer_xref_is_reported(scenario: Scenario) -> None:
    scenario.full_cycle()
    report = scenario.usage()
    report["format_version"] = 2
    corrupt_usage(scenario, json.dumps(report).encode())
    result = producer_cmd(scenario, "impact")
    assert "newer" in result.output or "upgrade" in result.output


def test_corrupt_usage_report_does_not_break_impact(scenario: Scenario) -> None:
    """Whatever the warning, one bad report must not stop impact or diff."""
    scenario.full_cycle()
    corrupt_usage(scenario, b"{trunc")
    producer_cmd(scenario, "impact")
    rename_email(scenario)
    scenario.dbt(PRODUCER, "parse")
    diff = producer_cmd(scenario, "diff", code=1)
    assert "dim_customers: column email removed" in diff.output


def test_unknown_files_under_consumers(scenario: Scenario) -> None:
    scenario.full_cycle()
    consumers = scenario.store / PRODUCER / "prod" / "consumers"
    (consumers / "README.txt").write_text("notes")
    (consumers / "stray.json").write_text("{}")
    (consumers / CONSUMER / "prod.json.bak").write_text("old")
    (consumers / CONSUMER / ".xref-abc123.tmp").write_text("half")
    (consumers / "finance" / "deep" / "x").mkdir(parents=True)
    (consumers / "finance" / "deep" / "x" / "list.json").write_text("[1, 2]")

    result = producer_cmd(scenario, "impact", "dim_customers")
    assert "dim_customers <- model.marketing.customer_segments" in result.output
    assert "1 consumer project(s) use core_platform.dim_customers (prod)." in result.output


# --- store permissions and location ----------------------------------------------------


def test_read_only_store(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario.build_and_publish()
    before = snapshot(scenario.store)
    deny_writes(monkeypatch, scenario.store)
    try:
        result = publish(scenario, code=1)
        assert "Could not write" in result.output
        assert "Permission denied" in result.output
        assert "Traceback" not in result.output
        assert snapshot(scenario.store) == before

        scenario.sync_and_build()

        # The consumer's usage report needs write access too.
        usage = scenario.xref(CONSUMER, "publish", code=1)
        assert "Could not write" in usage.output
    finally:
        allow_writes(scenario.store)


def test_store_path_that_does_not_exist(scenario: Scenario) -> None:
    missing = scenario.root / "no-such-store"
    sync = scenario.xref(CONSUMER, "sync", "--store", str(missing), code=1)
    assert str(missing / PRODUCER / "prod" / "manifest.json") in sync.output

    impact = scenario.xref(PRODUCER, "impact", "--store", str(missing), code=1)
    assert f"Store directory {missing} does not exist" in impact.output

    # Publishing creates the store, as for a first publish to a new bucket prefix.
    scenario.dbt(PRODUCER, "build")
    scenario.xref(PRODUCER, "publish", "--store", str(missing))
    assert (missing / PRODUCER / "prod" / "manifest.json").exists()


# --- sync failures leave the last good state ------------------------------------------


def test_sync_fails_midway_keeps_old_stubs(scenario: Scenario) -> None:
    scenario.full_cycle()
    mesh = scenario.consumer / ".xref"
    before = snapshot(mesh)
    packages = (scenario.consumer / "packages.yml").read_text()

    # The producer moves on, and the consumer adds an upstream that never published.
    scenario.edit(
        PRODUCER, "models/marts/_marts.yml", "One row per order.", "Orders, one row each."
    )
    scenario.build_and_publish()
    scenario.configure(CONSUMER, [PRODUCER, "finance"])

    result = scenario.xref(CONSUMER, "sync", code=1)
    assert "No published manifest for finance" in result.output
    assert snapshot(mesh) == before
    assert (scenario.consumer / "packages.yml").read_text() == packages

    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")


def test_stale_stubs_after_producer_drops_column(scenario: Scenario) -> None:
    scenario.full_cycle()
    rename_email(scenario)

    # The producer's CI diff names the consumer this breaks.
    scenario.dbt(PRODUCER, "parse")
    diff = producer_cmd(scenario, "diff", code=1)
    assert "used by marketing (prod): exposure.marketing.churn_dashboard, " in diff.output

    scenario.build_and_publish()

    # The consumer's stubs are stale, but they are only `select *`: dbt-oss
    # compiles happily and the failure surfaces in the warehouse.
    scenario.dbt(CONSUMER, "compile")
    build = scenario.dbt(CONSUMER, "build", ok=False)
    output = build.stdout + build.stderr
    assert "customer_segments" in output
    assert 'does not have a column named "email"' in output
    assert scenario.query("select count(*) from marketing.daily_revenue") != [(0,)]

    # Syncing does not help: the consumer's own SQL names the dropped column.
    scenario.sync_and_build(ok=False)


# --- the .xref folder and packages.yml ---------------------------------------------


def test_hand_edited_stub_is_overwritten(scenario: Scenario) -> None:
    scenario.full_cycle()
    original = stub_sql(scenario)
    path = scenario.consumer / ".xref" / PRODUCER / "models" / "dim_customers.sql"
    path.write_text("select 1 as customer_id\n")
    (scenario.consumer / ".xref" / PRODUCER / "models" / "fct_orders.sql").unlink()
    scenario.sync_and_build()
    assert stub_sql(scenario) == original
    assert stub_sql(scenario, "fct_orders")


def test_deleted_marker_file(scenario: Scenario) -> None:
    scenario.full_cycle()
    (scenario.consumer / ".xref" / PRODUCER / ".xref.json").unlink()

    sync = scenario.xref(CONSUMER, "sync", code=1)
    assert "exists and was not created by xref; move it before syncing" in sync.output

    usage = scenario.xref(CONSUMER, "publish")
    assert "core_platform has not been synced here; run `xref sync`" in usage.output

    shutil.rmtree(scenario.consumer / ".xref" / PRODUCER)
    scenario.sync_and_build()


def test_user_folder_at_stub_location(scenario: Scenario) -> None:
    scenario.build_and_publish()
    mine = scenario.write(CONSUMER, ".xref/core_platform/notes.md", "mine")
    result = scenario.xref(CONSUMER, "sync", code=1)
    assert str(mine.parent) in result.output
    assert "was not created by xref; move it before syncing" in result.output
    assert mine.read_text() == "mine"
    assert sorted(p.name for p in mine.parent.iterdir()) == ["notes.md"]
    assert not (scenario.consumer / "packages.yml").exists()


def test_leftover_staging_folder_is_cleared_quietly(scenario: Scenario) -> None:
    """A sync killed hard (SIGKILL) leaves its staging folder behind."""
    scenario.full_cycle()
    leftover = scenario.consumer / ".xref" / ".core_platform-k1ll3d_x"
    shutil.copytree(scenario.consumer / ".xref" / PRODUCER, leftover)
    packages = (scenario.consumer / "packages.yml").read_text()

    result = scenario.xref(CONSUMER, "sync")
    assert "Removed" not in result.output
    assert not leftover.exists()
    assert (scenario.consumer / "packages.yml").read_text() == packages


def test_packages_yml_in_flow_style(scenario: Scenario) -> None:
    scenario.build_and_publish()
    flow = "packages: [{local: ../elsewhere}]\n"
    scenario.write(CONSUMER, "packages.yml", flow)
    result = scenario.xref(CONSUMER, "sync", code=1)
    assert "Could not add the stub packages to" in result.output
    assert "Add these under `packages:`" in result.output
    assert "- local: .xref/core_platform" in result.output
    assert (scenario.consumer / "packages.yml").read_text() == flow

    # Following the instruction (in either style) works.
    scenario.write(CONSUMER, "packages.yml", "packages: [{local: .xref/core_platform}]\n")
    scenario.sync_and_build()


# --- consumer publish, impact and diff edge cases --------------------------------------


def test_consumer_publish_without_sync(scenario: Scenario) -> None:
    """A CI job that restores target/ but not .xref/ (it is gitignored)."""
    scenario.full_cycle()
    shutil.rmtree(scenario.consumer / ".xref")
    usage = scenario.store / PRODUCER / "prod" / "consumers" / CONSUMER / "prod.json"
    usage.unlink()

    result = scenario.xref(CONSUMER, "publish")
    assert "Warning: core_platform has not been synced here; run `xref sync`" in result.output
    assert "Recorded use" not in result.output
    assert not usage.exists()


def test_impact_without_consumers(scenario: Scenario) -> None:
    scenario.build_and_publish()
    result = producer_cmd(scenario, "impact", "dim_customers")
    assert "No consumer has reported using core_platform.dim_customers (prod)" in result.output
    assert "when they run `xref publish` after a build" in result.output


def test_impact_unknown_model(scenario: Scenario) -> None:
    scenario.full_cycle()
    result = producer_cmd(scenario, "impact", "dim_customer")
    assert "No consumer has reported using core_platform.dim_customer (prod)" in result.output


class NoListStore:
    """A store with read and write permission but no list permission."""

    def __init__(self, inner: ManifestStore) -> None:
        self.inner = inner

    def read(self, key: str) -> bytes | None:
        return self.inner.read(key)

    def write(self, key: str, data: bytes) -> None:
        self.inner.write(key, data)

    def list(self, prefix: str) -> list[str]:
        raise XrefError(f"Could not list s3://bucket/{prefix}: Access Denied")

    def describe(self, key: str) -> str:
        return self.inner.describe(key)


def no_list(monkeypatch: pytest.MonkeyPatch, scenario: Scenario) -> None:
    import xref.cli

    def open_store(url: str, base_dir: Path | None = None) -> ManifestStore:
        return NoListStore(LocalStore(scenario.store))

    monkeypatch.setattr(xref.cli, "open_store", open_store)


def test_impact_and_diff_without_list_permission(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario.full_cycle()
    no_list(monkeypatch, scenario)

    impact = producer_cmd(scenario, "impact", code=1)
    assert "Could not list" in impact.output
    assert "Access Denied" in impact.output

    rename_email(scenario)
    scenario.dbt(PRODUCER, "parse")
    diff = producer_cmd(scenario, "diff", code=1)
    assert "dim_customers: column email removed" in diff.output
    assert "Warning: could not read consumer usage: Could not list" in diff.output


def test_diff_with_nothing_published(scenario: Scenario) -> None:
    scenario.dbt(PRODUCER, "parse")
    result = producer_cmd(scenario, "diff")
    assert "Nothing published for core_platform" in result.output
    assert "nothing to compare" in result.output


# --- interruption ------------------------------------------------------------------


def test_sync_interrupted_while_writing(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario.full_cycle()
    mesh = scenario.consumer / ".xref"
    before = snapshot(mesh)
    packages = (scenario.consumer / "packages.yml").read_text()
    scenario.edit(
        PRODUCER, "models/marts/_marts.yml", "One row per order.", "Orders, one row each."
    )
    scenario.build_and_publish()

    real_write_text = Path.write_text

    def interrupt_on_marker(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name == ".xref.json":
            raise KeyboardInterrupt
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", interrupt_on_marker)
    config = load_config(scenario.consumer)
    with pytest.raises(KeyboardInterrupt):
        operations.sync(scenario.consumer, config, LocalStore(scenario.store), "prod")
    monkeypatch.undo()

    assert snapshot(mesh) == before
    assert (scenario.consumer / "packages.yml").read_text() == packages
    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")


def test_sync_interrupted_while_swapping(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing to move the new package into place keeps the old one."""
    scenario.full_cycle()
    mesh = scenario.consumer / ".xref"
    package = mesh / PRODUCER
    before = snapshot(mesh)
    scenario.edit(
        PRODUCER, "models/marts/_marts.yml", "One row per order.", "Orders, one row each."
    )
    scenario.build_and_publish()

    real_rename = Path.rename

    def fail_into_place(self: Path, target: Any) -> Path:
        if self.name.startswith(f".{PRODUCER}-") and Path(target) == package:
            raise KeyboardInterrupt
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_into_place)
    config = load_config(scenario.consumer)
    with pytest.raises(KeyboardInterrupt):
        operations.sync(scenario.consumer, config, LocalStore(scenario.store), "prod")
    monkeypatch.undo()

    assert snapshot(mesh) == before
    scenario.dbt(CONSUMER, "deps")
    scenario.dbt(CONSUMER, "build")


def test_publish_interrupted_mid_write(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario.full_cycle()
    before = snapshot(scenario.store)
    scenario.edit(
        PRODUCER, "models/marts/_marts.yml", "One row per order.", "Orders, one row each."
    )
    scenario.dbt(PRODUCER, "build")

    import xref.store

    def interrupt(src: str, dst: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(xref.store.os, "replace", interrupt)
    with pytest.raises(KeyboardInterrupt):
        operations.publish(
            scenario.producer / "target" / "manifest.json", LocalStore(scenario.store), "prod"
        )
    monkeypatch.undo()

    # Nothing half-written, and no temp files left beside the objects.
    assert snapshot(scenario.store) == before
    publish(scenario)
    scenario.sync_and_build()
    assert (
        "Orders, one row each."
        in (scenario.consumer / ".xref" / PRODUCER / "models" / "_xref_models.yml").read_text()
    )
