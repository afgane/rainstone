"""The checked-in registry of machine shapes this publisher prices.

Regional prices are never stored here: the registry names which shapes exist,
how large they are, and which GPUs can be attached to them, and the Catalog
API supplies the money.
"""

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

DEFAULT_PATH = Path("catalog/gcp-machine-shapes.json")


class ShapeRegistryError(ValueError):
    pass


@dataclass(frozen=True)
class ShapeGpu:
    count: int
    model: str


@dataclass(frozen=True)
class AttachedGpu:
    """A GPU type that can be attached to a machine, billed apart from it."""

    accelerator_type: str
    model: str
    counts: tuple[int, ...]


@dataclass(frozen=True)
class MachineShape:
    machine_type: str
    family: str
    variant: str  # "standard", "highmem", "highcpu", "highgpu" or "megagpu"
    vcpu: int
    memory_gib: Decimal
    source_ref: str
    gpu: ShapeGpu | None = None
    attachable_gpus: tuple[AttachedGpu, ...] = ()


def _gpu(entry: dict) -> ShapeGpu | None:
    """The GPUs a shape always comes with, from optional `gpu_count`/`gpu_model`."""
    has_count, has_model = "gpu_count" in entry, "gpu_model" in entry
    if not (has_count or has_model):
        return None
    if not (has_count and has_model):
        raise ShapeRegistryError(f"{entry['machine_type']} needs both gpu_count and gpu_model")
    count = entry["gpu_count"]
    if not _positive_int(count):
        raise ShapeRegistryError(f"{entry['machine_type']} gpu_count must be a positive integer")
    model = entry["gpu_model"]
    if not isinstance(model, str) or not model.strip():
        raise ShapeRegistryError(f"{entry['machine_type']} gpu_model must be a name")
    return ShapeGpu(count=count, model=model)


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _attached_gpus(data: dict) -> dict[str, tuple[AttachedGpu, ...]]:
    """The GPUs each family can carry, from the registry's `attached_gpus`."""
    entries = data.get("attached_gpus", [])
    if not isinstance(entries, list):
        raise ShapeRegistryError("attached_gpus must be a list")
    by_family: dict[str, list[AttachedGpu]] = {}
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ShapeRegistryError("attached_gpus entries must be objects")
        accelerator_type = entry.get("accelerator_type")
        if not isinstance(accelerator_type, str) or not accelerator_type:
            raise ShapeRegistryError("an attached GPU needs an accelerator_type")
        if accelerator_type in seen:
            raise ShapeRegistryError(f"duplicate attached GPU: {accelerator_type}")
        seen.add(accelerator_type)
        model, families, counts = entry.get("gpu_model"), entry.get("families"), entry.get("counts")
        if not isinstance(model, str) or not model.strip():
            raise ShapeRegistryError(f"attached GPU {accelerator_type} gpu_model must be a name")
        if (
            not isinstance(families, list)
            or not families
            or not all(isinstance(family, str) and family for family in families)
            or len(set(families)) != len(families)
        ):
            raise ShapeRegistryError(f"attached GPU {accelerator_type} must list the families it attaches to")
        if (
            not isinstance(counts, list)
            or not counts
            or not all(_positive_int(count) for count in counts)
            or len(set(counts)) != len(counts)
        ):
            raise ShapeRegistryError(f"attached GPU {accelerator_type} counts must be distinct positive integers")
        gpu = AttachedGpu(accelerator_type=accelerator_type, model=model, counts=tuple(sorted(counts)))
        for family in families:
            by_family.setdefault(family, []).append(gpu)
    return {family: tuple(gpus) for family, gpus in by_family.items()}


def load_shapes(path: Path = DEFAULT_PATH) -> tuple[MachineShape, ...]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError as error:
        raise ShapeRegistryError(f"machine shape registry not found: {path}") from error
    except json.JSONDecodeError as error:
        raise ShapeRegistryError(f"machine shape registry is not valid JSON: {error}") from error
    attachable = _attached_gpus(data)
    shapes: list[MachineShape] = []
    seen: set[str] = set()
    for entry in data.get("shapes", []):
        missing = {"machine_type", "family", "variant", "vcpu", "memory_gib", "source_ref"} - entry.keys()
        if missing:
            raise ShapeRegistryError(f"shape entry is missing fields: {', '.join(sorted(missing))}")
        if entry["machine_type"] in seen:
            raise ShapeRegistryError(f"duplicate machine shape: {entry['machine_type']}")
        seen.add(entry["machine_type"])
        shapes.append(
            MachineShape(
                machine_type=entry["machine_type"],
                family=entry["family"],
                variant=entry["variant"],
                vcpu=int(entry["vcpu"]),
                memory_gib=Decimal(str(entry["memory_gib"])),
                source_ref=entry["source_ref"],
                gpu=_gpu(entry),
                attachable_gpus=attachable.get(entry["family"], ()),
            )
        )
    if not shapes:
        raise ShapeRegistryError(f"machine shape registry at {path} has no shapes")
    families = {shape.family for shape in shapes}
    unknown = sorted(set(attachable) - families)
    if unknown:
        raise ShapeRegistryError(f"attached_gpus names families with no shapes: {', '.join(unknown)}")
    bundled = sorted({shape.family for shape in shapes if shape.gpu is not None and shape.attachable_gpus})
    if bundled:
        raise ShapeRegistryError(f"families that come with GPUs cannot carry attached ones: {', '.join(bundled)}")
    return tuple(shapes)
