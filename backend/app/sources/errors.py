"""Failures shared by Bitcoin data providers and the API boundary."""


class BitcoinDataUnavailable(Exception):
    """No configured provider could supply usable Bitcoin data."""

