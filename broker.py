"""Broker factory/facade.

Everything outside brokers/ imports only this module and brokers.base.
Swapping Zerodha for another broker means: add one adapter in brokers/,
teach this factory its name — zero changes anywhere else.

Imports are lazy so paper/replay runs never import kiteconnect at all.
"""

from __future__ import annotations

from brokers.base import BaseBroker


def get_broker(settings, feed=None) -> BaseBroker:
    """Build the broker for the configured mode.

    mode == "live"  -> real adapter for settings.broker_name; requires
                       settings.live_trading=True (defense in depth — main.py
                       additionally requires the --live CLI flag).
    mode == "paper" -> PaperBroker over `feed` (live Zerodha tick stream for a
                       normal paper session, a replay feed for --replay, or
                       None when the driver pushes ticks directly).
    """
    if settings.mode == "live":
        if not settings.live_trading:
            raise PermissionError(
                "MODE=live but LIVE_TRADING is not true in .env — refusing. "
                "Live trading needs BOTH the env flag and the --live CLI flag."
            )
        if settings.broker_name == "zerodha":
            from brokers.zerodha import ZerodhaBroker
            return ZerodhaBroker(settings)
        raise ValueError(f"unknown broker {settings.broker_name!r}")

    from brokers.paper import PaperBroker
    return PaperBroker(settings, feed=feed)
