"""Which of a configuration's prices applies, and when a price is new.

Costing, catalog import and the price publisher all decide this, and must
agree: a price the publisher leaves out or the import skips has to be one that
would not have changed any cost.
"""

from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

EARLIEST = datetime.min.replace(tzinfo=UTC)


class Price(Protocol):
    @property
    def hourly_rate(self) -> Decimal | str: ...

    @property
    def effective_from(self) -> datetime | None: ...


def price_order(price: Price) -> tuple:
    """Later prices sort last; on the same date, the one published last.

    An undated price has been in effect since the beginning, so it sorts first.
    """
    return (
        price.effective_from or EARLIEST,
        getattr(price, "observed_at", None) or EARLIEST,
        getattr(price, "catalog_id", None) or "",
    )


def price_in_effect[P: Price](prices: Iterable[P], at: datetime | None) -> P | None:
    """The price that applies at `at`; None for `at` means the beginning."""
    applicable = [
        price
        for price in prices
        if price.effective_from is None or (at is not None and price.effective_from <= at)
    ]
    return max(applicable, key=price_order, default=None)


def is_new_price(existing: Iterable[Price], hourly_rate: Decimal | str, effective_from: datetime | None) -> bool:
    """Whether a price changes what applies at any time.

    It does when nothing applies at its start, which covers a new configuration
    and an earlier start than any known, or when what applies there has another
    rate. The same rate with a later start changes nothing.
    """
    current = price_in_effect(existing, effective_from)
    return current is None or Decimal(str(current.hourly_rate)) != Decimal(str(hourly_rate))
