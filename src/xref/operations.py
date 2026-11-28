"""The operations behind the CLI: publish, sync, diff and impact."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from xref._typing import as_mapping
from xref.config import Config
from xref.diff import Change, diff_published
from xref.errors import XrefError
from xref.manifest import load_manifest
from xref.packages import ensure_local_packages, local_package_paths, remove_local_packages
from xref.published import PublishedManifest, from_manifest, parse_published
from xref.store import ManifestStore, history_key, manifest_key, usage_key
from xref.stubs import render_stub_package
from xref.usage import MARKER_FILE, UsageReport, build_usage, read_usage, synced_upstreams


@dataclass
class PublishResult:
    published: PublishedManifest
    location: str | None
    """Where the manifest went, or None when there was nothing to publish."""
    warnings: list[str]
    changes: list[Change] | None = None
    """Changes since the manifest it replaced, or None for a first publish."""
    usage: list[tuple[UsageReport, str]] = field(default_factory=list[tuple[UsageReport, str]])


def publish(
    manifest_path: Path,
    store: ManifestStore,
    environment: str,
    now: datetime | None = None,
    *,
    project_dir: Path | None = None,
    config: Config | None = None,
) -> PublishResult:
    """Publish public models, and record which upstream models this project uses.

    A project with upstreams in xref.yml is a consumer; one that also has
    public models is both. A pure consumer publishes no manifest unless it
    published one before (so removing its last public model still reaches
    `xref diff`).
    """
    now = now or datetime.now(UTC)
    config = config or Config()
    manifest = load_manifest(manifest_path)
    is_consumer = bool(config.projects)
    published, warnings = from_manifest(manifest, environment, now, warn_if_empty=not is_consumer)
    key = manifest_key(published.project_name, environment)

    previous_data = store.read(key)
    previous: PublishedManifest | None = None
    if previous_data is not None:
        try:
            previous = parse_published(previous_data, store.describe(key))
        except XrefError as error:
            warnings.append(f"Replacing a manifest xref cannot compare with. {error}")
    changes = diff_published(previous, published, now.date()) if previous else None

    location: str | None = None
    if published.models or previous_data is not None:
        body = published.model_dump_json(indent=2).encode()
        # History first, so the latest manifest never points past a missing copy.
        store.write(history_key(published.project_name, environment, published.published_at), body)
        store.write(key, body)
        location = store.describe(key)

    usage: list[tuple[UsageReport, str]] = []
    if is_consumer:
        upstreams, usage_warnings = synced_upstreams(project_dir or Path("."), config)
        warnings.extend(usage_warnings)
        for upstream in upstreams:
            report = build_usage(manifest, environment, upstream, now)
            report_key = usage_key(
                upstream.name, upstream.environment, manifest.project_name, environment
            )
            # Written even when empty, so a consumer that stops using an upstream says so.
            store.write(report_key, report.model_dump_json(indent=2).encode())
            usage.append((report, store.describe(report_key)))

    return PublishResult(
        published=published, location=location, warnings=warnings, changes=changes, usage=usage
    )


@dataclass
class Affected:
    report: UsageReport
    unique_ids: list[str]


@dataclass
class DiffResult:
    published: PublishedManifest
    baseline: PublishedManifest | None
    baseline_location: str
    changes: list[Change]
    consumers: list[UsageReport]
    usage_error: str | None = None
    """Set when consumer usage could not be read (for example, no list permission)."""
    usage_warnings: list[str] = field(default_factory=list[str])
    """Consumer reports that were skipped, and why."""

    def affected(self, change: Change) -> list[Affected]:
        found: list[Affected] = []
        for report in self.consumers:
            ids = sorted(
                {
                    used_by.unique_id
                    for used in report.uses(change.model)
                    for used_by in used.used_by
                    if change.affects(used.name, used.version, used_by.pinned)
                }
            )
            if ids:
                found.append(Affected(report, ids))
        return found


def diff(
    manifest_path: Path,
    store: ManifestStore,
    environment: str,
    now: datetime | None = None,
) -> DiffResult:
    """Compare the local manifest with what is published for `environment`."""
    now = now or datetime.now(UTC)
    manifest = load_manifest(manifest_path)
    published, _ = from_manifest(manifest, environment, now, warn_if_empty=False)
    key = manifest_key(published.project_name, environment)
    location = store.describe(key)
    data = store.read(key)
    # An empty object is a truncated upload, not "nothing published": parse it and fail.
    baseline = parse_published(data, location) if data is not None else None
    changes = diff_published(baseline, published, now.date()) if baseline else []

    consumers: list[UsageReport] = []
    usage_warnings: list[str] = []
    usage_error: str | None = None
    if changes:
        try:
            consumers, usage_warnings = read_usage(store, published.project_name, environment)
        except XrefError as error:
            usage_error = str(error)
    return DiffResult(
        published=published,
        baseline=baseline,
        baseline_location=location,
        changes=changes,
        consumers=consumers,
        usage_error=usage_error,
        usage_warnings=usage_warnings,
    )


def impact(
    store: ManifestStore, project: str, environment: str
) -> tuple[list[UsageReport], list[str]]:
    """Every consumer's latest usage report for `project` in `environment`, with
    warnings for reports that could not be read."""
    return read_usage(store, project, environment)


@dataclass
class SyncedProject:
    published: PublishedManifest
    source: str
    package_dir: Path


@dataclass
class SyncResult:
    projects: list[SyncedProject]
    packages_file: Path | None
    packages_added: list[str]
    removed: list[str] = field(default_factory=list[str])
    """Upstreams no longer in xref.yml whose stub packages were deleted."""
    relocated: list[str] = field(default_factory=list[str])
    """Old stub package folders deleted because `mesh_dir` changed."""


def sync(project_dir: Path, config: Config, store: ManifestStore, environment: str) -> SyncResult:
    mesh_dir = project_dir / config.mesh_dir
    if not config.projects:
        # Only an explicit `projects: []` removes every upstream. A missing
        # `projects:` is more likely a broken xref.yml, so refuse before deleting.
        if "projects" in config.model_fields_set:
            stale = _stale_packages(project_dir, mesh_dir, set())
            removed, relocated = _remove_stale(project_dir, stale, set())
            return SyncResult(
                projects=[],
                packages_file=None,
                packages_added=[],
                removed=removed,
                relocated=relocated,
            )
        raise XrefError(
            f"No upstream projects listed under `projects:` in {project_dir / 'xref.yml'}."
        )

    own_name = own_project_name(project_dir)
    synced: list[SyncedProject] = []

    # Fetch every upstream before writing anything, so one missing manifest
    # does not leave some packages updated and others stale.
    for upstream in config.projects:
        if upstream.name == own_name:
            raise XrefError(
                f"{upstream.name} is this project's own name; it cannot be its own upstream."
            )
        published, source = _fetch(
            store, upstream.name, config.environments_for(upstream, environment)
        )
        if published.project_name != upstream.name:
            raise XrefError(
                f"{source} holds project {published.project_name!r}, expected {upstream.name!r}."
            )
        synced.append(
            SyncedProject(published=published, source=source, package_dir=mesh_dir / upstream.name)
        )

    rel_paths = [p.package_dir.relative_to(project_dir).as_posix() for p in synced]
    keep = set(rel_paths)
    stale = _stale_packages(project_dir, mesh_dir, keep)
    for rel, old in stale:
        for project in synced:
            new = project.package_dir.resolve()
            if new.is_relative_to(old) or old.is_relative_to(new):
                raise XrefError(
                    f"The stub package for {project.published.project_name} would go in "
                    f"{project.package_dir.relative_to(project_dir).as_posix()}, which overlaps "
                    f"the old package at {rel}. Pick a mesh_dir outside it, or delete {rel} "
                    "and its packages entry first."
                )

    for project in synced:
        _write_package(project.package_dir, project.published, project.source)

    removed, relocated = _remove_stale(project_dir, stale, keep)
    packages_path, added = ensure_local_packages(project_dir, rel_paths)
    return SyncResult(
        projects=synced,
        packages_file=packages_path,
        packages_added=added,
        removed=removed,
        relocated=relocated,
    )


def _fetch(
    store: ManifestStore, project: str, environments: list[str]
) -> tuple[PublishedManifest, str]:
    tried: list[str] = []
    for env in environments:
        key = manifest_key(project, env)
        data = store.read(key)
        location = store.describe(key)
        if data is not None:
            return parse_published(data, location), location
        tried.append(location)
    raise XrefError(
        f"No published manifest for {project}. Tried:\n"
        + "\n".join(f"  {t}" for t in tried)
        + f"\nHas {project} run `xref publish`?"
    )


def _write_package(package_dir: Path, published: PublishedManifest, source: str) -> None:
    if package_dir.exists() and not (package_dir / MARKER_FILE).exists():
        raise XrefError(
            f"{package_dir} exists and was not created by xref; move it before syncing."
        )
    package_dir.parent.mkdir(parents=True, exist_ok=True)
    # Build the new package beside the old one, then swap, so a failed sync
    # never leaves a half-written package behind.
    staging = Path(tempfile.mkdtemp(dir=package_dir.parent, prefix=f".{package_dir.name}-"))
    try:
        # The marker goes first: a staging folder left by a killed sync is then
        # recognisably xref's, and the next sync can clear it.
        marker: dict[str, Any] = {
            "source": source,
            "environment": published.environment,
            "generated_at": published.generated_at,
            "published_at": published.published_at,
        }
        (staging / MARKER_FILE).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        for rel, content in render_stub_package(published).items():
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _swap_into_place(staging, package_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _swap_into_place(staging: Path, package_dir: Path) -> None:
    """Move the old package aside, the new one in, then delete the old one, so an
    interruption at any step leaves a complete package (old or new) in place."""
    if not package_dir.exists():
        staging.rename(package_dir)
        return
    backup = Path(tempfile.mkdtemp(dir=package_dir.parent, prefix=f".{package_dir.name}.old-"))
    backup.rmdir()
    try:
        package_dir.rename(backup)
        staging.rename(package_dir)
    except BaseException:
        if backup.exists() and not package_dir.exists():
            backup.rename(package_dir)
        raise
    shutil.rmtree(backup, ignore_errors=True)


# `.<project>-<random>` (staging) and `.<project>.old-<random>` (backup), from tempfile.mkdtemp.
_LEFTOVER = re.compile(r"^\.(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<old>\.old)?-[a-z0-9_]{8}$")


def _stale_packages(project_dir: Path, mesh_dir: Path, keep: set[str]) -> list[tuple[str, Path]]:
    """xref stub packages not in `keep` (paths relative to the project), as
    (path as written in packages, resolved folder).

    Looks in `mesh_dir` and at every `local:` entry in the packages file, so a
    package left under an old `mesh_dir` is found too; otherwise dbt deps would
    see two packages with the same name. Only folders inside the project that
    carry xref's marker count, so a symlink out of the project or a folder xref
    did not write is never touched. Also clears leftovers of a killed sync.
    """
    root = project_dir.resolve()

    def owned(path: Path) -> bool:
        return path.is_relative_to(root) and path != root and (path / MARKER_FILE).is_file()

    # Resolved folder -> its path relative to the project, as written in packages.
    candidates: dict[Path, str] = {}
    for rel in local_package_paths(project_dir):
        candidates[(project_dir / rel).resolve()] = rel
    if mesh_dir.exists():
        for child in sorted(mesh_dir.iterdir()):  # a snapshot: restoring renames inside
            if child.is_symlink() or not child.is_dir():
                continue
            resolved = child.resolve()
            # A sync killed outright (SIGKILL, power loss) can leave its staging or
            # backup folder behind. Neither is in packages.yml. A backup whose package
            # is missing is the last good copy, so put it back; otherwise clear it.
            leftover = _LEFTOVER.match(child.name)
            if leftover:
                if owned(resolved):
                    original = mesh_dir / leftover.group("name")
                    if leftover.group("old") and not original.exists():
                        resolved.rename(original)
                        child, resolved = original, original.resolve()
                    else:
                        shutil.rmtree(resolved, ignore_errors=True)
                        continue
                else:
                    continue
            candidates.setdefault(resolved, child.relative_to(project_dir).as_posix())
    keep_resolved = {(project_dir / k).resolve() for k in keep}
    return sorted(
        (rel, path) for path, rel in candidates.items() if path not in keep_resolved and owned(path)
    )


def _remove_stale(
    project_dir: Path, stale: list[tuple[str, Path]], keep: set[str]
) -> tuple[list[str], list[str]]:
    """Delete stale packages and their packages entries. Returns (upstream names
    dropped from xref.yml, old package paths moved by a `mesh_dir` change)."""
    # Remove the packages entries first: if that fails, the folders stay and dbt deps still works.
    remove_local_packages(project_dir, [rel for rel, _ in stale])
    for _, path in stale:
        shutil.rmtree(path)
    kept_names = {PurePosixPath(k).name for k in keep}
    removed = sorted(path.name for _, path in stale if path.name not in kept_names)
    relocated = [rel for rel, path in stale if path.name in kept_names]
    return removed, relocated


def own_project_name(project_dir: Path) -> str | None:
    path = project_dir / "dbt_project.yml"
    if not path.exists():
        raise XrefError(
            f"No dbt_project.yml in {project_dir}. Run xref from the dbt project directory or pass --project-dir."
        )
    try:
        data = as_mapping(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except yaml.YAMLError as exc:
        raise XrefError(f"{path} is not valid YAML: {exc}") from None
    name = data.get("name") if data is not None else None
    return name if isinstance(name, str) else None


def age_of(timestamp: str, now: datetime | None = None) -> str:
    """'3h ago' style age for a manifest timestamp, or the raw value if unparseable."""
    try:
        then = datetime.fromisoformat(timestamp)
    except ValueError:
        return timestamp
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    seconds = int(((now or datetime.now(UTC)) - then).total_seconds())
    if seconds < 0:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"
