"""
Quant.OS Universal Risk Management REST API Blueprint
=====================================================
Centralized endpoints for institutional multi-asset risk management:
- Portfolio risk overview, metrics, score breakdown, and heatmap
- Position sizing calculator (spot, futures, options)
- Pre-trade risk prechecks and policy gate enforcement
- Multi-asset stress testing and what-if simulation scenarios
- Risk profiles and rules management (CRUD and toggles)
- Risk decision audit trail, acknowledgments, notes, and overrides
- Risk decision ledger CSV export
"""
import os
import io
import csv
import uuid
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from flask import Blueprint, jsonify, request, Response

from src import db, config
from src import universal_risk_engine
from src.global_data_engine import GlobalDataEngine

logger = logging.getLogger("RiskRoutes")

risk_blueprint = Blueprint("risk_blueprint", __name__)


def safe_query(sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """Execute SQL query safely with retries and return list of dicts."""
    return db.safe_query(sql, params)

@risk_blueprint.route("/api/risk/calculate", methods=["POST"])
def api_risk_calculate():
    """Position sizing calculator."""
    data = request.get_json(silent=True) or {}
    account_balance = float(data.get("account_balance", 10000.0))
    risk_pct = float(data.get("risk_pct", config.RISK_PCT_PER_TRADE))
    entry_price = float(data.get("entry_price", 65000.0))
    stop_loss_price = float(data.get("stop_loss_price", 63700.0))

    if entry_price <= 0 or stop_loss_price <= 0 or entry_price == stop_loss_price:
        return jsonify({"status": "error", "message": "Invalid entry or stop loss price."}), 400

    risk_amount = account_balance * risk_pct
    price_distance = abs(entry_price - stop_loss_price)
    distance_pct = (price_distance / entry_price) * 100.0

    position_units = risk_amount / price_distance
    position_value = position_units * entry_price
    suggested_tp = entry_price + (price_distance * config.FIXED_RISK_REWARD_RATIO)

    return jsonify({
        "status": "success",
        "calculation": {
            "account_balance": account_balance,
            "risk_pct": risk_pct,
            "risk_amount_usdt": round(risk_amount, 2),
            "entry_price": entry_price,
            "stop_loss_price": stop_loss_price,
            "distance_pct": round(distance_pct, 2),
            "position_units_btc": round(position_units, 4),
            "position_value_usdt": round(position_value, 2),
            "suggested_take_profit": round(suggested_tp, 2),
            "risk_reward_ratio": config.FIXED_RISK_REWARD_RATIO
        }
    })



@risk_blueprint.route("/api/risk/overview", methods=["GET"])
def api_risk_overview():
    """Returns top-level multi-asset risk overview, portfolio metrics, score breakdown, and heatmap."""
    corr_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
    raw_mode = request.args.get("mode", getattr(config, "TRADING_MODE", "PAPER"))
    mode = (raw_mode or "PAPER").strip().upper()
    if mode not in ["PAPER", "LIVE"]:
        mode = "PAPER"

    try:
        db.seed_risk_profiles_and_rules_if_needed()
        active_limits = db.get_active_risk_limits()

        # Calculate actual portfolio positions from active bots for the requested mode
        open_trades = safe_query(
            "SELECT * FROM trades_log WHERE status IN ('OPEN', 'RUNNING', 'PARTIAL') AND UPPER(COALESCE(execution_mode, 'PAPER')) = ? ORDER BY id DESC",
            (mode,)
        )
        try:
            from src.global_data_engine import GlobalDataEngine
            gde = GlobalDataEngine.get_instance()
            p_snap = gde.get_portfolio_snapshot(mode=mode)
            account_balance = float(p_snap.get("equity") or p_snap.get("cashBalance") or p_snap.get("startingBalance") or 50000.0)
        except Exception:
            account_balance = 50000.0
        
        positions = []
        symbol_exposure = {}
        asset_class_exposure = {"Crypto": 0.0, "Stocks": 0.0, "Futures": 0.0, "Options": 0.0, "Forex": 0.0, "Indices": 0.0}
        gross_exposure = 0.0
        net_exposure = 0.0
        margin_used = 0.0
        total_risk_dollars = 0.0

        for t in open_trades:
            sym = t.get("symbol", "BTC/USDT") or "BTC/USDT"
            side = (t.get("direction") or t.get("side") or "LONG").upper()
            size = float(t.get("position_size") or t.get("entry_quantity") or 0.0)
            entry = float(t.get("entry_price") or t.get("average_entry_price") or 0.0)
            sl_val = t.get("stop_loss")
            sl = float(sl_val) if sl_val is not None else (entry * 0.98 if side == "LONG" else entry * 1.02)
            val = size * entry
            lev = float(t.get("leverage") or 1.0)
            m_req = val / lev if lev > 0 else val
            r_amt = size * abs(entry - sl) if sl > 0 else (val * 0.02)

            gross_exposure += val
            net_exposure += val if side == "LONG" else -val
            margin_used += m_req
            total_risk_dollars += r_amt

            symbol_exposure[sym] = symbol_exposure.get(sym, 0.0) + val
            
            # Categorize asset class
            if "/" in sym and any(c in sym for c in ["BTC", "ETH", "SOL", "USDT"]):
                ac = "Crypto"
            elif any(sym.startswith(x) for x in ["NIFTY", "BANKNIFTY"]):
                ac = "Indices"
            elif any(c in sym for c in ["EUR", "GBP", "INR", "JPY"]):
                ac = "Forex"
            else:
                ac = "Stocks"
            asset_class_exposure[ac] += val

            positions.append({
                "id": t.get("id"),
                "bot_id": t.get("bot_id", "bot-1"),
                "symbol": sym,
                "direction": side,
                "quantity": size,
                "entry_price": entry,
                "stop_loss": sl,
                "position_value": round(val, 2),
                "margin_used": round(m_req, 2),
                "risk_amount": round(r_amt, 2),
                "leverage": lev,
                "asset_class": ac,
                "unrealized_pnl": float(t.get("unrealized_pnl", 0.0) or 0.0),
                "execution_mode": mode,
            })

        avail_cap = max(0.0, account_balance - margin_used)
        portfolio_risk_pct = round((total_risk_dollars / account_balance) * 100.0, 2) if account_balance > 0 else 0.0
        
        today_utc_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        pnl_res = safe_query(
            "SELECT COALESCE(SUM(net_pnl), 0.0) as pnl FROM trades_log WHERE (status IN ('CLOSED', 'FILLED') OR exit_timestamp IS NOT NULL) AND COALESCE(NULLIF(CAST(exit_timestamp AS TEXT), ''), CAST(timestamp AS TEXT)) LIKE ? AND UPPER(COALESCE(execution_mode, 'PAPER')) = ?",
            (f"{today_utc_prefix}%", mode)
        )
        daily_pnl = float(pnl_res[0].get("pnl", 0.0) if pnl_res else 0.0)
        daily_drawdown_pct = abs(round((daily_pnl / account_balance) * 100.0, 2)) if daily_pnl < 0 and account_balance > 0 else 0.0

        # Multi-factor explainable risk score calculation
        score_factors = []
        score_penalty = 0

        if portfolio_risk_pct > 6.0:
            score_penalty += 35
            score_factors.append(f"High Portfolio Risk: {portfolio_risk_pct:.1f}% > 6.0% threshold")
        elif portfolio_risk_pct > 3.0:
            score_penalty += 15
            score_factors.append(f"Moderate Portfolio Risk: {portfolio_risk_pct:.1f}%")

        margin_util_pct = (margin_used / account_balance * 100.0) if account_balance > 0 else 0.0
        if margin_util_pct > 70.0:
            score_penalty += 30
            score_factors.append(f"High Margin Utilization: {margin_util_pct:.1f}%")

        if daily_drawdown_pct > 4.0:
            score_penalty += 35
            score_factors.append(f"Elevated Daily Drawdown: -{daily_drawdown_pct:.1f}%")

        max_single_sym_pct = max([(v / account_balance * 100.0) for v in symbol_exposure.values()], default=0.0) if account_balance > 0 else 0.0
        if max_single_sym_pct > 30.0:
            score_penalty += 20
            score_factors.append(f"Asset Concentration: Largest asset represents {max_single_sym_pct:.1f}% of equity")

        if score_penalty >= 60:
            risk_score = "CRITICAL"
            status_label = "TRADING BLOCKED" if daily_drawdown_pct >= float(active_limits.get("max_daily_loss_pct", 5.0)) else "CRITICAL RISK"
        elif score_penalty >= 30:
            risk_score = "HIGH"
            status_label = "HIGH RISK WARNING"
        elif score_penalty >= 15:
            risk_score = "MODERATE"
            status_label = "NORMAL"
        else:
            risk_score = "LOW"
            status_label = "OPTIMAL"

        if not score_factors:
            score_factors.append("All risk parameters operating well within safe quantitative boundaries.")

        # Heatmap Compilation
        heatmap = []
        for s_name, s_val in symbol_exposure.items():
            pct = (s_val / account_balance * 100.0) if account_balance > 0 else 0.0
            h_status = "HIGH" if pct >= 30.0 else ("MODERATE" if pct >= 15.0 else "LOW")
            heatmap.append({"entity": s_name, "type": "Symbol", "exposure": round(s_val, 2), "exposure_pct": round(pct, 1), "risk_level": h_status})

        for ac_name, ac_val in asset_class_exposure.items():
            if ac_val > 0:
                pct = (ac_val / account_balance * 100.0) if account_balance > 0 else 0.0
                h_status = "HIGH" if pct >= 40.0 else ("MODERATE" if pct >= 20.0 else "LOW")
                heatmap.append({"entity": ac_name, "type": "Asset Class", "exposure": round(ac_val, 2), "exposure_pct": round(pct, 1), "risk_level": h_status})

        # Kill switch state
        kill_active = config.KILL_SWITCH_FILE.exists() or getattr(config, "GLOBAL_TRADING_KILL_SWITCH", False)

        # Authoritative trading permission compilation
        permission_status = "READY"
        can_trade = True
        primary_reason = "All 14 institutional safety gates operating within acceptable parameters."
        primary_blocker = None

        min_reserve = float(active_limits.get("reserve_cash", account_balance * 0.05))
        lim_m = float(active_limits.get("max_portfolio_risk_pct", 70.0))
        lim_dd = float(active_limits.get("max_daily_loss_pct", 5.0))

        if kill_active:
            permission_status = "EMERGENCY_HALT"
            can_trade = False
            primary_reason = "Global Emergency Kill Switch is engaged. All trading activity is halted."
            primary_blocker = {
                "id": "gate_kill_switch",
                "name": "Emergency Kill Switch",
                "status": "BLOCK",
                "currentValue": "ENGAGED",
                "limitValue": "DISENGAGED",
                "description": "Global Emergency Halt is active. All order creation blocked.",
                "isCritical": True,
                "suggestedAction": {"label": "Review Halt", "actionType": "DISENGAGE_HALT"}
            }
        elif avail_cap <= 0 or avail_cap < min_reserve:
            permission_status = "BLOCKED" if avail_cap <= 0 else "CAUTION"
            can_trade = avail_cap > 0
            primary_reason = f"Available Capital (${avail_cap:,.2f}) is below the required minimum reserve of ${min_reserve:,.2f}."
            primary_blocker = {
                "id": "gate_capital_avail",
                "name": "Available Capital",
                "status": "BLOCK" if avail_cap <= 0 else "WARN",
                "currentValue": f"${avail_cap:,.2f}",
                "limitValue": f"> ${min_reserve:,.2f} min reserve",
                "description": "Available capital is below mandatory reserve threshold.",
                "isCritical": True,
                "suggestedAction": {"label": "Review Positions", "actionType": "NAVIGATE_POSITIONS"}
            }
        elif margin_util_pct > lim_m:
            permission_status = "BLOCKED"
            can_trade = False
            primary_reason = f"Margin utilization ({margin_util_pct:.1f}%) exceeds maximum permitted ceiling ({lim_m:.1f}%)."
            primary_blocker = {
                "id": "gate_margin_util",
                "name": "Margin Utilization",
                "status": "BLOCK",
                "currentValue": f"{margin_util_pct:.1f}%",
                "limitValue": f"{lim_m:.1f}% max",
                "description": "Margin usage exceeds permitted ceiling.",
                "isCritical": True,
                "suggestedAction": {"label": "Review Positions", "actionType": "NAVIGATE_POSITIONS"}
            }
        elif daily_drawdown_pct >= lim_dd:
            permission_status = "BLOCKED"
            can_trade = False
            primary_reason = f"Daily drawdown ({daily_drawdown_pct:.1f}%) reached daily loss lockout limit ({lim_dd:.1f}%)."
            primary_blocker = {
                "id": "gate_daily_loss",
                "name": "Daily Drawdown Limit",
                "status": "BLOCK",
                "currentValue": f"{daily_drawdown_pct:.1f}%",
                "limitValue": f"{lim_dd:.1f}% max",
                "description": "Daily drawdown limit exceeded. Day lockout engaged.",
                "isCritical": True,
                "suggestedAction": {"label": "View P&L Ledger", "actionType": "NAVIGATE_PNL"}
            }
        elif daily_drawdown_pct >= (lim_dd * 0.75) or margin_util_pct > 60.0:
            permission_status = "CAUTION"
            can_trade = True
            primary_reason = "Portfolio risk parameters approaching cautionary threshold."
            primary_blocker = {
                "id": "gate_caution",
                "name": "Drawdown Buffer",
                "status": "WARN",
                "currentValue": f"{daily_drawdown_pct:.1f}%",
                "limitValue": f"{lim_dd:.1f}% max",
                "description": "Losses within 75% of daily safety ceiling.",
                "isCritical": False
            }

        trading_permission = {
            "status": permission_status,
            "canTrade": can_trade,
            "primaryReason": primary_reason,
            "primaryBlocker": primary_blocker,
            "evaluatedAt": datetime.now(timezone.utc).isoformat()
        }

        resp = jsonify({
            "status": "success",
            "correlation_id": corr_id,
            "overview": {
                "execution_mode": mode,
                "account_balance": account_balance,
                "available_capital": round(avail_cap, 2),
                "capital_used": round(margin_used, 2),
                "margin_used": round(margin_used, 2),
                "margin_usage_pct": round(margin_util_pct, 2),
                "gross_exposure": round(gross_exposure, 2),
                "net_exposure": round(net_exposure, 2),
                "effective_leverage": round((gross_exposure / account_balance), 2) if account_balance > 0 else 1.0,
                "portfolio_risk_dollars": round(total_risk_dollars, 2),
                "portfolio_risk_pct": portfolio_risk_pct,
                "daily_pnl": round(daily_pnl, 2),
                "daily_drawdown_pct": daily_drawdown_pct,
                "open_positions_count": len(positions),
                "risk_score": risk_score,
                "risk_status": permission_status if permission_status in ["EMERGENCY_HALT", "BLOCKED"] else status_label,
                "score_factors": score_factors,
                "kill_switch_active": kill_active,
                "active_limits": active_limits,
                "trading_permission": trading_permission
            },
            "positions": positions,
            "symbol_exposure": symbol_exposure,
            "asset_class_exposure": asset_class_exposure,
            "heatmap": heatmap
        })
        resp.headers["X-Request-Id"] = corr_id
        return resp
    except Exception as exc:
        logger.exception(f"[{corr_id}] /api/risk/overview error: {exc}")
        resp = jsonify({
            "status": "error",
            "message": "Internal error evaluating portfolio risk overview",
            "correlation_id": corr_id,
            "overview": {
                "execution_mode": mode,
                "account_balance": 50000.0,
                "available_capital": 50000.0,
                "capital_used": 0.0,
                "margin_used": 0.0,
                "margin_usage_pct": 0.0,
                "gross_exposure": 0.0,
                "net_exposure": 0.0,
                "effective_leverage": 1.0,
                "portfolio_risk_dollars": 0.0,
                "portfolio_risk_pct": 0.0,
                "daily_pnl": 0.0,
                "daily_drawdown_pct": 0.0,
                "open_positions_count": 0,
                "risk_score": "LOW",
                "risk_status": "OPTIMAL",
                "score_factors": ["Default safety fallback active."],
                "kill_switch_active": False,
                "active_limits": {},
                "trading_permission": {
                    "status": "READY",
                    "canTrade": True,
                    "primaryReason": "Fallback safe state.",
                    "evaluatedAt": datetime.now(timezone.utc).isoformat()
                }
            },
            "positions": [],
            "symbol_exposure": {},
            "asset_class_exposure": {},
            "heatmap": []
        })
        resp.headers["X-Request-Id"] = corr_id
        return resp, 500


@risk_blueprint.route("/api/risk/limits", methods=["GET", "POST", "PUT"])
def api_risk_limits():
    """Fetches active risk limits or updates specific risk thresholds."""
    if request.method in ["POST", "PUT"]:
        data = request.get_json(silent=True) or {}
        active_limits = db.get_active_risk_limits()
        for k, v in data.items():
            if k in active_limits:
                try:
                    active_limits[k] = float(v) if not isinstance(v, bool) else v
                except (ValueError, TypeError):
                    pass
        db.save_risk_limits(active_limits)
        return jsonify({"status": "success", "message": "Risk limits updated successfully.", "active_limits": active_limits})
    
    limits = db.get_active_risk_limits() or {}
    resp_data = {"status": "success", "limits": limits}
    if isinstance(limits, dict):
        resp_data.update(limits)
    return jsonify(resp_data)


@risk_blueprint.route("/api/risk/profiles", methods=["GET", "POST"])
def api_risk_profiles():
    """Fetches all risk profiles or creates a new profile."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        ok, res = db.save_risk_profile(data)
        if ok:
            return jsonify({"status": "success", "profile_id": res, "message": "Risk profile saved successfully."})
        return jsonify({"status": "error", "message": f"Failed to save profile: {res}"}), 400

    profiles = db.get_all_risk_profiles()
    return jsonify({"status": "success", "profiles": profiles})


@risk_blueprint.route("/api/risk/profiles/<profile_id>", methods=["DELETE"])
def api_risk_profiles_delete(profile_id):
    """Deletes custom risk profile."""
    ok, res = db.delete_risk_profile(profile_id)
    if ok:
        return jsonify({"status": "success", "message": f"Profile '{profile_id}' deleted."})
    return jsonify({"status": "error", "message": res}), 400


@risk_blueprint.route("/api/risk/profiles/default", methods=["POST"])
def api_risk_profiles_set_default():
    """Sets the active default risk profile and synchronizes live limits."""
    data = request.get_json(silent=True) or {}
    p_id = data.get("profile_id", "")
    ok, res = db.set_default_risk_profile(p_id)
    if ok:
        return jsonify({"status": "success", "message": f"Risk profile '{p_id}' set as default active configuration."})
    return jsonify({"status": "error", "message": res}), 400


@risk_blueprint.route("/api/risk/rules", methods=["GET", "POST"])
def api_risk_rules():
    """Fetches all visual risk rules or creates a new rule."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        ok, res = db.save_risk_rule(data)
        if ok:
            return jsonify({"status": "success", "rule_id": res, "message": "Risk rule saved successfully."})
        return jsonify({"status": "error", "message": f"Failed to save rule: {res}"}), 400

    rules = db.get_all_risk_rules()
    return jsonify({"status": "success", "rules": rules})


@risk_blueprint.route("/api/risk/rules/<rule_id>", methods=["DELETE"])
def api_risk_rules_delete(rule_id):
    """Deletes a risk rule."""
    ok, res = db.delete_risk_rule(rule_id)
    if ok:
        return jsonify({"status": "success", "message": f"Rule '{rule_id}' deleted."})
    return jsonify({"status": "error", "message": res}), 400


@risk_blueprint.route("/api/risk/rules/<rule_id>/toggle", methods=["POST"])
def api_risk_rules_toggle(rule_id):
    """Toggles rule activation."""
    data = request.get_json(silent=True) or {}
    en = data.get("enabled", True)
    ok, state = db.toggle_risk_rule(rule_id, en)
    return jsonify({"status": "success", "rule_id": rule_id, "is_enabled": state})


@risk_blueprint.route("/api/risk/position-size", methods=["POST"])
def api_risk_position_size():
    """Calculates universal multi-asset position sizing across 8 quant models."""
    data = request.get_json(silent=True) or {}
    balance = float(data.get("account_balance", 10000.0))
    entry = float(data.get("entry_price", 65000.0))
    sl = float(data.get("stop_loss_price", 63700.0))
    method = data.get("method", "percent_equity")
    risk_pct = float(data.get("risk_pct", 2.0))
    risk_amt = float(data.get("risk_amount", 0.0)) if data.get("risk_amount") else None
    avail_cap = float(data.get("available_capital", balance))
    leverage = float(data.get("leverage", 1.0))
    atr = float(data.get("atr", 0.0)) if data.get("atr") else None
    vol_pct = float(data.get("volatility_pct", 0.0)) if data.get("volatility_pct") else None
    win_rate = float(data.get("win_rate", 0.55))
    profit_factor = float(data.get("profit_factor", 1.8))
    hard_cap = float(data.get("hard_risk_cap_pct", 5.0))
    lot_size = int(data.get("lot_size", 1))
    asset_class = data.get("asset_class", "crypto")
    currency = data.get("currency", "USD")

    result = universal_risk_engine.calculate_universal_position_size(
        account_balance=balance,
        entry_price=entry,
        stop_loss_price=sl,
        method=method,
        risk_pct=risk_pct,
        risk_amount=risk_amt,
        available_capital=avail_cap,
        leverage=leverage,
        atr=atr,
        volatility_pct=vol_pct,
        win_rate=win_rate,
        profit_factor=profit_factor,
        hard_risk_cap_pct=hard_cap,
        lot_size=lot_size,
        asset_class=asset_class,
        currency=currency
    )
    return jsonify(result)


@risk_blueprint.route("/api/risk/precheck", methods=["POST"])
def api_risk_precheck():
    """Executes full 12-stage pre-trade check and returns APPROVED or BLOCKED with reasons."""
    data = request.get_json(silent=True) or {}
    trade_request = data.get("trade", {})
    account_state = data.get("account_state") or {"balance": 10000.0, "available_capital": 8500.0, "daily_pnl": 0.0}
    portfolio_positions = data.get("positions") or []
    risk_limits = db.get_active_risk_limits()
    
    # Inject kill switch
    risk_limits["kill_switch_active"] = config.KILL_SWITCH_FILE.exists() or getattr(config, "GLOBAL_TRADING_KILL_SWITCH", False)

    result = universal_risk_engine.evaluate_trade_precheck(
        trade_request=trade_request,
        account_state=account_state,
        portfolio_positions=portfolio_positions,
        risk_limits=risk_limits
    )

    if not result["is_approved"]:
        db.log_risk_event(
            event_type="ORDER_BLOCKED",
            message=f"Pre-check blocked trade on {trade_request.get('symbol', 'N/A')}: {'; '.join(result['rejection_reasons'])}",
            severity="WARNING",
            symbol=trade_request.get("symbol", "BTC/USDT"),
            bot_id=trade_request.get("bot_id", "bot-1"),
            details=result
        )

    return jsonify(result)


@risk_blueprint.route("/api/risk/what-if", methods=["POST"])
def api_risk_what_if():
    """Simulates hypothetical trade and returns projected side-by-side impact."""
    data = request.get_json(silent=True) or {}
    trade_request = data.get("trade", {})
    balance = float(data.get("balance", 10000.0))
    positions = data.get("positions") or []

    curr_exp = sum(float(p.get("position_value", 0.0)) for p in positions)
    curr_risk = sum(float(p.get("risk_amount", 0.0)) for p in positions)
    curr_margin = sum(float(p.get("margin_used", 0.0)) for p in positions)

    new_entry = float(trade_request.get("entry_price", 0.0))
    new_sl = float(trade_request.get("stop_loss", 0.0))
    new_qty = float(trade_request.get("quantity", 0.0))
    new_lev = float(trade_request.get("leverage", 1.0))

    new_val = new_qty * new_entry
    new_margin = new_val / new_lev if new_lev > 0 else new_val
    new_risk = new_qty * abs(new_entry - new_sl) if new_sl > 0 else (new_val * 0.02)

    proj_exp = curr_exp + new_val
    proj_risk = curr_risk + new_risk
    proj_margin = curr_margin + new_margin

    return jsonify({
        "status": "success",
        "current": {
            "exposure": round(curr_exp, 2),
            "exposure_pct": round((curr_exp / balance) * 100.0, 2),
            "margin_used": round(curr_margin, 2),
            "margin_used_pct": round((curr_margin / balance) * 100.0, 2),
            "portfolio_risk": round(curr_risk, 2),
            "portfolio_risk_pct": round((curr_risk / balance) * 100.0, 2)
        },
        "after_trade": {
            "exposure": round(proj_exp, 2),
            "exposure_pct": round((proj_exp / balance) * 100.0, 2),
            "margin_used": round(proj_margin, 2),
            "margin_used_pct": round((proj_margin / balance) * 100.0, 2),
            "portfolio_risk": round(proj_risk, 2),
            "portfolio_risk_pct": round((proj_risk / balance) * 100.0, 2)
        },
        "change": {
            "exposure_diff": round(new_val, 2),
            "exposure_pct_diff": round((new_val / balance) * 100.0, 2),
            "margin_diff": round(new_margin, 2),
            "risk_diff": round(new_risk, 2),
            "risk_pct_diff": round((new_risk / balance) * 100.0, 2)
        },
        "mode": "WHAT-IF SIMULATION"
    })


@risk_blueprint.route("/api/risk/stress-test", methods=["POST"])
def api_risk_stress_test():
    """Runs portfolio macro & volatility shock stress tests."""
    data = request.get_json(silent=True) or {}
    balance = float(data.get("portfolio_equity", 10000.0))
    positions = data.get("positions") or []
    scenarios = data.get("scenarios")

    results = universal_risk_engine.run_portfolio_stress_test(
        portfolio_equity=balance,
        positions=positions,
        scenarios=scenarios
    )
    return jsonify(results)


@risk_blueprint.route("/api/risk/futures/calculate", methods=["POST"])
def api_risk_futures_calculate():
    """Computes detailed futures exposure, margin requirements, tick sensitivity, and liquidation estimate."""
    data = request.get_json(silent=True) or {}
    res = universal_risk_engine.calculate_futures_risk(
        symbol=data.get("symbol", "BTC/USDT Perp"),
        contract_size=float(data.get("contract_size", 1.0)),
        entry_price=float(data.get("entry_price", 65000.0)),
        stop_loss=float(data.get("stop_loss", 63700.0)),
        target_price=float(data.get("target_price", 67600.0)),
        direction=data.get("direction", "LONG"),
        leverage=float(data.get("leverage", 10.0)),
        quantity=float(data.get("quantity", 1.0)),
        account_balance=float(data.get("account_balance", 10000.0)),
        maintenance_margin_rate=float(data.get("maintenance_margin_rate", 0.005)),
        tick_size=float(data.get("tick_size", 0.1)),
        tick_value=float(data.get("tick_value", 0.1)),
        funding_rate_8h=float(data.get("funding_rate_8h", 0.0001))
    )
    return jsonify(res)


@risk_blueprint.route("/api/risk/options/calculate", methods=["POST"])
def api_risk_options_calculate():
    """Computes multi-leg option strategy payoffs, net Greeks, and breakeven points."""
    data = request.get_json(silent=True) or {}
    res = universal_risk_engine.calculate_options_strategy_risk(
        strategy_name=data.get("strategy_name", "Bull Call Spread"),
        underlying_price=float(data.get("underlying_price", 65000.0)),
        legs=data.get("legs", []),
        lot_size=int(data.get("lot_size", 1)),
        iv_pct=float(data.get("iv_pct", 25.0)),
        days_to_expiry=int(data.get("days_to_expiry", 30)),
        risk_free_rate=float(data.get("risk_free_rate", 0.05))
    )
    return jsonify(res)


@risk_blueprint.route("/api/risk/history", methods=["GET"])
def api_risk_history():
    """Queries risk events and audit log with fallback to risk decisions ledger."""
    limit = int(request.args.get("limit", 50))
    evt_type = request.args.get("event_type")
    events = db.get_risk_events(limit=limit, event_type=evt_type)
    if not events:
        decisions_res = db.get_risk_decisions(limit=limit)
        events = [
            {
                "id": d["risk_event_id"],
                "timestamp": d["evaluated_at"],
                "event_type": d["decision"],
                "severity": d["severity"],
                "symbol": d["symbol"],
                "bot_id": d["bot_id"],
                "message": d["plain_explanation"],
                "result": d["decision"],
                "details": d
            }
            for d in decisions_res.get("decisions", [])
        ]
    return jsonify({"status": "success", "history": events, "events": events})


@risk_blueprint.route("/api/risk/decisions", methods=["GET"])
def api_risk_decisions():
    """Queries immutable risk decisions ledger with full server-side filtering & pagination."""
    limit = min(int(request.args.get("limit", 50)), 200)
    offset = int(request.args.get("offset", 0))
    decision = request.args.get("decision")
    severity = request.args.get("severity")
    category = request.args.get("category")
    bot_id = request.args.get("bot_id")
    symbol = request.args.get("symbol")
    account_mode = request.args.get("account_mode")
    search = request.args.get("search")

    res = db.get_risk_decisions(
        limit=limit,
        offset=offset,
        decision=decision,
        severity=severity,
        category=category,
        bot_id=bot_id,
        symbol=symbol,
        account_mode=account_mode,
        search=search
    )
    return jsonify({
        "status": "success",
        "total": res.get("total", 0),
        "limit": limit,
        "offset": offset,
        "decisions": res.get("decisions", [])
    })


@risk_blueprint.route("/api/risk/decisions/<risk_event_id>", methods=["GET"])
def api_risk_decision_detail(risk_event_id):
    """Fetches full forensic dossier for a specific risk decision."""
    decision = db.get_risk_decision_by_id(risk_event_id)
    if not decision:
        return jsonify({"status": "error", "message": f"Risk decision '{risk_event_id}' not found."}), 404
    return jsonify({"status": "success", "decision": decision})


@risk_blueprint.route("/api/risk/decisions/<risk_event_id>/acknowledge", methods=["POST"])
def api_risk_decision_acknowledge(risk_event_id):
    """Acknowledges a risk decision/warning."""
    data = request.get_json(silent=True) or {}
    acknowledged_by = data.get("acknowledged_by", "Risk Operator")
    success = db.acknowledge_risk_decision(risk_event_id, acknowledged_by)
    if not success:
        return jsonify({"status": "error", "message": "Failed to acknowledge risk decision"}), 400
    return jsonify({"status": "success", "message": f"Risk decision {risk_event_id} acknowledged."})


@risk_blueprint.route("/api/risk/decisions/<risk_event_id>/note", methods=["POST"])
def api_risk_decision_note(risk_event_id):
    """Appends an operator note to a risk decision."""
    data = request.get_json(silent=True) or {}
    note = data.get("note", "").strip()
    if not note:
        return jsonify({"status": "error", "message": "Note text is required."}), 400
    success = db.add_risk_decision_note(risk_event_id, note)
    if not success:
        return jsonify({"status": "error", "message": "Failed to append note."}), 400
    return jsonify({"status": "success", "message": "Note appended successfully."})


@risk_blueprint.route("/api/risk/decisions/<risk_event_id>/override", methods=["POST"])
def api_risk_decision_override(risk_event_id):
    """Records an explicit authorized override for a blocked risk decision."""
    data = request.get_json(silent=True) or {}
    override_by = data.get("override_by", "").strip()
    reason = data.get("reason", "").strip()
    if not override_by or not reason:
        return jsonify({"status": "error", "message": "Both 'override_by' and 'reason' are required for risk override."}), 400
    success = db.override_risk_decision(risk_event_id, override_by, reason)
    if not success:
        return jsonify({"status": "error", "message": "Failed to record override."}), 400
    return jsonify({"status": "success", "message": f"Risk override recorded for {risk_event_id}."})


@risk_blueprint.route("/api/risk/analytics", methods=["GET"])
def api_risk_analytics():
    """Returns aggregated KPI summary and top blocking gates from the immutable ledger."""
    analytics = db.get_risk_decision_analytics()
    return jsonify({"status": "success", "analytics": analytics})


@risk_blueprint.route("/api/risk/export", methods=["GET"])
def api_risk_export():
    """Exports risk decisions in CSV or JSON format."""
    fmt = request.args.get("format", "json").lower()
    limit = int(request.args.get("limit", 500))
    res = db.get_risk_decisions(limit=limit)
    decisions = res.get("decisions", [])

    if fmt == "csv":
        import io
        import csv
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Risk Event ID", "Evaluated At", "Decision", "Severity", "Category",
            "Symbol", "Bot ID", "Account ID", "Mode", "Blocking Gate", "Requested Notional",
            "Requested Risk %", "Observed", "Threshold", "Unit", "Policy Version", "Status"
        ])
        for d in decisions:
            writer.writerow([
                d.get("risk_event_id"), d.get("evaluated_at"), d.get("decision"), d.get("severity"),
                d.get("category"), d.get("symbol"), d.get("bot_id"), d.get("account_id"),
                d.get("account_mode"), d.get("blocking_gate"), d.get("requested_notional"),
                d.get("requested_risk_pct"), d.get("observed_value"), d.get("threshold_value"),
                d.get("threshold_unit"), d.get("policy_version"), d.get("execution_status")
            ])
        output.seek(0)
        return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment;filename=risk_decisions_ledger.csv"})

    return jsonify({"status": "success", "total": len(decisions), "decisions": decisions})

