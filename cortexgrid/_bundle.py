from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import functools
import hashlib
import importlib.machinery
import importlib.metadata
import importlib.util
import os
from pathlib import Path
import shutil
import sys

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


ThirdPartyDependencyName = str
ThirdPartyDependencyVersion = str

@dataclass
class BundleDesc:
    local_files: set[Path]
    tp_deps: dict[ThirdPartyDependencyName, ThirdPartyDependencyVersion]

    def merge(self, other: BundleDesc) -> BundleDesc:
        return BundleDesc(
            local_files=self.local_files.union(other.local_files),
            tp_deps={**self.tp_deps, **other.tp_deps},
        )

    def pip_requirements(
        self, provided: frozenset[ThirdPartyDependencyName]
    ) -> list[str]:
        """Pin the bundle's third-party distributions, leaving out the provided ones.

        Args:
            provided: Canonical names of the distributions already installed.

        Returns:
            `name==version` requirements, sorted.
        """
        return sorted(
            f"{name}=={version}"
            for name, version in self.tp_deps.items()
            if name not in provided
        )


class UnownedDependencyError(LookupError):
    pass


def bundle(seed: Path) -> BundleDesc:
    """Collect what running the module at `seed` needs.

    Returns:
        Its local files and the installed third-party distributions they import.
    """
    seed = seed.resolve()
    files: set[Path] = set()
    tp_deps: dict[ThirdPartyDependencyName, ThirdPartyDependencyVersion] = {}
    visited: set[Path] = set()
    queue: list[Path] = [seed]
    while queue:
        file = queue.pop()
        if file in visited:
            continue
        visited.add(file)
        if not _is_local(file):
            dist = _owning_distribution(file)
            tp_deps[canonicalize_name(dist.metadata["Name"])] = dist.version
            continue
        files.add(file)
        queue.extend(_init_chain(file))  # importing a module runs its __init__ chain
        if file.suffix == ".py":
            for name in _imports(file):
                dep = _module_file(name)
                if dep is not None:
                    queue.append(dep)
    return BundleDesc(local_files=files, tp_deps=tp_deps)


