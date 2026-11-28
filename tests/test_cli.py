from __future__ import annotations

import json
import shutil
from pathlib import Path, PurePosixPath

import pytest
import yaml
from typer.testing import CliRunner

from tests.conftest import manifest_dict, model_node, write_manifest
from xref import operations
from xref.cli import app

runner = CliRunner()


def _producer(tmp_path: Path, name: str = "core", relation_schema: str = "analytics") -> Path:
    project = tmp_path / name
    project.mkdir()
    (project / "dbt_project.yml").write_text(f"name: {name}\n")
    node = model_node("orders", project=name)
    node["relation_name"] = f'"warehouse"."{relation_schema}"."orders"'
    write_manifest(project / "target" / "manifest.json", manifest_dict(node, project=name))
    return project


def _consumer(tmp_path: Path, config: str) -> Path:
    project = tmp_path / "consumer"
    project.mkdir()
    (project / "dbt_project.yml").write_text("name: consumer\n")
    (project / "xref.yml").write_text(config)
    return project


def _run(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_publish_then_sync(tmp_path: Path) -> None:
    store = tmp_path / "store"
    producer = _producer(tmp_path)
    out = _run("publish", "--project-dir", str(producer), "--store", str(store))
    assert "Published 1 public model(s) from core (prod)" in out

    published = json.loads((store / "core" / "prod" / "manifest.json").read_text())
    assert published["format_version"] == 1
    assert [m["name"] for m in published["models"]] == ["orders"]

    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    out = _run("sync", "--project-dir", str(consumer))
    assert "Synced core (prod" in out
    assert "run `dbt deps` next" in out

    sql = (consumer / ".xref" / "core" / "models" / "orders.sql").read_text()
    assert 'select * from "warehouse"."analytics"."orders"' in sql
    packages = yaml.safe_load((consumer / "packages.yml").read_text())
    assert packages == {"packages": [{"local": ".xref/core"}]}

    # A second sync changes nothing in packages.yml and does not ask for deps again.
    out = _run("sync", "--project-dir", str(consumer))
    assert "dbt deps" not in out


def test_dev_falls_back_to_prod_then_prefers_dev(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")

    _run("sync", "--project-dir", str(consumer), "--env", "dev")
    marker = yaml.safe_load((consumer / ".xref" / "core" / ".xref.json").read_text())
    assert marker["environment"] == "prod"

    shutil.rmtree(tmp_path / "core")
    dev_producer = _producer(tmp_path, relation_schema="dbt_dev")
    _run("publish", "--project-dir", str(dev_producer), "--store", str(store), "--env", "dev")
    _run("sync", "--project-dir", str(consumer), "--env", "dev")
    sql = (consumer / ".xref" / "core" / "models" / "orders.sql").read_text()
    assert '"dbt_dev"' in sql


def test_store_and_env_from_environment_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("XREF_STORE", str(store))
    monkeypatch.setenv("XREF_ENV", "staging")
    _run("publish", "--project-dir", str(_producer(tmp_path)))
    assert (store / "core" / "staging" / "manifest.json").exists()


def test_sync_reports_missing_manifest(tmp_path: Path) -> None:
    consumer = _consumer(tmp_path, f"store: {tmp_path / 'store'}\nprojects: [core]\n")
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer), "--env", "dev"])
    assert result.exit_code == 1
    assert "No published manifest for core" in result.output
    assert "core/dev/manifest.json" in result.output
    assert "core/prod/manifest.json" in result.output


def test_sync_removes_packages_dropped_from_config(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path, "core")), "--store", str(store))
    _run("publish", "--project-dir", str(_producer(tmp_path, "finance")), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core, finance]\n")
    _run("sync", "--project-dir", str(consumer))

    (consumer / "xref.yml").write_text(f"store: {store}\nprojects: [core]\n")
    out = _run("sync", "--project-dir", str(consumer))
    assert "Removed stub package for finance" in out
    assert not (consumer / ".xref" / "finance").exists()
    packages = yaml.safe_load((consumer / "packages.yml").read_text())
    assert packages == {"packages": [{"local": ".xref/core"}]}

    # Dropping the last project leaves a valid, empty list, and adding it back works.
    (consumer / "xref.yml").write_text(f"store: {store}\nprojects: [finance]\n")
    _run("sync", "--project-dir", str(consumer))
    packages = yaml.safe_load((consumer / "packages.yml").read_text())
    assert packages == {"packages": [{"local": ".xref/finance"}]}


