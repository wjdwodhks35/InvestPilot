"""One display format for stocks in Telegram messages: '종목명(종목코드)'.

Falls back to the strategy catalog's names, and to the bare code when no name is known.
"""

import html

from app import strategies


def stock_label(name, symbol, names=None):
    """'TIGER 미국S&P500(360750)'; just '360750' when no name is known."""
    symbol = (symbol or "").strip()
    candidates = [name, (names or {}).get(symbol), strategies.NAMES.get(symbol)]
    for candidate in candidates:
        text = html.unescape(candidate).strip() if isinstance(candidate, str) else ""
        if text and text != symbol:
            if not symbol or text.endswith(f"({symbol})"):
                return text
            return f"{text}({symbol})"
    return symbol or "?"
