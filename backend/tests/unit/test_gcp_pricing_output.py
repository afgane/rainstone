"""Catalog document assembly, change detection, signing, regression checks
and local writing.
"""

import copy
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from gcp_pricing.mapping import ComponentRates, PricePoint, PriceTable
from gcp_pricing.output import (
    MAX_CATALOG_BYTES,
    REQUIRED_REGIONS,
    PublishError,
    assemble_catalog,
    build_rates,
    catalog_changed,
    catalog_id_for,
    catalog_skus,
    check_no_regression,
    check_required_regions,
    load_previous_catalog,
    serialize,
    sign_catalog,
    write_local,
)
from gcp_pricing.shapes import AttachedGpu, MachineShape, ShapeGpu
from rainstone.catalog import CatalogError, canonical_content, validate

NOW = datetime(2026, 10, 1, 6, 17, 0, tzinfo=UTC)
JANUARY = "2026-01-01T00:00:00Z"
T4 = AttachedGpu("nvidia-tesla-t4", "NVIDIA T4", (1, 2, 4))


def cpu(rate: str, sku_id: str = "cpu-sku", effective: str | None = JANUARY) -> PricePoint:
    return PricePoint(sku_id, "N2 Instance Core running in Americas", Decimal(rate), "h", effective)


def ram(rate: str, sku_id: str = "ram-sku", effective: str | None = JANUARY) -> PricePoint:
    return PricePoint(sku_id, "N2 Instance Ram running in Americas", Decimal(rate), "GiBy.h", effective)


def gpu(rate: str, sku_id: str = "gpu-sku", effective: str | None = JANUARY) -> PricePoint:
    return PricePoint(sku_id, "Nvidia L4 GPU running in Americas", Decimal(rate), "h", effective)


def t4(rate: str = "0.35", effective: str | None = JANUARY) -> PricePoint:
    return PricePoint("t4-sku", "Nvidia Tesla T4 GPU running in Americas", Decimal(rate), "h", effective)


def shape(machine_type: str = "n2-standard-2", family: str = "n2", vcpu: int = 2, memory_gib: str = "8") -> MachineShape:
    return MachineShape(machine_type, family, "standard", vcpu, Decimal(memory_gib), "https://example.invalid")


def n1_shape() -> MachineShape:
    return MachineShape(
        "n1-standard-4", "n1", "standard", 4, Decimal("15"), "https://example.invalid", attachable_gpus=(T4,)
    )


def g2_shape() -> MachineShape:
    return MachineShape(
        "g2-standard-4", "g2", "standard", 4, Decimal("16"), "https://example.invalid", ShapeGpu(1, "NVIDIA L4")
    )


def n2_table(region: str = "us-central1", model: str = "on_demand") -> PriceTable:
    return PriceTable(machines={("n2", model, region): ComponentRates(cpu("0.031611"), ram("0.004237"))}, gpus={})


def n1_table(*, with_t4: bool = True, t4_point: PricePoint | None = None, model: str = "on_demand") -> PriceTable:
    machines = {("n1", model, "us-central1"): ComponentRates(cpu("0.031611"), ram("0.004237"))}
    gpus = {("nvidia-tesla-t4", model, "us-central1"): t4_point or t4()} if with_t4 else {}
    return PriceTable(machines=machines, gpus=gpus)


def signing_key() -> tuple[Ed25519PrivateKey, bytes]:
    key = Ed25519PrivateKey.generate()
    return key, key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def unsigned(shapes: tuple[MachineShape, ...], table: PriceTable, **kwargs) -> dict:
    rates = build_rates(shapes, table)
    return assemble_catalog(rates, catalog_skus(table, rates), observed_at=NOW, **kwargs)


def signed(shapes: tuple[MachineShape, ...], table: PriceTable, key: Ed25519PrivateKey, key_id: str = "k") -> dict:
    return sign_catalog(unsigned(shapes, table), key_id=key_id, private_key=key)


def test_build_rates_computes_the_documented_formula() -> None:
    rates = build_rates((shape(),), n2_table())
    assert rates == [
        {
            "provider": "gcp",
            "region": "us-central1",
            "purchase_model": "on_demand",
            "machine_type": "n2-standard-2",
            # 2 vCPU * 0.031611 + 8 GiB * 0.004237 == 0.097118, exactly.
            "hourly_rate": "0.097118",
            # The rate is dated by the price it came from, not by when it was
            # fetched: a catalog dated at publication can price nothing that
            # already finished.
            "effective_from": JANUARY,
            "components": [
                {"role": "cpu", "sku_id": "cpu-sku", "quantity": "2"},
                {"role": "ram", "sku_id": "ram-sku", "quantity": "8"},
            ],
        }
    ]


