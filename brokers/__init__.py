"""Broker adapters. Only modules inside this package may import kiteconnect —
everything else talks to brokers via brokers.base.BaseBroker and the
broker.get_broker() factory (enforced by tests/test_architecture.py).
"""
