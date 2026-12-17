"""Assemble, compare, sign and write the publisher's catalog artifact.

Reuses `rainstone.catalog.canonical_content` for the exact bytes that get
signed, and `rainstone.prices.is_new_price` for whether a price changed, so
the publisher and the application never disagree about what a signature
covers or which prices a deployment would store.
"""

import base64
import hashlib
import json
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from rainstone.catalog import canonical_content, rate_accelerators
from rainstone.prices import is_new_price

from gcp_pricing.mapping import (
    ATTACHED_GPUS,
    MACHINE_SKU_NAMES,
    MAPPING_VERSION,
    PRICED_REGIONS,
    PURCHASE_MODELS,
    SKU_PATTERNS,
    PricePoint,
    PriceTable,
    configuration_components,
    configuration_hourly_rate,
)
from gcp_pricing.shapes import MachineShape

SCHEMA_VERSION = 3
# Far above the expected size; an artifact this large means the mapping or
# the registry produced far more rates than intended.
MAX_CATALOG_BYTES = 2_000_000
MACHINE_FAMILIES = tuple(MACHINE_SKU_NAMES)
# Every family and attached GPU must price us-central1, where AnVIL runs, for
# every purchase model Google offers it under, or the run fails. Other priced
# regions are published where Google lists the price.
REQUIRED_REGIONS: dict[tuple[str, str], tuple[str, ...]] = {
    (kind, model): ("us-central1",)
    for model, kind, component in SKU_PATTERNS
    if component == "cpu" or kind in ATTACHED_GPUS
}
SOURCE_URLS = (
    "https://docs.cloud.google.com/billing/v1/how-tos/catalog-api",
    "https://docs.cloud.google.com/compute/docs/general-purpose-machines",
    "https://docs.cloud.google.com/compute/docs/accelerator-optimized-machines",
    "https://docs.cloud.google.com/compute/docs/gpus",
)
COVERAGE_NOTE = (
    "T2D standard, N2 standard/highmem/highcpu, G2 standard, A2 highgpu/"
    "megagpu and N1 standard/highmem/highcpu compute list prices, on-demand, "
    "Spot and flex-start where Google offers them, for the regions listed "
    "above. G2 and A2 prices include the GPUs that come with the machine; N1 "
    "prices are also given with 1, 2 or 4 attached NVIDIA T4 GPUs. Excludes "
    "custom machines, other families, GPUs and providers, sustained-use and "
    "committed-use discounts, reservations, premium OS licenses, disk and "
    "network. Not a complete GCP price list."
)


class PublishError(ValueError):
    """The run has a problem that must block publication."""


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _combined_effective_time(points: list[PricePoint]) -> str | None:
    """When a configuration's rate took effect: its latest component's time.

    A configuration's hourly rate is assembled from a vCPU rate, a memory
    rate and any GPU rates, so the combined rate was not in effect until all
    of its components were. Publishing the retrieval time instead would date
    every rate to the moment the catalog was built, and the application only
    applies a rate whose effective time precedes the work being priced — so a
    freshly published catalog could price nothing that had already finished.

    The provider's own spelling is kept. When any component does not say,
    the rate carries no effective time rather than a guessed one, which the
    application reads as always-applicable.
    """
    times = [point.effective_time for point in points]
    if not all(times):
        return None
    return max(times, key=_parse)


def _rate(
    shape: MachineShape,
    components: list,
    *,
    region: str,
    purchase_model: str,
    accelerator: tuple[str, int] | None = None,
) -> dict:
    rate = {
        "provider": "gcp",
        "region": region,
        "purchase_model": purchase_model,
        "machine_type": shape.machine_type,
    }
    if accelerator is not None:
        rate["accelerator_type"], rate["accelerator_count"] = accelerator
    rate["hourly_rate"] = str(configuration_hourly_rate(components))
    rate["effective_from"] = _combined_effective_time([point for _role, point, _quantity in components])
    rate["components"] = [
        {"role": role, "sku_id": point.sku_id, "quantity": str(quantity)}
        for role, point, quantity in components
    ]
    return rate


