"""Prices for attached GPUs and new purchase models: import, lookup and diagnostics."""

import json
import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from rainstone import catalog as catalog_module
from rainstone.catalog import active_catalog, coverage, import_catalog, refresh, validate
from rainstone.config import Settings
from rainstone.costing import _applicable_prices, calculate_lifetime
from rainstone.db import engine
from rainstone.doctor import _catalog_regions, run_checks
from rainstone.models import (
    CapacityRelationship,
    CatalogVersion,
    GalaxyServerSession,
    PriceVersion,
    ResourceLifetime,
    Tenant,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session

# A region no fixture prices, so these tests see only their own catalogs.
REGION = "us-test9"
SKUS = {
    "CPU": {"description": "Spot Preemptible N1 Predefined Instance Core running in Americas",
            "usage_unit": "h", "unit_rate": "0.01613", "effective_time": None},
    "RAM": {"description": "Spot Preemptible N1 Predefined Instance Ram running in Americas",
            "usage_unit": "GiBy.h", "unit_rate": "0.002161", "effective_time": None},
    "T4": {"description": "Nvidia Tesla T4 GPU attached to Spot Preemptible VMs running in Americas",
           "usage_unit": "h", "unit_rate": "0.21", "effective_time": None},
}
# 4 × 0.01613 + 15 × 0.002161
BARE = Decimal("0.096935")


@pytest.fixture()
def session() -> Session:
    with Session(engine) as value:
        yield value
        value.rollback()


def _rate(gpus: int = 0, t4_rate: str = "0.21", effective_from: str = "2026-01-01T00:00:00Z") -> dict:
    rate = {
        "provider": "gcp", "region": REGION, "purchase_model": "spot", "machine_type": "n1-standard-4",
        "hourly_rate": str(BARE + gpus * Decimal(t4_rate)), "effective_from": effective_from,
        "components": [
            {"role": "cpu", "sku_id": "CPU", "quantity": "4"},
            {"role": "ram", "sku_id": "RAM", "quantity": "15"},
        ],
    }
    if gpus:
        rate.update(accelerator_type="nvidia-tesla-t4", accelerator_count=gpus)
        rate["components"].append({"role": "gpu", "sku_id": "T4", "quantity": str(gpus)})
    return rate


def _catalog(catalog_id: str, rates: list[dict], t4_rate: str = "0.21", observed_at: str = "2026-09-20T00:00:00Z"):
    skus = {**SKUS, "T4": {**SKUS["T4"], "unit_rate": t4_rate}}
    payload = {
        "schema_version": 3, "catalog_id": catalog_id, "observed_at": observed_at, "currency": "USD",
        "source_urls": ["https://example.invalid"], "skus": skus, "rates": rates,
    }
    return validate(json.dumps(payload).encode(), source="test")


def _stored(session, **where) -> list[PriceVersion]:
    statement = select(PriceVersion).where(PriceVersion.region == REGION)
    for name, value in where.items():
        statement = statement.where(getattr(PriceVersion, name) == value)
    return list(session.scalars(statement))


def _lifetime(**overrides) -> ResourceLifetime:
    start = datetime(2026, 9, 22, tzinfo=UTC)
    values = dict(
        provider="gcp", resource_key=f"gce:test/{uuid.uuid4()}", resource_uid="1", region=REGION,
        machine_type="n1-standard-4", purchase_model="spot",
        capacity_relationship=CapacityRelationship.dedicated,
        observed_start=start, observed_end=start + timedelta(hours=1),
        timing_method="provider_billable", facts={},
    )
    values.update(overrides)
    return ResourceLifetime(**values)


def test_a_bare_machine_and_its_t4_configurations_are_separate_prices(session) -> None:
    import_catalog(session, _catalog("gpu-a", [_rate(0), _rate(1), _rate(2)]))
    session.flush()
    assert {price.accelerator_count for price in _stored(session)} == {0, 1, 2}
    facts = coverage(session)
    n1 = [item for item in facts["supported"] if item["region"] == REGION]
    assert {(item["accelerator_type"], item["accelerator_count"]) for item in n1} == {
        ("", 0), ("nvidia-tesla-t4", 1), ("nvidia-tesla-t4", 2),
    }


def test_unchanged_daily_catalogs_store_their_prices_once(session) -> None:
    import_catalog(session, _catalog("gpu-day-0", [_rate(0), _rate(1)]))
    for day in range(1, 11):
        later = f"2026-01-{day + 1:02d}T00:00:00Z"
        import_catalog(session, _catalog(
            f"gpu-day-{day}", [_rate(0, effective_from=later), _rate(1, effective_from=later)],
            observed_at=f"2026-09-{day + 10:02d}T00:00:00Z",
        ))
    session.flush()
    assert len(_stored(session)) == 2
    assert active_catalog(session).catalog_id == "gpu-day-10"
    assert coverage(session)["active_rate_count"] == 2


def test_a_changed_spot_price_adds_one_row(session) -> None:
    import_catalog(session, _catalog("gpu-before", [_rate(0), _rate(1)]))
    changed = _rate(1, t4_rate="0.2", effective_from="2026-09-01T00:00:00Z")
    import_catalog(session, _catalog("gpu-after", [_rate(0), changed], t4_rate="0.2"))
    session.flush()
    with_t4 = _stored(session, accelerator_count=1)
    assert sorted(price.hourly_rate for price in with_t4) == [BARE + Decimal("0.2"), BARE + Decimal("0.21")]
    assert len(_stored(session, accelerator_count=0)) == 1


def test_reimporting_the_active_catalog_returns_at_once(session) -> None:
    catalog = _catalog("gpu-again", [_rate(1)])
    first = import_catalog(session, catalog)
    session.flush()
    imported_at = active_catalog(session).imported_at
    again = import_catalog(session, catalog)
    assert first["unchanged"] is False and first["stored"] == 1
    assert again["unchanged"] is True and again["stored"] == 0
    assert active_catalog(session).imported_at == imported_at


def test_reimporting_an_inactive_catalog_stores_nothing_new(session) -> None:
    first = _catalog("gpu-first", [_rate(1)])
    import_catalog(session, first)
    import_catalog(session, _catalog("gpu-second", [_rate(0)]))
    session.flush()
    count = session.scalar(select(func.count()).select_from(PriceVersion))
    result = import_catalog(session, first)
    session.flush()
    assert result["stored"] == 0
    assert session.scalar(select(func.count()).select_from(PriceVersion)) == count
    assert active_catalog(session).catalog_id == "gpu-first"


def test_an_unchanged_feed_still_counts_as_a_successful_refresh(session, monkeypatch) -> None:
    catalog = _catalog("gpu-feed", [_rate(1)])
    import_catalog(session, catalog)
    session.flush()
    monkeypatch.setattr(catalog_module, "fetch", lambda url, trusted_keys=None: catalog)
    monkeypatch.setattr(session, "commit", session.flush)
    result = refresh(session, url="https://example.invalid/latest.json")
    assert result["status"] == "refreshed"
    assert result["unchanged"] is True


def test_an_n1_vm_with_a_t4_is_priced_with_its_gpu(session) -> None:
    import_catalog(session, _catalog("gpu-cost", [_rate(0), _rate(1)]))
    session.flush()
    lifetime = _lifetime(accelerator_type="nvidia-tesla-t4", accelerator_count=1)
    prices = _applicable_prices(session, lifetime)
    assert [price.hourly_rate for price in prices] == [BARE + Decimal("0.21")]
    line = calculate_lifetime(lifetime, [], prices)[0]
    assert line.amount == BARE + Decimal("0.21")


def test_an_n1_vm_without_gpus_never_takes_the_t4_price(session) -> None:
    import_catalog(session, _catalog("gpu-bare", [_rate(0), _rate(1)]))
    session.flush()
    prices = _applicable_prices(session, _lifetime(accelerator_type="", accelerator_count=0))
    assert [price.hourly_rate for price in prices] == [BARE]


def test_an_n1_vm_whose_gpus_were_not_recorded_is_unpriced_and_says_why(session) -> None:
    import_catalog(session, _catalog("gpu-unknown", [_rate(0), _rate(1)]))
    session.flush()
    lifetime = _lifetime()
    assert _applicable_prices(session, lifetime) == []
    line = calculate_lifetime(lifetime, [], [])[0]
    assert line.amount is None
    assert "GPUs attached to this machine were not recorded" in line.reason


def test_a_gpu_count_without_a_price_names_the_configuration(session) -> None:
    lifetime = _lifetime(accelerator_type="nvidia-tesla-t4", accelerator_count=8)
    line = calculate_lifetime(lifetime, [], [])[0]
    assert line.reason == "No published price for n1-standard-4 with 8 NVIDIA T4 GPUs."


@pytest.fixture()
def tenant_with_server(session):
    tenant = Tenant(id=uuid.uuid4(), slug=f"regions-{uuid.uuid4()}", display_name="Regions")
    session.add(tenant)
    session.flush()
    server = GalaxyServerSession(
        id=uuid.uuid4(), tenant_id=tenant.id, provider="gcp", resource_uid="1",
        region="us-central1", descriptor_source="test",
        first_observed_at=datetime(2026, 9, 1, tzinfo=UTC), observed_at=datetime(2026, 9, 1, tzinfo=UTC),
        facts={},
    )
    session.add(server)
    session.add(CatalogVersion(
        id=uuid.uuid4(), catalog_id=f"regions-{uuid.uuid4()}", schema_version=3, artifact_digest="0" * 64,
        source="test", observed_at=datetime(2026, 9, 1, tzinfo=UTC), imported_at=datetime(2026, 9, 1, tzinfo=UTC),
        active=True, coverage={"regions": ["us-central1", "us-east4"]},
    ))
    for other in session.scalars(select(CatalogVersion).where(CatalogVersion.active.is_(True))):
        other.active = other.catalog_id.startswith("regions-")
    session.flush()
    return tenant, server


def _region_check(session, settings: Settings) -> dict:
    return asdict(_catalog_regions(session, settings)[0])


def _settings(tenant, **values) -> Settings:
    return Settings(tenant_slug=tenant.slug, **values)


def test_covered_batch_and_server_regions_pass(session, tenant_with_server) -> None:
    tenant, _ = tenant_with_server
    check = _region_check(session, _settings(tenant, gcp_batch_enabled=True, gcp_project="p", gcp_location="us-east4"))
    assert check["status"] == "pass"


def test_a_batch_region_outside_the_price_list_warns_and_names_it(session, tenant_with_server) -> None:
    tenant, _ = tenant_with_server
    check = _region_check(session, _settings(tenant, gcp_batch_enabled=True, gcp_project="p", gcp_location="us-west1"))
    assert check["status"] == "warn"
    assert check["detail"] == (
        "Batch runs in us-west1. The current price list does not cover this region; "
        "it covers us-central1 and us-east4."
    )


def test_a_server_outside_the_price_list_warns_without_batch(session, tenant_with_server) -> None:
    tenant, server = tenant_with_server
    server.region = "us-west1"
    session.flush()
    check = _region_check(session, _settings(tenant, gcp_batch_enabled=False, gcp_location="us-central1"))
    assert check["status"] == "warn"
    assert check["detail"].startswith("The Galaxy server runs in us-west1.")


def test_no_known_region_skips_the_check(session, tenant_with_server) -> None:
    tenant, server = tenant_with_server
    server.region = None
    session.flush()
    assert _region_check(session, _settings(tenant, gcp_batch_enabled=False))["status"] == "skip"


def test_the_region_check_runs_only_where_batch_is_configured(session, tenant_with_server) -> None:
    tenant, _ = tenant_with_server
    report = run_checks(session, _settings(tenant), context="web")
    assert "price_catalog_regions" not in {check["name"] for check in report["checks"]}


def test_the_same_catalog_from_the_feed_records_where_it_came_from(session) -> None:
    import_catalog(session, _catalog("gpu-source", [_rate(1)]))
    session.flush()
    from_feed = _catalog("gpu-source", [_rate(1)])
    from_feed = from_feed.__class__(**{**from_feed.__dict__, "source": "https://example.invalid/latest.json"})
    result = import_catalog(session, from_feed)
    assert result["unchanged"] is False
    assert active_catalog(session).source == "https://example.invalid/latest.json"


def test_a_gpu_count_without_a_type_is_unpriced_not_bare(session) -> None:
    lifetime = _lifetime(accelerator_type="", accelerator_count=1)
    assert _applicable_prices(session, lifetime) == []
    assert "not recorded" in calculate_lifetime(lifetime, [], [])[0].reason


def test_an_unreadable_registry_says_so(session, monkeypatch, tmp_path) -> None:
    from rainstone.config import get_settings
    monkeypatch.setattr(get_settings(), "machine_shapes_path", tmp_path / "absent.json")
    line = calculate_lifetime(_lifetime(machine_type="n2-standard-4"), [], [])[0]
    assert line.reason == "The machine shape registry could not be read, so attached GPUs cannot be ruled out."
