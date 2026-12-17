"""Versioned price catalog: validation, import and offline behavior.

Catalog artifacts are immutable and content-addressed. An artifact is validated
before it is trusted, imported atomically, and only then marked active. A failed
refresh leaves the last known good catalog in place, so reporting keeps working
without network access. A pinned historical snapshot is honest about not being
current pricing: its provenance travels into every calculation.

An artifact downloaded from a feed is untrusted until an Ed25519 signature over
its canonical content verifies against a release-pinned public key. Several keys
may be trusted at once, which is how key rotation works: publish with the new
key while the old one is still trusted, then drop the old key. A self-declared
digest inside the artifact is an integrity aid only and never establishes
authenticity, because an attacker controls both the content and that digest.

Producing artifacts requires maintainer-side pricing access and is a release
function, not a per-installation credentialed dependency.
"""

import base64
import binascii
import hashlib
import json
import urllib.request
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from rainstone.ingestion import price_id
from rainstone.models import CatalogVersion, PriceVersion
from rainstone.prices import is_new_price

SCHEMA_VERSION = 3
REQUIRED_FIELDS = {"schema_version", "catalog_id", "observed_at", "currency", "rates", "source_urls"}
REQUIRED_RATE_FIELDS = {"provider", "region", "purchase_model", "machine_type", "hourly_rate"}
ACCELERATOR_FIELDS = ("accelerator_type", "accelerator_count")
COMPONENT_ROLES = {"cpu", "ram", "gpu"}
# A rate is the sum of its components' unit rates times quantities; allow for
# a publisher rounding the stored total.
COMPONENT_TOLERANCE = Decimal("1e-9")
# Coverage is declared by the publisher rather than inferred from the rows that
# happen to be present: a region the catalog does not claim and a region it
# claims but could not price are different facts, and only the first is a
# complete answer.
COVERAGE_FIELDS = {"regions", "machine_families", "purchase_models"}
SUPPORTED_CURRENCIES = {"USD"}


class CatalogError(ValueError):
    """The artifact cannot be trusted and must not replace a good catalog."""


def parse_trusted_keys(configured: str) -> dict[str, bytes]:
    """Read `key_id:base64-public-key` pairs pinned by the release or operator."""
    trusted: dict[str, bytes] = {}
    for entry in configured.split(","):
        item = entry.strip()
        if not item:
            continue
        key_id, _, encoded = item.partition(":")
        if not key_id or not encoded:
            raise CatalogError(f"trusted catalog key must be 'key_id:base64': {item}")
        try:
            material = base64.b64decode(encoded, validate=True)
        except binascii.Error as error:
            raise CatalogError(f"trusted catalog key {key_id} is not valid base64") from error
        if len(material) != 32:
            raise CatalogError(f"trusted catalog key {key_id} is not an Ed25519 public key")
        trusted[key_id.strip()] = material
    return trusted