def build_rates(shapes: tuple[MachineShape, ...], table: PriceTable) -> list[dict]:
    """One rate per priced VM configuration.

    A configuration is a shape, or a shape with a number of attached GPUs.
    It is priced only where every component resolves, so an N1 machine whose
    attached GPU has no price in a region is published there only bare.
    """
    rates: list[dict] = []
    for (family, model, region), machine in sorted(table.machines.items()):
        for shape in shapes:
            if shape.family != family:
                continue
            location = {"region": region, "purchase_model": model}
            rates.append(_rate(shape, configuration_components(shape, machine), **location))
            for gpu in shape.attachable_gpus:
                point = table.gpus.get((gpu.accelerator_type, model, region))
                if point is None:
                    continue
                for count in gpu.counts:
                    components = configuration_components(shape, machine, (point, count))
                    rates.append(
                        _rate(shape, components, accelerator=(gpu.accelerator_type, count), **location)
                    )
    return rates


def catalog_skus(table: PriceTable, rates: list[dict]) -> dict[str, dict]:
    """Each SKU the rates are built from, listed once."""
    used = {component["sku_id"] for rate in rates for component in rate["components"]}
    skus: dict[str, dict] = {}
    for point in table.points():
        if point.sku_id not in used:
            continue
        entry = {
            "description": point.description,
            "usage_unit": point.usage_unit,
            "unit_rate": str(point.rate_per_unit),
            "effective_time": point.effective_time,
        }
        if skus.setdefault(point.sku_id, entry) != entry:
            raise PublishError(f"SKU {point.sku_id} resolved to two different prices")
    return skus


def check_required_regions(
    rates: list[dict], *, required: dict[tuple[str, str], tuple[str, ...]] = REQUIRED_REGIONS
) -> None:
    priced = {_coverage_key(rate) for rate in rates}
    missing = [
        f"{kind}:{model}:{region}"
        for (kind, model), regions in required.items()
        for region in regions
        if (kind, model, region) not in priced
    ]
    if missing:
        raise PublishError("required regions are not priced: " + ", ".join(missing))


def _coverage_key(rate: dict) -> tuple[str, str, str]:
    """(family or attached GPU type, purchase model, region) a rate covers.

    An N1 rate with T4s counts for the T4, not for N1: bare N1 prices without
    the T4 SKU, so losing the T4 would otherwise go unnoticed.
    """
    accelerator_type, _count = rate_accelerators(rate)
    kind = accelerator_type or rate["machine_type"].split("-", 1)[0]
    return kind, rate["purchase_model"], rate["region"]


def check_no_regression(
    previous_rates: list[dict],
    new_rates: list[dict],
    *,
    acknowledged: tuple[tuple[str, str, str], ...] = (),
) -> None:
    """Refuse to silently drop a previously priced family or attached GPU.

    Coverage is compared by (family or attached GPU type, purchase model,
    region), not exact machine type: losing an entire region is the
    regression this guards against. Losing one shape while the rest still
    price is visible directly in the rates list, not flagged here. A previous
    region outside `PRICED_REGIONS` is out of scope, not lost.
    """
    in_scope = [rate for rate in previous_rates if rate["region"] in PRICED_REGIONS]
    lost = (
        {_coverage_key(rate) for rate in in_scope}
        - {_coverage_key(rate) for rate in new_rates}
        - set(acknowledged)
    )
    if lost:
        raise PublishError(
            "coverage regression: previously priced but now missing: "
            + ", ".join(":".join(key) for key in sorted(lost))
        )


def catalog_id_for(observed_at: datetime) -> str:
    return f"gcp-compute-{observed_at.strftime('%Y%m%dT%H%M%SZ')}"


def assemble_catalog(
    rates: list[dict],
    skus: dict[str, dict],
    *,
    observed_at: datetime,
    catalog_id: str | None = None,
) -> dict:
    """The catalog document, not yet signed."""
    if not rates:
        raise PublishError("refusing to publish a catalog with no priced rates")
    return {
        "schema_version": SCHEMA_VERSION,
        "catalog_id": catalog_id or catalog_id_for(observed_at),
        "observed_at": _iso(observed_at),
        "currency": "USD",
        "kind": "official_catalog_api",
        # True when every rate carries the provider's own effective time, so the
        # catalog can price work that finished before it was published.
        "historical_effective_time_available": all(rate.get("effective_from") for rate in rates),
        "source_urls": list(SOURCE_URLS),
        "mapping_version": MAPPING_VERSION,
        "retrieved_at": _iso(observed_at),
        # Declared, not derived from the rates: a priced region that produced
        # nothing this run is still claimed, so the gap shows as a claimed
        # region without rates instead of the region silently leaving.
        "coverage": {
            "regions": list(PRICED_REGIONS),
            "machine_families": list(MACHINE_FAMILIES),
            "purchase_models": list(PURCHASE_MODELS),
            "attached_gpus": list(ATTACHED_GPUS),
            "complete": False,
            "note": COVERAGE_NOTE,
        },
        "skus": skus,
        "rates": rates,
    }


