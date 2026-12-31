
"""
BinanceAdapter — concrete ExchangeAdapter for Binance Spot Testnet.

Runs independently-tracked stream lifecycles concurrently (TRD §6.2):
  - ticker + trade (stateless, append-only — resubscribe-and-resume on reconnect)
  - order book, per symbol (stateful — full reconciliation on reconnect, TRD §6.1)

All parsed, validated, deduplicated events are merged onto a single queue
and yielded to the caller via stream_market_data().
"""

import asyncio
import json
from typing import Any

import httpx
import structlog
import websockets

from services.market_data.adapters.base import ExchangeAdapter

logger = structlog.get_logger()

BINANCE_TESTNET_WS_BASE = "wss://stream.testnet.binance.vision/ws"

INITIAL_BACKOFF_SECONDS = 1
MAX_BACKOFF_SECONDS = 60
BACKOFF_MULTIPLIER = 2

MAX_BUFFER_BEFORE_RESNAPSHOT = 200
BRIDGE_TIMEOUT_SECONDS = 10.0


class BinanceAdapter(ExchangeAdapter):

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self._ws = None
        self._active_connections: dict[str, Any] = {}

    async def connect(self) -> None:
        """Open the WebSocket base connection to Binance Testnet."""
        logger.info(
            "connecting_to_binance",
            url=BINANCE_TESTNET_WS_BASE,
        )
        self._ws = await websockets.connect(BINANCE_TESTNET_WS_BASE)
        logger.info("connected_to_binance")

    async def disconnect(self) -> None:
        """Cleanly close all active WebSocket connections."""

        connections = list(self._active_connections.values())

        for ws in connections:
            try:
                await ws.close()
            except Exception as exc:
                logger.warning(
                    "websocket_close_failed",
                    error=str(exc),
                )

        self._active_connections.clear()

        if self._ws is not None:
            await self._ws.close()
            self._ws = None

        logger.info("disconnected_from_binance")

    async def _force_disconnect(self, stream_key: str) -> None:
        """Testing hook to close one specific stream connection."""

        ws = self._active_connections.get(stream_key)

        if ws is not None:
            logger.warning(
                "forcing_stream_disconnect",
                stream_key=stream_key,
            )
            await ws.close()

    async def stream_market_data(self, symbols: list[str]):
        """Run ticker/trade and per-symbol order-book streams concurrently."""

        queue: asyncio.Queue = asyncio.Queue()

        tasks = [
            asyncio.create_task(
                self._run_ticker_trade_stream(symbols, queue)
            )
        ]

        for symbol in symbols:
            tasks.append(
                asyncio.create_task(
                    self._run_order_book_stream(symbol, queue)
                )
            )

        try:
            while True:
                event = await queue.get()
                yield event

        finally:
            for task in tasks:
                task.cancel()

            await asyncio.gather(
                *tasks,
                return_exceptions=True,
            )

    async def _run_ticker_trade_stream(
        self,
        symbols: list[str],
        queue: asyncio.Queue,
    ) -> None:

        from services.market_data.parsers import (
            parse_candle_event,
            parse_ticker_event,
            parse_trade_event,
        )
        from services.market_data.dedup import TradeDeduplicator

        dedup = TradeDeduplicator()

        stream_names = "/".join(
            f"{s.lower()}@ticker/"
            f"{s.lower()}@trade/"
            f"{s.lower()}@kline_1m"
            for s in symbols
        )

        url = (
            "wss://stream.testnet.binance.vision/stream"
            f"?streams={stream_names}"
        )

        backoff = INITIAL_BACKOFF_SECONDS

        while True:
            try:
                logger.info(
                    "subscribing_to_ticker_trade_streams",
                    symbols=symbols,
                    url=url,
                )

                async with websockets.connect(url) as ws:
                    self._active_connections["ticker_trade"] = ws

                    logger.info(
                        "ticker_trade_stream_connected",
                        symbols=symbols,
                    )

                    backoff = INITIAL_BACKOFF_SECONDS

                    async for raw_message in ws:
                        try:
                            raw = json.loads(raw_message)

                        except json.JSONDecodeError:
                            logger.warning(
                                "invalid_json_received",
                                raw=raw_message,
                            )
                            continue

                        stream_name = raw.get("stream", "")

                        try:
                            if stream_name.endswith("@ticker"):
                                await queue.put(
                                    parse_ticker_event(raw)
                                )

                            elif stream_name.endswith("@trade"):
                                trade = parse_trade_event(raw)

                                if dedup.is_duplicate(trade):
                                    logger.debug(
                                        "duplicate_trade_dropped",
                                        trade_id=trade.trade_id,
                                    )
                                    continue

                                dedup.mark_seen(trade)
                                await queue.put(trade)

                            elif stream_name.endswith("@kline_1m"):
                                await queue.put(
                                    parse_candle_event(raw)
                                )

                        except Exception as exc:
                            logger.error(
                                "failed_to_parse_message",
                                error=str(exc),
                                raw=raw,
                            )
                            continue

            except (
                websockets.exceptions.ConnectionClosed,
                OSError,
            ) as exc:

                logger.warning(
                    "ticker_trade_stream_disconnected_retrying",
                    error=str(exc),
                    backoff_seconds=backoff,
                )

                await asyncio.sleep(backoff)

                backoff = min(
                    backoff * BACKOFF_MULTIPLIER,
                    MAX_BACKOFF_SECONDS,
                )

            finally:
                self._active_connections.pop(
                    "ticker_trade",
                    None,
                )

    async def _run_order_book_stream(
        self,
        symbol: str,
        queue: asyncio.Queue,
    ) -> None:
        """
        Maintain an independently-reconnected order-book stream.

        Buffer WebSocket deltas while fetching the REST snapshot.
        Find the bridging update before publishing the reconciled book.
        """

        from services.market_data.order_book import (
            fetch_snapshot,
            reconcile,
        )
        from services.market_data.parsers import parse_order_book_delta

        stream_key = f"order_book_{symbol}"

        stream_url = (
            "wss://stream.testnet.binance.vision/ws/"
            f"{symbol.lower()}@depth"
        )

        backoff = INITIAL_BACKOFF_SECONDS

        while True:
            snapshot_task = None
            ws = None

            try:
                logger.info(
                    "order_book_connecting",
                    symbol=symbol,
                )

                async with websockets.connect(stream_url) as ws:

                    self._active_connections[stream_key] = ws

                    logger.info(
                        "order_book_reconciling",
                        symbol=symbol,
                    )

                    backoff = INITIAL_BACKOFF_SECONDS
                    buffered_deltas = []

                    # Start the REST snapshot request.
                    snapshot_task = asyncio.create_task(
                        fetch_snapshot(symbol)
                    )

                    snapshot = None

                    # Buffer WebSocket messages until the snapshot arrives.
                    while snapshot is None:

                        try:
                            raw_message = await asyncio.wait_for(
                                ws.recv(),
                                timeout=1.0,
                            )

                        except asyncio.TimeoutError:
                            raw_message = None

                        if raw_message is not None:
                            raw = json.loads(raw_message)

                            wrapped = {
                                "stream": f"{symbol.lower()}@depth",
                                "data": raw,
                            }

                            buffered_deltas.append(
                                parse_order_book_delta(wrapped)
                            )

                        if snapshot_task.done():
                            snapshot = snapshot_task.result()

                    # Wait for a delta bridging snapshot.last_update_id + 1.
                    buffer_exceeded = False

                    bridge_deadline = (
                        asyncio.get_running_loop().time()
                        + BRIDGE_TIMEOUT_SECONDS
                    )

                    while not any(
                        delta.first_update_id
                        <= snapshot.last_update_id + 1
                        <= delta.final_update_id
                        for delta in buffered_deltas
                    ):

                        if (
                            len(buffered_deltas)
                            >= MAX_BUFFER_BEFORE_RESNAPSHOT
                        ):
                            logger.warning(
                                "order_book_buffer_limit_reached_retrying",
                                symbol=symbol,
                                buffered_count=len(buffered_deltas),
                            )
                            buffer_exceeded = True
                            break

                        remaining = (
                            bridge_deadline
                            - asyncio.get_running_loop().time()
                        )

                        if remaining <= 0:
                            logger.warning(
                                "order_book_bridge_timeout_retrying",
                                symbol=symbol,
                                buffered_count=len(buffered_deltas),
                            )
                            buffer_exceeded = True
                            break

                        try:
                            raw_message = await asyncio.wait_for(
                                ws.recv(),
                                timeout=min(1.0, remaining),
                            )

                        except asyncio.TimeoutError:
                            continue

                        raw = json.loads(raw_message)

                        wrapped = {
                            "stream": f"{symbol.lower()}@depth",
                            "data": raw,
                        }

                        buffered_deltas.append(
                            parse_order_book_delta(wrapped)
                        )

                    if buffer_exceeded:
                        await asyncio.sleep(backoff)

                        backoff = min(
                            backoff * BACKOFF_MULTIPLIER,
                            MAX_BACKOFF_SECONDS,
                        )

                        continue

                    # Reconcile snapshot and buffered updates.
                    ordered_deltas = reconcile(
                        snapshot,
                        buffered_deltas,
                    )

                    # Publish only after successful reconciliation.
                    await queue.put(snapshot)

                    last_update_id = snapshot.last_update_id

                    for delta in ordered_deltas:
                        await queue.put(delta)
                        last_update_id = delta.final_update_id

                    logger.info(
                        "order_book_live",
                        symbol=symbol,
                        last_update_id=last_update_id,
                    )

                    # Forward live updates and detect genuine sequence gaps.
                    async for raw_message in ws:

                        raw = json.loads(raw_message)

                        wrapped = {
                            "stream": f"{symbol.lower()}@depth",
                            "data": raw,
                        }

                        delta = parse_order_book_delta(wrapped)

                        # Ignore stale updates.
                        if delta.final_update_id <= last_update_id:
                            continue

                        expected_id = last_update_id + 1

                        # Accept overlapping or contiguous updates.
                        if delta.first_update_id > expected_id:

                            logger.warning(
                                "order_book_gap_detected_reconciling",
                                symbol=symbol,
                                expected=expected_id,
                                got=delta.first_update_id,
                            )

                            break

                        await queue.put(delta)

                        last_update_id = delta.final_update_id

            except (
                websockets.exceptions.ConnectionClosed,
                OSError,
                httpx.HTTPError,
                ValueError,
            ) as exc:

                logger.warning(
                    "order_book_disconnected_retrying",
                    symbol=symbol,
                    error=str(exc),
                    backoff_seconds=backoff,
                )

                await asyncio.sleep(backoff)

                backoff = min(
                    backoff * BACKOFF_MULTIPLIER,
                    MAX_BACKOFF_SECONDS,
                )

            finally:

                if (
                    snapshot_task is not None
                    and not snapshot_task.done()
                ):
                    snapshot_task.cancel()

                    await asyncio.gather(
                        snapshot_task,
                        return_exceptions=True,
                    )

                if self._active_connections.get(stream_key) is ws:
                    self._active_connections.pop(
                        stream_key,
                        None,
                    )

    async def fetch_historical_candles(
        self,
        symbol: str,
        interval: str,
        start_time: int,
        end_time: int,
    ) -> list[dict[str, Any]]:

        raise NotImplementedError(
            "Implemented Day 4 — REST historical downloader"
        )
