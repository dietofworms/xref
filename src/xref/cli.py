"""xref command line."""

from __future__ import annotations

import os
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Annotated

import typer

from xref.config import DEFAULT_ENVIRONMENT, load_config
from xref.diff import Severity, has_breaking
from xref.errors import XrefError
from xref.operations import DiffResult, age_of, diff, impact, own_project_name, publish, sync
from xref.store import open_store

app = typer.Typer(
    help="Cross-project refs for dbt v2 without the dbt platform.",
    no_args_is_help=True,
    add_completion=False,
)

ManifestPath = Annotated[
    Path | None,
    typer.Option(help="Path to manifest.json. Defaults to <project-dir>/target/manifest.json."),
]
ProjectDir = Annotated[
    Path,
    typer.Option("--project-dir", help="The dbt project directory.", file_okay=False, exists=True),
]
Environment = Annotated[
    str | None,
    typer.Option(
        "--env",
        "-e",
        help=f"Environment name. Defaults to $XREF_ENV, then {DEFAULT_ENVIRONMENT!r}.",
    ),
]
StoreUrl = Annotated[
    str | None,
    typer.Option(
        "--store",
        help="Store URL or directory. Defaults to $XREF_STORE, then `store` in xref.yml.",
    ),
]


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"xref {package_version('xref')}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show the version.",
        ),
    ] = False,
) -> None:
    """Publish a producer's public models; sync them into consumers as stub packages."""


def _environment(env: str | None) -> str:
    return env or os.environ.get("XREF_ENV") or DEFAULT_ENVIRONMENT


def _store_url(store: str | None, configured: str | None) -> str:
    url = store or os.environ.get("XREF_STORE") or configured
    if not url:
        raise XrefError(
            "No store configured. Pass --store, set XREF_STORE, or set `store:` in xref.yml."
        )
    return url


def _fail(error: XrefError) -> typer.Exit:
    typer.secho(f"Error: {error}", fg=typer.colors.RED, err=True)
    return typer.Exit(code=1)


@app.command("publish")
def publish_command(
    project_dir: ProjectDir = Path("."),
    env: Environment = None,
    store: StoreUrl = None,
    manifest: ManifestPath = None,
) -> None:
    """Publish this project's public models, and its use of upstream models, after a dbt run."""
    try:
        config = load_config(project_dir)
        target = open_store(_store_url(store, config.store), base_dir=project_dir)
        result = publish(
            manifest or project_dir / "target" / "manifest.json",
            target,
            _environment(env),
            project_dir=project_dir,
            config=config,
        )
    except XrefError as error:
        raise _fail(error) from None
    for warning in result.warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW, err=True)
    published = result.published
    if result.location is not None:
        typer.echo(
            f"Published {len(published.models)} public model(s) from {published.project_name} "
            f"({published.environment}) to {result.location}"
        )
    breaking = [c for c in result.changes or [] if c.severity == Severity.BREAKING]
    for change in breaking:
        typer.secho(
            f"Warning: breaking for consumers: {change.target}: {change.message}",
            fg=typer.colors.YELLOW,
            err=True,
        )
    if breaking:
        typer.secho(
            "Run `xref diff` before publishing to catch these in CI.",
            fg=typer.colors.YELLOW,
            err=True,
        )
    for report, location in result.usage:
        typer.echo(
            f"Recorded use of {len(report.models)} model(s) from {report.upstream} "
            f"({report.upstream_environment}) to {location}"
        )


@app.command("sync")
def sync_command(
    project_dir: ProjectDir = Path("."),
    env: Environment = None,
    store: StoreUrl = None,
) -> None:
    """Fetch upstream manifests and write stub packages. Run before `dbt deps`."""
    try:
        config = load_config(project_dir)
        source = open_store(_store_url(store, config.store), base_dir=project_dir)
        result = sync(project_dir, config, source, _environment(env))
    except XrefError as error:
        raise _fail(error) from None
    for project in result.projects:
        published = project.published
        typer.echo(
            f"Synced {published.project_name} ({published.environment}, built "
            f"{age_of(published.generated_at)}): {len(published.models)} model(s) -> "
            f"{project.package_dir.relative_to(project_dir)}"
        )
    for name in result.removed:
        typer.echo(f"Removed stub package for {name}, which is no longer in xref.yml")
    for path in result.relocated:
        typer.echo(f"Removed old stub package {path}, outside mesh_dir {config.mesh_dir}")
    if result.packages_added and result.packages_file is not None:
        typer.echo(
            f"Added {', '.join(result.packages_added)} to {result.packages_file.name}; run `dbt deps` next."
        )


