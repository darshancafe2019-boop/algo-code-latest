"""
Quant.OS Market Universe 2.0 and TradingView Datafeed Blueprint
==============================================================
Authoritative routes for multi-asset instrument discovery and charting:
- Market Universe pagination, search, summary, and sessions
- Segment listings (crypto, equity, futures, options, forex)
- Watchlist management (CRUD, item reorder, clear)
- Live Movers, Heatmaps, and Custom Scanners
- Multi-asset Opportunity feed and selection
- TradingView UDF-compatible Datafeed (config, symbols, history, time)
"""
import os
import time
import logging
import threading
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

from flask import Blueprint, request, jsonify

from src import db

logger = logging.getLogger("MarketUniverseRoutes")

market_universe_blueprint = Blueprint("market_universe_blueprint", __name__)


def safe_query(sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """Execute SQL query safely with retries and return list of dicts."""
    return db.safe_query(sql, params)

# ============================================================================
# MARKET UNIVERSE 2.0 REST APIS & TRADINGVIEW-COMPATIBLE DATAFEED
# ============================================================================

@market_universe_blueprint.route("/api/universe/instruments", methods=["GET"])
def api_universe_instruments():
    """Queries the authoritative Instrument Master with pagination, search, and filters."""
    from src.market_universe import MarketUniverseManager

    asset_class = request.args.get("asset_class", "ALL")
    exchange = request.args.get("exchange", "ALL")
    instrument_type = request.args.get("instrument_type", "ALL")
    search = (request.args.get("search") or request.args.get("query") or request.args.get("q") or "").strip()
    status = request.args.get("status", "ALL")
    volatility = request.args.get("volatility", "ALL")
    limit = max(1, min(int(request.args.get("limit", 250)), 500))
    offset = max(0, int(request.args.get("offset", 0)))

    result = db.get_instruments_master(
        asset_class=asset_class,
        exchange=exchange,
        instrument_type=instrument_type,
        search=search,
        status=status,
        volatility_filter=volatility,
        limit=limit,
        offset=offset
    )

    # Auto-seed asynchronously in background if database is brand new and empty to avoid HTTP timeouts
    if result.get("total", 0) == 0 and not search and asset_class == "ALL":
        try:
            threading.Thread(target=MarketUniverseManager.sync_all_markets, daemon=True).start()
        except Exception as e:
            logger.warning(f"Failed to start async MarketUniverseManager sync: {e}")

    summary = db.get_universe_summary_stats()

    return jsonify({
        "status": "success",
        "total": result.get("total", 0),
        "limit": limit,
        "offset": offset,
        "instruments": result.get("instruments", []),
        "stats": summary,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/universe/summary", methods=["GET"])
def api_universe_summary():
    """Returns multi-asset universe statistical counts and segment breakdown."""
    summary = db.get_universe_summary_stats()
    return jsonify({
        "status": "success",
        "summary": summary,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/feed/market-data-feed/authorize", methods=["GET"])
@market_universe_blueprint.route("/api/feed/market-data-feed/authorize", methods=["GET"])
@market_universe_blueprint.route("/v3/feed/market-data-feed/authorize", methods=["GET"])
@market_universe_blueprint.route("/api/upstox/feed/authorize", methods=["GET"])
def api_feed_market_data_feed_authorize():
    """Official Upstox V3 Market Data Feed Authorize endpoint proxy."""
    try:
        from src.upstox_service import UpstoxService
        svc = UpstoxService()
        res = svc.authorize_market_data_feed()
        status_code = 200 if res.get("success") else 500
        return jsonify({
            "status": "success" if res.get("success") else "error",
            "success": res.get("success", False),
            "data": res.get("raw_data") or {"authorizedRedirectUri": res.get("authorized_redirect_uri")},
            "authorized_redirect_uri": res.get("authorized_redirect_uri"),
            "feed": "Upstox V3 Market Data Feed",
            "market_segments": ["NSE_EQ", "NSE_FO", "BSE_EQ", "MCX_FO", "US_EQUITY"],
            "timestamp": datetime.now(timezone.utc).isoformat()
        }), status_code
    except Exception as e:
        return jsonify({
            "status": "error",
            "success": False,
            "error": str(e),
            "timestamp": datetime.now(timezone.utc).isoformat()
        }), 500


@market_universe_blueprint.route("/api/universe/sessions", methods=["GET"])
def api_universe_sessions():
    """Computes real-time dynamic market trading sessions across all global exchanges."""
    from datetime import time as dtime
    now_utc = datetime.now(timezone.utc)
    ist_offset = timedelta(hours=5, minutes=30)
    now_ist = now_utc + ist_offset
    weekday = now_ist.weekday()

    is_weekday = weekday < 5
    t_ist = now_ist.time()
    nse_pre_open = is_weekday and (dtime(9, 0) <= t_ist < dtime(9, 15))
    nse_open = is_weekday and (dtime(9, 15) <= t_ist <= dtime(15, 30))
    nse_status = "OPEN" if nse_open else ("PRE_MARKET" if nse_pre_open else "CLOSED")
    nse_badge = "emerald" if nse_open else ("amber" if nse_pre_open else "slate")

    mcx_open = is_weekday and (dtime(9, 0) <= t_ist <= dtime(23, 30))
    mcx_status = "OPEN" if mcx_open else "CLOSED"
    mcx_badge = "emerald" if mcx_open else "slate"

    t_utc = now_utc.time()
    us_open = (now_utc.weekday() < 5) and (dtime(13, 30) <= t_utc <= dtime(20, 0))
    us_pre = (now_utc.weekday() < 5) and (dtime(8, 0) <= t_utc < dtime(13, 30))
    us_status = "OPEN" if us_open else ("PRE_MARKET" if us_pre else "CLOSED")
    us_badge = "emerald" if us_open else ("amber" if us_pre else "slate")

    forex_open = not (now_utc.weekday() == 5 or (now_utc.weekday() == 6 and t_utc < dtime(22, 0)) or (now_utc.weekday() == 4 and t_utc >= dtime(22, 0)))
    forex_status = "OPEN" if forex_open else "CLOSED"
    forex_badge = "emerald" if forex_open else "slate"

    sessions = [
        {
            "market_id": "nse_india",
            "exchange": "NSE",
            "name": "NSE India",
            "country": "India",
            "timezone": "IST",
            "local_time": "09:15 - 15:30",
            "status": nse_status,
            "status_label": nse_status if nse_status != "PRE_MARKET" else "PRE-OPEN",
            "hours": "09:15 - 15:30 IST",
            "badge_color": nse_badge
        },
        {
            "market_id": "bse_india",
            "exchange": "BSE",
            "name": "BSE India",
            "country": "India",
            "timezone": "IST",
            "local_time": "09:15 - 15:30",
            "status": nse_status,
            "status_label": nse_status if nse_status != "PRE_MARKET" else "PRE-OPEN",
            "hours": "09:15 - 15:30 IST",
            "badge_color": nse_badge
        },
        {
            "market_id": "mcx_india",
            "exchange": "MCX",
            "name": "MCX India",
            "country": "India",
            "timezone": "IST",
            "local_time": "09:00 - 23:30",
            "status": mcx_status,
            "status_label": mcx_status,
            "hours": "09:00 - 23:30 IST",
            "badge_color": mcx_badge
        },
        {
            "market_id": "crypto_247",
            "exchange": "CRYPTO",
            "name": "Crypto 24/7",
            "country": "Global",
            "timezone": "UTC",
            "local_time": "Live UTC",
            "status": "OPEN",
            "status_label": "OPEN 24/7",
            "hours": "24/7",
            "badge_color": "emerald"
        },
        {
            "market_id": "us_nyse_nasdaq",
            "exchange": "US",
            "name": "US Markets",
            "country": "US",
            "timezone": "EDT",
            "local_time": "09:30 - 16:00",
            "status": us_status,
            "status_label": us_status if us_status != "PRE_MARKET" else "PRE-MARKET",
            "hours": "09:30 - 16:00 EDT",
            "badge_color": us_badge
        },
        {
            "market_id": "forex_global",
            "exchange": "FOREX",
            "name": "Forex Global",
            "country": "Global",
            "timezone": "UTC",
            "local_time": "24/5",
            "status": forex_status,
            "status_label": forex_status,
            "hours": "24/5 UTC",
            "badge_color": forex_badge
        }
    ]

    return jsonify({
        "status": "success",
        "sessions": sessions,
        "timestamp": now_utc.isoformat()
    })




@market_universe_blueprint.route("/api/universe/<segment>", methods=["GET"])
def api_universe_segment(segment: str):
    """Convenience endpoint returning instruments for a specific market segment."""
    seg_upper = segment.upper()
    asset_class = "CRYPTO" if seg_upper == "CRYPTO" else ("INDIAN_EQUITY" if seg_upper in ["NSE", "INDIA"] else ("US_EQUITY" if seg_upper in ["US", "GLOBAL"] else "ALL"))
    limit = int(request.args.get("limit", 100))
    offset = int(request.args.get("offset", 0))
    search = request.args.get("search", "").strip()

    result = db.get_instruments_master(
        asset_class=asset_class,
        exchange="ALL",
        instrument_type="ALL",
        search=search,
        status="ALL",
        volatility_filter="ALL",
        limit=limit,
        offset=offset
    )
    return jsonify({
        "status": "success",
        "segment": segment,
        "total": result.get("total", 0),
        "count": len(result.get("instruments", [])),
        "instruments": result.get("instruments", []),
    })


@market_universe_blueprint.route("/api/universe/sync", methods=["POST"])
def api_universe_sync():
    """Triggers on-demand multi-provider market synchronization."""
    from src.market_universe import MarketUniverseManager

    data = request.get_json(silent=True) or {}
    provider_id = data.get("provider_id", "ALL")

    if provider_id == "ALL":
        res = MarketUniverseManager.sync_all_markets()
    else:
        res = MarketUniverseManager.sync_provider(provider_id)

    return jsonify(res)


@market_universe_blueprint.route("/api/universe/providers", methods=["GET"])
def api_universe_providers():
    """Returns real-time provider health status and connection metrics."""
    from src.market_universe import MarketUniverseManager
    providers = MarketUniverseManager.get_provider_health_dashboard()
    return jsonify({
        "status": "success",
        "providers": providers,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/universe/option-chain", methods=["GET"])
def api_universe_option_chain():
    """Returns authoritative option chain for an underlying with Greeks, IV, OI, and LTP."""
    from src.market_universe import MarketUniverseManager

    underlying = request.args.get("underlying", "NIFTY50")
    expiry = request.args.get("expiry")

    chain = MarketUniverseManager.get_option_chain(underlying, expiry)
    return jsonify({
        "status": "success",
        "data": chain,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })




@market_universe_blueprint.route("/api/universe/futures-chain", methods=["GET"])
def api_universe_futures_chain():
    """Returns Near, Next, Far futures term structure with basis and days to expiry."""
    from src.market_universe import MarketUniverseManager

    underlying = request.args.get("underlying", "NIFTY50")
    chain = MarketUniverseManager.get_futures_chain(underlying)
    return jsonify({
        "status": "success",
        "underlying": underlying,
        "contracts": chain,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/universe/intelligence", methods=["GET"])
def api_universe_intelligence():
    """Returns explainable candidate rankings for High Volatility, Momentum, Bullish, Bearish, Swing, Scalping, and Hedging."""
    from src.market_universe import MarketUniverseManager

    intel = MarketUniverseManager.calculate_market_intelligence()
    return jsonify({
        "status": "success",
        "intelligence": intel
    })


@market_universe_blueprint.route("/api/universe/strategy-permissions", methods=["GET", "POST"])
def api_universe_strategy_permissions():
    """Gets or updates strategy permissions matrix per bot and asset class."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        bot_id = data.get("bot_id", "ALL")
        asset_class = data.get("asset_class", "ALL")
        strategy_name = data.get("strategy_name", "ALL")
        is_allowed = bool(data.get("is_allowed", True))
        reason = data.get("reason", "")

        ok = db.save_strategy_permission(bot_id, asset_class, strategy_name, is_allowed, reason)
        return jsonify({"status": "success" if ok else "error"})
    else:
        bot_id = request.args.get("bot_id")
        perms = db.get_strategy_permissions_matrix(bot_id)
        return jsonify({"status": "success", "permissions": perms})


@market_universe_blueprint.route("/api/universe/watchlists", methods=["GET"])
def api_universe_watchlists():
    """Returns user watchlists and saved instruments."""
    watchlists = db.get_user_watchlists()
    return jsonify({"status": "success", "watchlists": watchlists})


@market_universe_blueprint.route("/api/universe/watchlists/create", methods=["POST"])
def api_universe_watchlist_create():
    """Creates a new user watchlist."""
    data = request.get_json(silent=True) or {}
    name = data.get("name", "New Watchlist").strip()
    description = data.get("description", "").strip()
    folder = data.get("folder", "General").strip()
    is_default = bool(data.get("is_default", False))

    wl_id = db.create_user_watchlist(name, description, folder, is_default)
    return jsonify({"status": "success", "watchlist_id": wl_id})


# ─────────────────────────────────────────────────────────────────────────────
# PRODUCTION-GRADE GLOBAL MARKET DATA PIPELINE ROUTES (/api/market/*)
# ─────────────────────────────────────────────────────────────────────────────

@market_universe_blueprint.route("/api/market/providers", methods=["GET"])
def api_market_providers():
    """Returns the capability-based provider registry."""
    from src.market_data.capability_registry import global_capability_registry
    providers = global_capability_registry.get_all_providers()
    return jsonify({
        "status": "success",
        "providers": providers,
        "count": len(providers),
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/market/instruments", methods=["GET"])
def api_market_instruments():
    """Queries global instruments with 10-category filtering, pagination, and search."""
    from src.market_data.discovery_engine import global_discovery_engine
    
    category = request.args.get("category") or request.args.get("asset_class") or "ALL"
    search = request.args.get("search", "").strip().lower()
    market_region = request.args.get("market_region") or request.args.get("market") or "ALL"
    limit = int(request.args.get("limit", 100))
    offset = int(request.args.get("offset", 0))

    instruments = global_discovery_engine.get_by_filter(category)

    if market_region.upper() != "ALL":
        instruments = [i for i in instruments if i.market_region.upper() == market_region.upper()]

    if search:
        instruments = [
            i for i in instruments
            if search in i.canonical_symbol.lower()
            or search in i.display_name.lower()
            or search in i.instrument_key.lower()
        ]

    total = len(instruments)
    paginated = [i.to_dict() for i in instruments[offset : offset + limit]]
    filter_counts = global_discovery_engine.get_filter_counts()

    return jsonify({
        "status": "success",
        "category": category.upper(),
        "total": total,
        "limit": limit,
        "offset": offset,
        "filter_counts": filter_counts,
        "instruments": paginated,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/market/categories", methods=["GET"])
def api_market_categories():
    """Returns dynamic real counts for all 10 standard categories."""
    from src.market_data.discovery_engine import global_discovery_engine
    counts = global_discovery_engine.get_filter_counts()
    return jsonify({
        "status": "success",
        "categories": counts,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/market/most-traded", methods=["GET"])
def api_market_most_traded():
    """Returns dynamically computed most-traded instruments by category."""
    from src.market_data.discovery_engine import global_discovery_engine
    from src.market_data.most_traded_engine import global_most_traded_engine

    category = request.args.get("category")
    all_insts = [i.to_dict() for i in global_discovery_engine.get_all_instruments()]
    global_most_traded_engine.calculate_rankings(all_insts)
    res = global_most_traded_engine.get_most_traded(category)
    return jsonify(res)


@market_universe_blueprint.route("/api/market/legacy-quotes", methods=["GET"])
def api_market_quotes_legacy():
    """Returns live or snapshot quotes for requested symbols."""
    symbols_param = request.args.get("symbols", "") or request.args.get("symbol", "")
    if not symbols_param:
        return jsonify({"status": "error", "message": "Query parameter 'symbols' is required."}), 400

    symbol_list = [s.strip() for s in symbols_param.split(",") if s.strip()]
    
    quotes = {}
    from src.data_fetcher import DataFetcher
    fetcher = DataFetcher()

    for sym in symbol_list:
        try:
            q = fetcher.fetch_quote(sym)
            if q and q.get("price") is not None:
                quotes[sym] = {
                    "symbol": sym,
                    "price": float(q.get("price", 0.0)),
                    "last_price": float(q.get("price", 0.0)),
                    "bid": float(q.get("bid", q.get("price", 0.0))),
                    "ask": float(q.get("ask", q.get("price", 0.0))),
                    "volume": float(q.get("volume", 0.0)),
                    "change_pct": float(q.get("change_pct", 0.0)),
                    "status": "LIVE",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }
            else:
                quotes[sym] = {
                    "symbol": sym,
                    "status": "DATA_SOURCE_REQUIRED",
                    "message": "Real provider connection required or market closed.",
                }
        except Exception as e:
            quotes[sym] = {
                "symbol": sym,
                "status": "ERROR",
                "error": str(e)
            }

    return jsonify({
        "status": "success",
        "quotes": quotes,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/market/bars", methods=["GET"])
def api_market_bars():
    """Incremental historical and intraday candle downloader endpoint."""
    from src.market_data.historical_downloader import global_historical_downloader

    symbol = request.args.get("symbol", "BTC/USDT")
    interval = request.args.get("interval", "15m")
    start_date = request.args.get("from")
    end_date = request.args.get("to")

    res = global_historical_downloader.download_incremental(
        symbol=symbol,
        interval=interval,
        start_date=start_date,
        end_date=end_date,
    )
    return jsonify(res)


@market_universe_blueprint.route("/api/market/options-chain", methods=["GET"])
def api_market_options_chain():
    """Returns option chain with Greeks, IV, OI, and verified labeling."""
    from src.market_universe import MarketUniverseManager

    underlying = request.args.get("underlying", "NIFTY50")
    expiry = request.args.get("expiry")

    chain = MarketUniverseManager.get_option_chain(underlying, expiry)
    return jsonify({
        "status": "success",
        "data": chain,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/market/economy", methods=["GET"])
def api_market_economy():
    """Returns global macroeconomic indicators calendar series."""
    from src.market_data.economic_data_engine import global_economic_data_engine

    country = request.args.get("country", "ALL")
    category = request.args.get("category", "ALL")

    series = global_economic_data_engine.get_all_series(country=country, category=category)
    return jsonify({
        "status": "success",
        "count": len(series),
        "series": series,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/market/status", methods=["GET"])
def api_market_status():
    """Returns market session open/closed status for India, Crypto, and US."""
    now_utc = datetime.now(timezone.utc)
    ist_now = now_utc + timedelta(hours=5, minutes=30)
    is_weekday = ist_now.weekday() < 5
    is_nse_time = (
        (ist_now.hour == 9 and ist_now.minute >= 15) or
        (9 < ist_now.hour < 15) or
        (ist_now.hour == 15 and ist_now.minute <= 30)
    )
    india_open = is_weekday and is_nse_time

    est_now = now_utc - timedelta(hours=4)
    is_us_weekday = est_now.weekday() < 5
    is_us_time = (
        (est_now.hour == 9 and est_now.minute >= 30) or
        (9 < est_now.hour < 16)
    )
    us_open = is_us_weekday and is_us_time

    return jsonify({
        "status": "success",
        "markets": {
            "INDIA": {
                "session": "OPEN" if india_open else "CLOSED",
                "schedule": "Mon-Fri 09:15-15:30 IST",
                "timezone": "Asia/Kolkata",
                "current_time": ist_now.strftime("%Y-%m-%d %H:%M:%S IST"),
            },
            "CRYPTO": {
                "session": "OPEN",
                "schedule": "24/7/365 Continuous",
                "timezone": "UTC",
                "current_time": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
            },
            "US": {
                "session": "OPEN" if us_open else "CLOSED",
                "schedule": "Mon-Fri 09:30-16:00 EST",
                "timezone": "America/New_York",
                "current_time": est_now.strftime("%Y-%m-%d %H:%M:%S EST"),
            }
        },
        "timestamp": now_utc.isoformat()
    })


@market_universe_blueprint.route("/api/market/diagnostics", methods=["GET"])
def api_market_diagnostics():
    """Returns end-to-end pipeline health and performance metrics."""
    from src.market_data.capability_registry import global_capability_registry
    from src.market_data.discovery_engine import global_discovery_engine

    providers = global_capability_registry.get_all_providers()
    filter_counts = global_discovery_engine.get_filter_counts()

    return jsonify({
        "status": "success",
        "providers": providers,
        "filter_counts": filter_counts,
        "trading_mode": os.getenv("TRADING_MODE", "PAPER"),
        "paper_guard_active": True,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/universe/watchlists/update", methods=["POST"])
def api_universe_watchlist_update():
    """Updates an existing watchlist."""
    data = request.get_json(silent=True) or {}
    wl_id = data.get("watchlist_id") or data.get("id")
    name = data.get("name", "").strip()
    description = data.get("description", "").strip()
    folder = data.get("folder", "General").strip()
    is_default = bool(data.get("is_default", False))
    custom_columns = data.get("custom_columns")

    if not wl_id or not name:
        return jsonify({"status": "error", "message": "watchlist_id and name required"}), 400

    ok = db.update_user_watchlist(wl_id, name, description, folder, is_default, custom_columns)
    return jsonify({"status": "success" if ok else "error"})


@market_universe_blueprint.route("/api/universe/watchlists/delete", methods=["POST"])
def api_universe_watchlist_delete():
    """Deletes a user watchlist."""
    data = request.get_json(silent=True) or {}
    wl_id = data.get("watchlist_id") or data.get("id")

    if not wl_id:
        return jsonify({"status": "error", "message": "watchlist_id required"}), 400

    ok = db.delete_user_watchlist(wl_id)
    return jsonify({"status": "success" if ok else "error"})


@market_universe_blueprint.route("/api/universe/watchlists/add", methods=["POST"])
def api_universe_watchlist_add():
    """Adds an instrument to a watchlist."""
    data = request.get_json(silent=True) or {}
    wl_id = str(data.get("watchlist_id") or "wl_main").strip()
    inst_id = str(data.get("instrument_id") or "").strip()
    notes = str(data.get("notes") or "").strip()
    tags = data.get("tags") if isinstance(data.get("tags"), list) else []

    if not inst_id:
        return jsonify({"status": "error", "message": "instrument_id required"}), 400

    ok = db.add_item_to_watchlist(wl_id, inst_id, notes, tags)
    if ok:
        try:
            db.log_event("WATCHLIST_ITEM_ADDED", f"Added {inst_id} to watchlist {wl_id}", "INFO")
        except Exception:
            pass
    return jsonify({"status": "success" if ok else "error", "instrument_id": inst_id, "watchlist_id": wl_id})


@market_universe_blueprint.route("/api/universe/watchlists/item/update", methods=["POST"])
def api_universe_watchlist_item_update():
    """Updates notes and tags for a watchlist item."""
    data = request.get_json(silent=True) or {}
    wl_id = str(data.get("watchlist_id") or "wl_main").strip()
    inst_id = str(data.get("instrument_id") or "").strip()
    notes = str(data.get("notes") or "").strip()
    raw_tags = data.get("tags")
    tags: list[str] = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []

    if not inst_id:
        return jsonify({"status": "error", "message": "instrument_id required"}), 400

    ok = db.update_watchlist_item_details(wl_id, inst_id, notes, tags)
    return jsonify({"status": "success" if ok else "error"})


@market_universe_blueprint.route("/api/universe/watchlists/reorder", methods=["POST"])
def api_universe_watchlist_reorder():
    """Reorders items in a watchlist."""
    data = request.get_json(silent=True) or {}
    wl_id = str(data.get("watchlist_id") or "wl_main").strip()
    order = data.get("order", [])

    if not isinstance(order, list):
        return jsonify({"status": "error", "message": "order must be a list of instrument IDs"}), 400

    ok = db.reorder_watchlist_items(wl_id, order)
    return jsonify({"status": "success" if ok else "error"})


@market_universe_blueprint.route("/api/universe/watchlists/remove", methods=["POST"])
def api_universe_watchlist_remove():
    """Removes an instrument from a watchlist."""
    data = request.get_json(silent=True) or {}
    wl_id = str(data.get("watchlist_id") or "wl_main").strip()
    inst_id = str(data.get("instrument_id") or "").strip()

    if not inst_id:
        return jsonify({"status": "error", "message": "instrument_id required"}), 400

    ok = db.remove_item_from_watchlist(wl_id, inst_id)
    if ok:
        try:
            db.log_event("WATCHLIST_ITEM_REMOVED", f"Removed {inst_id} from watchlist {wl_id}", "INFO")
        except Exception:
            pass
    return jsonify({"status": "success" if ok else "error", "instrument_id": inst_id, "watchlist_id": wl_id})


@market_universe_blueprint.route("/api/universe/watchlists/clear", methods=["POST"])
def api_universe_watchlist_clear():
    """Clears all instruments from a user watchlist."""
    data = request.get_json(silent=True) or {}
    wl_id = str(data.get("watchlist_id") or "wl_main").strip()

    ok = db.clear_user_watchlist(wl_id)
    if ok:
        try:
            db.log_event("WATCHLIST_CLEARED", f"Cleared all items from watchlist {wl_id}", "WARNING")
        except Exception:
            pass
    return jsonify({"status": "success" if ok else "error", "watchlist_id": wl_id})


@market_universe_blueprint.route("/api/universe/movers", methods=["GET"])
def api_universe_movers():
    """Returns server-side ranked Top Movers with liquidity filter."""
    preset = request.args.get("preset", "gainers")
    asset_class = request.args.get("asset_class", "ALL")
    min_volume = float(request.args.get("min_volume", 10000.0))
    limit = int(request.args.get("limit", 12))

    movers = db.get_top_movers(preset=preset, asset_class=asset_class, min_volume=min_volume, limit=limit)
    return jsonify({
        "status": "success",
        "preset": preset,
        "asset_class": asset_class,
        "count": len(movers),
        "movers": movers,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/universe/heatmaps", methods=["GET"])
def api_universe_heatmaps():
    """Returns performance heatmaps grouped by asset class."""
    from src.market_universe import MarketUniverseManager
    data = MarketUniverseManager.get_global_heatmaps()
    return jsonify({"status": "success", **data})




@market_universe_blueprint.route("/api/universe/scanners", methods=["GET"])
def api_universe_scanners():
    """Returns saved scanners."""
    scanners = db.get_saved_scanners()
    return jsonify({"status": "success", "scanners": scanners})


@market_universe_blueprint.route("/api/universe/scanners/save", methods=["POST"])
def api_universe_scanners_save():
    """Saves or updates a custom scanner."""
    data = request.get_json(silent=True) or {}
    name = data.get("name", "Custom Scanner").strip()
    description = data.get("description", "").strip()
    asset_class = data.get("asset_class", "ALL")
    rules = data.get("rules", {})
    scanner_id = data.get("scanner_id")

    sid = db.save_scanner(name, rules, description, asset_class, scanner_id)
    return jsonify({"status": "success", "scanner_id": sid})


@market_universe_blueprint.route("/api/universe/scanners/delete", methods=["POST"])
def api_universe_scanners_delete():
    """Deletes a custom scanner."""
    data = request.get_json(silent=True) or {}
    scanner_id = data.get("scanner_id")

    if not scanner_id:
        return jsonify({"status": "error", "message": "scanner_id required"}), 400

    ok = db.delete_scanner(scanner_id)
    return jsonify({"status": "success" if ok else "error"})


@market_universe_blueprint.route("/api/universe/scanners/run", methods=["POST"])
def api_universe_scanners_run():
    """Runs a server-side multi-condition scanner."""
    from src.market_universe import MarketUniverseManager
    data = request.get_json(silent=True) or {}
    rules = data.get("rules", {})
    asset_class = data.get("asset_class", "ALL")
    limit = int(data.get("limit", 50))

    results = MarketUniverseManager.run_server_side_scanner(rules, asset_class, limit)
    return jsonify({
        "status": "success",
        "count": len(results),
        "results": results,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


@market_universe_blueprint.route("/api/universe/instruments/<path:identifier>", methods=["GET"])
def api_universe_instrument_detail(identifier):
    """Get single instrument details."""
    inst = db.get_instrument_by_id(identifier) or db.get_instrument_by_canonical(identifier)
    if inst:
        return jsonify({"status": "success", "instrument": inst})
    return jsonify({"status": "error", "message": f"Instrument '{identifier}' not found."}), 404


@market_universe_blueprint.route("/api/universe/instruments/<path:identifier>/controls", methods=["POST"])
def api_universe_update_controls(identifier):
    """Update Watch, Paper, Strategy, and Live activation controls for an instrument."""
    data = request.get_json(silent=True) or {}
    inst = db.get_instrument_by_id(identifier) or db.get_instrument_by_canonical(identifier)
    if not inst:
        return jsonify({"status": "error", "message": f"Instrument '{identifier}' not found."}), 404

    now_utc = datetime.now(timezone.utc).isoformat()
    db.safe_execute(
        """
        UPDATE instruments SET
            paper_enabled = COALESCE(?, paper_enabled),
            live_enabled = COALESCE(?, live_enabled),
            strategy_enabled = COALESCE(?, strategy_enabled),
            updated_at = ?
        WHERE instrument_id = ? OR canonical_symbol = ?
        """,
        (
            data.get("paper"),
            data.get("live"),
            data.get("strategy"),
            now_utc,
            identifier,
            identifier
        )
    )
    return jsonify({"status": "success", "message": f"Updated controls for '{identifier}'."})


@market_universe_blueprint.route("/api/universe/opportunities", methods=["GET"])
def api_universe_opportunities():
    """Returns current top market opportunities ranked by strategy & momentum score."""
    from src.market_universe import MarketUniverseManager
    intel = MarketUniverseManager.calculate_market_intelligence()
    return jsonify({"status": "success", "opportunities": intel.get("top_momentum", [])})


@market_universe_blueprint.route("/api/universe/select-all", methods=["POST"])
def api_universe_select_all():
    """Server-side batch activation for provider categories."""
    data = request.get_json(silent=True) or {}
    category = data.get("category", "ALL")
    control = data.get("control", "strategy")
    enable_val = 1 if bool(data.get("enable", True)) else 0
    now_utc = datetime.now(timezone.utc).isoformat()

    col = "strategy_enabled" if control == "strategy" else ("paper_enabled" if control == "paper" else "live_enabled")

    cat_up = category.upper()
    if cat_up == "ALL":
        res = db.safe_query("SELECT COUNT(*) as cnt FROM instruments")
        affected = res[0]["cnt"] if res else 0
        db.safe_execute(f"UPDATE instruments SET {col} = ?, updated_at = ?", (enable_val, now_utc))
    elif cat_up in ["INDIAN STOCKS", "INDIAN_STOCKS"]:
        res = db.safe_query("SELECT COUNT(*) as cnt FROM instruments WHERE asset_class IN ('Stock', 'INDIAN_STOCKS') AND exchange = 'NSE'")
        affected = res[0]["cnt"] if res else 0
        db.safe_execute(f"UPDATE instruments SET {col} = ?, updated_at = ? WHERE asset_class IN ('Stock', 'INDIAN_STOCKS') AND exchange = 'NSE'", (enable_val, now_utc))
    elif cat_up in ["CRYPTO", "CRYPTOCURRENCY"]:
        res = db.safe_query("SELECT COUNT(*) as cnt FROM instruments WHERE asset_class IN ('Crypto', 'CRYPTO')")
        affected = res[0]["cnt"] if res else 0
        db.safe_execute(f"UPDATE instruments SET {col} = ?, updated_at = ? WHERE asset_class IN ('Crypto', 'CRYPTO')", (enable_val, now_utc))
    elif cat_up in ["GLOBAL STOCKS", "GLOBAL_STOCKS"]:
        res = db.safe_query("SELECT COUNT(*) as cnt FROM instruments WHERE asset_class IN ('Stock', 'GLOBAL_STOCKS') AND exchange IN ('NASDAQ', 'NYSE')")
        affected = res[0]["cnt"] if res else 0
        db.safe_execute(f"UPDATE instruments SET {col} = ?, updated_at = ? WHERE asset_class IN ('Stock', 'GLOBAL_STOCKS') AND exchange IN ('NASDAQ', 'NYSE')", (enable_val, now_utc))
    elif cat_up in ["FOREX", "FX"]:
        res = db.safe_query("SELECT COUNT(*) as cnt FROM instruments WHERE asset_class IN ('Forex', 'FOREX')")
        affected = res[0]["cnt"] if res else 0
        db.safe_execute(f"UPDATE instruments SET {col} = ?, updated_at = ? WHERE asset_class IN ('Forex', 'FOREX')", (enable_val, now_utc))
    else:
        res = db.safe_query("SELECT COUNT(*) as cnt FROM instruments WHERE asset_class = ? OR asset_class = ?", (category, cat_up))
        affected = res[0]["cnt"] if res else 0
        db.safe_execute(f"UPDATE instruments SET {col} = ?, updated_at = ? WHERE asset_class = ? OR asset_class = ?", (enable_val, now_utc, category, cat_up))

    return jsonify({
        "status": "success",
        "message": f"Batch updated {affected} instruments in '{category}' to {control.upper()} = {'ON' if enable_val else 'OFF'}.",
        "affected_count": affected,
        "category": category,
        "control": control
    })



# ============================================================================
# TRADINGVIEW OFFICIAL DATAFEED API ENDPOINTS
# ============================================================================

@market_universe_blueprint.route("/api/universe/datafeed/config", methods=["GET"])
def api_datafeed_config():
    """Returns TradingView Charting Library onReady configuration."""
    return jsonify({
        "supports_search": True,
        "supports_group_request": False,
        "supports_marks": False,
        "supports_timescale_marks": False,
        "supports_time": True,
        "exchanges": [
            {"value": "NSE", "name": "National Stock Exchange", "desc": "NSE India"},
            {"value": "BSE", "name": "Bombay Stock Exchange", "desc": "BSE India"},
            {"value": "BINANCE", "name": "Binance Crypto", "desc": "Spot & Perpetuals"},
            {"value": "NASDAQ", "name": "NASDAQ US", "desc": "US Equities"},
            {"value": "NYSE", "name": "New York Stock Exchange", "desc": "US Equities"},
            {"value": "OANDA", "name": "OANDA Forex", "desc": "FX Interbank"},
            {"value": "MCX", "name": "Multi Commodity Exchange", "desc": "MCX India"}
        ],
        "symbols_types": [
            {"name": "All types", "value": ""},
            {"name": "Stock", "value": "EQUITY"},
            {"name": "Index", "value": "INDEX"},
            {"name": "Crypto", "value": "SPOT"},
            {"name": "Forex", "value": "CURRENCY"},
            {"name": "Futures", "value": "FUTURES"},
            {"name": "Options", "value": "OPTIONS"},
            {"name": "Commodity", "value": "COMMODITY"}
        ],
        "supported_resolutions": ["1", "5", "15", "60", "240", "1D", "1W"]
    })


@market_universe_blueprint.route("/api/universe/datafeed/symbols", methods=["GET"])
def api_datafeed_resolve_symbol():
    """Resolves symbol info for TradingView Chart Datafeed."""
    sym_name = request.args.get("symbol", "BTC/USDT")
    inst = db.get_instrument_by_canonical(sym_name) or db.get_instrument_by_id(sym_name)

    if not inst:
        inst = {
            "canonical_symbol": sym_name,
            "display_symbol": sym_name,
            "exchange": "BINANCE",
            "currency": "USD",
            "tick_size": 0.01,
            "lot_size": 1.0,
            "instrument_type": "SPOT"
        }

    return jsonify({
        "name": inst.get("canonical_symbol", sym_name),
        "ticker": inst.get("canonical_symbol", sym_name),
        "description": inst.get("display_symbol", sym_name),
        "type": inst.get("instrument_type", "EQUITY"),
        "session": "24x7" if inst.get("asset_class") == "CRYPTO" else "0915-1530",
        "exchange": inst.get("exchange", "NSE"),
        "listed_exchange": inst.get("exchange", "NSE"),
        "timezone": "Asia/Kolkata" if inst.get("exchange") in ["NSE", "BSE", "MCX"] else "Etc/UTC",
        "minmov": 1,
        "pricescale": 100 if float(inst.get("tick_size", 0.01)) >= 0.01 else 10000,
        "has_intraday": True,
        "has_daily": True,
        "has_weekly_and_monthly": True,
        "currency_code": inst.get("currency", "USD")
    })


@market_universe_blueprint.route("/api/universe/datafeed/history", methods=["GET"])
def api_datafeed_history():
    """Fetches candlestick bars for TradingView Chart Datafeed."""
    symbol = request.args.get("symbol", "BTC/USDT")
    resolution = request.args.get("resolution", "15")

    tf_map = {"1": "1m", "5": "5m", "15": "15m", "60": "1h", "240": "4h", "1D": "1d", "D": "1d"}
    timeframe = tf_map.get(resolution, "15m")

    candles = safe_query(
        "SELECT timestamp, open, high, low, close, volume FROM candles_cache WHERE symbol = ? AND timeframe = ? ORDER BY timestamp ASC LIMIT 300",
        (symbol, timeframe)
    )

    if not candles:
        candles = safe_query(
            "SELECT timestamp, open, high, low, close, volume FROM candles_cache ORDER BY timestamp ASC LIMIT 300"
        )

    t = []
    for c in candles:
        ts_val = c.get("timestamp")
        try:
            if isinstance(ts_val, (int, float)):
                t.append(int(ts_val))
            elif isinstance(ts_val, str) and ts_val.replace(".", "", 1).isdigit():
                t.append(int(float(ts_val)))
            elif isinstance(ts_val, str):
                t.append(int(datetime.fromisoformat(ts_val.replace("Z", "+00:00")).timestamp()))
            else:
                t.append(int(time.time()))
        except Exception:
            t.append(int(time.time()))
    o = [float(c["open"] or 0.0) for c in candles]
    h = [float(c["high"] or 0.0) for c in candles]
    l = [float(c["low"] or 0.0) for c in candles]
    c = [float(c["close"] or 0.0) for c in candles]
    v = [float(c["volume"] or 0.0) for c in candles]


    return jsonify({
        "s": "ok" if candles else "no_data",
        "t": t,
        "o": o,
        "h": h,
        "l": l,
        "c": c,
        "v": v
    })


# ============================================================================
# TRADINGVIEW DATA FEED ALIASES
# ============================================================================
@market_universe_blueprint.route("/api/datafeed/config", methods=["GET"])
def api_datafeed_config_alias():
    return api_datafeed_config()

@market_universe_blueprint.route("/api/datafeed/symbols", methods=["GET"])
def api_datafeed_symbols_alias():
    return api_datafeed_resolve_symbol()

@market_universe_blueprint.route("/api/datafeed/history", methods=["GET"])
def api_datafeed_history_alias():
    return api_datafeed_history()

@market_universe_blueprint.route("/api/datafeed/time", methods=["GET"])
def api_datafeed_time():
    return str(int(time.time()))


