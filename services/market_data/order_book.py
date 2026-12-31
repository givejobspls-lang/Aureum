
"""
Order book reconciliation logic — the highest-risk part of the market data
module. See TRD §6.1 for the full spec this implements.
"""

from typing import Any

import httpx
import structlog

from services.market_data.models import (
    OrderBookSnapshot,
    OrderBookDelta,
    PriceLevel,
)
from services.market_data.parsers import parse_order_book_snapshot

logger = structlog.get_logger()

BINANCE_TESTNET_REST_BASE = "https://testnet.binance.vision"


async def fetch_snapshot(
    symbol: str,
    limit: int = 1000,
) -> OrderBookSnapshot:
    """Fetch a fresh full order book snapshot via REST (TRD §6.1 step 2)."""

    url = f"{BINANCE_TESTNET_REST_BASE}/api/v3/depth"
    params = {"symbol": symbol, "limit": limit}

    async with httpx.AsyncClient() as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        raw = response.json()

    logger.info(
        "fetched_order_book_snapshot",
        symbol=symbol,
        last_update_id=raw["lastUpdateId"],
    )

    return parse_order_book_snapshot(raw, symbol=symbol)


def reconcile(
    snapshot: OrderBookSnapshot,
    buffered_deltas: list[OrderBookDelta],
) -> list[OrderBookDelta]:
    """
    Reconcile buffered Binance depth updates against a REST snapshot.

    Accept overlapping updates, discard stale updates, and reject
    genuine sequence gaps.
    """

    usable = [
        delta
        for delta in buffered_deltas
        if delta.final_update_id > snapshot.last_update_id
    ]


    if not usable:
        raise ValueError(
            "No usable deltas after filtering — re-fetch snapshot"
        )

    expected_id = snapshot.last_update_id + 1
    ordered: list[OrderBookDelta] = []

    for delta in usable:

        # Ignore updates that are already covered.
        if delta.final_update_id < expected_id:
            continue

        # A missing update means the snapshot cannot be reconciled.
        if delta.first_update_id > expected_id:

            if not ordered:
                raise ValueError(
                    "No delta found that bridges the snapshot's "
                    "last_update_id — re-fetch snapshot"
                )

            raise ValueError(
                f"Gap detected: expected update_id {expected_id}, "
                f"got {delta.first_update_id} — re-fetch snapshot"
            )

        # This update bridges or overlaps the expected sequence.
        ordered.append(delta)
        expected_id = delta.final_update_id + 1

    if not ordered:
        raise ValueError(
            "No delta found that bridges the snapshot's "
            "last_update_id — re-fetch snapshot"
        )

    logger.info(
        "reconciliation_successful",
        num_deltas_applied=len(ordered),
    )

    return ordered


class OrderBook:
    """
    Maintains local bid/ask state for one symbol.

    Binance quantity zero means the price level must be removed.
    """

    def __init__(self, symbol: str):
        self.symbol = symbol
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.last_update_id: int | None = None
        self.is_live: bool = False
        self._any_applied: bool = False

    @classmethod
    def from_snapshot(
        cls,
        snapshot: OrderBookSnapshot,
    ) -> "OrderBook":
        """Create a local order book from a REST snapshot."""

        book = cls(snapshot.symbol)

        book.bids = {
            lvl.price: lvl.quantity
            for lvl in snapshot.bids
            if lvl.quantity > 0
        }

        book.asks = {
            lvl.price: lvl.quantity
            for lvl in snapshot.asks
            if lvl.quantity > 0
        }

        book.last_update_id = snapshot.last_update_id

        return book

    def apply(self, delta: OrderBookDelta) -> None:
        """
        Apply a Binance depth update.

        Ignore stale updates, accept overlapping updates, and reject
        genuine sequence gaps.
        """

        # A snapshot must exist before applying any delta.
        if self.last_update_id is None:
            raise ValueError(
                "Cannot apply a delta before a snapshot has been loaded"
            )

        # Ignore updates that have already been applied.
        if delta.final_update_id <= self.last_update_id:
            return

        expected_id = self.last_update_id + 1

        # Reject updates that skip the expected sequence ID.
        if delta.first_update_id > expected_id:

            if not self._any_applied:
                raise ValueError(
                    f"First delta does not bridge snapshot on {self.symbol}: "
                    f"expected update_id={expected_id}, "
                    f"got {delta.first_update_id}"
                )

            raise ValueError(
                f"Sequence gap on {self.symbol}: "
                f"expected update_id={expected_id}, "
                f"got {delta.first_update_id}"
            )

        # Apply bid updates.
        self._apply_levels(
            self.bids,
            delta.bids,
        )

        # Apply ask updates.
        self._apply_levels(
            self.asks,
            delta.asks,
        )

        # Update the latest processed sequence ID.
        self.last_update_id = delta.final_update_id
        self._any_applied = True

    @staticmethod
    def _apply_levels(
        side: dict[float, float],
        updates: list[PriceLevel],
    ) -> None:
        """Apply price-level updates to one side of the order book."""

        for lvl in updates:

            # Quantity zero means delete the price level.
            if lvl.quantity == 0:
                side.pop(lvl.price, None)

            else:
                side[lvl.price] = lvl.quantity

    def mark_live(self) -> None:
        """Called once reconciliation has completed successfully."""

        self.is_live = True

        logger.info(
            "order_book_live",
            symbol=self.symbol,
            last_update_id=self.last_update_id,
        )

    def best_bid(self) -> tuple[float, float] | None:
        """Return the highest bid price and its quantity."""

        if not self.bids:
            return None

        price = max(self.bids)

        return price, self.bids[price]

    def best_ask(self) -> tuple[float, float] | None:
        """Return the lowest ask price and its quantity."""

        if not self.asks:
            return None

        price = min(self.asks)

        return price, self.asks[price]

    def spread(self) -> float | None:
        """Return the difference between best ask and best bid."""

        bid = self.best_bid()
        ask = self.best_ask()

        if bid is None or ask is None:
            return None

        return ask[0] - bid[0]

    def depth(self) -> tuple[int, int]:
        """Return the number of bid and ask price levels."""

        return len(self.bids), len(self.asks)
