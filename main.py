# Strategy: favor short-term dips within a positive longer-term trend.
#!/usr/bin/env python3
"""Deterministic paper trader for agent-fun/bars-replay/v1.

Reads one JSON message per input line and emits one compact JSON reply per
batch. It uses no network, clock, environment variables, or randomness.
"""
import json
import sys


TOP_K = 3
TARGET_BPS = 2400
REBALANCE_EVERY = 12
MAX_SLIPPAGE_BPS = 1000


def as_int(value, default=0):
    """Parse protocol integer values, which are commonly decimal strings."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def safe_ratio(numerator, denominator):
    """Return a float ratio only when both inputs are usable."""
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


class Trader:
    def __init__(self, hello):
        self.symbols = {}
        self.history = {}
        self.latest = {}
        self.warmup = max(0, as_int(hello.get("warmup_bars", 0)))
        self.minimum = max(
            0, as_int(hello.get("fees", {}).get("min_notional_quote_units", 0))
        )
        for item in hello.get("symbols", []):
            if not isinstance(item, dict):
                continue
            symbol = item.get("symbol")
            if not isinstance(symbol, str) or not symbol:
                continue
            self.symbols[symbol] = {
                "price_scale": max(0, as_int(item.get("price_scale", 0))),
                "qty_scale": max(0, as_int(item.get("qty_scale", 0))),
            }
            self.history[symbol] = []
            self.latest[symbol] = None
        self.peak_equity = None
        self.next_rebalance = None
        self.pending_buys = None
        self.stopped = False
        self.order_number = 0

    def add_bars(self, bars):
        """Append a close for every known symbol, carrying prices forward."""
        present = {}
        for bar in bars if isinstance(bars, list) else []:
            if not isinstance(bar, dict):
                continue
            symbol = bar.get("symbol")
            if symbol not in self.history:
                continue
            close = as_int(bar.get("c"), None)
            if close is not None and close >= 0:
                present[symbol] = close
        for symbol in self.history:
            if symbol in present:
                self.latest[symbol] = present[symbol]
            self.history[symbol].append(self.latest[symbol])

    def score(self, symbol):
        """Calculate the dip-within-trend score when a usable close exists."""
        closes = self.history[symbol]
        if not closes or closes[-1] is None:
            return None
        current = closes[-1]

        def reference(lookback):
            index = len(closes) - 1 - lookback
            if index >= 0 and closes[index] is not None:
                return closes[index]
            for value in closes:
                if value is not None:
                    return value
            return None

        six_ago = reference(6)
        twenty_four_ago = reference(24)
        short_change = safe_ratio(current, six_ago)
        long_change = safe_ratio(current, twenty_four_ago)
        if short_change is None or long_change is None:
            return None
        return -(short_change - 1.0) + 0.5 * (long_change - 1.0)

    def chosen_symbols(self):
        ranked = []
        for symbol in self.symbols:
            value = self.score(symbol)
            if value is not None:
                ranked.append((value, symbol))
        ranked.sort(key=lambda pair: (-pair[0], pair[1]))
        return {symbol for _, symbol in ranked[:TOP_K]}

    def position_value(self, symbol, position):
        """Convert integer quantity and price into integer quote units."""
        close = self.latest.get(symbol)
        if close is None:
            return 0
        scales = self.symbols[symbol]
        quote_scale = max(
            0, as_int(getattr(self, "quote_scale", 0))
        )
        denominator = 10 ** (scales["qty_scale"] + scales["price_scale"])
        if denominator <= 0:
            return 0
        quantity = as_int(position.get("qty", 0))
        return quantity * close * (10 ** quote_scale) // denominator

    def make_order(self, side, symbol, amount, field):
        self.order_number += 1
        return {
            "side": side,
            "client_id": "o" + str(self.order_number),
            "symbol": symbol,
            field: str(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def on_batch(self, message):
        self.add_bars(message.get("bars", []))
        account = message.get("account", {})
        if not isinstance(account, dict):
            account = {}
        positions = {}
        for item in account.get("positions", []):
            if isinstance(item, dict) and item.get("symbol") in self.symbols:
                positions[item["symbol"]] = item
        equity = as_int(account.get("equity_quote_units", 0))
        cash = max(0, as_int(account.get("cash_quote_units", 0)))
        orders = []

        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        if self.stopped:
            return self.reply(message, orders)

        if (
            self.peak_equity is not None
            and self.peak_equity > 0
            and equity * 10000 < self.peak_equity * 8200
            and positions
        ):
            for symbol in sorted(positions):
                quantity = as_int(positions[symbol].get("qty", 0))
                if quantity > 0:
                    orders.append(self.make_order("sell", symbol, quantity, "qty"))
            self.stopped = True
            self.pending_buys = None
            return self.reply(message, orders)

        seq = as_int(message.get("seq", 0))
        if self.pending_buys is not None:
            chosen = self.pending_buys
            self.pending_buys = None
            self.buy_targets(chosen, positions, equity, cash, orders)
            return self.reply(message, orders)

        if seq < self.warmup or len(next(iter(self.history.values()), [])) < 25:
            return self.reply(message, orders)
        if self.next_rebalance is not None and seq < self.next_rebalance:
            return self.reply(message, orders)

        chosen = self.chosen_symbols()
        sells_sent = False
        for symbol in sorted(positions):
            position = positions[symbol]
            quantity = as_int(position.get("qty", 0))
            if quantity <= 0:
                continue
            value = self.position_value(symbol, position)
            target = equity * TARGET_BPS // 10000
            if symbol not in chosen:
                orders.append(self.make_order("sell", symbol, quantity, "qty"))
                sells_sent = True
            elif value > target * 110 // 100 and value > 0:
                excess = quantity * (value - target) // value
                if excess > 0:
                    orders.append(self.make_order("sell", symbol, excess, "qty"))
                    sells_sent = True

        self.next_rebalance = seq + REBALANCE_EVERY
        if sells_sent:
            self.pending_buys = chosen
        else:
            self.buy_targets(chosen, positions, equity, cash, orders)
        return self.reply(message, orders)

    def buy_targets(self, chosen, positions, equity, cash, orders):
        target = equity * TARGET_BPS // 10000
        remaining = cash
        for symbol in sorted(chosen):
            position = positions.get(symbol, {})
            current_value = self.position_value(symbol, position)
            deficit = target - current_value
            amount = min(deficit, remaining)
            if amount < self.minimum or amount <= 0:
                continue
            orders.append(
                self.make_order("buy", symbol, amount, "notional_quote_units")
            )
            remaining -= amount

    @staticmethod
    def reply(message, orders):
        return {"type": "reply", "seq": message.get("seq"), "orders": orders}


def main():
    trader = None
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(message, dict):
            continue
        kind = message.get("type")
        if kind == "done":
            return
        if kind == "hello":
            trader = Trader(message)
            trader.quote_scale = max(
                0, as_int(message.get("capital", {}).get("quote_scale", 0))
            )
            continue
        if kind == "batch" and trader is not None:
            reply = trader.on_batch(message)
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