def test_each_purchase_model_gets_its_own_rate() -> None:
    table = PriceTable(
        machines={
            ("n2", "on_demand", "us-central1"): ComponentRates(cpu("0.031611"), ram("0.004237")),
            ("n2", "spot", "us-central1"): ComponentRates(cpu("0.01", "cpu-spot"), ram("0.001", "ram-spot")),
        },
        gpus={},
    )
    rates = {rate["purchase_model"]: rate["hourly_rate"] for rate in build_rates((shape(),), table)}
    assert rates == {"on_demand": "0.097118", "spot": "0.028"}


def test_an_n1_shape_is_priced_bare_and_with_each_t4_count() -> None:
    rates = build_rates((n1_shape(),), n1_table())
    assert [(rate.get("accelerator_type"), rate.get("accelerator_count")) for rate in rates] == [
        (None, None),
        ("nvidia-tesla-t4", 1),
        ("nvidia-tesla-t4", 2),
        ("nvidia-tesla-t4", 4),
    ]
    with_two = rates[2]
    # 4 * 0.031611 + 15 * 0.004237 + 2 * 0.35
    assert with_two["hourly_rate"] == "0.889999"
    assert with_two["components"][-1] == {"role": "gpu", "sku_id": "t4-sku", "quantity": "2"}
    total = sum(
        Decimal(component["quantity"]) * {"cpu-sku": Decimal("0.031611"), "ram-sku": Decimal("0.004237"), "t4-sku": Decimal("0.35")}[component["sku_id"]]
        for component in with_two["components"]
    )
    assert total == Decimal(with_two["hourly_rate"])


def test_without_a_t4_rate_n1_is_priced_only_bare() -> None:
    rates = build_rates((n1_shape(),), n1_table(with_t4=False))
    assert len(rates) == 1
    assert "accelerator_type" not in rates[0]


def test_a_t4_rate_of_another_purchase_model_is_never_attached() -> None:
    table = n1_table(with_t4=False)
    table.gpus[("nvidia-tesla-t4", "spot", "us-central1")] = t4("0.21")
    rates = build_rates((n1_shape(),), table)
    assert len(rates) == 1


def test_an_n1_with_t4_rate_takes_the_latest_of_its_cpu_ram_and_t4_dates() -> None:
    table = PriceTable(
        machines={
            ("n1", "on_demand", "us-central1"): ComponentRates(
                cpu("0.031611", effective="2026-03-01T00:00:00Z"), ram("0.004237", effective="2026-02-01T00:00:00Z")
            )
        },
        gpus={("nvidia-tesla-t4", "on_demand", "us-central1"): t4(effective="2026-04-01T00:00:00Z")},
    )
    rates = build_rates((n1_shape(),), table)
    assert rates[0]["effective_from"] == "2026-03-01T00:00:00Z"
    assert {rate["effective_from"] for rate in rates[1:]} == {"2026-04-01T00:00:00Z"}


def test_a_rate_whose_component_gives_no_time_carries_none() -> None:
    """An unknown effective time is left absent rather than invented."""
    table = PriceTable(
        machines={("n2", "on_demand", "us-central1"): ComponentRates(cpu("0.031611", effective=None), ram("0.004237"))},
        gpus={},
    )
    assert build_rates((shape(),), table)[0]["effective_from"] is None


def test_a_g2_rate_includes_its_gpu_as_a_component() -> None:
    table = PriceTable(
        machines={("g2", "on_demand", "us-central1"): ComponentRates(cpu("0.024988"), ram("0.002928"), gpu("0.56004"))},
        gpus={},
    )
    rate = build_rates((g2_shape(),), table)[0]
    # 4 vCPU * 0.024988 + 16 GiB * 0.002928 + 1 GPU * 0.56004
    assert rate["hourly_rate"] == "0.706840"
    assert rate["components"][-1] == {"role": "gpu", "sku_id": "gpu-sku", "quantity": "1"}
    # Bundled GPUs are part of the machine type, not attached.
    assert "accelerator_type" not in rate


def test_a_g2_rate_is_not_in_effect_before_its_gpu_price_is() -> None:
    table = PriceTable(
        machines={
            ("g2", "on_demand", "us-central1"): ComponentRates(
                cpu("0.024988"), ram("0.002928"), gpu("0.56004", effective="2026-06-01T00:00:00Z")
            )
        },
        gpus={},
    )
    assert build_rates((g2_shape(),), table)[0]["effective_from"] == "2026-06-01T00:00:00Z"


