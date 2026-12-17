"""End-to-end publisher run: fetch (fixtures) -> normalize -> validate -> sign -> write."""

import base64
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import publish_gcp_catalog as cli
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from gcp_pricing import catalog_api
from gcp_pricing.mapping import SKU_PATTERNS, classify_sku
from gcp_pricing.output import PublishError
from gcp_pricing.shapes import load_shapes
from rainstone.catalog import validate

FIXTURES = Path("scripts/fixtures/gcp_billing")
SHAPES_PATH = Path("catalog/gcp-machine-shapes.json")
NOW = datetime(2026, 9, 22, tzinfo=UTC)


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode()

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def fixture_skus() -> list[dict]:
    return [sku for page in ("skus_page1", "skus_page2") for sku in json.loads((FIXTURES / f"{page}.json").read_text())["skus"]]


def serve(monkeypatch, edit=None) -> None:
    """Answer Catalog API requests from the fixtures, optionally edited first."""
    pages = {page: json.loads((FIXTURES / f"{page}.json").read_text()) for page in ("skus_page1", "skus_page2")}
    if edit is not None:
        pages["skus_page1"]["skus"] = edit(pages["skus_page1"]["skus"])

    def opener(request, timeout=None):
        url = request.full_url
        if "/services?" in url:
            return FakeResponse(json.loads((FIXTURES / "services.json").read_text()))
        if "pageToken=page-2-token" in url:
            return FakeResponse(pages["skus_page2"])
        return FakeResponse(pages["skus_page1"])

    # `_open` is a default-argument value bound at function-definition time, so
    # patching the module attribute directly would not reach already-bound
    # defaults; patching the urlopen call it wraps does.
    monkeypatch.setattr(catalog_api.urllib.request, "urlopen", opener)


@pytest.fixture(autouse=True)
def fake_http(monkeypatch) -> None:
    serve(monkeypatch)


@pytest.fixture()
def key_pair() -> tuple[Ed25519PrivateKey, bytes]:
    key = Ed25519PrivateKey.generate()
    return key, key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def publish(key: Ed25519PrivateKey, **overrides) -> dict | None:
    arguments = {
        "api_key": "fake-key",
        "key_id": "release-2026",
        "private_key": key,
        "shapes_path": SHAPES_PATH,
        "output_dir": None,
        "previous_catalog": None,
        "now": NOW,
    }
    return cli.run(**(arguments | overrides))


def test_a_full_run_produces_a_catalog_rainstone_can_verify_and_import(tmp_path, key_pair) -> None:
    key, public = key_pair
    document = publish(key, output_dir=tmp_path)
    validated = validate(
        (tmp_path / "gcp" / "latest.json").read_bytes(),
        source="local",
        require_signature=True,
        trusted_keys={"release-2026": public},
    )
    assert validated.signature_verified is True
    assert validated.schema_version == 3
    assert len(validated.rates) == len(document["rates"])
    machine_types = {rate["machine_type"] for rate in validated.rates}
    assert "n2-highcpu-128" not in machine_types

    latest = json.loads((tmp_path / "gcp" / "latest.json").read_text())
    assert latest["catalog_id"] == document["catalog_id"]
    version_files = list((tmp_path / "gcp" / "versions").glob("*.json"))
    assert len(version_files) == 1


def test_only_the_two_priced_regions_are_published(key_pair) -> None:
    """The fixture SKUs also serve us-east1, us-west1 and regions outside the US."""
    document = publish(key_pair[0])
    assert {rate["region"] for rate in document["rates"]} == {"us-central1", "us-east4"}
    assert document["coverage"]["regions"] == ["us-central1", "us-east4"]


def test_every_pattern_matches_exactly_one_fixture_sku_in_us_central1() -> None:
    """The fixtures carry live SKUs for every new pattern, plus lookalikes."""
    matches = Counter(
        classified
        for sku in fixture_skus()
        if "us-central1" in sku["serviceRegions"] and (classified := classify_sku(sku)) is not None
    )
    assert matches == Counter(set(SKU_PATTERNS))


