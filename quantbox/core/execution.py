"""
Execution handlers for backtest and live trading.

Provides unified interface for order execution that works identically
in both backtest and live trading modes.
"""

from abc import ABC, abstractmethod
from dataclasses import replace
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal
from typing import Dict, List, Optional, Tuple
import logging
import time

from quantbox.core.events import (
    OrderEvent, FillEvent, OrderSide, OrderType, EventQueue
)
from quantbox.core.config import Config


logger = logging.getLogger('ExecutionHandler')


class OrderStateUnknown(RuntimeError):
    """An order may have been executed and the exchange cannot be asked."""


class ExecutionHandler(ABC):
    """
    Abstract base class for execution handlers.
    
    Subclasses implement either backtest or live execution.
    """
    
    def __init__(self, config: Config):
        self.config = config
        self.trading_fee = config.risk.trading_fee
        self.slippage = config.risk.slippage
    
    @abstractmethod
    def execute_order(self, order: OrderEvent) -> Optional[FillEvent]:
        """Execute an order and return fill event."""
        pass
    
    @abstractmethod
    def get_current_price(self, symbol: str) -> float:
        """Get current price for a symbol."""
        pass
    
    def check_order(self, order: OrderEvent) -> Tuple[bool, str]:
        """Check an order against the exchange rules without sending it."""
        return True, "Valid"
    
    def round_quantity(self, quantity: float, symbol: str) -> float:
        """Quantity that would be sent for this symbol."""
        return quantity
    
    def calculate_slippage(self, price: float, side: OrderSide) -> float:
        """Calculate slippage-adjusted price."""
        if side == OrderSide.BUY:
            return price * (1 + self.slippage)
        else:
            return price * (1 - self.slippage)
    
    def calculate_commission(self, quantity: float, price: float) -> float:
        """Calculate trading commission."""
        return quantity * price * self.trading_fee


class BacktestExecutionHandler(ExecutionHandler):
    """
    Execution handler for backtesting.
    
    Simulates order execution using historical data with
    configurable slippage and fee models.
    """
    
    def __init__(self, config: Config):
        super().__init__(config)
        self.current_prices: Dict[str, float] = {}
        self.current_time: datetime = datetime.now(timezone.utc)
        self.order_history: List[OrderEvent] = []
        self.fill_history: List[FillEvent] = []
        
        # Simulation settings
        self.use_ohlc_slippage = True  # Use high/low for slippage
        self.current_ohlc: Dict[str, Dict] = {}  # symbol -> {open, high, low, close}
    
    def update_market_data(
        self, 
        timestamp: datetime,
        prices: Dict[str, float],
        ohlc: Optional[Dict[str, Dict]] = None
    ):
        """Update current market data for simulation."""
        self.current_time = timestamp
        self.current_prices = prices
        if ohlc:
            self.current_ohlc = ohlc
    
    def get_current_price(self, symbol: str) -> float:
        """Get current simulated price."""
        return self.current_prices.get(symbol, 0.0)
    
    def get_execution_price(self, symbol: str, side: OrderSide) -> float:
        """
        Get execution price considering slippage.
        
        Uses OHLC data if available for more realistic simulation.
        """
        base_price = self.get_current_price(symbol)
        
        if self.use_ohlc_slippage and symbol in self.current_ohlc:
            ohlc = self.current_ohlc[symbol]
            slipped = self.calculate_slippage(base_price, side)
            if side == OrderSide.BUY:
                # Buy at higher price (ask simulation)
                return min(ohlc.get('high', slipped), slipped)
            else:
                # Sell at lower price (bid simulation)
                return max(ohlc.get('low', slipped), slipped)
        else:
            return self.calculate_slippage(base_price, side)
    
    def execute_order(self, order: OrderEvent) -> Optional[FillEvent]:
        """
        Execute order in backtest simulation.
        
        Simulates immediate fill for market orders with slippage.
        """
        self.order_history.append(order)
        
        if order.order_type != OrderType.MARKET:
            logger.warning(f"Only MARKET orders supported in backtest, got {order.order_type}")
            return None
        
        # Get execution price with slippage
        fill_price = self.get_execution_price(order.symbol, order.side)
        
        if fill_price <= 0:
            logger.error(f"Invalid price for {order.symbol}: {fill_price}")
            return None
        
        # Calculate commission
        commission = self.calculate_commission(order.quantity, fill_price)
        
        # Calculate actual slippage amount
        base_price = self.get_current_price(order.symbol)
        slippage_amount = abs(fill_price - base_price) * order.quantity
        
        # Create fill event
        fill = FillEvent(
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            fill_quantity=order.quantity,
            fill_price=fill_price,
            commission=commission,
            slippage=slippage_amount,
            execution_time=self.current_time
        )
        
        self.fill_history.append(fill)
        logger.debug(
            f"FILL: {order.symbol} {order.side.value} {order.quantity:.6f} @ {fill_price:.4f} "
            f"(commission: {commission:.4f}, slippage: {slippage_amount:.4f})"
        )
        
        return fill
    
    def get_fill_rate(self) -> float:
        """Get percentage of orders that were filled."""
        if not self.order_history:
            return 0.0
        return len(self.fill_history) / len(self.order_history)


