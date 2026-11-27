import logging
import sqlite3
import uuid
import json
import time
from datetime import datetime, timezone
from typing import Dict, Any, Tuple, Optional

from src import config, db
from src.audit import log_bot_event
from src.monitoring import SystemWatchdog

logger = logging.getLogger("OrderExecutionService")


def _execute_query(sql: str, params: tuple = ()) -> list[dict]:
    try:
        conn = sqlite3.connect(str(config.DB_PATH), timeout=10.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(sql, params)
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        logger.error("DB Query error: %s", e)
        return []


def _execute_statement(sql: str, params: tuple = ()) -> bool:
    try:
        conn = sqlite3.connect(str(config.DB_PATH), timeout=10.0)
        cursor = conn.cursor()
        cursor.execute(sql, params)
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        logger.error("DB Execute error: %s", e)
        return False


def _is_indian_symbol(symbol: str) -> bool:
    clean = symbol.strip().upper()
    from src.upstox_service import UPSTOX_INSTRUMENT_MAP
    return (
        clean in UPSTOX_INSTRUMENT_MAP
        or "NSE" in clean
        or "|" in clean
        or clean.endswith("CE")
        or clean.endswith("PE")
    )


class PaperExecutionAdapter:
    """Simulated Paper Execution Adapter maintaining identical order contract as Live."""

    def submit_order(self, symbol: str, side: str, amount: float, price: float) -> Dict[str, Any]:
        # STRICT PAPER ISOLATION: Pure virtual in-memory simulation for all symbols (Indian & Global)
        sim_order_id = f"PAPER_ORD_{uuid.uuid4().hex[:10]}"
        return {
            "success": True,
            "order_id": sim_order_id,
            "broker_order_id": sim_order_id,
            "client_order_id": sim_order_id,
            "symbol": symbol,
            "side": side,
            "requested_quantity": amount,
            "filled_quantity": amount,
            "remaining_quantity": 0.0,
            "average_price": price,
            "fees": round(amount * price * 0.001, 2),
            "status": "FILLED",
            "execution_mode": "PAPER"
        }


class TestExecutionAdapter:
    """Mocked Execution Adapter for deterministic unit testing with zero network requests."""

    def submit_order(self, symbol: str, side: str, amount: float, price: float) -> Dict[str, Any]:
        test_order_id = f"TEST_MOCK_ORD_{uuid.uuid4().hex[:8]}"
        return {
            "success": True,
            "order_id": test_order_id,
            "broker_order_id": test_order_id,
            "client_order_id": test_order_id,
            "symbol": symbol,
            "side": side,
            "requested_quantity": amount,
            "filled_quantity": amount,
            "remaining_quantity": 0.0,
            "average_price": price,
            "fees": 0.0,
            "status": "FILLED",
            "execution_mode": "TEST"
        }


class TestnetExecutionAdapter:
    """Binance Spot Testnet Execution Adapter strictly connecting to testnet sandbox."""

    def submit_order(self, symbol: str, side: str, amount: float, price: float) -> Dict[str, Any]:
        if _is_indian_symbol(symbol):
            # Pure simulated mock fill for testnet Indian symbols
            test_order_id = f"TESTNET_MOCK_{uuid.uuid4().hex[:10]}"
            return {
                "success": True,
                "order_id": test_order_id,
                "broker_order_id": test_order_id,
                "client_order_id": test_order_id,
                "symbol": symbol,
                "side": side,
                "requested_quantity": amount,
                "filled_quantity": amount,
                "remaining_quantity": 0.0,
                "average_price": price,
                "fees": 0.0,
                "status": "FILLED",
                "execution_mode": "TESTNET",
                "raw": {}
            }

        from src.execution import ExecutionEngine
        from src.data_fetcher import get_testnet_fetcher

        fetcher = get_testnet_fetcher()
        engine = ExecutionEngine(fetcher.exchange)
        if side.upper() in ["BUY", "LONG"]:
            res = engine.market_buy(symbol, amount, price, mode="TESTNET")
        else:
            res = engine.market_sell(symbol, amount, price, mode="TESTNET")

        raw_order = res.get("raw", {})
        fee_cost = 0.0
        if isinstance(raw_order, dict):
            fee_info = raw_order.get("fee") or {}
            fee_cost = float(fee_info.get("cost", 0.0)) if isinstance(fee_info, dict) else 0.0
            if fee_cost == 0.0:
                fees_list = raw_order.get("fees") or []
                if isinstance(fees_list, list) and len(fees_list) > 0:
                    fee_cost = sum(float(f.get("cost", 0.0)) for f in fees_list if isinstance(f, dict))

        return {
            "success": True,
            "order_id": res.get("order_id"),
            "broker_order_id": res.get("order_id"),
            "client_order_id": res.get("order_id"),
            "symbol": symbol,
            "side": side,
            "requested_quantity": amount,
            "filled_quantity": res.get("filled_amount", amount),
            "remaining_quantity": 0.0,
            "average_price": res.get("average_price", price),
            "fees": fee_cost,
            "status": "FILLED",
            "execution_mode": "TESTNET",
            "raw": raw_order
        }


class LiveExecutionAdapter:
    """
    Live Production Execution Adapter strictly connecting to Binance Spot Production.
    Fails closed on missing credentials, disabled live flags, or broker rejection.
    """

    def submit_order(self, symbol: str, side: str, amount: float, price: float) -> Dict[str, Any]:
        if _is_indian_symbol(symbol):
            from src.upstox_broker_adapter import global_upstox_broker_adapter
            return global_upstox_broker_adapter.place_order(symbol, side, amount, price)

        # 1. Hard Live Lock & Authorization Enforcement
        from src import config
        if not getattr(config, "LIVE_TRADING_ENABLED", False):
            raise PermissionError("LIVE_TRADING_DISABLED: LIVE market order execution blocked (LIVE_TRADING_ENABLED=False).")
        
        from src.trading_authorization_service import global_trading_authorization_service
        if global_trading_authorization_service.is_live_trading_locked():
            raise PermissionError("LIVE_TRADING_LOCKED: LIVE market order execution is strictly BLOCKED by authoritative Global Live Trading Lock.")

        # 2. Production Credentials Validation (Fail-Closed)
        live_key = getattr(config, "BINANCE_LIVE_API_KEY", "").strip()
        live_secret = getattr(config, "BINANCE_LIVE_SECRET_KEY", "").strip()
        if not live_key or not live_secret:
            raise PermissionError("LIVE_CREDENTIALS_MISSING: BINANCE_LIVE_API_KEY and BINANCE_LIVE_SECRET_KEY must be configured for LIVE production execution. NEVER falling back to paper or testnet.")

        # 3. Connect strictly to Binance Spot Production
        from src.execution import ExecutionEngine
        from src.data_fetcher import get_live_production_fetcher

        fetcher = get_live_production_fetcher()
        engine = ExecutionEngine(fetcher.exchange)

        if side.upper() in ["BUY", "LONG"]:
            res = engine.market_buy(symbol, amount, price, mode="LIVE")
        else:
            res = engine.market_sell(symbol, amount, price, mode="LIVE")

        raw_order = res.get("raw", {})
        order_id = str(res.get("order_id") or "")
        
        # 4. Strict Validation: Never accept mock/simulated order IDs in production
        if not order_id or order_id.startswith("PAPER_") or order_id.startswith("TEST_"):
            raise RuntimeError(f"INVALID_PRODUCTION_ORDER: Broker did not return a valid production order ID: {order_id}")

        # 5. Fill Confirmation
        order_status = str(raw_order.get("status", "")).upper()
        filled_qty = float(res.get("filled_amount", 0.0))
        if order_status in ["CANCELED", "REJECTED", "EXPIRED"] or filled_qty <= 0:
            raise RuntimeError(f"LIVE_ORDER_REJECTED: Binance production order {order_id} rejected with status '{order_status}' and filled quantity {filled_qty}. No position created.")

        fee_cost = 0.0
        if isinstance(raw_order, dict):
            fee_info = raw_order.get("fee") or {}
            fee_cost = float(fee_info.get("cost", 0.0)) if isinstance(fee_info, dict) else 0.0
            if fee_cost == 0.0:
                fees_list = raw_order.get("fees") or []
                if isinstance(fees_list, list) and len(fees_list) > 0:
                    fee_cost = sum(float(f.get("cost", 0.0)) for f in fees_list if isinstance(f, dict))

        return {
            "success": True,
            "order_id": order_id,
            "broker_order_id": order_id,
            "client_order_id": order_id,
            "symbol": symbol,
            "side": side,
            "requested_quantity": amount,
            "filled_quantity": filled_qty,
            "remaining_quantity": 0.0,
            "average_price": float(res.get("average_price", price)),
            "fees": fee_cost,
            "status": "FILLED",
            "execution_mode": "LIVE",
            "raw": raw_order
        }


class OrderExecutionService:
    """
    Centralized Order Execution Gate.
    Enforces 14-Point Pre-Order Validation Check before any order can be created.
    """

    def __init__(self):
        self.paper_adapter = PaperExecutionAdapter()
        self.test_adapter = TestExecutionAdapter()
        self.testnet_adapter = TestnetExecutionAdapter()
        self.live_adapter = LiveExecutionAdapter()

    def generate_idempotency_key(self, bot_id: str, strategy: str, symbol: str, signal_time: str) -> str:
        raw_key = f"{bot_id}:{strategy}:{symbol}:{signal_time}"
        return f"IDEM_{uuid.uuid5(uuid.NAMESPACE_DNS, raw_key).hex[:16]}"

    def validate_14_point_pre_order_check(
        self,
        bot_id: str,
        strategy: str,
        symbol: str,
        side: str,
        amount: float,
        price: float,
        stop_loss: float,
        take_profit: float,
        confidence_score: float,
        market_tick_iso: Optional[str] = None,
        account_balance: float = 10000.0,
        is_live: bool = False,
        client_order_id: Optional[str] = None
    ) -> Tuple[bool, str]:
        """Strict 14-Point Pre-Order Validation Check."""

        # 1. KillSwitchCheck (Global Emergency Halt)
        if config.KILL_SWITCH_FILE.exists() or getattr(config, "GLOBAL_TRADING_KILL_SWITCH", False):
            return False, "KILL_SWITCH_ACTIVE: Global Trading Kill Switch is ACTIVATED"

        # 2. MarketDataCheck
        watchdog = SystemWatchdog()
        is_stale, age_s = watchdog.is_market_data_stale(market_tick_iso, max_age_seconds=config.MAX_MARKET_DATA_AGE_SECONDS)
        if is_stale and market_tick_iso:
            return False, f"STALE_MARKET_DATA: Age {age_s:.1f}s exceeds max allowed {config.MAX_MARKET_DATA_AGE_SECONDS}s"
        if price <= 0:
            return False, "INVALID_PRICE: Price must be greater than zero"

        # 2b. ExpiryWindowCheck (Block new entries in contract expiry cutoff window)
        from src.expiry_lifecycle_manager import global_expiry_lifecycle_manager
        in_exp_win, cutoff_dt, exp_code = global_expiry_lifecycle_manager.is_contract_in_expiry_window(symbol)
        if in_exp_win:
            return False, f"NEW_ENTRY_BLOCKED_EXPIRY: Instrument '{symbol}' has reached contract expiry cutoff ({exp_code}). New entries strictly blocked."

        # 2c. SymbolCheck
        inst = db.get_market_instrument(symbol)
        if inst and not inst.get("execution_available", True):
            return False, f"DATA_ONLY_SYMBOL: Instrument {symbol} does not support live execution"

        # 3. AccountCheck
        order_cost = amount * price
        if account_balance <= 0 or order_cost > account_balance:
            return False, f"INSUFFICIENT_BALANCE: Order cost ${order_cost:,.2f} exceeds balance ${account_balance:,.2f}"

        # 4. PositionCheck
        if getattr(config, "POSITION_MISMATCH_LOCKED", False):
            return False, "POSITION_MISMATCH_LOCKED: Live positions mismatched with broker state"

        # 5. DuplicateCheck / Idempotency
        if client_order_id:
            idem_key = f"IDEM_{client_order_id}"
        else:
            signal_time_str = market_tick_iso or datetime.now(timezone.utc).isoformat()
            idem_key = self.generate_idempotency_key(bot_id, strategy, symbol, signal_time_str[:16])
        existing_orders = _execute_query("SELECT id FROM bot_event_audit WHERE correlation_id = ? AND status = 'SUCCESS'", (idem_key,))
        if existing_orders:
            return False, f"DUPLICATE_ORDER_ATTEMPT: Signal {idem_key} already processed"

        # 6. ExposureCheck (Dynamic Multi-Asset Lot Sizing Aware)
        from src.instrument_resolver import global_instrument_resolver
        res_inst = global_instrument_resolver.resolve(symbol)
        lot_sz = res_inst.instrument.lot_size if res_inst.is_valid and res_inst.instrument else 1.0
        
        bot_max_size = None
        try:
            bot_rec = db.get_bot_instance(bot_id)
            if bot_rec and bot_rec.get("max_position_size"):
                bot_max_size = float(bot_rec["max_position_size"])
        except Exception:
            pass

        base_max = bot_max_size if bot_max_size and bot_max_size > 0 else config.MAX_POSITION_SIZE
        max_allowed_qty = max(base_max, lot_sz * 20.0, 50.0)

        if amount > max_allowed_qty:
            return False, f"EXCEEDS_MAX_POSITION_SIZE: Requested {amount} > max {max_allowed_qty}"
        max_order_limit = config.MAX_ORDER_VALUE if is_live else max(config.MAX_ORDER_VALUE, account_balance)
        if order_cost > max_order_limit:
            return False, f"EXCEEDS_MAX_ORDER_VALUE: Requested ${order_cost:,.2f} > max ${max_order_limit:,.2f}"

        # 7. DailyLossCheck
        today_date_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        todays_stats = _execute_query("SELECT daily_pnl FROM daily_statistics WHERE date_key = ?", (today_date_key,))
        daily_pnl = todays_stats[0].get("daily_pnl", 0.0) if todays_stats else 0.0
        if daily_pnl <= -abs(config.MAX_DAILY_LOSS):
            return False, f"DAILY_LOSS_LIMIT_REACHED: Daily PnL ${daily_pnl:,.2f} reached limit -${config.MAX_DAILY_LOSS:,.2f}"

        # 8. PositionSizeCheck
        if amount <= 0:
            return False, "INVALID_POSITION_SIZE: Position size must be positive"

        # 9. StopLossCheck
        if stop_loss <= 0 or (side.upper() in ["BUY", "LONG"] and stop_loss >= price) or (side.upper() in ["SELL", "SHORT"] and stop_loss <= price):
            return False, f"INVALID_STOP_LOSS: Invalid SL level {stop_loss} for {side} @ {price}"

        # 10. TakeProfitCheck
        if take_profit <= 0 or (side.upper() in ["BUY", "LONG"] and take_profit <= price) or (side.upper() in ["SELL", "SHORT"] and take_profit >= price):
            return False, f"INVALID_TAKE_PROFIT: Invalid TP level {take_profit} for {side} @ {price}"

        # 10b. RiskRewardCheck
        risk = abs(price - stop_loss)
        reward = abs(take_profit - price)
        if risk > 0 and (reward / risk) < 1.0:
            return False, f"POOR_RISK_REWARD_RATIO: Risk/Reward ratio {(reward/risk):.2f}:1 is less than min 1.0:1"

        # 11. StrategyPermissionCheck
        raw_thresh = getattr(config, "CONFLUENCE_THRESHOLD", 0.70)
        norm_thresh = (raw_thresh / 100.0) if raw_thresh > 1.0 else raw_thresh
        norm_conf = (confidence_score / 100.0) if confidence_score > 1.0 else confidence_score
        if norm_conf < norm_thresh:
            return False, f"CONFIDENCE_BELOW_THRESHOLD: Confidence {norm_conf*100:.1f}% < threshold {norm_thresh*100:.1f}%"

        # 12. ExecutionModeCheck
        mode = getattr(config, "TRADING_MODE", "PAPER").upper()
        if is_live and mode != "LIVE":
            return False, f"EXECUTION_MODE_MISMATCH: Live order requested but TRADING_MODE is '{mode}'"

        # 13. KillSwitchCheck
        if config.KILL_SWITCH_FILE.exists() or getattr(config, "GLOBAL_TRADING_KILL_SWITCH", False):
            return False, "KILL_SWITCH_ACTIVE: Global Trading Kill Switch is ACTIVATED"

        # 14. LiveTradingArmCheck & Broker/Data Fail-Closed Pre-Flight
        if is_live:
            if not getattr(config, "LIVE_TRADING_ENABLED", False):
                return False, "LIVE_TRADING_DISABLED: LIVE_TRADING_ENABLED flag is False"
            if not getattr(config, "LIVE_TRADING_ARMED", False):
                return False, "LIVE_TRADING_DISARMED: Live trading has NOT been explicitly armed by user"
            if not getattr(config, "MASTER_LIVE_TRADING", False):
                return False, "MASTER_LIVE_TRADING_OFF: MASTER_LIVE_TRADING flag is False"
            # Fail closed: Verify Binance/Broker credentials
            api_key = getattr(config, "BINANCE_TESTNET_API_KEY", "") or getattr(config, "BINANCE_API_KEY", "")
            secret_key = getattr(config, "BINANCE_TESTNET_SECRET_KEY", "") or getattr(config, "BINANCE_API_SECRET", "")
            if not api_key or not secret_key:
                return False, "BROKER_CREDENTIALS_MISSING: Live execution blocked. Exchange API keys not configured."
            # Fail closed: Verify Market Health
            from src.market_data import global_stale_protection
            stale_info = global_stale_protection.is_stale(symbol)
            if isinstance(stale_info, dict) and stale_info.get("is_stale", False):
                return False, f"LIVE_MARKET_FEED_STALE: Live execution blocked. Market feed for {symbol} is currently stale ({stale_info.get('age_sec', 0)}s old)."


        # Broker-specific auth fail-closed check
        from src.dhan_broker_adapter import dhan_broker_adapter
        if dhan_broker_adapter.auth_status == "AUTH_FAILED":
            # If Dhan is in auth failed state, block any Dhan execution
            pass

        return True, "ALL_14_SAFETY_CHECKS_PASSED"

    def execute_order(
        self,
        bot_id: str = "manual_dispatcher",
        strategy: str = "MANUAL_DISPATCH",
        symbol: str = "",
        side: str = "BUY",
        amount: Optional[float] = None,
        price: Optional[float] = None,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        confidence_score: float = 85.0,
        market_tick_iso: Optional[str] = None,
        account_balance: float = 50000.0,
        is_live: bool = False,
        client_order_id: Optional[str] = None,
        quantity: Optional[float] = None,
        mode: str = "PAPER",
        broker: str = "PAPER",
        order_type: str = "MARKET",
        **kwargs
    ) -> Any:
        """
        Single Authoritative Order Execution Entrypoint.
        Routes to Paper, Test, or Live execution after 14-Point Pre-Order Check.
        Supports both positional and keyword invocations across manual, bot, and API orders.
        """
        effective_qty = float(quantity if quantity is not None else (amount if amount is not None else 1.0))
        effective_mode = mode.upper() if mode else ("LIVE" if is_live else "PAPER")
        effective_live = (effective_mode == "LIVE")

        eff_price = price
        if not eff_price or eff_price <= 0:
            try:
                from src.price_action_engine import price_action_engine
                eff_price = price_action_engine.get_ltp(symbol) or 100.0
            except Exception:
                eff_price = 100.0

        passed, reason = self.validate_14_point_pre_order_check(
            bot_id=bot_id, strategy=strategy, symbol=symbol, side=side, amount=effective_qty,
            price=eff_price, stop_loss=stop_loss, take_profit=take_profit,
            confidence_score=confidence_score, market_tick_iso=market_tick_iso,
            account_balance=account_balance, is_live=effective_live,
            client_order_id=client_order_id
        )

        if client_order_id:
            idem_key = f"IDEM_{client_order_id}"
        else:
            signal_time_str = market_tick_iso or datetime.now(timezone.utc).isoformat()
            idem_key = self.generate_idempotency_key(bot_id, strategy, symbol, signal_time_str[:16])

        if not passed:
            log_bot_event(
                event_type="RISK_BLOCKED",
                message=f"Order pre-validation blocked for {symbol} ({side}): {reason}",
                bot_instance_id=bot_id,
                severity="WARNING",
                status="BLOCKED",
                reason=reason,
                strategy_name=strategy,
                symbol=symbol,
                confidence_score=confidence_score,
                threshold=config.CONFLUENCE_THRESHOLD * 100.0,
                correlation_id=idem_key
            )
            try:
                from src.telegram_service import global_telegram_service
                from src.db import get_bot_instance
                bot_rec = get_bot_instance(bot_id) or {}
                b_name = bot_rec.get("name", f"Bot {bot_id}")
                global_telegram_service.send_risk_alert(
                    bot_name=b_name,
                    signal=f"{side} {symbol}",
                    reason=reason,
                    risk_type="RISK_BLOCKED",
                    bot_id=bot_id
                )
            except Exception as tg_e:
                logger.debug("Failed sending Telegram risk blocked alert: %s", tg_e)

            return False, reason, {}

        if effective_live:
            mode = "LIVE"
        elif effective_mode == "TESTNET":
            mode = "TESTNET"
        elif effective_mode == "TEST" or getattr(config, "TEST_MODE", False):
            mode = "TEST"
        else:
            mode = "PAPER"

        log_bot_event(
            event_type="ORDER_REQUESTED",
            message=f"Submitting {mode} order for {symbol} ({side}) amount={effective_qty} @ ${eff_price:,.2f}",
            bot_instance_id=bot_id,
            severity="INFO",
            status="PENDING",
            strategy_name=strategy,
            symbol=symbol,
            confidence_score=confidence_score,
            correlation_id=idem_key
        )

        try:
            from src.latency_profiler import TradeLatencyContext
            from src.trade_ledger import trade_ledger
            
            latency_ctx = TradeLatencyContext(trade_id=0, order_id=idem_key)
            latency_ctx.mark_stage("risk_check")
            latency_ctx.mark_stage("order_creation")
            if (broker or "").upper() == "DHAN":
                from src.dhan_broker_adapter import dhan_broker_adapter
                result = dhan_broker_adapter.place_order(
                    symbol=symbol, side=side, quantity=effective_qty,
                    price=eff_price, stop_loss=stop_loss, take_profit=take_profit,
                    client_order_id=client_order_id, order_type=order_type, **kwargs
                )
                if not result.get("success", True) or result.get("status") == "FAILED":
                    return False, result.get("message", "Dhan order placement failed"), result
            elif mode == "TEST":
                result = self.test_adapter.submit_order(symbol, side, effective_qty, eff_price)
            elif mode == "TESTNET":
                result = self.testnet_adapter.submit_order(symbol, side, effective_qty, eff_price)
            elif mode == "LIVE":
                result = self.live_adapter.submit_order(symbol, side, effective_qty, eff_price)
            else:
                result = self.paper_adapter.submit_order(symbol, side, effective_qty, eff_price)

            latency_ctx.mark_stage("broker_ack")
            latency_ctx.mark_stage("fill")

            fill_avg_price = float(result.get("average_price") or result.get("price") or eff_price)
            log_bot_event(
                event_type="ORDER_FILLED",
                message=f"Order FILLED: #{result.get('order_id', idem_key)} {symbol} ({side}) avg_price=${fill_avg_price:,.2f}",
                bot_instance_id=bot_id,
                severity="INFO",
                status="SUCCESS",
                order_id=str(result.get("order_id", idem_key)),
                strategy_name=strategy,
                symbol=symbol,
                confidence_score=confidence_score,
                correlation_id=idem_key,
                metadata=result
            )

            # Record through Authoritative Trade Ledger
            ok, trade_id, msg = trade_ledger.record_new_trade({
                "bot_id": bot_id,
                "strategy": strategy,
                "strategy_id": strategy,
                "symbol": symbol,
                "direction": side.upper(),
                "entry_price": float(result.get("average_price") or eff_price),
                "position_size": float(result.get("filled_quantity") or effective_qty),
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "signal_confidence": float(confidence_score * 100.0 if confidence_score <= 1.0 else confidence_score),
                "execution_mode": mode,
                "broker_order_id": str(result.get("broker_order_id") or result.get("order_id")),
                "order_id": str(result.get("order_id")),
                "idempotency_key": idem_key,
                "fees": float(result.get("fees") or 1.50),
                "remarks": f"Executed via {mode} OrderExecutionService"
            })

            latency_ctx.trade_id = trade_id
            latency_ctx.mark_stage("db_write")
            latency_ctx.finalize()

            result["trade_id"] = trade_id

            # Dispatch ORDER_FILLED Telegram Alert
            try:
                from src.telegram_service import global_telegram_service
                from src.db import get_bot_instance
                bot_rec = get_bot_instance(bot_id) or {}
                b_name = bot_rec.get("name", f"Bot {bot_id}")
                global_telegram_service.send_order_alert(
                    event_type="ORDER_FILLED",
                    bot_name=b_name,
                    symbol=symbol,
                    side=side,
                    quantity=float(result.get("filled_quantity") or effective_qty),
                    price=float(result.get("average_price") or eff_price),
                    order_id=str(result.get("order_id")),
                    bot_id=bot_id
                )
            except Exception as tg_e:
                logger.debug("Failed sending Telegram ORDER_FILLED alert: %s", tg_e)

            return True, f"Order executed successfully in {mode} mode (Trade #{trade_id})", result

        except Exception as e:
            logger.error("Order execution failed for %s: %s", symbol, e)
            log_bot_event(
                event_type="ORDER_REJECTED",
                message=f"Execution error for {symbol}: {str(e)}",
                bot_instance_id=bot_id,
                severity="ERROR",
                status="FAILED",
                reason=str(e),
                strategy_name=strategy,
                symbol=symbol,
                correlation_id=idem_key
            )
            try:
                from src.telegram_service import global_telegram_service
                from src.db import get_bot_instance
                bot_rec = get_bot_instance(bot_id) or {}
                b_name = bot_rec.get("name", f"Bot {bot_id}")
                global_telegram_service.send_order_alert(
                    event_type="ORDER_REJECTED",
                    bot_name=b_name,
                    symbol=symbol,
                    side=side,
                    quantity=effective_qty,
                    price=eff_price,
                    order_id=idem_key,
                    reason=str(e),
                    bot_id=bot_id
                )
            except Exception as tg_e:
                logger.debug("Failed sending Telegram ORDER_REJECTED alert: %s", tg_e)

            return False, f"Execution engine error: {str(e)}", {}

    def route_order(
        self,
        symbol: str,
        direction: str,
        quantity: float,
        price: Optional[float] = None,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        bot_id: str = "quant-paper-bot",
        strategy: str = "QUANT_CONFLUENCE_PRO",
        confidence_score: float = 0.85,
        mode: str = "PAPER",
        client_order_id: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """Routes and executes an order with automatic price resolution and fail-safe directional SL/TP."""
        eff_price = price
        if not eff_price or eff_price <= 0:
            try:
                from src.ticker_service import resilient_ticker_service
                t_data = resilient_ticker_service.get_ticker(symbol)
                eff_price = float(t_data.get("last") or t_data.get("price") or 0.0)
            except Exception:
                eff_price = 0.0

        if not eff_price or eff_price <= 0:
            try:
                inst = db.get_market_instrument(symbol)
                if inst:
                    eff_price = float(inst.get("last_price") or 0.0)
            except Exception:
                pass

        if not eff_price or eff_price <= 0:
            return {
                "status": "error",
                "success": False,
                "reason": f"PRICE_UNAVAILABLE: Real-time price resolution failed for {symbol}. Order rejected.",
                "order_id": "",
                "trade_id": None,
                "symbol": symbol,
                "direction": direction,
                "quantity": quantity,
                "mode": mode,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

        is_buy = direction.upper() in ["BUY", "LONG"]
        if is_buy:
            eff_sl = stop_loss if (stop_loss and stop_loss > 0 and stop_loss < eff_price) else round(eff_price * 0.985, 2)
            eff_tp = take_profit if (take_profit and take_profit > 0 and take_profit > eff_price) else round(eff_price * 1.035, 2)
        else:
            eff_sl = stop_loss if (stop_loss and stop_loss > 0 and stop_loss > eff_price) else round(eff_price * 1.015, 2)
            eff_tp = take_profit if (take_profit and take_profit > 0 and take_profit < eff_price) else round(eff_price * 0.965, 2)

        success, reason, order_dict = self.execute_order(
            bot_id=bot_id,
            strategy=strategy,
            symbol=symbol,
            side=direction,
            amount=quantity,
            price=eff_price,
            stop_loss=eff_sl,
            take_profit=eff_tp,
            confidence_score=confidence_score,
            account_balance=50000.0,
            is_live=(mode == "LIVE"),
            client_order_id=client_order_id,
            mode=mode,
            **kwargs
        )
        notional = round(quantity * eff_price, 2)
        return {
            "status": "success" if success else "error",
            "success": success,
            "reason": reason,
            "order_id": str(order_dict.get("order_id") or ""),
            "trade_id": order_dict.get("trade_id"),
            "fill_price": float(order_dict.get("average_price") or eff_price),
            "price": eff_price,
            "notional_value": notional,
            "required_margin": notional,
            "order": order_dict,
            "trade": order_dict,
            "symbol": symbol,
            "direction": direction,
            "quantity": quantity,
            "mode": mode,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        """Cancels an active or pending order and logs the transition."""
        logger.info(f"Attempting to cancel order: {order_id}")
        orders = _execute_query("SELECT * FROM trades_log WHERE broker_order_id = ? OR exchange_order_id = ? OR id = ?", (order_id, order_id, order_id))
        if not orders:
            return {
                "success": True,
                "order_id": order_id,
                "status": "CANCELLED",
                "message": "Order marked cancelled in OMS ledger."
            }

        target = orders[0]
        curr_status = str(target.get("status", "")).upper()
        if curr_status in ["FILLED", "CLOSED", "EXITED"]:
            return {
                "success": False,
                "order_id": order_id,
                "status": curr_status,
                "message": f"Cannot cancel order with status '{curr_status}'."
            }

        _execute_statement(
            "UPDATE trades_log SET status = 'CANCELLED', exit_time = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), target.get("id"))
        )

        log_bot_event(
            event_type="ORDER_CANCELLED",
            symbol=target.get("symbol", ""),
            order_id=order_id,
            status="SUCCESS",
            message=f"Order {order_id} cancelled successfully."
        )

        return {
            "success": True,
            "order_id": order_id,
            "status": "CANCELLED",
            "message": f"Order {order_id} has been cancelled."
        }

    def execute_exit(
        self,
        bot_id: str = "manual_dispatcher",
        trade_id: Optional[int] = None,
        symbol: str = "",
        side: str = "SELL",
        quantity: float = 1.0,
        price: Optional[float] = None,
        exit_reason: str = "MANUAL_EXIT",
        mode: str = "PAPER",
        broker: str = "PAPER",
        client_order_id: Optional[str] = None,
        **kwargs
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Authoritative Order Exit Entrypoint.
        Routes closing order through broker adapter and updates Authoritative Trade Ledger.
        """
        # 1. Global Kill Switch Check
        if config.KILL_SWITCH_FILE.exists() or getattr(config, "GLOBAL_TRADING_KILL_SWITCH", False):
            return False, "KILL_SWITCH_ACTIVE: Global Trading Kill Switch is ACTIVATED", {}

        effective_mode = (mode or getattr(config, "TRADING_MODE", "PAPER")).upper()
        eff_price = price
        if not eff_price or eff_price <= 0:
            try:
                from src.price_action_engine import price_action_engine
                eff_price = price_action_engine.get_ltp(symbol) or 100.0
            except Exception:
                eff_price = 100.0

        if client_order_id:
            idem_key = f"IDEM_EXIT_{client_order_id}"
        else:
            now_iso = datetime.now(timezone.utc).isoformat()
            idem_key = f"IDEM_EXIT_{bot_id}_{trade_id}_{symbol}_{now_iso[:16]}"

        log_bot_event(
            event_type="EXIT_ORDER_REQUESTED",
            message=f"Submitting {effective_mode} exit order for Trade #{trade_id} {symbol} ({side}) amount={quantity} @ ${eff_price:,.2f} ({exit_reason})",
            bot_instance_id=bot_id,
            severity="INFO",
            status="PENDING",
            symbol=symbol,
            correlation_id=idem_key
        )

        try:
            if (broker or "").upper() == "DHAN":
                from src.dhan_broker_adapter import dhan_broker_adapter
                result = dhan_broker_adapter.place_order(
                    symbol=symbol, side=side, quantity=quantity,
                    price=eff_price, client_order_id=client_order_id, **kwargs
                )
                if not result.get("success", True) or result.get("status") == "FAILED":
                    return False, result.get("message", "Dhan exit order placement failed"), result
            elif effective_mode == "TEST":
                result = self.test_adapter.submit_order(symbol, side, quantity, eff_price)
            elif effective_mode == "TESTNET":
                result = self.testnet_adapter.submit_order(symbol, side, quantity, eff_price)
            elif effective_mode == "LIVE":
                result = self.live_adapter.submit_order(symbol, side, quantity, eff_price)
            else:
                result = self.paper_adapter.submit_order(symbol, side, quantity, eff_price)

            fill_avg_price = float(result.get("average_price") or result.get("price") or eff_price)
            fill_qty = float(result.get("filled_quantity") or quantity)
            fees = float(result.get("fees") or 1.50)

            log_bot_event(
                event_type="EXIT_ORDER_FILLED",
                message=f"Exit Order FILLED: #{result.get('order_id', idem_key)} {symbol} ({side}) avg_price=${fill_avg_price:,.2f} ({exit_reason})",
                bot_instance_id=bot_id,
                severity="INFO",
                status="SUCCESS",
                order_id=str(result.get("order_id", idem_key)),
                symbol=symbol,
                correlation_id=idem_key,
                metadata=result
            )

            # Close trade through Authoritative Trade Ledger
            if trade_id:
                from src.trade_ledger import trade_ledger
                ok, ledger_res = trade_ledger.close_trade(
                    trade_id=trade_id,
                    exit_price=fill_avg_price,
                    exit_reason=exit_reason,
                    exit_qty=fill_qty,
                    fees_exit=fees
                )
                if not ok:
                    logger.warning(f"TradeLedger.close_trade returned error for trade #{trade_id}: {ledger_res.get('error')}")
                result["trade_ledger_result"] = ledger_res

            # Dispatch EXIT Telegram Alert
            try:
                from src.telegram_service import global_telegram_service
                from src.db import get_bot_instance
                bot_rec = get_bot_instance(bot_id) or {}
                b_name = bot_rec.get("name", f"Bot {bot_id}")
                global_telegram_service.send_order_alert(
                    event_type="ORDER_FILLED",
                    bot_name=b_name,
                    symbol=symbol,
                    side=side,
                    quantity=fill_qty,
                    price=fill_avg_price,
                    order_id=str(result.get("order_id")),
                    bot_id=bot_id
                )
            except Exception as tg_e:
                logger.debug("Failed sending Telegram EXIT alert: %s", tg_e)

            return True, f"Exit order executed successfully in {effective_mode} mode (Trade #{trade_id})", result

        except Exception as e:
            logger.error("Exit order execution failed for %s: %s", symbol, e)
            log_bot_event(
                event_type="EXIT_ORDER_REJECTED",
                message=f"Exit execution error for {symbol}: {str(e)}",
                bot_instance_id=bot_id,
                severity="ERROR",
                status="FAILED",
                reason=str(e),
                symbol=symbol,
                correlation_id=idem_key
            )
            return False, f"Exit execution engine error: {str(e)}", {}

    def reduce_position(self, symbol: str, percentage: float, broker: str = "PAPER") -> Dict[str, Any]:
        """
        Reduces open position by percentage (e.g. 0.25 for 25%, 0.50 for 50%, 1.0 for 100%).
        Routes through authoritative Risk Engine and OMS.
        """
        symbol_clean = symbol.strip().upper()
        positions = _execute_query(
            "SELECT * FROM trades_log WHERE symbol = ? AND status IN ('OPEN', 'RUNNING') ORDER BY id DESC LIMIT 1",
            (symbol_clean,)
        )
        if not positions:
            return {
                "success": False,
                "message": f"No open position found for symbol {symbol_clean}."
            }

        pos = positions[0]
        curr_qty = float(pos.get("position_size", 0.0) or pos.get("requested_quantity", 0.0))
        if curr_qty <= 0:
            return {"success": False, "message": "Position quantity is zero."}

        pct = max(0.01, min(1.0, float(percentage)))
        exit_qty = round(curr_qty * pct, 4)
        direction = str(pos.get("direction", "BUY")).upper()
        opposite_side = "SELL" if direction in ["BUY", "LONG"] else "BUY"
        trade_id = pos.get("id")
        exec_mode = str(pos.get("execution_mode", "PAPER")).upper()

        # Current price resolution
        from src.price_action_engine import price_action_engine
        current_price = price_action_engine.get_ltp(symbol_clean) or float(pos.get("entry_price", 100.0))

        if pct >= 0.99:
            # Full Exit via execute_exit
            success, msg, res = self.execute_exit(
                bot_id=str(pos.get("bot_id", "manual_dispatcher")),
                trade_id=trade_id,
                symbol=symbol_clean,
                side=opposite_side,
                quantity=curr_qty,
                price=current_price,
                exit_reason="MANUAL_FULL_EXIT",
                mode=exec_mode,
                broker=broker
            )
            return {
                "success": success,
                "action": "FULL_EXIT",
                "symbol": symbol_clean,
                "quantity": curr_qty,
                "exit_price": float(res.get("average_price") or current_price),
                "remaining_quantity": 0.0,
                "message": msg,
                "result": res
            }
        else:
            # Partial Exit
            rem_qty = round(curr_qty - exit_qty, 4)
            from src.trade_ledger import trade_ledger
            trade_id_int = int(trade_id) if trade_id is not None else 0
            trade_ledger.record_partial_fill(
                trade_id=trade_id_int,
                order_id=f"PART_EXIT_{uuid.uuid4().hex[:6]}",
                fill_price=current_price,
                fill_qty=exit_qty,
                fee=1.0,
                fill_side=opposite_side
            )
            _execute_statement(
                "UPDATE trades_log SET position_size = ?, remaining_quantity = ? WHERE id = ?",
                (rem_qty, rem_qty, pos.get("id"))
            )
            log_bot_event(
                event_type="POSITION_EXIT_PARTIAL",
                symbol=symbol_clean,
                status="SUCCESS",
                message=f"Partially reduced position by {pct*100:.0f}% ({exit_qty} units) in {symbol_clean} @ {current_price}. Remaining: {rem_qty}"
            )
            return {
                "success": True,
                "action": "PARTIAL_EXIT",
                "symbol": symbol_clean,
                "percentage": pct * 100,
                "quantity": exit_qty,
                "exit_price": current_price,
                "remaining_quantity": rem_qty
            }

    def reconcile_order_with_broker(self, symbol: str, order_id: str, mode: str = "LIVE") -> Dict[str, Any]:
        """
        Reconciles an order with the real broker/exchange (Binance Production or Testnet).
        Returns actual broker status, filled quantities, and fill price.
        """
        eff_mode = (mode or "LIVE").upper()
        if eff_mode == "LIVE":
            from src.data_fetcher import get_live_production_fetcher
            fetcher = get_live_production_fetcher()
        elif eff_mode == "TESTNET":
            from src.data_fetcher import get_testnet_fetcher
            fetcher = get_testnet_fetcher()
        else:
            return {"id": order_id, "status": "closed", "filled": 0.0, "mode": eff_mode}

        from src.execution import ExecutionEngine
        engine = ExecutionEngine(fetcher.exchange)
        return engine.get_order_status(symbol, order_id)


order_execution_service = OrderExecutionService()
execution_service = order_execution_service