def _rate_key(rate: dict) -> tuple:
    return (
        rate["provider"], rate["region"], rate["purchase_model"], rate["machine_type"],
        *rate_accelerators(rate),
    )


def _price(rate: dict) -> SimpleNamespace:
    return SimpleNamespace(hourly_rate=Decimal(str(rate["hourly_rate"])), effective_from=_parse(rate.get("effective_from")))


def catalog_changed(previous: dict | None, document: dict) -> bool:
    """Whether `document` changes any price `previous` publishes.

    A rate changes a price when a deployment importing it would store it (see
    `rainstone.prices.is_new_price`): a new configuration, another rate, or an
    earlier start. The same rate found again with a later start changes
    nothing. A removed rate, or a different schema, mapping or coverage, is a
    change too.
    """
    if previous is None:
        return True
    if any(previous.get(field) != document[field] for field in ("schema_version", "mapping_version", "coverage")):
        return True
    earlier = {_rate_key(rate): rate for rate in previous.get("rates", [])}
    current = {_rate_key(rate): rate for rate in document["rates"]}
    if earlier.keys() - current.keys():
        return True
    return any(
        is_new_price(
            [_price(earlier[key])] if key in earlier else [],
            rate["hourly_rate"],
            _parse(rate["effective_from"]),
        )
        for key, rate in current.items()
    )


def sign_catalog(document: dict, *, key_id: str, private_key: Ed25519PrivateKey) -> dict:
    content = canonical_content(document)
    signature = private_key.sign(content)
    return {
        **document,
        "signature": {
            "algorithm": "ed25519",
            "key_id": key_id,
            "signature": base64.b64encode(signature).decode(),
            "content_digest": hashlib.sha256(content).hexdigest(),
        },
    }


def serialize(document: dict) -> bytes:
    """The published bytes: compact JSON, refused over `MAX_CATALOG_BYTES`."""
    payload = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(payload) > MAX_CATALOG_BYTES:
        raise PublishError(
            f"catalog is {len(payload)} bytes, over the {MAX_CATALOG_BYTES}-byte limit"
        )
    return payload


def write_local(document: dict, output_dir: Path) -> tuple[Path, Path]:
    """Write the write-once version file and the refreshed `latest.json`.

    A rerun with the same `catalog_id` (the same publish second) refuses to
    overwrite a version file that already exists, since published versions
    are immutable; `latest.json` is the only file this ever replaces.
    """
    payload = serialize(document)
    versions_dir = output_dir / "gcp" / "versions"
    versions_dir.mkdir(parents=True, exist_ok=True)
    version_path = versions_dir / f"{document['catalog_id']}.json"
    latest_path = output_dir / "gcp" / "latest.json"
    if version_path.exists():
        raise PublishError(f"{version_path} already exists; published catalog versions are write-once")
    version_path.write_bytes(payload)
    latest_path.write_bytes(payload)
    return version_path, latest_path


def load_previous_catalog(source: str | None, *, timeout: int = 30) -> dict | None:
    """Best-effort read of the previously published catalog, or None.

    Used for the regression check and to decide whether anything changed. A
    missing prior artifact (first run, or a typo'd path the maintainer will
    notice from the output) is not fatal by itself; an unreadable *existing*
    remote artifact is, since a silent empty read would defeat the
    regression check and republish an unchanged catalog.
    """
    if not source:
        return None
    path = Path(source)
    if path.exists():
        return json.loads(path.read_text())
    if not source.startswith(("http://", "https://")):
        return None
    request = urllib.request.Request(source, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise PublishError(f"could not read previous catalog at {source}: {error}") from error
    except urllib.error.URLError as error:
        raise PublishError(f"could not read previous catalog at {source}: {error}") from error
