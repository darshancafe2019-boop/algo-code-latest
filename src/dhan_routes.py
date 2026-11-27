"""
Quant.OS Dhan HQ API v2 and Market Feed Blueprint
=================================================
Authoritative routes for Dhan HQ Indian market integration:
- Live Quotes and Instrument Master
- Credential Synchronization and Reauth
- Status and Diagnostics Ping
- Funds, Profile, Holdings, Positions, and Orders
"""
import os
import json
import logging
import time
import asyncio
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from flask import Blueprint, jsonify, request

from src import db
from src import config
from src.secrets_manager import SecretsManager

logger = logging.getLogger("DhanRoutes")

dhan_blueprint = Blueprint("dhan_blueprint", __name__)

@dhan_blueprint.route("/api/brokers/dhan/funds", methods=["GET"])
def api_brokers_dhan_funds():
    """Queries Dhan HQ account summary and funds."""
    from src.dhan_broker_adapter import dhan_broker_adapter
    summary = dhan_broker_adapter.get_account_summary()
    return jsonify({"status": "success", "data": summary}), 200




@dhan_blueprint.route("/api/dhan/quotes", methods=["GET"])
def api_dhan_quotes():
    """Fetches real live quotes for requested or target Indian instruments via Dhan."""
    from src.dhan_service import global_dhan_service, OFFICIAL_DHAN_KEYS
    if not global_dhan_service.is_authenticated:
        return jsonify({
            "status": "NO_DATA",
            "count": 0,
            "quotes": {},
            "reason": "DHAN_CREDENTIALS_MISSING",
            "message": "Real Indian market data requires DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    symbols_param = request.args.get("symbols", "")
    target_syms = [s.strip().upper() for s in symbols_param.split(",") if s.strip()] if symbols_param else list(OFFICIAL_DHAN_KEYS.keys())[:10]

    req_map = {}
    sym_map = {}
    for sym in target_syms:
        meta = global_dhan_service.resolve_symbol(sym)
        if meta:
            sec_id = int(meta["security_id"])
            seg = meta.get("exchange_segment", "NSE_EQ")
            req_map.setdefault(seg, []).append(sec_id)
            sym_map[sec_id] = sym

    if not req_map:
        return jsonify({"status": "error", "message": "No valid Dhan symbols resolved"}), 400

    resp = global_dhan_service.get_market_quote(req_map)
    normalized_quotes = {}
    data_seg = resp.get("data", {}) if isinstance(resp, dict) else {}

    now_iso = datetime.now(timezone.utc).isoformat()
    for seg, items in data_seg.items():
        if not isinstance(items, dict):
            continue
        for sec_id_str, q_data in items.items():
            try:
                sec_id_int = int(sec_id_str)
                sym = sym_map.get(sec_id_int, f"DHAN_{sec_id_str}")
                ltp = float(q_data.get("last_price") or q_data.get("ltp") or 0.0)
                open_p = float(q_data.get("open") or 0.0)
                close_p = float(q_data.get("close") or 0.0)
                high_p = float(q_data.get("high") or 0.0)
                low_p = float(q_data.get("low") or 0.0)
                vol = float(q_data.get("volume") or 0.0)
                chg_pct = float(q_data.get("net_change_percentage") or q_data.get("change_percentage") or 0.0)

                normalized_quotes[sym] = {
                    "symbol": sym,
                    "exchange": "NSE",
                    "provider": "DHAN",
                    "last_price": ltp,
                    "bid": ltp,
                    "ask": ltp,
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": close_p,
                    "volume": vol,
                    "change_pct": round(chg_pct, 2),
                    "event_timestamp": now_iso,
                    "received_timestamp": now_iso,
                    "data_mode": "REAL_TIME",
                }
            except Exception:
                continue

    return jsonify({
        "status": "success",
        "provider": "DHAN",
        "count": len(normalized_quotes),
        "quotes": normalized_quotes,
        "timestamp": now_iso,
    })


@dhan_blueprint.route("/api/dhan/instruments", methods=["GET"])
def api_dhan_instruments():
    """Returns official Dhan instrument registry."""
    from src.dhan_service import OFFICIAL_DHAN_KEYS
    return jsonify({
        "status": "success",
        "provider": "DHAN",
        "count": len(OFFICIAL_DHAN_KEYS),
        "instruments": OFFICIAL_DHAN_KEYS,
    })


@dhan_blueprint.route("/api/dhan/sync-credentials", methods=["POST"])
@dhan_blueprint.route("/api/brokers/dhan/configure", methods=["POST"])
@dhan_blueprint.route("/api/brokers/dhan/reauth", methods=["POST"])
def api_dhan_sync_credentials():
    """Applies and saves Dhan credentials to memory and encrypted vault."""
    from src.dhan_service import global_dhan_service
    from src.dhan_broker_adapter import dhan_broker_adapter
    from src.secrets_manager import SecretsManager

    data = request.get_json(silent=True) or {}
    client_id = str(data.get("client_id") or data.get("clientId") or "").strip()
    access_token = str(data.get("access_token") or data.get("accessToken") or "").strip()

    if not client_id or not access_token:
        return jsonify({"status": "error", "message": "Both client_id and access_token are required."}), 400

    global_dhan_service.client_id = client_id
    global_dhan_service.access_token = access_token
    os.environ["DHAN_CLIENT_ID"] = client_id
    os.environ["DHAN_ACCESS_TOKEN"] = access_token

    # Reauthenticate on adapter
    reauth_res = dhan_broker_adapter.reauthenticate(client_id, access_token)
    if not reauth_res.get("success", True) and reauth_res.get("status") == "AUTH_FAILED":
        return jsonify({
            "status": "error",
            "error": "AUTH_FAILED",
            "message": reauth_res.get("message", "Validation with Dhan HQ API failed (HTTP 401)."),
        }), 400

    val = global_dhan_service.validate_token(force=True)
    if not val.get("valid"):
        return jsonify({
            "status": "error",
            "message": val.get("message", "Validation with Dhan HQ API failed."),
        }), 400

    try:
        sm = SecretsManager()
        enc_cid = sm.encrypt_secret(client_id)
        enc_tok = sm.encrypt_secret(access_token)
        now_iso = datetime.now(timezone.utc).isoformat()
        db.safe_execute(
            """
            INSERT OR REPLACE INTO broker_credentials (
                credential_id, provider_id, account_name, encrypted_api_key, encrypted_secret_key,
                allow_read, allow_trade, allow_withdraw, created_at, last_validated_at, status
            ) VALUES ('cred_dhan_primary', 'dhan', 'Dhan Primary Account', ?, ?, 1, 1, 0, ?, ?, 'CONNECTED')
            """,
            (enc_cid, enc_tok, now_iso, now_iso),
        )
    except Exception as db_err:
        logger.warning(f"Could not persist Dhan token in DB: {db_err}")

    logger.info("Dhan credentials configured and validated successfully.")
    return jsonify({
        "status": "success",
        "connected": True,
        "broker": "DHAN",
        "client_id": client_id[:4] + "****" if len(client_id) >= 4 else client_id,
        "message": "Dhan credentials validated and saved successfully. Trading unlocked.",
    })


@dhan_blueprint.route("/api/brokers/dhan/status", methods=["GET"])
@dhan_blueprint.route("/api/market-data/dhan/status", methods=["GET"])
@dhan_blueprint.route("/api/market-data/status", methods=["GET"])
def api_brokers_dhan_status():
    """Returns official connection health and telemetry for Dhan HQ v2 feed.
    Uses market_data_gateway.gateway_client and DhanFeedManager as authoritative source.
    """
    from market_data_gateway.gateway_client import gateway_client
    from src.dhan_feed_manager import global_dhan_feed_manager
    from src.dhan_service import global_dhan_service
    from src.dhan_broker_adapter import dhan_broker_adapter

    ACTIVE_STATES = {"CONNECTED", "MARKET_CLOSED", "LIVE", "STALE", "LIVE_DATA_AVAILABLE", "SUBSCRIPTION_SENT"}

    try:
        gw_available = gateway_client.is_gateway_available()
        dhan_health = None
        if gw_available:
            try:
                providers = gateway_client.get_provider_health()
                dhan_health = next(
                    (p for p in providers if p.get("provider_id") in ("dhan_ws", "dhan")),
                    None,
                )
            except Exception:
                dhan_health = None

        feed_mgr_status = global_dhan_feed_manager.get_status()

        # Determine consolidated status
        raw_status = "DISCONNECTED"
        if getattr(dhan_broker_adapter, "_auth_failed", False):
            raw_status = "AUTH_FAILED"
        elif dhan_health and dhan_health.get("status") in ACTIVE_STATES:
            raw_status = dhan_health.get("status")
        elif feed_mgr_status.get("status") in ACTIVE_STATES:
            raw_status = feed_mgr_status.get("status")
        elif global_dhan_service.is_authenticated and dhan_broker_adapter.is_authenticated:
            raw_status = "CONNECTED" if feed_mgr_status.get("socket_connected") else "STARTING"
        else:
            raw_status = "AUTH_REQUIRED"

        # Canonicalize provider to 'dhan'
        subscribed_count = max(
            len(global_dhan_feed_manager._subscribed_instruments),
            dhan_health.get("subscribed_symbols", 0) if dhan_health else 0
        )
        ticks_count = max(
            feed_mgr_status.get("ticks_received", 0),
            dhan_health.get("ticks_received", 0) if dhan_health else 0
        )
        last_tick = feed_mgr_status.get("last_tick_at") or (dhan_health.get("last_tick_time") if dhan_health else None)
        latency = feed_mgr_status.get("freshness_ms") or (dhan_health.get("latency_ms") if dhan_health else None)
        err_msg = (
            "Dhan authentication required. Previous API call returned 401 Unauthorized."
            if raw_status == "AUTH_FAILED"
            else (feed_mgr_status.get("error_message") or (dhan_health.get("message") if dhan_health else None))
        )

        return jsonify({
            "provider": "dhan",
            "account": "dhan_primary",
            "status": raw_status,
            "socket_connected": raw_status in ACTIVE_STATES,
            "data_api_access": "AVAILABLE" if (global_dhan_service.is_authenticated and raw_status != "AUTH_FAILED") else "UNAVAILABLE",
            "execution_mode": "PAPER",
            "latency_ms": latency,
            "source": "gateway",
            "error_count": feed_mgr_status.get("error_count", 0),
            "last_tick_time": last_tick,
            "subscribed_symbols": subscribed_count,
            "message": err_msg,
            # Frontend compatibility fields
            "subscribed_instruments": subscribed_count,
            "last_tick_at": last_tick,
            "ticks_received": ticks_count,
            "freshness_ms": latency,
            "error_message": err_msg,
        }), 200

    except Exception as e:
        logger.error(f"[DHAN LIVE] Error in GET /api/brokers/dhan/status: {e}")
        return jsonify({
            "provider": "dhan",
            "account": "dhan_primary",
            "status": "DISCONNECTED",
            "socket_connected": False,
            "data_api_access": "UNAVAILABLE",
            "execution_mode": "PAPER",
            "latency_ms": None,
            "source": "gateway",
            "error_count": 0,
            "last_tick_time": None,
            "subscribed_symbols": 0,
            "message": f"Dhan status note: {e}",
            "subscribed_instruments": 0,
            "last_tick_at": None,
            "ticks_received": 0,
            "freshness_ms": None,
            "error_message": str(e),
        }), 200


@dhan_blueprint.route("/api/brokers/dhan/test", methods=["POST"])
def api_brokers_dhan_test():
    """Runs a non-polluting REST smoke test against /v2/marketfeed/ltp."""
    from src.dhan_service import global_dhan_service
    data = request.get_json(silent=True) or {}
    sec_id = data.get("security_id", 13)
    seg = data.get("exchange_segment", "IDX_I")
    res = global_dhan_service.test_rest_connection(security_id=sec_id, exchange_segment=seg)
    return jsonify(res), (200 if res.get("success") else 400)


@dhan_blueprint.route("/api/brokers/dhan/connect", methods=["POST"])
def api_brokers_dhan_connect():
    """Initiates live Dhan WebSocket feed."""
    from src.dhan_feed_manager import global_dhan_feed_manager
    try:
        import asyncio
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.create_task(global_dhan_feed_manager.start())
        else:
            loop.run_until_complete(global_dhan_feed_manager.start())
    except Exception:
        pass
    return jsonify({"status": "CONNECTING", "provider": "dhan", "account": "dhan_primary"}), 200


@dhan_blueprint.route("/api/brokers/dhan/disconnect", methods=["POST"])
def api_brokers_dhan_disconnect():
    """Terminates live Dhan WebSocket feed."""
    from src.dhan_feed_manager import global_dhan_feed_manager
    try:
        import asyncio
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.create_task(global_dhan_feed_manager.stop())
        else:
            loop.run_until_complete(global_dhan_feed_manager.stop())
    except Exception:
        pass
    return jsonify({"status": "DISCONNECTED", "provider": "dhan", "account": "dhan_primary"}), 200


@dhan_blueprint.route("/api/market-data/dhan/quotes", methods=["GET"])
def api_market_data_dhan_quotes():
    """Returns normalized quotes for requested or subscribed Dhan instruments."""
    from market_data_gateway.gateway_client import gateway_client
    from src.dhan_feed_manager import global_dhan_feed_manager
    from src.dhan_service import global_dhan_service
    from src.symbol_master import symbol_master

    DEFAULT_SYMBOLS = ["RELIANCE", "HDFCBANK", "INFY", "TCS", "ICICIBANK", "SBIN", "NIFTY", "BANKNIFTY"]
    symbols_param = request.args.get("symbols", "")
    if symbols_param:
        syms = [s.strip().upper() for s in symbols_param.split(",") if s.strip()]
    else:
        syms = DEFAULT_SYMBOLS

    # Resolve each symbol in Dhan Feed Manager & Symbol Master
    for sym in syms:
        meta = global_dhan_service.resolve_symbol(sym)
        if not meta:
            c_inst = symbol_master.resolve(sym)
            if c_inst:
                meta = global_dhan_service.resolve_symbol(c_inst.display_symbol)
        if meta:
            sec_id = str(meta["security_id"])
            seg = meta.get("exchange_segment", "NSE_EQ")
            global_dhan_feed_manager.register_symbol_meta(sym, seg, sec_id)

    quotes: Dict[str, Any] = {}
    
    # 1. Fetch from Gateway snapshot
    if gateway_client.is_gateway_available() and syms:
        gateway_client.subscribe(syms, reason="WATCHLIST", source="dhan_live_tab")
        gw_quotes = gateway_client.get_snapshot(syms)
        for sym, q in gw_quotes.items():
            if isinstance(q, dict):
                # Ensure canonical provider
                q_copy = dict(q)
                if q_copy.get("provider") == "dhan_ws":
                    q_copy["provider"] = "dhan"
                quotes[sym] = q_copy

    # 2. Merge in DhanFeedManager cached quotes
    cached_ticks = global_dhan_feed_manager.get_cached_quotes()
    for sym, tick in cached_ticks.items():
        if sym in syms or not syms:
            quotes[sym] = tick

    return jsonify({
        "status": "success",
        "count": len(quotes),
        "quotes": quotes,
        "provider": "dhan",
        "source": "gateway",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }), 200


# ============================================================================
@dhan_blueprint.route("/api/dhan/status", methods=["GET"])
def api_dhan_get_status():
    """Returns authoritative status and connectivity of Dhan HQ API v2 / Sandbox."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        is_auth = dhan_broker_adapter.is_authenticated
        cid = dhan_broker_adapter.client_id
        cid_masked = (cid[:4] + "..." + cid[-4:]) if len(cid) >= 8 else (cid if cid else "SANDBOX" if is_auth else "NOT_CONFIGURED")
        base_url = dhan_broker_adapter.base_url
        env_mode = "SANDBOX" if "sandbox" in base_url.lower() else "LIVE"

        funds_summary = {
            "available": 0.0,
            "utilized": 0.0,
            "collateral": 0.0,
            "withdrawable": 0.0
        }
        if is_auth:
            try:
                fl = dhan_broker_adapter.get_fund_limits()
                if isinstance(fl, dict) and ("dhanClientId" in fl or "availMargin" in fl or "availabelBalance" in fl):
                    funds_summary["available"] = float(fl.get("availMargin") or fl.get("availabelBalance") or 0.0)
                    funds_summary["utilized"] = float(fl.get("utilizedAmount") or 0.0)
                    funds_summary["collateral"] = float(fl.get("collateralAmount") or 0.0)
                    funds_summary["withdrawable"] = float(fl.get("withdrawableBalance") or 0.0)
            except Exception as fe:
                logger.debug(f"Dhan fund limit probe note: {fe}")

        return jsonify({
            "status": "success",
            "connected": is_auth,
            "broker": "DHAN",
            "brokerName": f"Dhan HQ API v2 ({env_mode})",
            "environment": env_mode,
            "baseUrl": base_url,
            "clientId": cid,
            "clientIdMasked": cid_masked,
            "hasToken": bool(dhan_broker_adapter.access_token),
            "tradingMode": getattr(config, "TRADING_MODE", "PAPER"),
            "supportedMarkets": ["NSE Cash", "NSE F&O", "BSE Cash", "MCX Commodities", "NFO Options"],
            "funds": funds_summary,
            "positionsCount": len(dhan_broker_adapter.positions),
            "ordersCount": len(dhan_broker_adapter.orders),
            "timestamp": datetime.now(timezone.utc).isoformat()
        }), 200
    except Exception as e:
        logger.error(f"Error in GET /api/dhan/status: {e}")
        return jsonify({"status": "error", "connected": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/ping", methods=["POST"])
def api_dhan_ping():
    """Diagnostic ping endpoint for Dhan HQ API v2 / Sandbox."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        if not dhan_broker_adapter.is_authenticated:
            return jsonify({
                "success": False,
                "connected": False,
                "message": "Dhan Access Token not configured. Please enter your Access Token in Settings -> Brokers."
            }), 400

        t0 = time.perf_counter()
        # Diagnostic check: Try orders endpoint (canonical sandbox check) then fund limits
        resp = dhan_broker_adapter._make_request("GET", "orders")
        if not isinstance(resp, list) and isinstance(resp, dict) and resp.get("status") == "error":
            resp = dhan_broker_adapter.get_fund_limits()
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)

        is_success = isinstance(resp, list) or (isinstance(resp, dict) and not resp.get("error") and not resp.get("status") == "error") or ("dhanClientId" in resp if isinstance(resp, dict) else False)
        env_mode = "SANDBOX" if "sandbox" in dhan_broker_adapter.base_url.lower() else "LIVE"

        if is_success:
            return jsonify({
                "success": True,
                "connected": True,
                "latencyMs": latency_ms,
                "environment": env_mode,
                "baseUrl": dhan_broker_adapter.base_url,
                "clientId": dhan_broker_adapter.client_id,
                "message": f"Dhan HQ {env_mode} API ping successful ({latency_ms}ms). Endpoint {dhan_broker_adapter.base_url} verified active."
            }), 200
        else:
            err_msg = str(resp.get("message") or resp.get("errorMessage") or resp.get("error") or "Unexpected response")
            return jsonify({
                "success": False,
                "connected": False,
                "latencyMs": latency_ms,
                "environment": env_mode,
                "baseUrl": dhan_broker_adapter.base_url,
                "message": f"Dhan API returned: {err_msg}"
            }), 400
    except Exception as e:
        logger.error(f"Error in POST /api/dhan/ping: {e}")
        return jsonify({"success": False, "connected": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/credentials", methods=["POST"])
def api_dhan_save_credentials():
    """Securely stores encrypted Dhan HQ access token and client ID."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        data = request.get_json() or {}
        access_token = str(data.get("access_token", "")).strip()
        client_id = str(data.get("client_id", "")).strip()
        base_url = str(data.get("base_url", "")).strip()
        is_sandbox = data.get("is_sandbox")

        if not access_token:
            return jsonify({"success": False, "message": "Dhan Access Token is required."}), 400

        res = dhan_broker_adapter.store_credentials_in_vault(
            client_id=client_id,
            access_token=access_token,
            base_url=base_url or None,
            is_sandbox=is_sandbox,
        )
        return jsonify({
            "success": True,
            "message": "Dhan credentials securely saved and encrypted in vault.",
            "credential": res
        }), 200
    except Exception as e:
        logger.error(f"Error in POST /api/dhan/credentials: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/disconnect", methods=["POST"])
def api_dhan_disconnect():
    """Disconnects Dhan broker credentials from active memory and vault."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        dhan_broker_adapter.client_id = ""
        dhan_broker_adapter.access_token = ""
        db.safe_execute(
            "UPDATE broker_credentials SET status = 'DISCONNECTED' WHERE provider_id = 'dhan'"
        )
        return jsonify({
            "success": True,
            "message": "Dhan HQ broker disconnected safely."
        }), 200
    except Exception as e:
        logger.error(f"Error in POST /api/dhan/disconnect: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/funds", methods=["GET"])
def api_dhan_get_funds():
    """Fetches real-time funds and margin limits from Dhan HQ API v2."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        data = dhan_broker_adapter.get_fund_limits()
        return jsonify({"success": True, "data": data}), 200
    except Exception as e:
        logger.error(f"Error in GET /api/dhan/funds: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/profile", methods=["GET"])
def api_dhan_get_profile():
    """Fetches user profile details from Dhan HQ API v2."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        data = dhan_broker_adapter.get_profile()
        return jsonify({"success": True, "data": data}), 200
    except Exception as e:
        logger.error(f"Error in GET /api/dhan/profile: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/holdings", methods=["GET"])
def api_dhan_get_holdings():
    """Fetches equity portfolio holdings from Dhan HQ API v2 (empty list if none)."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        data = dhan_broker_adapter.get_holdings()
        return jsonify({"success": True, "holdings": data, "count": len(data)}), 200
    except Exception as e:
        logger.error(f"Error in GET /api/dhan/holdings: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/positions", methods=["GET"])
def api_dhan_get_positions():
    """Fetches open positions from Dhan HQ API v2."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        data = dhan_broker_adapter.get_positions()
        return jsonify({"success": True, "positions": data, "count": len(data)}), 200
    except Exception as e:
        logger.error(f"Error in GET /api/dhan/positions: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@dhan_blueprint.route("/api/dhan/orders", methods=["GET"])
def api_dhan_get_orders():
    """Fetches order book from Dhan HQ API v2."""
    try:
        from src.dhan_broker_adapter import dhan_broker_adapter
        data = dhan_broker_adapter.get_orders()
        return jsonify({"success": True, "orders": data, "count": len(data)}), 200
    except Exception as e:
        logger.error(f"Error in GET /api/dhan/orders: {e}")
        return jsonify({"success": False, "error": str(e)}), 500

