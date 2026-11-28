from __future__ import annotations

from tests.conftest import manifest_dict
from xref.manifest import parse_manifest
from xref.usage import UpstreamSync, build_usage


def _consumer(*refs: tuple[str, str | None]) -> dict[str, object]:
    """A consumer manifest whose one model depends on `model.core.<id>` for each ref."""
    data = manifest_dict(project="mart")
    data["nodes"] = {
        "model.mart.m": {
            "resource_type": "model",
            "unique_id": "model.mart.m",
            "name": "m",
            "package_name": "mart",
            "schema": "mart",
            "depends_on": {"nodes": [f"model.core.{node}" for node, _ in refs]},
            "refs": [
                {"name": node.split(".")[0], "package": "core", "version": pin}
                for node, pin in refs
            ],
        }
    }
    return data


def test_versions_that_look_like_numbers_stay_distinct() -> None:
    # dbt keeps `1.5` and `1.50` as separate versions; usage must not merge them.
    manifest = parse_manifest(
        _consumer(("orders.v1.5", "1.5"), ("orders.v1.50", "1.50"), ("orders.v2", None))
    )
    report = build_usage(manifest, "prod", UpstreamSync("core", "prod"))
    assert [(m.version, [u.pinned for u in m.used_by]) for m in report.models] == [
        ("1.5", [True]),
        ("1.50", [True]),
        (2, [False]),
    ]
