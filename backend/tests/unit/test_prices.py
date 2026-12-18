from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from rainstone.ingestion import price_id, stable_id
from rainstone.prices import is_new_price, price_in_effect

JANUARY = datetime(2026, 1, 1, tzinfo=UTC)
MARCH = datetime(2026, 3, 1, tzinfo=UTC)
JUNE = datetime(2026, 6, 1, tzinfo=UTC)


def price(rate: str, effective_from: datetime | None, observed_at=None, catalog_id=None):
    return SimpleNamespace(
        hourly_rate=Decimal(rate), effective_from=effective_from,
        observed_at=observed_at, catalog_id=catalog_id,
    )


def test_a_price_applies_from_its_start():
    prices = [price("1", JANUARY), price("2", JUNE)]
    assert price_in_effect(prices, MARCH).hourly_rate == 1
    assert price_in_effect(prices, JUNE).hourly_rate == 2
    assert price_in_effect(prices, datetime(2025, 12, 1, tzinfo=UTC)) is None


def test_an_undated_price_applies_from_the_beginning():
    prices = [price("1", None), price("2", JUNE)]
    assert price_in_effect(prices, None).hourly_rate == 1
    assert price_in_effect(prices, MARCH).hourly_rate == 1
    assert price_in_effect(prices, JUNE).hourly_rate == 2


def test_on_the_same_date_the_price_published_last_wins():
    earlier = price("1", JUNE, observed_at=JANUARY, catalog_id="a")
    later = price("2", JUNE, observed_at=MARCH, catalog_id="b")
    assert price_in_effect([later, earlier], JUNE) is later
    assert price_in_effect([earlier, later], JUNE) is later


def test_prices_without_publication_details_still_order():
    plain = price("1", JUNE)
    published = price("2", JUNE, observed_at=MARCH, catalog_id="b")
    assert price_in_effect([published, plain], JUNE) is published


def test_a_new_configuration_or_rate_is_a_new_price():
    assert is_new_price([], "1", JANUARY)
    assert is_new_price([price("1", JANUARY)], "2", MARCH)


def test_the_same_rate_starting_later_is_not_new():
    assert not is_new_price([price("1", JANUARY)], "1.000", MARCH)


def test_an_earlier_start_is_new_even_at_the_same_rate():
    assert is_new_price([price("1", MARCH)], "1", JANUARY)


def test_a_price_that_returns_to_an_earlier_rate_is_new():
    assert is_new_price([price("1", JANUARY), price("2", MARCH)], "1", JUNE)


def test_undated_prices_count_as_earliest():
    dated = [price("1", JANUARY)]
    undated = [price("1", None)]
    assert is_new_price(dated, "1", None)
    assert not is_new_price(undated, "1", JANUARY)
    assert not is_new_price(undated, "1", None)
    assert is_new_price(undated, "2", None)


def test_a_price_without_gpus_keeps_its_original_id():
    assert price_id("c", "n2-standard-4", "us-central1", "on_demand") == stable_id(
        "price", "c", "n2-standard-4", "us-central1", "on_demand"
    )
    assert price_id("c", "n1-standard-4", "us-central1", "spot", "", 0) == stable_id(
        "price", "c", "n1-standard-4", "us-central1", "spot"
    )


def test_attached_gpus_give_a_price_its_own_id():
    bare = price_id("c", "n1-standard-4", "us-central1", "spot")
    one = price_id("c", "n1-standard-4", "us-central1", "spot", "nvidia-tesla-t4", 1)
    two = price_id("c", "n1-standard-4", "us-central1", "spot", "nvidia-tesla-t4", 2)
    assert len({bare, one, two}) == 3
