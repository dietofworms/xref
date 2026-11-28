"""Which upstream models a consumer uses, as recorded by `xref publish`.

After a build, a consumer's own manifest says which of its resources depend on
which stub models. `xref publish` writes that, one report per upstream, under
the upstream's prefix in the store. Producers read the reports with
`xref impact`, and `xref diff` uses them to name the consumers a breaking
change would hit.

Usage is model-level: xref records that `customer_segments` refs
`dim_customers`, not which columns it selects.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from xref._typing import as_mapping
from xref.config import Config
from xref.errors import XrefError
from xref.manifest import Dependent, Manifest, ModelVersion
from xref.store import ManifestStore, consumers_prefix

FORMAT_VERSION = 1
MARKER_FILE = ".xref.json"


class UsedBy(BaseModel):
    model_config = ConfigDict(extra="ignore")

    unique_id: str
    pinned: bool = False
    """True when the ref names a version with `v=`."""


class UsedModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    version: ModelVersion | None = None
    """The version the consumer's refs resolved to when it last built."""
    used_by: list[UsedBy]


class UsageReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    format_version: Literal[1] = FORMAT_VERSION
    consumer: str
    consumer_environment: str
    upstream: str
    upstream_environment: str
    dbt_version: str
    generated_at: str
    published_at: str
    models: list[UsedModel]

    def uses(self, name: str) -> list[UsedModel]:
        return [m for m in self.models if m.name == name]


@dataclass
class UpstreamSync:
    """What the consumer last synced for one upstream, from the stub package marker."""

    name: str
    environment: str


def synced_upstreams(project_dir: Path, config: Config) -> tuple[list[UpstreamSync], list[str]]:
    """The upstream environments this consumer last synced, with warnings for any never synced."""
    found: list[UpstreamSync] = []
    warnings: list[str] = []
    for upstream in config.projects:
        marker = project_dir / config.mesh_dir / upstream.name / MARKER_FILE
        try:
            data = as_mapping(yaml.safe_load(marker.read_text(encoding="utf-8")))
        except FileNotFoundError:
            warnings.append(
                f"{upstream.name} has not been synced here; run `xref sync` before publishing usage."
            )
            continue
        except (OSError, yaml.YAMLError) as exc:
            raise XrefError(f"Could not read {marker}: {exc}") from None
        environment = data.get("environment") if data is not None else None
        if not isinstance(environment, str):
            raise XrefError(f"{marker} does not say which environment was synced.")
        found.append(UpstreamSync(upstream.name, environment))
    return found, warnings


def build_usage(
    manifest: Manifest,
    consumer_environment: str,
    upstream: UpstreamSync,
    now: datetime | None = None,
) -> UsageReport:
    uses: dict[tuple[str, str], UsedModel] = {}
    for dependent in manifest.dependents:
        for parent in dependent.depends_on:
            parsed = _parse_model_id(parent, upstream.name)
            if parsed is None:
                continue
            name, version = parsed
            key = (name, str(version))
            used = uses.setdefault(key, UsedModel(name=name, version=version, used_by=[]))
            used.used_by.append(
                UsedBy(
                    unique_id=dependent.unique_id,
                    pinned=_pinned(dependent, upstream.name, name, version),
                )
            )
    return UsageReport(
        consumer=manifest.project_name,
        consumer_environment=consumer_environment,
        upstream=upstream.name,
        upstream_environment=upstream.environment,
        dbt_version=manifest.metadata.dbt_version,
        generated_at=manifest.metadata.generated_at,
        published_at=(now or datetime.now(UTC)).isoformat(),
        models=sorted(uses.values(), key=lambda m: (m.name, str(m.version))),
    )


def read_usage(
    store: ManifestStore, upstream: str, upstream_environment: str
) -> tuple[list[UsageReport], list[str]]:
    """Every consumer's report for one upstream environment, with a warning for each
    report that could not be read. Unreadable reports are skipped, not fatal."""
    reports: list[UsageReport] = []
    warnings: list[str] = []
    for key in store.list(consumers_prefix(upstream, upstream_environment)):
        if not key.endswith(".json"):
            continue
        data = store.read(key)
        if data is None:
            continue
        location = store.describe(key)
        newer = _newer_format(data)
        if newer is not None:
            warnings.append(
                f"Skipped {location}: written by a newer xref (usage format {newer}). "
                "Upgrade xref to read it."
            )
            continue
        try:
            report = UsageReport.model_validate_json(data)
        except ValueError as exc:
            first = str(exc).splitlines()[0]
            warnings.append(f"Skipped {location}: not a usage report xref can read ({first}).")
            continue
        if report.models:
            reports.append(report)
    return sorted(reports, key=lambda r: (r.consumer, r.consumer_environment)), warnings


def _newer_format(data: bytes) -> int | None:
    try:
        raw = as_mapping(json.loads(data))
    except ValueError:
        return None
    version = raw.get("format_version") if raw is not None else None
    if isinstance(version, int) and not isinstance(version, bool) and version > FORMAT_VERSION:
        return version
    return None


def _parse_model_id(unique_id: str, upstream: str) -> tuple[str, ModelVersion | None] | None:
    """`model.core.orders` -> ("orders", None); `model.core.orders.v2` -> ("orders", 2)."""
    parts = unique_id.split(".")
    if len(parts) < 3 or parts[0] != "model" or parts[1] != upstream:
        return None
    name = parts[2]
    if len(parts) == 3:
        return name, None
    rest = ".".join(parts[3:])
    if not rest.startswith("v"):
        return None
    return name, _version(rest[1:])


def _version(text: str) -> ModelVersion:
    """The version as dbt wrote it in the unique id. Only plain integers become ints:
    dbt keeps `1.50` and `1.5` apart (and writes float versions as strings), so
    converting them would merge two versions into one."""
    try:
        number = int(text)
    except ValueError:
        return text
    return number if str(number) == text else text


def _pinned(dependent: Dependent, upstream: str, name: str, version: ModelVersion | None) -> bool:
    if version is None:
        return False
    return any(
        ref.name == name
        and ref.package in (upstream, None)
        and ref.version is not None
        and str(ref.version) == str(version)
        for ref in dependent.refs
    )