def test_every_family_and_purchase_model_google_offers_is_priced(key_pair) -> None:
    document = publish(key_pair[0])
    priced = {
        (rate.get("accelerator_type") or rate["machine_type"].split("-")[0], rate["purchase_model"], rate["region"])
        for rate in document["rates"]
    }
    offered = {
        ("t2d", "on_demand"), ("t2d", "spot"), ("n2", "on_demand"), ("n2", "spot"),
        *{(kind, model) for kind in ("g2", "a2", "n1", "nvidia-tesla-t4") for model in ("on_demand", "spot", "flex_start")},
    }
    assert priced == {(kind, model, region) for kind, model in offered for region in ("us-central1", "us-east4")} - {
        # Google lists no flex-start A100 in us-east4; that must not fail the run.
        ("a2", "flex_start", "us-east4")
    }


def test_every_n1_shape_is_priced_with_each_t4_count(key_pair) -> None:
    document = publish(key_pair[0])
    n1_types = {shape.machine_type for shape in load_shapes(SHAPES_PATH) if shape.family == "n1"}
    for model in ("on_demand", "spot", "flex_start"):
        configurations = {
            (rate["machine_type"], rate.get("accelerator_count"))
            for rate in document["rates"]
            if rate["region"] == "us-central1" and rate["purchase_model"] == model and rate["machine_type"] in n1_types
        }
        assert configurations == {(machine_type, count) for machine_type in n1_types for count in (None, 1, 2, 4)}


def test_an_n1_with_t4_rate_matches_googles_published_prices(key_pair) -> None:
    """Live us-central1 SKU prices, checked against the GPU pricing page."""
    document = publish(key_pair[0])
    by_key = {
        (rate["machine_type"], rate["purchase_model"], rate["region"], rate.get("accelerator_count")): rate
        for rate in document["rates"]
    }
    rate = by_key[("n1-standard-4", "spot", "us-central1", 1)]
    skus = document["skus"]
    t4 = next(component for component in rate["components"] if component["role"] == "gpu")
    assert skus[t4["sku_id"]]["description"] == "Nvidia Tesla T4 GPU attached to Spot Preemptible VMs running in Americas"
    expected = sum(
        float(component["quantity"]) * float(skus[component["sku_id"]]["unit_rate"]) for component in rate["components"]
    )
    assert float(rate["hourly_rate"]) == pytest.approx(expected)
    bare = by_key[("n1-standard-4", "spot", "us-central1", None)]
    assert float(rate["hourly_rate"]) - float(bare["hourly_rate"]) == pytest.approx(float(skus[t4["sku_id"]]["unit_rate"]))


def test_dry_run_signs_but_writes_nothing(tmp_path, key_pair) -> None:
    publish(key_pair[0])
    assert not (tmp_path / "gcp").exists()


def test_a_representative_t2d_and_n2_rate_round_trips_exactly(key_pair) -> None:
    document = publish(key_pair[0])
    by_key = {
        (rate["machine_type"], rate["region"]): rate for rate in document["rates"] if rate["purchase_model"] == "on_demand"
    }
    # These reproduce backend/rainstone/catalog.py's fixture bundled catalog
    # exactly, from independently-specified fixture CPU/RAM component rates.
    assert by_key[("n2-standard-2", "us-central1")]["hourly_rate"] == "0.097118"
    assert by_key[("n2-highmem-4", "us-central1")]["hourly_rate"] == "0.262028"
    assert by_key[("n2-highcpu-2", "us-central1")]["hourly_rate"] == "0.071696"


