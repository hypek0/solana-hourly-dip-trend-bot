# Paper trading strategy that simulates signal-driven trades without submitting orders.
#!/usr/bin/env python3
"""Deterministic hourly Solana paper-trading strategy for bars-replay/v1."""

import json
import sys

TOP_K = 3
TARGET_BPS = 2400
REBALANCE_EVERY = 12


def as_int(value, default=0):
    """Parse protocol integer fields without allowing malformed data to crash us."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def close_value(bar):
    """Return an integer close or None when the bar does not provide one."""
    if not isinstance(bar, dict) or "c" not in bar:
        return None
    try:
        return int(bar["c"])
    except (TypeError, ValueError, OverflowError):
        return None


def strategy_score(history, lookback):
    """Return the close-to-lookback return, or None without usable prices."""
    current = next((value for value in reversed(history) if value is not None), None)
    if current is None or current == 0:
        return None

    index = len(history) - 1 - lookback
    reference = history[index] if index >= 0 else None
    if reference is None:
        reference = next((value for value in history if value is not None), None)
    if reference is None or reference == 0:
        return None
    return current / reference - 1.0


def score(history):
    """Favor a short pullback when the longer trend remains positive."""
    six_bar_return = strategy_score(history, 6)
    twenty_four_bar_return = strategy_score(history, 24)
    if six_bar_return is None or twenty_four_bar_return is None:
        return None
    return -six_bar_return + 0.5 * twenty_four_bar_return


def position_value(qty, close, quote_scale, qty_scale, price_scale):
    """Convert scaled integer quantity and price to scaled quote units."""
    if close is None:
        return 0
    denominator = 10 ** (qty_scale + price_scale)
    if denominator <= 0:
        return 0
    return qty * close * (10 ** quote_scale) // denominator


def main():
    symbols = {}
    histories = {}
    latest_closes = {}
    warmup_bars = 0
    min_notional = 0
    quote_scale = 0
    first_rebalance = None
    deferred_buys = None
    client_number = 0
    peak_equity = 0
    drawdown_tripped = False
    batch_count = 0

    def next_id():
        nonlocal client_number
        client_number += 1
        return "o" + str(client_number)

    for line in sys.stdin:
        try:
            message = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(message, dict):
            continue

        kind = message.get("type")
        if kind == "done":
            break

        if kind == "hello":
            capital = message.get("capital", {})
            fees = message.get("fees", {})
            if isinstance(capital, dict):
                quote_scale = as_int(capital.get("quote_scale", 0))
            if isinstance(fees, dict):
                min_notional = as_int(fees.get("min_notional_quote_units", 0))
            warmup_bars = max(0, as_int(message.get("warmup_bars", 0)))

            symbols = {}
            histories = {}
            latest_closes = {}
            entries = message.get("symbols", [])
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    name = entry.get("symbol")
                    if not isinstance(name, str):
                        continue
                    symbols[name] = {
                        "qty_scale": max(0, as_int(entry.get("qty_scale", 0))),
                        "price_scale": max(0, as_int(entry.get("price_scale", 0))),
                    }
                    histories[name] = []
                    latest_closes[name] = None
            continue

        if kind != "batch":
            continue

        seq = as_int(message.get("seq", 0))
        bars = message.get("bars", [])
        present = {}
        if isinstance(bars, list):
            for bar in bars:
                if not isinstance(bar, dict):
                    continue
                name = bar.get("symbol")
                if name in symbols:
                    present[name] = close_value(bar)

        for name in symbols:
            if name in present and present[name] is not None:
                latest_closes[name] = present[name]
            histories[name].append(latest_closes[name])
        batch_count += 1

        account = message.get("account", {})
        if not isinstance(account, dict):
            account = {}
        equity = max(0, as_int(account.get("equity_quote_units", 0)))
        cash = max(0, as_int(account.get("cash_quote_units", 0)))
        if equity > peak_equity:
            peak_equity = equity

        positions = {}
        raw_positions = account.get("positions", [])
        if isinstance(raw_positions, list):
            for item in raw_positions:
                if not isinstance(item, dict):
                    continue
                name = item.get("symbol")
                if name in symbols:
                    positions[name] = as_int(item.get("qty", 0))

        orders = []
        if (
            not drawdown_tripped
            and peak_equity > 0
            and equity * 10000 < peak_equity * 8200
        ):
            held = False
            for name, qty in sorted(positions.items()):
                if qty > 0:
                    orders.append({
                        "side": "sell",
                        "client_id": next_id(),
                        "symbol": name,
                        "qty": str(qty),
                        "max_slippage_bps": 1000,
                    })
                    held = True
            if held:
                drawdown_tripped = True
                deferred_buys = None

        elif not drawdown_tripped:
            ranked = []
            for name, history in histories.items():
                value = score(history)
                if value is not None:
                    ranked.append((value, name))
            ranked.sort(key=lambda pair: (-pair[0], pair[1]))
            chosen = {name for _, name in ranked[:TOP_K]}

            history_length = len(next(iter(histories.values()), []))
            if (
                first_rebalance is None
                and seq >= warmup_bars
                and history_length >= 25
            ):
                first_rebalance = batch_count

            is_rebalance = (
                first_rebalance is not None
                and (batch_count - first_rebalance) % REBALANCE_EVERY == 0
            )

            do_buys = False
            target_set = chosen
            if deferred_buys is not None:
                target_set = deferred_buys
                do_buys = True
                deferred_buys = None
            elif is_rebalance and seq >= warmup_bars:
                do_buys = True

            if do_buys:
                sells = []
                for name, qty in sorted(positions.items()):
                    if qty <= 0:
                        continue
                    close = latest_closes.get(name)
                    info = symbols[name]
                    value = position_value(
                        qty,
                        close,
                        quote_scale,
                        info["qty_scale"],
                        info["price_scale"],
                    )
                    target = equity * TARGET_BPS // 10000 if name in target_set else 0

                    if name not in target_set:
                        sell_qty = qty
                    elif value > target * 110 // 100 and value > 0:
                        sell_qty = qty * (value - target) // value
                    else:
                        sell_qty = 0

                    if sell_qty > 0:
                        sells.append({
                            "side": "sell",
                            "client_id": next_id(),
                            "symbol": name,
                            "qty": str(sell_qty),
                            "max_slippage_bps": 1000,
                        })

                if sells:
                    orders.extend(sells)
                    deferred_buys = set(target_set)
                else:
                    for name in sorted(target_set):
                        info = symbols[name]
                        qty = max(0, positions.get(name, 0))
                        current = position_value(
                            qty,
                            latest_closes.get(name),
                            quote_scale,
                            info["qty_scale"],
                            info["price_scale"],
                        )
                        target = equity * TARGET_BPS // 10000
                        deficit = target - current
                        amount = min(deficit, cash)
                        if amount >= min_notional and amount > 0:
                            orders.append({
                                "side": "buy",
                                "client_id": next_id(),
                                "symbol": name,
                                "notional_quote_units": str(amount),
                                "max_slippage_bps": 1000,
                            })
                            cash -= amount

        reply = {
            "type": "reply",
            "seq": message.get("seq"),
            "orders": orders,
        }
        sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