def stage(files: set[Path], dest: Path) -> None:
    """Copy files under `dest` at their import paths, importable from `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    for file in files:
        target = dest / _import_path(file)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file, target)


def digest(files: set[Path]) -> str:
    """Hash files as `stage` lays them out.

    Returns:
        A SHA-256 hex digest, equal for files that stage identically.
    """
    sha = hashlib.sha256()
    for path, file in sorted((_import_path(file).as_posix(), file) for file in files):
        content = file.read_bytes()
        sha.update(f"{path}\0{len(content)}\0".encode())
        sha.update(content)
    return sha.hexdigest()


# What the Ray worker image pip-installs, as the Dockerfile spells it. They and
# their dependency trees are on the worker already, so they are never installed
# there again -- a second copy in the job's virtualenv would shadow the image's.
#
# KEEP IN SYNC with k8s/docker/ray/Dockerfile, by hand: every package it
# pip-installs must be listed here. A package missing here gets installed a
# second time on the worker; one listed here but no longer in the image is
# never installed at all.
_WORKER_BAKED = (
    "ray[default,serve]",
    "smart_open[s3]",
    "mlflow",
    "python-dotenv",
    "psutil",
    "cuda-toolkit[cublas,cudart,cufft,cufile,cupti,curand,cusolver,cusparse,nvjitlink,nvrtc,nvtx]",
    "cuda-bindings",
    "nvidia-cudnn-cu13",
    "nvidia-cusparselt-cu13",
    "nvidia-nccl-cu13",
    "nvidia-nvshmem-cu13",
    "triton",
    "torch",
    "filelock",
    "typing-extensions",
    "setuptools",
    "sympy",
    "networkx",
    "jinja2",
    "fsspec",
)


@functools.lru_cache(maxsize=1)
def worker_provides() -> frozenset[ThirdPartyDependencyName]:
    """List the distributions the Ray worker image already has.

    Returns:
        Their canonical names, with everything they depend on.
    """
    return distribution_closure(_WORKER_BAKED)


def distribution_closure(
    requirements: Iterable[str],
) -> frozenset[ThirdPartyDependencyName]:
    """Expand requirements to every distribution they depend on, as installed here.

    Returns:
        Canonical names; a requirement not installed here contributes only itself.
    """
    names: set[ThirdPartyDependencyName] = set()
    seen: set[tuple[str, frozenset[str]]] = set()
    queue = [Requirement(spec) for spec in requirements]
    while queue:
        requirement = queue.pop()
        name = canonicalize_name(requirement.name)
        key = (name, frozenset(requirement.extras))
        if key in seen:
            continue
        seen.add(key)
        names.add(name)
        try:
            dist = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        extras = requirement.extras or {""}
        for spec in dist.requires or ():
            dependency = Requirement(spec)
            if dependency.marker is None or any(
                dependency.marker.evaluate({"extra": extra}) for extra in extras
            ):
                queue.append(dependency)
    return frozenset(names)


def _owning_distribution(file: Path) -> importlib.metadata.Distribution:
    path = tuple(sys.path)
    dist = _distribution_index(path).get(file)
    if dist is None:
        _distribution_index.cache_clear()
        dist = _distribution_index(path).get(file)
    if dist is None:
        raise UnownedDependencyError(
            f"{file} is imported from an installed package location, but no "
            "installed distribution lists it among its files, so it can be "
            "neither shipped nor pip-installed on the worker. Install it with "
            "pip or uv so it carries distribution metadata."
        )
    return dist


@functools.lru_cache(maxsize=1)
def _distribution_index(
    path: tuple[str, ...],
) -> dict[Path, importlib.metadata.Distribution]:
    index: dict[Path, importlib.metadata.Distribution] = {}
    for dist in importlib.metadata.distributions(path=list(path)):
        root = Path(dist.locate_file("")).resolve()
        for file in dist.files or ():
            index[Path(os.path.normpath(root / file))] = dist
    return index


def _is_local(file: Path) -> bool:
    return not any(part in ("site-packages", "dist-packages") for part in file.parts)


def _module_file(name: str) -> Path | None:
    if name.split(".")[0] in sys.stdlib_module_names:
        return None
    spec = _find_spec(name)
    if spec is None or spec.origin in (None, "built-in", "frozen"):
        return None
    return Path(spec.origin).resolve()


def _find_spec(name: str) -> importlib.machinery.ModuleSpec | None:
    parent, _, child = name.rpartition(".")
    path: list[str] | None = None
    if parent:
        parent_spec = _find_spec(parent)
        if parent_spec is None or parent_spec.submodule_search_locations is None:
            return None
        path = list(parent_spec.submodule_search_locations)
        portions = _namespace_portions(child, path)
        if portions:
            # The finders cannot build a nested namespace package's spec without
            # its parent in sys.modules, so build it here.
            spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
            spec.submodule_search_locations = portions
            return spec
    for finder in sys.meta_path:
        spec = finder.find_spec(name, path)
        if spec is not None:
            return spec
    return None


def _namespace_portions(child: str, path: list[str]) -> list[str]:
    suffixes = importlib.machinery.all_suffixes()
    portions: list[str] = []
    for entry in map(Path, path):
        directory = entry / child
        if any(
            (entry / f"{child}{suffix}").is_file()
            or (directory / f"__init__{suffix}").is_file()
            for suffix in suffixes
        ):
            return []
        if directory.is_dir():
            portions.append(str(directory))
    return portions


def _imports(file: Path) -> Iterator[str]:
    package = _package(file)
    for node in ast.walk(ast.parse(file.read_text())):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                try:
                    base = importlib.util.resolve_name(
                        "." * node.level + (node.module or ""), package
                    )
                except (ImportError, ValueError):
                    continue
            else:
                base = node.module
            if base:
                yield base
                for alias in node.names:
                    yield f"{base}.{alias.name}"


def _init_chain(file: Path) -> Iterator[Path]:
    directory = file.parent
    while (directory / "__init__.py").exists():
        yield (directory / "__init__.py").resolve()
        directory = directory.parent


def _package(file: Path) -> str:
    parts: list[str] = []
    directory = file.parent
    while (directory / "__init__.py").exists():
        parts.insert(0, directory.name)
        directory = directory.parent
    return ".".join(parts)


def _import_path(file: Path) -> Path:
    return file.relative_to(_sys_path_root(file))


def _sys_path_root(file: Path) -> Path:
    directory = file.parent
    while (directory / "__init__.py").exists():
        directory = directory.parent
    return directory