class LiveExecutionHandler(ExecutionHandler):
    """
    Execution handler for live trading.
    
    Interfaces with exchange API for real order execution.
    """
    
    ORDER_DOES_NOT_EXIST = -2013  # Binance error code
    
    # No code (network), unparsable reply (0), internal error or timeout: the
    # order may have been accepted. Any other code is a definite rejection.
    AMBIGUOUS_ERRORS = (None, 0, -1000, -1001, -1006, -1007)
    
    def __init__(self, config: Config, client=None):
        super().__init__(config)
        config.exchange.require_credentials()  # fail closed
        self.set_client(client)
        self.leverage = config.risk.leverage
        self.max_retries = config.exchange.max_retries
        self.retry_delay = config.exchange.retry_delay
        self.settle_seconds = 6.0  # longer than the default 5 s recvWindow
        
        # Symbol info cache
        self._symbol_info: Dict[str, Dict] = {}
    
    def set_client(self, client):
        """Set the exchange client; it must match the configured testnet flag."""
        if client is not None and self.config.exchange.testnet:
            if getattr(client, 'testnet', None) is False:
                raise RuntimeError(
                    "Config asks for the Binance testnet but the client is connected "
                    "to the real exchange; create it with testnet=True."
                )
        self.client = client
    
    def get_symbol_info(self, symbol: str) -> Optional[Dict]:
        """Get symbol trading rules from exchange."""
        if symbol in self._symbol_info:
            return self._symbol_info[symbol]
        
        try:
            info = self.client.futures_exchange_info()
            for symbol_info in info['symbols']:
                if symbol_info['symbol'] == symbol:
                    filters = symbol_info['filters']
                    result = {
                        'quantity_precision': symbol_info['quantityPrecision'],
                        'price_precision': symbol_info['pricePrecision'],
                    }
                    for f in filters:
                        if f['filterType'] == 'LOT_SIZE':
                            result['step_size'] = float(f['stepSize'])
                            result['min_qty'] = float(f['minQty'])
                        elif f['filterType'] == 'PRICE_FILTER':
                            result['tick_size'] = float(f['tickSize'])
                        elif f['filterType'] == 'MIN_NOTIONAL':
                            result['min_notional'] = float(f['notional'])
                    
                    self._symbol_info[symbol] = result
                    return result
            
            logger.error(f"Symbol info not found for {symbol}")
            return None
            
        except Exception as e:
            logger.error(f"Error fetching symbol info for {symbol}: {e}")
            return None
    
    def round_quantity(self, quantity: float, symbol: str) -> float:
        """Round quantity to exchange-compatible precision."""
        info = self.get_symbol_info(symbol)
        if not info:
            return quantity
        
        step_size = info.get('step_size', 0.001)
        precision = info.get('quantity_precision', 3)
        
        # Round down, except that float residue (0.19999999999999998) counts as
        # the full step: otherwise the last step of a position cannot be closed
        step = Decimal(str(step_size))
        steps = Decimal(str(quantity)) / step
        nearest = steps.to_integral_value()
        if abs(steps - nearest) > Decimal('1e-6'):
            nearest = steps.to_integral_value(rounding=ROUND_FLOOR)
        return round(float(nearest * step), precision)
    
    def round_price(self, price: float, symbol: str) -> float:
        """Round price to exchange-compatible precision."""
        info = self.get_symbol_info(symbol)
        if not info:
            return price
        
        tick_size = info.get('tick_size', 0.01)
        precision = info.get('price_precision', 2)
        
        rounded = round(price / tick_size) * tick_size
        return round(rounded, precision)
    
    def validate_order(self, order: OrderEvent) -> Tuple[bool, str]:
        """Validate order against exchange rules."""
        info = self.get_symbol_info(order.symbol)
        if not info:
            return False, "Could not fetch symbol info"
        
        # Check minimum quantity
        if order.quantity <= 0:
            return False, "Quantity rounds to zero"
        if order.quantity < info.get('min_qty', 0):
            return False, f"Quantity below minimum: {order.quantity} < {info['min_qty']}"
        
        # Minimum notional; the exchange exempts reduce-only orders, and a
        # small remainder must stay closable
        if order.reduce_only:
            return True, "Valid"
        price = self.get_current_price(order.symbol)
        notional = order.quantity * price
        if notional < info.get('min_notional', 0):
            return False, f"Notional below minimum: {notional} < {info['min_notional']}"
        
        return True, "Valid"
    
    def check_order(self, order: OrderEvent) -> Tuple[bool, str]:
        """Validate what would actually be sent, i.e. the rounded quantity."""
        return self.validate_order(
            replace(order, quantity=self.round_quantity(order.quantity, order.symbol))
        )
    
    def get_current_price(self, symbol: str) -> float:
        """Get current price from exchange."""
        try:
            ticker = self.client.futures_symbol_ticker(symbol=symbol)
            return float(ticker['price'])
        except Exception as e:
            logger.error(f"Error fetching price for {symbol}: {e}")
            return 0.0
    
    def execute_order(self, order: OrderEvent) -> Optional[FillEvent]:
        """Execute order on exchange."""
        if not self.client:
            logger.error("No exchange client configured")
            return None
        
        if order.order_type != OrderType.MARKET:
            logger.error(f"Only MARKET orders are supported, got {order.order_type}")
            return None
        
        is_valid, message = self.check_order(order)
        if not is_valid:
            logger.error(f"Order validation failed: {message}")
            return None
        order = replace(order, quantity=self.round_quantity(order.quantity, order.symbol))
        
        # Set leverage
        try:
            self.client.futures_change_leverage(
                symbol=order.symbol, 
                leverage=self.leverage
            )
        except Exception as e:
            logger.warning(f"Could not set leverage: {e}")
        
        result = self._submit_order(order)
        if result is None:
            return None
        return self._fill_from_result(order, result)
    
    def _submit_order(self, order: OrderEvent) -> Optional[Dict]:
        """
        Send the order, resending only when it is known not to have arrived.
        
        A timeout can hide an accepted order, and Binance does not reject a
        reused client id once the first order is filled, so a blind resend
        could double the position.
        """
        params = {
            'symbol': order.symbol,
            'side': order.side.value,
            'type': order.order_type.value,
            'quantity': order.quantity,
            'newClientOrderId': order.order_id,
            'newOrderRespType': 'RESULT',  # the default ACK has no fill data
        }
        if order.reduce_only:
            params['reduceOnly'] = 'true'
        
        for attempt in range(self.max_retries):
            try:
                return self.client.futures_create_order(**params)
            except Exception as e:
                logger.warning(f"Order execution attempt {attempt + 1} failed: {e}")
                ambiguous = getattr(e, 'code', None) in self.AMBIGUOUS_ERRORS
            
            if ambiguous:
                # Past the receive window a delayed request can no longer be accepted
                time.sleep(self.settle_seconds)
                result = self._find_order(order)
                if result is not None:
                    return result
            elif attempt < self.max_retries - 1:
                time.sleep(self.retry_delay * (2 ** attempt))
        
        logger.error(f"Failed to execute order after {self.max_retries} attempts")
        return None
    
    def _find_order(self, order: OrderEvent) -> Optional[Dict]:
        """Look an order up by client id. None if it does not exist, raises if unknown."""
        for attempt in range(self.max_retries):
            try:
                return self.client.futures_get_order(
                    symbol=order.symbol, origClientOrderId=order.order_id
                )
            except Exception as e:
                if getattr(e, 'code', None) == self.ORDER_DOES_NOT_EXIST:
                    return None
                logger.warning(f"Order lookup attempt {attempt + 1} failed: {e}")
                if attempt < self.max_retries - 1:
                    time.sleep(self.retry_delay * (2 ** attempt))
        raise OrderStateUnknown(
            f"Order {order.order_id} ({order.symbol} {order.side.value} {order.quantity}) "
            f"may or may not have been executed; check the exchange"
        )
    
    def _fill_from_result(self, order: OrderEvent, result: Dict) -> Optional[FillEvent]:
        """Build a fill from the exchange response, or None if nothing was executed."""
        if float(result.get('executedQty', 0)) <= 0:
            # Accepted but not matched yet: read the final state
            result = self._find_order(order) or result
        
        quantity = float(result.get('executedQty', 0))
        price = float(result.get('avgPrice') or 0)
        if quantity <= 0 or price <= 0:
            logger.error(
                f"Order {order.order_id} ({order.symbol}) not filled: "
                f"status={result.get('status')}, executedQty={quantity}, avgPrice={price}"
            )
            return None
        
        fill = FillEvent(
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            fill_quantity=quantity,
            fill_price=price,
            # The order response has no commission; estimate it from the fee rate
            commission=self.calculate_commission(quantity, price),
            exchange_order_id=str(result['orderId']),
            execution_time=datetime.now(timezone.utc)
        )
        logger.info(
            f"Order executed: {order.symbol} {order.side.value} "
            f"{fill.fill_quantity} @ {fill.fill_price}"
        )
        return fill
    
    def close_position(self, symbol: str, quantity: float) -> Optional[FillEvent]:
        """Close an existing position."""
        side = OrderSide.SELL if quantity > 0 else OrderSide.BUY
        
        order = OrderEvent(
            symbol=symbol,
            side=side,
            quantity=abs(quantity),
            order_type=OrderType.MARKET,
            reduce_only=True
        )
        
        return self.execute_order(order)
    
    def close_all_positions(self) -> List[FillEvent]:
        """Close all open positions."""
        fills = []
        
        try:
            positions = self.client.futures_account()['positions']
            for pos in positions:
                qty = float(pos['positionAmt'])
                if abs(qty) > 0:
                    fill = self.close_position(pos['symbol'], qty)
                    if fill:
                        fills.append(fill)
        except Exception as e:
            logger.error(f"Error closing all positions: {e}")
        
        return fills
    
    def get_account_balance(self, asset: str = 'USDT') -> float:
        """Get available account balance. Raises if the exchange cannot be asked."""
        for balance in self.client.futures_account_balance():
            if balance['asset'] == asset:
                return float(balance['availableBalance'])
        return 0.0
    
    def get_open_positions(self) -> List[Dict]:
        """Get list of open positions. Raises if the exchange cannot be asked."""
        return [
            {
                'symbol': pos['symbol'],
                'quantity': float(pos['positionAmt']),
                'entry_price': float(pos['entryPrice']),
                'unrealized_pnl': float(pos['unrealizedProfit']),
                'leverage': int(pos['leverage'])
            }
            for pos in self.client.futures_account()['positions']
            if abs(float(pos['positionAmt'])) > 0
        ]


def create_execution_handler(config: Config, client=None) -> ExecutionHandler:
    """
    Factory function to create appropriate execution handler.
    
    Only LIVE sends orders to the exchange; PAPER fills are simulated.
    """
    from quantbox.core.config import TradingMode
    
    if config.mode == TradingMode.LIVE:
        return LiveExecutionHandler(config, client)
    return BacktestExecutionHandler(config)
