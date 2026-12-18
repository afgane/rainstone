"""Select CPU, RAM and GPU SKUs per purchase model and normalize them to hourly rates.

https://docs.cloud.google.com/billing/docs/reference/rest/v1/services.skus/list

Matching combines structured category fields (the usage type each purchase
model is billed under) with an *anchored* description prefix, so a lookalike
such as "N2 Custom Instance Core running in Americas", "N2D AMD Instance Core
running in Americas" or "Nvidia Tesla A100 80GB GPU running in Americas" does
not accidentally match the "N2 Instance Core" or "Nvidia Tesla A100 GPU"
prefix. A short excluded-terms list is a second, independent guard against
the same lookalikes; a purchase model's own terms ("Spot", "DWS") are only
allowed when matching that model.

Only the regions in `PRICED_REGIONS` are priced. Adding a region is adding it
there: every SKU pattern below is region-independent.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from gcp_pricing.shapes import MachineShape

MAPPING_VERSION = "gcp-compute-v3"
# us-central1 is where AnVIL runs Galaxy and its Batch work; us-east4 is where
# the development and test deployments run.
PRICED_REGIONS = ("us-central1", "us-east4")
PURCHASE_MODELS = ("on_demand", "spot", "flex_start")

Component = Literal["cpu", "ram", "gpu"]

# Flex-start VMs are billed under "DWS Defined Duration" SKUs at the OnDemand
# usage type; Spot VMs under "Spot Preemptible" SKUs at the Preemptible one.
USAGE_TYPES = {"on_demand": "OnDemand", "spot": "Preemptible", "flex_start": "OnDemand"}
MODEL_TERMS = {"on_demand": (), "spot": ("Spot", "Preemptible"), "flex_start": ("DWS",)}
EXCLUDED_DESCRIPTION_TERMS = (
    "Custom",
    "Sole Tenancy",
    "Premium",
    "Spot",
    "Preemptible",
    "DWS",
    "Calendar",
    "Commitment",
    "Reserved",
    "Extreme",
    "Virtual Workstation",
)

# Each family's predefined CPU and RAM SKU descriptions are shared by every
# variant (standard/highmem/highcpu): GCP charges per provisioned vCPU and per
# provisioned GiB regardless of which named variant asked for them, so one
# CPU/RAM rate per family, purchase model and region prices every shape.
# The second name is how flex-start SKUs spell the family; None means Google
# offers no flex-start VMs of that family.
MACHINE_SKU_NAMES: dict[str, tuple[str, str | None]] = {
    "t2d": ("T2D AMD Instance", None),
    "n2": ("N2 Instance", None),
    "g2": ("G2 Instance", "G2"),
    "a2": ("A2 Instance", "A2"),
    "n1": ("N1 Predefined Instance", "N1 Predefined"),
}
GPU_SKU_NAMES = {
    "nvidia-l4": "Nvidia L4 GPU",
    "nvidia-tesla-a100": "Nvidia Tesla A100 GPU",
    "nvidia-tesla-t4": "Nvidia Tesla T4 GPU",
}
# G2 and A2 machine types come with a fixed number of GPUs that GCP bills per
# GPU-hour under their own SKU, apart from the machine's vCPUs and memory. A
# family listed here is only priced where its GPU rate resolves too, since a
# rate without it would understate the machine's cost.
BUNDLED_GPUS = {"g2": "nvidia-l4", "a2": "nvidia-tesla-a100"}
# GPUs billed apart from the machine they are attached to; which families
# carry them, and how many, is the shape registry's `attached_gpus`.
ATTACHED_GPUS = ("nvidia-tesla-t4",)


def _sku_prefixes() -> dict[tuple[str, str, Component], str]:
    prefixes: dict[tuple[str, str, Component], str] = {}
    for family, (name, flex_start_name) in MACHINE_SKU_NAMES.items():
        for part, component in (("Core", "cpu"), ("Ram", "ram")):
            prefixes[("on_demand", family, component)] = f"{name} {part} running in"
            prefixes[("spot", family, component)] = f"Spot Preemptible {name} {part} running in"
            if flex_start_name is not None:
                prefixes[("flex_start", family, component)] = (
                    f"DWS Defined Duration {flex_start_name} {part} running in"
                )
    for gpu, name in GPU_SKU_NAMES.items():
        prefixes[("on_demand", gpu, "gpu")] = f"{name} running in"
        prefixes[("spot", gpu, "gpu")] = f"{name} attached to Spot Preemptible VMs running in"
        prefixes[("flex_start", gpu, "gpu")] = f"{name} attached to DWS Defined Duration VMs running in"
    return prefixes


# Keyed by (purchase model, family or GPU type, component). GPU descriptions
# have been seen in both "Nvidia" and "NVIDIA" spellings.
SKU_PATTERNS: dict[tuple[str, str, Component], re.Pattern[str]] = {
    key: re.compile("^" + re.escape(prefix), re.IGNORECASE if key[2] == "gpu" else 0)
    for key, prefix in _sku_prefixes().items()
}
EXPECTED_USAGE_UNIT: dict[Component, str] = {"cpu": "h", "ram": "GiBy.h", "gpu": "h"}


class MappingError(ValueError):
    """A SKU could not be normalized into a trustworthy hourly component rate."""


@dataclass(frozen=True)
class PricePoint:
    sku_id: str
    description: str
    rate_per_unit: Decimal
    usage_unit: str
    effective_time: str | None


@dataclass(frozen=True)
class ComponentRates:
    """One family's price points for one purchase model, applicable in one region.

    `gpu` is set exactly for the families in `BUNDLED_GPUS`.
    """

    cpu: PricePoint
    ram: PricePoint
    gpu: PricePoint | None = None

    def points(self) -> tuple[PricePoint, ...]:
        return tuple(point for point in (self.cpu, self.ram, self.gpu) if point is not None)


@dataclass(frozen=True)
class PriceTable:
    """Every price point one run resolved.

    `machines` is keyed by (family, purchase model, region); `gpus` by (GPU
    type, purchase model, region), for pricing GPUs attached to a machine.
    """

    machines: dict[tuple[str, str, str], ComponentRates]
    gpus: dict[tuple[str, str, str], PricePoint]

    def points(self) -> list[PricePoint]:
        return [point for rates in self.machines.values() for point in rates.points()] + list(
            self.gpus.values()
        )


def classify_sku(sku: dict) -> tuple[str, str, Component] | None:
    """(purchase model, family or GPU type, component) for a SKU this catalog uses."""
    category = sku.get("category") or {}
    if category.get("resourceFamily") != "Compute":
        return None
    description = sku.get("description") or ""
    for (model, kind, component), pattern in SKU_PATTERNS.items():
        if category.get("usageType") != USAGE_TYPES[model]:
            continue
        excluded = [term for term in EXCLUDED_DESCRIPTION_TERMS if term not in MODEL_TERMS[model]]
        if any(term in description for term in excluded):
            continue
        if pattern.match(description):
            return model, kind, component
    return None


def _money_to_decimal(unit_price: dict, *, sku_id: str) -> Decimal:
    try:
        units = Decimal(str(unit_price.get("units", "0")))
        nanos = Decimal(int(unit_price.get("nanos", 0))) / Decimal("1000000000")
    except InvalidOperation as error:
        raise MappingError(f"SKU {sku_id} unit price is not decimal: {unit_price}") from error
    return units + nanos


def _select_pricing_info(sku: dict, *, now: datetime) -> dict:
    """The latest pricing entry already effective at the retrieval time.

    Never the newest entry outright: a future-dated price change must not be
    published before it actually takes effect.
    """
    sku_id = sku.get("skuId", "?")
    infos = sku.get("pricingInfo") or []
    if not infos:
        raise MappingError(f"SKU {sku_id} has no pricingInfo")
    applicable: list[tuple[datetime, dict]] = []
    for info in infos:
        effective = info.get("effectiveTime")
        when = datetime.min.replace(tzinfo=UTC)
        if effective:
            when = datetime.fromisoformat(effective.replace("Z", "+00:00"))
            if when > now:
                continue
        applicable.append((when, info))
    if not applicable:
        raise MappingError(f"SKU {sku_id} has no pricing effective by {now.isoformat()}")
    applicable.sort(key=lambda pair: pair[0])
    return applicable[-1][1]


def price_point(sku: dict, component: Component, *, now: datetime) -> PricePoint:
    sku_id = sku.get("skuId", "?")
    info = _select_pricing_info(sku, now=now)
    return PricePoint(
        sku_id=sku_id,
        description=sku.get("description", ""),
        rate_per_unit=info_rate(info, component, sku_id=sku_id),
        usage_unit=EXPECTED_USAGE_UNIT[component],
        effective_time=info.get("effectiveTime"),
    )


def info_rate(info: dict, component: Component, *, sku_id: str) -> Decimal:
    """The per-unit USD rate one pricing entry states, or MappingError."""
    if info.get("currencyConversionRate", 1) != 1:
        raise MappingError(f"SKU {sku_id} carries a non-unit currency conversion rate")
    expression = info.get("pricingExpression") or {}
    usage_unit = expression.get("usageUnit")
    if usage_unit != EXPECTED_USAGE_UNIT[component]:
        raise MappingError(
            f"SKU {sku_id} ({component}) has usage unit {usage_unit!r}, expected "
            f"{EXPECTED_USAGE_UNIT[component]!r}"
        )
    tiers = expression.get("tieredRates") or []
    if len(tiers) != 1:
        raise MappingError(f"SKU {sku_id} has {len(tiers)} pricing tiers, expected exactly one")
    tier = tiers[0]
    if Decimal(str(tier.get("startUsageAmount", 0))) != 0:
        raise MappingError(f"SKU {sku_id} tier does not start at zero usage")
    unit_price = tier.get("unitPrice") or {}
    if unit_price.get("currencyCode") != "USD":
        raise MappingError(f"SKU {sku_id} is not priced in USD")
    return _money_to_decimal(unit_price, sku_id=sku_id)


def build_region_rates(skus: list[dict], *, now: datetime) -> tuple[PriceTable, list[str]]:
    """Every resolvable price point in the priced regions, plus a list of problems.

    A problem names a combination this run could not price: an ambiguous SKU
    set, a malformed price, or a family missing a component. Nothing here
    ever substitutes another region's or purchase model's rate for a missing
    one. Regions outside `PRICED_REGIONS` are skipped without being reported.
    """
    candidates: dict[tuple[str, str, Component, str], list[dict]] = defaultdict(list)
    for sku in skus:
        classified = classify_sku(sku)
        if classified is None:
            continue
        for region in sku.get("serviceRegions") or []:
            if region in PRICED_REGIONS:
                candidates[(*classified, region)].append(sku)

    problems: list[str] = []
    points: dict[tuple[str, str, Component, str], PricePoint] = {}
    for (model, kind, component, region), matches in sorted(candidates.items()):
        if len(matches) != 1:
            ids = ", ".join(sku.get("skuId", "?") for sku in matches)
            problems.append(
                f"{len(matches)} candidate {component} SKUs for {kind} {model} in {region}: {ids}"
            )
            continue
        try:
            points[(model, kind, component, region)] = price_point(matches[0], component, now=now)
        except MappingError as error:
            problems.append(str(error))

    machines: dict[tuple[str, str, str], ComponentRates] = {}
    gpus: dict[tuple[str, str, str], PricePoint] = {}
    families = sorted({(kind, model, region) for model, kind, component, region in points if component != "gpu"})
    for family, model, region in families:
        parts = {
            component: points.get((model, family, component, region)) for component in ("cpu", "ram")
        }
        if family in BUNDLED_GPUS:
            parts["gpu"] = points.get((model, BUNDLED_GPUS[family], "gpu", region))
        missing = [component for component, point in parts.items() if point is None]
        if missing:
            problems.append(f"{family} {model} in {region} is missing its {' and '.join(missing)} rate")
            continue
        machines[(family, model, region)] = ComponentRates(cpu=parts["cpu"], ram=parts["ram"], gpu=parts.get("gpu"))
    for (model, kind, component, region), point in points.items():
        if component == "gpu" and kind in ATTACHED_GPUS:
            gpus[(kind, model, region)] = point
    return PriceTable(machines=machines, gpus=gpus), problems


def configuration_components(
    shape: MachineShape, rates: ComponentRates, attached: tuple[PricePoint, int] | None = None
) -> list[tuple[Component, PricePoint, Decimal]]:
    """(role, price point, quantity) for everything a VM configuration is billed for.

    `attached` is the price point and count of GPUs attached to the machine.
    """
    components: list[tuple[Component, PricePoint, Decimal]] = [
        ("cpu", rates.cpu, Decimal(shape.vcpu)),
        ("ram", rates.ram, shape.memory_gib),
    ]
    if shape.gpu is not None:
        if rates.gpu is None:
            raise MappingError(f"{shape.machine_type} has GPUs but its family has no GPU rate")
        components.append(("gpu", rates.gpu, Decimal(shape.gpu.count)))
    if attached is not None:
        point, count = attached
        components.append(("gpu", point, Decimal(count)))
    return components


def configuration_hourly_rate(components: list[tuple[Component, PricePoint, Decimal]]) -> Decimal:
    return sum((quantity * point.rate_per_unit for _role, point, quantity in components), Decimal(0))
