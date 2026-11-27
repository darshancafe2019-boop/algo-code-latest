"""
Quant.OS Backtesting Lab and Simulation Blueprint
=================================================
Authoritative endpoints for quantitative backtesting and simulation:
- On-demand Multi-asset Strategy Backtest Execution
- Historical Backtest Runs Catalog, Inspection, and Deletion
- Trade Replay within Backtested Runs
- Multi-strategy Comparison and Metrics Matrix
- Monte Carlo Statistical Simulations
- Full Backtest Summary CSV / JSON Export
- Pre-configured Quantitative Strategy Presets
"""
import os
import io
import csv
import json
import logging
from typing import Dict, Any, List, Optional
import pandas as pd

from flask import Blueprint, request, jsonify, Response

from src import db, config, audit

logger = logging.getLogger("BacktestRoutes")

backtest_blueprint = Blueprint("backtest_blueprint", __name__)

try:
    from src.backtester import run_backtest
except ImportError as e:
    logger.warning(f"Backtester module import deferred: {e}")
    def run_backtest(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Backtrader library is not installed in current environment.")

# ============================================================================
# SECTION 5: BACKTESTING LAB ENDPOINTS
# ============================================================================
@backtest_blueprint.route("/api/backtest/run", methods=["POST"])
def api_backtest_run():
    """Execute advanced multi-asset backtest on-demand."""
    data = request.get_json(silent=True) or {}
    symbol = data.get("symbol") or config.SYMBOL
    timeframe = data.get("timeframe") or config.TIMEFRAME
    start_date = data.get("start_date", "2024-01-01")
    end_date = data.get("end_date", "2024-06-01")
    strategy_name = data.get("strategy_name", "EMA_MACD_VP")
    initial_cash = float(data.get("initial_cash", 10000.0))
    allow_shorts = bool(data.get("allow_shorts", config.ALLOW_SHORTS))

    try:
        result = run_backtest(
            symbol=symbol,
            timeframe=timeframe,
            start_date=start_date,
            end_date=end_date,
            initial_cash=initial_cash,
            allow_shorts=allow_shorts,
            config_dict=data
        )

        audit.log_audit_event("BACKTEST_RUN", user="Trader", details={"symbol": symbol, "start_date": start_date, "end_date": end_date, "strategy": strategy_name})
        audit.log_notification("INFO", "Backtest", f"Backtest {result.get('backtest_id', '')} executed on {symbol} ({timeframe}).")

        return jsonify({
            "status": "success",
            "backtest": result
        })
    except Exception as e:
        logger.error(f"Backtest execution error: {e}")
        return jsonify({"status": "error", "message": f"Backtest failed: {str(e)}"}), 500


@backtest_blueprint.route("/api/backtest/history", methods=["GET"])
def api_backtest_history():
    """Returns list of past backtest runs with summary metrics."""
    limit = int(request.args.get("limit", 50))
    asset_class = request.args.get("asset_class")
    runs = db.get_backtest_history(limit=limit, asset_class=asset_class)
    return jsonify({
        "status": "success",
        "total": len(runs),
        "runs": runs
    })


@backtest_blueprint.route("/api/backtest/<backtest_id>", methods=["GET"])
def api_backtest_detail(backtest_id):
    """Returns complete backtest run payload including metrics, equity curve, monthly heatmap, and trades."""
    run = db.get_backtest_run_by_id(backtest_id)
    if not run:
        return jsonify({"status": "error", "message": f"Backtest '{backtest_id}' not found."}), 404
    return jsonify({
        "status": "success",
        "backtest": run
    })


@backtest_blueprint.route("/api/backtest/<backtest_id>", methods=["DELETE"])
def api_backtest_delete(backtest_id):
    """Deletes backtest run and its trades."""
    ok = db.delete_backtest_run(backtest_id)
    return jsonify({"status": "success" if ok else "error", "deleted": ok})


@backtest_blueprint.route("/api/backtest/<backtest_id>/trades/<int:trade_id>/replay", methods=["GET"])
def api_backtest_trade_replay(backtest_id, trade_id):
    """Generates step-by-step trade replay timeline for a simulated backtest trade."""
    trades = db.get_backtest_trades(backtest_id)
    target = next((t for t in trades if t.get("trade_id") == trade_id), None)
    if not target:
        return jsonify({"status": "error", "message": "Trade not found."}), 404

    entry_p = float(target.get("entry_price", 0.0))
    exit_p = float(target.get("exit_price", 0.0))
    sl_p = float(target.get("stop_loss_price", 0.0))
    tp_p = float(target.get("take_profit_price", 0.0))

    # Generate 5-step replay progression
    steps = [
        {
            "step": 1,
            "title": "Signal & Confluence Evaluation",
            "time": target.get("entry_time"),
            "price": entry_p,
            "indicators": target.get("indicators_at_entry", {}),
            "regime": target.get("market_regime", "TRENDING_BULL"),
            "description": f"Strategy generated {target.get('side')} signal with entry score {target.get('entry_score', 85)}."
        },
        {
            "step": 2,
            "title": "Order Execution & Risk Gate",
            "time": target.get("entry_time"),
            "price": entry_p,
            "quantity": target.get("quantity"),
            "planned_risk": target.get("planned_risk"),
            "description": f"Order filled at ${entry_p:,.2f} with planned risk ${target.get('planned_risk', 0):,.2f}."
        },
        {
            "step": 3,
            "title": "Stop Loss & Target Placed",
            "time": target.get("entry_time"),
            "stop_loss": sl_p,
            "take_profit": tp_p,
            "risk_reward": target.get("risk_reward_ratio"),
            "description": f"Initial Stop Loss set at ${sl_p:,.2f} and Take Profit at ${tp_p:,.2f} (RR 1:{target.get('risk_reward_ratio')})."
        },
        {
            "step": 4,
            "title": "Trade In-Flight Monitoring",
            "time": target.get("entry_time"),
            "price": (entry_p + exit_p) / 2.0,
            "partial_fills": target.get("partial_fills", []),
            "description": "Monitored candle range, volatility, and trailing stops."
        },
        {
            "step": 5,
            "title": f"Trade Closed ({target.get('exit_reason')})",
            "time": target.get("exit_time"),
            "price": exit_p,
            "pnl": target.get("net_pnl"),
            "return_pct": target.get("return_pct"),
            "indicators": target.get("indicators_at_exit", {}),
            "description": f"Closed at ${exit_p:,.2f} via {target.get('exit_reason')} resulting in Net PnL: ${target.get('net_pnl', 0):,.2f}."
        }
    ]

    return jsonify({
        "status": "success",
        "backtest_id": backtest_id,
        "trade_id": trade_id,
        "trade": target,
        "replay_steps": steps
    })


@backtest_blueprint.route("/api/backtest/compare", methods=["POST"])
def api_backtest_compare():
    """Compares multiple backtest runs side-by-side."""
    body = request.get_json(silent=True) or {}
    ids = body.get("backtest_ids", [])
    if not ids or len(ids) < 2:
        # Fallback to compare most recent 2 runs
        recent = db.get_backtest_history(limit=2)
        ids = [r["backtest_id"] for r in recent]

    raw_runs = [db.get_backtest_run_by_id(bt_id) for bt_id in ids]
    runs = [r for r in raw_runs if r is not None]
    if len(runs) < 2:
        return jsonify({"status": "error", "message": "At least 2 valid backtest runs required for comparison."}), 400

    comparison_matrix = []
    for r in runs:
        m = r.get("metrics") or {}
        comparison_matrix.append({
            "backtest_id": r.get("backtest_id"),
            "name": r.get("name"),
            "strategy_name": r.get("strategy_name"),
            "symbol": r.get("symbol"),
            "timeframe": r.get("timeframe"),
            "net_profit": r.get("net_profit"),
            "return_pct": r.get("return_pct"),
            "win_rate_pct": r.get("win_rate_pct"),
            "profit_factor": r.get("profit_factor"),
            "max_drawdown_pct": r.get("max_drawdown_pct"),
            "sharpe_ratio": r.get("sharpe_ratio"),
            "total_trades": r.get("total_trades"),
            "total_fees": r.get("total_fees"),
            "total_slippage": r.get("total_slippage")
        })

    return jsonify({
        "status": "success",
        "comparison": comparison_matrix
    })


@backtest_blueprint.route("/api/backtest/monte-carlo", methods=["POST"])
def api_backtest_monte_carlo():
    """Executes Monte Carlo simulation on backtest trade returns."""
    from src.backtester_v2 import run_monte_carlo_simulation
    body = request.get_json(silent=True) or {}
    backtest_id = body.get("backtest_id")
    iterations = int(body.get("iterations", 500))

    if backtest_id:
        trades = db.get_backtest_trades(backtest_id)
        run = db.get_backtest_run_by_id(backtest_id)
        init_cap = float(run.get("initial_capital", 10000.0)) if run else 10000.0
    else:
        # Fetch most recent backtest trades
        recent = db.get_backtest_history(limit=1)
        if recent:
            trades = db.get_backtest_trades(recent[0]["backtest_id"])
            init_cap = float(recent[0].get("initial_capital", 10000.0))
        else:
            trades = []
            init_cap = 10000.0

    mc_res = run_monte_carlo_simulation(trades, initial_capital=init_cap, iterations=iterations)
    return jsonify(mc_res)


@backtest_blueprint.route("/api/backtest/<backtest_id>/export", methods=["GET"])
def api_backtest_export(backtest_id):
    """Exports backtest run configuration, metrics, and trades as CSV or JSON."""
    fmt = request.args.get("format", "json").lower()
    run = db.get_backtest_run_by_id(backtest_id)
    if not run:
        return jsonify({"status": "error", "message": "Backtest not found."}), 404

    if fmt == "csv":
        trades = run.get("trades", [])
        if trades:
            df_trades = pd.DataFrame(trades)
            csv_str = df_trades.to_csv(index=False)
        else:
            csv_str = "trade_id,symbol,side,entry_price,exit_price,net_pnl\n"
        
        return Response(
            csv_str,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment;filename=backtest_{backtest_id}.csv"}
        )

    return jsonify({
        "status": "success",
        "backtest_id": backtest_id,
        "export_data": run
    })


@backtest_blueprint.route("/api/backtest/presets", methods=["GET"])
def api_backtest_presets():
    """Returns list of pre-configured backtest templates."""
    presets = db.get_backtest_presets()
    return jsonify({
        "status": "success",
        "presets": presets
    })



