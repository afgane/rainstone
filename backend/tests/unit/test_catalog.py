import json
from pathlib import Path

import pytest
from rainstone.catalog import CatalogError, parse_trusted_keys, published_url, validate
from rainstone.config import Settings
from rainstone.models import CatalogVersion

PILOT = Path("fixtures/price-catalog-pilot.json")
BUNDLED = Path("catalog/gcp-2026-12-18.json")


def artifact(**overrides) -> bytes:
    payload = {
        "schema_version": 2,
        "catalog_id": "test-catalog-1",
        "observed_at": "2026-09-19T13:32:03Z",
        "currency": "USD",
        "source_urls": ["https://example.invalid/pricing"],
        "rates": [
            {
                "provider": "gcp",
                "region": "us-central1",
                "purchase_model": "on_demand",
                "machine_type": "n2-standard-2",
                "hourly_rate": "0.097118",
            }
        ],
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


def test_an_unsigned_hand_captured_catalog_validates() -> None:
    catalog = validate(PILOT.read_bytes(), source=str(PILOT))
    assert catalog.rates
    assert catalog.currency == "USD"
    assert catalog.provenance["historical_effective_time_available"] is False


def test_the_bundled_catalog_is_the_signed_published_one() -> None:
    catalog = validate(
        BUNDLED.read_bytes(),
        source=str(BUNDLED),
        require_signature=True,
        trusted_keys=parse_trusted_keys(Settings().catalog_trusted_keys),
    )
    assert catalog.signature_verified is True
    assert catalog.provenance["historical_effective_time_available"] is True
    assert catalog.coverage["machine_families"] == ["t2d", "n2", "g2", "a2", "n1"]
    assert all(rate["region"].startswith("us-") for rate in catalog.rates)
    assert all(rate["effective_from"] for rate in catalog.rates)
    assert {"g2-standard-4", "n2-standard-2", "t2d-standard-4"} <= {rate["machine_type"] for rate in catalog.rates}
    assert {"on_demand", "spot", "flex_start"} == {rate["purchase_model"] for rate in catalog.rates}


def test_duplicate_resolver_keys_are_rejected() -> None:
    rates = [
        {
            "provider": "gcp",
            "region": "us-central1",
            "purchase_model": "on_demand",
            "machine_type": "n2-standard-2",
            "hourly_rate": "0.09",
        }
    ] * 2
    with pytest.raises(CatalogError, match="duplicate"):
        validate(artifact(rates=rates), source="test")


def test_unsupported_currency_is_rejected_rather_than_relabeled() -> None:
    with pytest.raises(CatalogError, match="currency"):
        validate(artifact(currency="EUR"), source="test")


def test_newer_schema_versions_are_refused() -> None:
    with pytest.raises(CatalogError, match="newer"):
        validate(artifact(schema_version=99), source="test")


def test_a_declared_digest_that_disagrees_with_the_content_is_refused() -> None:
    with pytest.raises(CatalogError, match="digest does not match"):
        validate(
            artifact(signature={"key_id": "release-1", "content_digest": "0" * 64}),
            source="test",
            trusted_keys={"release-1": b"x" * 32},
        )


def test_required_signature_is_enforced_when_configured() -> None:
    with pytest.raises(CatalogError, match="signature is required"):
        validate(
            artifact(), source="test", require_signature=True, trusted_keys={"k": b"x" * 32}
        )


def test_non_positive_rates_are_refused() -> None:
    rates = [
        {
            "provider": "gcp",
            "region": "us-central1",
            "purchase_model": "on_demand",
            "machine_type": "n2-standard-2",
            "hourly_rate": "0",
        }
    ]
    with pytest.raises(CatalogError, match="not a positive decimal"):
        validate(artifact(rates=rates), source="test")


def test_a_fetched_catalog_links_its_own_published_version() -> None:
    fetched = CatalogVersion(
        catalog_id="gcp-t2d-n2-20260923T004653Z",
        source="https://example.github.io/rainstone/gcp/latest.json",
    )
    assert published_url(fetched) == (
        "https://example.github.io/rainstone/gcp/versions/gcp-t2d-n2-20260923T004653Z.json"
    )
    bundled = CatalogVersion(catalog_id="bundled", source="catalog/gcp-2026-12-18.json")
    assert published_url(bundled) is None


SKUS = {
    "CPU-1": {"description": "N1 Predefined Instance Core running in Americas", "usage_unit": "h",
              "unit_rate": "0.031611", "effective_time": None},
    "RAM-1": {"description": "N1 Predefined Instance Ram running in Americas", "usage_unit": "GiBy.h",
              "unit_rate": "0.004237", "effective_time": None},
    "T4-1": {"description": "Nvidia Tesla T4 GPU running in Americas", "usage_unit": "h",
             "unit_rate": "0.35", "effective_time": None},
}


def n1_rate(**overrides) -> dict:
    rate = {
        "provider": "gcp",
        "region": "us-central1",
        "purchase_model": "on_demand",
        "machine_type": "n1-standard-4",
        "accelerator_type": "nvidia-tesla-t4",
        "accelerator_count": 1,
        # 4 × 0.031611 + 15 × 0.004237 + 1 × 0.35
        "hourly_rate": "0.539999",
        "components": [
            {"role": "cpu", "sku_id": "CPU-1", "quantity": "4"},
            {"role": "ram", "sku_id": "RAM-1", "quantity": "15"},
            {"role": "gpu", "sku_id": "T4-1", "quantity": "1"},
        ],
    }
    rate.update(overrides)
    return rate


def v3(*rates: dict) -> bytes:
    return artifact(schema_version=3, skus=SKUS, rates=list(rates))


def test_a_v3_rate_with_attached_gpus_validates() -> None:
    catalog = validate(v3(n1_rate()), source="test")
    assert catalog.schema_version == 3
    assert catalog.skus == SKUS


def test_the_same_machine_with_and_without_gpus_are_different_prices() -> None:
    bare = n1_rate(accelerator_type=None, accelerator_count=None, hourly_rate="0.189999",
                   components=n1_rate()["components"][:2])
    two = n1_rate(accelerator_count=2, hourly_rate="0.889999",
                  components=[*n1_rate()["components"][:2], {"role": "gpu", "sku_id": "T4-1", "quantity": "2"}])
    assert len(validate(v3(n1_rate(), bare, two), source="test").rates) == 3


def test_gpu_type_without_a_count_is_rejected() -> None:
    with pytest.raises(CatalogError, match="both accelerator_type and accelerator_count"):
        validate(v3(n1_rate(accelerator_count=None)), source="test")


def test_a_duplicate_configuration_is_rejected() -> None:
    with pytest.raises(CatalogError, match="duplicate resolver key"):
        validate(v3(n1_rate(), n1_rate()), source="test")


def test_a_v3_rate_naming_an_unknown_sku_is_rejected() -> None:
    components = [{"role": "cpu", "sku_id": "MISSING", "quantity": "4"}]
    with pytest.raises(CatalogError, match="unknown SKU MISSING"):
        validate(v3(n1_rate(components=components)), source="test")


def test_a_v3_rate_its_components_do_not_add_up_to_is_rejected() -> None:
    with pytest.raises(CatalogError, match="components add up to"):
        validate(v3(n1_rate(hourly_rate="0.6")), source="test")


def test_a_v3_rate_without_components_is_rejected() -> None:
    with pytest.raises(CatalogError, match="lists no components"):
        validate(v3(n1_rate(components=[])), source="test")


def test_a_v2_catalog_without_components_is_still_accepted() -> None:
    assert validate(artifact(), source="test").schema_version == 2


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-0.5", "0"])
def test_a_rate_that_is_not_a_positive_finite_number_is_rejected(value) -> None:
    with pytest.raises(CatalogError, match="positive decimal"):
        validate(artifact(rates=[{**json.loads(artifact())["rates"][0], "hourly_rate": value}]), source="test")


def test_a_negative_component_quantity_is_rejected() -> None:
    components = [
        {"role": "cpu", "sku_id": "CPU-1", "quantity": "4"},
        {"role": "ram", "sku_id": "RAM-1", "quantity": "-15"},
        {"role": "gpu", "sku_id": "T4-1", "quantity": "1"},
    ]
    with pytest.raises(CatalogError, match="positive decimal"):
        validate(v3(n1_rate(components=components)), source="test")


def test_attached_gpus_must_be_priced_by_a_gpu_component() -> None:
    without_gpu = n1_rate(hourly_rate="0.189999", components=n1_rate()["components"][:2])
    with pytest.raises(CatalogError, match="attaches 1 GPUs but its components price 0"):
        validate(v3(without_gpu), source="test")


@pytest.mark.parametrize(
    "rate",
    [
        n1_rate(components=["CPU-1"]),
        n1_rate(components=[{"role": "cpu", "sku_id": ["CPU-1"], "quantity": "4"}]),
        n1_rate(accelerator_type=["nvidia-tesla-t4"]),
    ],
)
def test_malformed_fields_are_catalog_errors_not_crashes(rate) -> None:
    with pytest.raises(CatalogError):
        validate(v3(rate), source="test")


@pytest.mark.parametrize("value", ["yesterday", "2026-01-01T00:00:00", 5])
def test_an_unusable_effective_from_is_a_catalog_error(value) -> None:
    rate = {**json.loads(artifact())["rates"][0], "effective_from": value}
    with pytest.raises(CatalogError, match="effective_from"):
        validate(artifact(rates=[rate]), source="test")
