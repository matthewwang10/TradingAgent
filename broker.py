import asyncio
import sys
if sys.version_info >= (3, 10):
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

import logging
from dataclasses import dataclass
from typing import Optional

from ib_insync import IB, Stock, MarketOrder, LimitOrder, util

# Logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Config

@dataclass
class IBKRConfig:
    """Connection settings - to edit later"""
    host: str = "127.0.0.1"
    port: int = 7497          # 7497 = TWS paper | 7496 = TWS live | 4002 = Gateway paper | 4001 = Gateway live
    client_id: int = 1        # Must be unique per simultaneous connection
    timeout: int = 10         # Seconds to wait when connecting
    readonly: bool = False    # Set True for monitoring-only mode (no order execution)

# Position Snapshot

@dataclass
class PositionSnapshot:
    symbol: str
    shares: float
    avg_cost: float
    market_price: float
    market_value: float
    unrealized_pnl: float

    @property
    def weight(self) -> Optional[float]:
        "Fill in once total portfolio value is known"
        return None

class IBKRBroker:
    """
        Thin wrapper around ib_insync that exposes only what the strategy agent needs:
            - connect / disconnect
            - get live price
            - get current positions
            - get account cash
            - place a market order (buy or sell)
            - place a limit order
            - cancel all open orders for a symbol
        """

    STRATEGY_SYMBOLS = ["TQQQ", "TMF", "IEF"] # Change this when strategy changes

    def __init__(self, config: IBKRConfig = IBKRConfig()):
        self.config = config
        self.ib = IB()
        self._contracts: dict[str, Stock] = {}

    # Connect to IBK

    def connect(self) -> None:

        if self.ib.isConnected():
            logger.info("Already connected to IBKR.")
            return

        import asyncio, sys
        if sys.version_info >= (3, 10):
            try:
                asyncio.get_event_loop()
            except RuntimeError:
                asyncio.set_event_loop(asyncio.new_event_loop())

        logger.info("Connecting to IBKR at %s:%s (clientId=%s)…",
                    self.config.host, self.config.port, self.config.client_id)

        self.ib.connect(
            host=self.config.host,
            port=self.config.port,
            clientId=self.config.client_id,
            timeout=self.config.timeout,
            readonly=self.config.readonly,
        )

        logger.info("Connected. Server version: %s", self.ib.client.serverVersion())

    def disconnect(self) -> None:
        if self.ib.isConnected():
            self.ib.disconnect()
            logger.info("Disconnected from IBKR.")

    def is_connected(self) -> bool:
        return self.ib.isConnected()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *_):
        self.disconnect()

    # Contracts

    def _get_contract(self, symbol: str) -> Stock:
        # Returns a SMART-routed stock contract
        if symbol not in self._contracts:
            contract = Stock(symbol, "SMART", "USD")
            self.ib.qualify_contract(contract)
            self._contracts[symbol] = contract
        return self._contracts[symbol]

    # Market Data

    def get_price(self, symbol: str) -> float:
        # Uses snapshot to return the latest market price for a symbol
        contract = self._get_contract(symbol)
        [ticker] = self.ib.reqTickers(contract)
        price = ticker.marketPrice()
        if price != price:
            price = ticker.close

        if not price or price != price:
            raise RuntimeError(f"Could not obtain a valid price for {symbol}.")

        logger.debug("Price for %s: %.4f", symbol, price)

        return price

    def get_prices(self, symbols: list[str] | None = None) -> dict[str, float]:
        # Same as above but for getting multiple prices
        symbols = symbols or self.STRATEGY_SYMBOLS
        contracts = [self._get_contract(s) for s in symbols]
        tickers = self.ib.reqTickers(*contracts)
        result = {}
        for ticker in tickers:
            sym = ticker.contract.symbol
            price = ticker.marketPrice()
            if price != price:
                price = ticker.close
            result[sym] = price
        return result

    # Positions

    def get_positions(self) -> dict[str, PositionSnapshot]:
        raw_positions = self.ib.positions()
        prices = self.get_prices()
        snapshots = dict[str, PositionSnapshot] = {}

        for pos in raw_positions:
            symbol = pos.contract.symbol
            if symbol not in self.STRATEGY_SYMBOLS:
                continue
            market_price = prices.get(symbol, pos.avgCost)
            shares = pos.position
            market_value = shares * market_price

            snapshots[symbol] = PositionSnapshot(
                symbol = symbol,
                shares = shares,
                avg_cost = pos.avgCost,
                market_price=market_price,
                market_value=market_value,
                unrealized_pnl = market_price - (shares * pos.avgCost),
            )

        return snapshots

    def get_portfolio_value(self) -> float:
        # Returns the total value of the portfolio
        account_values = self.ib.accounts()
        for av in account_values:
            if av.tag == "NetLiquidation" and av.currency == "USD":
                value = float(av.value)
                logger.info("Net liquidation value: $%.2f", value)
                return value
        raise RuntimeError("Could not retrieve NetLiquidation from account values.")

    def get_cash(self) -> float:
        # Returns available funds
        account_values = self.ib.accountValues()
        for av in account_values:
            if av.tag == "AvailableFunds" and av.currency == "USD":
                return float(av.value)
        raise RuntimeError("Could not retrieve AvailableFunds.")

    # Execute orders

    def _place_order(self, symbol: str, action: str, quantity: int, order) -> dict:
        if self.config.readonly:
            logger.warning(
                "[READONLY MODE] Would place %s %s x%d — skipped.", action, symbol, quantity
            )
            return {"status": "readonly_skipped", "symbol": symbol, "action": action, "qty": quantity}

        if quantity <= 0:
            logger.warning("Order quantity is 0 for %s — skipped.", symbol)
            return {"status": "skipped_zero_qty", "symbol": symbol}

        contract = self.get_contract(symbol)
        order.action = action
        order.totalQuantity = quantity

        trade = self.ib.placeOrder(contract, order)
        logger.info("Order placed: %s %s x%d (orderId=%s)", action, symbol, quantity, trade.order.orderId)

        timeout = 30
        self.ib.sleep(0)
        for _ in range(timeout):
            self.ib.sleep(1)
            if trade.orderStatus.status in ("Filled", "Cancelled", "Inactive"):
                break

        status = trade.orderStatus.status
        filled = trade.orderStatus.filled
        avg_fill = trade.orderStatus.avgFillPrice

        logger.info(
            "Order result: %s %s x%d → status=%s filled=%s avgPrice=%.4f",
            action, symbol, quantity, status, filled, avg_fill,
        )
        return {
            "status": status,
            "symbol": symbol,
            "action": action,
            "qty_requested": quantity,
            "qty_filled": filled,
            "avg_fill_price": avg_fill,
            "order_id": trade.order.orderId,
        }

    def market_buy(self, symbol: str, quantity: int) -> dict:
        """Submit a market BUY order."""
        return self._place_order(symbol, "BUY", quantity, MarketOrder("BUY", quantity))

    def market_sell(self, symbol: str, quantity: int) -> dict:
        """Submit a market SELL order."""
        return self._place_order(symbol, "SELL", quantity, MarketOrder("SELL", quantity))

    def limit_buy(self, symbol: str, quantity: int, limit_price: float) -> dict:
        """Submit a limit BUY order."""
        return self._place_order(symbol, "BUY", quantity, LimitOrder("BUY", quantity, limit_price))

    def limit_sell(self, symbol: str, quantity: int, limit_price: float) -> dict:
        """Submit a limit SELL order."""
        return self._place_order(symbol, "SELL", quantity, LimitOrder("SELL", quantity, limit_price))

    def cancel_all_orders(self, symbol: str | None = None) -> None:
        """
        Cancel all open orders, optionally filtered by symbol.
        Useful for cleanup before a rebalance or emergency exit.
        """
        open_trades = self.ib.openTrades()
        for trade in open_trades:
            if symbol and trade.contract.symbol != symbol:
                continue
            self.ib.cancelOrder(trade.order)
            logger.info("Cancelled order %s for %s", trade.order.orderId, trade.contract.symbol)

    # Helper methods

    def buy_dollars(self, symbol: str, dollar_amount: float) -> dict:
        # Buys dollar_amount of symbol
        price = self.get_price(symbol)
        quantity = int(dollar_amount // price)
        if (quantity == 0):
            logger.warning("buy_dollars: $%.2f is less than one share of %s at $%.2f", dollar_amount, symbol, price)
            return {"status": "skipped_below_one_share"}
        logger.info("buy_dollars: %s → $%.2f ÷ $%.4f = %d shares", symbol, dollar_amount, price, quantity)
        return self.market_buy(symbol, quantity)

    def sell_all(self, symbol: str) -> dict:
        # Sell the entire position in symbol
        positions = self.get_positions()
        if (symbol not in positions):
            logger.info("sell_all: no position in %s.", symbol)
            return {"status": "no_position"}
        shares = int(positions[symbol].shares)
        return self.market_sell(symbol, shares)

    def liquidate_to_ief(self) -> list[dict]:
        """
        Black swan response: sell all TQQQ and TMF, buy IEF with proceeds.
        Called by strategy.py when a >20% intraday drop is detected.
        """
        logger.warning("⚠️  LIQUIDATING TO IEF — black swan filter triggered.")
        results = []
        for symbol in ["TQQQ", "TMF"]:
            result = self.sell_all(symbol)
            results.append(result)

        # Give orders a moment to settle, then deploy cash into IEF
        self.ib.sleep(2)
        cash = self.get_cash()
        if cash > 0:
            results.append(self.buy_dollars("IEF", cash * 0.99))  # 1% buffer for settlement
        return results

    def restore_from_ief(self) -> list[dict]:
        """
        Recovery: sell all IEF, split proceeds 50/50 into TQQQ and TMF.
        Called by strategy.py when TQQQ recovers above the exit price.
        """
        logger.info("✅  Restoring 50/50 TQQQ-TMF from IEF.")
        results = []
        results.append(self.sell_all("IEF"))

        self.ib.sleep(2)
        cash = self.get_cash()
        half = (cash * 0.99) / 2  # 1% buffer; split evenly
        results.append(self.buy_dollars("TQQQ", half))
        results.append(self.buy_dollars("TMF", half))
        return results


if __name__ == "__main__":
    import asyncio
    import sys

    # Python 3.10+ no longer creates an event loop automatically.
    # ib_insync requires one to exist before anything is imported or called.
    if sys.version_info >= (3, 10):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    util.startLoop()  # needed for Jupyter / interactive use; harmless in scripts

    config = IBKRConfig(
        host="127.0.0.1",
        port=7497,  # paper trading port
        client_id=1,
        readonly=True,  # safe — no orders will be placed
    )

    with IBKRBroker(config) as broker:
        print("\n=== Prices ===")
        prices = broker.get_prices()
        for sym, px in prices.items():
            print(f"  {sym}: ${px:.2f}")

        print("\n=== Portfolio Value ===")
        print(f"  ${broker.get_portfolio_value():,.2f}")

        print("\n=== Positions ===")
        positions = broker.get_positions()
        if positions:
            for sym, pos in positions.items():
                print(f"  {sym}: {pos.shares} shares @ ${pos.market_price:.2f} = ${pos.market_value:,.2f}")
        else:
            print("  No positions in strategy symbols.")