def test_sync_removes_packages_left_under_an_old_mesh_dir(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path, "core")), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))

    (consumer / "xref.yml").write_text(f"store: {store}\nprojects: [core]\nmesh_dir: vendor/xref\n")
    out = _run("sync", "--project-dir", str(consumer))
    assert "Removed old stub package .xref/core" in out
    assert "no longer in xref.yml" not in out
    assert not (consumer / ".xref" / "core").exists()
    assert (consumer / "vendor" / "xref" / "core" / "models" / "orders.sql").exists()
    packages = yaml.safe_load((consumer / "packages.yml").read_text())
    # Two entries for one package name would make `dbt deps` fail.
    assert packages == {"packages": [{"local": "vendor/xref/core"}]}


def test_sync_leaves_other_local_packages_alone(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path, "core")), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    (consumer / "vendor" / "utils").mkdir(parents=True)
    (consumer / "packages.yml").write_text(
        "packages:\n  - local: vendor/utils\n  - local: ../shared\n"
    )
    _run("sync", "--project-dir", str(consumer))
    _run("sync", "--project-dir", str(consumer))
    packages = yaml.safe_load((consumer / "packages.yml").read_text())
    assert {"local": "vendor/utils"} in packages["packages"]
    assert {"local": "../shared"} in packages["packages"]
    assert (consumer / "vendor" / "utils").exists()


def test_sync_will_not_overwrite_a_folder_it_did_not_create(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    (consumer / ".xref" / "core").mkdir(parents=True)
    (consumer / ".xref" / "core" / "mine.sql").write_text("select 1")

    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    assert result.exit_code == 1
    assert "not created by xref" in result.output
    assert (consumer / ".xref" / "core" / "mine.sql").exists()


def test_project_cannot_be_its_own_upstream(tmp_path: Path) -> None:
    consumer = _consumer(tmp_path, f"store: {tmp_path}\nprojects: [consumer]\n")
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    assert result.exit_code == 1
    assert "own name" in result.output


def test_missing_store_is_explained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XREF_STORE", raising=False)
    result = runner.invoke(app, ["publish", "--project-dir", str(_producer(tmp_path))])
    assert result.exit_code == 1
    assert "No store configured" in result.output


def test_failed_fetch_leaves_existing_packages_untouched(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path, "core")), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    marker = consumer / ".xref" / "core" / ".xref.json"
    before = marker.read_text()

    (consumer / "xref.yml").write_text(f"store: {store}\nprojects: [core, missing]\n")
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    assert result.exit_code == 1
    assert "No published manifest for missing" in result.output
    assert marker.read_text() == before


# --- diff, usage and impact ------------------------------------------------


def _consumer_build(consumer: Path, *parents: str, pinned: int | None = None) -> None:
    """Write a consumer manifest whose `segments` model refs the given upstream models."""
    node = model_node("segments", project="consumer", access="protected")
    node["depends_on"] = {"nodes": list(parents), "macros": []}
    node["refs"] = [
        {"name": p.split(".")[2], "package": p.split(".")[1], "version": pinned} for p in parents
    ]
    data = manifest_dict(node, project="consumer")
    data["exposures"] = {
        "exposure.consumer.churn_dashboard": {
            "package_name": "consumer",
            "depends_on": {"nodes": ["model.consumer.segments", *parents]},
            "refs": [],
        }
    }
    write_manifest(consumer / "target" / "manifest.json", data)


def _rebuild_producer(project: Path, columns: list[tuple[str, str | None]]) -> None:
    node = model_node("orders", project="core", columns=columns)
    write_manifest(project / "target" / "manifest.json", manifest_dict(node, project="core"))


def test_publish_keeps_history(tmp_path: Path) -> None:
    store = tmp_path / "store"
    producer = _producer(tmp_path)
    _run("publish", "--project-dir", str(producer), "--store", str(store))
    _run("publish", "--project-dir", str(producer), "--store", str(store))
    history = sorted((store / "core" / "prod" / "history").iterdir())
    assert len(history) == 2
    assert history[-1].read_bytes() == (store / "core" / "prod" / "manifest.json").read_bytes()


def test_diff_with_nothing_published(tmp_path: Path) -> None:
    out = _run("diff", "--project-dir", str(_producer(tmp_path)), "--store", str(tmp_path / "s"))
    assert "Nothing published for core" in out


