"""Bot settings endpoints grouped by concern."""
from bot_settings.views.candles import delete_candles, get_candles, get_latest_candle
from bot_settings.views.risk import (
    get_profit_and_loss_margin,
    get_risks,
    profit_and_loss_margin,
    save_risks,
)
from bot_settings.views.serializers import EmailSerializer, SymbolSerializer
from bot_settings.views.subscriptions import Subscribe, Unsubscribe
from bot_settings.views.symbol_catalogue import (
    symbols_catalogue_add,
    symbols_catalogue_delete,
    symbols_catalogue_list,
)
from bot_settings.views.trading import (
    delete_symbol,
    get_start_time,
    get_strategy,
    get_symbol,
    save_symbols,
    save_token_and_strategy,
    update_trading_status,
)

__all__ = [
    "EmailSerializer",
    "Subscribe",
    "SymbolSerializer",
    "Unsubscribe",
    "delete_candles",
    "delete_symbol",
    "get_candles",
    "get_latest_candle",
    "get_profit_and_loss_margin",
    "get_risks",
    "get_start_time",
    "get_strategy",
    "get_symbol",
    "profit_and_loss_margin",
    "save_risks",
    "save_symbols",
    "save_token_and_strategy",
    "symbols_catalogue_add",
    "symbols_catalogue_delete",
    "symbols_catalogue_list",
    "update_trading_status",
]
