from __future__ import annotations

from datetime import date
from typing import Any

from tests.conftest import manifest_dict, model_node
from xref.diff import Change, Severity, diff_published, has_breaking
from xref.manifest import parse_manifest
from xref.published import PublishedManifest, from_manifest

TODAY = date(2026, 11, 28)


def _published(*nodes: dict[str, Any]) -> PublishedManifest:
    published, _ = from_manifest(parse_manifest(manifest_dict(*nodes)), "prod")
    return published


def _diff(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[Change]:
    return diff_published(_published(*old), _published(*new), TODAY)


def _messages(changes: list[Change], severity: Severity) -> list[str]:
    return [f"{c.target}: {c.message}" for c in changes if c.severity == severity]


def test_identical_manifests_have_no_changes() -> None:
    node = model_node("orders", columns=[("id", "integer"), ("amount", "decimal")])
    assert _diff([node], [node]) == []


def test_removed_model_is_breaking_for_every_ref() -> None:
    changes = _diff([model_node("orders"), model_node("customers")], [model_node("orders")])
    assert _messages(changes, Severity.BREAKING) == ["customers: model removed or no longer public"]
    assert changes[0].affects("customers", None, pinned=False)
    assert changes[0].affects("customers", 2, pinned=True)


def test_model_made_private_is_breaking() -> None:
    changes = _diff([model_node("orders")], [model_node("orders", access="protected")])
    assert has_breaking(changes)


def test_column_changes() -> None:
    old = model_node("orders", columns=[("id", "integer"), ("email", "varchar"), ("amt", "int")])
    new = model_node("orders", columns=[("ID", "INTEGER"), ("amt", "bigint"), ("note", "text")])
    changes = _diff([old], [new])
    assert _messages(changes, Severity.BREAKING) == [
        "orders: column email removed",
        "orders: column amt type changed from int to bigint",
    ]
    assert _messages(changes, Severity.CHANGE) == ["orders: column note added"]


def test_type_spelling_differences_are_not_breaking() -> None:
    old = model_node("orders", columns=[("amt", "decimal(12, 2)"), ("x", "double precision")])
    new = model_node("orders", columns=[("amt", "DECIMAL(12,2)"), ("x", "Double  Precision")])
    assert _diff([old], [new]) == []
    changed = model_node("orders", columns=[("amt", "decimal(12,3)"), ("x", "double precision")])
    assert has_breaking(_diff([old], [changed]))


def test_undocumented_types_and_columns_are_not_breaking() -> None:
    old = model_node("orders", columns=[("id", None), ("amt", "int")])
    new = model_node("orders", columns=[("id", "integer"), ("amt", None)])
    assert _diff([old], [new]) == []
    # A model whose YAML documents no columns says nothing about removals.
    old_node = model_node("orders", columns=[("id", "integer")])
    new_node = model_node("orders")
    new_node["columns"] = {}
    assert _diff([old_node], [new_node]) == []


def test_relation_move_is_not_breaking() -> None:
    old = model_node("orders")
    new = model_node("orders")
    new["relation_name"] = '"warehouse"."marts"."orders"'
    changes = _diff([old], [new])
    assert not has_breaking(changes)
    assert "relation moved" in changes[0].message


def _versioned(
    version: int,
    latest: int,
    columns: list[tuple[str, str | None]],
    deprecation_date: str | None = None,
) -> dict[str, Any]:
    return model_node(
        "tiers",
        version=version,
        latest_version=latest,
        columns=columns,
        deprecation_date=deprecation_date,
    )


def test_adding_a_version_for_a_breaking_change_is_not_breaking() -> None:
    v1 = _versioned(1, 1, [("id", "integer"), ("tier", "text")])
    changes = _diff(
        [v1],
        [
            _versioned(1, 1, [("id", "integer"), ("tier", "text")]),
            _versioned(2, 1, [("id", "integer")]),
        ],
    )
    assert not has_breaking(changes)
    assert _messages(changes, Severity.CHANGE) == ["tiers (v2, pinned refs): version added"]


def test_moving_latest_to_a_new_version_breaks_refs_by_name_only() -> None:
    old = [_versioned(1, 1, [("id", "integer"), ("tier", "text")])]
    new = [
        _versioned(1, 2, [("id", "integer"), ("tier", "text")]),
        _versioned(2, 2, [("id", "integer")]),
    ]
    changes = _diff(old, new)
    breaking = [c for c in changes if c.severity == Severity.BREAKING]
    assert [c.message for c in breaking] == ["column tier removed"]
    (removed,) = breaking
    assert removed.affects("tiers", 1, pinned=False)  # resolved to v1 before
    assert not removed.affects("tiers", 1, pinned=True)  # pinned to v1: unchanged
    assert any("now resolve to v2 (was v1)" in c.message for c in changes)


def test_removing_a_version_breaks_pinned_refs_only() -> None:
    old = [_versioned(1, 2, [("id", "integer")]), _versioned(2, 2, [("id", "integer")])]
    new = [_versioned(2, 2, [("id", "integer")])]
    (change,) = _diff(old, new)
    assert change.severity == Severity.BREAKING
    assert change.target == "tiers (v1, pinned refs)"
    assert change.affects("tiers", 1, pinned=True)
    assert not change.affects("tiers", 2, pinned=False)


def test_removing_a_version_past_its_deprecation_date_is_not_breaking() -> None:
    old = [
        _versioned(1, 2, [("id", "integer")], deprecation_date="2026-11-01"),
        _versioned(2, 2, [("id", "integer")]),
    ]
    new = [_versioned(2, 2, [("id", "integer")])]
    (change,) = _diff(old, new)
    assert change.severity == Severity.CHANGE
    assert "after its deprecation date 2026-11-01" in change.message


def test_column_change_in_the_latest_version_hits_both_kinds_of_ref() -> None:
    old = [_versioned(1, 1, [("id", "integer"), ("tier", "text")])]
    new = [_versioned(1, 1, [("id", "integer")])]
    (change,) = _diff(old, new)
    assert change.affects("tiers", 1, pinned=True)
    assert change.affects("tiers", 1, pinned=False)


def test_refs_by_name_are_hit_whatever_version_they_last_resolved_to() -> None:
    # The consumer last built when v1 was latest (or the model was unversioned);
    # v2 is latest now and loses a column, so its refs by name break on resync.
    old = [
        _versioned(1, 2, [("id", "integer"), ("tier", "text")]),
        _versioned(2, 2, [("id", "integer"), ("tier", "text")]),
    ]
    new = [
        _versioned(1, 2, [("id", "integer"), ("tier", "text")]),
        _versioned(2, 2, [("id", "integer")]),
    ]
    (change,) = _diff(old, new)
    assert change.target == "tiers (v2)"
    assert change.affects("tiers", 1, pinned=False)
    assert change.affects("tiers", None, pinned=False)
    assert not change.affects("tiers", 1, pinned=True)


def test_becoming_versioned_keeps_refs_by_name_working() -> None:
    old = [model_node("tiers", columns=[("id", "integer")])]
    new = [_versioned(1, 1, [("id", "integer")])]
    changes = _diff(old, new)
    assert not has_breaking(changes)


def test_quoted_field_names_in_types_are_compared_exactly() -> None:
    old = model_node("orders", columns=[("s", 'STRUCT("a, b" INTEGER)')])
    renamed = model_node("orders", columns=[("s", 'STRUCT("a,b" INTEGER)')])
    recased = model_node("orders", columns=[("s", 'STRUCT("A, b" INTEGER)')])
    respaced = model_node("orders", columns=[("s", 'struct( "a, b"  integer )')])
    assert has_breaking(_diff([old], [renamed]))
    assert has_breaking(_diff([old], [recased]))
    assert _diff([old], [respaced]) == []
