from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Optional


def gross_pnl(side: str, open_price: float, close_price: float, volume: float) -> float:
    direction = 1.0 if str(side).upper() == "BUY" else -1.0
    return (float(close_price) - float(open_price)) * float(volume) * direction


def net_pnl(
    side: str,
    open_price: float,
    close_price: float,
    volume: float,
    commission: float = 0.0,
    swap: float = 0.0,
) -> float:
    return gross_pnl(side, open_price, close_price, volume) - float(commission) - float(swap)


def pip_value(symbol_digits: int, lot_size: float, volume: float) -> float:
    pip_size = 10 ** -(max(int(symbol_digits), 0) - 1)
    return pip_size * (float(volume) / float(lot_size)) * float(lot_size)


@dataclass(frozen=True)
class ConversionSymbol:
    symbol_id: int
    base_asset_id: int
    quote_asset_id: int
    bid: Optional[float] = None
    ask: Optional[float] = None


def _mid(symbol: ConversionSymbol) -> Optional[float]:
    if symbol.bid is not None and symbol.ask is not None:
        return (float(symbol.bid) + float(symbol.ask)) / 2.0
    if symbol.bid is not None:
        return float(symbol.bid)
    if symbol.ask is not None:
        return float(symbol.ask)
    return None


def conversion_chain(
    symbols: Iterable[ConversionSymbol],
    from_asset_id: int,
    to_asset_id: int,
    max_depth: int = 3,
) -> list[ConversionSymbol]:
    if from_asset_id == to_asset_id:
        return []
    by_base: dict[int, list[ConversionSymbol]] = {}
    by_quote: dict[int, list[ConversionSymbol]] = {}
    for symbol in symbols:
        by_base.setdefault(symbol.base_asset_id, []).append(symbol)
        by_quote.setdefault(symbol.quote_asset_id, []).append(symbol)

    queue: list[tuple[int, list[ConversionSymbol]]] = [(from_asset_id, [])]
    seen = {from_asset_id}
    while queue:
        asset_id, path = queue.pop(0)
        if len(path) >= max_depth:
            continue
        neighbors = [(s, s.quote_asset_id) for s in by_base.get(asset_id, [])] + [
            (s, s.base_asset_id) for s in by_quote.get(asset_id, [])
        ]
        for symbol, next_asset in neighbors:
            if symbol in path:
                continue
            next_path = path + [symbol]
            if next_asset == to_asset_id:
                return next_path
            if next_asset not in seen:
                seen.add(next_asset)
                queue.append((next_asset, next_path))
    return []


def convert_amount(
    amount: float,
    from_asset_id: int,
    to_asset_id: int,
    symbols: Iterable[ConversionSymbol],
) -> Optional[float]:
    if from_asset_id == to_asset_id:
        return float(amount)
    chain = conversion_chain(symbols, from_asset_id, to_asset_id)
    if not chain:
        return None
    value = float(amount)
    current = from_asset_id
    for symbol in chain:
        price = _mid(symbol)
        if price is None or price == 0:
            return None
        if symbol.base_asset_id == current:
            value = value * price
            current = symbol.quote_asset_id
        elif symbol.quote_asset_id == current:
            value = value / price
            current = symbol.base_asset_id
        else:
            return None
    return value if current == to_asset_id else None


def quantize(value: float, digits: int = 2) -> str:
    q = Decimal("1").scaleb(-int(digits))
    return str(Decimal(str(value)).quantize(q, rounding=ROUND_HALF_UP))
