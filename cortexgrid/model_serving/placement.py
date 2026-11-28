from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cortexgrid.model_serving.deployment_key import DeploymentConfig
from cortexgrid.ray_util import get_ray_nodes


@dataclass
class ModelRequirements:
    # Fractional, so several models can share one card: 0.25 puts four
    # replicas on a GPU. Ray does not isolate them - they all see the same
    # device - so what keeps them from overcommitting its memory is `vram_gb`,
    # which is reserved from the card's `vram_mib` and is the real limit.
    num_gpus: float = 0.0
    ram_gb: float = 0.0
    # GPU memory across the replica's num_gpus GPUs, so it needs a GPU share.
    vram_gb: float = 0.0
    models: list[DeploymentConfig] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.num_gpus < 0 or self.ram_gb < 0 or self.vram_gb < 0:
            raise ValueError(f"Model requirements cannot be negative: {self}")
        if self.vram_gb > 0 and self.num_gpus == 0:
            raise ValueError(
                f"vram_gb={self.vram_gb} needs a GPU; set num_gpus > 0"
            )


# Custom Ray resource each GPU worker advertises: the MiB of memory its GPUs
# have (see the ray-worker DaemonSet). A replica requests its vram_gb of it in
# MiB, so Ray places it only on a node with that much VRAM left. MiB because
# nvidia-smi reports MiB and a GPU's memory is not a whole number of GiB.
_VRAM_RESOURCE = "vram_mib"

_MIB_PER_GIB = 1024

_GIB = 1024**3


# Node label each GPU worker sets to the same MiB it advertises as the
# `_VRAM_RESOURCE` (see the ray-worker DaemonSet). The resource reserves VRAM;
# the label names the size class of the node's GPUs, which is what lets a
# replica ask for the smallest card that fits. Nodes with no GPU carry neither.
_VRAM_LABEL = "vram_mib"


def vram_tiers() -> list[int]:
    """List the cluster's distinct GPU sizes.

    Returns:
        The sizes in MiB of the alive GPU nodes, one per size, smallest first.
    """
    tiers = set()
    for node in get_ray_nodes():
        if node.get("state") != "ALIVE":
            continue
        label = (node.get("labels") or {}).get(_VRAM_LABEL)
        # A worker that could not size its GPUs never starts, so a malformed
        # label means someone set it by hand; skip it rather than fail every
        # deploy in the cluster.
        if label is not None and label.isdigit():
            tiers.add(int(label))
    return sorted(tiers)


def _placement_preferences(needed_mib: int, tiers: list[int]) -> list[dict[str, Any]]:
    # Sorted here rather than trusted from the caller: the whole contract is
    # "smallest first", and it must not rest on how the tiers arrived.
    ordered = sorted(tiers)
    fits = [tier for tier in ordered if tier >= needed_mib]
    too_small = [str(tier) for tier in ordered if tier < needed_mib]
    preferences = [{_VRAM_LABEL: str(tier)} for tier in fits]
    if too_small:
        preferences.append({_VRAM_LABEL: f"!in({', '.join(too_small)})"})
    return preferences


def _placement_options(
    requirements: ModelRequirements, tiers: list[int]
) -> dict[str, Any]:
    if requirements.vram_gb <= 0 or not tiers:
        return {}
    preferences = _placement_preferences(
        round(requirements.vram_gb * _MIB_PER_GIB), tiers
    )
    first, *rest = preferences
    options: dict[str, Any] = {"label_selector": first}
    if rest:
        options["fallback_strategy"] = [{"label_selector": r} for r in rest]
    return options


def ray_actor_options(
    requirements: ModelRequirements, tiers: list[int]
) -> dict[str, Any]:
    """Translate a model's requirements into a replica's Ray actor options.

    Args:
        tiers: The cluster's GPU sizes in MiB, which decide the fitting node Ray
            prefers.

    Returns:
        Resource requests and placement preferences for `ray_actor_options`.
    """
    options: dict[str, Any] = {"num_gpus": requirements.num_gpus}
    if requirements.ram_gb > 0:
        options["memory"] = int(requirements.ram_gb * _GIB)
    if requirements.vram_gb > 0:
        options["resources"] = {
            _VRAM_RESOURCE: round(requirements.vram_gb * _MIB_PER_GIB)
        }
    options.update(_placement_options(requirements, tiers))
    return options
