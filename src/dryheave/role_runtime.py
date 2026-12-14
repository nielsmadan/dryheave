import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import Field

from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.auth import RuntimeBindings
from dryheave.errors import InputError
from dryheave.filesystem import (
    atomic_write,
    directory_fd,
    ensure_directory,
    read_bytes,
)
from dryheave.models import StrictModel
from dryheave.profile_models import RuntimeFileReference
from dryheave.role_models import RoleRecipe, RoleRuntime
from dryheave.serialization import canonical_json, parse_model

RUNTIME_MARKER = "runtime-bindings.json"
MAX_RUNTIMES = 1000
RELATIVE_CONFIG = {"config": "config"}


class RoleBindings(StrictModel):
    schema_version: Literal[1] = 1
    owner: Literal["dryheave-role"] = "dryheave-role"
    config_roots: dict[str, str]
    runtime_files: tuple[RuntimeFileReference, ...] = Field(default=(), max_length=1)
    identities: dict[str, tuple[int, int, int]] = Field(default_factory=dict, max_length=1)
    links: dict[str, str] = Field(default_factory=dict, max_length=1)


def _located(plan: RoleBindings, root: Path) -> RoleBindings:
    return plan.model_copy(update={"config_roots": {"config": str(root.absolute() / "config")}})


def prepare_runtime(
    recipe: RoleRecipe, root: Path, inherited: Mapping[str, str], artifacts: ArtifactWriter
) -> RuntimeBindings:
    if recipe.runtime is None:
        raise InputError("Role has no owned runtime policy.")
    root = root.absolute()
    evidence = artifacts.root.absolute()
    if root.is_relative_to(evidence) or evidence.is_relative_to(root):
        raise InputError("Role runtime must be separate from captured evidence.")
    ensure_directory(root.parent)
    with directory_fd(root.parent) as descriptor:
        os.mkdir(root.name, mode=0o700, dir_fd=descriptor)
    for name in ("config", "tmp", "work"):
        ensure_directory(root / name)
    plan = RoleBindings(
        config_roots=RELATIVE_CONFIG,
        runtime_files=recipe.runtime.runtime_files
        if isinstance(recipe.runtime, RoleRuntime)
        else (),
    )
    bindings = RuntimeBindings(_located(plan, root), inherited)
    atomic_write(root / RUNTIME_MARKER, canonical_json(plan), replace=False)
    try:
        bindings.__enter__()
        atomic_write(
            root / RUNTIME_MARKER,
            canonical_json(
                plan.model_copy(
                    update={
                        "identities": bindings.owned,
                        "links": {
                            target: os.readlink(root / "config" / target)
                            for target in bindings.owned
                        },
                    }
                )
            ),
        )
        artifacts.record(
            "runtime",
            {
                "config_root": str(root / "config"),
                "temporary_root": str(root / "tmp"),
                "policy": recipe.runtime.model_dump(mode="json"),
                "requested_model": recipe.model,
                "requested_effort": recipe.effort,
                "limitations": [
                    "Built-in tools are disabled with --tools ''; MCP discovery is strict with an empty server set; hooks and plugins are disabled in explicit settings.",
                    "User/project/local settings are disabled; all CLAUDE.md discovery is excluded. Managed policy and native executable behavior are not independently isolated or inspected.",
                    "Native HOME is retained for OAuth; only the named token reference is inherited, never read into evidence. --bare is prohibited because it disables OAuth.",
                    "Requested model and effort are not observations; result modelUsage may identify multiple models and does not establish effective effort.",
                ]
                if recipe.kind == "claude"
                else [
                    "Trusted native role can invoke tools and access the host and network.",
                    "Inherited HOME skills, project, system and cloud configuration remain unverified; fresh CODEX_HOME is not complete isolation.",
                    "All plugins and plugin startup sync are disabled; bundled skills are disabled; user config and user/project exec rules are ignored.",
                    "JSONL does not verify the effective model or effort; requested values are not observations.",
                ],
            },
        )
    except BaseException:
        bindings.close()
        raise
    return bindings


def _link_identity(path: Path, link: str) -> tuple[int, int, int] | None:
    try:
        identity = path.lstat()
        if stat.S_ISLNK(identity.st_mode) and os.readlink(path) == link:
            return (identity.st_dev, identity.st_ino, identity.st_ctime_ns)
    except FileNotFoundError:
        pass
    return None


def reconcile_runtimes(root: Path) -> None:
    names: list[str] = []
    try:
        with directory_fd(root) as descriptor, os.scandir(descriptor) as entries:
            for entry in entries:
                if len(names) >= MAX_RUNTIMES:
                    raise InputError("Role runtime directory exceeds its recovery bound.")
                names.append(entry.name)
    except FileNotFoundError:
        return
    for name in names:
        runtime = root / name
        plan = parse_model(read_bytes(runtime / RUNTIME_MARKER, limit=65536), RoleBindings)
        if (
            plan.config_roots != RELATIVE_CONFIG
            or set(plan.identities) - {"auth.json"}
            or set(plan.links) != set(plan.identities)
        ):
            raise InputError("Role runtime ownership differs from its recorded directory.")
        if "auth.json" not in plan.identities and (runtime / "config/auth.json").is_symlink():
            raise InputError(
                "Role auth binding has no durable ownership identity; preserve it for review."
            )
        bindings = RuntimeBindings(_located(plan, runtime), {})
        bindings.owned.update(plan.identities)
        for target, link in plan.links.items():
            current = _link_identity(runtime / "config" / target, link)
            if current is not None:
                bindings.owned[target] = current
        if bindings.close():
            raise InputError(
                f"Role runtime binding in {runtime} was replaced, or the runtime was copied or "
                "moved with a different link; preserve it for manual review."
            )
