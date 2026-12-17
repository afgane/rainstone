"""The machine shape registry the publisher prices: catalog/gcp-machine-shapes.json."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from gcp_pricing.mapping import ATTACHED_GPUS, BUNDLED_GPUS
from gcp_pricing.shapes import AttachedGpu, ShapeRegistryError, load_shapes

REGISTRY = Path("catalog/gcp-machine-shapes.json")


def test_the_registry_has_exactly_the_72_verified_shapes() -> None:
    shapes = load_shapes(REGISTRY)
    assert len(shapes) == 72
    assert len({shape.machine_type for shape in shapes}) == 72


def test_highcpu_memory_is_the_official_1_gib_per_vcpu_not_the_runner_heuristic() -> None:
    """The GCP Batch runner's 0.9 GB/vCPU is a selection heuristic, not the
    machine's billable RAM; the catalog must price the real 1 GiB/vCPU.
    """
    shapes = {shape.machine_type: shape for shape in load_shapes(REGISTRY)}
    assert shapes["n2-highcpu-8"].memory_gib == Decimal("8")


def test_n2_highcpu_128_is_absent_from_the_registry() -> None:
    """The runner's common-size list can construct n2-highcpu-128, which is not
    in the official N2 highcpu table; the publisher must not invent a rate for it.
    """
    machine_types = {shape.machine_type for shape in load_shapes(REGISTRY)}
    assert "n2-highcpu-128" not in machine_types
    assert "n2-highcpu-96" in machine_types


def test_family_and_variant_vcpu_sizes_match_the_published_specification() -> None:
    shapes = load_shapes(REGISTRY)
    by_variant: dict[tuple[str, str], list[int]] = {}
    for shape in shapes:
        by_variant.setdefault((shape.family, shape.variant), []).append(shape.vcpu)
    common = [1, 2, 4, 8, 16, 32, 48, 60]
    n2_sizes = [2, 4, 8, 16, 32, 48, 64, 80, 96, 128]
    assert sorted(by_variant[("t2d", "standard")]) == common
    assert sorted(by_variant[("n2", "standard")]) == n2_sizes
    assert sorted(by_variant[("n2", "highmem")]) == n2_sizes
    assert sorted(by_variant[("n2", "highcpu")]) == [v for v in n2_sizes if v != 128]
    assert sorted(by_variant[("g2", "standard")]) == [4, 8, 12, 16, 24, 32, 48, 96]
    assert sorted(by_variant[("a2", "highgpu")]) == [12, 24, 48, 96]
    assert sorted(by_variant[("a2", "megagpu")]) == [96]
    n1_sizes = [2, 4, 8, 16, 32, 64, 96]
    assert sorted(by_variant[("n1", "standard")]) == [1, *n1_sizes]
    assert sorted(by_variant[("n1", "highmem")]) == n1_sizes
    assert sorted(by_variant[("n1", "highcpu")]) == n1_sizes


def test_memory_per_vcpu_ratio_holds_for_every_shape() -> None:
    ratios = {"standard": Decimal("4"), "highmem": Decimal("8"), "highcpu": Decimal("1")}
    # N1 is the older generation, with its own published ratios.
    n1_ratios = {"standard": Decimal("3.75"), "highmem": Decimal("6.5"), "highcpu": Decimal("0.9")}
    for shape in load_shapes(REGISTRY):
        if shape.family == "a2":
            continue
        expected = (n1_ratios if shape.family == "n1" else ratios)[shape.variant]
        assert shape.memory_gib == shape.vcpu * expected


def test_every_a2_shape_comes_with_its_published_a100_gpus_and_memory() -> None:
    shapes = {shape.machine_type: shape for shape in load_shapes(REGISTRY) if shape.family == "a2"}
    assert {name: (shape.vcpu, shape.memory_gib, shape.gpu.count) for name, shape in shapes.items()} == {
        "a2-highgpu-1g": (12, 85, 1),
        "a2-highgpu-2g": (24, 170, 2),
        "a2-highgpu-4g": (48, 340, 4),
        "a2-highgpu-8g": (96, 680, 8),
        "a2-megagpu-16g": (96, 1360, 16),
    }
    assert {shape.gpu.model for shape in shapes.values()} == {"NVIDIA A100 40GB"}


def test_every_g2_shape_comes_with_its_published_l4_gpu_count() -> None:
    gpus = {
        shape.machine_type: shape.gpu.count
        for shape in load_shapes(REGISTRY)
        if shape.family == "g2"
    }
    assert gpus == {
        "g2-standard-4": 1,
        "g2-standard-8": 1,
        "g2-standard-12": 1,
        "g2-standard-16": 1,
        "g2-standard-24": 2,
        "g2-standard-32": 1,
        "g2-standard-48": 4,
        "g2-standard-96": 8,
    }
    assert {shape.gpu.model for shape in load_shapes(REGISTRY) if shape.family == "g2"} == {"NVIDIA L4"}


def test_shapes_without_gpus_carry_none() -> None:
    assert all(shape.gpu is None for shape in load_shapes(REGISTRY) if shape.family not in {"g2", "a2"})


def _registry_with(tmp_path, **extra) -> Path:
    path = tmp_path / "shapes.json"
    entry = {
        "machine_type": "g2-standard-4",
        "family": "g2",
        "variant": "standard",
        "vcpu": 4,
        "memory_gib": "16",
        "source_ref": "https://example.invalid",
        **extra,
    }
    path.write_text(json.dumps({"shapes": [entry]}))
    return path


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"gpu_count": 1}, "both gpu_count and gpu_model"),
        ({"gpu_model": "NVIDIA L4"}, "both gpu_count and gpu_model"),
        ({"gpu_count": 0, "gpu_model": "NVIDIA L4"}, "positive integer"),
        ({"gpu_count": "1", "gpu_model": "NVIDIA L4"}, "positive integer"),
        ({"gpu_count": 1, "gpu_model": " "}, "must be a name"),
    ],
)
def test_an_incomplete_or_malformed_gpu_is_rejected(tmp_path, extra, message) -> None:
    with pytest.raises(ShapeRegistryError, match=message):
        load_shapes(_registry_with(tmp_path, **extra))


def test_a_duplicate_machine_type_is_rejected(tmp_path) -> None:
    bad = tmp_path / "shapes.json"
    bad.write_text(
        json.dumps(
            {
                "shapes": [
                    {
                        "machine_type": "n2-standard-2",
                        "family": "n2",
                        "variant": "standard",
                        "vcpu": 2,
                        "memory_gib": "8",
                        "source_ref": "https://example.invalid",
                    }
                ]
                * 2
            }
        )
    )
    with pytest.raises(ShapeRegistryError, match="duplicate"):
        load_shapes(bad)


def test_a_missing_registry_file_is_rejected(tmp_path) -> None:
    with pytest.raises(ShapeRegistryError, match="not found"):
        load_shapes(tmp_path / "missing.json")


def test_every_n1_shape_can_carry_one_two_or_four_t4s() -> None:
    t4 = AttachedGpu("nvidia-tesla-t4", "NVIDIA T4", (1, 2, 4))
    for shape in load_shapes(REGISTRY):
        assert shape.attachable_gpus == ((t4,) if shape.family == "n1" else ())


def test_the_registry_and_the_sku_mapping_agree_on_gpu_types() -> None:
    registry = json.loads(REGISTRY.read_text())
    bundled = {entry["family"]: entry["gpu_accelerator_type"] for entry in registry["shapes"] if "gpu_count" in entry}
    assert bundled == BUNDLED_GPUS
    assert tuple(entry["accelerator_type"] for entry in registry["attached_gpus"]) == ATTACHED_GPUS


def _registry_with_attached(tmp_path, attached) -> Path:
    path = tmp_path / "shapes.json"
    shapes = [
        {
            "machine_type": "n1-standard-4",
            "family": "n1",
            "variant": "standard",
            "vcpu": 4,
            "memory_gib": "15",
            "source_ref": "https://example.invalid",
        },
        {
            "machine_type": "g2-standard-4",
            "family": "g2",
            "variant": "standard",
            "vcpu": 4,
            "memory_gib": "16",
            "gpu_count": 1,
            "gpu_model": "NVIDIA L4",
            "source_ref": "https://example.invalid",
        },
    ]
    path.write_text(json.dumps({"shapes": shapes, "attached_gpus": attached}))
    return path


T4 = {"accelerator_type": "nvidia-tesla-t4", "gpu_model": "NVIDIA T4", "families": ["n1"], "counts": [1, 2, 4]}


@pytest.mark.parametrize(
    ("attached", "message"),
    [
        ({}, "must be a list"),
        ([{**T4, "accelerator_type": ""}], "needs an accelerator_type"),
        ([T4, T4], "duplicate attached GPU"),
        ([{**T4, "gpu_model": ""}], "must be a name"),
        ([{**T4, "families": []}], "must list the families"),
        ([{**T4, "families": ["n1", "n1"]}], "must list the families"),
        ([{**T4, "counts": [0]}], "distinct positive integers"),
        ([{**T4, "counts": [1, 1]}], "distinct positive integers"),
        ([{**T4, "families": ["n9"]}], "families with no shapes: n9"),
        ([{**T4, "families": ["g2"]}], "cannot carry attached ones: g2"),
    ],
)
def test_a_malformed_attached_gpu_is_rejected(tmp_path, attached, message) -> None:
    with pytest.raises(ShapeRegistryError, match=message):
        load_shapes(_registry_with_attached(tmp_path, attached))
