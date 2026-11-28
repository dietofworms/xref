"""A real two-project mesh on dbt v2 and DuckDB: marketing (A) refs core_platform (B).

Each test gets fresh copies of both projects, its own DuckDB file and its own
local store, under pytest's tmp_path. Tests drive the same commands a team
would run in CI: `dbt build`, `xref publish`, `xref sync`, `dbt deps`, and
assert on command output, generated files, the store and warehouse contents.

dbt comes from $XREF_DBT (for example `uvx --from dbt==2.0.11 dbt`), else the
`dbt` on PATH or beside the test interpreter. See CONTRIBUTING.md for running
dbt v2's DuckDB driver without network access.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import pytest
from typer.testing import CliRunner, Result

from xref.cli import app

PROJECTS = Path(__file__).parent / "projects"
DBT_FLAGS = ["--no-version-check", "--no-send-anonymous-usage-stats", "--profiles-dir", "."]
IGNORE = shutil.ignore_patterns(
    ".xref", "target", "dbt_packages", "logs", "package-lock.yml", ".user.yml", "*.duckdb*"
)

PRODUCER = "core_platform"
CONSUMER = "marketing"


def dbt_command() -> list[str]:
    if configured := os.environ.get("XREF_DBT"):
        return shlex.split(configured)
    found = shutil.which("dbt") or shutil.which("dbt", path=str(Path(sys.executable).parent))
    if found is None:
        pytest.skip("dbt is not installed")
    return [found]


@dataclass
class Scenario:
    root: Path
    store: Path
    db: Path
    projects: dict[str, Path] = field(default_factory=dict[str, Path])
    runner: CliRunner = field(default_factory=CliRunner)

    # --- projects ---------------------------------------------------------

    @property
    def producer(self) -> Path:
        return self.projects[PRODUCER]

    @property
    def consumer(self) -> Path:
        return self.projects[CONSUMER]

    def add_project(self, name: str, source: str | None = None) -> Path:
        """Copy a project from tests/scenario/projects (or `source` there) into the scenario."""
        dest = self.root / name
        shutil.copytree(PROJECTS / (source or name), dest, ignore=IGNORE)
        self.projects[name] = dest
        return dest

    def write(self, project: str, rel: str, text: str) -> Path:
        path = self.projects[project] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def edit(self, project: str, rel: str, old: str, new: str) -> None:
        """Replace text in a project file; fails if `old` is not there."""
        path = self.projects[project] / rel
        text = path.read_text(encoding="utf-8")
        assert old in text, f"{old!r} not in {path}"
        path.write_text(text.replace(old, new), encoding="utf-8")

    def remove(self, project: str, rel: str) -> None:
        (self.projects[project] / rel).unlink()

    def configure(self, project: str, upstreams: list[str] | str, extra: str = "") -> None:
        """Write xref.yml for a consumer. `upstreams` may be raw YAML for `projects:`."""
        projects = upstreams if isinstance(upstreams, str) else f"[{', '.join(upstreams)}]"
        self.write(project, "xref.yml", f"store: {self.store}\nprojects: {projects}\n{extra}")

    # --- commands ---------------------------------------------------------

    def dbt(self, project: str, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "XREF_SCENARIO_DB": str(self.db)}
        result = subprocess.run(
            [*dbt_command(), *args, *DBT_FLAGS],
            cwd=self.projects[project],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        output = result.stdout + result.stderr
        if ok:
            assert result.returncode == 0, f"dbt {' '.join(args)} in {project} failed:\n{output}"
        else:
            assert result.returncode != 0, f"dbt {' '.join(args)} in {project} passed:\n{output}"
        return result

    def xref(self, project: str, *args: str, code: int = 0) -> Result:
        """Run xref in a project directory (`--project-dir` is added for you)."""
        result = self.runner.invoke(app, [*args, "--project-dir", str(self.projects[project])])
        assert result.exit_code == code, (
            f"xref {' '.join(args)} in {project}: exit {result.exit_code}, wanted {code}\n"
            f"{result.output}\n{result.exception!r}"
        )
        return result

    # --- the usual sequences ---------------------------------------------

    def build_and_publish(self, project: str = PRODUCER, env: str = "prod") -> Result:
        self.dbt(project, "build")
        return self.xref(project, "publish", "--store", str(self.store), "--env", env)

    def sync_and_build(self, project: str = CONSUMER, env: str = "prod", ok: bool = True) -> None:
        self.xref(project, "sync", "--env", env)
        self.dbt(project, "deps")
        self.dbt(project, "build", ok=ok)

    def full_cycle(self) -> None:
        """B builds and publishes, A syncs, builds and reports usage."""
        self.build_and_publish()
        self.sync_and_build()
        self.xref(CONSUMER, "publish")

    # --- inspection -------------------------------------------------------

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        with duckdb.connect(str(self.db), read_only=True) as db:
            return db.sql(sql).fetchall()

    def manifest(self, project: str) -> dict[str, Any]:
        return json.loads((self.projects[project] / "target" / "manifest.json").read_text())

    def published(self, project: str = PRODUCER, env: str = "prod") -> dict[str, Any]:
        return json.loads((self.store / project / env / "manifest.json").read_text())

    def usage(
        self, upstream: str = PRODUCER, consumer: str = CONSUMER, env: str = "prod"
    ) -> dict[str, Any]:
        path = self.store / upstream / env / "consumers" / consumer / f"{env}.json"
        return json.loads(path.read_text())


def new_scenario(tmp_path: Path) -> Scenario:
    """Both projects copied, marketing configured to read core_platform from a local store."""
    scenario = Scenario(root=tmp_path, store=tmp_path / "store", db=tmp_path / "warehouse.duckdb")
    scenario.add_project(PRODUCER)
    scenario.add_project(CONSUMER)
    scenario.configure(CONSUMER, [PRODUCER])
    return scenario