def test_a_g2_rate_includes_its_l4_gpus_and_skips_the_workstation_sku(key_pair) -> None:
    document = publish(key_pair[0])
    by_key = {
        (rate["machine_type"], rate["region"]): rate for rate in document["rates"] if rate["purchase_model"] == "on_demand"
    }
    # From the fixture component rates, which are illustrative rather than
    # Google's: 4 * 0.024988 + 16 * 0.002928 + 1 * 0.56004.
    assert by_key[("g2-standard-4", "us-east4")]["hourly_rate"] == "0.706840"
    # 48 * 0.024988 + 192 * 0.002928 + 4 * 0.56004
    assert by_key[("g2-standard-48", "us-east4")]["hourly_rate"] == "4.001760"
    assert by_key[("g2-standard-4", "us-east4")]["components"][-1] == {
        "role": "gpu",
        "sku_id": "L4G1-0000-0003",
        "quantity": "1",
    }


def test_prices_are_dated_from_their_history_not_the_day_they_were_read(key_pair) -> None:
    """The fixtures answer every month with the same prices, each dated
    2026-01-01T00:00Z, which is 31 December in Pacific time. January is covered
    in full and December from that moment; earlier months, answered with a
    version dated after they ended, are not history and end the walk there.
    T4 prices are redated like every other component.
    """
    document = publish(key_pair[0])
    assert {rate["effective_from"] for rate in document["rates"]} == {"2026-01-01T00:00:00Z"}
    assert document["historical_effective_time_available"] is True


def test_a_coverage_regression_blocks_the_run(tmp_path, key_pair) -> None:
    previous = tmp_path / "previous-latest.json"
    lost = {"machine_type": "a2-highgpu-1g", "purchase_model": "flex_start", "region": "us-east4"}
    previous.write_text(json.dumps({"rates": [lost]}))
    with pytest.raises(PublishError, match="a2:flex_start:us-east4"):
        publish(key_pair[0], previous_catalog=str(previous))
    assert publish(
        key_pair[0], previous_catalog=str(previous), acknowledged_regressions=(("a2", "flex_start", "us-east4"),)
    )


def test_a_previous_catalog_with_ten_us_regions_is_not_a_regression(tmp_path, key_pair) -> None:
    previous = tmp_path / "previous-latest.json"
    regions = ["us-central1", "us-east1", "us-east4", "us-east5", "us-south1", "us-west1", "us-west2", "us-west3", "us-west4"]
    previous.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "rates": [
                    {"machine_type": f"{family}-standard-4", "purchase_model": "on_demand", "region": region}
                    for family in ("t2d", "n2", "g2")
                    for region in regions
                ],
            }
        )
    )
    assert publish(key_pair[0], previous_catalog=str(previous)) is not None


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(lambda skus: [sku for sku in skus if sku["skuId"] != "88B8-C3ED-03F0"], id="missing"),
        pytest.param(
            lambda skus: skus + [{**next(sku for sku in skus if sku["skuId"] == "88B8-C3ED-03F0"), "skuId": "COPY"}],
            id="ambiguous",
        ),
    ],
)
def test_a_t4_sku_missing_or_ambiguous_in_us_central1_fails_the_run(monkeypatch, key_pair, capsys, edit) -> None:
    serve(monkeypatch, edit)
    with pytest.raises(PublishError, match="nvidia-tesla-t4:on_demand:us-central1"):
        publish(key_pair[0])


class SigningForbidden:
    def sign(self, _content: bytes) -> bytes:
        raise AssertionError("an unchanged run must not sign")


def test_an_unchanged_run_writes_nothing_and_never_signs(tmp_path, key_pair) -> None:
    first = tmp_path / "first"
    publish(key_pair[0], output_dir=first)
    second = tmp_path / "second"
    result = publish(
        SigningForbidden(),
        output_dir=second,
        previous_catalog=str(first / "gcp" / "latest.json"),
        now=datetime(2026, 9, 23, tzinfo=UTC),
    )
    assert result is None
    assert not second.exists()


