from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from xref.config import Config, Upstream, load_config
from xref.errors import XrefError
from xref.packages import ensure_local_packages, remove_local_packages
from xref.store import FsspecStore, LocalStore, history_key, open_store

# --- config ---------------------------------------------------------------


def test_missing_config_is_empty(tmp_path: Path) -> None:
    assert load_config(tmp_path) == Config()


def test_projects_accept_plain_names(tmp_path: Path) -> None:
    (tmp_path / "xref.yml").write_text(
        "store: ./store\nprojects:\n  - core\n  - name: finance\n    environment: prod\n"
    )
    config = load_config(tmp_path)
    assert config.projects == [Upstream(name="core"), Upstream(name="finance", environment="prod")]


def test_unknown_config_keys_are_errors(tmp_path: Path) -> None:
    (tmp_path / "xref.yml").write_text("stor: typo\n")
    with pytest.raises(XrefError, match="stor"):
        load_config(tmp_path)


def test_invalid_project_name_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "xref.yml").write_text("projects:\n  - ../etc\n")
    with pytest.raises(XrefError, match="valid dbt project name"):
        load_config(tmp_path)


@pytest.mark.parametrize("mesh_dir", ["../outside", "/abs/path", ""])
def test_mesh_dir_must_stay_inside_project(tmp_path: Path, mesh_dir: str) -> None:
    (tmp_path / "xref.yml").write_text(f"mesh_dir: '{mesh_dir}'\n")
    with pytest.raises(XrefError, match="mesh_dir"):
        load_config(tmp_path)


def test_empty_environment_route_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "xref.yml").write_text("environments:\n  prod: [prod]\n  dev: []\n")
    with pytest.raises(XrefError, match=r"environments\.dev lists no upstream environments"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ("environments", "upstream", "env", "expected"),
    [
        ({}, Upstream(name="a"), "prod", ["prod"]),
        ({}, Upstream(name="a"), "dev", ["dev", "prod"]),
        ({"dev": ["staging", "prod"]}, Upstream(name="a"), "dev", ["staging", "prod"]),
        ({"dev": ["staging", "prod"]}, Upstream(name="a", environment="prod"), "dev", ["prod"]),
    ],
)
def test_environment_routing(
    environments: dict[str, list[str]], upstream: Upstream, env: str, expected: list[str]
) -> None:
    assert Config(environments=environments).environments_for(upstream, env) == expected


# --- stores ---------------------------------------------------------------


def test_local_store_round_trip(tmp_path: Path) -> None:
    store = LocalStore(tmp_path)
    assert store.read("core/prod/manifest.json") is None
    store.write("core/prod/manifest.json", b"{}")
    assert store.read("core/prod/manifest.json") == b"{}"
    assert list(tmp_path.rglob("*.tmp")) == []


def test_local_store_refuses_escaping_keys(tmp_path: Path) -> None:
    with pytest.raises(XrefError, match="escapes"):
        LocalStore(tmp_path / "store").write("../outside", b"x")


def test_fsspec_store_round_trip() -> None:
    store = open_store("memory://xref-test-bucket/prefix")
    assert isinstance(store, FsspecStore)
    assert store.read("core/prod/manifest.json") is None
    store.write("core/prod/manifest.json", b"{}")
    assert store.read("core/prod/manifest.json") == b"{}"
    assert store.describe("k") == "memory://xref-test-bucket/prefix/k"


def test_relative_local_store_resolves_against_project(tmp_path: Path) -> None:
    store = open_store("../shared", base_dir=tmp_path / "project")
    assert isinstance(store, LocalStore)
    assert store.root == tmp_path / "project" / ".." / "shared"


def test_unknown_scheme_gives_clear_error() -> None:
    with pytest.raises(XrefError, match="Cannot open store"):
        open_store("nosuchscheme://bucket")


# --- packages file --------------------------------------------------------


def _locals(path: Path) -> list[str]:
    return [p["local"] for p in yaml.safe_load(path.read_text())["packages"] if "local" in p]


def test_creates_packages_yml(tmp_path: Path) -> None:
    path, added = ensure_local_packages(tmp_path, [".xref/core"])
    assert path.name == "packages.yml"
    assert added == [".xref/core"]
    assert _locals(path) == [".xref/core"]


def test_inserts_into_existing_list_keeping_comments(tmp_path: Path) -> None:
    (tmp_path / "packages.yml").write_text(
        "# our packages\npackages:\n    - package: dbt-labs/dbt_utils  # keep\n      version: 1.3.0\n"
    )
    path, _ = ensure_local_packages(tmp_path, [".xref/core"])
    text = path.read_text()
    assert "# our packages" in text
    assert "# keep" in text
    assert "    - local: .xref/core\n" in text
    assert _locals(path) == [".xref/core"]


