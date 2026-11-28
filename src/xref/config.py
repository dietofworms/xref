"""xref.yml: per-project settings, read from the dbt project directory.

store: s3://analytics-artifacts/xref      # where manifests are published
projects:                                # upstream projects this one refs
  - core_platform
  - name: finance
    environment: prod                    # always read this environment
environments:                            # which upstream environments each
  dev: [staging, prod]                   # local environment reads, in order
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from xref._typing import as_list
from xref.errors import XrefError
from xref.manifest import PROJECT_NAME

CONFIG_FILE = "xref.yml"
DEFAULT_ENVIRONMENT = "prod"


class Upstream(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    environment: str | None = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not PROJECT_NAME.match(value):
            raise ValueError(f"{value!r} is not a valid dbt project name")
        return value


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store: str | None = None
    projects: list[Upstream] = []
    environments: dict[str, list[str]] = {}
    mesh_dir: str = ".xref"

    @field_validator("projects", mode="before")
    @classmethod
    def _names_as_strings(cls, value: Any) -> Any:
        items = as_list(value)
        if items is None:
            return value
        return [{"name": v} if isinstance(v, str) else v for v in items]

    @field_validator("environments")
    @classmethod
    def _routes_not_empty(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        empty = sorted(env for env, route in value.items() if not route)
        if empty:
            raise ValueError(
                f"environments.{empty[0]} lists no upstream environments to read; "
                "give at least one, like [staging, prod]"
            )
        return value

    @field_validator("mesh_dir")
    @classmethod
    def _mesh_dir_inside_project(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("mesh_dir must be a relative path inside the project, like .xref")
        return value

    def environments_for(self, upstream: Upstream, environment: str) -> list[str]:
        """The upstream environments to try, in order, when running in `environment`."""
        if upstream.environment is not None:
            return [upstream.environment]
        if environment in self.environments:
            return self.environments[environment]
        if environment == DEFAULT_ENVIRONMENT:
            return [DEFAULT_ENVIRONMENT]
        return [environment, DEFAULT_ENVIRONMENT]


def load_config(project_dir: Path) -> Config:
    path = project_dir / CONFIG_FILE
    if not path.exists():
        return Config()
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise XrefError(f"{path} is not valid YAML: {exc}") from None
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise XrefError(f"{path} is not a valid xref config:\n{exc}") from None