@app.command("diff")
def diff_command(
    project_dir: ProjectDir = Path("."),
    env: Annotated[
        str | None,
        typer.Option(
            "--env",
            "-e",
            help=f"Published environment to compare against. Defaults to $XREF_ENV, then {DEFAULT_ENVIRONMENT!r}.",
        ),
    ] = None,
    store: StoreUrl = None,
    manifest: ManifestPath = None,
    allow_breaking: Annotated[
        bool, typer.Option(help="Report breaking changes but exit 0.")
    ] = False,
) -> None:
    """Compare this build's public models with the published ones. Exits 1 on breaking changes."""
    try:
        config = load_config(project_dir)
        source = open_store(_store_url(store, config.store), base_dir=project_dir)
        result = diff(
            manifest or project_dir / "target" / "manifest.json", source, _environment(env)
        )
    except XrefError as error:
        raise _fail(error) from None
    _print_diff(result)
    if has_breaking(result.changes) and not allow_breaking:
        raise typer.Exit(code=1)


def _print_diff(result: DiffResult) -> None:
    published = result.published
    if result.baseline is None:
        typer.echo(
            f"Nothing published for {published.project_name} at {result.baseline_location} yet; "
            "nothing to compare."
        )
        return
    typer.echo(
        f"Comparing {published.project_name} with {result.baseline_location} "
        f"(built {age_of(result.baseline.generated_at)})"
    )
    if not result.changes:
        typer.echo("No changes to public models.")
        return
    breaking = [c for c in result.changes if c.severity == Severity.BREAKING]
    other = [c for c in result.changes if c.severity != Severity.BREAKING]
    if breaking:
        typer.secho("Breaking:", fg=typer.colors.RED, bold=True)
        for change in breaking:
            typer.echo(f"  {change.target}: {change.message}")
            for hit in result.affected(change):
                report = hit.report
                typer.echo(
                    f"    used by {report.consumer} ({report.consumer_environment}): "
                    + ", ".join(hit.unique_ids)
                )
    if other:
        typer.echo("Other changes:")
        for change in other:
            typer.echo(f"  {change.target}: {change.message}")
    for warning in result.usage_warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW, err=True)
    if result.usage_error:
        typer.secho(
            f"Warning: could not read consumer usage: {result.usage_error}",
            fg=typer.colors.YELLOW,
            err=True,
        )
    if breaking:
        typer.echo(
            f"{len(breaking)} breaking change(s). Add a model version instead, "
            "or agree the change with the consumers listed."
        )


@app.command("impact")
def impact_command(
    model: Annotated[
        str | None,
        typer.Argument(help="A public model name. Omit to show every model consumers use."),
    ] = None,
    project_dir: ProjectDir = Path("."),
    project: Annotated[
        str | None,
        typer.Option(help="The producer project. Defaults to the name in dbt_project.yml."),
    ] = None,
    env: Annotated[
        str | None,
        typer.Option(
            "--env",
            "-e",
            help=f"The producer environment consumers read. Defaults to $XREF_ENV, then {DEFAULT_ENVIRONMENT!r}.",
        ),
    ] = None,
    store: StoreUrl = None,
) -> None:
    """List the consumer projects and resources that use this project's public models."""
    try:
        config = load_config(project_dir)
        name = project or own_project_name(project_dir)
        if name is None:
            raise XrefError("Could not read the project name; pass --project.")
        source = open_store(_store_url(store, config.store), base_dir=project_dir)
        environment = _environment(env)
        reports, warnings = impact(source, name, environment)
    except XrefError as error:
        raise _fail(error) from None
    for warning in warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW, err=True)

    subject = f"{name}.{model}" if model else name
    shown = 0
    for report in reports:
        models = report.uses(model) if model else report.models
        if not models:
            continue
        shown += 1
        typer.echo(
            f"{report.consumer} ({report.consumer_environment}, reported "
            f"{age_of(report.published_at)}):"
        )
        for used in models:
            version = "" if used.version is None else f" v{used.version}"
            for used_by in used.used_by:
                pin = ", pinned" if used_by.pinned else ""
                typer.echo(f"  {used.name}{version}{pin} <- {used_by.unique_id}")
    if shown == 0:
        typer.echo(
            f"No consumer has reported using {subject} ({environment}). Consumers report usage "
            "when they run `xref publish` after a build."
        )
    else:
        typer.echo(f"{shown} consumer project(s) use {subject} ({environment}).")
