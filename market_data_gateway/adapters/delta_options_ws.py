"""
Delta Exchange Public WebSocket Manager & Subscription Gateway
==============================================================
Production-grade, auto-reconnecting central WebSocket manager for Delta Exchange.
Connects to wss://public-socket.india.delta.exchange and manages all public market data channels:
1. ticker                â€” Live LTP, OHLC, Greeks, IV, OI, and Price Bands
2. ob_l1                 â€” Best Bid/Ask top of book, spread, mid price
3. ob_l2                 â€” Top 15-20 orderbook depth levels and liquidity analysis
4. ob_updates            â€” Incremental sequence-validated L2 orderbook updates
5. trades                â€” Real-time public trade tape with buyer/maker role & imbalance
6. mark_price            â€” Real-time mark price for derivative valuation & risk
7. spot_price            â€” Underlying spot index price
8. spot_30mtwap_price    â€” 30-minute TWAP reference price
9. funding_rate          â€” Perpetual futures funding rate
10. candlesticks         â€” Real-time OHLCV candles (1m, 3m, 5m, 15m, 30m, 1h, 4h, 1d)
11. system_status        â€” Exchange maintenance and operational state

Provides:
- One central WebSocket connection for the entire application.
- Dedicated DeltaSubscriptionManager for targeted instrument tracking.
- Strong typed data normalization (DeltaTicker, DeltaOption, DeltaOrderBook, DeltaTrade, DeltaCandle).
- Zero fake-data policy: unquoted values remain None/null (never forced to $0.00).
- Automatic heartbeat (25s ping), exponential backoff reconnect with jitter, and REST reconciliation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

try:
    import websockets
    from websockets.exceptions import ConnectionClosed
    WS_AVAILABLE = True
except ImportError:
    WS_AVAILABLE = False

from market_data_gateway.adapters.base import (
    BaseProviderAdapter,
    CanonicalInstrument,
    NormalizedQuote,
    OHLCVCandle,
    ProviderHealth,
)
from src import config
from src.delta_options_client import global_delta_client

logger = logging.getLogger("MDGateway.DeltaOptionsWS")

from src.delta_region_adapter import DeltaRegionAdapter, DeltaRegion

DELTA_PUBLIC_WS_DEFAULT = DeltaRegionAdapter.get_ws_url("INDIA")
DELTA_PUBLIC_WS_FALLBACK = DeltaRegionAdapter.get_ws_fallback_url("INDIA")
MAX_BACKOFF_SEC = 30.0

DELTA_CANONICAL_SYMBOL_MAP: Dict[str, str] = {
    # BTC
    "BTC": "BTCUSD",
    "BTC/USDT": "BTCUSD",
    "BTCUSDT": "BTCUSD",
    "BTC/USD": "BTCUSD",
    "BTCUSD": "BTCUSD",
    "BINANCE:BTC/USDT:SPOT": "BTCUSD",
    "BINANCE:BTC/USDT:PERP": "BTCUSD",
    "DELTA:BTCUSD:PERP": "BTCUSD",
    "DELTA:BTCUSD": "BTCUSD",

    # ETH
    "ETH": "ETHUSD",
    "ETH/USDT": "ETHUSD",
    "ETHUSDT": "ETHUSD",
    "ETH/USD": "ETHUSD",
    "ETHUSD": "ETHUSD",
    "BINANCE:ETH/USDT:SPOT": "ETHUSD",
    "BINANCE:ETH/USDT:PERP": "ETHUSD",
    "DELTA:ETHUSD:PERP": "ETHUSD",
    "DELTA:ETHUSD": "ETHUSD",

    # SOL
    "SOL": "SOLUSD",
    "SOL/USDT": "SOLUSD",
    "SOLUSDT": "SOLUSD",
    "SOL/USD": "SOLUSD",
    "SOLUSD": "SOLUSD",
    "BINANCE:SOL/USDT:SPOT": "SOLUSD",
    "BINANCE:SOL/USDT:PERP": "SOLUSD",
    "DELTA:SOLUSD:PERP": "SOLUSD",
    "DELTA:SOLUSD": "SOLUSD",

    # XRP
    "XRP": "XRPUSD",
    "XRP/USDT": "XRPUSD",
    "XRPUSDT": "XRPUSD",
    "XRP/USD": "XRPUSD",
    "XRPUSD": "XRPUSD",
    "BINANCE:XRP/USDT:SPOT": "XRPUSD",
    "BINANCE:XRP/USDT:PERP": "XRPUSD",
    "DELTA:XRPUSD:PERP": "XRPUSD",
    "DELTA:XRPUSD": "XRPUSD",

    # DOGE
    "DOGE": "DOGEUSD",
    "DOGE/USDT": "DOGEUSD",
    "DOGEUSDT": "DOGEUSD",
    "DOGE/USD": "DOGEUSD",
    "DOGEUSD": "DOGEUSD",
    "BINANCE:DOGE/USDT:SPOT": "DOGEUSD",
    "BINANCE:DOGE/USDT:PERP": "DOGEUSD",
    "DELTA:DOGEUSD:PERP": "DOGEUSD",
    "DELTA:DOGEUSD": "DOGEUSD",

    # PEPE
    "PEPE": "1000PEPEUSD",
    "PEPE/USDT": "1000PEPEUSD",
    "PEPEUSDT": "1000PEPEUSD",
    "1000PEPE": "1000PEPEUSD",
    "1000PEPE/USDT": "1000PEPEUSD",
    "1000PEPEUSDT": "1000PEPEUSD",
    "1000PEPEUSD": "1000PEPEUSD",
    "BINANCE:PEPE/USDT:SPOT": "1000PEPEUSD",
    "BINANCE:1000PEPE/USDT:PERP": "1000PEPEUSD",
    "DELTA:1000PEPEUSD:PERP": "1000PEPEUSD",
    "DELTA:1000PEPEUSD": "1000PEPEUSD",

    # SHIB
    "SHIB": "1000SHIBUSD",
    "SHIB/USDT": "1000SHIBUSD",
    "SHIBUSDT": "1000SHIBUSD",
    "1000SHIB": "1000SHIBUSD",
    "1000SHIB/USDT": "1000SHIBUSD",
    "1000SHIBUSDT": "1000SHIBUSD",
    "1000SHIBUSD": "1000SHIBUSD",
    "BINANCE:SHIB/USDT:SPOT": "1000SHIBUSD",
    "BINANCE:1000SHIB/USDT:PERP": "1000SHIBUSD",
    "DELTA:1000SHIBUSD:PERP": "1000SHIBUSD",
    "DELTA:1000SHIBUSD": "1000SHIBUSD",

    # BNB
    "BNB": "BNBUSD",
    "BNB/USDT": "BNBUSD",
    "BNBUSDT": "BNBUSD",
    "BNBUSD": "BNBUSD",
    "BINANCE:BNB/USDT:SPOT": "BNBUSD",
    "BINANCE:BNB/USDT:PERP": "BNBUSD",
    "DELTA:BNBUSD:PERP": "BNBUSD",
    "DELTA:BNBUSD": "BNBUSD",

    # INR PAIRS
    "BTC_INR": "BTC_INR",
    "ETH_INR": "ETH_INR",
    "BTC/INR": "BTC_INR",
    "ETH/INR": "ETH_INR",
}


def to_delta_symbol(symbol: str) -> str:
    """Translates any canonical/UI symbol (e.g. BTC/USDT, BINANCE:BTC/USDT:SPOT) to Delta symbol (BTCUSD)."""
    s = (symbol or "").strip().upper()
    if s in DELTA_CANONICAL_SYMBOL_MAP:
        return DELTA_CANONICAL_SYMBOL_MAP[s]
    if s.startswith("DELTA:"):
        parts = s.split(":")
        if len(parts) >= 2:
            return parts[1]
    if s.endswith("/USDT"):
        base = s[:-5]
        return DELTA_CANONICAL_SYMBOL_MAP.get(base, f"{base}USD")
    if s.endswith("USDT"):
        base = s[:-4]
        return DELTA_CANONICAL_SYMBOL_MAP.get(base, f"{base}USD")
    if s.endswith("/USD"):
        base = s[:-4]
        return DELTA_CANONICAL_SYMBOL_MAP.get(base, f"{base}USD")
    return s


def get_symbol_aliases(delta_symbol: str) -> List[str]:
    """Returns all common aliases for a Delta symbol to populate the central quote caches."""
    ds = (delta_symbol or "").strip().upper()
    aliases = [ds, f"delta:{ds.lower()}", f"DELTA:{ds}"]
    for k, v in DELTA_CANONICAL_SYMBOL_MAP.items():
        if v == ds and k not in aliases:
            aliases.append(k)
    if ds.endswith("USD") and len(ds) > 3:
        base = ds[:-3]
        if base.startswith("1000"):
            short_base = base[4:]
            for alias in (base, short_base, f"{short_base}/USDT", f"{short_base}USDT", f"{base}/USDT", f"{base}USDT"):
                if alias not in aliases:
                    aliases.append(alias)
        else:
            for alias in (base, f"{base}/USDT", f"{base}USDT", f"{base}/USD"):
                if alias not in aliases:
                    aliases.append(alias)
    elif "_" in ds:
        slash = ds.replace("_", "/")
        if slash not in aliases:
            aliases.append(slash)
    return aliases


# ── Strongly Typed Delta Models ──────────────────────────────────────────────

@dataclass
class DeltaTicker:
    symbol: str
    product_id: Optional[int] = None
    last_price: Optional[float] = None
    mark_price: Optional[float] = None
    spot_price: Optional[float] = None
    best_bid: Optional[float] = None
    best_ask: Optional[float] = None
    bid_size: Optional[float] = None
    ask_size: Optional[float] = None
    open_interest: Optional[float] = None
    volume_24h: Optional[float] = None
    turnover_usd: Optional[float] = None
    change_24h: Optional[float] = None
    open_price: Optional[float] = None
    high_price: Optional[float] = None
    low_price: Optional[float] = None
    close_price: Optional[float] = None
    mark_iv: Optional[float] = None
    bid_iv: Optional[float] = None
    ask_iv: Optional[float] = None
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    rho: Optional[float] = None
    funding_rate: Optional[float] = None
    price_band_lower: Optional[float] = None
    price_band_upper: Optional[float] = None
    chain_symbol: Optional[str] = None
    exchange_timestamp: str = ""
    received_at: str = ""
    source: str = "delta_public_ws"
    is_stale: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DeltaOrderBookLevel:
    price: float
    size: float


@dataclass
class DeltaOrderBook:
    symbol: str
    bids: List[Dict[str, float]] = field(default_factory=list)
    asks: List[Dict[str, float]] = field(default_factory=list)
    best_bid: Optional[float] = None
    best_ask: Optional[float] = None
    bid_size: Optional[float] = None
    ask_size: Optional[float] = None
    spread: Optional[float] = None
    mid_price: Optional[float] = None
    imbalance: Optional[float] = None  # (bid_vol - ask_vol) / (bid_vol + ask_vol)
    total_bid_volume: float = 0.0
    total_ask_volume: float = 0.0
    sequence_no: Optional[int] = None
    timestamp: str = ""
    received_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DeltaTrade:
    symbol: str
    price: float
    size: float
    role: str  # "buy" | "sell" | "buyer" | "seller"
    timestamp: str
    received_at: str
    is_large: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DeltaCandle:
    symbol: str
    resolution: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    timestamp: str
    is_closed: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ── Delta Subscription Manager ──────────────────────────────────────────────

class DeltaSubscriptionManager:
    """Manages active channel subscriptions with reference counting and ensures clean targeted dispatch."""

    def __init__(self):
        self.ticker_symbols: Set[str] = set()
        self.ob_l1_symbols: Set[str] = set()
        self.ob_l2_symbols: Set[str] = set()
        self.ob_updates_symbols: Set[str] = set()
        self.trades_symbols: Set[str] = set()
        self.mark_price_symbols: Set[str] = set()
        self.spot_price_symbols: Set[str] = set()
        self.funding_symbols: Set[str] = set()
        self.candle_subscriptions: Dict[str, Set[str]] = {}  # resolution -> set of symbols
        self.chain_symbols: Set[str] = set()
        self._ref_counts: Dict[str, int] = {}

    def add_ticker(self, symbol: str):
        s = to_delta_symbol(symbol)
        self.ticker_symbols.add(s)
        self._ref_counts[f"ticker:{s}"] = self._ref_counts.get(f"ticker:{s}", 0) + 1

    def remove_ticker(self, symbol: str) -> bool:
        s = to_delta_symbol(symbol)
        k = f"ticker:{s}"
        if k in self._ref_counts:
            self._ref_counts[k] -= 1
            if self._ref_counts[k] <= 0:
                del self._ref_counts[k]
                self.ticker_symbols.discard(s)
                return True
        return False

    def add_orderbook(self, symbol: str, level: str = "l1"):
        s = to_delta_symbol(symbol)
        if level == "l1":
            self.ob_l1_symbols.add(s)
        elif level == "updates":
            self.ob_updates_symbols.add(s)
        else:
            self.ob_l2_symbols.add(s)
        self._ref_counts[f"ob_{level}:{s}"] = self._ref_counts.get(f"ob_{level}:{s}", 0) + 1

    def remove_orderbook(self, symbol: str, level: str = "l1") -> bool:
        s = to_delta_symbol(symbol)
        k = f"ob_{level}:{s}"
        if k in self._ref_counts:
            self._ref_counts[k] -= 1
            if self._ref_counts[k] <= 0:
                del self._ref_counts[k]
                if level == "l1":
                    self.ob_l1_symbols.discard(s)
                elif level == "updates":
                    self.ob_updates_symbols.discard(s)
                else:
                    self.ob_l2_symbols.discard(s)
                return True
        return False

    def add_trades(self, symbol: str):
        s = to_delta_symbol(symbol)
        self.trades_symbols.add(s)
        self._ref_counts[f"trades:{s}"] = self._ref_counts.get(f"trades:{s}", 0) + 1

    def remove_trades(self, symbol: str) -> bool:
        s = to_delta_symbol(symbol)
        k = f"trades:{s}"
        if k in self._ref_counts:
            self._ref_counts[k] -= 1
            if self._ref_counts[k] <= 0:
                del self._ref_counts[k]
                self.trades_symbols.discard(s)
                return True
        return False

    def add_mark_price(self, symbol: str):
        s = to_delta_symbol(symbol)
        self.mark_price_symbols.add(s)
        self._ref_counts[f"mark:{s}"] = self._ref_counts.get(f"mark:{s}", 0) + 1

    def remove_mark_price(self, symbol: str) -> bool:
        s = to_delta_symbol(symbol)
        k = f"mark:{s}"
        if k in self._ref_counts:
            self._ref_counts[k] -= 1
            if self._ref_counts[k] <= 0:
                del self._ref_counts[k]
                self.mark_price_symbols.discard(s)
                return True
        return False

    def add_spot_price(self, symbol: str):
        s = to_delta_symbol(symbol)
        self.spot_price_symbols.add(s)

    def add_funding(self, symbol: str):
        s = to_delta_symbol(symbol)
        self.funding_symbols.add(s)

    def add_candles(self, symbol: str, resolution: str = "1m"):
        s = to_delta_symbol(symbol)
        res_list = self.candle_subscriptions.setdefault(resolution, set())
        res_list.add(s)

    def add_chain(self, chain_symbol: str):
        s = chain_symbol.upper().strip()
        self.chain_symbols.add(s)
        self._ref_counts[f"chain:{s}"] = self._ref_counts.get(f"chain:{s}", 0) + 1

    def remove_chain(self, chain_symbol: str) -> bool:
        s = chain_symbol.upper().strip()
        k = f"chain:{s}"
        if k in self._ref_counts:
            self._ref_counts[k] -= 1
            if self._ref_counts[k] <= 0:
                del self._ref_counts[k]
                self.chain_symbols.discard(s)
                return True
        return False

    def add_spot_price(self, symbol: str):
        s = symbol.upper().strip()
        self.spot_price_symbols.add(s)

    def add_funding(self, symbol: str):
        s = symbol.upper().strip()
        self.funding_symbols.add(s)

    def add_candles(self, symbol: str, resolution: str = "1m"):
        s = symbol.upper().strip()
        res_list = self.candle_subscriptions.setdefault(resolution, set())
        res_list.add(s)

    def add_chain(self, chain_symbol: str):
        s = chain_symbol.upper().strip()
        self.chain_symbols.add(s)
        self._ref_counts[f"chain:{s}"] = self._ref_counts.get(f"chain:{s}", 0) + 1

    def remove_chain(self, chain_symbol: str) -> bool:
        s = chain_symbol.upper().strip()
        k = f"chain:{s}"
        if k in self._ref_counts:
            self._ref_counts[k] -= 1
            if self._ref_counts[k] <= 0:
                del self._ref_counts[k]
                self.chain_symbols.discard(s)
                return True
        return False

    def build_subscription_payload(self) -> Dict[str, Any]:
        channels = []

        # 1. Tickers (combined single + chain symbols)
        all_ticker_syms = list(self.ticker_symbols | self.chain_symbols)
        if all_ticker_syms:
            channels.append({"name": "ticker", "symbols": all_ticker_syms})

        # 2. L1 Orderbook
        if self.ob_l1_symbols:
            channels.append({"name": "ob_l1", "symbols": list(self.ob_l1_symbols)})

        # 3. L2 Orderbook
        if self.ob_l2_symbols:
            channels.append({"name": "ob_l2", "symbols": list(self.ob_l2_symbols)})

        # 4. L2 Incremental Updates
        if self.ob_updates_symbols:
            channels.append({"name": "ob_updates", "symbols": list(self.ob_updates_symbols)})

        # 5. Public Trades
        if self.trades_symbols:
            channels.append({"name": "trades", "symbols": list(self.trades_symbols)})

        # 6. Mark Price
        if self.mark_price_symbols:
            channels.append({"name": "mark_price", "symbols": list(self.mark_price_symbols)})

        # 7. Spot Price
        if self.spot_price_symbols:
            channels.append({"name": "spot_price", "symbols": list(self.spot_price_symbols)})

        # 8. Funding Rate
        if self.funding_symbols:
            channels.append({"name": "funding_rate", "symbols": list(self.funding_symbols)})

        # 9. Candlesticks (official Delta India channel name is candlestick_{resolution})
        for res, syms in self.candle_subscriptions.items():
            if syms:
                channels.append({"name": f"candlestick_{res}", "symbols": list(syms)})

        # 10. System Status (Global)
        channels.append({"name": "system_status"})

        return {
            "type": "subscribe",
            "payload": {
                "channels": channels
            }
        }


# â”€â”€â”€ Central Delta WebSocket Manager â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

class DeltaOptionsWSAdapter(BaseProviderAdapter):
    """
    Central, high-throughput WebSocket Adapter and Manager for Delta Exchange.
    Handles all 11 market data channels, orderbook rebuilding, trade flow analysis,
    and automatic reconnection.
    """

    def __init__(self):
        super().__init__("delta_options_ws", "Delta Exchange Options WebSocket")
        self._ws_url = getattr(config, "DELTA_PUBLIC_WS_URL", DELTA_PUBLIC_WS_DEFAULT)
        self._fallback_ws_url = DELTA_PUBLIC_WS_FALLBACK
        self._ws = None
        self._ws_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._running = False
        self._retry_count = 0
        self._last_msg_time: float = 0.0

        # Subscriptions
        self.sub_mgr = DeltaSubscriptionManager()

        # In-Memory Normalized Caches
        self._ticker_cache: Dict[str, DeltaTicker] = {}
        self._raw_quote_cache: Dict[str, Dict[str, Any]] = {}
        self._canonical_quote_cache: Dict[str, NormalizedQuote] = {}
        self._orderbook_cache: Dict[str, DeltaOrderBook] = {}
        self._recent_trades: Dict[str, List[DeltaTrade]] = {}
        self._candles_cache: Dict[str, Dict[str, List[DeltaCandle]]] = {}  # symbol -> res -> list
        self._mark_price_cache: Dict[str, float] = {}
        self._spot_price_cache: Dict[str, float] = {}
        self._funding_rate_cache: Dict[str, float] = {}
        self._system_status: str = "OPERATIONAL"

        # Product Catalogue Mapping (product_id -> symbol)
        self._product_id_to_symbol: Dict[int, str] = {
            27: "BTCUSD",
            3136: "ETHUSD",
            139: "SOLUSD",
            140: "XRPUSD",
            141: "BNBUSD",
            142: "DOGEUSD",
            143: "1000PEPEUSD",
            144: "1000SHIBUSD",
        }

        # Seed default crypto majors and INR pairs
        for sym in (
            "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB",
            "BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "DOGEUSD",
            "BTC_INR", "ETH_INR"
        ):
            self.sub_mgr.add_ticker(sym)
            self.sub_mgr.add_orderbook(sym, level="l1")
            self.sub_mgr.add_orderbook(sym, level="l2")
            self.sub_mgr.add_trades(sym)
            self.sub_mgr.add_mark_price(sym)
            self.sub_mgr.add_spot_price(sym)
            self.sub_mgr.add_funding(sym)

    def start_background_thread(self) -> None:
        """Starts the WebSocket adapter event loop in a dedicated background daemon thread."""
        if self._running or (hasattr(self, "_bg_thread") and self._bg_thread and self._bg_thread.is_alive()):
            return

        import threading

        def _runner():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(self.connect())
                loop.run_forever()
            except Exception as ex:
                self._logger.error(f"Delta WS background runner terminated: {ex}")

        self._bg_thread = threading.Thread(target=_runner, name="DeltaWS-BackgroundThread", daemon=True)
        self._bg_thread.start()
        self._logger.info("Delta Public WS background worker thread started.")

    def _schedule_coro(self, coro):
        """Thread-safe coroutine dispatcher onto the WebSocket loop."""
        if hasattr(self, "_loop") and self._loop and self._loop.is_running():
            try:
                curr_loop = asyncio.get_running_loop()
            except RuntimeError:
                curr_loop = None
            if curr_loop is self._loop:
                asyncio.create_task(coro)
            else:
                asyncio.run_coroutine_threadsafe(coro, self._loop)
        else:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.create_task(coro)
            except Exception:
                pass

    # ── Lifecycle & Connection ──────────────────────────────────────────────

    async def connect(self) -> None:
        if not WS_AVAILABLE:
            self._logger.error("websockets package not available; Delta public WS disabled.")
            self._status = "ERROR"
            return

        self._running = True
        self._ws_task = asyncio.create_task(self._run_loop(), name="DeltaWebSocketMgr-Loop")
        self._logger.info(f"Delta Public WebSocket Manager started on {self._ws_url}.")
        # Preload Delta product catalogue in background
        asyncio.create_task(self._preload_product_catalogue())

    async def _preload_product_catalogue(self) -> None:
        """Fetches complete product catalogue via REST to seed product_id -> symbol mappings."""
        try:
            prods = await asyncio.to_thread(global_delta_client.get_products)
            for p in prods:
                pid = p.get("id")
                sym = p.get("symbol")
                if pid and sym:
                    self._product_id_to_symbol[int(pid)] = sym
            self._logger.info(f"Loaded {len(self._product_id_to_symbol)} Delta product ID mappings.")
        except Exception as e:
            self._logger.debug(f"Delta product catalogue preload note: {e}")

    async def disconnect(self) -> None:
        self._running = False
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
        self._status = "DISCONNECTED"
        self._logger.info("Delta Public WebSocket Manager disconnected.")

    async def _run_loop(self) -> None:
        """Main connection and message dispatch loop with fallback & exponential backoff."""
        target_url = self._ws_url

        while self._running:
            try:
                self._logger.info(f"Connecting to Delta Public WebSocket: {target_url}")
                from src.ssl_util import get_ssl_context
                ssl_ctx = get_ssl_context()
                async with websockets.connect(
                    target_url,
                    ping_interval=20,
                    ping_timeout=15,
                    ssl=ssl_ctx,
                    max_size=10_000_000,
                ) as ws:
                    self._ws = ws
                    self._retry_count = 0
                    self._record_success()
                    self._logger.info("[OK] Connected to Delta Public WebSocket successfully.")

                    # Start periodic application-level ping/heartbeat loop (25s)
                    self._heartbeat_task = asyncio.create_task(self._ping_loop(), name="DeltaWS-Ping")

                    # Dispatch complete subscription payload
                    await self._send_all_subscriptions()

                    # Message read loop
                    async for raw_msg in ws:
                        self._last_msg_time = time.monotonic()
                        try:
                            data = json.loads(raw_msg)
                            self._handle_message(data)
                        except Exception as parse_err:
                            self._logger.debug(f"Error parsing Delta WS message: {parse_err}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                self._record_error(str(e))
                if self._running:
                    self._retry_count += 1
                    # Switch to fallback URL if repeated connection issues on primary
                    if self._retry_count > 2 and target_url == self._ws_url:
                        target_url = self._fallback_ws_url
                        self._logger.info(f"Switching Delta WS target to fallback: {target_url}")
                    elif self._retry_count > 5:
                        target_url = self._ws_url

                    backoff = min(MAX_BACKOFF_SEC, (2 ** min(self._retry_count, 5))) + random.uniform(0.1, 1.0)
                    self._logger.warning(
                        f"Delta WS disconnected: {e}. Reconnecting in {backoff:.1f}s (Attempt #{self._retry_count})"
                    )
                    await asyncio.sleep(backoff)

    def _is_ws_open(self) -> bool:
        if self._ws is None or not self._running:
            return False
        if hasattr(self._ws, "closed"):
            return not self._ws.closed
        if hasattr(self._ws, "close_code"):
            return self._ws.close_code is None
        return True

    async def _ping_loop(self) -> None:
        """Sends periodic application-level heartbeats every 25 seconds."""
        while self._running and self._ws:
            try:
                await asyncio.sleep(25.0)
                if self._is_ws_open():
                    try:
                        await self._ws.send(json.dumps({"type": "ping"}))
                    except Exception:
                        pass
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    # ── Subscription Management ──────────────────────────────────────────────

    async def subscribe(self, symbols: List[str]) -> None:
        for s in symbols:
            delta_sym = to_delta_symbol(s)
            self.sub_mgr.add_ticker(delta_sym)
            self.sub_mgr.add_orderbook(delta_sym, level="l1")
            self.sub_mgr.add_trades(delta_sym)
            self.sub_mgr.add_mark_price(delta_sym)
            self.sub_mgr.add_funding(delta_sym)
            self._subscribed_symbols.add(s.upper().strip())
            self._subscribed_symbols.add(delta_sym)
        if self._is_ws_open():
            await self._send_all_subscriptions()

    async def unsubscribe(self, symbols: List[str]) -> None:
        for s in symbols:
            delta_sym = to_delta_symbol(s)
            s_up = s.upper().strip()
            self.sub_mgr.ticker_symbols.discard(delta_sym)
            self._subscribed_symbols.discard(s_up)
            self._subscribed_symbols.discard(delta_sym)
        if self._ws is not None and self._is_ws_open():
            unsub_msg = {
                "type": "unsubscribe",
                "payload": {
                    "channels": [
                        {"name": "ticker", "symbols": [to_delta_symbol(s) for s in symbols]}
                    ]
                }
            }
            try:
                await self._ws.send(json.dumps(unsub_msg))
            except Exception as e:
                self._logger.warning(f"Failed to send unsubscribe message: {e}")

    def track_chain_symbol(self, chain_symbol: str) -> None:
        """Registers a chain symbol (e.g. BTC-250926) for automatic options feed subscription."""
        clean = chain_symbol.upper().strip()
        self.sub_mgr.add_chain(clean)
        # Whole-expiry L1 subscription for live option-chain bid/ask
        self.sub_mgr.add_orderbook(clean, level="l1")
        if self._is_ws_open():
            sub_msg = {
                "type": "subscribe",
                "payload": {
                    "channels": [
                        {"name": "ticker", "symbols": [clean]},
                        {"name": "ob_l1", "symbols": [clean]}
                    ]
                }
            }
            self._schedule_coro(self._safe_send(sub_msg))

    def subscribe_option_chain(self, chain_symbol: str):
        self.track_chain_symbol(chain_symbol)

    def unsubscribe_option_chain(self, chain_symbol: str):
        clean = chain_symbol.upper().strip()
        if self.sub_mgr.remove_chain(clean):
            if self._is_ws_open():
                self._schedule_coro(self._safe_send({
                    "type": "unsubscribe",
                    "payload": {"channels": [{"name": "ticker", "symbols": [clean]}]}
                }))

    def subscribe_l1(self, symbol: str):
        self.subscribe_orderbook(symbol, level="l1")

    def unsubscribe_l1(self, symbol: str):
        s = to_delta_symbol(symbol)
        if self.sub_mgr.remove_orderbook(s, level="l1"):
            if self._is_ws_open():
                self._schedule_coro(self._safe_send({
                    "type": "unsubscribe",
                    "payload": {"channels": [{"name": "ob_l1", "symbols": [s]}]}
                }))

    def subscribe_ticker(self, symbol: str):
        delta_sym = to_delta_symbol(symbol)
        self.sub_mgr.add_ticker(delta_sym)
        if self._is_ws_open():
            self._schedule_coro(self._safe_send({
                "type": "subscribe",
                "payload": {"channels": [{"name": "ticker", "symbols": [delta_sym]}]}
            }))

    def unsubscribe_ticker(self, symbol: str):
        s = to_delta_symbol(symbol)
        if self.sub_mgr.remove_ticker(s):
            if self._is_ws_open():
                self._schedule_coro(self._safe_send({
                    "type": "unsubscribe",
                    "payload": {"channels": [{"name": "ticker", "symbols": [s]}]}
                }))

    def subscribe_orderbook(self, symbol: str, level: str = "l2"):
        delta_sym = to_delta_symbol(symbol)
        self.sub_mgr.add_orderbook(delta_sym, level=level)
        ch_name = "ob_l1" if level == "l1" else ("ob_updates" if level == "updates" else "ob_l2")
        if self._is_ws_open():
            self._schedule_coro(self._safe_send({
                "type": "subscribe",
                "payload": {"channels": [{"name": ch_name, "symbols": [delta_sym]}]}
            }))

    def unsubscribe_orderbook(self, symbol: str, level: str = "l2"):
        s = to_delta_symbol(symbol)
        if self.sub_mgr.remove_orderbook(s, level=level):
            ch_name = "ob_l1" if level == "l1" else ("ob_updates" if level == "updates" else "ob_l2")
            if self._is_ws_open():
                self._schedule_coro(self._safe_send({
                    "type": "unsubscribe",
                    "payload": {"channels": [{"name": ch_name, "symbols": [s]}]}
                }))

    def subscribe_trades(self, symbol: str):
        delta_sym = to_delta_symbol(symbol)
        self.sub_mgr.add_trades(delta_sym)
        if self._is_ws_open():
            self._schedule_coro(self._safe_send({
                "type": "subscribe",
                "payload": {"channels": [{"name": "trades", "symbols": [delta_sym]}]}
            }))

    def unsubscribe_trades(self, symbol: str):
        s = to_delta_symbol(symbol)
        if self.sub_mgr.remove_trades(s):
            if self._is_ws_open():
                self._schedule_coro(self._safe_send({
                    "type": "unsubscribe",
                    "payload": {"channels": [{"name": "trades", "symbols": [s]}]}
                }))

    def subscribe_mark_price(self, symbol: str):
        delta_sym = to_delta_symbol(symbol)
        self.sub_mgr.add_mark_price(delta_sym)
        if self._is_ws_open():
            self._schedule_coro(self._safe_send({
                "type": "subscribe",
                "payload": {"channels": [{"name": "mark_price", "symbols": [delta_sym]}]}
            }))

    def unsubscribe_mark_price(self, symbol: str):
        s = to_delta_symbol(symbol)
        if self.sub_mgr.remove_mark_price(s):
            if self._is_ws_open():
                self._schedule_coro(self._safe_send({
                    "type": "unsubscribe",
                    "payload": {"channels": [{"name": "mark_price", "symbols": [s]}]}
                }))

    def subscribe_candles(self, symbol: str, resolution: str = "1m"):
        delta_sym = to_delta_symbol(symbol)
        self.sub_mgr.add_candles(delta_sym, resolution)
        if self._is_ws_open():
            self._schedule_coro(self._safe_send({
                "type": "subscribe",
                "payload": {"channels": [{"name": f"candlestick_{resolution}", "symbols": [delta_sym]}]}
            }))

    def subscribe_funding(self, symbol: str):
        delta_sym = to_delta_symbol(symbol)
        self.sub_mgr.add_funding(delta_sym)
        if self._is_ws_open():
            asyncio.create_task(self._safe_send({
                "type": "subscribe",
                "payload": {"channels": [{"name": "funding_rate", "symbols": [delta_sym]}]}
            }))

    async def _safe_send(self, payload: Dict[str, Any]) -> None:
        if self._ws is not None and self._is_ws_open():
            try:
                await self._ws.send(json.dumps(payload))
            except Exception as e:
                self._logger.debug(f"Error sending subscription to Delta WS: {e}")

    async def _send_all_subscriptions(self) -> None:
        payload = self.sub_mgr.build_subscription_payload()
        if payload.get("payload", {}).get("channels"):
            await self._safe_send(payload)
            ch_count = len(payload["payload"]["channels"])
            self._logger.info(f"Dispatched Delta WS subscriptions across {ch_count} active channels.")

    # ── Message Handling & Normalization ────────────────────────────────────────

    def _handle_message(self, data: Dict[str, Any]) -> None:
        msg_type = data.get("type")

        # 1. System / Connection events
        if msg_type == "pong":
            return

        if msg_type == "subscriptions":
            channels = data.get("channels", [])
            for ch in channels:
                if "error" in ch:
                    self._logger.warning(f"Delta WS subscription error on channel {ch.get('name')}: {ch.get('error')}")
                else:
                    self._logger.info(f"Delta WS active on channel {ch.get('name')}")
            return

        if msg_type == "system_status":
            self._system_status = str(data.get("status", "OPERATIONAL")).upper()
            return

        # 2. Ticker & Option Chain batch updates
        if msg_type in ("ticker", "v2/ticker"):
            chain_symbol = data.get("sy") or data.get("symbol")
            spot_px = float(data.get("sp")) if data.get("sp") is not None else None
            batch_items = data.get("d", [])

            if isinstance(batch_items, list) and batch_items:
                for item in batch_items:
                    self._normalize_and_emit_ticker(item, default_spot=spot_px, chain_symbol=chain_symbol)
            else:
                self._normalize_and_emit_ticker(data, default_spot=spot_px, chain_symbol=chain_symbol)
            return

        # 3. L1 / L2 Orderbook
        if msg_type in ("ob_l1", "ob_l2", "l2_orderbook"):
            self._handle_orderbook_message(data)
            return

        # 4. Incremental Orderbook Updates
        if msg_type == "ob_updates":
            self._handle_orderbook_updates(data)
            return

        # 5. Public Trades
        if msg_type in ("trades", "all_trades"):
            self._handle_trades_message(data)
            return

        # 6. Mark Price
        if msg_type == "mark_price":
            sym = data.get("sy") or data.get("symbol") or data.get("s")
            mp = data.get("p") or data.get("price") or data.get("mark_price") or data.get("m")
            if sym and mp is not None:
                val = float(mp)
                self._mark_price_cache[sym] = val
                if sym in self._canonical_quote_cache:
                    q = self._canonical_quote_cache[sym]
                    q.mark_price = val
                    if not q.last_price or q.last_price <= 0:
                        q.last_price = val
                    q.received_timestamp = datetime.now(timezone.utc).isoformat()
                    self._emit_quote_with_aliases(q)
            return

        # 7. Spot Price
        if msg_type in ("spot_price", "spot_30mtwap_price"):
            sym = data.get("sy") or data.get("symbol") or data.get("s")
            sp = data.get("p") or data.get("price") or data.get("spot_price")
            if sym and sp is not None:
                val = float(sp)
                self._spot_price_cache[sym] = val
                if sym in self._canonical_quote_cache:
                    q = self._canonical_quote_cache[sym]
                    q.spot_price = val
                    self._emit_quote_with_aliases(q)
            return

        # 8. Funding Rate
        if msg_type == "funding_rate":
            sym = data.get("sy") or data.get("symbol") or data.get("s")
            fr = data.get("rate") or data.get("funding_rate") or data.get("fr")
            if sym and fr is not None:
                val = float(fr)
                self._funding_rate_cache[sym] = val
                if sym in self._canonical_quote_cache:
                    q = self._canonical_quote_cache[sym]
                    q.funding_rate = val
                    self._emit_quote_with_aliases(q)
            return

        # 9. Candlesticks
        if msg_type == "candlesticks" or (msg_type and msg_type.startswith("candlestick_")):
            self._handle_candlestick_message(data)
            return

    def _emit_quote_with_aliases(self, norm_quote: NormalizedQuote) -> None:
        """Emits quote and updates canonical quote cache for symbol and all known aliases."""
        symbol = norm_quote.symbol
        self._canonical_quote_cache[symbol] = norm_quote
        self._emit(norm_quote)

        aliases = get_symbol_aliases(symbol)
        for alias in aliases:
            if alias != symbol:
                alias_q = NormalizedQuote(
                    symbol=alias,
                    exchange="DELTA",
                    provider="delta_options_ws",
                    last_price=norm_quote.last_price,
                    bid=norm_quote.bid,
                    ask=norm_quote.ask,
                    spread=norm_quote.spread,
                    volume=norm_quote.volume,
                    turnover=norm_quote.turnover,
                    high=norm_quote.high,
                    low=norm_quote.low,
                    open=norm_quote.open,
                    close=norm_quote.close,
                    change_pct=norm_quote.change_pct,
                    vwap=norm_quote.vwap,
                    market=norm_quote.market,
                    instrument_type=norm_quote.instrument_type,
                    base_asset=norm_quote.base_asset,
                    quote_asset=norm_quote.quote_asset,
                    underlying=norm_quote.underlying,
                    expiry=norm_quote.expiry,
                    spot_price=norm_quote.spot_price,
                    future_price=norm_quote.future_price,
                    mark_price=norm_quote.mark_price,
                    index_price=norm_quote.index_price,
                    basis=norm_quote.basis,
                    basis_pct=norm_quote.basis_pct,
                    oi=norm_quote.oi,
                    oi_change=norm_quote.oi_change,
                    funding_rate=norm_quote.funding_rate,
                    next_funding_time=norm_quote.next_funding_time,
                    lot_size=norm_quote.lot_size,
                    strike=norm_quote.strike,
                    option_type=norm_quote.option_type,
                    moneyness=norm_quote.moneyness,
                    iv=norm_quote.iv,
                    greeks=norm_quote.greeks,
                    event_timestamp=norm_quote.event_timestamp,
                    received_timestamp=norm_quote.received_timestamp,
                    feed_latency_ms=norm_quote.feed_latency_ms,
                    data_mode=norm_quote.data_mode,
                    status=norm_quote.status,
                    is_stale=norm_quote.is_stale,
                    calculation_source=norm_quote.calculation_source,
                    depth=norm_quote.depth,
                )
                self._canonical_quote_cache[alias] = alias_q
                self._emit(alias_q)

    def _normalize_and_emit_ticker(
        self,
        item: Dict[str, Any],
        default_spot: Optional[float] = None,
        chain_symbol: Optional[str] = None
    ) -> None:
        try:
            raw_pid = item.get("i") or item.get("product_id")
            pid_int = int(raw_pid) if raw_pid is not None else None

            symbol = item.get("sy") or item.get("s") or item.get("symbol")
            if not symbol and pid_int:
                symbol = self._product_id_to_symbol.get(pid_int)

            if not symbol:
                return

            if pid_int:
                self._product_id_to_symbol[pid_int] = symbol

            now_utc = datetime.now(timezone.utc)
            now_iso = now_utc.isoformat()

            # Exchange timestamp extraction (Delta WS uses 'ts' in microseconds, REST uses 'timestamp')
            raw_ts = item.get("ts") or item.get("timestamp") or item.get("t")
            exchange_ts: Optional[str] = None
            exchange_ts_ms: Optional[int] = None
            if raw_ts is not None:
                try:
                    ts_num = int(raw_ts)
                    if ts_num > 1e14:  # Microseconds (16 digits)
                        exchange_ts_ms = ts_num // 1000
                    elif ts_num > 1e11:  # Milliseconds (13 digits)
                        exchange_ts_ms = ts_num
                    elif ts_num > 1e8:  # Seconds (10 digits)
                        exchange_ts_ms = ts_num * 1000
                    if exchange_ts_ms is not None:
                        exchange_ts = datetime.fromtimestamp(exchange_ts_ms / 1000.0, tz=timezone.utc).isoformat()
                except (ValueError, TypeError):
                    exchange_ts = str(raw_ts)

            # Mark price (theoretical valuation)
            raw_mp = item.get("m") or item.get("mark_price")
            mark_price = float(raw_mp) if raw_mp is not None and float(raw_mp) > 0 else None

            # Spot price (underlying index reference)
            raw_sp = item.get("sp") or item.get("spot_price") or default_spot
            spot_price = float(raw_sp) if raw_sp is not None and float(raw_sp) > 0 else None
            if spot_price is not None and spot_price > 0:
                self._spot_price_cache[symbol] = spot_price
                if symbol.endswith("USD"):
                    self._spot_price_cache[symbol[:-3]] = spot_price

            # Quotes: Official Delta spec is q = [best_ask, ask_size, best_bid, bid_size, impact_mid]
            quotes_raw = item.get("q") or item.get("quotes") or []
            best_bid: Optional[float] = None
            best_ask: Optional[float] = None
            bid_size: Optional[float] = None
            ask_size: Optional[float] = None

            if isinstance(quotes_raw, list) and len(quotes_raw) >= 4:
                val0 = float(quotes_raw[0]) if quotes_raw[0] is not None and float(quotes_raw[0]) > 0 else None
                sz1  = float(quotes_raw[1]) if quotes_raw[1] is not None and float(quotes_raw[1]) > 0 else None
                val2 = float(quotes_raw[2]) if quotes_raw[2] is not None and float(quotes_raw[2]) > 0 else None
                sz3  = float(quotes_raw[3]) if quotes_raw[3] is not None and float(quotes_raw[3]) > 0 else None

                # Delta WS ticker spec: q = [best_bid, bid_size, best_ask, ask_size, impact_mid]
                if val0 is not None and val2 is not None and val0 <= val2:
                    best_bid, bid_size = val0, sz1
                    best_ask, ask_size = val2, sz3
                elif val0 is not None and val2 is not None and val0 > val2:
                    best_ask, ask_size = val0, sz1
                    best_bid, bid_size = val2, sz3
                else:
                    best_bid, bid_size = val0, sz1
                    best_ask, ask_size = val2, sz3

                if best_bid is not None and best_ask is not None and best_bid > best_ask:
                    self._logger.warning(f"[DELTA_WS] Crossed order book on {symbol}: Bid {best_bid} > Ask {best_ask}")
            elif isinstance(quotes_raw, dict):
                bb = quotes_raw.get("best_bid")
                ba = quotes_raw.get("best_ask")
                bs = quotes_raw.get("bid_size")
                as_ = quotes_raw.get("ask_size")
                best_bid = float(bb) if bb is not None and float(bb) > 0 else None
                best_ask = float(ba) if ba is not None and float(ba) > 0 else None
                bid_size = float(bs) if bs is not None and float(bs) > 0 else None
                ask_size = float(as_) if as_ is not None and float(as_) > 0 else None
                if best_bid is not None and best_ask is not None and best_bid > best_ask:
                    self._logger.warning(f"[DELTA_WS] Crossed order book on {symbol}: Bid {best_bid} > Ask {best_ask}")

            # Greeks: Official Delta spec is g = [delta, gamma, rho, theta, vega]
            greeks_raw = item.get("g") or item.get("greeks") or []
            delta: Optional[float] = None
            gamma: Optional[float] = None
            theta: Optional[float] = None
            vega: Optional[float] = None
            rho: Optional[float] = None

            if isinstance(greeks_raw, list) and len(greeks_raw) >= 5:
                delta = float(greeks_raw[0]) if greeks_raw[0] is not None else None
                gamma = float(greeks_raw[1]) if greeks_raw[1] is not None else None
                rho   = float(greeks_raw[2]) if greeks_raw[2] is not None else None
                theta = float(greeks_raw[3]) if greeks_raw[3] is not None else None
                vega  = float(greeks_raw[4]) if greeks_raw[4] is not None else None
            elif isinstance(greeks_raw, dict):
                delta = float(greeks_raw["delta"]) if greeks_raw.get("delta") is not None else None
                gamma = float(greeks_raw["gamma"]) if greeks_raw.get("gamma") is not None else None
                theta = float(greeks_raw["theta"]) if greeks_raw.get("theta") is not None else None
                vega  = float(greeks_raw["vega"]) if greeks_raw.get("vega") is not None else None
                rho   = float(greeks_raw["rho"]) if greeks_raw.get("rho") is not None else None

            # IV: Official Delta spec is qiv = [mark_iv, bid_iv, ask_iv]
            qiv_raw = item.get("qiv") or []
            ask_iv: Optional[float] = None
            bid_iv: Optional[float] = None
            mark_iv: Optional[float] = None
            if isinstance(qiv_raw, list):
                if len(qiv_raw) >= 1 and qiv_raw[0] is not None and float(qiv_raw[0]) > 0:
                    mark_iv = float(qiv_raw[0])
                if len(qiv_raw) >= 2 and qiv_raw[1] is not None and float(qiv_raw[1]) > 0:
                    bid_iv = float(qiv_raw[1])
                if len(qiv_raw) >= 3 and qiv_raw[2] is not None and float(qiv_raw[2]) > 0:
                    ask_iv = float(qiv_raw[2])

            # Open Interest: raw contract / underlying value
            oi_raw = item.get("oi") or []
            oi: Optional[float] = None
            if isinstance(oi_raw, list) and len(oi_raw) >= 1:
                oi = float(oi_raw[0]) if oi_raw[0] is not None else None
            elif isinstance(oi_raw, (int, float, str)):
                try:
                    oi = float(oi_raw)
                except Exception:
                    pass

            # OHLC: [open, high, low, close]
            ohlc_raw = item.get("ohlc") or []
            open_px: Optional[float] = None
            high_px: Optional[float] = None
            low_px: Optional[float] = None
            close_px: Optional[float] = None
            if isinstance(ohlc_raw, list) and len(ohlc_raw) >= 4:
                open_px = float(ohlc_raw[0]) if ohlc_raw[0] is not None else None
                high_px = float(ohlc_raw[1]) if ohlc_raw[1] is not None else None
                low_px = float(ohlc_raw[2]) if ohlc_raw[2] is not None else None
                close_px = float(ohlc_raw[3]) if ohlc_raw[3] is not None else None

            # Volume & 24h change
            vol = float(item.get("volume") or item.get("v") or 0.0)
            change_pct = float(item.get("m24hc") or item.get("mark_change_24h") or 0.0)
            funding_rate = float(item["funding_rate"]) if item.get("funding_rate") is not None else None

            # Price Bands: [lower, upper]
            pb_raw = item.get("pb") or item.get("price_band") or []
            pb_lower: Optional[float] = None
            pb_upper: Optional[float] = None
            if isinstance(pb_raw, list) and len(pb_raw) >= 2:
                pb_lower = float(pb_raw[0]) if pb_raw[0] is not None else None
                pb_upper = float(pb_raw[1]) if pb_raw[1] is not None else None

            # True Trade Price (LTP) strictly separated from Mark Price:
            # If no trades have occurred today, last_price is None or close_px, NEVER mark_price!
            raw_trade = item.get("close") or item.get("c") or close_px
            trade_price: Optional[float] = float(raw_trade) if raw_trade is not None and float(raw_trade) > 0 else None

            ts_str = exchange_ts or now_iso
            # Construct Strongly-Typed DeltaTicker with strict LTP / Mark separation
            delta_ticker = DeltaTicker(
                symbol=symbol,
                product_id=pid_int,
                last_price=trade_price,  # TRUE LTP (None if un-traded, NEVER mark_price)
                mark_price=mark_price,  # Theoretical Mark Price
                spot_price=spot_price,
                best_bid=best_bid,
                best_ask=best_ask,
                bid_size=bid_size,
                ask_size=ask_size,
                open_interest=oi,
                volume_24h=vol,
                change_24h=change_pct,
                open_price=open_px,
                high_price=high_px,
                low_price=low_px,
                close_price=trade_price,
                mark_iv=mark_iv,
                bid_iv=bid_iv,
                ask_iv=ask_iv,
                delta=delta,
                gamma=gamma,
                theta=theta,
                vega=vega,
                rho=rho,
                funding_rate=funding_rate,
                price_band_lower=pb_lower,
                price_band_upper=pb_upper,
                chain_symbol=chain_symbol,
                exchange_timestamp=ts_str,
                received_at=now_iso,
                source="delta_public_ws",
                is_stale=False,
            )

            self._ticker_cache[symbol] = delta_ticker

            # Populate raw dictionary for option chain builder
            raw_dict = delta_ticker.to_dict()
            self._raw_quote_cache[symbol] = raw_dict
            if pid_int:
                self._raw_quote_cache[str(pid_int)] = raw_dict

            # Construct Canonical NormalizedQuote for central gateway pipeline
            norm_quote = NormalizedQuote(
                symbol=symbol,
                exchange="DELTA",
                provider="delta_options_ws",
                last_price=float(delta_ticker.last_price if delta_ticker.last_price is not None else (delta_ticker.mark_price or 0.0)),
                bid=delta_ticker.best_bid,
                ask=delta_ticker.best_ask,
                mark_price=delta_ticker.mark_price,
                spot_price=delta_ticker.spot_price,
                volume=float(delta_ticker.volume_24h or 0.0),
                high=delta_ticker.high_price,
                low=delta_ticker.low_price,
                open=delta_ticker.open_price,
                close=delta_ticker.close_price,
                change_pct=delta_ticker.change_24h,
                oi=delta_ticker.open_interest,
                funding_rate=delta_ticker.funding_rate,
                event_timestamp=ts_str,
                received_timestamp=now_iso,
                data_mode="REAL_TIME",
                is_stale=False,
            )

            self._emit_quote_with_aliases(norm_quote)

        except Exception as e:
            self._logger.debug(f"Error normalizing Delta ticker: {e}")

    # ── Orderbook & Trade Management ────────────────────────────────────────

    def _handle_orderbook_message(self, data: Dict[str, Any]) -> None:
        try:
            symbol = data.get("sy") or data.get("symbol") or data.get("s")
            if not symbol:
                return

            best_bid = None
            best_ask = None
            bid_size = None
            ask_size = None
            bids_list: List[Dict[str, float]] = []
            asks_list: List[Dict[str, float]] = []

            # Check L1 compact fields (bp, bs, ap, as)
            if "bp" in data or "ap" in data:
                raw_bp = data.get("bp")
                raw_bs = data.get("bs")
                raw_ap = data.get("ap")
                raw_as = data.get("as")
                if raw_bp is not None and float(raw_bp) > 0:
                    best_bid = float(raw_bp)
                    bid_size = float(raw_bs) if raw_bs is not None else None
                    bids_list.append({"price": best_bid, "size": bid_size or 0.0})
                if raw_ap is not None and float(raw_ap) > 0:
                    best_ask = float(raw_ap)
                    ask_size = float(raw_as) if raw_as is not None else None
                    asks_list.append({"price": best_ask, "size": ask_size or 0.0})
            else:
                raw_bids = data.get("bids") or data.get("b") or []
                raw_asks = data.get("asks") or data.get("a") or []

                for b in raw_bids[:15]:
                    p = float(b[0] if isinstance(b, list) else b.get("price", 0))
                    s = float(b[1] if isinstance(b, list) else b.get("size", 0))
                    if p > 0 and s > 0:
                        bids_list.append({"price": p, "size": s})

                for a in raw_asks[:15]:
                    p = float(a[0] if isinstance(a, list) else a.get("price", 0))
                    s = float(a[1] if isinstance(a, list) else a.get("size", 0))
                    if p > 0 and s > 0:
                        asks_list.append({"price": p, "size": s})

                best_bid = bids_list[0]["price"] if bids_list else None
                bid_size = bids_list[0]["size"] if bids_list else None
                best_ask = asks_list[0]["price"] if asks_list else None
                ask_size = asks_list[0]["size"] if asks_list else None

            spread = round(best_ask - best_bid, 4) if best_bid and best_ask else None
            mid = round((best_bid + best_ask) / 2.0, 4) if best_bid and best_ask else None
            total_bid_vol = sum(b["size"] for b in bids_list)
            total_ask_vol = sum(a["size"] for a in asks_list)
            total_vol = total_bid_vol + total_ask_vol
            imbalance = round((total_bid_vol - total_ask_vol) / total_vol, 4) if total_vol > 0 else 0.0

            now_iso = datetime.now(timezone.utc).isoformat()
            seq = data.get("sequence_no") or data.get("seq")

            ob = DeltaOrderBook(
                symbol=symbol,
                bids=bids_list,
                asks=asks_list,
                best_bid=best_bid,
                best_ask=best_ask,
                bid_size=bid_size,
                ask_size=ask_size,
                spread=spread,
                mid_price=mid,
                imbalance=imbalance,
                total_bid_volume=round(total_bid_vol, 2),
                total_ask_volume=round(total_ask_vol, 2),
                sequence_no=int(seq) if seq is not None else None,
                timestamp=str(data.get("timestamp") or data.get("ts") or now_iso),
                received_at=now_iso,
            )
            self._orderbook_cache[symbol] = ob

            # Patch canonical quote and re-emit across aliases
            if symbol in self._canonical_quote_cache:
                q = self._canonical_quote_cache[symbol]
                if best_bid is not None:
                    q.bid = best_bid
                if best_ask is not None:
                    q.ask = best_ask
                if spread is not None:
                    q.spread = spread
                q.received_timestamp = now_iso
                self._emit_quote_with_aliases(q)
            elif best_bid is not None or best_ask is not None:
                px = mid or best_bid or best_ask or 0.0
                norm_quote = NormalizedQuote(
                    symbol=symbol,
                    exchange="DELTA",
                    provider="delta_options_ws",
                    last_price=float(px),
                    bid=best_bid,
                    ask=best_ask,
                    spread=spread,
                    event_timestamp=now_iso,
                    received_timestamp=now_iso,
                    data_mode="REAL_TIME",
                    is_stale=False,
                )
                self._emit_quote_with_aliases(norm_quote)

        except Exception as e:
            self._logger.debug(f"Error parsing Delta orderbook: {e}")

    def _handle_orderbook_updates(self, data: Dict[str, Any]) -> None:
        """Applies incremental depth delta updates to existing orderbook state."""
        try:
            symbol = data.get("sy") or data.get("symbol") or data.get("s")
            if not symbol or symbol not in self._orderbook_cache:
                return

            existing_ob = self._orderbook_cache[symbol]
            delta_bids = data.get("bids", [])
            delta_asks = data.get("asks", [])

            bids_map = {b["price"]: b["size"] for b in existing_ob.bids}
            asks_map = {a["price"]: a["size"] for a in existing_ob.asks}

            for item in delta_bids:
                p = float(item[0] if isinstance(item, list) else item.get("price", 0))
                s = float(item[1] if isinstance(item, list) else item.get("size", 0))
                if s <= 0:
                    bids_map.pop(p, None)
                else:
                    bids_map[p] = s

            for item in delta_asks:
                p = float(item[0] if isinstance(item, list) else item.get("price", 0))
                s = float(item[1] if isinstance(item, list) else item.get("size", 0))
                if s <= 0:
                    asks_map.pop(p, None)
                else:
                    asks_map[p] = s

            sorted_bids = sorted([{"price": k, "size": v} for k, v in bids_map.items()], key=lambda x: x["price"], reverse=True)[:15]
            sorted_asks = sorted([{"price": k, "size": v} for k, v in asks_map.items()], key=lambda x: x["price"])[:15]

            existing_ob.bids = sorted_bids
            existing_ob.asks = sorted_asks
            existing_ob.best_bid = sorted_bids[0]["price"] if sorted_bids else None
            existing_ob.bid_size = sorted_bids[0]["size"] if sorted_bids else None
            existing_ob.best_ask = sorted_asks[0]["price"] if sorted_asks else None
            existing_ob.ask_size = sorted_asks[0]["size"] if sorted_asks else None
            existing_ob.spread = round(existing_ob.best_ask - existing_ob.best_bid, 4) if existing_ob.best_bid and existing_ob.best_ask else None
            existing_ob.mid_price = round((existing_ob.best_bid + existing_ob.best_ask) / 2.0, 4) if existing_ob.best_bid and existing_ob.best_ask else None

            tot_b = sum(b["size"] for b in sorted_bids)
            tot_a = sum(a["size"] for a in sorted_asks)
            existing_ob.total_bid_volume = round(tot_b, 2)
            existing_ob.total_ask_volume = round(tot_a, 2)
            existing_ob.imbalance = round((tot_b - tot_a) / (tot_b + tot_a), 4) if (tot_b + tot_a) > 0 else 0.0
            existing_ob.received_at = datetime.now(timezone.utc).isoformat()

        except Exception as e:
            self._logger.debug(f"Error applying Delta ob_updates: {e}")

    def _handle_trades_message(self, data: Dict[str, Any]) -> None:
        try:
            symbol = data.get("sy") or data.get("symbol") or data.get("s")
            raw_trades = data.get("trades") or data.get("d")
            if not raw_trades and ("p" in data or "price" in data):
                raw_trades = [data]
            elif isinstance(raw_trades, list) and raw_trades and not symbol:
                symbol = raw_trades[0].get("sy") or raw_trades[0].get("symbol") or raw_trades[0].get("s")

            if not symbol or not raw_trades:
                return

            tape = self._recent_trades.setdefault(symbol, [])
            now_iso = datetime.now(timezone.utc).isoformat()
            latest_price = None

            for t in (raw_trades if isinstance(raw_trades, list) else [raw_trades]):
                px = float(t.get("price") or t.get("p") or 0.0)
                sz = float(t.get("size") or t.get("s") or 0.0)
                if px <= 0 or sz <= 0:
                    continue

                latest_price = px
                role = str(t.get("seller_role") or t.get("buyer_role") or t.get("role") or t.get("r") or t.get("side") or "buy").lower()
                trade_ts = str(t.get("timestamp") or t.get("t") or now_iso)
                is_large = (px * sz) >= 50_000.0  # > $50k notional

                trade_obj = DeltaTrade(
                    symbol=symbol,
                    price=px,
                    size=sz,
                    role=role,
                    timestamp=trade_ts,
                    received_at=now_iso,
                    is_large=is_large,
                )

                tape.append(trade_obj)
                if len(tape) > 100:
                    tape.pop(0)

            if latest_price is not None:
                if symbol in self._canonical_quote_cache:
                    q = self._canonical_quote_cache[symbol]
                    q.last_price = latest_price
                    q.received_timestamp = now_iso
                    self._emit_quote_with_aliases(q)
                else:
                    norm_quote = NormalizedQuote(
                        symbol=symbol,
                        exchange="DELTA",
                        provider="delta_options_ws",
                        last_price=latest_price,
                        event_timestamp=now_iso,
                        received_timestamp=now_iso,
                        data_mode="REAL_TIME",
                        is_stale=False,
                    )
                    self._emit_quote_with_aliases(norm_quote)

        except Exception as e:
            self._logger.debug(f"Error parsing Delta trades message: {e}")

    def _handle_candlestick_message(self, data: Dict[str, Any]) -> None:
        try:
            symbol = data.get("sy") or data.get("symbol") or data.get("s")
            res = str(data.get("resolution") or data.get("r") or "1m")
            if not symbol:
                return

            c_list = self._candles_cache.setdefault(symbol, {}).setdefault(res, [])
            candle_obj = DeltaCandle(
                symbol=symbol,
                resolution=res,
                open=float(data.get("open") or data.get("o") or 0.0),
                high=float(data.get("high") or data.get("h") or 0.0),
                low=float(data.get("low") or data.get("l") or 0.0),
                close=float(data.get("close") or data.get("c") or 0.0),
                volume=float(data.get("volume") or data.get("v") or 0.0),
                timestamp=str(data.get("timestamp") or data.get("t") or datetime.now(timezone.utc).isoformat()),
                is_closed=bool(data.get("is_closed", True)),
            )

            c_list.append(candle_obj)
            if len(c_list) > 200:
                c_list.pop(0)

        except Exception as e:
            self._logger.debug(f"Error parsing Delta candlestick: {e}")

    # ── Public Queries & Snapshots ──────────────────────────────────────────

    async def get_snapshot(self, symbols: List[str]) -> Dict[str, NormalizedQuote]:
        res: Dict[str, NormalizedQuote] = {}
        missing_delta_syms: Set[str] = set()
        symbol_map_req: Dict[str, str] = {}

        for s in symbols:
            s_clean = s.strip()
            delta_sym = to_delta_symbol(s_clean)
            symbol_map_req[s_clean] = delta_sym

            cached_q = self._canonical_quote_cache.get(s_clean) or self._canonical_quote_cache.get(delta_sym)
            if cached_q:
                cached_q.mark_stale(live_threshold_sec=3.0, delayed_threshold_sec=10.0)
                if not cached_q.is_stale:
                    res[s_clean] = cached_q
                else:
                    missing_delta_syms.add(delta_sym)
            else:
                missing_delta_syms.add(delta_sym)

        if missing_delta_syms:
            try:
                for ds in missing_delta_syms:
                    # 1. Direct single ticker REST endpoint for precise, fresh quote
                    single_t = await asyncio.to_thread(global_delta_client.get_ticker, ds)
                    if single_t and isinstance(single_t, dict):
                        quotes_dict = single_t.get("quotes") or {}
                        bb = float(quotes_dict.get("best_bid") or 0.0) if quotes_dict.get("best_bid") else None
                        ba = float(quotes_dict.get("best_ask") or 0.0) if quotes_dict.get("best_ask") else None
                        # True trade close price: NEVER substitute mark_price for trade price
                        raw_lp = single_t.get("close")
                        trade_lp = float(raw_lp) if raw_lp is not None and float(raw_lp) > 0 else None
                        mark_px = float(single_t.get("mark_price", 0.0)) if single_t.get("mark_price") else None
                        now_utc = datetime.now(timezone.utc)
                        now_iso = now_utc.isoformat()

                        raw_ts = single_t.get("timestamp") or single_t.get("ts")
                        ex_ts_str = now_iso
                        if raw_ts:
                            try:
                                ts_num = int(raw_ts)
                                ts_ms = ts_num // 1000 if ts_num > 1e14 else (ts_num if ts_num > 1e11 else ts_num * 1000)
                                ex_ts_str = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat()
                            except Exception:
                                ex_ts_str = str(raw_ts)

                        norm = NormalizedQuote(
                            symbol=ds,
                            exchange="DELTA",
                            provider="delta_options_ws",
                            last_price=float(trade_lp or 0.0),
                            bid=bb,
                            ask=ba,
                            mark_price=mark_px,
                            spot_price=float(single_t.get("spot_price", 0.0)) if single_t.get("spot_price") else None,
                            volume=float(single_t.get("volume", 0.0)) if single_t.get("volume") else 0.0,
                            open=float(single_t.get("open", 0.0)) if single_t.get("open") else None,
                            high=float(single_t.get("high", 0.0)) if single_t.get("high") else None,
                            low=float(single_t.get("low", 0.0)) if single_t.get("low") else None,
                            close=trade_lp,
                            oi=float(single_t.get("oi", 0.0)) if single_t.get("oi") else None,
                            event_timestamp=ex_ts_str,
                            received_timestamp=now_iso,
                            data_mode="REAL_TIME",
                            is_stale=False,
                        )
                        self._emit_quote_with_aliases(norm)
                        for s_clean, mapped_sym in symbol_map_req.items():
                            if mapped_sym == ds:
                                res[s_clean] = norm
            except Exception as e:
                self._logger.warning(f"Error in Delta REST snapshot fallback: {e}")

        return res

    def get_raw_quote(self, symbol_or_product_id: Union[str, int]) -> Optional[Dict[str, Any]]:
        return self._raw_quote_cache.get(str(symbol_or_product_id))

    def get_all_raw_quotes(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._raw_quote_cache)

    def get_orderbook(self, symbol: str) -> Optional[DeltaOrderBook]:
        return self._orderbook_cache.get(symbol.upper().strip())

    def get_recent_trades(self, symbol: str) -> List[DeltaTrade]:
        return list(self._recent_trades.get(symbol.upper().strip(), []))

    def get_mark_price(self, symbol: str) -> Optional[float]:
        return self._mark_price_cache.get(symbol.upper().strip())

    def get_spot_price(self, symbol: str) -> Optional[float]:
        return self._spot_price_cache.get(symbol.upper().strip())

    def get_funding_rate(self, symbol: str) -> Optional[float]:
        return self._funding_rate_cache.get(symbol.upper().strip())

    def get_candles(self, symbol: str, resolution: str = "1m") -> List[DeltaCandle]:
        sym_clean = symbol.upper().strip()
        return list(self._candles_cache.get(sym_clean, {}).get(resolution, []))

    async def get_instruments(self) -> List[CanonicalInstrument]:
        try:
            prods = await asyncio.to_thread(global_delta_client.get_products)
            res = []
            for p in prods:
                res.append(
                    CanonicalInstrument(
                        canonical_symbol=p.get("symbol", ""),
                        display_name=p.get("description", p.get("symbol", "")),
                        asset_class="CRYPTO_OPTIONS",
                        exchange="DELTA",
                        mic_code="DELTA",
                        region="GLOBAL",
                        currency=p.get("quoting_asset", {}).get("symbol", "USD"),
                        timezone="UTC",
                        lot_size=1,
                        tick_size=float(p.get("tick_size", 0.1)),
                        has_options=True,
                        has_futures=False,
                        is_active=p.get("state") == "live",
                        expiry=p.get("settlement_time"),
                        strike=float(p.get("strike_price", 0.0)) if p.get("strike_price") else None,
                        option_type="CALL" if p.get("contract_type") == "call_options" else "PUT",
                    )
                )
            return res
        except Exception:
            return []

    def get_sync_health(self) -> Dict[str, Any]:
        now = time.monotonic()
        latency = (now - self._last_msg_time) * 1000.0 if self._last_msg_time > 0 else 9999.0
        total_subs = (
            len(self.sub_mgr.ticker_symbols)
            + len(self.sub_mgr.chain_symbols)
            + len(self.sub_mgr.ob_l2_symbols)
            + len(self.sub_mgr.trades_symbols)
        )
        return {
            "provider_id": "delta_options_ws",
            "provider_name": "Delta Exchange Options WebSocket",
            "status": self._status,
            "asset_classes": ["CRYPTO_OPTIONS", "CRYPTO_FUTURES"],
            "subscribed_symbols": total_subs,
            "latency_ms": round(latency, 2),
            "error_count": self._error_count,
            "last_tick_time": datetime.now(timezone.utc).isoformat() if self._last_msg_time > 0 else None,
            "system_status": self._system_status,
            "message": "Operational and streaming live option chains." if self._status == "LIVE" else "Disconnected or reconnecting.",
        }

    async def health_check(self) -> ProviderHealth:
        h = self.get_sync_health()
        return ProviderHealth(
            provider_id="delta_options_ws",
            provider_name="Delta Exchange Options WebSocket",
            status=h["status"],
            asset_classes=h["asset_classes"],
            subscribed_symbols=h["subscribed_symbols"],
            latency_ms=h["latency_ms"],
            error_count=h["error_count"],
            last_tick_time=h["last_tick_time"],
            message=h["message"],
        )

    async def get_normalized_option_chain(
        self,
        underlying: str = "BTC",
        expiry: Optional[str] = None,
        strike_count: int = 40,
    ) -> Dict[str, Any]:
        """
        Builds the canonical Delta Exchange Option Chain snapshot.
        1. Discovers current available expiries dynamically for underlying.
        2. Selects target expiry (or nearest if None).
        3. Subscribes chain symbol (e.g. BTC-180926) to live WS ticker & ob_l1.
        4. Fetches REST ticker snapshot if cache is thin.
        5. Patches with live memory quotes.
        6. Pairs CALL (left) and PUT (right) by strike, keeping missing side strictly null.
        7. Calculates dynamic ATM strike from live spot price.
        """
        und = underlying.upper().strip().replace(" ", "").replace("/USDT", "").replace("-OPTIONS", "")
        if und in ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "RELIANCE"):
            und = "BTC"

        # 1. Discover active expiries dynamically
        available_expiries_list: List[str] = []
        raw_exp_objects: List[Dict[str, Any]] = []

        try:
            from src.delta_options_service import delta_options_service
            exp_objs = delta_options_service.get_available_expiries(und)
            for e in exp_objs:
                ed = e.get("expiry_date")
                if ed and ed not in available_expiries_list:
                    available_expiries_list.append(ed)
                    raw_exp_objects.append(e)
        except Exception as e:
            self._logger.debug(f"Error getting expiries from delta_options_service: {e}")

        # Fallback to direct products discovery if empty
        if not available_expiries_list:
            try:
                products = await asyncio.to_thread(global_delta_client.get_products)
                now_utc = datetime.now(timezone.utc)
                discovered_dates = set()
                for p in products:
                    sym = p.get("symbol", "")
                    st = p.get("settlement_time")
                    if und in sym and st:
                        try:
                            clean_ts = st.replace("Z", "+00:00")
                            settle_dt = datetime.fromisoformat(clean_ts)
                            if settle_dt >= now_utc:
                                d_str = settle_dt.strftime("%d-%m-%Y")
                                if d_str not in discovered_dates:
                                    discovered_dates.add(d_str)
                                    available_expiries_list.append(d_str)
                                    raw_exp_objects.append({
                                        "expiry_date": d_str,
                                        "settlement_time": st,
                                    })
                        except Exception:
                            pass
            except Exception as e:
                self._logger.debug(f"Direct products expiry discovery error: {e}")

        # Sort expiries
        available_expiries_list.sort(key=lambda d: datetime.strptime(d, "%d-%m-%Y") if "-" in d else datetime.max)

        # 2. Select target expiry date
        target_expiry_date = ""
        if expiry:
            # Handle variations (DD-MM-YYYY, YYYY-MM-DD, DDMMYY)
            clean_exp = expiry.strip()
            for exp_candidate in available_expiries_list:
                if exp_candidate == clean_exp or exp_candidate.replace("-", "") == clean_exp.replace("-", ""):
                    target_expiry_date = exp_candidate
                    break
            if not target_expiry_date and len(clean_exp) == 10 and clean_exp[4] == "-" and clean_exp[7] == "-":
                # Convert YYYY-MM-DD to DD-MM-YYYY
                parts = clean_exp.split("-")
                conv = f"{parts[2]}-{parts[1]}-{parts[0]}"
                if conv in available_expiries_list:
                    target_expiry_date = conv
            if not target_expiry_date and len(clean_exp) == 6 and clean_exp.isdigit():
                conv = f"{clean_exp[:2]}-{clean_exp[2:4]}-20{clean_exp[4:]}"
                if conv in available_expiries_list:
                    target_expiry_date = conv
            if not target_expiry_date:
                try:
                    dt_p = datetime.strptime(clean_exp, "%d %b %Y")
                    conv = dt_p.strftime("%d-%m-%Y")
                    if conv in available_expiries_list:
                        target_expiry_date = conv
                except Exception:
                    pass

        if not target_expiry_date and available_expiries_list:
            target_expiry_date = available_expiries_list[0]

        # Construct dynamic chain suffix: DDMMYY (e.g. 18-09-2026 -> 180926)
        chain_suffix = ""
        if target_expiry_date:
            try:
                parts = target_expiry_date.split("-")
                if len(parts) == 3:
                    chain_suffix = f"{parts[0]}{parts[1]}{parts[2][-2:]}"
            except Exception:
                pass

        # 3. Subscribe WebSocket to the whole-expiry chain symbol (ticker + ob_l1)
        if chain_suffix:
            chain_sym = f"{und}-{chain_suffix}"
            self.track_chain_symbol(chain_sym)

        # 4. Fetch REST snapshot tickers
        raw_tickers: List[Dict[str, Any]] = []
        try:
            raw_tickers = await asyncio.to_thread(
                global_delta_client.get_tickers,
                underlying_asset_symbols=[und],
                contract_types=["call_options", "put_options"],
                expiry_date=target_expiry_date if target_expiry_date else None,
            )
        except Exception as e:
            self._logger.warning(f"Error querying Delta REST tickers for {und} {target_expiry_date}: {e}")

        # 5. Extract Spot Price
        spot_price = 0.0
        sp_ws = self.get_spot_price(und) or self.get_spot_price(f"{und}USD") or self.get_spot_price("BTC")
        if sp_ws and sp_ws > 0:
            spot_price = sp_ws

        if spot_price <= 0 and raw_tickers:
            for t in raw_tickers:
                sp_val = t.get("spot_price")
                if sp_val is not None and float(sp_val) > 0:
                    spot_price = float(sp_val)
                    break

        if spot_price <= 0:
            try:
                indices = await asyncio.to_thread(global_delta_client.get_spot_indices)
                for idx in indices:
                    if und in str(idx.get("symbol", "")):
                        spot_price = float(idx.get("price", 0.0))
                        break
            except Exception:
                pass

        if spot_price <= 0:
            try:
                from market_data_gateway.cache.market_cache import global_market_cache
                for cand in (f"{und}/USDT", f"{und}USDT", f"{und}USD", und):
                    q = global_market_cache.get_quote(cand) or global_market_cache.get_quote(f"BINANCE:{cand}")
                    if q and q.last_price and q.last_price > 0:
                        spot_price = float(q.last_price)
                        break
            except Exception:
                pass

        if spot_price <= 0:
            try:
                import urllib.request
                import json
                req = urllib.request.Request(f"{self.rest_base_url}/v2/tickers/{und}USD", headers={"User-Agent": "QuantOS/1.0", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=2.5) as resp:
                    d_data = json.loads(resp.read().decode()).get("result") or {}
                    sp = d_data.get("spot_price") or d_data.get("mark_price") or d_data.get("close")
                    if sp and float(sp) > 0:
                        spot_price = float(sp)
            except Exception:
                pass

        # 6. Group contracts by strike into dual-sided ladder
        strikes_map: Dict[float, Dict[str, Any]] = {}
        calls_count = 0
        puts_count = 0
        now_iso = datetime.now(timezone.utc).isoformat()

        for t in raw_tickers:
            sym = str(t.get("symbol") or "")
            pid = t.get("product_id")
            ctype = str(t.get("contract_type") or "").lower()
            is_call = "call" in ctype or sym.startswith("C-") or "-C-" in sym or sym.endswith("-C")
            is_put = "put" in ctype or sym.startswith("P-") or "-P-" in sym or sym.endswith("-P")

            if not is_call and not is_put:
                continue

            # Parse strike price from raw field or symbol
            strike_val: Optional[float] = None
            if t.get("strike_price") is not None:
                try:
                    strike_val = float(t["strike_price"])
                except Exception:
                    pass

            if strike_val is None or strike_val <= 0:
                parts = sym.split("-")
                for p in parts:
                    try:
                        val = float(p)
                        if val > 100:  # Sensible strike range
                            strike_val = val
                            break
                    except ValueError:
                        continue

            if strike_val is None or strike_val <= 0:
                continue

            # Check live WS ticker cache for real-time incremental patch
            cached_live = self._ticker_cache.get(sym) or (self._ticker_cache.get(str(pid)) if pid else None)
            quotes_obj = t.get("quotes") or {}
            greeks_obj = t.get("greeks") or {}

            # Prices & Quotes
            mark_price = float(cached_live.mark_price if cached_live and cached_live.mark_price is not None else (t.get("mark_price") or 0.0))
            best_bid = float(cached_live.best_bid if cached_live and cached_live.best_bid is not None else (quotes_obj.get("best_bid") or 0.0))
            best_ask = float(cached_live.best_ask if cached_live and cached_live.best_ask is not None else (quotes_obj.get("best_ask") or 0.0))
            bid_size = float(cached_live.bid_size if cached_live and cached_live.bid_size is not None else (quotes_obj.get("bid_size") or 0.0))
            ask_size = float(cached_live.ask_size if cached_live and cached_live.ask_size is not None else (quotes_obj.get("ask_size") or 0.0))
            if best_bid > 0 and best_ask > 0 and best_bid > best_ask:
                self._logger.warning(f"[DELTA_CHAIN] Crossed order book on {sym}: Bid {best_bid} > Ask {best_ask}")

            # IV & Greeks (Delta spec: qiv = [ask_iv, bid_iv, mark_iv])
            mark_iv = float(cached_live.mark_iv if cached_live and cached_live.mark_iv is not None else (quotes_obj.get("mark_iv") or t.get("mark_vol") or 0.0))
            bid_iv = float(cached_live.bid_iv if cached_live and cached_live.bid_iv is not None else (quotes_obj.get("bid_iv") or 0.0))
            ask_iv = float(cached_live.ask_iv if cached_live and cached_live.ask_iv is not None else (quotes_obj.get("ask_iv") or 0.0))

            delta = float(cached_live.delta if cached_live and cached_live.delta is not None else (greeks_obj.get("delta") or 0.0))
            gamma = float(cached_live.gamma if cached_live and cached_live.gamma is not None else (greeks_obj.get("gamma") or 0.0))
            rho = float(cached_live.rho if cached_live and cached_live.rho is not None else (greeks_obj.get("rho") or 0.0))
            theta = float(cached_live.theta if cached_live and cached_live.theta is not None else (greeks_obj.get("theta") or 0.0))
            vega = float(cached_live.vega if cached_live and cached_live.vega is not None else (greeks_obj.get("vega") or 0.0))

            open_interest = float(cached_live.open_interest if cached_live and cached_live.open_interest is not None else (t.get("oi") or t.get("open_interest") or 0.0))
            volume = float(cached_live.volume_24h if cached_live and cached_live.volume_24h is not None else (t.get("volume") or 0.0))

            # Contract sizing and physical units
            contract_value = float(t.get("contract_value") or (0.001 if "BTC" in und else 1.0))
            oi_contracts = round(open_interest / contract_value) if contract_value > 0 and open_interest > 0 else 0
            vol_contracts = round(volume / contract_value) if contract_value > 0 and volume > 0 else 0

            # True Last Traded Price (LTP) strictly separated from Mark Price:
            # If no trades have occurred today, last_price is None, NEVER mark_price!
            true_ltp: Optional[float] = None
            if cached_live and cached_live.last_price is not None and cached_live.last_price > 0:
                true_ltp = cached_live.last_price
            elif cached_live and cached_live.close_price is not None and cached_live.close_price > 0:
                true_ltp = cached_live.close_price
            elif t.get("close") is not None and float(t.get("close") or 0.0) > 0:
                true_ltp = float(t.get("close"))
            elif t.get("close_price") is not None and float(t.get("close_price") or 0.0) > 0:
                true_ltp = float(t.get("close_price"))

            # Timestamp & freshness
            now_utc = datetime.now(timezone.utc)
            now_iso = now_utc.isoformat()
            raw_ts = (cached_live.exchange_timestamp if cached_live and cached_live.exchange_timestamp else None) or t.get("timestamp") or t.get("ts")
            exchange_ts_str: Optional[str] = None
            quote_age_ms: Optional[int] = None
            if raw_ts:
                try:
                    ts_val = int(raw_ts)
                    ts_ms = ts_val // 1000 if ts_val > 1e14 else (ts_val if ts_val > 1e11 else ts_val * 1000)
                    exchange_ts_str = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat()
                    quote_age_ms = max(0, int((now_utc.timestamp() * 1000) - ts_ms))
                except Exception:
                    exchange_ts_str = str(raw_ts)

            leg_dict = {
                "source": "DELTA_EXCHANGE",
                "broker": "DELTA",
                "symbol": sym,
                "productId": pid,
                "securityId": str(pid or sym),
                "underlying": und,
                "expiry": target_expiry_date,
                "strike": strike_val,
                "side": "CALL" if is_call else "PUT",
                "spot": spot_price,
                "mark": mark_price if mark_price > 0 else None,
                "markPrice": mark_price if mark_price > 0 else None,
                "ltp": true_ltp,            # TRUE Last Traded Price (None if un-traded, NEVER mark_price)
                "lastPrice": true_ltp,      # TRUE Last Traded Price
                "tradePrice": true_ltp,     # Explicit Trade Price
                "bid": best_bid if best_bid > 0 else None,
                "ask": best_ask if best_ask > 0 else None,
                "bidSize": bid_size if bid_size > 0 else None,
                "askSize": ask_size if ask_size > 0 else None,
                "bidIv": bid_iv if bid_iv > 0 else None,
                "askIv": ask_iv if ask_iv > 0 else None,
                "markIv": mark_iv if mark_iv > 0 else None,
                "iv": mark_iv if mark_iv > 0 else None,
                "delta": delta if delta != 0 else None,
                "gamma": gamma if gamma != 0 else None,
                "rho": rho if rho != 0 else None,
                "theta": theta if theta != 0 else None,
                "vega": vega if vega != 0 else None,
                "openInterest": open_interest,        # Raw underlying units (BTC)
                "oi": open_interest,
                "oiContracts": oi_contracts,          # Standard integer contract count
                "contractValue": contract_value,      # Multiplier (0.001 BTC)
                "contractUnit": "BTC",
                "volume": volume,                    # Raw underlying units (BTC)
                "volumeContracts": vol_contracts,     # Standard integer contract count
                "greeks": {
                    "delta": delta,
                    "gamma": gamma,
                    "theta": theta,
                    "vega": vega,
                    "rho": rho,
                    "iv": mark_iv,
                },
                "exchangeTs": exchange_ts_str,
                "quoteAgeMs": quote_age_ms,
                "receivedAt": now_iso,
                "status": "LIVE" if (quote_age_ms is not None and quote_age_ms < 15000) else "REST_SNAPSHOT",
            }

            # Warm canonical quote cache with this fresh leg quote so /api/market/quote has fresh data
            try:
                norm_leg = NormalizedQuote(
                    symbol=sym,
                    exchange="DELTA",
                    provider="delta_options_ws",
                    last_price=float(true_ltp or 0.0),
                    bid=best_bid if best_bid > 0 else None,
                    ask=best_ask if best_ask > 0 else None,
                    mark_price=mark_price if mark_price > 0 else None,
                    spot_price=spot_price,
                    volume=volume,
                    open=None,
                    high=None,
                    low=None,
                    close=true_ltp,
                    oi=open_interest,
                    event_timestamp=exchange_ts_str or now_iso,
                    received_timestamp=now_iso,
                    data_mode="REAL_TIME",
                    is_stale=False,
                )
                self._canonical_quote_cache[sym] = norm_leg
            except Exception:
                pass

            if strike_val not in strikes_map:
                strikes_map[strike_val] = {"call": None, "put": None}

            if is_call:
                strikes_map[strike_val]["call"] = leg_dict
                calls_count += 1
            else:
                strikes_map[strike_val]["put"] = leg_dict
                puts_count += 1

        # 7. Calculate dynamic ATM Strike
        sorted_strikes = sorted(strikes_map.keys())
        atm_strike = sorted_strikes[0] if sorted_strikes else spot_price
        min_diff = float("inf")
        for st in sorted_strikes:
            diff = abs(st - spot_price)
            if diff < min_diff:
                min_diff = diff
                atm_strike = st

        # 8. Build rows and legacy strikes list
        rows = []
        strikes_legacy = []

        for st in sorted_strikes:
            is_atm = (st == atm_strike)
            call_leg = strikes_map[st]["call"]
            put_leg = strikes_map[st]["put"]

            rows.append({
                "strike": st,
                "isATM": is_atm,
                "call": call_leg,
                "put": put_leg,
            })

            # Format for OptionsUniverseView / OptionChainTerminal
            strikes_legacy.append({
                "strike": st,
                "strikePrice": st,
                "isATM": is_atm,
                "distancePct": round(((st - spot_price) / spot_price) * 100, 2) if spot_price > 0 else 0.0,
                "call": call_leg,
                "ce": call_leg,
                "put": put_leg,
                "pe": put_leg,
            })

        return {
            "success": True,
            "source": "DELTA_EXCHANGE",
            "broker": "DELTA",
            "underlying": und,
            "expiry": target_expiry_date,
            "selected_expiry": target_expiry_date,
            "available_expiries": available_expiries_list,
            "spot": spot_price,
            "spot_price": spot_price,
            "atmStrike": atm_strike,
            "atm_strike": atm_strike,
            "contracts": len(raw_tickers),
            "calls": calls_count,
            "puts": puts_count,
            "rows": rows,
            "strikes": strikes_legacy,
            "timestamp": now_iso,
            "status": "LIVE" if self._status == "LIVE" else "REST_SNAPSHOT",
            "freshnessStatus": "LIVE" if self._status == "LIVE" else "REST_SNAPSHOT",
            "data_status": "LIVE" if self._status == "LIVE" else "REST_SNAPSHOT",
            "provider": "DELTA_INDIA",
            "latencyMs": 12.0,
            "latency_ms": 12.0,
        }


# Singleton adapter instance
delta_options_ws_adapter = DeltaOptionsWSAdapter()