def test_existing_entry_is_left_alone(tmp_path: Path) -> None:
    original = "packages:\n  - local: ./.xref/core/\n"
    (tmp_path / "packages.yml").write_text(original)
    _, added = ensure_local_packages(tmp_path, [".xref/core"])
    assert added == []
    assert (tmp_path / "packages.yml").read_text() == original


def test_prefers_dependencies_yml_with_packages(tmp_path: Path) -> None:
    (tmp_path / "dependencies.yml").write_text("packages:\n  - package: x/y\n    version: 1.0.0\n")
    path, _ = ensure_local_packages(tmp_path, [".xref/core"])
    assert path.name == "dependencies.yml"
    assert not (tmp_path / "packages.yml").exists()


def test_adds_packages_key_to_dependencies_yml(tmp_path: Path) -> None:
    (tmp_path / "dependencies.yml").write_text("projects:\n  - name: other\n")
    path, _ = ensure_local_packages(tmp_path, [".xref/core"])
    assert path.name == "dependencies.yml"
    assert _locals(path) == [".xref/core"]


def test_flow_style_list_falls_back_to_instructions(tmp_path: Path) -> None:
    (tmp_path / "packages.yml").write_text("packages: [{package: x/y, version: 1.0.0}]\n")
    with pytest.raises(XrefError, match=r"local: \.xref/core"):
        ensure_local_packages(tmp_path, [".xref/core"])


def test_removes_only_the_named_entry(tmp_path: Path) -> None:
    (tmp_path / "packages.yml").write_text(
        "packages:\n  - package: x/y\n    version: 1.0.0\n  - local: .xref/core  # xref\n"
        "  - local: './.xref/finance'\n"
    )
    assert remove_local_packages(tmp_path, [".xref/finance"]) == [".xref/finance"]
    assert _locals(tmp_path / "packages.yml") == [".xref/core"]
    assert "# xref" in (tmp_path / "packages.yml").read_text()


def test_removing_last_entry_leaves_empty_list(tmp_path: Path) -> None:
    (tmp_path / "packages.yml").write_text("packages:\n  - local: .xref/core\n")
    remove_local_packages(tmp_path, [".xref/core"])
    assert yaml.safe_load((tmp_path / "packages.yml").read_text()) == {"packages": []}
    ensure_local_packages(tmp_path, [".xref/finance"])
    assert _locals(tmp_path / "packages.yml") == [".xref/finance"]


def test_multiline_entry_is_not_removed_silently(tmp_path: Path) -> None:
    original = "packages:\n  -\n    local: .xref/core\n"
    (tmp_path / "packages.yml").write_text(original)
    with pytest.raises(XrefError, match="Delete these entries"):
        remove_local_packages(tmp_path, [".xref/core"])
    assert (tmp_path / "packages.yml").read_text() == original


def test_local_store_lists_keys_under_a_prefix(tmp_path: Path) -> None:
    store = LocalStore(tmp_path)
    assert store.list("core/prod/consumers") == []
    store.write("core/prod/consumers/b/prod.json", b"{}")
    store.write("core/prod/consumers/a/dev.json", b"{}")
    store.write("core/prod/manifest.json", b"{}")
    assert store.list("core/prod/consumers") == [
        "core/prod/consumers/a/dev.json",
        "core/prod/consumers/b/prod.json",
    ]


def test_local_store_list_fails_when_the_store_directory_is_missing(tmp_path: Path) -> None:
    with pytest.raises(XrefError, match="does not exist"):
        LocalStore(tmp_path / "missing").list("core/prod/consumers")


def test_fsspec_store_lists_keys_under_a_prefix() -> None:
    store = open_store("memory://xref-list-bucket/prefix")
    assert store.list("core/prod/consumers") == []
    store.write("core/prod/consumers/a/prod.json", b"{}")
    store.write("core/prod/manifest.json", b"{}")
    assert store.list("core/prod/consumers") == ["core/prod/consumers/a/prod.json"]


def test_history_keys_sort_by_time_and_avoid_colons() -> None:
    first = history_key("core", "prod", "2026-11-28T02:00:00.000001+00:00")
    second = history_key("core", "prod", "2026-11-28T14:00:00+11:00")
    assert first == "core/prod/history/20261128T020000000001Z.json"
    assert ":" not in second
    assert first < second
