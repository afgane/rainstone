"""SKU selection and normalization: purchase model, family, GPU and component
matching, unit conversion, ambiguity handling, and rejection of lookalike or
malformed SKUs.
"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from gcp_pricing.mapping import (
    SKU_PATTERNS,
    ComponentRates,
    MappingError,
    PricePoint,
    build_region_rates,
    classify_sku,
    configuration_components,
    configuration_hourly_rate,
    price_point,
)
from gcp_pricing.shapes import MachineShape, ShapeGpu

NOW = datetime(2026, 9, 22, tzinfo=UTC)


def sku(
    sku_id: str,
    description: str,
    *,
    resource_family: str = "Compute",
    usage_type: str = "OnDemand",
    regions: list[str] | None = None,
    units: str = "0",
    nanos: int = 31_611_000,
    usage_unit: str = "h",
    currency: str = "USD",
    effective: str | None = "2026-01-01T00:00:00Z",
    start_usage: float = 0,
    tier_count: int = 1,
) -> dict:
    tier = {
        "startUsageAmount": start_usage,
        "unitPrice": {"currencyCode": currency, "units": units, "nanos": nanos},
    }
    return {
        "skuId": sku_id,
        "description": description,
        "category": {"resourceFamily": resource_family, "usageType": usage_type},
        "serviceRegions": regions if regions is not None else ["us-central1"],
        "pricingInfo": [
            {
                "effectiveTime": effective,
                "pricingExpression": {"usageUnit": usage_unit, "tieredRates": [tier] * tier_count},
                "currencyConversionRate": 1,
            }
        ],
    }


# Live descriptions, checked against the Cloud Billing Catalog.
CLASSIFIED = [
    ("T2D AMD Instance Core running in Americas", "OnDemand", ("on_demand", "t2d", "cpu")),
    ("T2D AMD Instance Ram running in Virginia", "OnDemand", ("on_demand", "t2d", "ram")),
    ("N2 Instance Core running in Americas", "OnDemand", ("on_demand", "n2", "cpu")),
    ("N2 Instance Ram running in Americas", "OnDemand", ("on_demand", "n2", "ram")),
    ("G2 Instance Core running in Americas", "OnDemand", ("on_demand", "g2", "cpu")),
    ("A2 Instance Ram running in Virginia", "OnDemand", ("on_demand", "a2", "ram")),
    ("N1 Predefined Instance Core running in Americas", "OnDemand", ("on_demand", "n1", "cpu")),
    ("N1 Predefined Instance Ram running in Virginia", "OnDemand", ("on_demand", "n1", "ram")),
    ("Nvidia L4 GPU running in Americas", "OnDemand", ("on_demand", "nvidia-l4", "gpu")),
    ("NVIDIA L4 GPU running in Virginia", "OnDemand", ("on_demand", "nvidia-l4", "gpu")),
    ("Nvidia Tesla A100 GPU running in Americas", "OnDemand", ("on_demand", "nvidia-tesla-a100", "gpu")),
    ("Nvidia Tesla T4 GPU running in Virginia", "OnDemand", ("on_demand", "nvidia-tesla-t4", "gpu")),
    ("Spot Preemptible T2D AMD Instance Core running in Americas", "Preemptible", ("spot", "t2d", "cpu")),
    ("Spot Preemptible N2 Instance Ram running in Virginia", "Preemptible", ("spot", "n2", "ram")),
    ("Spot Preemptible G2 Instance Core running in Americas", "Preemptible", ("spot", "g2", "cpu")),
    ("Spot Preemptible A2 Instance Ram running in Americas", "Preemptible", ("spot", "a2", "ram")),
    ("Spot Preemptible N1 Predefined Instance Core running in Virginia", "Preemptible", ("spot", "n1", "cpu")),
    (
        "Nvidia L4 GPU attached to Spot Preemptible VMs running in Americas",
        "Preemptible",
        ("spot", "nvidia-l4", "gpu"),
    ),
    (
        "Nvidia Tesla A100 GPU attached to Spot Preemptible VMs running in Virginia",
        "Preemptible",
        ("spot", "nvidia-tesla-a100", "gpu"),
    ),
    (
        "Nvidia Tesla T4 GPU attached to Spot Preemptible VMs running in Americas",
        "Preemptible",
        ("spot", "nvidia-tesla-t4", "gpu"),
    ),
    ("DWS Defined Duration G2 Core running in Americas", "OnDemand", ("flex_start", "g2", "cpu")),
    ("DWS Defined Duration A2 Ram running in Virginia", "OnDemand", ("flex_start", "a2", "ram")),
    ("DWS Defined Duration N1 Predefined Core running in Americas", "OnDemand", ("flex_start", "n1", "cpu")),
    (
        "Nvidia L4 GPU attached to DWS Defined Duration VMs running in Virginia",
        "OnDemand",
        ("flex_start", "nvidia-l4", "gpu"),
    ),
    (
        "Nvidia Tesla A100 GPU attached to DWS Defined Duration VMs running in Americas",
        "OnDemand",
        ("flex_start", "nvidia-tesla-a100", "gpu"),
    ),
    (
        "Nvidia Tesla T4 GPU attached to DWS Defined Duration VMs running in Americas",
        "OnDemand",
        ("flex_start", "nvidia-tesla-t4", "gpu"),
    ),
]


@pytest.mark.parametrize(("description", "usage_type", "expected"), CLASSIFIED)
def test_each_purchase_model_family_and_gpu_is_classified(description, usage_type, expected) -> None:
    assert classify_sku(sku("X", description, usage_type=usage_type)) == expected


def test_there_is_no_flex_start_pattern_for_t2d_or_n2() -> None:
    """Google has no DWS SKUs for them; Galaxy gives CPU jobs standard VMs."""
    assert {kind for model, kind, _component in SKU_PATTERNS if model == "flex_start"} == {
        "g2", "a2", "n1", "nvidia-l4", "nvidia-tesla-a100", "nvidia-tesla-t4"
    }


@pytest.mark.parametrize(
    ("description", "usage_type"),
    [
        ("Nvidia L4 GPU Virtual Workstation running in Americas", "OnDemand"),
        ("Spot Preemptible Nvidia L4 GPU running in Americas", "OnDemand"),
        ("Commitment v1: Nvidia L4 GPU running in Americas", "OnDemand"),
        ("G2 Custom Instance Core running in Americas", "OnDemand"),
        ("Spot Preemptible G2 Custom Instance Core running in Americas", "Preemptible"),
        ("DWS Defined Duration G2 Custom Core running in Americas", "OnDemand"),
        ("N2D AMD Instance Core running in Americas", "OnDemand"),
        ("N2 Custom Instance Core running in Americas", "OnDemand"),
        ("T2A Instance Core running in Americas", "OnDemand"),
        ("Commitment v1: N2 Predefined Instance Core", "OnDemand"),
        ("Sole Tenancy N2 Instance Core running in Americas", "OnDemand"),
        ("Premium N2 Instance Core running in Americas", "OnDemand"),
        ("N1 Custom Instance Core running in Americas", "OnDemand"),
        ("Nvidia Tesla A100 80GB GPU running in Americas", "OnDemand"),
        ("Nvidia Tesla A100 80GB GPU attached to Spot Preemptible VMs running in Americas", "Preemptible"),
        ("Nvidia Tesla A100 80GB GPU attached to DWS Defined Duration VMs running in Americas", "OnDemand"),
        ("Reserved Nvidia Tesla A100 GPU in Americas", "OnDemand"),
        ("DWS Calendar Mode A2 Instance Core running in Americas", "OnDemand"),
        ("DWS Calendar Mode G2 Core running in Americas", "OnDemand"),
        ("Nvidia Tesla T4 Virtual Workstation GPU running in Americas", "OnDemand"),
        (
            "Nvidia Tesla T4 Virtual Workstation GPU attached to Spot Preemptible VMs running in Americas",
            "Preemptible",
        ),
        # Legacy preemptible VMs, not Spot: Galaxy never asks for them.
        ("Preemptible N1 Predefined Instance Core running in Americas", "Preemptible"),
        ("Preemptible Nvidia Tesla T4 GPU running in Americas", "Preemptible"),
    ],
)
def test_lookalikes_are_never_classified(description: str, usage_type: str) -> None:
    assert classify_sku(sku("X", description, usage_type=usage_type)) is None


@pytest.mark.parametrize(
    ("description", "usage_type"),
    [
        # A purchase model's SKU billed under another model's usage type.
        ("N2 Instance Core running in Americas", "Preemptible"),
        ("Spot Preemptible N2 Instance Core running in Americas", "OnDemand"),
        ("DWS Defined Duration G2 Core running in Americas", "Preemptible"),
        ("Nvidia Tesla T4 GPU attached to Spot Preemptible VMs running in Americas", "OnDemand"),
    ],
)
def test_a_sku_under_the_wrong_usage_type_is_excluded(description: str, usage_type: str) -> None:
    assert classify_sku(sku("X", description, usage_type=usage_type)) is None


def test_non_compute_resource_family_is_excluded() -> None:
    candidate = sku("X", "N2 Instance Core running in Americas", resource_family="Storage")
    assert classify_sku(candidate) is None


def test_cpu_unit_conversion_from_units_and_nanos() -> None:
    point = price_point(sku("A", "N2 Instance Core running in Americas", nanos=31_611_000), "cpu", now=NOW)
    assert point.rate_per_unit == Decimal("0.031611")


def test_ram_unit_conversion_from_units_and_nanos() -> None:
    point = price_point(
        sku("B", "N2 Instance Ram running in Americas", nanos=4_237_000, usage_unit="GiBy.h"),
        "ram",
        now=NOW,
    )
    assert point.rate_per_unit == Decimal("0.004237")


def test_a_mismatched_usage_unit_is_rejected() -> None:
    # A RAM SKU that (wrongly) carries the CPU usage unit must fail loudly
    # rather than be normalized as if it were per-vCPU.
    candidate = sku("B", "N2 Instance Ram running in Americas", usage_unit="h")
    with pytest.raises(MappingError, match="usage unit"):
        price_point(candidate, "ram", now=NOW)


def test_a_non_usd_price_is_rejected() -> None:
    with pytest.raises(MappingError, match="USD"):
        price_point(sku("A", "N2 Instance Core running in Americas", currency="EUR"), "cpu", now=NOW)


def test_a_tiered_price_is_rejected_rather_than_guessed() -> None:
    with pytest.raises(MappingError, match="tier"):
        price_point(sku("A", "N2 Instance Core running in Americas", tier_count=2), "cpu", now=NOW)


def test_a_tier_that_does_not_start_at_zero_is_rejected() -> None:
    with pytest.raises(MappingError, match="zero usage"):
        price_point(sku("A", "N2 Instance Core running in Americas", start_usage=100), "cpu", now=NOW)


def test_a_future_dated_price_is_never_selected() -> None:
    candidate = sku("A", "N2 Instance Core running in Americas", effective="2099-01-01T00:00:00Z")
    with pytest.raises(MappingError, match="no pricing effective"):
        price_point(candidate, "cpu", now=NOW)


def test_the_latest_applicable_price_wins_over_an_older_one() -> None:
    candidate = sku("A", "N2 Instance Core running in Americas")
    candidate["pricingInfo"] = [
        {
            "effectiveTime": "2020-01-01T00:00:00Z",
            "pricingExpression": {
                "usageUnit": "h",
                "tieredRates": [
                    {"startUsageAmount": 0, "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 1}}
                ],
            },
            "currencyConversionRate": 1,
        },
        {
            "effectiveTime": "2026-01-01T00:00:00Z",
            "pricingExpression": {
                "usageUnit": "h",
                "tieredRates": [
                    {
                        "startUsageAmount": 0,
                        "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 31_611_000},
                    }
                ],
            },
            "currencyConversionRate": 1,
        },
    ]
    point = price_point(candidate, "cpu", now=NOW)
    assert point.rate_per_unit == Decimal("0.031611")
    assert point.effective_time == "2026-01-01T00:00:00Z"


def test_region_rates_pair_cpu_and_ram_by_family_model_and_region() -> None:
    skus = [
        sku("cpu-n2", "N2 Instance Core running in Americas", regions=["us-central1", "us-east4"]),
        sku(
            "ram-n2",
            "N2 Instance Ram running in Americas",
            regions=["us-central1", "us-east4"],
            nanos=4_237_000,
            usage_unit="GiBy.h",
        ),
        sku("cpu-n2-spot", "Spot Preemptible N2 Instance Core running in Americas", usage_type="Preemptible"),
        sku(
            "ram-n2-spot",
            "Spot Preemptible N2 Instance Ram running in Americas",
            usage_type="Preemptible",
            usage_unit="GiBy.h",
        ),
    ]
    table, problems = build_region_rates(skus, now=NOW)
    assert problems == []
    assert set(table.machines) == {
        ("n2", "on_demand", "us-central1"),
        ("n2", "on_demand", "us-east4"),
        ("n2", "spot", "us-central1"),
    }
    assert table.machines[("n2", "on_demand", "us-central1")].cpu.sku_id == "cpu-n2"
    assert table.machines[("n2", "spot", "us-central1")].ram.sku_id == "ram-n2-spot"


def test_a_missing_ram_pair_blocks_that_family_region_but_not_others() -> None:
    skus = [
        sku("cpu-n2", "N2 Instance Core running in Americas", regions=["us-central1"]),
        # No matching RAM SKU for N2 at all.
        sku("cpu-t2d", "T2D AMD Instance Core running in Americas", regions=["us-central1"]),
        sku(
            "ram-t2d",
            "T2D AMD Instance Ram running in Americas",
            regions=["us-central1"],
            nanos=3_910_000,
            usage_unit="GiBy.h",
        ),
    ]
    table, problems = build_region_rates(skus, now=NOW)
    assert ("n2", "on_demand", "us-central1") not in table.machines
    assert ("t2d", "on_demand", "us-central1") in table.machines
    assert any("n2 on_demand in us-central1 is missing its ram rate" in problem for problem in problems)


def test_duplicate_candidate_skus_for_the_same_family_region_are_ambiguous() -> None:
    skus = [
        sku("cpu-n2-a", "N2 Instance Core running in Americas", regions=["us-central1"]),
        sku("cpu-n2-b", "N2 Instance Core running in Americas", regions=["us-central1"]),
    ]
    table, problems = build_region_rates(skus, now=NOW)
    assert table.machines == {}
    assert any("candidate cpu SKUs for n2 on_demand in us-central1" in problem for problem in problems)


def test_an_ambiguous_attached_gpu_is_reported_and_not_priced() -> None:
    skus = [
        sku("t4-a", "Nvidia Tesla T4 GPU running in Americas"),
        sku("t4-b", "Nvidia Tesla T4 GPU running in Americas"),
    ]
    table, problems = build_region_rates(skus, now=NOW)
    assert table.gpus == {}
    assert any("candidate gpu SKUs for nvidia-tesla-t4 on_demand in us-central1" in problem for problem in problems)


def test_no_cross_region_fallback_when_a_region_has_no_candidate_sku() -> None:
    skus = [
        sku("cpu-n2", "N2 Instance Core running in Americas", regions=["us-central1"]),
        sku(
            "ram-n2",
            "N2 Instance Ram running in Americas",
            regions=["us-central1"],
            nanos=4_237_000,
            usage_unit="GiBy.h",
        ),
    ]
    table, _problems = build_region_rates(skus, now=NOW)
    assert "us-east4" not in {region for _family, _model, region in table.machines}


def _g2_skus(regions: list[str], *, with_gpu: bool = True) -> list[dict]:
    skus = [
        sku("cpu-g2", "G2 Instance Core running in Americas", regions=regions, nanos=24_988_000),
        sku("ram-g2", "G2 Instance Ram running in Americas", regions=regions, nanos=2_928_000, usage_unit="GiBy.h"),
    ]
    if with_gpu:
        skus.append(sku("gpu-l4", "Nvidia L4 GPU running in Americas", regions=regions, nanos=560_040_000))
    return skus


def test_g2_rates_carry_its_gpu() -> None:
    table, problems = build_region_rates(_g2_skus(["us-central1"]), now=NOW)
    assert problems == []
    rates = table.machines[("g2", "on_demand", "us-central1")]
    assert rates.gpu is not None
    assert rates.gpu.sku_id == "gpu-l4"
    assert rates.gpu.rate_per_unit == Decimal("0.56004")


def test_a_bundled_gpu_is_not_offered_for_attaching() -> None:
    table, _problems = build_region_rates(_g2_skus(["us-central1"]), now=NOW)
    assert table.gpus == {}


def test_g2_without_a_gpu_rate_is_not_priced_at_all() -> None:
    """A G2 rate from vCPU and memory alone would understate what it cost."""
    table, problems = build_region_rates(_g2_skus(["us-central1"], with_gpu=False), now=NOW)
    assert ("g2", "on_demand", "us-central1") not in table.machines
    assert any("g2 on_demand in us-central1 is missing its gpu rate" in problem for problem in problems)


def test_a_bundled_gpu_rate_of_another_purchase_model_is_never_used() -> None:
    skus = [
        sku("cpu-a2", "DWS Defined Duration A2 Core running in Virginia", regions=["us-east4"]),
        sku("ram-a2", "DWS Defined Duration A2 Ram running in Virginia", regions=["us-east4"], usage_unit="GiBy.h"),
        sku("a100", "Nvidia Tesla A100 GPU running in Virginia", regions=["us-east4"]),
    ]
    table, problems = build_region_rates(skus, now=NOW)
    assert ("a2", "flex_start", "us-east4") not in table.machines
    assert problems == ["a2 flex_start in us-east4 is missing its gpu rate"]


def test_a_gpu_with_the_wrong_usage_unit_is_rejected() -> None:
    candidate = sku("gpu-l4", "Nvidia L4 GPU running in Americas", usage_unit="GiBy.h")
    with pytest.raises(MappingError, match="usage unit"):
        price_point(candidate, "gpu", now=NOW)


def test_regions_outside_the_priced_list_are_not_priced_or_reported() -> None:
    skus = [
        sku("cpu-n2", "N2 Instance Core running in Americas", regions=["us-east1", "us-east4", "southamerica-east1"]),
        sku(
            "ram-n2",
            "N2 Instance Ram running in Americas",
            regions=["us-east1", "us-east4", "northamerica-northeast1"],
            nanos=4_237_000,
            usage_unit="GiBy.h",
        ),
        sku("t4", "Nvidia Tesla T4 GPU running in Americas", regions=["us-west1"]),
    ]
    table, problems = build_region_rates(skus, now=NOW)
    assert set(table.machines) == {("n2", "on_demand", "us-east4")}
    assert table.gpus == {}
    assert problems == []


def _point(rate: str, unit: str) -> PricePoint:
    return PricePoint("sku", "description", Decimal(rate), unit, None)


def test_a_gpu_machine_adds_each_of_its_gpus_to_the_rate() -> None:
    shape = MachineShape(
        "g2-standard-24", "g2", "standard", 24, Decimal("96"), "https://example.invalid", ShapeGpu(2, "NVIDIA L4")
    )
    rates = ComponentRates(_point("0.024988", "h"), _point("0.002928", "GiBy.h"), _point("0.56004", "h"))
    # 24 * 0.024988 + 96 * 0.002928 + 2 * 0.56004
    assert configuration_hourly_rate(configuration_components(shape, rates)) == Decimal("2.00088")


def test_attached_gpus_add_their_count_times_their_rate() -> None:
    shape = MachineShape("n1-standard-4", "n1", "standard", 4, Decimal("15"), "https://example.invalid")
    rates = ComponentRates(_point("0.031611", "h"), _point("0.004237", "GiBy.h"))
    components = configuration_components(shape, rates, (_point("0.35", "h"), 2))
    assert [(role, quantity) for role, _price, quantity in components] == [
        ("cpu", Decimal(4)),
        ("ram", Decimal(15)),
        ("gpu", Decimal(2)),
    ]
    # 4 * 0.031611 + 15 * 0.004237 + 2 * 0.35
    assert configuration_hourly_rate(components) == Decimal("0.889999")


def test_a_gpu_machine_without_a_gpu_rate_fails_rather_than_underprices() -> None:
    shape = MachineShape(
        "g2-standard-4", "g2", "standard", 4, Decimal("16"), "https://example.invalid", ShapeGpu(1, "NVIDIA L4")
    )
    rates = ComponentRates(_point("0.024988", "h"), _point("0.002928", "GiBy.h"))
    with pytest.raises(MappingError, match="no GPU rate"):
        configuration_components(shape, rates)
