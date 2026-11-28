"""Compare two published manifests and classify what changed for consumers.

A consumer refs a model either by name, which resolves to the latest version
(or to the model itself when it is unversioned), or pinned with `v=`. A change
is breaking when a ref that compiled before can stop compiling or stop
returning a column it used to: a model or pinned version disappears, a column
disappears, or a declared column type changes. Added models, versions and
columns, description edits and relation moves are not breaking, because
consumers resync before every build.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from xref.manifest import ModelVersion
from xref.published import PublishedColumn, PublishedManifest, PublishedModel


class Severity(StrEnum):
    BREAKING = "breaking"
    CHANGE = "change"


@dataclass(frozen=True)
class Change:
    severity: Severity
    model: str
    message: str
    version: ModelVersion | None = None
    """The version the change is to, or None for the model as a whole."""
    by_name: bool = True
    """Hits refs without `v=` (that resolve to `version`, when one is set)."""
    pinned: bool = True
    """Hits refs with `v=` (to `version`, when one is set)."""

    @property
    def target(self) -> str:
        if self.version is None:
            return self.model
        suffix = "" if self.by_name else ", pinned refs"
        return f"{self.model} (v{self.version}{suffix})"

    def affects(self, name: str, version: ModelVersion | None, pinned: bool) -> bool:
        """Whether a consumer ref to `name`, resolved to `version`, is hit by this change."""
        if name != self.model or not (self.pinned if pinned else self.by_name):
            return False
        # A ref without `v=` resolves to the latest version at every build, so it
        # is hit whichever version it resolved to when the consumer last reported.
        return self.version is None or not pinned or str(version) == str(self.version)


def diff_published(
    old: PublishedManifest, new: PublishedManifest, today: date | None = None
) -> list[Change]:
    today = today or date.today()
    changes: list[Change] = []
    old_by_name = _by_name(old.models)
    new_by_name = _by_name(new.models)

    for name, before in old_by_name.items():
        after = new_by_name.get(name)
        if after is None:
            changes.append(Change(Severity.BREAKING, name, "model removed or no longer public"))
            continue
        changes.extend(_diff_model(name, before, after, today))

    for name in new_by_name.keys() - old_by_name.keys():
        changes.append(Change(Severity.CHANGE, name, "model added"))

    return sorted(changes, key=lambda c: (c.severity != Severity.BREAKING, c.model, str(c.version)))


def has_breaking(changes: list[Change]) -> bool:
    return any(c.severity == Severity.BREAKING for c in changes)


def _diff_model(
    name: str, before: list[PublishedModel], after: list[PublishedModel], today: date
) -> list[Change]:
    changes: list[Change] = []
    old_versions = {m.version: m for m in before if m.version is not None}
    new_versions = {m.version: m for m in after if m.version is not None}
    old_default, new_default = _default(before), _default(after)

    # Pinned refs: every version that existed must still exist with its columns.
    for version, old_model in old_versions.items():
        new_model = new_versions.get(version)
        if new_model is None:
            if _past(old_model.deprecation_date, today):
                changes.append(
                    Change(
                        Severity.CHANGE,
                        name,
                        f"version removed after its deprecation date {old_model.deprecation_date}",
                        version,
                        by_name=False,
                    )
                )
            else:
                changes.append(
                    Change(Severity.BREAKING, name, "version removed", version, by_name=False)
                )
            continue
        # Refs by name hit this version too when it is the latest before and after.
        shared_default = version == old_default.version == new_default.version
        changes.extend(
            _diff_columns(name, old_model, new_model, version, by_name=shared_default, pinned=True)
        )
    for version in new_versions.keys() - old_versions.keys():
        changes.append(Change(Severity.CHANGE, name, "version added", version, by_name=False))

    # Refs by name: compare what they resolve to. When both sides resolve to the
    # same version, the pinned comparison above already covered it.
    if old_default.version != new_default.version or old_default.version is None:
        if old_default.version != new_default.version:
            changes.append(
                Change(
                    Severity.CHANGE,
                    name,
                    f"refs by name now resolve to {_label(new_default.version)} "
                    f"(was {_label(old_default.version)})",
                    pinned=False,
                )
            )
        changes.extend(
            _diff_columns(name, old_default, new_default, None, by_name=True, pinned=False)
        )

    if old_default.relation_name != new_default.relation_name:
        changes.append(
            Change(
                Severity.CHANGE,
                name,
                f"relation moved from {old_default.relation_name} to {new_default.relation_name}",
                pinned=False,
            )
        )
    return changes


def _diff_columns(
    name: str,
    before: PublishedModel,
    after: PublishedModel,
    version: ModelVersion | None,
    *,
    by_name: bool,
    pinned: bool,
) -> list[Change]:
    changes: list[Change] = []
    old_cols = _columns(before.columns)
    new_cols = _columns(after.columns)
    # A model with no documented columns tells us nothing about its columns.
    if not old_cols or not new_cols:
        return changes
    for key, old_col in old_cols.items():
        new_col = new_cols.get(key)
        if new_col is None:
            changes.append(
                Change(
                    Severity.BREAKING,
                    name,
                    f"column {old_col.name} removed",
                    version,
                    by_name=by_name,
                    pinned=pinned,
                )
            )
        elif (
            old_col.data_type
            and new_col.data_type
            and _type(old_col.data_type) != _type(new_col.data_type)
        ):
            changes.append(
                Change(
                    Severity.BREAKING,
                    name,
                    f"column {old_col.name} type changed from {old_col.data_type} to {new_col.data_type}",
                    version,
                    by_name=by_name,
                    pinned=pinned,
                )
            )
    for key in new_cols.keys() - old_cols.keys():
        changes.append(
            Change(
                Severity.CHANGE,
                name,
                f"column {new_cols[key].name} added",
                version,
                by_name=by_name,
                pinned=pinned,
            )
        )
    return changes


def _by_name(models: list[PublishedModel]) -> dict[str, list[PublishedModel]]:
    grouped: dict[str, list[PublishedModel]] = {}
    for model in models:
        grouped.setdefault(model.name, []).append(model)
    return grouped


def _default(versions: list[PublishedModel]) -> PublishedModel:
    """The model a ref without `v=` resolves to."""
    latest = versions[0].latest_version
    return next((v for v in versions if v.version == latest), versions[-1])


def _columns(columns: list[PublishedColumn]) -> dict[str, PublishedColumn]:
    # Warehouses differ on identifier case; dbt keeps whatever the YAML says.
    return {c.name.lower(): c for c in columns}


_PUNCTUATION_SPACE = re.compile(r"\s*([(),<>\[\]])\s*")
# Quoted identifiers and string literals, kept exactly as written.
_QUOTED = re.compile(r"(\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'|`[^`]*`)")


def _type(data_type: str) -> str:
    # `decimal(12, 2)` and `DECIMAL(12,2)` are the same type; `double precision` keeps
    # its space. Inside quotes nothing changes: `STRUCT("a, b" INT)` names field `a, b`.
    parts = _QUOTED.split(data_type)
    out: list[str] = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(part)
        else:
            spaced = " ".join(part.lower().split())
            out.append(_PUNCTUATION_SPACE.sub(r"\1", spaced))
    return "".join(out)


def _label(version: ModelVersion | None) -> str:
    return "the unversioned model" if version is None else f"v{version}"


def _past(deprecation_date: str | None, today: date) -> bool:
    if not deprecation_date:
        return False
    try:
        return date.fromisoformat(deprecation_date[:10]) < today
    except ValueError:
        return False