def test_a_rerun_gets_a_different_catalog_id() -> None:
    later = datetime(2026, 11, 1, 6, 17, 0, tzinfo=UTC)
    assert catalog_id_for(NOW) != catalog_id_for(later)
    assert catalog_id_for(NOW) == "gcp-compute-20261001T061700Z"


def test_the_document_lists_each_sku_once_and_declares_its_coverage() -> None:
    document = unsigned((n1_shape(),), n1_table())
    assert document["schema_version"] == 3
    assert document["kind"] == "official_catalog_api"
    assert document["mapping_version"] == "gcp-compute-v3"
    assert document["retrieved_at"] == "2026-10-01T06:17:00Z"
    assert document["historical_effective_time_available"] is True
    assert document["skus"] == {
        "cpu-sku": {
            "description": "N2 Instance Core running in Americas",
            "usage_unit": "h",
            "unit_rate": "0.031611",
            "effective_time": JANUARY,
        },
        "ram-sku": {
            "description": "N2 Instance Ram running in Americas",
            "usage_unit": "GiBy.h",
            "unit_rate": "0.004237",
            "effective_time": JANUARY,
        },
        "t4-sku": {
            "description": "Nvidia Tesla T4 GPU running in Americas",
            "usage_unit": "h",
            "unit_rate": "0.35",
            "effective_time": JANUARY,
        },
    }
    coverage = document["coverage"]
    # Declared, not derived: us-east4 is claimed though this run priced nothing there.
    assert coverage["regions"] == ["us-central1", "us-east4"]
    assert coverage["machine_families"] == ["t2d", "n2", "g2", "a2", "n1"]
    assert coverage["purchase_models"] == ["on_demand", "spot", "flex_start"]
    assert coverage["attached_gpus"] == ["nvidia-tesla-t4"]
    assert coverage["complete"] is False


def test_skus_no_rate_uses_are_left_out() -> None:
    table = n1_table()
    table.gpus[("nvidia-tesla-t4", "spot", "us-central1")] = PricePoint("unused", "x", Decimal("0.2"), "h", None)
    assert "unused" not in unsigned((n1_shape(),), table)["skus"]


def test_one_sku_with_two_prices_is_refused() -> None:
    table = PriceTable(
        machines={
            ("n2", "on_demand", "us-central1"): ComponentRates(cpu("0.031611"), ram("0.004237")),
            ("n2", "on_demand", "us-east4"): ComponentRates(cpu("0.04"), ram("0.004237")),
        },
        gpus={},
    )
    with pytest.raises(PublishError, match="cpu-sku resolved to two different prices"):
        catalog_skus(table, build_rates((shape(),), table))


def test_refusing_to_publish_an_empty_catalog() -> None:
    with pytest.raises(PublishError, match="no priced rates"):
        assemble_catalog([], {}, observed_at=NOW)


def test_the_signed_document_verifies_and_imports_through_rainstones_own_validator() -> None:
    key, public = signing_key()
    table = n1_table()
    table.machines[("g2", "on_demand", "us-central1")] = ComponentRates(
        cpu("0.024988", "g2-cpu"), ram("0.002928", "g2-ram"), gpu("0.56004")
    )
    document = signed((n1_shape(), g2_shape()), table, key, "release-2026")
    validated = validate(
        serialize(document),
        source="local",
        require_signature=True,
        trusted_keys={"release-2026": public},
    )
    assert validated.signature_verified is True
    assert validated.catalog_id == document["catalog_id"]
    assert len(validated.rates) == 5


def test_tampering_with_a_rate_breaks_the_signature() -> None:
    """Even an attacker who recomputes the self-declared digest to match their
    tampered content cannot forge the Ed25519 signature over that content.
    """
    key, public = signing_key()
    document = signed((shape(),), n2_table(), key, "release-2026")
    document["skus"]["cpu-sku"]["unit_rate"] = "0.000001"
    document["rates"][0]["hourly_rate"] = "0.033898"
    document["signature"]["content_digest"] = hashlib.sha256(canonical_content(document)).hexdigest()
    with pytest.raises(CatalogError, match="does not verify"):
        validate(
            json.dumps(document).encode(),
            source="local",
            require_signature=True,
            trusted_keys={"release-2026": public},
        )


