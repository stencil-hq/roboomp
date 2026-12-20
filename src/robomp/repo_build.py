"""Resolve operator-selected recipes from the forge's default branch before checkout."""

from __future__ import annotations

import tomllib
from pathlib import PurePosixPath
from typing import Annotated

from pydantic import Field, field_validator

from robomp.github_backend import GitHubBackend
from robomp.github_client import REPO_BUILD_FILENAME, REPO_CONFIG_DIRECTORY
from robomp.repo_config import _SLUG_PATTERN, ArtifactCacheSpec, BootstrapStep, GateSpec, RepoProfile, _Frozen

_Name = Annotated[str, Field(pattern=_SLUG_PATTERN)]


def _checkout_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or any(part in ("..", ".git") for part in path.parts)
        or any(char in value for char in "\\\x00\r\n")
    ):
        raise ValueError(f"expected a checkout-relative path, got {value!r}")
    return value


class _Recipe(_Frozen):
    command: tuple[str, ...] = Field(min_length=1)
    when_files: tuple[str, ...] = ()
    when_package_json_script: str | None = None

    @field_validator("command")
    @classmethod
    def _argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value[0].strip() or any("\x00" in arg for arg in value):
            raise ValueError("command must start with an executable and contain no NUL bytes")
        return value

    @field_validator("when_files")
    @classmethod
    def _relative_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(map(_checkout_path, value))


class _Artifact(_Frozen):
    recipe: _Name
    key_paths: tuple[str, ...] = Field(min_length=1)
    output_dir: str
    required_globs: tuple[str, ...] = ()
    required_files: tuple[str, ...] = ()

    @field_validator("key_paths")
    @classmethod
    def _relative_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(map(_checkout_path, value))

    _relative_output = field_validator("output_dir")(_checkout_path)

    @field_validator("required_files", "required_globs")
    @classmethod
    def _output_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for name in value:
            if _checkout_path(name) != PurePosixPath(name).name:
                raise ValueError(f"expected an output basename or glob, got {name!r}")
        return value


class _BuildFile(_Frozen):
    recipes: dict[_Name, _Recipe] = Field(default_factory=dict)
    artifact_caches: dict[_Name, _Artifact] = Field(default_factory=dict)

    def get_recipe(self, name: str) -> _Recipe:
        recipe = self.recipes.get(name)
        if recipe is None:
            raise ValueError(f"missing recipe {name!r}")
        return recipe

    def bootstrap(self, step: BootstrapStep) -> BootstrapStep:
        if step.recipe is None:
            return step
        recipe = self.get_recipe(step.recipe)
        if recipe.when_package_json_script is not None:
            raise ValueError(f"bootstrap recipe {step.recipe!r} cannot use when_package_json_script")
        return step.model_copy(update={"recipe": None, "command": recipe.command, "when_files": recipe.when_files})

    def gate(self, gate: GateSpec) -> GateSpec:
        if gate.recipe is None:
            return gate
        recipe = self.get_recipe(gate.recipe)
        return gate.model_copy(
            update={
                "recipe": None,
                "command": recipe.command,
                "when_files": recipe.when_files,
                "when_package_json_script": recipe.when_package_json_script,
            }
        )

    def artifact(self, spec: ArtifactCacheSpec) -> ArtifactCacheSpec:
        if not spec.from_repo:
            return spec
        artifact = self.artifact_caches.get(spec.name)
        if artifact is None:
            raise ValueError(f"missing artifact cache {spec.name!r}")
        recipe = self.get_recipe(artifact.recipe)
        if recipe.when_files or recipe.when_package_json_script is not None:
            raise ValueError(f"artifact cache recipe {artifact.recipe!r} cannot be conditional")
        return ArtifactCacheSpec.model_validate(
            {
                **spec.model_dump(),
                **artifact.model_dump(exclude={"recipe"}),
                "from_repo": False,
                "build_command": recipe.command,
            },
        )


async def resolve_repo_build(github: GitHubBackend, repo: str, profile: RepoProfile) -> RepoProfile:
    """Materialize the operator's bindings; absent or invalid repo config stops the task."""
    if not profile.uses_repo_build:
        return profile
    text = await github.get_repo_build_config(repo)
    source = f"{repo}: {REPO_CONFIG_DIRECTORY}/{REPO_BUILD_FILENAME}"
    if text is None:
        raise ValueError(f"{source} not found on the default branch")
    try:
        spec = _BuildFile.model_validate(tomllib.loads(text))
        return profile.model_copy(
            update={
                "workspace": profile.workspace.model_copy(
                    update={"bootstrap": tuple(spec.bootstrap(step) for step in profile.workspace.bootstrap)}
                ),
                "gates": tuple(spec.gate(gate) for gate in profile.gates),
                "artifact_caches": tuple(spec.artifact(cache) for cache in profile.artifact_caches),
            }
        )
    except ValueError as exc:
        raise ValueError(f"{source}: {exc}") from exc