def test_diff_fails_on_an_empty_published_manifest(tmp_path: Path) -> None:
    store = tmp_path / "store"
    producer = _producer(tmp_path)
    _run("publish", "--project-dir", str(producer), "--store", str(store))
    (store / "core" / "prod" / "manifest.json").write_bytes(b"")
    result = runner.invoke(app, ["diff", "--project-dir", str(producer), "--store", str(store)])
    assert result.exit_code == 1
    assert "is not a manifest xref can read" in result.output


def test_failed_swap_keeps_the_old_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    package = consumer / ".xref" / "core"
    before = {p.relative_to(package): p.read_bytes() for p in package.rglob("*") if p.is_file()}

    real_rename = Path.rename

    def fail_into_place(self: Path, target: Path) -> Path:
        if self.name.startswith(".core-") and Path(target) == package:
            raise OSError("disk full")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_into_place)
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    monkeypatch.undo()
    assert result.exit_code != 0
    after = {p.relative_to(package): p.read_bytes() for p in package.rglob("*") if p.is_file()}
    assert after == before
    assert sorted(p.name for p in package.parent.iterdir()) == ["core"]


def test_sync_clears_leftover_staging_folders_quietly(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    mesh = consumer / ".xref"
    shutil.copytree(mesh / "core", mesh / ".core-abcd1234")
    shutil.copytree(mesh / "core", mesh / ".core.old-x_y_z123")
    (mesh / ".keep-me").mkdir()
    out = _run("sync", "--project-dir", str(consumer))
    assert "Removed" not in out
    assert sorted(p.name for p in mesh.iterdir()) == [".keep-me", "core"]


def test_consumer_usage_flows_into_impact_and_diff(tmp_path: Path) -> None:
    store = tmp_path / "store"
    producer = _producer(tmp_path)
    _rebuild_producer(producer, [("id", "integer"), ("email", "varchar")])
    _run("publish", "--project-dir", str(producer), "--store", str(store))

    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    _consumer_build(consumer, "model.core.orders")
    out = _run("publish", "--project-dir", str(consumer))
    # A pure consumer publishes usage, not an empty manifest, and no warning about it.
    assert "Published" not in out
    assert "Recorded use of 1 model(s) from core (prod)" in out
    assert not (store / "consumer").exists()
    report = json.loads(
        (store / "core" / "prod" / "consumers" / "consumer" / "prod.json").read_text()
    )
    assert report["models"] == [
        {
            "name": "orders",
            "version": None,
            "used_by": [
                {"unique_id": "exposure.consumer.churn_dashboard", "pinned": False},
                {"unique_id": "model.consumer.segments", "pinned": False},
            ],
        }
    ]

    out = _run("impact", "orders", "--project-dir", str(producer), "--store", str(store))
    assert "consumer (prod, reported" in out
    assert "orders <- model.consumer.segments" in out
    assert "1 consumer project(s) use core.orders (prod)." in out

    # The producer drops a column: diff names the consumer and fails.
    _rebuild_producer(producer, [("id", "integer")])
    result = runner.invoke(app, ["diff", "--project-dir", str(producer), "--store", str(store)])
    assert result.exit_code == 1, result.output
    assert "orders: column email removed" in result.output
    assert (
        "used by consumer (prod): exposure.consumer.churn_dashboard, model.consumer.segments"
        in result.output
    )

    out = _run("diff", "--project-dir", str(producer), "--store", str(store), "--allow-breaking")
    assert "1 breaking change(s)" in out

    # Publishing anyway warns.
    result = runner.invoke(app, ["publish", "--project-dir", str(producer), "--store", str(store)])
    assert result.exit_code == 0, result.output
    assert "breaking for consumers: orders: column email removed" in result.output


def test_consumer_that_stops_using_an_upstream_clears_its_report(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    _consumer_build(consumer, "model.core.orders")
    _run("publish", "--project-dir", str(consumer))
    _consumer_build(consumer)
    _run("publish", "--project-dir", str(consumer))
    out = _run("impact", "--project", "core", "--project-dir", str(consumer))
    assert "No consumer has reported using core (prod)" in out


def test_unsynced_upstream_is_a_warning(tmp_path: Path) -> None:
    store = tmp_path / "store"
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _consumer_build(consumer, "model.core.orders")
    result = runner.invoke(app, ["publish", "--project-dir", str(consumer)])
    assert result.exit_code == 0, result.output
    assert "core has not been synced here" in result.output


def test_pinned_refs_are_recorded(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    _consumer_build(consumer, "model.core.tiers.v1", pinned=1)
    _run("publish", "--project-dir", str(consumer))
    out = _run("impact", "--project", "core", "--project-dir", str(consumer))
    assert "tiers v1, pinned <- model.consumer.segments" in out


def test_sync_leaves_unmarked_folders_that_look_like_leftovers(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    lookalike = consumer / ".xref" / ".cache-20261128"
    lookalike.mkdir()
    (lookalike / "data.txt").write_text("not xref's")
    _run("sync", "--project-dir", str(consumer))
    assert (lookalike / "data.txt").exists()


def test_sync_never_follows_a_symlink_out_of_the_project(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    # An external folder that looks like an xref package, linked into the mesh dir.
    external = tmp_path / "elsewhere" / "shared"
    shutil.copytree(consumer / ".xref" / "core", external)
    (consumer / ".xref" / "shared").symlink_to(external, target_is_directory=True)
    _run("sync", "--project-dir", str(consumer))
    assert (external / ".xref.json").exists()


def test_sync_refuses_a_mesh_dir_inside_an_old_package(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    (consumer / "xref.yml").write_text(
        f"store: {store}\nprojects: [core]\nmesh_dir: .xref/core/mesh\n"
    )
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    assert result.exit_code == 1, result.output
    assert "overlaps the old package at .xref/core" in result.output
    # Nothing was written or deleted.
    assert (consumer / ".xref" / "core" / ".xref.json").exists()
    assert not (consumer / ".xref" / "core" / "mesh").exists()


def test_explicit_empty_projects_keeps_syncing(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    (consumer / "xref.yml").write_text(f"store: {store}\nprojects: []\n")
    assert "Removed stub package for core" in _run("sync", "--project-dir", str(consumer))
    _run("sync", "--project-dir", str(consumer))  # still fine with nothing left
    # Leaving `projects` out altogether is still a mistake worth reporting.
    (consumer / "xref.yml").write_text(f"store: {store}\n")
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    assert result.exit_code == 1
    assert "No upstream projects listed" in result.output


def test_interrupt_after_moving_the_old_package_aside_restores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    package = consumer / ".xref" / "core"
    real_rename = Path.rename

    def interrupt_after_backup(self: Path, target: Path) -> Path:
        moved = real_rename(self, target)
        if self == package:
            raise KeyboardInterrupt
        return moved

    monkeypatch.setattr(Path, "rename", interrupt_after_backup)
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    monkeypatch.undo()
    assert result.exit_code != 0
    assert (package / ".xref.json").exists()
    assert sorted(p.name for p in package.parent.iterdir()) == ["core"]


def test_omitted_projects_never_deletes_synced_packages(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    (consumer / "xref.yml").write_text(f"store: {store}\n")
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    assert result.exit_code == 1
    assert (consumer / ".xref" / "core" / ".xref.json").exists()
    assert ".xref/core" in (consumer / "packages.yml").read_text()


def test_sync_restores_a_backup_left_by_a_killed_swap(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    mesh = consumer / ".xref"
    # Killed between the renames: the package is only in its backup.
    (mesh / "core").rename(mesh / ".core.old-abcd1234")
    _run("sync", "--project-dir", str(consumer))
    assert sorted(p.name for p in mesh.iterdir()) == ["core"]
    assert (mesh / "core" / ".xref.json").exists()


def test_backup_is_kept_when_the_replacement_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    _run("publish", "--project-dir", str(_producer(tmp_path)), "--store", str(store))
    consumer = _consumer(tmp_path, f"store: {store}\nprojects: [core]\n")
    _run("sync", "--project-dir", str(consumer))
    mesh = consumer / ".xref"
    (mesh / "core").rename(mesh / ".core.old-abcd1234")

    def fail(*_: object) -> dict[PurePosixPath, str]:
        raise OSError("disk full")

    monkeypatch.setattr(operations, "render_stub_package", fail)
    result = runner.invoke(app, ["sync", "--project-dir", str(consumer)])
    monkeypatch.undo()
    assert result.exit_code != 0
    # The backup went back into place before the failed write, so a good package remains.
    assert (mesh / "core" / ".xref.json").exists()