def _rate(kind: str, model: str, region: str) -> dict:
    if kind.startswith("nvidia-"):
        return {
            "machine_type": "n1-standard-4",
            "accelerator_type": kind,
            "accelerator_count": 1,
            "purchase_model": model,
            "region": region,
        }
    return {"machine_type": f"{kind}-standard-4", "purchase_model": model, "region": region}


ALL_REQUIRED = [_rate(kind, model, region) for (kind, model), regions in REQUIRED_REGIONS.items() for region in regions]


def test_the_required_matrix_is_us_central1_for_every_offered_pair() -> None:
    assert REQUIRED_REGIONS == {
        **{(family, model): ("us-central1",) for family in ("t2d", "n2") for model in ("on_demand", "spot")},
        **{
            (kind, model): ("us-central1",)
            for kind in ("g2", "a2", "n1", "nvidia-tesla-t4")
            for model in ("on_demand", "spot", "flex_start")
        },
    }


@pytest.mark.parametrize("gap", range(len(ALL_REQUIRED)))
def test_every_family_and_attached_gpu_must_price_us_central1(gap) -> None:
    missing = ALL_REQUIRED[gap]
    kind = missing.get("accelerator_type") or missing["machine_type"].split("-")[0]
    covered = [rate for index, rate in enumerate(ALL_REQUIRED) if index != gap]
    with pytest.raises(PublishError, match=f"{kind}:{missing['purchase_model']}:us-central1"):
        check_required_regions(covered)


def test_required_regions_pass_when_everything_prices_us_central1() -> None:
    check_required_regions(ALL_REQUIRED)


def test_a_missing_us_east4_price_does_not_block_publication() -> None:
    """Google lists no flex-start A100 in us-east4."""
    check_required_regions([*ALL_REQUIRED, _rate("n2", "on_demand", "us-east4")])


def test_a_missing_t4_fails_the_run_even_though_bare_n1_prices() -> None:
    rates = [rate for rate in ALL_REQUIRED if rate.get("accelerator_type") is None or rate["purchase_model"] != "on_demand"]
    assert _rate("n1", "on_demand", "us-central1") in rates
    with pytest.raises(PublishError, match="nvidia-tesla-t4:on_demand:us-central1"):
        check_required_regions(rates)


def test_losing_a_previously_priced_region_blocks_publication() -> None:
    previous = [_rate("n2", "on_demand", "us-east4")]
    new = [_rate("n2", "on_demand", "us-central1")]
    with pytest.raises(PublishError, match="n2:on_demand:us-east4"):
        check_no_regression(previous, new)


def test_losing_one_purchase_model_blocks_publication() -> None:
    previous = [_rate("n2", "on_demand", "us-east4"), _rate("n2", "spot", "us-east4")]
    new = [_rate("n2", "on_demand", "us-east4")]
    with pytest.raises(PublishError, match="n2:spot:us-east4"):
        check_no_regression(previous, new)


def test_losing_the_t4_blocks_publication_while_bare_n1_still_prices() -> None:
    previous = [_rate("n1", "spot", "us-east4"), _rate("nvidia-tesla-t4", "spot", "us-east4")]
    new = [_rate("n1", "spot", "us-east4")]
    with pytest.raises(PublishError, match="nvidia-tesla-t4:spot:us-east4"):
        check_no_regression(previous, new)


def test_an_acknowledged_regression_is_allowed_through() -> None:
    previous = [_rate("n2", "on_demand", "us-east4")]
    new = [_rate("n2", "on_demand", "us-central1")]
    check_no_regression(previous, new, acknowledged=(("n2", "on_demand", "us-east4"),))


def test_dropping_regions_outside_the_priced_list_is_not_a_regression() -> None:
    """The previous catalog priced every US region; the new one prices two."""
    us_regions = [
        "us-central1", "us-east1", "us-east4", "us-east5", "us-south1",
        "us-west1", "us-west2", "us-west3", "us-west4", "europe-west1",
    ]
    previous = [_rate(family, "on_demand", region) for family in ("t2d", "n2", "g2") for region in us_regions]
    new = [_rate(family, "on_demand", region) for family in ("t2d", "n2", "g2") for region in ("us-central1", "us-east4")]
    check_no_regression(previous, new)


def test_new_regions_and_purchase_models_are_not_a_regression() -> None:
    previous = [_rate("n2", "on_demand", "us-central1")]
    new = [_rate("n2", "on_demand", "us-central1"), _rate("n2", "spot", "us-east4")]
    check_no_regression(previous, new)


