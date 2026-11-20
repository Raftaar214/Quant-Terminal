"""Read-only market data adapters. These classes contain no order placement code."""
from __future__ import annotations

from .angelone import AngelOneBroker
from .base import AuthError, Broker, BrokerError, Chain
from .upstox import UpstoxBroker


def create_broker(name: str, credentials: dict, transport=None) -> Broker:
    if name == "upstox":
        return UpstoxBroker(credentials, transport=transport)
    if name == "angelone":
        return AngelOneBroker(credentials, transport=transport)
    raise BrokerError("Unknown broker")


__all__ = ["AngelOneBroker", "AuthError", "Broker", "BrokerError", "Chain", "UpstoxBroker", "create_broker"]
