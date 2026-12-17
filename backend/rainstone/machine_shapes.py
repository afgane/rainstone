"""How large a priced machine type is, from Google's published specifications.

The collector records which machine type a resource was, never its capacity.
The size of a predefined shape is a published fact, so it comes from the
reviewed registry the price publisher is built on. A machine type the registry
does not list has no capacity here rather than a guessed one.
"""

import json
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from rainstone.config import get_settings

MIB_PER_GIB = Decimal(1024)
SOURCE = "published_machine_shape"


def _gpu(entry: dict) -> dict | None:
    if "gpu_count" not in entry:
        return None
    return {"count": str(int(entry["gpu_count"])), "model": str(entry["gpu_model"])}


@lru_cache(maxsize=4)
def _registry(path: Path) -> dict | None:
    try:
        registry = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(registry, dict) or not isinstance(registry.get("shapes"), list):
        return None
    return registry


@lru_cache(maxsize=4)
def _shapes(path: Path) -> dict[str, tuple[int, Decimal, dict | None]]:
    registry = _registry(path)
    if registry is None:
        # A report is still useful without sizes, so a missing registry only removes them.
        return {}
    try:
        return {
            entry["machine_type"]: (int(entry["vcpu"]), Decimal(entry["memory_gib"]) * MIB_PER_GIB, _gpu(entry))
            for entry in registry["shapes"]
        }
    except (ValueError, KeyError, TypeError):
        return {}


def _path() -> Path:
    return get_settings().machine_shapes_path


def machine_family(machine_type: str) -> str:
    return machine_type.split("-", 1)[0]


def bundled_accelerator(machine_type: str | None) -> tuple[str, int] | None:
    """The GPU type and count a machine type always comes with, if any."""
    registry = _registry(_path())
    if registry is None or not machine_type:
        return None
    for entry in registry["shapes"]:
        if entry.get("machine_type") == machine_type and entry.get("gpu_accelerator_type"):
            return entry["gpu_accelerator_type"], int(entry["gpu_count"])
    return None


def attached_gpu_families() -> frozenset[str] | None:
    """Machine families that can carry attached GPUs; None if the registry is unreadable.

    Callers must treat None as "any family might", never as "none can": a VM
    priced without GPUs it carried would be understated.
    """
    registry = _registry(_path())
    entries = registry.get("attached_gpus") if registry else None
    if not isinstance(entries, list):
        return None
    families: set[str] = set()
    for entry in entries:
        listed = entry.get("families") if isinstance(entry, dict) else None
        if not isinstance(listed, list) or not all(isinstance(family, str) and family for family in listed):
            return None
        families.update(listed)
    return frozenset(families)


def attached_gpu_model(accelerator_type: str | None) -> str | None:
    """The display name of an attachable GPU type, such as "NVIDIA T4"."""
    registry = _registry(_path())
    if registry is None or not accelerator_type:
        return None
    for entry in registry.get("attached_gpus", []):
        if entry.get("accelerator_type") == accelerator_type:
            return entry.get("gpu_model")
    return None


def machine_capacity(
    provider: str, machine_type: str | None,
    accelerator_type: str | None = None, accelerator_count: int | None = None,
) -> dict | None:
    """The machine's own vCPUs, memory and GPUs, never what a job asked of it.

    GPUs are the ones the machine type comes with, or those attached to it. An
    attached GPU the registry cannot name is left out rather than guessed.
    """
    if provider != "gcp" or not machine_type:
        return None
    shape = _shapes(_path()).get(machine_type)
    if shape is None:
        return None
    vcpu, memory_mib, gpu = shape
    model = attached_gpu_model(accelerator_type) if accelerator_count else None
    if model:
        gpu = {"count": str(accelerator_count), "model": model}
    return {
        "vcpu": str(vcpu),
        "memory_mib": format(memory_mib.normalize(), "f"),
        "gpu": gpu,
        "source": SOURCE,
    }