def test_an_unchanged_catalog_is_not_a_change() -> None:
    document = unsigned((n1_shape(),), n1_table())
    assert catalog_changed(copy.deepcopy(document), document) is False


def test_without_a_previous_catalog_everything_is_a_change() -> None:
    assert catalog_changed(None, unsigned((shape(),), n2_table())) is True


def test_the_same_rate_found_again_with_a_later_date_is_not_a_change() -> None:
    previous = unsigned((n1_shape(),), n1_table())
    later = unsigned((n1_shape(),), n1_table(t4_point=t4(effective="2026-09-01T00:00:00Z")))
    assert catalog_changed(previous, later) is False


def test_an_earlier_date_for_the_same_rate_is_a_change() -> None:
    previous = unsigned((n1_shape(),), n1_table(t4_point=t4(effective="2026-09-01T00:00:00Z")))
    assert catalog_changed(previous, unsigned((n1_shape(),), n1_table())) is True


def test_a_changed_spot_rate_is_a_change() -> None:
    previous = unsigned((n1_shape(),), n1_table(model="spot"))
    cheaper = unsigned((n1_shape(),), n1_table(model="spot", t4_point=t4("0.20", effective="2026-09-01T00:00:00Z")))
    assert catalog_changed(previous, cheaper) is True


def test_an_undated_rate_after_a_dated_one_with_the_same_rate_is_a_change() -> None:
    """Undated means in effect since the beginning: earlier than any date."""
    previous = unsigned((n1_shape(),), n1_table())
    undated = unsigned((n1_shape(),), n1_table(t4_point=t4(effective=None)))
    assert catalog_changed(previous, undated) is True
    assert catalog_changed(undated, previous) is False


def test_a_removed_rate_is_a_change() -> None:
    previous = unsigned((n1_shape(),), n1_table())
    assert catalog_changed(previous, unsigned((n1_shape(),), n1_table(with_t4=False))) is True


def test_a_new_configuration_is_a_change() -> None:
    previous = unsigned((n1_shape(),), n1_table(with_t4=False))
    assert catalog_changed(previous, unsigned((n1_shape(),), n1_table())) is True


@pytest.mark.parametrize("field", ["schema_version", "mapping_version", "coverage"])
def test_a_different_schema_mapping_or_coverage_is_a_change(field) -> None:
    document = unsigned((shape(),), n2_table())
    previous = copy.deepcopy(document)
    previous[field] = 2 if field == "schema_version" else {"regions": ["us-central1"]}
    assert catalog_changed(previous, document) is True


def test_a_schema_2_previous_catalog_is_always_a_change() -> None:
    document = unsigned((shape(),), n2_table())
    previous = {key: value for key, value in document.items() if key not in {"skus", "mapping_version", "retrieved_at"}}
    previous["schema_version"] = 2
    assert catalog_changed(previous, document) is True


def test_published_files_are_compact(tmp_path: Path) -> None:
    key, _public = signing_key()
    document = signed((shape(),), n2_table(), key)
    version_path, latest_path = write_local(document, tmp_path)
    text = version_path.read_text()
    assert json.loads(text)["catalog_id"] == document["catalog_id"]
    assert latest_path.read_text() == text
    assert text == json.dumps(json.loads(text), sort_keys=True, separators=(",", ":")) + "\n"


def test_write_local_refuses_to_overwrite_a_published_version(tmp_path: Path) -> None:
    key, _public = signing_key()
    document = signed((shape(),), n2_table(), key)
    write_local(document, tmp_path)
    with pytest.raises(PublishError, match="write-once"):
        write_local(document, tmp_path)


def test_a_catalog_over_2_mb_is_refused(tmp_path: Path) -> None:
    document = unsigned((shape(),), n2_table())
    document["coverage"]["note"] = "x" * MAX_CATALOG_BYTES
    with pytest.raises(PublishError, match="over the 2000000-byte limit"):
        write_local(document, tmp_path)
    assert not (tmp_path / "gcp" / "latest.json").exists()


def test_load_previous_catalog_reads_the_whole_document(tmp_path: Path) -> None:
    artifact = tmp_path / "latest.json"
    previous = {"schema_version": 3, "coverage": {"regions": ["us-central1"]}, "rates": [_rate("n2", "spot", "us-central1")]}
    artifact.write_text(json.dumps(previous))
    assert load_previous_catalog(str(artifact)) == previous


def test_load_previous_catalog_is_none_on_first_run() -> None:
    assert load_previous_catalog(None) is None
    assert load_previous_catalog("") is None