def verify_signature(content: bytes, signature: dict, trusted: dict[str, bytes]) -> str:
    """Verify an Ed25519 signature over canonical content; return the key ID."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key_id = signature.get("key_id")
    encoded = signature.get("signature")
    if not key_id or not encoded:
        raise CatalogError("catalog signature must name a key_id and carry a signature")
    if signature.get("algorithm", "ed25519") != "ed25519":
        raise CatalogError(f"unsupported catalog signature algorithm: {signature['algorithm']}")
    material = trusted.get(key_id)
    if material is None:
        raise CatalogError(f"catalog is signed by untrusted key {key_id}")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except binascii.Error as error:
        raise CatalogError("catalog signature is not valid base64") from error
    try:
        Ed25519PublicKey.from_public_bytes(material).verify(raw, content)
    except InvalidSignature as error:
        raise CatalogError(f"catalog signature does not verify against key {key_id}") from error
    return key_id


@dataclass(frozen=True)
class ValidatedCatalog:
    catalog_id: str
    schema_version: int
    digest: str
    observed_at: datetime
    currency: str
    rates: tuple[dict, ...]
    source: str
    signature_key_id: str | None = None
    signature_verified: bool = False
    provenance: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)
    skus: dict = field(default_factory=dict)


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def canonical_content(data: dict) -> bytes:
    """The bytes a publisher signs: the artifact without its signature block."""
    content = {key: value for key, value in data.items() if key != "signature"}
    return json.dumps(content, sort_keys=True, separators=(",", ":")).encode()


def rate_accelerators(rate: dict) -> tuple[str, int]:
    """The attached GPUs a validated catalog rate includes: ''/0 for none."""
    return rate.get("accelerator_type") or "", int(rate.get("accelerator_count") or 0)


def _rate_accelerators(rate: dict) -> tuple[str, int]:
    present = [name for name in ACCELERATOR_FIELDS if rate.get(name) not in (None, "", 0)]
    if present and len(present) != len(ACCELERATOR_FIELDS):
        raise CatalogError(
            f"rate for {rate['machine_type']} must give both accelerator_type and accelerator_count"
        )
    count = rate.get("accelerator_count")
    if present and (
        not isinstance(rate["accelerator_type"], str)
        or not isinstance(count, int) or isinstance(count, bool) or count < 1
    ):
        raise CatalogError(f"rate for {rate['machine_type']} has an invalid accelerator type or count")
    return rate_accelerators(rate)


def _positive_decimal(value, what: str, *, allow_zero: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise CatalogError(f"{what} is not a decimal") from error
    if not number.is_finite() or number < 0 or (number == 0 and not allow_zero):
        raise CatalogError(f"{what} is not a positive decimal")
    return number


def _check_components(rate: dict, hourly_rate: Decimal, skus: dict) -> None:
    """A v3 rate names the SKUs it is built from, and they must add up to it."""
    name = rate["machine_type"]
    components = rate.get("components")
    if not components or not isinstance(components, list):
        raise CatalogError(f"rate for {name} lists no components")
    total = Decimal("0")
    gpus = Decimal("0")
    for component in components:
        if not isinstance(component, dict):
            raise CatalogError(f"rate for {name} has a malformed component")
        sku_id = component.get("sku_id")
        sku = skus.get(sku_id) if isinstance(sku_id, str) else None
        if not isinstance(sku, dict):
            raise CatalogError(f"rate for {name} names unknown SKU {sku_id}")
        role = component.get("role")
        if role not in COMPONENT_ROLES:
            raise CatalogError(f"rate for {name} has a component without a known role")
        quantity = _positive_decimal(component.get("quantity"), f"a component quantity of {name}")
        total += quantity * _positive_decimal(
            sku.get("unit_rate"), f"the unit rate of SKU {sku_id}", allow_zero=True
        )
        if role == "gpu":
            gpus += quantity
    _, attached = rate_accelerators(rate)
    if attached and gpus != attached:
        raise CatalogError(f"rate for {name} attaches {attached} GPUs but its components price {gpus}")
    if abs(total - hourly_rate) > COMPONENT_TOLERANCE:
        raise CatalogError(
            f"rate for {rate['machine_type']} in {rate['region']} ({rate['purchase_model']}) "
            f"is {hourly_rate}, but its components add up to {total}"
        )


def validate(
    payload: bytes,
    *,
    source: str,
    require_signature: bool = False,
    trusted_keys: dict[str, bytes] | None = None,
) -> ValidatedCatalog:
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as error:
        raise CatalogError(f"catalog is not valid JSON: {error}") from error
    missing = REQUIRED_FIELDS - data.keys()
    if missing:
        raise CatalogError(f"catalog is missing fields: {', '.join(sorted(missing))}")
    if int(data["schema_version"]) > SCHEMA_VERSION:
        raise CatalogError(
            f"catalog schema {data['schema_version']} is newer than this release supports"
        )
    if data["currency"] not in SUPPORTED_CURRENCIES:
        raise CatalogError(f"unsupported catalog currency: {data['currency']}")
    signature = data.get("signature") or {}
    declared = signature.get("content_digest")
    schema_version = int(data["schema_version"])
    skus = data.get("skus", {})
    if not isinstance(skus, dict) or not isinstance(data["rates"], list):
        raise CatalogError("catalog skus must map SKU IDs to their prices, and rates must be a list")
    keys: set[tuple] = set()
    for rate in data["rates"]:
        if not isinstance(rate, dict):
            raise CatalogError("catalog rate is not an object")
        absent = REQUIRED_RATE_FIELDS - rate.keys()
        if absent:
            raise CatalogError(f"rate is missing fields: {', '.join(sorted(absent))}")
        hourly_rate = _positive_decimal(rate["hourly_rate"], f"rate for {rate['machine_type']}")
        try:
            effective_from = _effective_from(rate)
        except (TypeError, ValueError, AttributeError) as error:
            raise CatalogError(f"rate for {rate['machine_type']} has an invalid effective_from") from error
        if effective_from is not None and effective_from.tzinfo is None:
            raise CatalogError(f"rate for {rate['machine_type']} has an effective_from without a time zone")
        accelerator_type, accelerator_count = _rate_accelerators(rate)
        if schema_version >= 3:
            _check_components(rate, hourly_rate, skus)
        key = (
            rate["provider"], rate["region"], rate["purchase_model"], rate["machine_type"],
            accelerator_type, accelerator_count,
        )
        if key in keys:
            raise CatalogError(f"catalog contains duplicate resolver key: {key}")
        keys.add(key)
    declared_coverage = data.get("coverage") or {}
    if declared_coverage:
        missing_coverage = COVERAGE_FIELDS - declared_coverage.keys()
        if missing_coverage:
            raise CatalogError(
                f"catalog coverage is missing fields: {', '.join(sorted(missing_coverage))}"
            )
        uncovered = sorted(
            {rate["region"] for rate in data["rates"]} - set(declared_coverage["regions"])
        )
        if uncovered:
            raise CatalogError(
                "catalog prices regions it does not declare coverage for: "
                + ", ".join(uncovered)
            )
    content = canonical_content(data)
    content_digest = _digest(content)
    if declared and declared != content_digest:
        raise CatalogError("catalog digest does not match its content")
    trusted = trusted_keys or {}
    verified_key: str | None = None
    if signature:
        if not trusted:
            raise CatalogError(
                "catalog carries a signature but this deployment pins no trusted keys"
            )
        verified_key = verify_signature(content, signature, trusted)
    if require_signature and verified_key is None:
        raise CatalogError("a verified catalog signature is required but absent")
    return ValidatedCatalog(
        catalog_id=data["catalog_id"],
        coverage=declared_coverage,
        skus=skus,
        schema_version=schema_version,
        digest=content_digest,
        observed_at=datetime.fromisoformat(data["observed_at"].replace("Z", "+00:00")),
        currency=data["currency"],
        rates=tuple(data["rates"]),
        source=source,
        signature_key_id=verified_key,
        signature_verified=verified_key is not None,
        provenance={
            "source_urls": data["source_urls"],
            "kind": data.get("kind", "published_snapshot"),
            "historical_effective_time_available": data.get(
                "historical_effective_time_available", False
            ),
            "notes": data.get("notes"),
            "artifact_digest": _digest(payload),
            "signature_verified": verified_key is not None,
            "signature_key_id": verified_key,
        },
    )


def load_file(
    path: Path,
    *,
    require_signature: bool = False,
    trusted_keys: dict[str, bytes] | None = None,
) -> ValidatedCatalog:
    return validate(
        path.read_bytes(),
        source=str(path),
        require_signature=require_signature,
        trusted_keys=trusted_keys,
    )


def fetch(
    url: str,
    *,
    timeout: int = 30,
    trusted_keys: dict[str, bytes] | None = None,
) -> ValidatedCatalog:
    """Anonymous download; no account, key or subscription is used.

    A downloaded artifact always needs a verified signature: an attacker who can
    answer the feed can also remove a signature block, so accepting unsigned
    content would make verification optional in practice. Enforcement is not a
    setting here.
    """
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        payload = response.read()
    return validate(payload, source=url, require_signature=True, trusted_keys=trusted_keys)


def published_url(version: CatalogVersion) -> str | None:
    """Where this exact catalog version is published, when it came from a feed.

    The feed's `latest.json` moves on with every publish, while the version
    file beside it keeps exactly the prices estimates were calculated from. A
    bundled catalog was never fetched from a feed and has no such address.
    """
    feed = version.source
    if not (feed.startswith("https://") and feed.endswith("/latest.json")):
        return None
    return f"{feed.removesuffix('latest.json')}versions/{version.catalog_id}.json"


def price_list(session: Session) -> dict | None:
    """Which price list current estimates come from, and when it was read."""
    version = active_catalog(session)
    if version is None:
        return None
    return {
        "catalog_id": version.catalog_id,
        "observed_at": version.observed_at.isoformat(),
        "url": published_url(version),
    }


def active_catalog(session: Session) -> CatalogVersion | None:
    return session.scalar(
        select(CatalogVersion)
        .where(CatalogVersion.active.is_(True))
        .order_by(CatalogVersion.imported_at.desc())
    )


def _effective_from(rate: dict) -> datetime | None:
    value = rate.get("effective_from")
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _price_provenance(catalog: ValidatedCatalog, rate: dict) -> dict:
    """What a stored price was built from, self-contained once its catalog is gone."""
    if "components" not in rate:
        return {**catalog.provenance, **rate.get("provenance", {})}
    components = []
    for component in rate["components"]:
        sku = catalog.skus[component["sku_id"]]
        components.append({
            "role": component["role"],
            "sku_id": component["sku_id"],
            "description": sku.get("description"),
            "unit_rate": str(sku["unit_rate"]),
            "usage_unit": sku.get("usage_unit"),
            "effective_time": sku.get("effective_time"),
            "quantity": str(component["quantity"]),
        })
    return {**catalog.provenance, "components": components}


def import_catalog(session: Session, catalog: ValidatedCatalog) -> dict:
    """Store the catalog's new prices, then activate it in the same transaction.

    Only prices that change what applies at some time are stored, by the rule
    in `rainstone.prices`: daily catalogs mostly repeat earlier prices, and a
    repeated price adds nothing but rows.
    """
    existing = session.scalar(
        select(CatalogVersion).where(CatalogVersion.catalog_id == catalog.catalog_id)
    )
    if existing and existing.artifact_digest != catalog.digest:
        raise CatalogError(
            f"catalog {catalog.catalog_id} already exists with different content; "
            "published versions are immutable"
        )
    summary = {
        "catalog_id": catalog.catalog_id,
        "rates": len(catalog.rates),
        "digest": catalog.digest,
        "source": catalog.source[:500],
        "replaced": existing is not None,
    }
    if (
        existing is not None and existing.active and existing.source == summary["source"]
        and existing.signature_verified == catalog.signature_verified
    ):
        # Most feed refreshes return the catalog already in use. The same
        # catalog from another source (the bundled copy, then the feed) still
        # updates where it came from, which names its published URL.
        return {**summary, "stored": 0, "unchanged": True}
    known: dict[tuple, list[PriceVersion]] = defaultdict(list)
    for price in session.scalars(select(PriceVersion)):
        known[_configuration(price)].append(price)
    stored = 0
    for rate in catalog.rates:
        accelerator_type, accelerator_count = rate_accelerators(rate)
        configuration = (
            rate["provider"], rate["machine_type"], rate["region"], rate["purchase_model"],
            accelerator_type, accelerator_count,
        )
        identifier = price_id(
            catalog.catalog_id, rate["machine_type"], rate["region"], rate["purchase_model"],
            accelerator_type, accelerator_count,
        )
        prices = known[configuration]
        hourly_rate = Decimal(str(rate["hourly_rate"]))
        effective_from = _effective_from(rate)
        if any(price.id == identifier for price in prices) or not is_new_price(
            prices, hourly_rate, effective_from
        ):
            continue
        price = PriceVersion(
            id=identifier,
            catalog_id=catalog.catalog_id,
            machine_type=rate["machine_type"],
            accelerator_type=accelerator_type,
            accelerator_count=accelerator_count,
            provider=rate["provider"],
            region=rate["region"],
            purchase_model=rate["purchase_model"],
            currency=catalog.currency,
            hourly_rate=hourly_rate,
            observed_at=catalog.observed_at,
            effective_from=effective_from,
            provenance=_price_provenance(catalog, rate),
        )
        session.add(price)
        prices.append(price)
        stored += 1
    now = datetime.now(UTC)
    version = existing or CatalogVersion(id=uuid.uuid4(), catalog_id=catalog.catalog_id)
    version.schema_version = catalog.schema_version
    version.artifact_digest = catalog.digest
    version.signature_key_id = catalog.signature_key_id
    version.signature_verified = catalog.signature_verified
    version.source = catalog.source[:500]
    version.observed_at = catalog.observed_at
    version.imported_at = now
    version.rate_count = len(catalog.rates)
    version.provenance = catalog.provenance
    version.coverage = catalog.coverage
    if existing is None:
        session.add(version)
    session.flush()
    for other in session.scalars(select(CatalogVersion).where(CatalogVersion.active.is_(True))):
        other.active = False
    version.active = True
    session.flush()
    return {**summary, "source": version.source, "stored": stored, "unchanged": False}


def _configuration(price: PriceVersion) -> tuple:
    return (
        price.provider, price.machine_type, price.region, price.purchase_model,
        price.accelerator_type, price.accelerator_count,
    )


def refresh(
    session: Session,
    *,
    url: str | None,
    bundled_path: Path | None = None,
    require_signature: bool = False,
    trusted_keys: dict[str, bytes] | None = None,
) -> dict:
    """Try the feed; fall back to the last known good or bundled catalog.

    A downloaded artifact that fails verification never replaces a catalog that
    already works.
    """
    current = active_catalog(session)
    feed_error: dict[str, str] = {}
    if url:
        try:
            catalog = fetch(url, trusted_keys=trusted_keys)
            result = import_catalog(session, catalog)
            session.commit()
            return {**result, "status": "refreshed"}
        except (OSError, CatalogError) as error:
            session.rollback()
            feed_error = {"error": str(error)}
            if current is not None:
                return {
                    "status": "last_known_good",
                    "catalog_id": current.catalog_id,
                    **feed_error,
                }
            if bundled_path is None:
                return {"status": "unavailable", **feed_error}
    if current is not None and url is None:
        return {"status": "current", "catalog_id": current.catalog_id}
    if bundled_path is None:
        return {"status": "unavailable", "error": "no catalog source is configured"}
    # The bundled artifact ships inside the release image, so it is trusted by
    # provenance rather than by a feed signature.
    catalog = load_file(bundled_path, trusted_keys=trusted_keys)
    result = import_catalog(session, catalog)
    session.commit()
    return {**result, "status": "bundled", **feed_error}


def coverage(session: Session) -> dict:
    """What the active catalog claims to cover, and what it can actually price.

    A shape in a claimed region with no rate is a gap in maintained data; a
    shape outside the claimed regions is simply not covered yet. Reporting them
    as one number would hide which of the two an operator is looking at.
    """
    rows = session.execute(
        select(
            PriceVersion.provider,
            PriceVersion.region,
            PriceVersion.purchase_model,
            PriceVersion.machine_type,
            PriceVersion.accelerator_type,
            PriceVersion.accelerator_count,
            PriceVersion.catalog_id,
        ).order_by(PriceVersion.region, PriceVersion.machine_type, PriceVersion.accelerator_count)
    ).all()
    version = active_catalog(session)
    claimed = (version.coverage if version else {}) or {}
    priced_regions = sorted({row.region for row in rows})
    return {
        "active_catalog_id": version.catalog_id if version else None,
        # Repeated prices are not stored again, so the active catalog's own
        # count comes from the catalog, not from the rows tagged with it.
        "active_rate_count": version.rate_count if version else 0,
        "distinct_combinations": len({
            (row.provider, row.region, row.purchase_model, row.machine_type,
             row.accelerator_type, row.accelerator_count)
            for row in rows
        }),
        "retained_rate_count": len(rows),
        "observed_at": version.observed_at.isoformat() if version else None,
        "imported_at": version.imported_at.isoformat() if version else None,
        "signature_key_id": version.signature_key_id if version else None,
        "signature_verified": bool(version.signature_verified) if version else False,
        "provenance": version.provenance if version else {},
        "claimed_coverage": claimed,
        "priced_regions": priced_regions,
        "claimed_regions_without_rates": sorted(
            set(claimed.get("regions", [])) - set(priced_regions)
        ),
        "supported": [
            {
                "provider": row.provider,
                "region": row.region,
                "purchase_model": row.purchase_model,
                "machine_type": row.machine_type,
                "accelerator_type": row.accelerator_type,
                "accelerator_count": row.accelerator_count,
                "catalog_id": row.catalog_id,
            }
            for row in rows
        ],
    }