def test_one_changed_spot_rate_publishes(tmp_path, key_pair) -> None:
    first = tmp_path / "first"
    publish(key_pair[0], output_dir=first)
    latest = first / "gcp" / "latest.json"
    previous = json.loads(latest.read_text())
    spot = next(rate for rate in previous["rates"] if rate["purchase_model"] == "spot")
    spot["hourly_rate"] = "0.000001"
    latest.write_text(json.dumps(previous))
    second = tmp_path / "second"
    document = publish(key_pair[0], output_dir=second, previous_catalog=str(latest), now=datetime(2026, 9, 23, tzinfo=UTC))
    assert document is not None
    assert (second / "gcp" / "latest.json").exists()


def test_main_requires_the_configured_env_vars(monkeypatch, capsys) -> None:
    monkeypatch.delenv("GCP_CATALOG_API_KEY", raising=False)
    with pytest.raises(cli.CliError, match="GCP_CATALOG_API_KEY"):
        cli.main(["--key-id", "release-2026"])


def _main_environment(monkeypatch, key: Ed25519PrivateKey) -> None:
    seed = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    monkeypatch.setenv("GCP_CATALOG_API_KEY", "fake-key")
    monkeypatch.setenv("GCP_CATALOG_SIGNING_KEY", base64.b64encode(seed).decode())


def test_main_end_to_end_via_argv(tmp_path, monkeypatch, key_pair, capsys) -> None:
    key, public = key_pair
    _main_environment(monkeypatch, key)
    arguments = ["--key-id", "release-2026", "--shapes-path", str(SHAPES_PATH), "--output-dir", str(tmp_path / "a")]
    assert cli.main(arguments) == 0
    latest = tmp_path / "a" / "gcp" / "latest.json"
    validated = validate(
        latest.read_bytes(),
        source="local",
        require_signature=True,
        trusted_keys={"release-2026": public},
    )
    assert validated.signature_verified is True
    assert "changed=true catalog_id=" in capsys.readouterr().out

    arguments = ["--key-id", "release-2026", "--output-dir", str(tmp_path / "b"), "--previous-catalog", str(latest)]
    assert cli.main(arguments) == 0
    assert capsys.readouterr().out.startswith("changed=false")
    assert not (tmp_path / "b").exists()


@pytest.mark.parametrize("value", ["n2:us-east4", "n2::us-east4", "n2:spot:us-east4:extra"])
def test_an_acknowledgement_needs_kind_purchase_model_and_region(monkeypatch, key_pair, capsys, value) -> None:
    _main_environment(monkeypatch, key_pair[0])
    assert cli.main(["--key-id", "release-2026", "--dry-run", "--acknowledge-regression", value]) == 1
    assert "kind:purchase_model:region" in capsys.readouterr().err


WORKFLOW = Path(".github/workflows/publish-prices.yml")


def test_the_workflow_runs_daily_and_acts_only_on_a_changed_catalog() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    # PyYAML reads the bare `on` key as the boolean True.
    assert workflow[True]["schedule"] == [{"cron": "17 6 * * *"}]
    publish_job = workflow["jobs"]["publish"]
    assert publish_job["outputs"]["changed"] == "${{ steps.publish.outputs.changed }}"
    steps = {step.get("id") or step.get("name"): step for step in publish_job["steps"]}
    assert "changed=" in steps["publish"]["run"]
    gated = [step for step in publish_job["steps"] if "verify_published_catalog.py" in step.get("run", "") or "gcp-pricing-archive" in step.get("run", "")]
    assert len(gated) == 2
    assert all(step["if"] == "steps.publish.outputs.changed == 'true'" for step in gated)
    assert workflow["jobs"]["deploy"]["if"] == "needs.publish.outputs.changed == 'true'"
    assert "::warning::" in gated[1]["run"]
    assert "${{ github.event.repository" not in steps["publish"]["run"]
    assert workflow["jobs"]["deploy"]["permissions"]["contents"] == "read"
